#!/usr/bin/env python3
"""Fail when CI does not run a test target that Cargo knows about (V2-1866).

Every integration test target listed by `cargo metadata` must be run, with at
least one of its tests selected, by a `cargo test` step in some workflow. If
the workspace has a bin target, some such step must also pass `--bins` (plain
`--lib` skips the tests inside binaries). A new tests/*.rs file that nobody
adds to a workflow then fails this check instead of silently never running.

The check fails closed: a step counts only in the one form it fully
understands, and anything else counts as not run.
- The workflows (.github/workflows/*.yml) and the local composite actions are
  parsed as YAML, and only the `run:` scripts of steps are read. A job or step
  with `if: false` or `continue-on-error` set, or a step whose shell (its own
  `shell:` or a `defaults.run.shell`) is not bash or sh, is skipped.
- The whole script must be one command, made only of plain words (letters,
  digits and `_-=.,/:+@%`), split over lines only with a trailing backslash.
  Quotes, `$`, `#`, operators, redirects, heredocs and second commands all make
  the script not understood. Every `cargo test` step in this repo already has
  this form.
- The command must be `cargo test` or `cargo +<toolchain> test`, optionally
  after `NAME=value` words. `--test <name>`, `--test=<name>` and `--bins` count
  only before `--`, and not with `--no-run`.
- After `--`, only `--ignored`, `--include-ignored`, `--nocapture`,
  `--show-output` and `--test-threads=<n>` are allowed. A filter, `--skip`,
  `--exact` or `--list` makes the step not count.
- The run must select a test: a plain run needs a test without #[ignore] in
  the target's file, an `--ignored` run needs an #[ignore]d one.

A target that no CI can run yet goes in NOT_RUN with the reason. Every test in
it must be #[ignore]d, and no workflow may run it, so the entry has to go when
the reason does.

Usage:
  check-test-targets.py [extra-target ...]   check the workflows; CI passes a
                                             made-up target to prove it fails
  check-test-targets.py --self-test          check the parser on fixtures
"""

from __future__ import annotations

import json
import re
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

PLAIN_COMMAND = re.compile(r"[A-Za-z0-9_\-=.,/:+@% \t]+")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
HARNESS_FLAGS = {"--ignored", "--include-ignored", "--nocapture", "--show-output"}
TEST_THREADS = re.compile(r"--test-threads=[0-9]+")
TEST_ATTR = re.compile(r"^\s*#\[(tokio::)?test\b", re.M)
IGNORE_ATTR = re.compile(r"^\s*#\[ignore\b", re.M)


def is_false(value: object) -> bool:
    if value is False:
        return True
    if isinstance(value, str):
        expr = value.strip()
        if expr.startswith("${{") and expr.endswith("}}"):
            expr = expr[3:-2].strip()
        return expr == "false"
    return False


def skipped(node: dict) -> bool:
    """True for a job or step that never runs, or whose failure doesn't fail CI."""
    if is_false(node.get("if")):
        return True
    return "continue-on-error" in node and not is_false(node["continue-on-error"])


def default_shell(node: dict, inherited: object) -> object:
    """The shell a workflow's or job's `defaults.run.shell` sets, else the inherited one."""
    defaults = node.get("defaults")
    if isinstance(defaults, dict) and isinstance(defaults.get("run"), dict):
        return defaults["run"].get("shell", inherited)
    return inherited


def run_scripts(doc: object) -> list[str]:
    """The `run:` scripts of every counted step in a workflow or composite action."""
    if not isinstance(doc, dict):
        return []
    step_lists = []  # (steps, the shell they default to)
    workflow_shell = default_shell(doc, "bash")
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict) and not skipped(job):
                step_lists.append((job.get("steps"), default_shell(job, workflow_shell)))
    runs = doc.get("runs")
    if isinstance(runs, dict):
        step_lists.append((runs.get("steps"), "bash"))
    scripts = []
    for steps, shell in step_lists:
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict) or skipped(step):
                continue
            if step.get("shell", shell) not in ("bash", "sh"):
                continue
            if isinstance(step.get("run"), str):
                scripts.append(step["run"])
    return scripts


def single_command(script: str) -> list[str] | None:
    """The words of a script that is one plain command, else None."""
    text = re.sub(r"\\\r?\n", " ", script).strip()
    if not text or not PLAIN_COMMAND.fullmatch(text):
        return None
    return text.split()


