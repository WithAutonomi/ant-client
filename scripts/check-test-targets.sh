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
cd "$(dirname "$0")/.."

metadata=$(cargo metadata --no-deps --format-version 1)
targets=$(jq -r '.packages[].targets[] | select(.kind | index("test")) | .name' <<<"$metadata" | tr -d '\r')
bins=$(jq -r '.packages[].targets[] | select(.kind | index("bin")) | .name' <<<"$metadata" | tr -d '\r')

# Workflow lines with comments removed, so a commented-out step doesn't count.
runs=$(cat .github/workflows/*.yml | tr -d '\r' | sed -E 's/(^|[[:space:]])#.*$//')

missing=""
for t in $targets "$@"; do
  if ! grep -qE -- "--test[ =]${t}([^A-Za-z0-9_-]|$)" <<<"$runs"; then
    missing="$missing $t"
  fi
done
if [ -n "$bins" ] && ! grep -qE -- "--bins([^A-Za-z0-9_-]|$)" <<<"$runs"; then
  missing="$missing (bin targets $(echo $bins): no workflow passes --bins)"
fi

echo "test targets: $(echo $targets)"
echo "bin targets: $(echo $bins)"
if [ -n "$missing" ]; then
  echo "::error::not run by any workflow:$missing"
  exit 1
fi
echo "every test target is run by a workflow"
