"""
eval/tools/obfuscate.py
Make a meaningless-name twin of an eval case.

Experiment E3 (docs/evaluation.md) asks how much the pipeline loses when a
repository's names stop saying what its code does. A twin keeps a case's bug,
tests and structure and replaces every name the case chose:

    python -m eval.tools.obfuscate eval/cases/<case> eval/cases/<twin>
        [--seed N] [--mapping FILE] [--keep NAME]... [--no-verify] [--force]

It reads the Python files of repo/, hidden_tests/, reference/ and naive_fix/
and gives all four one mapping. It works on the AST, so the twin parses, and
it is deterministic: the same case and seed give the same twin, byte for byte.

  * Renamed: the case's own modules (files and packages), functions,
    classes, methods, parameters, local and global variables, and the
    attributes its own classes define, at every use in the code: imports,
    and keyword arguments to the case's own callables.
  * Data (string literals, the keywords of dict(...) and str.format(...),
    which become keys, and the files that are not Python, with their names)
    changes only where a word can refer to the code: a module, function,
    class or attribute name, which can reach run-time strings (__name__, a
    dataclass repr, an import path), or a compound name (snake_case,
    ALL_CAPS, camelCase), which prose never uses. So an error message that
    names a parameter page_size changes with it, and a test that matches
    the message still matches it, but a plain word that is only a local
    variable or a parameter is left alone: {"title": title} keeps its key,
    "Returned item" its item, and tasks.txt its name. Strings that name code
    follow every rename: parametrize argnames, the name given to getattr,
    setattr, hasattr and delattr (monkeypatch's too), pytest.fixture(name=)
    and the entries of __all__.
  * Kept: builtins, keywords, dunder and _sunder_ names, self and cls,
    single-letter names (they hide nothing), pytest's fixtures and hooks,
    and whatever comes from outside the case (the standard library, pytest),
    with its attributes and keyword arguments. A name the case defines that
    is also used on objects from outside the case, such as a pop() method
    beside list.pop() or a dict subclass's get(), is kept as well, since
    renaming it could change behaviour. Kept names are listed with their
    reason; --keep NAME keeps any other name.
  * The pytest prefixes stay (test_, test_hidden_, Test), so the tests are
    still collected, and test_<module>.py follows its module's new name.
    New names keep the relative order of names of the same shape
    (lower-case, Capitalized or ALL_CAPS, with the same prefix, such as
    test_ or a leading underscore), so sorting names of one shape gives the
    same order. A list that mixes shapes, such as an __all__ holding a class
    and a constant, may sort differently in the twin (every ALL_CAPS name
    sorts before every Capitalized one); verification reports it.
  * Docstrings and comments are dropped: they leak names.

case.json gets "twin_of" (the original's directory name), the renamed
expect_files, and a TODO(obfuscate) placeholder instead of the issue: a
behaviour-only issue, with a neutral repository slug, has to be written by a
person, and tests/test_eval_cases.py fails until it is. OUT_DIR must not
exist or be empty; --force replaces it only when it holds an unfinished twin
of the same case, whose issue and notes are still the placeholders. A
finished twin, a twin of another case or anything else is never replaced:
delete it by hand if it is meant to go.

The mapping (files, names, kept names with reasons, the string literals that
were rewritten, renamed names still visible in the twin, for example as the
attribute of a library object, and the local and parameter names left as
data) is printed to stdout as JSON, or written with --mapping to a file
outside the twin. Then, unless --no-verify is given, the original's and the
twin's tests run side by side, the hidden tests and the repo's own, on the
buggy code and with reference/ and naive_fix/ overlaid. Every test must pass
or fail in the twin exactly as it does in the original.

Exit status: 0 when the twin was written, and verified unless --no-verify
was given; 1 when verification found a difference (the twin is written
all the same); 2 when the input or the output location is unusable, for
example an existing directory that --force may not replace.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import importlib
import io
import itertools
import json
import keyword
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

PARTS = ("repo", "hidden_tests", "reference", "naive_fix")
OVERLAYS = ("reference", "naive_fix")
PLACEHOLDER = "TODO(obfuscate)"
HIDDEN_DIR = "_eval_hidden"     # where eval/harness.py copies hidden_tests/
TEST_TIMEOUT = 120              # seconds per pytest run, as in the harness

_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".git"})
_SPECIAL_MODULES = frozenset({"__init__", "__main__", "conftest"})
_CONVENTIONAL = frozenset({"self", "cls", "_"})
_HOOKS = frozenset({
    "setup", "teardown", "setup_module", "teardown_module", "setup_class",
    "teardown_class", "setup_method", "teardown_method", "setup_function",
    "teardown_function", "setUp", "tearDown", "setUpClass", "tearDownClass",
    "setUpModule", "tearDownModule",
})
_BUILTINS = frozenset(dir(builtins))
_COMMON_TYPE_ATTRS = frozenset(
    a for t in (object, str, bytes, bytearray, int, float, complex, bool,
                list, tuple, dict, set, frozenset) for a in dir(t))
# Calls and attributes that hand back an object the case put in (an element
# of a container, the exception pytest.raises caught) rather than a library
# object, so an attribute read from the result may be one the case defines.
_PASS_THROUGH = frozenset({
    "max", "min", "next", "getattr", "copy", "deepcopy", "replace", "reduce",
    "choice", "get", "pop", "popitem", "popleft", "setdefault", "heappop",
    "heappushpop", "heapreplace", "result",
})
_PASS_THROUGH_ATTRS = frozenset({"value", "__wrapped__", "__self__",
                                 "__cause__", "__context__"})
_LITERALS = (ast.Constant, ast.JoinedStr, ast.List, ast.Tuple, ast.Set,
             ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp,
             ast.GeneratorExp, ast.Lambda, ast.Compare)
_WORD = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")
_CONSONANTS = "bcdfghjklmnpqrstvwxz"
_TEST_MODULE_PREFIXES = ("test_hidden_", "test_")
_SECRET_MARKERS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "PASSWD",
                   "CREDENTIAL", "PRIVATE")
# Calls whose string arguments name code rather than hold data, with the
# positions (or keywords) of those arguments. monkeypatch's setattr and
# delattr also take the target as one "module.name" string, in position 0.
_CODE_STRING_ARGS = {
    "getattr": (1,), "hasattr": (1,), "setattr": (1,), "delattr": (1,),
    "parametrize": (0, "argnames"), "fixture": ("name",),
}

# Where a value comes from, as far as the source shows: a library object
# (builtins, the standard library, pytest), the case's own code, or unknown.
EXT, CASE, UNKNOWN = "ext", "case", "unknown"


class ObfuscateError(Exception):
    """A problem with the input or the output location (exit status 2)."""


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name[:2] == name[-2:] == "__"


def _is_sunder(name: str) -> bool:
    return (len(name) > 2 and name[0] == name[-1] == "_"
            and name[1] != "_" and name[-2] != "_")


def _files(root: Path) -> list[Path]:
    """Every file under root, relative to it, without caches."""
    if not root.is_dir():
        return []
    return sorted(
        p.relative_to(root) for p in root.rglob("*")
        if p.is_file() and p.suffix != ".pyc"
        and not _CACHE_DIRS & set(p.relative_to(root).parts))


def _merge(a: str, b: str) -> str:
    return a if a == b else UNKNOWN


def _decorator_name(node: ast.expr) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _argnames(decorator: ast.expr) -> set[str]:
    """The argnames of a @pytest.mark.parametrize(...) decorator."""
    if not (isinstance(decorator, ast.Call) and decorator.args
            and _decorator_name(decorator) == "parametrize"):
        return set()
    first = decorator.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return {n.strip() for n in first.value.split(",") if n.strip()}
    if isinstance(first, (ast.List, ast.Tuple)):
        return {e.value for e in first.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return set()


def is_compound(name: str) -> bool:
    """snake_case, ALL_CAPS or camelCase: a name prose never uses, so in a
    string it refers to the code. tests/test_eval_cases.py forbids the
    compound names an original binds in its twin, by the same rule."""
    core = name.strip("_")
    return ("_" in core or (core.isupper() and len(core) > 1)
            or re.search(r"[a-z][A-Z]", core) is not None)


def _code_strings(node: ast.expr | None) -> list[ast.Constant]:
    """The string constants of an argument that names code: the argument
    itself, or the items of a list or tuple of names."""
    items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
    return [e for e in items
            if isinstance(e, ast.Constant) and isinstance(e.value, str)]


def _target_names(node: ast.expr) -> list[str]:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        return [n for e in node.elts for n in _target_names(e)]
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return []


def _all_args(args: ast.arguments) -> list[ast.arg]:
    extra = [a for a in (args.vararg, args.kwarg) if a is not None]
    return args.posonlyargs + args.args + args.kwonlyargs + extra


def _scope_nodes(body: list[ast.stmt]):
    """The nodes of a block, in source order, without the bodies of nested
    functions, classes and lambdas (the nested definitions themselves are
    yielded, so their names can be bound)."""
    stack = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _strip_docstrings(tree: ast.Module) -> None:
    """Drop every bare string statement: docstrings and string 'comments'."""
    for node in list(ast.walk(tree)):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if not isinstance(block, list):
                continue
            kept = [s for s in block if not (
                isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                and isinstance(s.value.value, str))]
            if not kept and name == "body" and not isinstance(node, ast.Module):
                kept = [ast.Pass()]
            setattr(node, name, kept)


_CONTINUATION = re.compile(r"(else|finally)\s*:|(elif|except)\b")


def _format(code: str) -> str:
    """ast.unparse() output with PEP 8 blank lines: two around top-level
    definitions, one before nested ones and around a block of imports, none
    after a block's header. (unparse writes no multi-line strings once
    docstrings are gone, so the lines can be handled one by one.)"""
    out: list[str] = []
    for line in code.split("\n"):
        stripped = line.lstrip()
        prev = next((p for p in reversed(out) if p.strip()), None)
        if stripped and prev is not None:
            indent = len(line) - len(stripped)
            prev_indent = len(prev) - len(prev.lstrip())
            is_def = stripped.startswith(("def ", "async def ", "class ", "@"))
            is_import = indent == 0 and stripped.startswith(("import ", "from "))
            prev_import = prev_indent == 0 and prev.startswith(("import ", "from "))
            if prev.endswith(":") or prev.lstrip().startswith("@"):
                want = 0        # a block's first line, or the decorated def
            elif (indent == 0 and (is_def or prev_indent > 0)
                    and not _CONTINUATION.match(stripped)):
                want = 2
            elif is_def:
                want = 1
            elif indent == 0 and prev_indent == 0 and is_import != prev_import:
                want = 1
            else:
                want = None     # as unparse wrote it
            if want is not None:
                while out and not out[-1].strip():
                    out.pop()
                out.extend([""] * want)
        out.append(line)
    return "\n".join(out).rstrip("\n") + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# Reading the case
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _Source:
    part: str               # repo | hidden_tests | reference | naive_fix
    rel: Path               # path inside the part
    raw: bytes
    tree: ast.Module | None = None      # None for a file that is not Python

    @property
    def label(self) -> str:
        return f"{self.part}/{self.rel.as_posix()}"

    @property
    def is_test_module(self) -> bool:
        stem = self.rel.stem
        return self.tree is not None and (
            stem.startswith("test") or stem.endswith("_test") or stem == "conftest")


def _load_sources(case_dir: Path) -> list[_Source]:
    sources = []
    for part in PARTS:
        root = case_dir / part
        for rel in _files(root):
            src = _Source(part, rel, (root / rel).read_bytes())
            if rel.suffix == ".py":
                try:
                    src.tree = ast.parse(src.raw, filename=src.label)
                except SyntaxError as e:
                    raise ObfuscateError(f"{src.label} does not parse: {e}") from e
                _strip_docstrings(src.tree)
            sources.append(src)
    return sources


# ─────────────────────────────────────────────────────────────────────────────
# Analysis: which names the case defines, and where each name is safe to
# rename
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _Facts:
    modules: set[str] = field(default_factory=set)      # module and package names
    classes: set[str] = field(default_factory=set)
    functions: set[str] = field(default_factory=set)    # methods and fixtures too
    fixtures: set[str] = field(default_factory=set)     # @pytest.fixture functions
    bound: set[str] = field(default_factory=set)        # every name the case binds
    attrs: set[str] = field(default_factory=set)        # attributes the case defines
    ext_names: set[str] = field(default_factory=set)    # bound by imports from outside
    ext_attr_uses: set[str] = field(default_factory=set)      # read off library objects
    unknown_attr_uses: set[str] = field(default_factory=set)  # read off unknown objects
    module_attr_uses: set[str] = field(default_factory=set)   # read off case modules
    pytest_params: set[str] = field(default_factory=set)      # fixtures pytest provides
    library_attrs: set[str] = field(default_factory=set)      # of library base classes
    overrides: dict[str, str] = field(default_factory=dict)   # attr -> library base

    def is_case_import(self, module: str | None, level: int) -> bool:
        return level > 0 or bool(module) and module.split(".")[0] in self.modules


class _Scope:
    def __init__(self, kind: str, name: str = "", case_base: bool = False):
        self.kind = kind            # module | class | function
        self.name = name
        self.case_base = case_base  # a class with a base the case defines
        self.names: dict[str, str] = {}     # name -> origin
        self.globals: set[str] = set()


class _Analyzer(ast.NodeVisitor):
    """One file, scope by scope. Records the names the case binds and the
    attributes it defines, and marks each attribute access with the origin
    of its receiver and each call with how its keyword arguments rename."""

    def __init__(self, facts: _Facts, src: _Source):
        self.f = facts
        self.src = src
        self.scopes: list[_Scope] = []
        self.classes: list[_Scope] = []
        self.module_aliases: set[str] = set()   # names bound to case modules
        self.imports: dict[str, tuple[str, str]] = {}   # bound name -> (module, attr)

    # ── where a value comes from ────────────────────────────────────────────

    def lookup(self, name: str) -> str:
        for depth, scope in enumerate(reversed(self.scopes)):
            if scope.kind == "class" and depth:
                continue            # a class body is not visible to its methods
            if name in scope.globals:
                break
            if name in scope.names:
                return scope.names[name]
        module = self.scopes[0]
        if name in module.names:
            return module.names[name]
        return EXT if name in _BUILTINS else UNKNOWN

    def origin(self, node: ast.expr | None) -> str:
        if node is None:
            return UNKNOWN
        if isinstance(node, _LITERALS):
            return EXT
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute):
            base = self.origin(node.value)
            if base == EXT:
                return UNKNOWN if node.attr in _PASS_THROUGH_ATTRS else EXT
            if base == CASE and node.attr in self.f.classes:
                return CASE
            return UNKNOWN
        if isinstance(node, ast.Call):
            return self._call_origin(node)
        if isinstance(node, ast.BinOp) and isinstance(node.left, (ast.Constant, ast.JoinedStr)):
            return EXT
        if isinstance(node, ast.NamedExpr):
            return self.origin(node.value)
        return UNKNOWN

    def _call_origin(self, node: ast.Call) -> str:
        func = node.func
        if isinstance(func, ast.Name) and self.lookup(func.id) == EXT:
            if func.id == "super" and not node.args:
                return CASE if self.classes and self.classes[-1].case_base else EXT
            if func.id == "type" and len(node.args) == 1:
                return CASE if self.origin(node.args[0]) == CASE else UNKNOWN
        name = (func.id if isinstance(func, ast.Name)
                else func.attr if isinstance(func, ast.Attribute) else None)
        callee = self.origin(func)
        if callee == EXT:
            return UNKNOWN if name in _PASS_THROUGH else EXT
        if callee == CASE and (name in self.f.classes or name == "cls"):
            return CASE
        return UNKNOWN

    # ── binding, scope by scope ─────────────────────────────────────────────

    def _bind(self, scope: _Scope, name: str, origin: str) -> None:
        if name in scope.globals:
            scope = self.scopes[0]
        scope.names[name] = (_merge(scope.names[name], origin)
                             if name in scope.names else origin)

    def _bind_target(self, scope: _Scope, target: ast.expr, origin: str) -> None:
        if isinstance(target, ast.Name):
            self._bind(scope, target.id, origin)
        else:
            for name in _target_names(target):
                self._bind(scope, name, UNKNOWN)

    def _handler_origin(self, node: ast.expr | None) -> str:
        if node is None:
            return EXT
        if isinstance(node, ast.Tuple):
            origins = {self.origin(e) for e in node.elts}
            return origins.pop() if len(origins) == 1 else UNKNOWN
        return self.origin(node)

    def prescan(self, scope: _Scope, body: list[ast.stmt]) -> None:
        """Bind what a scope assigns, in source order, with its origin."""
        for node in _scope_nodes(body):
            if isinstance(node, ast.Global):
                scope.globals.update(node.names)
            elif isinstance(node, ast.Assign):
                origin = self.origin(node.value)
                for target in node.targets:
                    self._bind_target(scope, target, origin)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._bind_target(scope, node.target, self.origin(node.value))
            elif isinstance(node, (ast.AugAssign, ast.For, ast.AsyncFor,
                                   ast.comprehension)):
                self._bind_target(scope, node.target, UNKNOWN)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind_target(scope, item.optional_vars,
                                          self.origin(item.context_expr))
            elif isinstance(node, ast.NamedExpr):
                self._bind_target(scope, node.target, self.origin(node.value))
            elif isinstance(node, ast.ExceptHandler) and node.name:
                self._bind(scope, node.name, self._handler_origin(node.type))
            elif isinstance(node, ast.Import):
                for a in node.names:
                    name = a.asname or a.name.split(".")[0]
                    case = self.f.is_case_import(a.name, 0)
                    self._bind(scope, name, CASE if case else EXT)
                    if case:
                        self.module_aliases.add(name)
                    else:
                        self.imports[name] = (a.name if a.asname else name, "")
            elif isinstance(node, ast.ImportFrom):
                case = self.f.is_case_import(node.module, node.level)
                for a in node.names:
                    if a.name == "*":
                        continue
                    name = a.asname or a.name
                    self._bind(scope, name, CASE if case else EXT)
                    if case and a.name in self.f.modules:
                        self.module_aliases.add(name)
                    elif not case:
                        self.imports[name] = (node.module or "", a.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._bind(scope, node.name, CASE)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                self._bind(scope, node.name, UNKNOWN)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                self._bind(scope, node.rest, UNKNOWN)

    def _resolve(self, node: ast.expr):
        """The library object a base-class expression names, or None."""
        dotted = []
        while isinstance(node, ast.Attribute):
            dotted.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        head = node.id
        try:
            if head in self.imports:
                module, attr = self.imports[head]
                obj = importlib.import_module(module)
                if attr:
                    obj = (getattr(obj, attr, None)
                           or importlib.import_module(f"{module}.{attr}"))
            elif head in _BUILTINS:
                obj = getattr(builtins, head)
            else:
                return None
            for attr in reversed(dotted):
                obj = getattr(obj, attr)
        except Exception:
            return None
        return obj

    # ── visitors ────────────────────────────────────────────────────────────

    def visit_Module(self, node: ast.Module) -> None:
        scope = _Scope("module")
        self.scopes.append(scope)
        self.prescan(scope, node.body)
        self.generic_visit(node)
        self.scopes.pop()

    def _visit_signature(self, args: ast.arguments) -> None:
        """Annotations and defaults belong to the enclosing scope."""
        for a in _all_args(args):
            if a.annotation is not None:
                self.visit(a.annotation)
        for default in args.defaults + [d for d in args.kw_defaults if d is not None]:
            self.visit(default)

    def visit_FunctionDef(self, node) -> None:
        outer = self.scopes[-1]
        self.f.bound.add(node.name)
        if outer.kind == "class":
            self.f.attrs.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_signature(node.args)
        if node.returns is not None:
            self.visit(node.returns)

        params = [a.arg for a in _all_args(node.args)]
        provided = set()
        if self.src.is_test_module and self._is_test_or_fixture(node, outer):
            from_case = set(self.f.fixtures) | _CONVENTIONAL
            for decorator in node.decorator_list:
                from_case |= _argnames(decorator)
            provided = {p for p in params if p not in from_case}
            self.f.pytest_params |= provided
        self.f.bound.update(p for p in params if p not in provided)

        scope = _Scope("function", node.name)
        for p in params:
            scope.names[p] = UNKNOWN
        positional = node.args.posonlyargs + node.args.args
        static = any(_decorator_name(d) == "staticmethod" for d in node.decorator_list)
        if outer.kind == "class" and positional and not static:
            scope.names[positional[0].arg] = CASE     # self, or cls
        self.scopes.append(scope)
        self.prescan(scope, node.body)
        for stmt in node.body:
            self.visit(stmt)
        self.scopes.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _is_test_or_fixture(self, node, outer: _Scope) -> bool:
        if any(_decorator_name(d) == "fixture" for d in node.decorator_list):
            return True
        if not node.name.startswith("test"):
            return False
        return outer.kind == "module" or (outer.kind == "class"
                                          and outer.name.startswith("Test"))

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_signature(node.args)
        scope = _Scope("function")
        for a in _all_args(node.args):
            scope.names[a.arg] = UNKNOWN
            self.f.bound.add(a.arg)
        self.scopes.append(scope)
        self.visit(node.body)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        outer = self.scopes[-1]
        self.f.bound.add(node.name)
        if outer.kind == "class":
            self.f.attrs.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        library_bases, case_base = [], False
        for base in node.bases:
            self.visit(base)
            origin = self.origin(base)
            if origin == EXT:
                library_bases.append(base)
            elif origin == CASE:
                case_base = True
        for kw in node.keywords:
            self.visit(kw.value)

        scope = _Scope("class", node.name, case_base)
        self.scopes.append(scope)
        self.classes.append(scope)
        self.prescan(scope, node.body)
        members = set(scope.names) | {
            s.target.id for s in node.body
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)}
        self.f.attrs |= members
        base_attrs: set[str] = set()
        for base in library_bases:
            obj = self._resolve(base)
            if obj is None:
                base_attrs |= _COMMON_TYPE_ATTRS
                continue
            base_attrs |= set(dir(obj))
            try:
                import enum
                if isinstance(obj, type) and issubclass(obj, enum.Enum):
                    base_attrs |= {"name", "value"}
            except TypeError:
                pass
        self.f.library_attrs |= base_attrs
        if library_bases:
            label = ", ".join(ast.unparse(b) for b in library_bases)
            for member in sorted(members & base_attrs):
                if not _is_dunder(member):
                    self.f.overrides.setdefault(member, label)
        for stmt in node.body:
            self.visit(stmt)
        self.classes.pop()
        self.scopes.pop()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.f.bound.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        recv = self.origin(node.value)
        node._ob_recv = recv
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            if recv != EXT:
                self.f.attrs.add(node.attr)
        elif recv == EXT:
            self.f.ext_attr_uses.add(node.attr)
        elif recv == UNKNOWN:
            self.f.unknown_attr_uses.add(node.attr)
        elif isinstance(node.value, ast.Name) and node.value.id in self.module_aliases:
            self.f.module_attr_uses.add(node.attr)

    def visit_Call(self, node: ast.Call) -> None:
        self.generic_visit(node)
        func = node.func
        if isinstance(func, ast.Name) and func.id == "dict" and self.lookup("dict") == EXT:
            policy = "data"             # dict(key=...) makes string keys
        elif isinstance(func, ast.Attribute) and func.attr == "format" \
                and self.origin(func.value) != CASE:
            policy = "data"             # "{field}".format(field=...)
        elif isinstance(func, ast.Attribute):
            policy = "keep" if self.origin(func.value) == EXT else "method"
            node._ob_method = func.attr
        else:
            policy = "keep" if self.origin(func) == EXT else "rename"
        node._ob_kw = policy

        name = _decorator_name(node)
        slots = _CODE_STRING_ARGS.get(name, ())
        if name in ("setattr", "delattr") and node.args and _code_strings(node.args[0]):
            slots = (0,)        # monkeypatch.setattr("module.name", value)
        for slot in slots:
            if isinstance(slot, int):
                arg = node.args[slot] if slot < len(node.args) else None
            else:
                arg = next((kw.value for kw in node.keywords if kw.arg == slot), None)
            for const in _code_strings(arg):
                const._ob_code = True

    def visit_Assign(self, node) -> None:
        """The entries of __all__ name code."""
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            for const in _code_strings(node.value):
                const._ob_code = True
        self.generic_visit(node)

    visit_AugAssign = visit_AnnAssign = visit_Assign

    def visit_Import(self, node: ast.Import) -> None:
        self.f.bound.update(a.asname for a in node.names if a.asname)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.f.bound.update(a.asname for a in node.names if a.asname)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.f.bound.add(node.name)
        self.generic_visit(node)

    def _visit_named_pattern(self, node) -> None:
        if node.name:
            self.f.bound.add(node.name)
        self.generic_visit(node)

    visit_MatchAs = visit_MatchStar = _visit_named_pattern

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self.f.bound.add(node.rest)
        self.generic_visit(node)

    def _visit_type_param(self, node) -> None:
        self.f.bound.add(node.name)
        self.generic_visit(node)

    visit_TypeVar = visit_ParamSpec = visit_TypeVarTuple = _visit_type_param


def _analyze(sources: list[_Source]) -> _Facts:
    facts = _Facts()
    python = [s for s in sources if s.tree is not None]
    for src in python:
        if src.rel.stem not in _SPECIAL_MODULES:
            facts.modules.add(src.rel.stem)
        if src.rel.name == "__init__.py":
            facts.modules.update(src.rel.parts[:-1])
    for src in python:
        for node in ast.walk(src.tree):
            if isinstance(node, ast.ClassDef):
                facts.classes.add(node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                facts.functions.add(node.name)
                if any(_decorator_name(d) == "fixture" for d in node.decorator_list):
                    facts.fixtures.add(node.name)
            elif isinstance(node, ast.Import):
                facts.ext_names.update(
                    a.name.split(".")[0] for a in node.names
                    if not a.asname and not facts.is_case_import(a.name, 0))
            elif isinstance(node, ast.ImportFrom) \
                    and not facts.is_case_import(node.module, node.level):
                facts.ext_names.update(a.name for a in node.names
                                       if a.name != "*" and not a.asname)
    for src in python:
        _Analyzer(facts, src).visit(src.tree)
    facts.attrs |= facts.module_attr_uses & facts.bound
    return facts


def _keep_reason(name: str, facts: _Facts, keep: set[str]) -> str | None:
    """Why a name the case defines must stay as it is, or None."""
    if name in keep:
        return "kept with --keep"
    if _is_sunder(name):
        return "a _sunder_ name (an enum or library hook)"
    if name in _HOOKS or name.startswith("pytest_"):
        return "a test-framework hook"
    if name in facts.pytest_params:
        return "pytest provides a fixture of this name"
    if name in _BUILTINS:
        return "shadows a builtin"
    if name in facts.ext_names:
        return "also imported from outside the case"
    if len(name) == 1:
        return "a single letter: it hides nothing"
    if name in facts.overrides:
        return f"overrides an attribute of {facts.overrides[name]}"
    if (name in facts.attrs and name in facts.unknown_attr_uses
            and (name in _COMMON_TYPE_ATTRS or name in facts.ext_attr_uses
                 or name in facts.library_attrs)):
        return ("also the name of an attribute of built-in or library objects, "
                "read where the object's origin is unknown")
    return None


# ─────────────────────────────────────────────────────────────────────────────
# New names
# ─────────────────────────────────────────────────────────────────────────────

def _style(name: str, core: str) -> str:
    """A new name with the old one's shape: leading underscores, the pytest
    prefixes and suffix, ALL_CAPS and Capitalized."""
    lead = name[:len(name) - len(name.lstrip("_"))]
    body = name[len(lead):]
    for prefix in ("test_hidden_", "test_"):
        if body.startswith(prefix):
            return lead + prefix + core
    if body.startswith("test"):
        return lead + "test" + core
    if body.startswith("Test"):
        return lead + "Test" + core.capitalize()
    if body.endswith("_test"):
        return lead + core + "_test"
    if body.isupper():
        return lead + core.upper()
    if body[:1].isupper():
        return lead + core.capitalize()
    return lead + core


def _new_names(renamed: list[str], modules: set[str], seed: int,
               taken: set[str]) -> dict[str, str]:
    rng = random.Random(seed)
    used: set[str] = set()

    def fresh() -> str:
        for attempt in itertools.count():
            length = 3 + attempt // 2000
            core = "z" + "".join(rng.choice(_CONSONANTS) for _ in range(length))
            if core not in used and not {core, core.upper(), core.capitalize()} & taken:
                used.add(core)
                return core
        raise AssertionError("unreachable")

    def follows(name: str) -> tuple[str, str] | None:
        """(prefix, module) for a test module named after a renamed module."""
        if name in modules:
            for prefix in _TEST_MODULE_PREFIXES:
                rest = name[len(prefix):]
                if name.startswith(prefix) and rest in modules and rest in renamed_set:
                    return prefix, rest
        return None

    renamed_set = set(renamed)
    cores: dict[str, str] = {}
    names: dict[str, str] = {}
    # The cores go out in sorted order, so names of one shape (and prefix)
    # sort as the originals did. Across shapes the order can change: every
    # new name starts with z or Z, and at the second letter an ALL_CAPS name
    # has a capital, which sorts before the lower-case letter of a
    # Capitalized one, whatever the originals' order.
    own = [name for name in renamed if follows(name) is None]
    for name, core in zip(own, sorted(fresh() for _ in own)):
        cores[name] = core
        names[name] = _style(name, core)
    for name in renamed:
        pair = follows(name)
        if pair is not None:
            names[name] = pair[0] + cores[pair[1]]
    return names


# ─────────────────────────────────────────────────────────────────────────────
# Rewriting
# ─────────────────────────────────────────────────────────────────────────────

def _data_names(names: dict[str, str], facts: _Facts) -> dict[str, str]:
    """The renames that also apply to data (see the module docstring): those
    of modules, functions, classes and attributes, and of compound names."""
    code = facts.modules | facts.classes | facts.functions | facts.attrs
    return {old: new for old, new in names.items()
            if old in code or is_compound(old)}


class _Rewriter(ast.NodeTransformer):
    def __init__(self, names: dict[str, str], data: dict[str, str],
                 facts: _Facts, label: str):
        self.names = names      # every rename, for the code
        self.data = data        # the renames that also apply to data
        self.facts = facts
        self.label = label
        self.rewrites: list[dict] = []

    def _ren(self, name: str) -> str:
        return self.names.get(name, name)

    def _dotted(self, dotted: str) -> str:
        return ".".join(self._ren(p) for p in dotted.split("."))

    def rewrite(self, text: str, lineno: int = 0, glued_left: bool = False,
                glued_right: bool = False, code: bool = False) -> str:
        """Rename whole words inside a string: with every rename when the
        string names code, otherwise with the data renames. In an f-string,
        a word that touches a replacement field ({...}) is part of a longer
        word at run time, so it stays."""
        renames = self.names if code else self.data

        def sub(m: re.Match) -> str:
            word = m.group(0)
            if (glued_left and m.start() == 0) or (glued_right and m.end() == len(text)):
                return word
            return renames.get(word, word)

        new = _WORD.sub(sub, text)
        if new != text:
            self.rewrites.append({"file": self.label, "line": lineno,
                                  "from": text, "to": new})
        return new

    def visit_Name(self, node: ast.Name):
        node.id = self._ren(node.id)
        return node

    def visit_arg(self, node: ast.arg):
        node.arg = self._ren(node.arg)
        return self.generic_visit(node)

    def _visit_def(self, node):
        node.name = self._ren(node.name)
        return self.generic_visit(node)

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _visit_def
    visit_TypeVar = visit_ParamSpec = visit_TypeVarTuple = _visit_def

    def visit_Global(self, node):
        node.names = [self._ren(n) for n in node.names]
        return node

    visit_Nonlocal = visit_Global

    def _visit_named(self, node):
        if node.name:
            node.name = self._ren(node.name)
        return self.generic_visit(node)

    visit_ExceptHandler = visit_MatchAs = visit_MatchStar = _visit_named

    def visit_MatchMapping(self, node: ast.MatchMapping):
        if node.rest:
            node.rest = self._ren(node.rest)
        return self.generic_visit(node)

    def visit_MatchClass(self, node: ast.MatchClass):
        node.kwd_attrs = [self._ren(a) if a in self.facts.attrs else a
                          for a in node.kwd_attrs]
        return self.generic_visit(node)

    def visit_Import(self, node: ast.Import):
        for a in node.names:
            if self.facts.is_case_import(a.name, 0):
                a.name = self._dotted(a.name)
            if a.asname:
                a.asname = self._ren(a.asname)
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom):
        case = self.facts.is_case_import(node.module, node.level)
        if case and node.module:
            node.module = self._dotted(node.module)
        for a in node.names:
            if case and a.name != "*":
                a.name = self._ren(a.name)
            if a.asname:
                a.asname = self._ren(a.asname)
        return node

    def visit_Attribute(self, node: ast.Attribute):
        self.generic_visit(node)
        if getattr(node, "_ob_recv", UNKNOWN) != EXT and node.attr in self.facts.attrs:
            node.attr = self._ren(node.attr)
        return node

    def visit_Call(self, node: ast.Call):
        policy = getattr(node, "_ob_kw", "keep")
        if policy == "method":
            policy = "rename" if getattr(node, "_ob_method", None) in self.facts.attrs else "keep"
        self.generic_visit(node)
        renames = {"rename": self.names, "data": self.data}.get(policy)
        if renames:
            for kw in node.keywords:
                if kw.arg:
                    kw.arg = renames.get(kw.arg, kw.arg)
        return node

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str):
            node.value = self.rewrite(node.value, getattr(node, "lineno", 0),
                                      code=getattr(node, "_ob_code", False))
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr):
        values = node.values
        for i, value in enumerate(values):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                value.value = self.rewrite(
                    value.value, getattr(value, "lineno", getattr(node, "lineno", 0)),
                    glued_left=i > 0 and isinstance(values[i - 1], ast.FormattedValue),
                    glued_right=i + 1 < len(values)
                    and isinstance(values[i + 1], ast.FormattedValue))
            elif isinstance(value, ast.FormattedValue):
                value.value = self.visit(value.value)
                # A format spec ({x:>{width}}) is format mini-language: only
                # its nested replacement fields are code.
                for part in getattr(value.format_spec, "values", []):
                    if isinstance(part, ast.FormattedValue):
                        part.value = self.visit(part.value)
        return node


def _twin_rel(rel: Path, data: dict[str, str]) -> Path:
    """A file's path in the twin. Every part follows the data renames, as
    the strings that name the file do: a module and its packages take their
    new names, and a data file named after a local variable, such as
    tasks.txt, keeps its name."""
    *dirs, leaf = rel.parts
    stem, suffix = Path(leaf).stem, Path(leaf).suffix
    return Path(*(data.get(p, p) for p in dirs), data.get(stem, stem) + suffix)


def _placeholder_issue(twin_name: str, original: str) -> str:
    return (f"{PLACEHOLDER}: write this twin's issue by hand. Describe the "
            "behaviour only, with no function, class, module or file names, "
            "in the format of the other cases: 'Resolve GitHub issue #<n> in "
            "repository eval/<slug>.', a blank line, 'Title: <title>', a "
            "blank line, 'Issue description:' and the body. Every agent reads "
            "the slug, so keep it neutral: no word of "
            f"{twin_name!r} or {original!r} (eval/case-<n> will do). State "
            "every value, exception type and message the hidden tests check.")


# ─────────────────────────────────────────────────────────────────────────────
# The twin
# ─────────────────────────────────────────────────────────────────────────────

def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _check_locations(case_dir: Path, out_dir: Path, force: bool) -> None:
    if not (case_dir / "case.json").is_file():
        raise ObfuscateError(f"{case_dir} has no case.json")
    for part in ("repo", "hidden_tests"):
        if not (case_dir / part).is_dir():
            raise ObfuscateError(f"{case_dir} has no {part}/")
    if _inside(out_dir, case_dir) or _inside(case_dir, out_dir):
        raise ObfuscateError("the twin must be written outside the case, "
                             "and the case may not lie inside it")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        if not force:
            raise ObfuscateError(
                f"{out_dir} exists and is not empty; --force replaces it only "
                f"when it holds an unfinished twin of {case_dir.name}")
        problem = _not_replaceable(case_dir, out_dir)
        if problem:
            raise ObfuscateError(
                f"--force will not replace {out_dir}: {problem}. Delete it "
                "yourself if it is meant to go, or write the twin elsewhere")
        shutil.rmtree(out_dir)


def _not_replaceable(case_dir: Path, out_dir: Path) -> str | None:
    """Why --force may not replace out_dir, or None when it holds an
    unfinished twin of case_dir: a twin this tool wrote whose issue and
    notes are still the placeholders, so no work done by hand is lost."""
    try:
        meta = json.loads((out_dir / "case.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "it has no readable case.json, so it is not a twin this tool wrote"
    if not isinstance(meta, dict) or "twin_of" not in meta:
        return "its case.json has no twin_of, so it is not a twin"
    if meta["twin_of"] != case_dir.name:
        return f"it is a twin of {meta['twin_of']!r}, not of {case_dir.name!r}"
    for key in ("issue", "notes"):
        if not str(meta.get(key, "")).startswith(PLACEHOLDER):
            return (f"{key!r} in its case.json is no longer the {PLACEHOLDER} "
                    "placeholder, so it holds work done by hand")
    return None


def obfuscate_case(case_dir: Path, out_dir: Path, *, seed: int = 0,
                   keep: list[str] | tuple[str, ...] = (), force: bool = False) -> dict:
    """Write the twin of case_dir to out_dir; return the mapping report."""
    case_dir, out_dir = Path(case_dir).resolve(), Path(out_dir).resolve()
    _check_locations(case_dir, out_dir, force)
    try:
        meta = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    except ValueError as e:
        raise ObfuscateError(f"{case_dir / 'case.json'} is not valid JSON: {e}") from e

    sources = _load_sources(case_dir)
    facts = _analyze(sources)
    keep_set = set(keep)
    renamed, kept = [], {}
    for name in sorted(facts.bound | facts.attrs | facts.modules):
        if _is_dunder(name) or name in _CONVENTIONAL:
            continue
        reason = _keep_reason(name, facts, keep_set)
        if reason:
            kept[name] = reason
        else:
            renamed.append(name)

    taken = (_BUILTINS | set(keyword.kwlist) | set(keyword.softkwlist)
             | set(sys.stdlib_module_names) | facts.ext_names)
    for src in sources:
        taken |= set(_WORD.findall(src.raw.decode("utf-8", errors="replace")))
    names = _new_names(renamed, facts.modules, seed, taken)
    data = _data_names(names, facts)

    files: dict[str, str] = {}
    rewrites: list[dict] = []
    for src in sources:
        new_rel = _twin_rel(src.rel, data)
        dest = out_dir / src.part / new_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        rewriter = _Rewriter(names, data, facts, src.label)
        if src.tree is not None:
            code = _format(ast.unparse(rewriter.visit(src.tree)))
            try:
                ast.parse(code)
            except SyntaxError as e:            # a bug in this tool
                raise ObfuscateError(f"rewriting {src.label} broke it: {e}") from e
            dest.write_text(code, encoding="utf-8")
        else:
            try:
                text = src.raw.decode("utf-8")
            except UnicodeDecodeError:
                dest.write_bytes(src.raw)
            else:
                dest.write_text(rewriter.rewrite(text), encoding="utf-8")
        rewrites += rewriter.rewrites
        files[src.label] = f"{src.part}/{new_rel.as_posix()}"

    twin_meta = {
        "issue": _placeholder_issue(out_dir.name, case_dir.name),
        "expect_files": [_twin_rel(Path(p), data).as_posix()
                         for p in meta.get("expect_files") or [] if isinstance(p, str)],
        "notes": (f"{PLACEHOLDER}: obfuscated twin of {case_dir.name} "
                  f"(eval/tools/obfuscate.py, seed {seed}): the same bug and "
                  "tests with meaningless names. Replace the issue with "
                  "behaviour-only text and say here what the case tests."),
        "twin_of": case_dir.name,
    }
    (out_dir / "case.json").write_text(json.dumps(twin_meta, indent=2) + "\n",
                                       encoding="utf-8")

    return {
        "original": case_dir.name,
        "twin": out_dir.name,
        "seed": seed,
        "files": files,
        "names": dict(sorted(names.items())),
        "kept": kept,
        "strings_rewritten": rewrites,
        **_leftovers(out_dir, set(names), set(data)),
    }


def _words(path: Path) -> list[tuple[int, str, bool]]:
    """(line, word, whether it is data) for the words of a twin's file. In
    Python the words of string literals and f-string text, and the keywords
    of dict(...) and str.format(...), are data, and the other identifiers
    are code; a file that is not Python is all data, its name included
    (line 0)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = list(enumerate(text.splitlines(), 1))
    if path.suffix != ".py":
        return [(0, w, True) for w in _WORD.findall(path.name)] + [
            (n, w, True) for n, line in lines for w in _WORD.findall(line)]
    found = []
    try:
        keys = {(kw.lineno, kw.arg) for node in ast.walk(ast.parse(text))
                if isinstance(node, ast.Call) and _decorator_name(node) in ("dict", "format")
                for kw in node.keywords if kw.arg}
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.NAME:
                found.append((tok.start[0], tok.string, (tok.start[0], tok.string) in keys))
            elif tok.type in (tokenize.STRING, tokenize.FSTRING_MIDDLE):
                body = tok.string
                if tok.type == tokenize.STRING:     # without its prefix (b, r, ...)
                    body = body[next(i for i, c in enumerate(body) if c in "'\""):]
                found += [(tok.start[0] + offset, w, True)
                          for offset, line in enumerate(body.split("\n"))
                          for w in _WORD.findall(line)]
    except (tokenize.TokenError, SyntaxError, ValueError):     # not from ast.unparse
        found = [(n, w, False) for n, line in lines for w in _WORD.findall(line)]
    return found


