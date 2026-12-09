"""
agent/repomap.py
A ranked structural map of the repository — context that does not depend on
semantic similarity or on anyone having chosen good names.

Why this exists (see docs/retrieval.md): dense retrieval answers "what text
looks like this query", which fails exactly when identifiers are meaningless
and the meaning sits past the embedder's window. Structure doesn't care what
things are called: a function referenced from eleven files is important whether
it is named `paginate` or `zorblat`. This module gives the Planner and Coder a
token-budgeted "table of contents" of the repo, ranked by that structure —
the same idea as Aider's repo map (tree-sitter tags + personalized PageRank),
built here on the standard library alone:

    1. For every .py file, extract DEFINITIONS (functions, classes, methods,
       module constants) and REFERENCES (names used) with `ast`.
    2. Build a directed graph: file A --[refs symbol defined in B]--> file B.
    3. Rank files with personalized PageRank. The personalization vector
       boosts files the issue text actually mentions (by filename or by a
       symbol defined there), so the map leans toward the task at hand.
    4. Render the top files with their definition signatures, best-first
       by rank, cut to a token budget.

No embeddings, no network, no tree-sitter dependency — `ast` only, so the map
costs milliseconds and can never fail for infrastructure reasons. Python-only
for now, unlike semantic chunking, which `agent/languages.py` extends to other
languages: the map reads only .py files, so a repo with no parseable Python
gets an empty map.

Standalone usage:
    from agent.repomap import build_repo_map
    print(build_repo_map("/path/to/repo", mention_text=issue_text))

Offline self-test:  python -m agent.repomap [repo]
"""

from __future__ import annotations

import ast
import logging
import math
import os
import re
from pathlib import Path

log = logging.getLogger("agent.repomap")

# Same junk-dir skip list as retrieval.walk_py_files, duplicated here so this
# module stays stdlib-only (importing agent.retrieval pulls in the embedding
# stack, which the map must never depend on).
_SKIP_DIRS = {
    '.venv', 'venv', 'env', '.env', 'virtualenv', '.virtualenv',
    '__pycache__', 'dist', 'build', '.eggs', 'eggs',
    '.git', '.hg', '.svn',
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.tox', 'htmlcov',
    'node_modules', '.chroma', '.embedding_cache',
}

# Names too generic to carry a cross-file signal: referencing `main` or `run`
# says nothing about which file matters.
_STOP_NAMES = {
    'self', 'cls', 'main', 'run', 'test', 'setup', 'get', 'set', 'init',
    '__init__', '__main__', 'args', 'kwargs', 'data', 'result', 'value',
}

_DAMPING = 0.85
_ITERATIONS = 40
_CHARS_PER_TOKEN = 3.5


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


def _walk_py(root: str):
    # Symlinked files are skipped, as is anything that resolves outside root:
    # git stores symlinks and code that ran in the workspace can make them, so
    # one can point at any file the worker can read (retrieval._inside does
    # the same; os.walk does not follow symlinked directories). So is anything
    # but a regular file: such code can also leave a FIFO, and opening one
    # blocks until something writes to it.
    root_real = os.path.realpath(root)
    prefix = root_real.rstrip(os.sep) + os.sep
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS
                       and not os.path.exists(os.path.join(dirpath, d, 'pyvenv.cfg'))]
        for fname in sorted(filenames):
            fpath = os.path.join(dirpath, fname)
            if (fname.endswith('.py') and not os.path.islink(fpath)
                    and os.path.isfile(fpath)
                    and os.path.realpath(fpath).startswith(prefix)):
                yield fpath


