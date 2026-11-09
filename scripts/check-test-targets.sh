#!/usr/bin/env bash
# Fails when CI does not run a test target that Cargo knows about.
#
# Every integration test target listed by `cargo metadata` must appear as
# `--test <name>` in an uncommented line of some workflow under
# .github/workflows, and if the workspace has a bin target, some workflow must
# pass `--bins` (plain `--lib` skips the tests inside binaries). A new
# tests/*.rs file that nobody adds to a workflow fails this check instead of
# silently never running (V2-1866).
#
# Extra target names can be passed as arguments; CI passes a made-up one to
# prove the check can fail.
set -euo pipefail

# Targets no workflow can run, each with the reason. Every test in them must be
# #[ignore]d with that reason, and the command to run them lives in
# .github/workflows/heavy-tests.yml.
by_hand=(
  # Peaks at about 70 GB of temporary disk, more than a GitHub runner has.
  e2e_upload_costs
)
cd "$(dirname "$0")/.."

metadata=$(cargo metadata --no-deps --format-version 1)
targets=$(jq -r '.packages[].targets[] | select(.kind | index("test")) | .name' <<<"$metadata" | tr -d '\r')
bins=$(jq -r '.packages[].targets[] | select(.kind | index("bin")) | .name' <<<"$metadata" | tr -d '\r')

# Workflow lines with comments removed, so a commented-out step doesn't count.
runs=$(cat .github/workflows/*.yml | tr -d '\r' | sed -E 's/(^|[[:space:]])#.*$//')

missing=""
for t in $targets "$@"; do
  for h in "${by_hand[@]}"; do [ "$t" = "$h" ] && continue 2; done
  if ! grep -qE -- "--test[ =]${t}([^A-Za-z0-9_-]|$)" <<<"$runs"; then
    missing="$missing $t"
  fi
done
# A by-hand target must stay out of every run: each of its tests is #[ignore]d.
for h in "${by_hand[@]}"; do
  src=$(jq -r --arg t "$h" '.packages[].targets[] | select(.name == $t) | .src_path' <<<"$metadata" | tr -d '\r')
  if [ -z "$src" ]; then
    missing="$missing $h(listed as by-hand, but Cargo has no such target)"
    continue
  fi
  tests=$(grep -cE '^[[:space:]]*#\[(tokio::)?test' "$src" || true)
  ignored=$(grep -cE '^[[:space:]]*#\[ignore' "$src" || true)
  if [ "$tests" -eq 0 ] || [ "$tests" -ne "$ignored" ]; then
    missing="$missing $h(by-hand, but $ignored of its $tests tests are #[ignore]d)"
  fi
done
if [ -n "$bins" ] && ! grep -qE -- "--bins([^A-Za-z0-9_-]|$)" <<<"$runs"; then
  missing="$missing (bin targets $(echo $bins): no workflow passes --bins)"
fi

echo "test targets: $(echo $targets)"
echo "bin targets: $(echo $bins)"
echo "run by hand: ${by_hand[*]}"
if [ -n "$missing" ]; then
  echo "::error::not run by any workflow:$missing"
  exit 1
fi
echo "every test target is run by a workflow or listed as run by hand"