def _leftovers(twin_dir: Path, renamed: set[str], data: set[str]) -> dict[str, list[str]]:
    """Where renamed names are still words of the twin (case.json aside):

    survivors      in the code, as an attribute or keyword argument of a
                   library object that shares a name with something the
                   case defines; or in data where the name should have
                   changed too, such as a word an f-string glues to a value
    kept_as_data   local variable and parameter names left alone on purpose
                   as words of a string, of a data file or of its name
    """
    found: dict[str, set] = {"survivors": set(), "kept_as_data": set()}
    for part in PARTS:
        root = twin_dir / part
        for rel in _files(root):
            for lineno, word, in_data in _words(root / rel):
                if word in renamed:
                    key = "kept_as_data" if in_data and word not in data else "survivors"
                    found[key].add((PARTS.index(part), rel.as_posix(), lineno, word))
    return {key: [f"{PARTS[p]}/{rel}{f':{n}' if n else ' (file name)'}: {w}"
                  for p, rel, n, w in sorted(items)]
            for key, items in found.items()}


# ─────────────────────────────────────────────────────────────────────────────
# Verification: every test passes or fails in the twin as in the original
# ─────────────────────────────────────────────────────────────────────────────

def _test_env() -> dict[str, str]:
    """The environment for test runs, without secret-looking variables (as
    agent.loop._scrubbed_env gives the harness's runs)."""
    return {k: v for k, v in os.environ.items()
            if not any(m in k.upper() for m in _SECRET_MARKERS)}


