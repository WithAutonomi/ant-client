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
  the target, an `--ignored` run needs an #[ignore]d one. Tests are counted
  per item, as libtest collects them: comments and string literals are
  skipped, a #[test] inside a function body is not a test, and a test under
  a #[cfg] (on itself, a module or the file) or a #[cfg_attr] is not counted,
  because it may not be compiled.

A target that no CI can run yet goes in NOT_RUN with the reason. It must be
certain that every test in it is #[ignore]d (no cfg-gated tests, cfg_attr,
other test macros, item-level macro calls or missing `mod` files), and no
workflow may run it, so the entry has to go when the reason does.

Usage:
  check-test-targets.py [extra-target ...]   check the workflows; CI passes a
                                             made-up target to prove it fails
  check-test-targets.py --self-test          check the parser on fixtures
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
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
TEST_ATTRS = {"test", "tokio::test"}
ATTR_PATH = re.compile(r"\s*([A-Za-z_][\w:]*)")
RAW_STRING = re.compile(r'b?r(#*)"')
CHAR_LITERAL = re.compile(r"'(?:\\[^']*|[^\\'])'")
MOD_HEADER = re.compile(r"\bmod\s+([A-Za-z_]\w*)\s*$")
MACRO_ITEM = re.compile(r"[A-Za-z_][\w:]*\s*!\s*(?:[A-Za-z_]\w*\s*)?(?:[(\[{]|$)")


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


@dataclass
class TestSet:
    """The tests of a target that are sure to be compiled, split by #[ignore].

    `uncertain` is set when the target may have tests not counted here: a
    test under a `#[cfg]`, a `#[cfg_attr]`, an attribute that looks like
    another test macro, an item-level macro call, or a `mod x;` whose file
    can't be found. Such tests count toward neither number.
    """

    plain: int = 0
    ignored: int = 0
    uncertain: bool = False


def strip_rust(src: str) -> str:
    """Blank out comments and the contents of string and char literals."""
    out, i, n = [], 0, len(src)
    while i < n:
        if src.startswith("//", i):
            end = src.find("\n", i)
            i = n if end < 0 else end
            continue
        if src.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if src.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif src.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
            continue
        prev = src[i - 1] if i else " "
        raw = RAW_STRING.match(src, i)
        if raw and not (prev.isalnum() or prev == "_"):
            end = src.find('"' + raw.group(1), raw.end())
            i = n if end < 0 else end + 1 + len(raw.group(1))
            out.append('""')
            continue
        if src[i] == '"':
            i += 1
            while i < n and src[i] != '"':
                i += 2 if src[i] == "\\" else 1
            i += 1
            out.append('""')
            continue
        char = CHAR_LITERAL.match(src, i) if src[i] == "'" else None
        if char:
            i = char.end()
            out.append("' '")
            continue
        out.append(src[i])
        i += 1
    return "".join(out)


def attr_end(s: str, i: int) -> int:
    """Index just past the `]` that closes the `[` at s[i]."""
    depth = 0
    for j in range(i, len(s)):
        depth += {"[": 1, "]": -1}.get(s[j], 0)
        if depth == 0:
            return j + 1
    return len(s)


def attr_path(attr: str) -> str:
    match = ATTR_PATH.match(attr)
    return match.group(1) if match else ""


