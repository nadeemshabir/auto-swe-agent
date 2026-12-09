"""
tests/test_eval_cases.py
Every eval case, checked offline with the harness's own mechanics.

A case measures something only if its hidden tests tell a broken repository
from a fixed one. For every case eval.harness.discover_cases() finds, this
file checks that:

  - case.json is well formed: the issue in the Issue.to_task() format, and
    not the TODO placeholder that eval/tools/obfuscate.py writes;
    expect_files entries that exist in repo/ or reference/; a twin_of that
    names another case
  - the issue's repository slug is neutral. Every agent reads the line
    'Resolve GitHub issue #<n> in repository eval/<slug>.', and a case's
    directory name often names the bug or the trap the case is built
    around, so the slug shares no word with it (nor, for a twin, with its
    original's)
  - hidden_tests/ holds test_hidden_*.py files
  - reference/ exists: the corrected versions of the files the fix changes,
    at their repo/ paths, each one listed in expect_files. The harness copies
    only repo/ into the agent's workspace, so the agent never sees it
  - the repo's own tests pass on the buggy code and with reference/ overlaid,
    run the way the harness runs its baseline (agent.loop.run_test_suite)
  - the hidden tests fail on the buggy code and pass with reference/
    overlaid, run the way run_case() scores a case (_init_workspace, then
    _run_hidden_tests)
  - naive_fix/, when present (the tempting wrong fix, as an overlay), still
    fails the hidden tests
  - a twin (case.json "twin_of") uses no name its original's repo/ defines:
    no module, function or class name and no compound name (a snake_case,
    ALL_CAPS or camelCase variable, parameter or attribute), in its own
    repo/ files or in what a person writes of its issue
  - a twin behaves like its original: the same runs, with the same exit
    codes and the same numbers of passed and failed tests, unless its
    case.json says in "twin_differences" how its tests differ by design.
    eval/tools/obfuscate.py checks this when it writes a twin; this check
    also covers the hand edits made afterwards

Every pytest run a case needs starts at once, each in its own workspace, the
first time a test asks for that case, so the file stays fast as cases are
added.
"""

from __future__ import annotations

import ast
import builtins
import json
import keyword
import re
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.loop import run_test_suite  # noqa: E402
from eval.harness import (  # noqa: E402
    CASES_DIR, EvalCase, _init_workspace, _run_hidden_tests, discover_cases,
)
from eval.tools.obfuscate import PLACEHOLDER, is_compound  # noqa: E402

try:
    CASES = discover_cases(CASES_DIR)
    DISCOVERY_ERROR: Exception | None = None
except Exception as e:  # a case.json the harness itself cannot load
    CASES, DISCOVERY_ERROR = [], e

_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache"})

# Issue.to_task() in agent/github.py: the repository line, a blank line, the
# title, an optional labels line, a blank line, "Issue description:" and the
# body.
ISSUE_RE = re.compile(
    r"Resolve GitHub issue #(?P<number>\d+) in repository eval/(?P<repo>\S+)\.\n"
    r"\n"
    r"Title: (?P<title>\S[^\n]*)\n"
    r"(?:Labels: (?P<labels>[^\n]+)\n)?"
    r"\n"
    r"Issue description:\n"
    r"(?P<body>.*\S.*)\Z",
    re.S,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _require(condition, message: str) -> None:
    if not condition:
        pytest.fail(message, pytrace=False)


def _case_dir(case: EvalCase) -> Path:
    return case.repo_dir.parent


def _meta(case_dir: Path) -> dict:
    return json.loads((case_dir / "case.json").read_text(encoding="utf-8"))


def _files(root: Path) -> list[Path]:
    """Every file under root, relative to it, without cache directories."""
    if not root.is_dir():
        return []
    return sorted(
        p.relative_to(root) for p in root.rglob("*")
        if p.is_file() and not _CACHE_DIRS & set(p.relative_to(root).parts)
    )


def _overlay(src: Path, ws: Path) -> None:
    """Copy src's files over the workspace, at the same relative paths."""
    for rel in _files(src):
        dest = ws / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, dest)


def _ids(cases: list[EvalCase]) -> list[str]:
    return [c.name for c in cases]


# ─────────────────────────────────────────────────────────────────────────────
# Structural checks (no test runs)
# ─────────────────────────────────────────────────────────────────────────────