def _overlay(src: Path, ws: Path) -> None:
    for rel in _files(src):
        dest = ws / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, dest)


def _outcomes(junit: Path) -> dict[tuple[str, str], list[str]]:
    """{(classname, test name without its [params]): outcomes in run order}."""
    groups: dict[tuple[str, str], list[str]] = {}
    try:
        root = ET.parse(junit).getroot()
    except (OSError, ET.ParseError):
        return groups
    kinds = {"failure": "failed", "error": "error", "skipped": "skipped"}
    for case in root.iter("testcase"):
        outcome = next((kinds[c.tag] for c in case if c.tag in kinds), "passed")
        key = (case.get("classname", ""), case.get("name", "").split("[", 1)[0])
        groups.setdefault(key, []).append(outcome)
    return groups


def _run_suite(case_dir: Path, overlay: str | None, suite: str):
    """Run one case directory's hidden tests or repo tests the way the
    harness does (from the workspace root; hidden tests in _eval_hidden/),
    with a JUnit report for per-test outcomes."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp).resolve() / "repo"
        shutil.copytree(case_dir / "repo", ws,
                        ignore=shutil.ignore_patterns(*_CACHE_DIRS))
        if overlay:
            _overlay(case_dir / overlay, ws)
        target = ws
        if suite == "hidden":
            target = ws / HIDDEN_DIR
            shutil.copytree(case_dir / "hidden_tests", target,
                            ignore=shutil.ignore_patterns(*_CACHE_DIRS))
        junit = Path(tmp) / "junit.xml"
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
               str(target), f"--junit-xml={junit}"]
        try:
            proc = subprocess.run(cmd, cwd=str(ws), capture_output=True, text=True,
                                  timeout=TEST_TIMEOUT, env=_test_env())
        except subprocess.TimeoutExpired:
            return -1, {}, f"timed out after {TEST_TIMEOUT}s"
        tail = ((proc.stdout or "") + (proc.stderr or ""))[-1500:]
        return proc.returncode, _outcomes(junit), tail


def _map_key(key: tuple[str, str], names: dict[str, str]) -> tuple[str, str]:
    def dotted(s: str) -> str:
        return ".".join(names.get(p, p) for p in s.split(".")) if s else s
    return dotted(key[0]), dotted(key[1])


def _count(outcomes: dict[tuple[str, str], list[str]]) -> str:
    flat = [o for v in outcomes.values() for o in v]
    return ", ".join(f"{flat.count(k)} {k}" for k in
                     ("passed", "failed", "error", "skipped") if k in flat) or "no tests"


def verify_twin(case_dir: Path, twin_dir: Path, report: dict) -> tuple[list[str], list[str]]:
    """Run the original's and the twin's tests side by side. Returns
    (differences, a summary line per run); no differences means the twin
    behaves exactly like the original."""
    case_dir, twin_dir = Path(case_dir).resolve(), Path(twin_dir).resolve()
    variants = ["buggy"] + [o for o in OVERLAYS if (case_dir / o).is_dir()]
    jobs = [(v, side, suite) for v in variants for suite in ("hidden", "repo")
            for side in ("original", "twin")]

    def run(job):
        variant, side, suite = job
        root = case_dir if side == "original" else twin_dir
        return _run_suite(root, None if variant == "buggy" else variant, suite)

    with ThreadPoolExecutor(max_workers=min(len(jobs), os.cpu_count() or 4)) as pool:
        results = dict(zip(jobs, pool.map(run, jobs)))

    names = report["names"]
    differences, summary = [], []
    for variant in variants:
        for suite in ("hidden", "repo"):
            label = f"{variant}/{suite}"
            o_exit, o_out, o_tail = results[(variant, "original", suite)]
            t_exit, t_out, t_tail = results[(variant, "twin", suite)]
            expected: dict[tuple[str, str], list[str]] = {}
            for key, outcomes in o_out.items():
                expected.setdefault(_map_key(key, names), []).extend(outcomes)
            found = []
            if o_exit != t_exit:
                found.append(f"{label}: pytest exited {o_exit} on the original, "
                             f"{t_exit} on the twin\n  twin output:\n{t_tail}")
            for key in sorted(set(expected) | set(t_out)):
                if expected.get(key) != t_out.get(key):
                    found.append(f"{label}: {key[0]}::{key[1]}: original "
                                 f"{expected.get(key) or 'missing'}, twin "
                                 f"{t_out.get(key) or 'missing'}")
            differences += found
            summary.append(f"{label}: {_count(o_out)} (exit {o_exit})"
                           + ("" if found else ", the same in the twin"))
    return differences, summary


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m eval.tools.obfuscate",
        description="Make a meaningless-name twin of an eval case "
                    "(see the module docstring).")
    p.add_argument("case_dir", help="the case to copy, e.g. eval/cases/<name>")
    p.add_argument("out_dir", help="the twin's directory, e.g. eval/cases/<twin>")
    p.add_argument("--seed", type=int, default=0,
                   help="picks the new names (default 0)")
    p.add_argument("--mapping", metavar="FILE",
                   help="write the mapping JSON to FILE, outside the twin and "
                        "the case, instead of printing it")
    p.add_argument("--keep", action="append", default=[], metavar="NAME",
                   help="leave NAME as it is (repeatable)")
    p.add_argument("--no-verify", action="store_true",
                   help="skip running the original's and the twin's tests")
    p.add_argument("--force", action="store_true",
                   help="replace OUT_DIR when it holds an unfinished twin of the "
                        "same case (its issue and notes still the placeholders)")
    args = p.parse_args(argv)

    case_dir, out_dir = Path(args.case_dir).resolve(), Path(args.out_dir).resolve()
    mapping = Path(args.mapping).resolve() if args.mapping else None
    if mapping and (_inside(mapping, out_dir) or _inside(mapping, case_dir)):
        print("obfuscate: write the mapping outside the twin and the case: "
              "its names would undo the obfuscation", file=sys.stderr)
        return 2
    try:
        report = obfuscate_case(case_dir, out_dir, seed=args.seed,
                                keep=args.keep, force=args.force)
    except ObfuscateError as e:
        print(f"obfuscate: {e}", file=sys.stderr)
        return 2

    status = 0
    if not args.no_verify:
        differences, summary = verify_twin(case_dir, out_dir, report)
        report["verification"] = {"differences": differences, "runs": summary}
        status = 1 if differences else 0

    text = json.dumps(report, indent=2) + "\n"
    if mapping:
        mapping.parent.mkdir(parents=True, exist_ok=True)
        mapping.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)

    err = sys.stderr
    print(f"obfuscate: {case_dir.name} -> {out_dir} (seed {args.seed}): "
          f"{len(report['names'])} names renamed, {len(report['kept'])} kept, "
          f"{len(report['strings_rewritten'])} string literals rewritten", file=err)
    for name, reason in report["kept"].items():
        print(f"  kept {name}: {reason}", file=err)
    for line in report["survivors"]:
        print(f"  still visible: {line}", file=err)
    left = sorted({line.rsplit(": ", 1)[1] for line in report["kept_as_data"]})
    if left:
        print(f"  left as data (local and parameter names; kept_as_data in the "
              f"mapping lists where): {', '.join(left)}", file=err)
    if "verification" in report:
        for line in report["verification"]["runs"]:
            print(f"  {line}", file=err)
        for line in report["verification"]["differences"]:
            print(f"  DIFFERENT {line}", file=err)
        if status:
            print("obfuscate: the twin does not behave like the original; "
                  "--keep the names involved and run again", file=err)
    if mapping:
        print(f"  mapping: {mapping}", file=err)
    print(f"  next: write the twin's issue in {out_dir / 'case.json'} "
          f"(it holds a {PLACEHOLDER} placeholder), and review the rewritten "
          "strings and the words left as data", file=err)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