def scan_tests(path: Path, crate_root: bool = True, gated: bool = False) -> TestSet:
    """Count the tests libtest would collect from a source file and its `mod x;` files.

    Only items directly in a module are tests; a #[test] inside a function
    body is not collected. A test under a #[cfg] (on itself, an enclosing
    module or the file) is left out, and makes the set uncertain.
    """
    found = TestSet()
    try:
        s = strip_rust(path.read_text(encoding="utf-8"))
    except OSError:
        found.uncertain = True
        return found
    child_dir = path.parent if crate_root or path.name == "mod.rs" else path.parent / path.stem
    # One frame per open brace: (is a module body, is under a #[cfg]).
    stack = [(True, gated)]
    pending: list[str] = []
    start = i = 0
    while i < len(s):
        in_mod, mod_gated = stack[-1]
        if s.startswith("#![", i):
            j = attr_end(s, i + 2)
            if in_mod and attr_path(s[i + 3 : j - 1]) in ("cfg", "cfg_attr"):
                stack[-1] = (True, True)
            i = start = j
            continue
        if s.startswith("#[", i):
            j = attr_end(s, i + 1)
            if in_mod:
                pending.append(attr_path(s[i + 2 : j - 1]))
            i = start = j
            continue
        c = s[i]
        if c in "{;":
            header = s[start:i]
            item_gated = mod_gated or "cfg" in pending
            if in_mod:
                if "cfg_attr" in pending or MACRO_ITEM.search(header):
                    found.uncertain = True
                if any("test" in p and p not in TEST_ATTRS for p in pending):
                    found.uncertain = True
                if any(p in TEST_ATTRS for p in pending):
                    if item_gated or "cfg_attr" in pending:
                        found.uncertain = True
                    elif "ignore" in pending:
                        found.ignored += 1
                    else:
                        found.plain += 1
                module = MOD_HEADER.search(header)
                if c == ";" and module:
                    if len(stack) > 1 or "path" in pending:
                        found.uncertain = True
                    else:
                        name = module.group(1)
                        file = child_dir / f"{name}.rs"
                        if not file.exists():
                            file = child_dir / name / "mod.rs"
                        sub = scan_tests(file, crate_root=False, gated=item_gated)
                        found.plain += sub.plain
                        found.ignored += sub.ignored
                        found.uncertain |= sub.uncertain
            if c == "{":
                stack.append((in_mod and bool(MOD_HEADER.search(header)), item_gated))
            pending = []
            start = i + 1
        elif c == "}":
            if len(stack) > 1:
                stack.pop()
            pending = []
            start = i + 1
        i += 1
    return found


def selects_a_test(modes: set[str], tests: TestSet) -> bool:
    """True when one of the run modes is sure to select at least one test."""
    return (
        ("all" in modes and tests.plain + tests.ignored > 0)
        or ("plain" in modes and tests.plain > 0)
        or ("ignored" in modes and tests.ignored > 0)
    )


def all_ignored(tests: TestSet) -> bool:
    """True when a target surely has tests, and every one of them is #[ignore]d."""
    return not tests.uncertain and tests.ignored > 0 and tests.plain == 0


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
        elif name in tests and not selects_a_test(run[name], scan_tests(Path(tests[name]))):
            problems.append(f"({name}: every run of it selects no tests)")
    if bin_targets and not bins_run:
        problems.append(f"(bin targets {' '.join(bin_targets)}: no cargo test passes --bins)")
    for name in NOT_RUN:
        if name not in tests:
            problems.append(f"({name} is in NOT_RUN, but Cargo has no such target)")
        elif name in run:
            problems.append(f"({name} is in NOT_RUN, but a workflow runs it: remove it from NOT_RUN)")
        elif not all_ignored(scan_tests(Path(tests[name]))):
            problems.append(f"({name} is in NOT_RUN, but it can't be shown that all of its tests are #[ignore]d)")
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

