"""
agent/localize.py
Deterministic issue localization — exact locations before any model guesses.

A GitHub issue often *contains* its own localization: a Python traceback names
file and line outright, and backticked identifiers (`paginate()`, `MAX_STEPS`)
can be grepped to their definition sites. Both signals are exact, free, and —
unlike semantic retrieval — completely indifferent to how well anything is
named. The Planner should see them before it sees anything ranked by
similarity (docs/retrieval.md describes this trust order).

    extract_locations(issue_text, workspace) -> str

returns a short "KNOWN LOCATIONS" block (or '' when the issue carries no
signal), built from:

  1. Traceback frames:  File "x/y.py", line 42  — kept when the file exists
     in the workspace, under the rules the identifier grep's walk applies:
     no '..', no symlink, nothing outside the workspace or under .git
     (deepest frames last, which is where the fault usually is, so ordering
     is preserved).
  2. Quoted identifiers: `backticked_names`, bare foo() calls, and dotted
     names mentioned in the text — each grepped (pure Python, no subprocess)
     to its definition line (`def name` / `class name` / `name =`).

Standard library only. Never raises; best-effort by design.

Offline self-test:  python -m agent.localize
"""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

log = logging.getLogger("agent.localize")

_MAX_FILES_SCANNED = 2000
_MAX_FILE_BYTES = 1_000_000
_MAX_LINES_OUT = 20

_SKIP_DIRS = {
    '.venv', 'venv', 'env', '.env', '__pycache__', '.git', 'node_modules',
    'dist', 'build', '.mypy_cache', '.pytest_cache', '.tox',
    '.chroma', '.embedding_cache',
}

# File "path", line N[, in name]
_TRACEBACK_RE = re.compile(r'File "(?P<path>[^"]+)", line (?P<line>\d+)(?:, in (?P<fn>\S+))?')

# `identifier` or `identifier()` in backticks; bare identifier() in prose.
_BACKTICK_RE = re.compile(r'`([A-Za-z_][A-Za-z0-9_.]*)\(?\)?`')
_CALL_RE = re.compile(r'\b([a-z_][A-Za-z0-9_]{3,})\(\)')

# Definition-site patterns for a given name.
def _def_patterns(name: str) -> list[re.Pattern]:
    esc = re.escape(name)
    return [
        re.compile(rf'^\s*(?:async\s+)?def\s+{esc}\s*\('),
        re.compile(rf'^\s*class\s+{esc}\b'),
        re.compile(rf'^{esc}\s*(?::[^=]+)?=\s'),      # module-level assignment
    ]


def _iter_py_files(root: Path):
    # Symlinked files are skipped, as is anything that resolves outside root:
    # git stores symlinks and code that ran in the workspace can make them, so
    # one can point at any file the worker can read (os.walk does not follow
    # symlinked directories). So is anything but a regular file: such code can
    # also leave a FIFO, and opening one blocks until something writes to it.
    root_real = Path(os.path.realpath(root))
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fname in sorted(filenames):
            if not fname.endswith('.py'):
                continue
            path = Path(dirpath) / fname
            if (path.is_symlink() or not path.is_file()
                    or not path.resolve().is_relative_to(root_real)):
                continue
            seen += 1
            if seen > _MAX_FILES_SCANNED:
                return
            yield path


def _inside(real: Path, root_real: Path) -> bool:
    """True if the real path `real` lies inside root_real, outside any .git
    (in any letter case)."""
    return (real.is_relative_to(root_real)
            and not any(part.lower() == '.git' for part in real.relative_to(root_real).parts))


# Opened without following a symlink in the last component, without blocking
# and without leaking into a child.
_OPEN_FLAGS = (getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
               | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOCTTY', 0)
               | getattr(os, 'O_BINARY', 0))
try:                                        # the device of the procfs at /proc
    _PROC_DEV = os.stat('/proc/self').st_dev
except OSError:                             # no /proc (not Linux)
    _PROC_DEV = None


def _read_checked(path: Path, root_real: Path) -> bytes | None:
    """The bytes of `path`, or None unless the file actually opened is a
    regular file of at most _MAX_FILE_BYTES inside root_real, and not on
    the procfs mounted at /proc. The walk checked the path, but code still
    running in the workspace (a process a host-side test run left behind)
    can swap in a FIFO since, which would block a plain open for good, or a
    directory symlink out of it. procfs is recognised by its device, because
    the path the kernel reports for the opened file is the one in the mount
    namespace it was reached through: through another namespace, with
    procfs bound inside the workspace there, the worker's own /proc files
    would pass the path check."""
    fd = os.open(path, os.O_RDONLY | _OPEN_FLAGS)
    with os.fdopen(fd, 'rb') as fh:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE_BYTES
                or (_PROC_DEV is not None and st.st_dev == _PROC_DEV)):
            return None
        try:
            real = Path(os.readlink(f'/proc/self/fd/{fd}'))
        except OSError:
            if os.path.isdir('/proc/self/fd'):
                return None
            real = None                     # no /proc (not Linux): the walk's checks only
        if real is not None and not _inside(real, root_real):
            return None
        data = fh.read(_MAX_FILE_BYTES + 1)
    return data if len(data) <= _MAX_FILE_BYTES else None


