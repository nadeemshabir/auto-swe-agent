"""
agent/languages.py
Multi-language source chunking — a declarative tree-sitter registry.

Why this exists: retrieval used to index Python only, so pointing the agent at
a JavaScript, Go or Java repository gave it an empty index and no semantic
layer at all. This module adds the other languages without a second parsing
engine: each language declares WHICH node types are functions, classes,
imports and constants, and one generic walker turns any of them into the same
chunk dicts `agent.retrieval` already consumes. The supported languages and
their grammar packages are listed in docs/retrieval.md.

Design notes worth knowing:

* **Pinned parser packages, not a runtime language pack.** Each grammar is its
  own pinned PyPI wheel (`tree-sitter-go==…`), matching how `tree-sitter-python`
  was already pinned. The alternative, `tree-sitter-language-pack` 2.x, fetches
  grammars over the network on first use — unacceptable in a worker container
  that may have no egress, and a supply-chain surface besides.
* **Every grammar is optional.** A missing parser package disables that
  language and nothing else; the registry is built from whatever imports
  successfully. Python always works (it is a hard dependency).
* **Names live in different places per grammar.** `function_declaration` in Go
  exposes a `name` field, but C's `function_definition` buries the identifier
  in a declarator chain, and JS `const` hides it in a `variable_declarator`.
  `node_name()` handles all three shapes plus a bounded descendant scan.
* **Python is NOT routed through here.** `agent.retrieval.parse_file` keeps its
  dedicated Python path: it handles decorator unwrapping and class-header
  extraction that are tested in detail. This module serves every other
  language, emitting the identical chunk schema.

Chunk schema (same as retrieval.parse_file):
    {'kind', 'name', 'code', 'start_line', 'end_line', 'file'}
kinds: 'function' | 'method' | 'class' | 'import' | 'constants'

Offline self-test:  python -m agent.languages
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("agent.languages")

try:
    from tree_sitter import Language, Parser
    _TREE_SITTER = True
except ImportError:                                      # pragma: no cover
    _TREE_SITTER = False
    Language = Parser = None                             # type: ignore

# Identifier-ish node types used by the generic name fallback.
_NAME_NODE_TYPES = frozenset({
    'identifier', 'type_identifier', 'field_identifier', 'property_identifier',
    'constant', 'qualified_identifier', 'scoped_identifier', 'operator_name',
    'namespace_identifier', 'constructor',
})

MAX_NAME_LEN = 120


@dataclass(frozen=True)
class LanguageSpec:
    """Declarative description of one language's interesting node types.

    Adding a language is this dataclass plus one entry in _CANDIDATES — no
    changes to the walker.
    """
    name: str
    extensions: tuple[str, ...]
    function_types: frozenset[str] = frozenset()
    """Top-level callables → kind 'function'."""
    class_types: frozenset[str] = frozenset()
    """Type-like containers → kind 'class'; their bodies are scanned for
    methods (kind 'method', named 'Class.method')."""
    import_types: frozenset[str] = frozenset()
    """Import/include/use statements → kind 'import'."""
    const_types: frozenset[str] = frozenset()
    """Top-level constant/variable declarations → grouped 'constants' chunks."""
    wrapper_types: frozenset[str] = frozenset()
    """Nodes that merely wrap a real declaration (JS `export_statement`,
    Java modifiers). The walker unwraps these before classifying."""
    body_fields: tuple[str, ...] = ('body', 'declaration_list', 'field_declaration_list')
    """Field names that hold a class/impl body, tried in order."""


# ── Registry ────────────────────────────────────────────────────────────────
# (module name, attribute to call for the Language, spec)
_CANDIDATES: list[tuple[str, str, LanguageSpec]] = [
    ("tree_sitter_javascript", "language", LanguageSpec(
        name="javascript",
        extensions=(".js", ".jsx", ".mjs", ".cjs"),
        function_types=frozenset({"function_declaration", "generator_function_declaration",
                                  "method_definition"}),
        class_types=frozenset({"class_declaration"}),
        import_types=frozenset({"import_statement"}),
        const_types=frozenset({"lexical_declaration", "variable_declaration"}),
        wrapper_types=frozenset({"export_statement"}),
    )),
    ("tree_sitter_typescript", "language_typescript", LanguageSpec(
        name="typescript",
        extensions=(".ts", ".mts", ".cts"),
        function_types=frozenset({"function_declaration", "generator_function_declaration",
                                  "method_definition"}),
        class_types=frozenset({"class_declaration", "interface_declaration"}),
        import_types=frozenset({"import_statement"}),
        const_types=frozenset({"lexical_declaration", "variable_declaration",
                               "type_alias_declaration", "enum_declaration"}),
        wrapper_types=frozenset({"export_statement", "ambient_declaration"}),
    )),
    ("tree_sitter_typescript", "language_tsx", LanguageSpec(
        name="tsx",
        extensions=(".tsx",),
        function_types=frozenset({"function_declaration", "generator_function_declaration",
                                  "method_definition"}),
        class_types=frozenset({"class_declaration", "interface_declaration"}),
        import_types=frozenset({"import_statement"}),
        const_types=frozenset({"lexical_declaration", "variable_declaration",
                               "type_alias_declaration", "enum_declaration"}),
        wrapper_types=frozenset({"export_statement", "ambient_declaration"}),
    )),
    ("tree_sitter_go", "language", LanguageSpec(
        name="go",
        extensions=(".go",),
        function_types=frozenset({"function_declaration", "method_declaration"}),
        class_types=frozenset({"type_declaration"}),
        import_types=frozenset({"import_declaration"}),
        const_types=frozenset({"const_declaration", "var_declaration"}),
    )),
    ("tree_sitter_java", "language", LanguageSpec(
        name="java",
        extensions=(".java",),
        function_types=frozenset({"method_declaration", "constructor_declaration"}),
        class_types=frozenset({"class_declaration", "interface_declaration",
                               "enum_declaration", "record_declaration"}),
        import_types=frozenset({"import_declaration", "package_declaration"}),
        const_types=frozenset({"field_declaration"}),
    )),
    ("tree_sitter_rust", "language", LanguageSpec(
        name="rust",
        extensions=(".rs",),
        function_types=frozenset({"function_item"}),
        class_types=frozenset({"struct_item", "enum_item", "trait_item",
                               "impl_item", "mod_item", "union_item"}),
        import_types=frozenset({"use_declaration", "extern_crate_declaration"}),
        const_types=frozenset({"const_item", "static_item", "type_item"}),
    )),
    ("tree_sitter_cpp", "language", LanguageSpec(
        name="cpp",
        extensions=(".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"),
        function_types=frozenset({"function_definition", "template_declaration"}),
        class_types=frozenset({"class_specifier", "struct_specifier",
                               "namespace_definition", "enum_specifier"}),
        import_types=frozenset({"preproc_include", "using_declaration"}),
        const_types=frozenset({"declaration", "preproc_def", "type_definition",
                               "alias_declaration"}),
    )),
    ("tree_sitter_c", "language", LanguageSpec(
        name="c",
        extensions=(".c", ".h"),
        function_types=frozenset({"function_definition"}),
        class_types=frozenset({"struct_specifier", "union_specifier", "enum_specifier"}),
        import_types=frozenset({"preproc_include"}),
        const_types=frozenset({"declaration", "preproc_def", "type_definition"}),
    )),
    ("tree_sitter_ruby", "language", LanguageSpec(
        name="ruby",
        extensions=(".rb",),
        function_types=frozenset({"method", "singleton_method"}),
        class_types=frozenset({"class", "module", "singleton_class"}),
        import_types=frozenset(),           # `require` is a plain call node
        const_types=frozenset({"assignment"}),
    )),
]

# Built lazily: {'.go': (Parser, LanguageSpec), …}
_REGISTRY: dict[str, tuple[object, LanguageSpec]] | None = None


def _build_registry() -> dict[str, tuple[object, LanguageSpec]]:
    reg: dict[str, tuple[object, LanguageSpec]] = {}
    if not _TREE_SITTER:
        log.warning("tree_sitter unavailable — multi-language chunking disabled")
        return reg
    import importlib
    for mod_name, attr, spec in _CANDIDATES:
        try:
            mod = importlib.import_module(mod_name)
            parser = Parser(Language(getattr(mod, attr)()))
        except Exception as e:
            log.debug("language %s unavailable (%s: %s) — skipping",
                      spec.name, type(e).__name__, e)
            continue
        for ext in spec.extensions:
            reg[ext] = (parser, spec)
    if reg:
        langs = sorted({s.name for _, s in reg.values()})
        log.info("multi-language chunking enabled for: %s", ", ".join(langs))
    return reg


def get_registry() -> dict[str, tuple[object, LanguageSpec]]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _build_registry()
    return _REGISTRY


def supported_extensions() -> set[str]:
    """Extensions this module can chunk (never includes '.py' — Python has its
    own dedicated path in agent.retrieval)."""
    return set(get_registry().keys())


def language_for(path: str | Path) -> str | None:
    entry = get_registry().get(Path(path).suffix.lower())
    return entry[1].name if entry else None


# ── Generic extraction ──────────────────────────────────────────────────────

def _text(node) -> str:
    try:
        return node.text.decode("utf-8", "replace")
    except (AttributeError, UnicodeDecodeError):
        return ""


def node_name(node) -> str:
    """Best-effort declared name for a node, across grammar shapes.

    Tries, in order: the `name` field (Go/Rust/JS/Java); the declarator chain
    (C/C++, where `function_definition` holds the identifier several levels
    down); the `type` field (Rust `impl_item`); a `variable_declarator`'s name
    (JS `const`/`let`); then a bounded scan for the first identifier-ish
    descendant. Returns '' when nothing looks like a name.
    """
    direct = node.child_by_field_name("name")
    if direct is not None:
        return _text(direct)[:MAX_NAME_LEN]

    # C/C++: function_definition → declarator: function_declarator → …
    decl = node.child_by_field_name("declarator")
    seen = 0
    while decl is not None and seen < 6:
        if decl.type in _NAME_NODE_TYPES:
            return _text(decl)[:MAX_NAME_LEN]
        nm = decl.child_by_field_name("name")
        if nm is not None:
            return _text(nm)[:MAX_NAME_LEN]
        decl = decl.child_by_field_name("declarator")
        seen += 1

    # Rust impl_item and friends carry `type` rather than `name`.
    typ = node.child_by_field_name("type")
    if typ is not None and typ.type in _NAME_NODE_TYPES:
        return _text(typ)[:MAX_NAME_LEN]

    # JS/TS: lexical_declaration → variable_declarator → name
    for child in node.named_children:
        if child.type in ("variable_declarator", "init_declarator",
                          "field_declarator"):
            nm = child.child_by_field_name("name") or child.child_by_field_name("declarator")
            if nm is not None:
                return _text(nm)[:MAX_NAME_LEN]
        if child.type == "assignment":                 # ruby LIMIT = 5
            left = child.child_by_field_name("left")
            if left is not None:
                return _text(left)[:MAX_NAME_LEN]

    # Last resort: first identifier-ish descendant, breadth-bounded.
    queue = list(node.named_children)[:12]
    while queue:
        n = queue.pop(0)
        if n.type in _NAME_NODE_TYPES:
            return _text(n)[:MAX_NAME_LEN]
        queue.extend(list(n.named_children)[:4])
        if len(queue) > 40:
            break
    return ""


def _unwrap(node, spec: LanguageSpec):
    """Follow wrapper nodes (JS `export_statement`) to the real declaration."""
    depth = 0
    while node.type in spec.wrapper_types and depth < 4:
        inner = None
        for child in node.named_children:
            if (child.type in spec.function_types or child.type in spec.class_types
                    or child.type in spec.const_types):
                inner = child
                break
        if inner is None:
            return node
        node = inner
        depth += 1
    return node


def _body_node(node, spec: LanguageSpec):
    for fieldname in spec.body_fields:
        body = node.child_by_field_name(fieldname)
        if body is not None:
            return body
    return None


def _chunk(kind: str, name: str, node, path: str) -> dict:
    return {
        "kind": kind,
        "name": name or "(anonymous)",
        "code": _text(node),
        "start_line": node.start_point[0] + 1,
        "end_line": node.end_point[0] + 1,
        "file": path,
    }


def parse_source(source: bytes, path: str, parser, spec: LanguageSpec) -> list[dict]:
    """Chunk already-read `source` using `spec`. Never raises."""
    try:
        tree = parser.parse(source)
    except Exception as e:
        log.debug("parse failed for %s: %s", path, e)
        return []

    chunks: list[dict] = []
    const_run: list = []

    def flush_consts():
        if not const_run:
            return
        first, last = const_run[0], const_run[-1]
        names = [n for n in (node_name(c) for c in const_run) if n]
        code = source[first.start_byte:last.end_byte].decode("utf-8", "replace")
        chunks.append({
            "kind": "constants",
            "name": ", ".join(names[:8]) or "(declarations)",
            "code": code,
            "start_line": first.start_point[0] + 1,
            "end_line": last.end_point[0] + 1,
            "file": path,
        })
        const_run.clear()

    def scan_class_body(class_node, class_name: str):
        """Emit one 'method' chunk per callable in a class/impl/namespace body."""
        body = _body_node(class_node, spec)
        if body is None:
            return
        for member in body.named_children:
            real = _unwrap(member, spec)
            if real.type in spec.function_types:
                mname = node_name(real)
                qualified = f"{class_name}.{mname}" if class_name and mname else (mname or class_name)
                chunks.append(_chunk("method", qualified, real, path))
            elif real.type in spec.class_types:        # nested type
                nested = node_name(real)
                label = f"{class_name}.{nested}" if class_name and nested else nested
                chunks.append(_chunk("class", label, real, path))
                scan_class_body(real, label)

    for node in tree.root_node.children:
        if not node.is_named:
            flush_consts()
            continue
        real = _unwrap(node, spec)

        if real.type in spec.const_types:
            const_run.append(real)
            continue
        flush_consts()

        if real.type in spec.import_types:
            chunks.append(_chunk("import", _text(real).strip()[:MAX_NAME_LEN], real, path))
        elif real.type in spec.function_types:
            chunks.append(_chunk("function", node_name(real), real, path))
        elif real.type in spec.class_types:
            cname = node_name(real)
            # Class header only would need per-grammar surgery; the full node
            # is kept, and the oversized-chunk warning in retrieval flags it
            # when it exceeds the embedder's window.
            chunks.append(_chunk("class", cname, real, path))
            scan_class_body(real, cname)

    flush_consts()
    return chunks


def parse_file(path: str) -> list[dict] | None:
    """Chunk `path` if its extension is supported here. Returns None when the
    language is not handled (caller falls back to its own logic), [] when the
    file is handled but yields nothing."""
    entry = get_registry().get(Path(path).suffix.lower())
    if entry is None:
        return None
    parser, spec = entry
    try:
        source = Path(path).read_bytes()
    except OSError as e:
        log.debug("could not read %s: %s", path, e)
        return []
    if b"\x00" in source[:1024]:
        return []
    return parse_source(source, path, parser, spec)


# ─────────────────────────────────────────────────────────────────────────────

def _selftest() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"  [{'ok  ' if cond else 'FAIL'}] {name}{'  — ' + detail if detail and not cond else ''}")
        if not cond:
            failures.append(name)

    print("agent/languages.py self-test\n")
    reg = get_registry()
    if not reg:
        print("  no grammars installed — multi-language chunking inactive")
        print("  (install tree-sitter-javascript etc.; Python indexing is unaffected)")
        return 0

    print(f"  registered: {', '.join(sorted({s.name for _, s in reg.values()}))}\n")

    SAMPLES = {
        "sample.js": (b'import x from "y";\nconst LIMIT = 5;\n'
                      b'function foo(a) { return a; }\n'
                      b'export class Thing { method(q) { return q; } }\n',
                      {"foo", "Thing", "Thing.method"}),
        "sample.ts": (b'import {x} from "y";\ninterface Shape { area(): number; }\n'
                      b'function foo(a: number): number { return a; }\n',
                      {"foo", "Shape"}),
        "sample.go": (b'package main\nimport "fmt"\nconst Limit = 10\n'
                      b'func foo(a int) int { return a }\n', {"foo"}),
        "sample.java": (b'import java.util.List;\n'
                        b'public class Thing { public int area(int q) { return q; } }\n',
                        {"Thing", "Thing.area"}),
        "sample.rs": (b'use std::fmt;\nconst LIMIT: u32 = 5;\n'
                      b'fn foo(a: u32) -> u32 { a }\nstruct Shape { x: u32 }\n',
                      {"foo", "Shape"}),
        "sample.c": (b'#include <stdio.h>\nint foo(int a) { return a; }\n', {"foo"}),
        "sample.cpp": (b'#include <vector>\nclass Thing { public: int area(); };\n'
                       b'int foo(int a) { return a; }\n', {"Thing", "foo"}),
        "sample.rb": (b'LIMIT = 5\nclass Thing\n  def area(q); q; end\nend\n'
                      b'def foo(a); a; end\n', {"Thing", "foo", "Thing.area"}),
    }
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        for fname, (src, expect) in SAMPLES.items():
            ext = Path(fname).suffix
            if ext not in reg:
                continue
            p = Path(d) / fname
            p.write_bytes(src)
            chunks = parse_file(str(p)) or []
            names = {c["name"] for c in chunks}
            missing = expect - names
            check(f"{fname}: extracts {sorted(expect)}", not missing,
                  f"missing {sorted(missing)} (got {sorted(names)})")
            check(f"{fname}: every chunk has code and lines",
                  all(c["code"] and c["start_line"] >= 1 for c in chunks))

        bad = Path(d) / "broken.js"
        bad.write_bytes(b"function ((( {{{ unclosed")
        check("malformed source does not raise", isinstance(parse_file(str(bad)), list))
        check("unknown extension returns None", parse_file(str(Path(d) / "x.zzz")) is None)

    print()
    if failures:
        print(f"SELF-TEST FAILED: {failures}")
        return 1
    print("self-test OK")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    raise SystemExit(_selftest())