def _slug_words(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]


def slug_echoes(slug: str, names: list[str]) -> list[str]:
    """The words by which an issue's repository slug echoes any of the
    given case directory names: a word they share, or a word of three or
    more characters found inside the other side run together, which
    catches plurals and spellings such as off-by-one for offbyone. Empty
    when the slug is neutral."""
    words = _slug_words(slug)
    echoes: set[str] = set()
    for name in names:
        name_words = _slug_words(name)
        for mine, theirs in ((words, name_words), (name_words, words)):
            joined = "".join(theirs)
            echoes.update(w for w in mine
                          if w in theirs or (len(w) >= 3 and w in joined))
    return sorted(echoes)


def check_case_json(case_dir: Path) -> None:
    name = case_dir.name
    try:
        meta = _meta(case_dir)
    except (OSError, ValueError) as e:
        pytest.fail(f"{name}: case.json cannot be read: {e}", pytrace=False)
    _require(isinstance(meta, dict), f"{name}: case.json is not a JSON object")

    issue = meta.get("issue")
    _require(isinstance(issue, str) and issue.strip(),
             f"{name}: case.json has no issue text")
    _require(PLACEHOLDER not in issue,
             f"{name}: the issue is still the {PLACEHOLDER} placeholder that "
             "eval/tools/obfuscate.py writes; replace it with a behaviour-only "
             "issue written by hand")
    m = ISSUE_RE.match(issue)
    _require(m, f"{name}: the issue is not in the Issue.to_task() format: "
                "'Resolve GitHub issue #<n> in repository eval/<slug>.', a blank "
                "line, 'Title: <title>', a blank line, 'Issue description:' and "
                f"the body. It starts: {issue[:120]!r}")
    twin_of = meta.get("twin_of")
    names = [name] + ([twin_of] if isinstance(twin_of, str) and twin_of else [])
    echoes = slug_echoes(m["repo"], names)
    _require(not echoes,
             f"{name}: the issue's repository eval/{m['repo']} echoes "
             f"{' and '.join(names)} ({', '.join(echoes)}). Every agent reads "
             "that line, and a case's directory name often names its bug or "
             "its trap: use a neutral slug that shares no word with it, such "
             f"as eval/case-{m['number']}")

    expect = meta.get("expect_files")
    _require(isinstance(expect, list) and expect
             and all(isinstance(p, str) and p for p in expect),
             f"{name}: expect_files must be a non-empty list of repo-relative paths")
    for p in expect:
        rel = Path(p)
        _require(not rel.is_absolute() and ".." not in rel.parts,
                 f"{name}: expect_files entry {p!r} is not a repo-relative path")
        _require((case_dir / "repo" / rel).is_file()
                 or (case_dir / "reference" / rel).is_file(),
                 f"{name}: expect_files entry {p!r} is in neither repo/ nor reference/")

    if "twin_of" in meta:
        _require(isinstance(twin_of, str) and twin_of and twin_of != name
                 and (case_dir.parent / twin_of / "case.json").is_file(),
                 f"{name}: twin_of {twin_of!r} names no other case in "
                 f"{case_dir.parent}")
    if "twin_differences" in meta:
        differences = meta["twin_differences"]
        _require("twin_of" in meta and isinstance(differences, str)
                 and differences.strip(),
                 f"{name}: twin_differences belongs to a twin (a case with "
                 "twin_of) and says, as text, how its tests differ from its "
                 "original's")

    _require((case_dir / "repo").is_dir(), f"{name}: no repo/ directory")
    hidden = [rel for rel in _files(case_dir / "hidden_tests")
              if rel.suffix == ".py" and rel.name.startswith("test")]
    _require(hidden, f"{name}: hidden_tests/ holds no test files")
    misnamed = [rel.as_posix() for rel in hidden
                if not rel.name.startswith("test_hidden_")]
    _require(not misnamed,
             f"{name}: hidden test files must be named test_hidden_*.py: {misnamed}")