def _traceback_file(root: Path, rel: Path) -> bool:
    """True if `rel`, a path from the issue's traceback, names a regular file
    in the workspace `root` under the rules _iter_py_files applies: no '..'
    and no absolute path (either would reach outside), not a symlink,
    resolving inside root and not under .git. The block that lists it goes
    into the Planner's prompt and may reach the issue thread, so a file
    outside the workspace must not be listed: that would tell whoever wrote
    the issue which paths exist on the worker."""
    if rel.is_absolute() or '..' in rel.parts:
        return False
    path = root / rel
    try:
        return (path.is_file() and not path.is_symlink()
                and _inside(path.resolve(), Path(os.path.realpath(root))))
    except (OSError, ValueError, RuntimeError):    # e.g. a NUL byte, a symlink loop
        return False


def _find_definitions(name: str, root: Path) -> list[str]:
    """`relpath:line` of each definition site for `name` (capped)."""
    short = name.rsplit('.', 1)[-1]        # Class.method → method
    patterns = _def_patterns(short)
    hits: list[str] = []
    root_real = Path(os.path.realpath(root))
    for f in _iter_py_files(root):
        try:
            data = _read_checked(f, root_real)
        except OSError:
            continue
        if data is None:
            continue
        text = data.decode('utf-8', 'replace')
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(p.search(line) for p in patterns):
                hits.append(f"{f.relative_to(root).as_posix()}:{lineno}")
                if len(hits) >= 5:
                    return hits
    return hits


def extract_locations(issue_text: str, workspace: str | Path) -> str:
    """Build the KNOWN LOCATIONS block from the issue text. '' when the issue
    carries no exact signal. Never raises."""
    if not issue_text or not str(issue_text).strip():
        return ''
    try:
        root = Path(workspace).resolve()
        lines: list[str] = []

        # 1. Traceback frames that exist in this workspace.
        for m in _TRACEBACK_RE.finditer(issue_text):
            raw = m.group('path')
            # Tracebacks carry the reporter's absolute paths; match by suffix.
            candidate = None
            parts = Path(raw.replace('\\', '/')).parts
            for take in range(min(4, len(parts)), 0, -1):
                rel = Path(*parts[-take:])
                if _traceback_file(root, rel):
                    candidate = rel.as_posix()
                    break
            if candidate:
                fn = f" (in {m.group('fn')})" if m.group('fn') else ''
                entry = f"- {candidate}:{m.group('line')}{fn} — from the issue's traceback"
                if entry not in lines:
                    lines.append(entry)

        # 2. Identifiers the issue names explicitly → their definition sites.
        names: list[str] = []
        for rx in (_BACKTICK_RE, _CALL_RE):
            for m in rx.finditer(issue_text):
                n = m.group(1)
                if n not in names:
                    names.append(n)
        for name in names[:8]:
            for hit in _find_definitions(name, root):
                entry = f"- {hit} — defines `{name}` (named in the issue)"
                if entry not in lines:
                    lines.append(entry)

        if not lines:
            return ''
        return ("=== KNOWN LOCATIONS (exact, extracted from the issue — "
                "check these first) ===\n" + '\n'.join(lines[:_MAX_LINES_OUT]))
    except Exception as e:                  # localization must never hurt a run
        log.warning("localization failed (non-fatal): %s", e)
        return ''


# ─────────────────────────────────────────────────────────────────────────────

def _selftest() -> int:
    import tempfile
    failures = []

    def check(name, cond):
        print(f"  [{'ok  ' if cond else 'FAIL'}] {name}")
        if not cond:
            failures.append(name)

    print("agent/localize.py self-test\n")
    with tempfile.TemporaryDirectory() as d:
        ws = Path(d)
        (ws / "pkg").mkdir()
        (ws / "pkg" / "paginator.py").write_text(
            "LIMIT = 10\n\ndef paginate(items, size):\n    return []\n")

        issue = (
            'Crash when paging:\n'
            '  File "/home/alice/project/pkg/paginator.py", line 3, in paginate\n'
            'Also `LIMIT` seems wrong and paginate() drops items.'
        )
        out = extract_locations(issue, ws)
        check("traceback frame located", "pkg/paginator.py:3" in out)
        check("backticked constant located", "defines `LIMIT`" in out)
        check("bare call located", "defines `paginate`" in out)
        check("empty issue → empty", extract_locations("", ws) == '')
        check("no-signal issue → empty",
              extract_locations("something is broken somewhere", ws) == '')

    print()
    if failures:
        print(f"SELF-TEST FAILED: {failures}")
        return 1
    print("self-test OK")
    return 0


if __name__ == '__main__':
    raise SystemExit(_selftest())