def cargo_test(words: list[str]) -> tuple[list[str], str] | None:
    """For a counted `cargo test` command: its cargo arguments and the test mode."""
    i = 0
    while i < len(words) and ASSIGNMENT.fullmatch(words[i]):
        i += 1
    if i >= len(words) or words[i].rsplit("/", 1)[-1] != "cargo":
        return None
    i += 1
    if i < len(words) and words[i].startswith("+"):
        i += 1
    if i >= len(words) or words[i] != "test":
        return None
    args = words[i + 1 :]
    cargo_args, harness_args = (args[: args.index("--")], args[args.index("--") + 1 :]) if "--" in args else (args, [])
    if "--no-run" in cargo_args:
        return None
    if any(a not in HARNESS_FLAGS and not TEST_THREADS.fullmatch(a) for a in harness_args):
        return None
    if "--include-ignored" in harness_args:
        mode = "all"
    elif "--ignored" in harness_args:
        mode = "ignored"
    else:
        mode = "plain"
    return cargo_args, mode


def coverage(docs: list[object]) -> tuple[dict[str, set[str]], bool]:
    """Each target that counted `cargo test` steps run, with their modes; and --bins."""
    targets: dict[str, set[str]] = {}
    bins = False
    for doc in docs:
        for script in run_scripts(doc):
            words = single_command(script)
            parsed = cargo_test(words) if words else None
            if parsed is None:
                continue
            args, mode = parsed
            for j, arg in enumerate(args):
                name = None
                if arg == "--test" and j + 1 < len(args):
                    name = args[j + 1]
                elif arg.startswith("--test="):
                    name = arg[len("--test=") :]
                elif arg == "--bins":
                    bins = True
                if name:
                    targets.setdefault(name, set()).add(mode)
    return targets, bins


def selects_a_test(modes: set[str], source: str) -> bool:
    """True when one of the run modes selects at least one test in the source."""
    tests = len(TEST_ATTR.findall(source))
    ignored = len(IGNORE_ATTR.findall(source))
    return (
        ("all" in modes and tests > 0)
        or ("plain" in modes and tests > ignored)
        or ("ignored" in modes and ignored > 0)
    )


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
    problems = []
    for name in list(tests) + extra:
        if name in NOT_RUN:
            continue
        if name not in run:
            problems.append(name)
        elif name in tests and not selects_a_test(run[name], Path(tests[name]).read_text(encoding="utf-8")):
            problems.append(f"({name}: every run of it selects no tests)")
    if bin_targets and not bins_run:
        problems.append(f"(bin targets {' '.join(bin_targets)}: no cargo test passes --bins)")
    for name in NOT_RUN:
        if name not in tests:
            problems.append(f"({name} is in NOT_RUN, but Cargo has no such target)")
        elif name in run:
            problems.append(f"({name} is in NOT_RUN, but a workflow runs it: remove it from NOT_RUN)")
        elif not all_ignored(Path(tests[name]).read_text(encoding="utf-8")):
            problems.append(f"({name} is in NOT_RUN, but not all of its tests are #[ignore]d)")
    print(f"test targets: {' '.join(tests)}")
    print(f"bin targets: {' '.join(bin_targets)}")
    for name, reason in NOT_RUN.items():
        print(f"not run yet: {name}: {reason}")
    if problems:
        print(f"::error::not run by any workflow: {' '.join(problems)}")
        return 1
    print("every test target is run by a workflow or listed in NOT_RUN with a reason")
    return 0


def workflow(*steps: dict, **job_keys: object) -> dict:
    return {"jobs": {"j": {"runs-on": "ubuntu-latest", "steps": list(steps), **job_keys}}}


def run(script: str, **step_keys: object) -> dict:
    return workflow({"run": script, **step_keys})