def check_reference(case_dir: Path) -> None:
    name = case_dir.name
    ref = case_dir / "reference"
    _require(ref.is_dir(),
             f"{name}: no reference/ directory. Add the corrected versions of "
             "the files the fix changes, at their repo/ paths, so these checks "
             "can show that the hidden tests pass on a correct fix")
    files = _files(ref)
    _require(files, f"{name}: reference/ is empty")
    try:
        expect = {Path(p).as_posix() for p in _meta(case_dir).get("expect_files") or []}
    except (OSError, ValueError, TypeError):
        expect = set()
    for rel in files:
        repo_file = case_dir / "repo" / rel
        if repo_file.is_file():
            _require(repo_file.read_bytes() != (ref / rel).read_bytes(),
                     f"{name}: reference/{rel.as_posix()} is identical to "
                     f"repo/{rel.as_posix()}; reference/ holds only the files "
                     "the fix changes")
        _require(rel.as_posix() in expect,
                 f"{name}: reference/{rel.as_posix()} is not listed in "
                 "expect_files, the files the fix should touch")


def _require_reference(case: EvalCase) -> None:
    _require((_case_dir(case) / "reference").is_dir(),
             f"{case.name}: no reference/ directory, so nothing shows that the "
             "hidden tests can pass; add the corrected files under reference/")


# Names a twin cannot avoid: keywords, builtins, standard-library modules
# and the methods of the built-in types.
_UNAVOIDABLE = (
    frozenset(keyword.kwlist) | frozenset(dir(builtins))
    | frozenset(sys.stdlib_module_names)
    | frozenset(a for t in (object, str, bytes, int, float, complex, bool,
                            list, tuple, dict, set, frozenset) for a in dir(t))
)
# Names pytest and unittest give a meaning to, which a twin's tests keep:
# the hooks, and the fixtures pytest provides (tests ask for them by name).
_TEST_HOOKS = frozenset({
    "setup", "teardown", "setup_module", "teardown_module", "setup_class",
    "teardown_class", "setup_method", "teardown_method", "setup_function",
    "teardown_function", "setUp", "tearDown", "setUpClass", "tearDownClass",
    "setUpModule", "tearDownModule",
})
_PYTEST_FIXTURES = frozenset({
    "cache", "capfd", "capfdbinary", "caplog", "capsys", "capsysbinary",
    "doctest_namespace", "monkeypatch", "pytestconfig", "pytester",
    "record_property", "record_testsuite_property", "record_xml_attribute",
    "recwarn", "request", "testdir", "tmp_path", "tmp_path_factory", "tmpdir",
    "tmpdir_factory",
})


def _bound_names(tree: ast.Module, case_modules: set[str]) -> set[str]:
    """Every name a file binds: variables, parameters, the attributes it
    sets (except on what it imports from outside the case, such as
    sys.dont_write_bytecode), and the names of except clauses, import
    aliases and match captures."""
    outside: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            outside.update(a.asname or a.name.split(".")[0] for a in node.names
                           if a.name.split(".")[0] not in case_modules)
        elif (isinstance(node, ast.ImportFrom) and not node.level
              and (node.module or "").split(".")[0] not in case_modules):
            outside.update(a.asname or a.name for a in node.names)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            base = node.value
            while isinstance(base, ast.Attribute):
                base = base.value
            if not (isinstance(base, ast.Name) and base.id in outside):
                names.add(node.attr)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            names.update([node.name] if node.name else [])
        elif isinstance(node, ast.alias) and node.asname:
            names.add(node.asname)
    return names


