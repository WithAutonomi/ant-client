#!/usr/bin/env python3
"""Fail when CI does not run a test target that Cargo knows about (V2-1866).

Every integration test target listed by `cargo metadata` must be the argument
of `--test` in a `cargo test` command that some workflow step runs. If the
workspace has a bin target, some `cargo test` command must also pass `--bins`
(plain `--lib` skips the tests inside binaries). A new tests/*.rs file that
nobody adds to a workflow then fails this check instead of silently never
running.

Only commands count. The workflows are parsed as YAML, and only the `run:`
scripts of steps are read, in .github/workflows/*.yml and the local composite
actions. A job or step with `if: false` is skipped. Each script line is split
into shell commands, and a target counts only when the command itself is
`cargo test` (or `cargo +<toolchain> test`) and `--test <name>` comes before
any `--`. A target named only in a step name, a comment, an `echo`, a
`cargo build`, or after `--` (where it goes to the test binary, not to cargo)
does not count. Anything the parser doesn't understand counts as not run, so
the check errs towards failing.

A target that no CI can run yet goes in NOT_RUN with the reason. Every test in
it must be #[ignore]d, and it must not also be run by a workflow, so the entry
has to go when the reason does.

Usage:
  check-test-targets.py [extra-target ...]   check the workflows; CI passes a
                                             made-up target to prove it fails
  check-test-targets.py --self-test          check the parser on fixtures
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("check-test-targets.py needs PyYAML: pip install pyyaml")

ROOT = Path(__file__).resolve().parent.parent

# Test targets no workflow runs yet, each with the reason.
NOT_RUN = {
    "e2e_chunk_admission": "needs the enforcing node from WithAutonomi/ant-node#286, "
    "which isn't released (#254)",
}

# Words that can come before the command itself on a shell line.
PREFIX_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "time", "{"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
OPERATOR_CHARS = set("&|;()<>")


def disabled(node: dict) -> bool:
    """True for a job or step whose `if:` is literally false."""
    cond = node.get("if")
    if cond is False:
        return True
    if isinstance(cond, str):
        expr = cond.strip()
        if expr.startswith("${{") and expr.endswith("}}"):
            expr = expr[3:-2].strip()
        return expr == "false"
    return False


def run_scripts(doc: object) -> list[str]:
    """The `run:` scripts of every enabled step in a workflow or composite action."""
    if not isinstance(doc, dict):
        return []
    step_lists = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict) and not disabled(job):
                step_lists.append(job.get("steps"))
    runs = doc.get("runs")
    if isinstance(runs, dict):
        step_lists.append(runs.get("steps"))
    scripts = []
    for steps in step_lists:
        for step in steps if isinstance(steps, list) else []:
            if isinstance(step, dict) and not disabled(step) and isinstance(step.get("run"), str):
                scripts.append(step["run"])
    return scripts


def shell_commands(script: str):
    """Yield each simple command in a script as a list of words."""
    script = re.sub(r"\\\r?\n", " ", script)
    for line in script.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue  # unbalanced quotes: not understood, so not counted
        words: list[str] = []
        for token in tokens + [";"]:
            if token and set(token) <= OPERATOR_CHARS:
                if words:
                    yield words
                words = []
            else:
                words.append(token)


def cargo_test_args(words: list[str]) -> list[str] | None:
    """The cargo arguments (before any `--`) if `words` is a `cargo test` command."""
    i = 0
    while i < len(words) and (words[i] in PREFIX_WORDS or ASSIGNMENT.match(words[i])):
        i += 1
    if i >= len(words) or words[i].rsplit("/", 1)[-1] != "cargo":
        return None
    i += 1
    if i < len(words) and words[i].startswith("+"):
        i += 1
    if i >= len(words) or words[i] != "test":
        return None
    args = words[i + 1 :]
    return args[: args.index("--")] if "--" in args else args


def coverage(docs: list[object]) -> tuple[set[str], bool]:
    """The test targets that `cargo test` commands name, and whether any passes --bins."""
    targets: set[str] = set()
    bins = False
    for doc in docs:
        for script in run_scripts(doc):
            for words in shell_commands(script):
                args = cargo_test_args(words)
                if args is None:
                    continue
                for j, arg in enumerate(args):
                    if arg == "--test" and j + 1 < len(args):
                        targets.add(args[j + 1])
                    elif arg.startswith("--test="):
                        targets.add(arg[len("--test=") :])
                    elif arg == "--bins":
                        bins = True
    return targets, bins


TEST_ATTR = re.compile(r"^\s*#\[(tokio::)?test\b", re.M)
IGNORE_ATTR = re.compile(r"^\s*#\[ignore\b", re.M)


def all_ignored(source: str) -> bool:
    """True when a test file has tests and an #[ignore] for each of them."""
    tests = len(TEST_ATTR.findall(source))
    return tests > 0 and len(IGNORE_ATTR.findall(source)) == tests


def load_docs() -> list[object]:
    paths = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    paths += sorted((ROOT / ".github" / "workflows").glob("*.yaml"))
    paths += sorted((ROOT / ".github" / "actions").glob("*/action.yml"))
    return [yaml.safe_load(p.read_text(encoding="utf-8")) for p in paths]