def _signature(node: ast.AST) -> str:
    """One-line signature for a def/class — what a reader needs to know the
    file's surface, without any body."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = []
        a = node.args
        args += [x.arg for x in a.posonlyargs] + [x.arg for x in a.args]
        if a.vararg:
            args.append('*' + a.vararg.arg)
        args += [x.arg for x in a.kwonlyargs]
        if a.kwarg:
            args.append('**' + a.kwarg.arg)
        prefix = 'async def' if isinstance(node, ast.AsyncFunctionDef) else 'def'
        return f"{prefix} {node.name}({', '.join(args)})"
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(b) for b in node.bases] if node.bases else []
        return f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
    return ''


class _FileTags:
    """Definitions and references extracted from one file."""

    def __init__(self) -> None:
        self.defs: list[str] = []        # rendered signatures, in file order
        self.def_names: set[str] = set() # names defined here (incl. constants)
        self.refs: dict[str, int] = {}   # name -> use count


def _extract(path: str) -> _FileTags | None:
    tags = _FileTags()
    try:
        source = Path(path).read_bytes().decode('utf-8', 'replace')
        tree = ast.parse(source)
    except (OSError, SyntaxError, ValueError) as e:
        log.debug("repomap: skipping %s: %s", path, e)
        return None

    for node in tree.body:
        # Unwrap nothing: ast keeps decorators on the node itself.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            tags.defs.append(_signature(node))
            tags.def_names.add(node.name)
        elif isinstance(node, ast.ClassDef):
            tags.defs.append(_signature(node))
            tags.def_names.add(node.name)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    tags.defs.append('    ' + _signature(child))
                    tags.def_names.add(child.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    tags.defs.append(t.id + ' = …')
                    tags.def_names.add(t.id)

    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.id
        elif isinstance(node, ast.Attribute):
            name = node.attr
        if name and name not in _STOP_NAMES and len(name) > 2:
            tags.refs[name] = tags.refs.get(name, 0) + 1

    return tags


def _pagerank(graph: dict[str, dict[str, float]], nodes: list[str],
              personalization: dict[str, float]) -> dict[str, float]:
    """Personalized PageRank by power iteration. `graph[a][b]` is the edge
    weight a→b. Dangling mass and the teleport term both follow the
    personalization vector, so mentioned files pull rank toward themselves."""
    n = len(nodes)
    if n == 0:
        return {}
    p_total = sum(personalization.values()) or 1.0
    p = {f: personalization.get(f, 0.0) / p_total for f in nodes}
    if sum(p.values()) == 0:            # no mentions → uniform teleport
        p = {f: 1.0 / n for f in nodes}

    out_weight = {a: sum(edges.values()) for a, edges in graph.items()}
    rank = {f: 1.0 / n for f in nodes}
    for _ in range(_ITERATIONS):
        nxt = {f: (1.0 - _DAMPING) * p[f] for f in nodes}
        dangling = 0.0
        for a in nodes:
            edges = graph.get(a)
            if not edges or out_weight.get(a, 0) == 0:
                dangling += rank[a]
                continue
            ow = out_weight[a]
            for b, w in edges.items():
                nxt[b] += _DAMPING * rank[a] * (w / ow)
        if dangling:
            for f in nodes:
                nxt[f] += _DAMPING * dangling * p[f]
        rank = nxt
    return rank


def build_repo_map(root: str | Path, mention_text: str = '',
                   token_budget: int = 1500) -> str:
    """Return the ranked, token-budgeted structural map of `root`.

    `mention_text` (usually the issue text) personalizes the ranking: files
    whose name or defined symbols appear in it are boosted, and importance
    flows from there along the reference graph — so the map surfaces the code
    the task is *about* plus the code structurally entangled with it.

    Returns '' when the repo has no parseable Python, never raises.
    """
    root = str(Path(root).resolve())
    tags: dict[str, _FileTags] = {}
    for fpath in _walk_py(root):
        t = _extract(fpath)
        if t is not None and (t.defs or t.refs):
            tags[os.path.relpath(fpath, root)] = t
    if not tags:
        return ''

    # Who defines each name (a name defined in many files carries less signal).
    definers: dict[str, list[str]] = {}
    for f, t in tags.items():
        for name in t.def_names:
            definers.setdefault(name, []).append(f)

    graph: dict[str, dict[str, float]] = {}
    for f, t in tags.items():
        for name, count in t.refs.items():
            owners = definers.get(name)
            if not owners or len(owners) > 5:
                continue
            for owner in owners:
                if owner == f:
                    continue
                w = math.sqrt(count) / len(owners)
                graph.setdefault(f, {})[owner] = graph.get(f, {}).get(owner, 0.0) + w

    # Personalization: mentioned by filename, or by a symbol defined there.
    mention_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", mention_text or ''))
    personalization: dict[str, float] = {}
    for f, t in tags.items():
        score = 0.0
        base = os.path.basename(f)
        if base in (mention_text or '') or base[:-3] in mention_tokens:
            score += 10.0
        hits = len(t.def_names & mention_tokens)
        score += 2.0 * hits
        if score:
            personalization[f] = score

    rank = _pagerank(graph, list(tags.keys()), personalization)

    # Render, best first, under the budget. Every file shows at least its
    # path; definitions are included while they fit.
    lines: list[str] = []
    used = 0
    for f in sorted(tags, key=lambda x: rank.get(x, 0.0), reverse=True):
        entry = [f"{f}:"] + [f"  {d}" for d in tags[f].defs[:40]]
        block = '\n'.join(entry) + '\n'
        cost = _estimate_tokens(block)
        if used + cost > token_budget:
            header_cost = _estimate_tokens(f + ':\n')
            if used + header_cost <= token_budget:
                lines.append(f + ':')
                used += header_cost
                continue
            break
        lines.append('\n'.join(entry))
        used += cost
    return '\n'.join(lines)


# ─────────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.INFO)
    target = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent.parent)
    mention = sys.argv[2] if len(sys.argv) > 2 else ''
    out = build_repo_map(target, mention_text=mention, token_budget=1500)
    print(out or '(no parseable Python found)')
    print(f"\n≈{_estimate_tokens(out)} tokens")