def defined_names(repo: Path) -> set[str]:
    """The names of a repo/ that a twin of it may not use: its module,
    package, function and class names, and the compound names it binds
    (snake_case, ALL_CAPS or camelCase variables, parameters and
    attributes, as eval.tools.obfuscate.is_compound tells them). Plain
    words it binds, such as task or day, stay allowed, as do the names
    every Python program or pytest suite shares."""
    files = [rel for rel in _files(repo) if rel.suffix == ".py"]
    modules = {rel.stem for rel in files} | {p for rel in files for p in rel.parts[:-1]}
    names: set[str] = set()
    for rel in files:
        names.update(rel.parts[:-1])
        if rel.stem not in ("__init__", "__main__", "conftest"):
            names.add(rel.stem)
        tree = ast.parse((repo / rel).read_text(encoding="utf-8"), filename=str(rel))
        names.update(node.name for node in ast.walk(tree) if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
        names.update(n for n in _bound_names(tree, modules)
                     if is_compound(n) and n not in _PYTEST_FIXTURES)
    return {n for n in names if n not in _UNAVOIDABLE and n not in _TEST_HOOKS
            and not n.startswith("pytest_")
            and not (n.startswith("__") and n.endswith("__"))}


def twin_leaks(original_repo: Path, twin_repo: Path, issue: str) -> list[str]:
    """Where the twin's repo/ (file names and contents) or issue uses a name
    the original's repo/ defines, as a whole word. Of the issue, only what a
    person writes counts: the repository slug, the title, the labels and the
    body, not the fixed words of the format around them."""
    names = defined_names(original_repo)
    if not names:
        return []
    word = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(map(re.escape, sorted(names)))
                      + r")(?![A-Za-z0-9_])")
    leaks: list[str] = []

    def scan(label: str, text: str, numbered: bool = True) -> None:
        for lineno, line in enumerate(text.splitlines(), 1):
            where = f"{label}:{lineno}" if numbered else label
            leaks.extend(f"{m.group(1)!r} in {where}" for m in word.finditer(line))

    for rel in _files(twin_repo):
        leaks.extend(f"{m.group(1)!r} in the file name repo/{rel.as_posix()}"
                     for m in word.finditer(rel.as_posix()))
        scan(f"repo/{rel.as_posix()}",
             (twin_repo / rel).read_text(encoding="utf-8", errors="replace"))

    m = ISSUE_RE.match(issue)
    if m is None:       # test_case_layout reports the format
        scan("the issue", issue)
        return leaks
    slug = m["repo"]
    in_slug = {w.group(1) for w in word.finditer(slug)}
    in_slug |= {part for part in re.split(r"[-_.]", slug) if part in names}
    leaks.extend(f"{n!r} in the issue's repository slug" for n in sorted(in_slug))
    scan("the issue title", m["title"], numbered=False)
    if m["labels"]:
        scan("the issue labels", m["labels"], numbered=False)
    scan("the issue body", m["body"])
    return leaks


# ─────────────────────────────────────────────────────────────────────────────
# Test runs, shared by the tests of one case
# ─────────────────────────────────────────────────────────────────────────────

_RUNS: dict[str, dict[str, tuple[int, str]]] = {}