def cargo_targets() -> tuple[dict[str, str], list[str]]:
    out = subprocess.run(
        ["cargo", "metadata", "--no-deps", "--format-version", "1"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    tests, bins = {}, []
    for package in json.loads(out)["packages"]:
        for target in package["targets"]:
            if "test" in target["kind"]:
                tests[target["name"]] = target["src_path"]
            if "bin" in target["kind"]:
                bins.append(target["name"])
    return dict(sorted(tests.items())), sorted(bins)


def check(extra: list[str]) -> int:
    tests, bin_targets = cargo_targets()
    run, bins_run = coverage(load_docs())
    missing = [t for t in list(tests) + extra if t not in run and t not in NOT_RUN]
    if bin_targets and not bins_run:
        missing.append(f"(bin targets {' '.join(bin_targets)}: no cargo test passes --bins)")
    for name in NOT_RUN:
        if name not in tests:
            missing.append(f"({name} is in NOT_RUN, but Cargo has no such target)")
        elif name in run:
            missing.append(f"({name} is in NOT_RUN, but a workflow runs it: remove it from NOT_RUN)")
        elif not all_ignored(Path(tests[name]).read_text(encoding="utf-8")):
            missing.append(f"({name} is in NOT_RUN, but not all of its tests are #[ignore]d)")
    print(f"test targets: {' '.join(tests)}")
    print(f"bin targets: {' '.join(bin_targets)}")
    for name, reason in NOT_RUN.items():
        print(f"not run yet: {name}: {reason}")
    if missing:
        print(f"::error::not run by any workflow: {' '.join(missing)}")
        return 1
    print("every test target is run by a workflow or listed in NOT_RUN with a reason")
    return 0


def workflow(*steps: dict, job_if: object = None) -> dict:
    job: dict = {"runs-on": "ubuntu-latest", "steps": list(steps)}
    if job_if is not None:
        job["if"] = job_if
    return {"jobs": {"j": job}}


# (what the fixture shows, workflow, targets it runs, whether it passes --bins)
FIXTURES = [
    ("plain cargo test", workflow({"run": "cargo test -p ant-core --test fake"}), {"fake"}, False),
    ("--test=name form", workflow({"run": "cargo test --test=fake"}), {"fake"}, False),
    ("toolchain and env prefix", workflow({"run": "RUST_LOG=off cargo +stable test --release --test fake"}), {"fake"}, False),
    ("several targets", workflow({"run": "cargo test --test a --test b"}), {"a", "b"}, False),
    ("line continuation", workflow({"run": "cargo test \\\n  --test fake \\\n  -- --test-threads=1"}), {"fake"}, False),
    ("after cd &&", workflow({"run": "cd x && cargo test --test fake"}), {"fake"}, False),
    ("inside if", workflow({"run": "if ! cargo test --test fake; then exit 1; fi"}), {"fake"}, False),
    ("--bins", workflow({"run": "cargo test --workspace --lib --bins"}), set(), True),
    ("composite action", {"runs": {"using": "composite", "steps": [{"run": "cargo test --test fake", "shell": "bash"}]}}, {"fake"}, False),
    # Hermes's reproducer on #253: a mention in an echo passed the old text scan.
    ("echo only", workflow({"run": "echo cargo test --test fake"}), set(), False),
    ("echo with quotes", workflow({"run": 'echo "--test fake"'}), set(), False),
    ("step name only", workflow({"name": "cargo test --test fake", "run": "true"}), set(), False),
    ("comment only", workflow({"run": "# cargo test --test fake\ntrue"}), set(), False),
    ("after --", workflow({"run": "cargo test -- --test fake"}), set(), False),
    ("cargo build", workflow({"run": "cargo build --test fake"}), set(), False),
    ("bins after --", workflow({"run": "cargo test -- --bins"}), set(), False),
    ("step if: false", workflow({"if": False, "run": "cargo test --test fake"}), set(), False),
    ("step if: ${{ false }}", workflow({"if": "${{ false }}", "run": "cargo test --test fake"}), set(), False),
    ("job if: false", workflow({"run": "cargo test --test fake"}, job_if="false"), set(), False),
    ("unbalanced quote", workflow({"run": "cargo test --test fake 'oops"}), set(), False),
]


def self_test() -> int:
    failures = 0
    for name, doc, want_targets, want_bins in FIXTURES:
        got_targets, got_bins = coverage([doc])
        if (got_targets, got_bins) != (want_targets, want_bins):
            failures += 1
            print(f"FAIL {name}: got {sorted(got_targets)} bins={got_bins}, "
                  f"want {sorted(want_targets)} bins={want_bins}")
    ignore_cases = [
        ('#[tokio::test]\n#[ignore = "x"]\nasync fn a() {}\n', True),
        ("#[test]\n#[ignore]\nfn a() {}\n#[test]\nfn b() {}\n", False),
        ("#[test_case(1)]\nfn a() {}\n", False),
        ("fn helper() {}\n", False),
    ]
    for source, want in ignore_cases:
        if all_ignored(source) != want:
            failures += 1
            print(f"FAIL all_ignored({source!r}): want {want}")
    total = len(FIXTURES) + len(ignore_cases)
    print(f"{total - failures}/{total} fixtures pass")
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    sys.exit(check(sys.argv[1:]))