# (what the fixture shows, files with the target root at t.rs, plain and ignored
# runs select a test?, all_ignored?, compiles without dependencies?)
SOURCES = [
    ("tokio test, ignored", {"t.rs": '#[tokio::test]\n#[ignore = "x"]\nasync fn a() {}\n'}, (False, True), True, False),
    ("one ignored, one plain", {"t.rs": "#[test]\n#[ignore]\nfn a() {}\n#[test]\nfn b() {}\n"}, (True, True), False, True),
    ("one plain", {"t.rs": "#[test]\nfn a() {}\n"}, (True, False), False, True),
    ("ignored and should_panic", {"t.rs": "#[test]\n#[ignore]\n#[should_panic]\nfn a() {}\n"}, (False, True), True, True),
    ("other test macro", {"t.rs": "#[test_case(1)]\nfn a() {}\n"}, (False, False), False, False),
    ("no tests", {"t.rs": "fn helper() {}\n"}, (False, False), False, True),
    # Hermes round 3 on #253: file-wide counts ignored #[cfg] and which item an #[ignore] is on.
    ("cfg-removed test", {"t.rs": "#[cfg(any())]\n#[test]\nfn a() {}\n"}, (False, False), False, True),
    ("live test, cfg-removed ignore", {"t.rs": "#[test]\nfn a() {}\n#[cfg(any())]\n#[ignore]\nfn b() {}\n"}, (True, False), False, True),
    ("live test, cfg-removed ignored test", {"t.rs": "#[test]\nfn a() {}\n#[cfg(any())]\n#[test]\n#[ignore]\nfn b() {}\n"}, (True, False), False, True),
    ("ignored test, cfg-gated plain test", {"t.rs": "#[test]\n#[ignore]\nfn a() {}\n#[cfg(unix)]\n#[test]\nfn b() {}\n"}, (False, True), False, True),
    ("ignore on a helper", {"t.rs": "#[test]\nfn a() {}\n#[ignore]\nfn b() {}\n"}, (True, False), False, True),
    ("cfg-removed module", {"t.rs": "#[cfg(any())]\nmod m {\n    #[test]\n    fn a() {}\n}\n"}, (False, False), False, True),
    ("cfg-removed file", {"t.rs": "#![cfg(any())]\n#[test]\nfn a() {}\n"}, (False, False), False, True),
    ("cfg_attr ignore", {"t.rs": "#[test]\n#[cfg_attr(any(), ignore)]\nfn a() {}\n"}, (False, False), False, True),
    ("test in an inline module", {"t.rs": "mod m {\n    #[test]\n    fn a() {}\n}\n"}, (True, False), False, True),
    ("test inside a function body", {"t.rs": "fn outer() {\n    #[test]\n    fn a() {}\n}\n"}, (False, False), False, True),
    ("test in a block comment", {"t.rs": "/*\n#[test]\nfn a() {}\n*/\n"}, (False, False), False, True),
    ("test in a string", {"t.rs": 'const S: &str = "\n#[test]\nfn a() {}\n";\n'}, (False, False), False, True),
    ("test in a raw string", {"t.rs": 'const S: &str = r#"\n#[test]\nfn a() {}\n"#;\n'}, (False, False), False, True),
    ("brace in a char literal", {"t.rs": "const C: char = '{';\n#[test]\nfn a() {}\n"}, (True, False), False, True),
    (
        "test made by a macro",
        {"t.rs": "macro_rules! t {\n    () => {\n        #[test]\n        fn a() {}\n    };\n}\nt!();\n#[test]\n#[ignore]\nfn b() {}\n"},
        (False, True),
        False,
        True,
    ),
    (
        "plain test in a mod file",
        {"t.rs": "mod support;\n#[test]\n#[ignore]\nfn a() {}\n", "support/mod.rs": "#[test]\nfn b() {}\n"},
        (True, True),
        False,
        True,
    ),
    (
        "helpers in a mod file",
        {"t.rs": "mod support;\n#[test]\n#[ignore]\nfn a() {}\n", "support.rs": "pub fn helper() {}\n"},
        (False, True),
        True,
        True,
    ),
    ("missing mod file", {"t.rs": "#[test]\n#[ignore]\nfn a() {}\nmod gone;\n"}, (False, True), False, False),
]


def rustc_counts(root: Path) -> tuple[int, int]:
    """(plain, ignored) tests that rustc compiles into the test harness for root."""
    exe = root.with_suffix(".exe" if os.name == "nt" else "")
    subprocess.run(
        ["rustc", "--edition", "2021", "--test", "-A", "warnings", "-o", str(exe), str(root)],
        check=True,
        capture_output=True,
    )

    def count(*args: str) -> int:
        out = subprocess.run([str(exe), "--list", *args], check=True, capture_output=True, text=True).stdout
        return sum(line.endswith(": test") for line in out.splitlines())

    ignored = count("--ignored")
    return count() - ignored, ignored


def self_test() -> int:
    failures = 0
    for name, doc, want_targets, want_bins in FIXTURES:
        got_targets, got_bins = coverage([doc])
        if (got_targets, got_bins) != (want_targets, want_bins):
            failures += 1
            print(f"FAIL {name}: got {got_targets} bins={got_bins}, want {want_targets} bins={want_bins}")
    with tempfile.TemporaryDirectory() as tmp:
        for n, (name, files, want_selects, want_all_ignored, compiles) in enumerate(SOURCES):
            root = Path(tmp) / str(n)
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text, encoding="utf-8")
            tests = scan_tests(root / "t.rs")
            got = (selects_a_test({"plain"}, tests), selects_a_test({"ignored"}, tests))
            if got != want_selects or all_ignored(tests) != want_all_ignored:
                failures += 1
                print(f"FAIL source {name}: selects {got}, all_ignored {all_ignored(tests)}, counted {tests}")
                continue
            if not compiles:
                continue
            # The count must never claim more than rustc builds, and an all-ignored
            # verdict must mean rustc builds no plain test.
            plain, ignored = rustc_counts(root / "t.rs")
            if tests.plain > plain or tests.ignored > ignored or (all_ignored(tests) and plain):
                failures += 1
                print(f"FAIL source {name}: counted {tests}, rustc builds {plain} plain and {ignored} ignored")
    total = len(FIXTURES) + len(SOURCES)
    print(f"{total - failures}/{total} fixtures pass (sources checked against rustc --test)")
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    sys.exit(check(sys.argv[1:]))