def _run(case: EvalCase, overlay: str | None, suite: str) -> tuple[int, str]:
    """One pytest run in a fresh workspace, built and run as the harness
    does: hidden tests through _run_hidden_tests, the repo's own suite
    through run_test_suite (run_case's baseline)."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _init_workspace(case, Path(tmp).resolve())
        if overlay:
            _overlay(_case_dir(case) / overlay, ws)
        if suite == "hidden":
            return _run_hidden_tests(case, ws)
        return run_test_suite(ws)


def _runs(case: EvalCase) -> dict[str, tuple[int, str]]:
    if case.name not in _RUNS:
        d = _case_dir(case)
        jobs = {"buggy/repo": (None, "repo"), "buggy/hidden": (None, "hidden")}
        if (d / "reference").is_dir():
            jobs["reference/repo"] = ("reference", "repo")
            jobs["reference/hidden"] = ("reference", "hidden")
        if (d / "naive_fix").is_dir():
            jobs["naive_fix/hidden"] = ("naive_fix", "hidden")
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = {k: pool.submit(_run, case, *v) for k, v in jobs.items()}
            _RUNS[case.name] = {k: f.result() for k, f in futures.items()}
    return _RUNS[case.name]


def _require_runnable(case: EvalCase) -> None:
    _require(case.repo_dir.is_dir() and case.hidden_tests_dir.is_dir(),
             f"{case.name}: a case needs both repo/ and hidden_tests/")


_OUTCOMES = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)\b")
_DURATION = re.compile(r" in \d+(?:\.\d+)?s\b")


def outcome_counts(output: str) -> dict[str, int]:
    """The test counts on pytest's summary line, such as {'failed': 5,
    'passed': 1}; empty when the output has none (the run timed out, could
    not start or collected no test)."""
    for line in reversed(output.splitlines()):
        found = _OUTCOMES.findall(line)
        if found and _DURATION.search(line):
            return {("error" if kind.startswith("error") else kind): int(n)
                    for n, kind in found}
    return {}


def behaviour_differences(original: dict[str, tuple[int, str]],
                          twin: dict[str, tuple[int, str]],
                          strict: bool = True) -> list[str]:
    """How a twin's runs differ from its original's: a run only one of them
    has, another exit code, or (when strict) other test counts."""
    def counts(out: str) -> str:
        found = outcome_counts(out)
        return ", ".join(f"{n} {k}" for k, n in sorted(found.items())) or "no summary"

    found = []
    for job in sorted(set(original) | set(twin)):
        if job not in twin or job not in original:
            found.append(f"{job}: only the {'original' if job in original else 'twin'} "
                         "has this run (a twin has reference/ and naive_fix/ "
                         "exactly when its original does)")
            continue
        (o_code, o_out), (t_code, t_out) = original[job], twin[job]
        if o_code != t_code or (strict and outcome_counts(o_out) != outcome_counts(t_out)):
            found.append(f"{job}: the original exits {o_code} ({counts(o_out)}), "
                         f"the twin {t_code} ({counts(t_out)})")
    return found


# ─────────────────────────────────────────────────────────────────────────────
# The tests
# ─────────────────────────────────────────────────────────────────────────────

def test_every_case_directory_loads():
    """A directory without case.json is silently skipped by discover_cases(),
    and a case.json it cannot parse stops the whole harness."""
    _require(CASES_DIR.is_dir(), f"no cases directory at {CASES_DIR}")
    problems = []
    for d in sorted(CASES_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        if not (d / "case.json").is_file():
            problems.append(f"{d.name}: no case.json, so the harness skips it")
            continue
        try:
            EvalCase.load(d)
        except Exception as e:
            problems.append(f"{d.name}: EvalCase.load() fails: {e!r}")
    if DISCOVERY_ERROR is not None:
        problems.append(f"discover_cases() fails: {DISCOVERY_ERROR!r}")
    _require(not problems, "\n".join(problems))
    _require(CASES, "discover_cases() found no case")


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_case_layout(case):
    check_case_json(_case_dir(case))


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_reference_overlay(case):
    check_reference(_case_dir(case))


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_repo_tests_pass_on_buggy_code(case):
    _require_runnable(case)
    code, out = _runs(case)["buggy/repo"]
    note = " (no tests collected)" if code == 5 else ""
    _require(code == 0, f"{case.name}: the repo's own tests must pass on the "
                        f"buggy code; pytest exited {code}{note}:\n{out[-1500:]}")


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_hidden_tests_fail_on_buggy_code(case):
    _require_runnable(case)
    code, out = _runs(case)["buggy/hidden"]
    _require(code != 0, f"{case.name}: the hidden tests pass on the buggy code, "
                        f"so the case measures nothing:\n{out}")


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_hidden_tests_pass_with_reference(case):
    _require_runnable(case)
    _require_reference(case)
    code, out = _runs(case)["reference/hidden"]
    _require(code == 0, f"{case.name}: the hidden tests fail with reference/ "
                        f"overlaid (exit {code}), so no fix can resolve the "
                        f"case:\n{out}")


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_repo_tests_pass_with_reference(case):
    _require_runnable(case)
    _require_reference(case)
    code, out = _runs(case)["reference/repo"]
    _require(code == 0, f"{case.name}: the repo's own tests fail with "
                        f"reference/ overlaid (exit {code}):\n{out[-1500:]}")


NAIVE = [c for c in CASES if (_case_dir(c) / "naive_fix").is_dir()]


@pytest.mark.parametrize("case", NAIVE, ids=_ids(NAIVE))
def test_naive_fix_fails_hidden_tests(case):
    _require_runnable(case)
    d = _case_dir(case)
    changed = [rel for rel in _files(d / "naive_fix")
               if not (d / "repo" / rel).is_file()
               or (d / "repo" / rel).read_bytes() != (d / "naive_fix" / rel).read_bytes()]
    _require(changed, f"{case.name}: naive_fix/ changes no repo/ file")
    code, out = _runs(case)["naive_fix/hidden"]
    _require(code != 0, f"{case.name}: the hidden tests pass with naive_fix/ "
                        f"overlaid, so they do not catch the tempting wrong "
                        f"fix:\n{out}")


def _twin_of(case: EvalCase) -> str | None:
    try:
        return _meta(_case_dir(case)).get("twin_of")
    except (OSError, ValueError, AttributeError):
        return None


TWINS = [c for c in CASES if _twin_of(c)]
BY_NAME = {c.name: c for c in CASES}


@pytest.mark.parametrize("case", TWINS, ids=_ids(TWINS))
def test_twin_shares_no_names_with_original(case):
    d = _case_dir(case)
    original = d.parent / _twin_of(case)
    _require((original / "repo").is_dir(),
             f"{case.name}: twin_of names {original.name}, which has no repo/")
    leaks = twin_leaks(original / "repo", d / "repo", case.issue)
    _require(not leaks, f"{case.name} uses names that its original "
                        f"{original.name} defines:\n  " + "\n  ".join(leaks))


@pytest.mark.parametrize("case", TWINS, ids=_ids(TWINS))
def test_twin_behaves_like_its_original(case):
    original = BY_NAME.get(_twin_of(case))
    _require(original is not None,
             f"{case.name}: twin_of {_twin_of(case)!r} names no case")
    _require_runnable(case)
    _require_runnable(original)
    loose = _meta(_case_dir(case)).get("twin_differences")
    found = behaviour_differences(_runs(original), _runs(case), strict=not loose)
    hint = ("" if loose else
            "\nA twin keeps its original's tests, test for test, so the counts "
            "match. If this one differs by design, say how in case.json "
            "\"twin_differences\"; exit codes are still compared.")
    _require(not found, f"{case.name} does not behave like its original "
                        f"{original.name}:\n  " + "\n  ".join(found) + hint)


# ── the checks themselves, on made-up cases ─────────────────────────────────

def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _issue(slug: str, title: str = "Pages go missing",
           body: str = "The last page is lost.", number: int = 9) -> str:
    return (f"Resolve GitHub issue #{number} in repository eval/{slug}.\n\n"
            f"Title: {title}\n\nIssue description:\n{body}")


def test_a_case_without_reference_fails_with_a_clear_message(tmp_path):
    case_dir = tmp_path / "no-reference"
    _write(case_dir, {
        "case.json": json.dumps({"issue": "x", "expect_files": ["m.py"]}),
        "repo/m.py": "X = 1\n",
        "hidden_tests/test_hidden_m.py": "def test_x():\n    pass\n",
    })
    with pytest.raises(pytest.fail.Exception,
                       match=r"no-reference: no reference/ directory"):
        check_reference(case_dir)


def test_a_reference_file_missing_from_expect_files_is_named(tmp_path):
    case_dir = tmp_path / "unlisted"
    _write(case_dir, {
        "case.json": json.dumps({"issue": "x", "expect_files": ["m.py"]}),
        "repo/m.py": "X = 1\n",
        "reference/m.py": "X = 2\n",
        "reference/helper.py": "Y = 1\n",
    })
    with pytest.raises(pytest.fail.Exception,
                       match=r"reference/helper.py is not listed in expect_files"):
        check_reference(case_dir)


def test_the_slug_must_not_echo_the_case_directory(tmp_path):
    case_dir = tmp_path / "regression-trap"
    files = {
        "repo/m.py": "X = 1\n",
        "hidden_tests/test_hidden_m.py": "def test_x():\n    pass\n",
    }
    for slug in ("regression-trap", "trap-3", "hotel-regressions"):
        files["case.json"] = json.dumps({"issue": _issue(slug, number=3),
                                         "expect_files": ["m.py"]})
        _write(case_dir, files)
        with pytest.raises(pytest.fail.Exception,
                           match=r"echoes regression-trap \(.*such as eval/case-3"):
            check_case_json(case_dir)
    files["case.json"] = json.dumps({"issue": _issue("case-3", number=3),
                                     "expect_files": ["m.py"]})
    _write(case_dir, files)
    check_case_json(case_dir)


def test_slug_echoes():
    assert slug_echoes("pagination-obfuscated",
                       ["pagination-obfuscated", "pagination-offbyone"]) == [
        "obfuscated", "pagination"]
    assert slug_echoes("off-by-one", ["pagination-offbyone"]) == ["off", "offbyone", "one"]
    assert slug_echoes("Traps", ["regression-trap"]) == ["trap"]
    assert slug_echoes("label-printer", ["ticket-labels"]) == ["label"]
    for neutral in ("case-14", "helpdesk", "billing", "listkit"):
        assert slug_echoes(neutral, ["ticket-labels", "pagination-offbyone",
                                     "cross-module-bug", "regression-trap"]) == []


def test_twin_check_reports_every_leaked_name(tmp_path):
    original, twin = tmp_path / "orig" / "repo", tmp_path / "twin" / "repo"
    _write(original, {
        "paginator.py": "PAGE_LIMIT = 50\n\n\ndef paginate(items, page_size):\n"
                        "    return [items]\n\n\nclass Pager:\n    def pages(self):\n"
                        "        self.lastPage = 0\n        return 0\n",
        "test_paginator.py": "def test_even_split(tmp_path):\n    pass\n",
    })
    _write(twin, {
        "zq_core.py": "def zq1(aa, page_size):\n    # paginate in batches\n"
                      "    return [aa][:PAGE_LIMIT]\n\n\nclass Zq:\n    def zq2(self):\n"
                      "        self.lastPage = 0\n        return 0\n",
        "test_zq.py": "def test_zq_even(tmp_path):\n    pass\n",
    })
    issue = _issue("paginator-app", title="Pager drops items", body="The items vanish.")
    assert twin_leaks(original, twin, issue) == [
        "'page_size' in repo/zq_core.py:1",
        "'paginate' in repo/zq_core.py:2",
        "'PAGE_LIMIT' in repo/zq_core.py:3",
        "'lastPage' in repo/zq_core.py:8",
        "'paginator' in the issue's repository slug",
        "'Pager' in the issue title",
    ]
    # Plain words the original binds (items) and pytest's fixtures
    # (tmp_path) are allowed; a twin without the leaked names passes.
    (twin / "zq_core.py").write_text(
        "def zq1(aa, bb):\n    return [aa][:50]\n", encoding="utf-8")
    assert twin_leaks(original, twin, _issue("case-9", title="Batches drop items",
                                             body="The items vanish.")) == []


def test_twin_check_ignores_the_fixed_words_of_the_issue(tmp_path):
    """'Resolve GitHub issue #<n> in repository ...' and 'Issue
    description:' come with every issue, so an original that defines
    Issue, description or repository leaves its twin a passable issue."""
    original, twin = tmp_path / "orig" / "repo", tmp_path / "twin" / "repo"
    _write(original, {"tracker.py": "class Issue:\n    def description(self):\n"
                                    "        return ''\n\n\ndef repository():\n"
                                    "    return None\n"})
    _write(twin, {"zq.py": "class Zq:\n    pass\n"})
    assert twin_leaks(original, twin, _issue("case-4")) == []
    assert twin_leaks(original, twin, _issue("case-4", body="The Issue is lost.")) == [
        "'Issue' in the issue body:1"]


def test_outcome_counts_reads_the_summary_line():
    assert outcome_counts("..F\nFAILED t.py::test_x - assert 1 == 2\n"
                          "1 failed, 2 passed in 0.05s\n") == {"failed": 1, "passed": 2}
    assert outcome_counts("E\n2 errors in 0.01s") == {"error": 2}
    assert outcome_counts("3 passed, 1 warning in 1.20s") == {"passed": 3}
    assert outcome_counts("assert '2 passed' == x\nhidden tests timed out after 120s") == {}


def test_behaviour_differences():
    original = {"buggy/hidden": (1, "5 failed, 1 passed in 0.10s"),
                "reference/hidden": (0, "6 passed in 0.10s")}
    dropped = {"buggy/hidden": (1, "1 failed, 1 passed in 0.10s"),
               "reference/hidden": (0, "2 passed in 0.10s")}
    assert behaviour_differences(original, dict(original)) == []
    assert behaviour_differences(original, dropped) == [
        "buggy/hidden: the original exits 1 (5 failed, 1 passed), "
        "the twin 1 (1 failed, 1 passed)",
        "reference/hidden: the original exits 0 (6 passed), the twin 0 (2 passed)",
    ]
    assert behaviour_differences(original, dropped, strict=False) == []
    assert behaviour_differences(original, {"buggy/hidden": (0, "6 passed in 0.1s")},
                                 strict=False) == [
        "buggy/hidden: the original exits 1 (5 failed, 1 passed), the twin 0 (6 passed)",
        "reference/hidden: only the original has this run (a twin has "
        "reference/ and naive_fix/ exactly when its original does)",
    ]