# (what the fixture shows, workflow, {target: modes} it runs, whether it passes --bins)
FIXTURES = [
    ("plain cargo test", run("cargo test -p ant-core --test fake"), {"fake": {"plain"}}, False),
    ("--test=name form", run("cargo test --test=fake"), {"fake": {"plain"}}, False),
    ("toolchain and env prefix", run("RUST_LOG=off cargo +stable test --release --test fake"), {"fake": {"plain"}}, False),
    ("several targets", run("cargo test --test a --test b"), {"a": {"plain"}, "b": {"plain"}}, False),
    ("line continuation", run("cargo test \\\n  --test fake \\\n  -- --test-threads=1"), {"fake": {"plain"}}, False),
    ("harness flags", run("cargo test --test fake -- --ignored --nocapture"), {"fake": {"ignored"}}, False),
    ("--include-ignored", run("cargo test --test fake -- --include-ignored"), {"fake": {"all"}}, False),
    ("--bins", run("cargo test --workspace --lib --bins"), {}, True),
    ("shell: bash", run("cargo test --test fake", shell="bash"), {"fake": {"plain"}}, False),
    ("composite action", {"runs": {"using": "composite", "steps": [{"run": "cargo test --test fake", "shell": "bash"}]}}, {"fake": {"plain"}}, False),
    # Hermes round 1 on #253: a mention in an echo passed the first, text-scan version.
    ("echo only", run("echo cargo test --test fake"), {}, False),
    ("echo with quotes", run('echo "--test fake"'), {}, False),
    ("step name only", workflow({"name": "cargo test --test fake", "run": "true"}), {}, False),
    ("comment only", run("# cargo test --test fake\ntrue"), {}, False),
    ("after --", run("cargo test -- --test fake"), {}, False),
    ("cargo build", run("cargo build --test fake"), {}, False),
    ("bins after --", run("cargo test -- --bins"), {}, False),
    # Hermes round 2: quotes and heredocs spanning lines, and --no-run.
    ("multi-line single quote", run("echo '\ncargo test --test fake\n'"), {}, False),
    ("multi-line double quote", run('echo "\ncargo test --test fake\n"'), {}, False),
    ("heredoc", run("cat <<EOF\ncargo test --test fake\nEOF"), {}, False),
    ("--no-run", run("cargo test --test fake --no-run"), {}, False),
    ("--bins --no-run", run("cargo test --bins --no-run"), {}, False),
    # Other ways a mention can avoid running, all outside the one form counted.
    ("second command", run("cd x && cargo test --test fake"), {}, False),
    ("exit first", run("exit 0\ncargo test --test fake"), {}, False),
    ("if false", run("if false; then cargo test --test fake; fi"), {}, False),
    ("function never called", run("f() { cargo test --test fake; }"), {}, False),
    ("command substitution", run("cargo test --test $(echo fake)"), {}, False),
    ("quoted argument", run("cargo test --test 'fake'"), {}, False),
    ("redirect", run("cargo test --test fake > /dev/null"), {}, False),
    ("test filter", run("cargo test --test fake -- no_such_test"), {}, False),
    ("--skip", run("cargo test --test fake -- --skip x"), {}, False),
    ("--list", run("cargo test --test fake -- --list"), {}, False),
    ("--exact", run("cargo test --test fake -- --exact x"), {}, False),
    ("shell: python", run("cargo test --test fake", shell="python"), {}, False),
    ("job defaults shell", workflow({"run": "cargo test --test fake"}, defaults={"run": {"shell": "python"}}), {}, False),
    ("workflow defaults shell", {"defaults": {"run": {"shell": "python"}}, **run("cargo test --test fake")}, {}, False),
    ("step if: false", run("cargo test --test fake", **{"if": False}), {}, False),
    ("step if: ${{ false }}", run("cargo test --test fake", **{"if": "${{ false }}"}), {}, False),
    ("job if: false", workflow({"run": "cargo test --test fake"}, **{"if": "false"}), {}, False),
    ("step continue-on-error", run("cargo test --test fake", **{"continue-on-error": True}), {}, False),
    ("job continue-on-error", workflow({"run": "cargo test --test fake"}, **{"continue-on-error": True}), {}, False),
]

# (source, runs `plain`/`ignored` select a test?, all_ignored?)
SOURCES = [
    ('#[tokio::test]\n#[ignore = "x"]\nasync fn a() {}\n', {"plain": False, "ignored": True}, True),
    ("#[test]\n#[ignore]\nfn a() {}\n#[test]\nfn b() {}\n", {"plain": True, "ignored": True}, False),
    ("#[test]\nfn a() {}\n", {"plain": True, "ignored": False}, False),
    ("#[test_case(1)]\nfn a() {}\n", {"plain": False, "ignored": False}, False),
    ("fn helper() {}\n", {"plain": False, "ignored": False}, False),
]


def self_test() -> int:
    failures = 0
    for name, doc, want_targets, want_bins in FIXTURES:
        got_targets, got_bins = coverage([doc])
        if (got_targets, got_bins) != (want_targets, want_bins):
            failures += 1
            print(f"FAIL {name}: got {got_targets} bins={got_bins}, want {want_targets} bins={want_bins}")
    for source, want_selects, want_all_ignored in SOURCES:
        got = {mode: selects_a_test({mode}, source) for mode in want_selects}
        if got != want_selects or all_ignored(source) != want_all_ignored:
            failures += 1
            print(f"FAIL source {source!r}: selects {got}, all_ignored {all_ignored(source)}")
    total = len(FIXTURES) + len(SOURCES)
    print(f"{total - failures}/{total} fixtures pass")
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    sys.exit(check(sys.argv[1:]))
