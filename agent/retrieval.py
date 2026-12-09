"""
agent/retrieval.py
Codebase understanding engine.

Pipeline:
    walk_source_files ──▶ parse_file ──▶ embed_many ──▶ index_repo (ChromaDB)
                                                              │
                                          retrieve  ◀─────────┘
                                              │
                                              ▼
                                      assemble_context  (token-budgeted)

Also: build_call_graph for who-calls-what static analysis (Python only; it
walks with walk_py_files).

Note: token accounting here uses a provider-neutral local estimate
(see count_tokens). This module deliberately does NOT depend on any single
LLM provider's tokenizer — the agent can run on Anthropic Claude or Gemini.
For exact, budget-critical counts the agent loop should call the chosen
provider's own token-counting API. See docs/llm-provider-abstraction.md.
"""

import os
import ast
import json
import math
import logging
import hashlib
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Parser
from sentence_transformers import SentenceTransformer
import chromadb

log = logging.getLogger("agent.retrieval")


# ───────────────────────────────────────────────────────────────────────────
# Paths: the embedding cache is env-overridable (EMBEDDING_CACHE_DIR) so a
# deployment can point it at a persistent volume; the default is anchored to
# this file, not the CWD, so dev runs are stable no matter where the process is
# launched from. An empty value counts as unset (a deployment can hand the
# variable over blank), so it can never turn into Path('') and scatter cache
# files over the working directory. The directory is created lazily on first
# use — importing this module must have no filesystem side effects.
#
# There is deliberately no CHROMA_DIR: the vector store is in-memory only.
# See get_collection() for why.
# ───────────────────────────────────────────────────────────────────────────

BASE_DIR   = Path(__file__).resolve().parent
CACHE_DIR  = Path(os.getenv('EMBEDDING_CACHE_DIR') or str(BASE_DIR / '.embedding_cache'))


# ───────────────────────────────────────────────────────────────────────────
# Parsers and models — loaded once, lazily where expensive
# ───────────────────────────────────────────────────────────────────────────

PY_LANGUAGE = Language(tree_sitter_python.language())
PY_PARSER   = Parser(PY_LANGUAGE)

# The embedder is configurable through EMBED_MODEL; which model to use and how
# to switch are covered in docs/retrieval.md#embedding-model. MiniLM is a
# general *text* model; code-trained embedders score higher on published
# code-retrieval benchmarks such as CoIR. Some models (jina-embeddings-v2-base-
# code among them) ship their own modelling code and load as designed only with
# EMBED_TRUST_REMOTE_CODE=true; without it get_embedder refuses them (see
# _refusal and the settings below). The cache key includes
# the model name (see chunk_hash), so switching models can never serve stale
# vectors — but robustness research (CLARC, ICLR 2026) found that every code
# embedder it tested, code-trained ones included, degrades sharply when
# identifiers are anonymized, which is why the repo map and search_code exist
# alongside this.
EMBED_MODEL_NAME = os.getenv('EMBED_MODEL', 'all-MiniLM-L6-v2')
# max sequence length of the default model ~256 tokens; override alongside
# EMBED_MODEL when the chosen model reads longer inputs.

# The embedder silently truncates anything longer than this; chunks past the
# limit are searchable only by their first ~256 tokens (docs/retrieval.md).
# Used to flag oversized chunks at index time so the failure stops being silent.
EMBED_TOKEN_LIMIT = int(os.getenv('EMBED_TOKEN_LIMIT', '256'))

# EMBED_TRUST_REMOTE_CODE (default off) passes trust_remote_code=True to
# SentenceTransformer, which then downloads the model's Python modelling code
# from the Hugging Face Hub and executes it in this process — the worker, with
# every credential it holds within reach. Turn it on only for a model whose code
# you have reviewed, and pin EMBED_MODEL_REVISION to a commit sha so that code
# cannot change under you. The pin covers the model's own repository only: when
# the model's config takes its code from another repository (jina-embeddings-
# v2-base-code's comes from jinaai/jina-bert-v2-qk-post-norm), transformers
# fetches it from that repository's default branch, unpinned
# (docs/retrieval.md#how-to-switch). Both settings reach SentenceTransformer
# only when set, so the default load is a plain SentenceTransformer(name).
EMBED_TRUST_REMOTE_CODE = os.getenv('EMBED_TRUST_REMOTE_CODE', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
EMBED_MODEL_REVISION = os.getenv('EMBED_MODEL_REVISION', '').strip() or None

# Optional relevance floor (docs/retrieval.md): with no floor, retrieve()
# always returns k chunks even when nothing is relevant, and the junk is packed
# into the prompt indistinguishably from a real hit. Set RETRIEVAL_MAX_DISTANCE
# to drop hits beyond that distance, making "nothing matched" expressible.
# Unset by default: the right cutoff depends on the corpus, so calibrate it
# with eval/probe_retrieval_naming.py before turning it on.
def _max_distance_from_env() -> float | None:
    raw = os.getenv('RETRIEVAL_MAX_DISTANCE', '').strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        log.warning("ignoring invalid RETRIEVAL_MAX_DISTANCE=%r", raw)
        return None

def _embedder_kwargs() -> dict:
    """Extra SentenceTransformer arguments: only the settings that are set."""
    kwargs = {}
    if EMBED_TRUST_REMOTE_CODE:
        kwargs['trust_remote_code'] = True
    if EMBED_MODEL_REVISION:
        kwargs['revision'] = EMBED_MODEL_REVISION
    return kwargs


def _refusal(model) -> str | None:
    """Why the loaded `model` must not be used, or None when it may.

    A model that ships its own modelling code names it in its config's
    auto_map. When the config's model_type is one transformers knows too —
    jina-embeddings-v2-base-code says 'bert' — loading without
    trust_remote_code does not fail: transformers builds its own class for
    that type and randomly initialises the weights the checkpoint lacks (for
    Jina, the feed-forward layers and the position embeddings). The vectors
    are meaningless, yet they would be cached and reported under the model's
    name. Refusing makes indexing fail loudly instead; a run then carries on
    without the semantic layer."""
    config = getattr(getattr(model, 'transformers_model', None), 'config', None)
    if EMBED_TRUST_REMOTE_CODE or not getattr(config, 'auto_map', None):
        return None
    return (
        f"embedding model {EMBED_MODEL_NAME!r} ships its own modelling code "
        f"(auto_map in its config) but EMBED_TRUST_REMOTE_CODE is off, so "
        f"transformers built its own architecture for the model type instead, "
        f"with any weights the checkpoint lacks randomly initialised; review "
        f"that code and set EMBED_TRUST_REMOTE_CODE=true, or choose another model"
    )


_EMB_MODEL = None
_EMB_REFUSAL = None   # set once _refusal() rejects the loaded model
def get_embedder():
    """Load the embedding model on first call, reuse afterwards.

    A refusal is final for the process: the settings are read at import, so
    another load would only end the same way, and index_repo embeds file by
    file, so each file would otherwise load the whole model again."""
    global _EMB_MODEL, _EMB_REFUSAL
    if _EMB_REFUSAL:
        raise RuntimeError(_EMB_REFUSAL)
    if _EMB_MODEL is None:
        log.info("Loading embedding model %s (first run downloads ~80MB)...", EMBED_MODEL_NAME)
        kwargs = _embedder_kwargs()
        if kwargs.get('trust_remote_code'):
            log.warning(
                "EMBED_TRUST_REMOTE_CODE is on: loading %s executes modelling "
                "code from the Hugging Face Hub in this process (%s)",
                EMBED_MODEL_NAME,
                f"model revision {EMBED_MODEL_REVISION}" if EMBED_MODEL_REVISION
                else "unpinned: set EMBED_MODEL_REVISION",
            )
        try:
            model = SentenceTransformer(EMBED_MODEL_NAME, **kwargs)
        except Exception as e:  # download/network/model-load failure
            raise RuntimeError(
                f"failed to load embedding model {EMBED_MODEL_NAME!r}: {e}"
            ) from e
        _EMB_REFUSAL = _refusal(model)
        if _EMB_REFUSAL:
            raise RuntimeError(_EMB_REFUSAL)
        _EMB_MODEL = model
    return _EMB_MODEL

# ChromaDB — IN-MEMORY only, opened lazily on first use.
#
# Why ephemeral rather than persisted to disk (see also docs/retrieval.md):
#
#   • Nothing useful ever survived a run anyway. Each run clones into a fresh
#     workspace (${WORKSPACE_ROOT}/${run_id}/repo), indexes it under that
#     unique path, and drops it again at cleanup — so an on-disk store held
#     only data that was about to be deleted.
#   • Persistence was therefore a pure liability: if a worker died before
#     cleanup ran, its vectors were orphaned on disk forever. In memory that
#     failure mode cannot exist — a dead process takes its index with it.
#   • Two Celery workers in one container sharing an on-disk store is
#     file-contention risk for no benefit.
#   • It removes a deployment concern before it exists: no persistent volume
#     to provision for the vector store in Azure.
#
# What still makes re-indexing cheap is the EMBEDDING CACHE (CACHE_DIR), which
# is keyed by content hash and IS persisted — unchanged files skip the model
# entirely on every subsequent run. That is where the real saving lives.
#
# Consequence: an index only exists for the life of the process that built it.
# The orchestrator always indexes after cloning, so the pipeline is unaffected;
# manual CLI use must pass --auto-index.
#
# Opening the client lazily (not at import) keeps importing this module free of
# side effects and startup cost.
_CHROMA_CLIENT = None
_COLLECTION = None

def get_collection():
    """Open (once) and return the in-memory chunk collection."""
    global _CHROMA_CLIENT, _COLLECTION
    if _COLLECTION is None:
        _CHROMA_CLIENT = chromadb.EphemeralClient()
        _COLLECTION = _CHROMA_CLIENT.get_or_create_collection('code')
    return _COLLECTION


# ───────────────────────────────────────────────────────────────────────────
# Token accounting — provider-neutral local estimate
# ───────────────────────────────────────────────────────────────────────────

CHARS_PER_TOKEN = 3.5   # conservative for source code across tokenizers

def count_tokens(text: str) -> int:
    """Provider-neutral local token estimate.

    Runs on every context assembly, so it must be cheap and dependency-free.
    It is an estimate — for exact, budget-critical counts the agent loop
    should call the active provider's token-counting API (Anthropic's
    messages.count_tokens, or Gemini's count_tokens).
    """
    return math.ceil(len(text) / CHARS_PER_TOKEN)


# ───────────────────────────────────────────────────────────────────────────
# Walk + parse
# ───────────────────────────────────────────────────────────────────────────

# Junk folders never worth indexing, shared by walk_py_files and
# walk_source_files. Module-level so both walkers skip exactly the same
# set — a divergence here would silently index a virtualenv.
SKIP_NAMES = {
    # Virtual environments — all common naming conventions
    '.venv', 'venv', 'env', '.env', 'virtualenv', '.virtualenv',
    # Python build / distribution artifacts
    '__pycache__', 'dist', 'build', '.eggs', 'eggs',
    # VCS metadata
    '.git', '.hg', '.svn',
    # Common tool caches
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.tox', 'htmlcov',
    # JS / frontend (repos may have both Python and JS)
    'node_modules',
    # This project's own data directories
    '.chroma', '.embedding_cache',
}


def _inside(path: str, root_real: str) -> bool:
    """True when `path` is a regular file that resolves inside `root_real`
    (an os.path.realpath). False for a symlink: git stores symlinks and code
    that ran in the workspace can make them, so one can point at any file the
    worker can read, and the Coder's read_file refuses it. os.walk does not
    follow symlinked directories; the walkers skip symlinked files the same
    way. A link to another file in the repo adds nothing: that file is
    walked under its own path (unless it sits in a skipped directory).
    False too for a FIFO or other special file, which code that ran in the
    workspace can make (git cannot store one): opening a FIFO blocks until
    something writes to it."""
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    real = os.path.realpath(path)
    return real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep)


def walk_py_files(root: str):
    """Yield paths of every .py file under `root`, skipping junk folders.

    Two-layer skip strategy:
    1. Static name blocklist — covers all common naming conventions for
       virtual environments, build artifacts, caches, and VCS metadata.
    2. Dynamic pyvenv.cfg check — any directory containing this file IS a
       Python virtual environment, regardless of its name (e.g. `myenv`,
       `.venv2`, `py312`). This catches custom-named venvs that the static
       list cannot anticipate.

    Symlinks, special files such as a FIFO, and anything that resolves
    outside `root`, are skipped (_inside).
    """
    root_real = os.path.realpath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_NAMES
            # Dynamic check: skip any folder that IS a Python venv,
            # no matter what it's named (pyvenv.cfg is the canonical marker).
            and not os.path.exists(os.path.join(dirpath, d, 'pyvenv.cfg'))
        ]
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            if fname.endswith('.py') and _inside(fpath, root_real):
                yield fpath


def walk_source_files(root: str):
    """Yield every source file under `root` that can be chunked: .py plus any
    extension `agent.languages` has a pinned grammar for (JS/TS, Go, Java,
    Rust, C/C++, Ruby …).

    Same two-layer junk-folder skipping as walk_py_files, and the same
    symlink guard (_inside). Falls back to Python only when no extra grammars
    are installed (or agent.languages cannot be imported), so a slim install
    still indexes Python.
    """
    try:
        from agent.languages import supported_extensions
        extra = supported_extensions()
    except Exception as e:                       # pragma: no cover
        log.debug("multi-language support unavailable: %s", e)
        extra = set()

    wanted = {'.py'} | extra
    root_real = os.path.realpath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_NAMES
            and not os.path.exists(os.path.join(dirpath, d, 'pyvenv.cfg'))
        ]
        for fname in sorted(filenames):
            fpath = os.path.join(dirpath, fname)
            if os.path.splitext(fname)[1].lower() in wanted and _inside(fpath, root_real):
                yield fpath


def _unwrap(node):
    """A top-level def/class may be wrapped in a `decorated_definition`
    (e.g. @app.route, @property, @celery.task). Return the inner
    function_definition/class_definition node, or the node itself."""
    if node.type == 'decorated_definition':
        return node.child_by_field_name('definition')
    return node


def _node_name(node) -> str | None:
    """Decoded name of a def/class node, or None if the tree is malformed
    (e.g. a syntax error left the `name` field missing)."""
    name_node = node.child_by_field_name('name')
    if name_node is None:
        return None
    try:
        return name_node.text.decode()
    except (UnicodeDecodeError, AttributeError):
        return None


def parse_file(path: str) -> list[dict]:
    """Parse a source file into semantic chunks.

    Dispatches by extension: .py goes through the dedicated Python path below
    (decorator unwrapping, class-header extraction, grouped constants), and
    every other supported extension goes to `agent.languages`, which emits the
    identical chunk schema from a declarative tree-sitter registry. Files in
    unsupported languages yield [] (docs/retrieval.md lists the supported
    ones).
    """
    if not path.endswith('.py'):
        try:
            from agent import languages
            chunks = languages.parse_file(path)
        except Exception as e:
            log.debug("multi-language parse unavailable for %s: %s", path, e)
            return []
        return chunks if chunks is not None else []
    return _parse_python_file(path)


def _parse_python_file(path: str) -> list[dict]:
    """Parse a Python file into semantic chunks.

    Emits one chunk per top-level function, one per class method
    (named ``Class.method``), a header chunk per class (signature +
    docstring, excluding method bodies so it stays under the embedder's
    token limit), and one per import statement. Decorated defs/classes are
    unwrapped so their decorators are included but the kind/name is correct.

    Top-level assignments (config constants, lookup tables, compiled regexes,
    registries) are emitted as 'constants' chunks, with CONSECUTIVE assignments
    grouped into one chunk so the index is not flooded with one-liners. They
    were previously not indexed at all, which made every module-level constant
    invisible to search: the one exact-name MISS that
    eval/probe_retrieval_scale.py measured, `MAX_REVIEW_ROUNDS`, was this
    (docs/evaluation.md#retrieval-probes).
    """
    try:
        with open(path, 'rb') as f:
            source = f.read()
        tree = PY_PARSER.parse(source)
    except OSError as e:
        log.warning("could not read %s: %s", path, e)
        return []
    except Exception as e:  # tree-sitter parse failure
        log.warning("could not parse %s: %s", path, e)
        return []

    chunks = []

    # Accumulator for a run of consecutive top-level assignments: grouped into
    # one 'constants' chunk per contiguous block.
    const_nodes: list = []
    const_names: list[str] = []

    def _flush_constants():
        if not const_nodes:
            return
        first, last = const_nodes[0], const_nodes[-1]
        code = source[first.start_byte:last.end_byte].decode('utf-8', 'replace')
        names = [n for n in const_names if n]
        chunks.append({
            'kind':       'constants',
            'name':       ', '.join(names[:8]) or '(module constants)',
            'code':       code,
            'start_line': first.start_point[0] + 1,
            'end_line':   last.end_point[0] + 1,
            'file':       path,
        })
        const_nodes.clear()
        const_names.clear()

    def _assignment_name(expr_node) -> str | None:
        """LHS name of a top-level assignment inside an expression_statement,
        or None if this statement is not an assignment (bare call, docstring)."""
        for child in expr_node.children:
            if child.type in ('assignment', 'augmented_assignment'):
                left = child.child_by_field_name('left')
                if left is not None:
                    try:
                        return left.text.decode()[:80]
                    except (UnicodeDecodeError, AttributeError):
                        return None
        return None

    for node in tree.root_node.children:
        real = _unwrap(node)

        if real is None:
            _flush_constants()
            continue

        # Top-level assignment → accumulate into the current constants block.
        if node.type == 'expression_statement':
            name = _assignment_name(node)
            if name is not None:
                const_nodes.append(node)
                const_names.append(name)
            else:
                _flush_constants()
            continue

        # Any other statement breaks a run of consecutive constants.
        if node.type not in ('comment',):
            _flush_constants()

        if real.type == 'function_definition':
            name = _node_name(real)
            if name is None:
                continue
            chunks.append({
                'kind':       'function',
                'name':       name,
                'code':       node.text.decode(),      # outer node keeps decorators
                'start_line': node.start_point[0] + 1,
                'end_line':   node.end_point[0] + 1,
                'file':       path,
            })

        elif real.type == 'class_definition':
            class_name = _node_name(real)
            if class_name is None:
                continue
            body = real.child_by_field_name('body')

            # collect (outer, inner) for each method, unwrapping decorators
            methods = []
            if body is not None:
                for child in body.children:
                    inner = _unwrap(child)
                    if inner is not None and inner.type == 'function_definition':
                        methods.append((child, inner))

            # one chunk per method
            for outer, inner in methods:
                mname = _node_name(inner)
                if mname is None:
                    continue
                chunks.append({
                    'kind':       'method',
                    'name':       f"{class_name}.{mname}",
                    'code':       outer.text.decode(),
                    'start_line': outer.start_point[0] + 1,
                    'end_line':   outer.end_point[0] + 1,
                    'file':       path,
                })

            # class "header" chunk: signature + docstring, no method bodies
            if methods:
                header_end_byte = methods[0][0].start_byte
                header_code = source[node.start_byte:header_end_byte].decode('utf-8', 'replace').rstrip()
                header_end_line = max(methods[0][0].start_point[0], node.start_point[0] + 1)
            else:
                header_code = node.text.decode()
                header_end_line = node.end_point[0] + 1

            chunks.append({
                'kind':       'class',
                'name':       class_name,
                'code':       header_code,
                'start_line': node.start_point[0] + 1,
                'end_line':   header_end_line,
                'file':       path,
            })

        elif node.type in ('import_statement', 'import_from_statement'):
            chunks.append({
                'kind':       'import',
                'name':       node.text.decode().strip(),
                'code':       node.text.decode(),
                'start_line': node.start_point[0] + 1,
                'end_line':   node.end_point[0] + 1,
                'file':       path,
            })

    _flush_constants()   # a file may end mid-run
    return chunks


# ───────────────────────────────────────────────────────────────────────────
# Embed with disk cache (batched)
# ───────────────────────────────────────────────────────────────────────────

def _embedder_id() -> str:
    """What produces the vectors, for the cache key: the model name, plus the
    revision pin and the remote-code flag when they are set. Both can change
    the vectors for the same name — a revision can carry other weights, and
    without trust_remote_code transformers may build the library's own
    architecture for the model type instead of the model's code. With neither
    set this is the bare name, so existing cache entries keep their keys."""
    ident = EMBED_MODEL_NAME
    if EMBED_MODEL_REVISION:
        ident += f"@{EMBED_MODEL_REVISION}"
    if EMBED_TRUST_REMOTE_CODE:
        ident += "+trust_remote_code"
    return ident


def chunk_hash(code: str) -> str:
    """SHA1 of (embedder, chunk text) — the cache key. Including the
    embedder's identity (_embedder_id) means switching embedders never
    returns stale vectors."""
    return hashlib.sha1(f"{_embedder_id()}\0{code}".encode()).hexdigest()


def embed_many(codes: list[str]) -> list[list[float]]:
    """Return embedding vectors for a list of chunk texts.

    Cached on disk by content hash; cache misses are encoded in a single
    batch (much faster than one-at-a-time)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)   # lazily, on first real use
    vectors: list[list[float] | None] = [None] * len(codes)
    misses = []  # (index, code, cache_file)

    for i, code in enumerate(codes):
        cache_file = CACHE_DIR / f"{chunk_hash(code)}.json"
        if cache_file.exists():
            try:
                with open(cache_file) as f:
                    vectors[i] = json.load(f)
                continue
            except (json.JSONDecodeError, OSError) as e:
                # a truncated/garbled cache entry must not poison the run
                log.warning("ignoring corrupt embedding cache %s: %s", cache_file.name, e)
        misses.append((i, code, cache_file))

    if misses:
        log.info("  embedding %d new chunk(s) (cache hits: %d)...",
                 len(misses), len(codes) - len(misses))
        try:
            encoded = get_embedder().encode([c for _, c, _ in misses])
        except Exception as e:
            raise RuntimeError(f"embedding failed: {e}") from e
        for (i, _code, cache_file), vec in zip(misses, encoded):
            v = vec.tolist()
            vectors[i] = v
            try:
                with open(cache_file, 'w') as f:
                    json.dump(v, f)
            except OSError as e:
                log.warning("could not write embedding cache %s: %s", cache_file.name, e)

    return vectors  # type: ignore[return-value]


def embed_chunk(code: str) -> list[float]:
    """Embed a single chunk (convenience wrapper over embed_many)."""
    return embed_many([code])[0]


# ───────────────────────────────────────────────────────────────────────────
# Index into ChromaDB
# ───────────────────────────────────────────────────────────────────────────

def drop_repo(root: str) -> bool:
    """Delete every chunk indexed under `root` from the vector store.

    Still needed even though the store is in-memory (see get_collection): a
    Celery worker process is long-lived and handles many runs, so without this
    the collection would grow with every issue until the process recycled.
    Ephemeral storage bounds the leak to one process's lifetime; this bounds it
    to one run.

    Called from the orchestrator's cleanup. Best-effort: a failure here must
    never fail a run that has already produced a PR. Returns True on success.
    """
    try:
        get_collection().delete(where={'repo': os.path.abspath(root)})
        return True
    except Exception as e:
        log.warning("could not drop index for %s: %s", root, e)
        return False


def _index_one_file(collection, fpath: str, root: str) -> int:
    """Parse, embed and upsert one file's chunks. `fpath` must be absolute.
    Deletes the file's previous chunks first so re-indexing never leaves
    orphaned duplicates. Returns the number of chunks indexed."""
    chunks = parse_file(fpath)

    # Always drop stale chunks — even when the file now parses to nothing
    # (e.g. an edit emptied it), the old chunks must not survive.
    collection.delete(where={'file': fpath})
    if not chunks:
        log.info("  → no chunks extracted, skipping")
        return 0

    # Flag chunks past the embedder's sequence limit: they are embedded on
    # their first ~EMBED_TOKEN_LIMIT tokens only, so their tail is invisible
    # to search. The flag makes the failure visible at index time (the
    # warning below) and queryable later (the `truncated_embed` metadata).
    oversized = [c['name'] for c in chunks
                 if count_tokens(c['code']) > EMBED_TOKEN_LIMIT]
    if oversized:
        log.warning(
            "  %d chunk(s) exceed the embedder's %d-token window and "
            "will be only partially searchable: %s",
            len(oversized), EMBED_TOKEN_LIMIT,
            ', '.join(oversized[:5]) + ('…' if len(oversized) > 5 else ''),
        )

    vectors = embed_many([c['code'] for c in chunks])
    ids = [f"{c['file']}:{c['start_line']}-{c['end_line']}:{c['kind']}" for c in chunks]

    collection.upsert(
        ids        = ids,
        embeddings = vectors,
        documents  = [c['code'] for c in chunks],
        metadatas  = [{
            'file':       c['file'],
            'kind':       c['kind'],
            'name':       c['name'],
            'start_line': c['start_line'],
            'end_line':   c['end_line'],
            'repo':       os.path.abspath(root),
            'truncated_embed': count_tokens(c['code']) > EMBED_TOKEN_LIMIT,
        } for c in chunks],
    )
    return len(chunks)


def index_file(fpath: str, root: str) -> int:
    """(Re-)index a single file under `root`. Returns chunks indexed.

    Called by the Coder's edit_file tool after a successful edit, so the
    vector index tracks the working tree instead of the clone-time snapshot —
    without this, a run that creates or rewrites files retrieves stale code
    for the rest of the run. Only files whose language can be chunked are
    indexed (see _is_indexable); anything else is a cheap no-op. Raises on
    parse/embed/Chroma failure; callers treat that as best-effort."""
    fpath = os.path.abspath(fpath)
    if not _is_indexable(fpath):
        return 0
    return _index_one_file(get_collection(), fpath, root)


def _is_indexable(fpath: str) -> bool:
    """True when this file's language can be chunked (Python always; others
    when their grammar package is installed)."""
    if fpath.endswith('.py'):
        return True
    try:
        from agent.languages import supported_extensions
        return os.path.splitext(fpath)[1].lower() in supported_extensions()
    except Exception:
        return False


def index_repo(root: str):
    """Walk repo, parse, embed, store every chunk in ChromaDB.

    Re-indexing is safe: each file's existing chunks are deleted before its
    fresh chunks are written, so edits (which shift line numbers and thus
    chunk IDs) don't leave orphaned duplicates behind."""
    n_indexed = 0
    n_errors = 0
    collection = get_collection()

    all_files = list(walk_source_files(root))
    n_files = len(all_files)
    by_ext: dict[str, int] = {}
    for f in all_files:
        ext = os.path.splitext(f)[1].lower()
        by_ext[ext] = by_ext.get(ext, 0) + 1
    breakdown = ", ".join(f"{n}{ext}" for ext, n in
                          sorted(by_ext.items(), key=lambda kv: -kv[1]))
    log.info("Found %d source file(s) to index under %s (%s)",
             n_files, root, breakdown or "none")

    for file_idx, fpath in enumerate(all_files, start=1):
        # Normalize to an absolute path. Chunk IDs and the delete-by-file
        # filter are keyed on this string — if the same repo were indexed via
        # a relative path once and an absolute path later, the forms would not
        # match and stale duplicate chunks would survive re-indexing (and two
        # different repos indexed relatively could even collide).
        fpath = os.path.abspath(fpath)
        log.info("[%d/%d] indexing %s", file_idx, n_files, fpath)
        try:
            n_indexed += _index_one_file(collection, fpath, root)
        except Exception as e:
            # one unindexable file (bad encoding, embed/Chroma hiccup) must not
            # abort the whole repo — log it and keep going
            n_errors += 1
            log.error("failed to index %s: %s", fpath, e)
            continue

    if n_errors:
        log.warning("indexing finished with %d file error(s); %d chunks indexed",
                    n_errors, n_indexed)
    return n_indexed


# ───────────────────────────────────────────────────────────────────────────
# Retrieve top-K relevant chunks for a query
# ───────────────────────────────────────────────────────────────────────────

def _is_test_chunk(meta: dict) -> bool:
    """True when the chunk lives in a test file (pytest naming conventions)."""
    fpath = str((meta or {}).get('file', ''))
    base = os.path.basename(fpath)
    parts = fpath.replace('\\', '/').split('/')
    return (
        base.startswith('test_') or base.endswith('_test.py')
        or 'tests' in parts or 'test' in parts
    )


def _deprioritize_tests(hits: list[dict], k: int) -> list[dict]:
    """Stable-reorder hits so implementation chunks come before test chunks,
    then cut to k.

    Tests describe behaviour in natural language, so they embed beautifully and
    crowd out the implementation the agent actually needs to edit — measured
    with eval/probe_retrieval_scale.py: 4 of the top 5 hits for a behavioural
    query were test functions (docs/evaluation.md#retrieval-probes). Ranking
    *within* each group is preserved, so a test chunk still surfaces when
    little else matches.
    """
    impl = [h for h in hits if not _is_test_chunk(h.get('metadata') or {})]
    tests = [h for h in hits if _is_test_chunk(h.get('metadata') or {})]
    return (impl + tests)[:k]


def retrieve(query: str, repo: str | None = None, k: int = 5,
             max_distance: float | None = None) -> list[dict]:
    """Return top-K chunks most semantically similar to the query.

    Over-fetches 2k candidates, drops anything past the relevance floor
    (`max_distance`, default from RETRIEVAL_MAX_DISTANCE; None = no floor),
    then de-prioritizes test-file chunks so implementation code ranks first.
    Returns [] on an empty query, when nothing clears the floor, or on any
    retrieval failure (logged). An empty result is meaningful: it tells the
    caller "nothing relevant was found" instead of handing back confident junk
    (docs/retrieval.md)."""
    if not query or not str(query).strip():
        return []

    if max_distance is None:
        max_distance = _max_distance_from_env()

    try:
        qvec = get_embedder().encode(query).tolist()
        kwargs = {'query_embeddings': [qvec], 'n_results': max(k * 2, k)}
        if repo:
            kwargs['where'] = {'repo': os.path.abspath(repo)}
        res = get_collection().query(**kwargs)
    except Exception as e:
        log.error("retrieval query failed: %s", e)
        return []

    # Chroma returns parallel lists; guard against empty/missing fields.
    ids   = (res.get('ids')        or [[]])[0]
    docs  = (res.get('documents')  or [[]])[0]
    metas = (res.get('metadatas')  or [[]])[0]
    dists = (res.get('distances')  or [[]])[0]

    out = []
    for i in range(len(ids)):
        dist = dists[i] if i < len(dists) else None
        if max_distance is not None and dist is not None and dist > max_distance:
            continue   # relevance floor: junk stops here, not in the prompt
        out.append({
            'id':       ids[i],
            'code':     docs[i]  if i < len(docs)  else '',
            'metadata': metas[i] if i < len(metas) else {},
            'distance': dist,   # smaller = more similar
        })
    return _deprioritize_tests(out, k)


# ───────────────────────────────────────────────────────────────────────────
# Call graph (who calls what) using Python's built-in ast module
# ───────────────────────────────────────────────────────────────────────────

def build_call_graph(root: str) -> dict[str, set[str]]:
    """
    Build a {caller_function: {called_function, ...}} map across the repo.
    Uses Python's `ast` module — static, no execution.
    """
    graph: dict[str, set[str]] = {}

    for fpath in walk_py_files(root):
        try:
            with open(fpath, encoding='utf-8') as f:
                tree = ast.parse(f.read())
        except (SyntaxError, UnicodeDecodeError):
            continue  # skip unparseable files

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                caller = f"{fpath}::{node.name}"
                graph.setdefault(caller, set())

                # find every Call(...) inside this function's body
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call):
                        # callee could be `foo()` (Name) or `obj.foo()` (Attribute)
                        if isinstance(inner.func, ast.Name):
                            graph[caller].add(inner.func.id)
                        elif isinstance(inner.func, ast.Attribute):
                            graph[caller].add(inner.func.attr)
    return graph


# ───────────────────────────────────────────────────────────────────────────
# Context assembler: pack top-K chunks under a token budget
# ───────────────────────────────────────────────────────────────────────────

def assemble_context(query: str, repo: str = None, k: int = 10, token_budget: int = 4000) -> str:
    """
    Retrieve top-K chunks for `query`, pack as many as fit under `token_budget`.
    Returns one string ready to drop into an LLM prompt.

    File headers are REPO-RELATIVE when `repo` is given. Chunks are indexed by
    absolute path (see index_repo), but an absolute path is the wrong thing to
    show a model: it is the only place the Planner learns how to spell a file,
    so it copies the shape it sees into `files_to_touch`. Handed
    `/var/agent/workspaces/<uuid>/repo/calculator.py`, it emitted
    "repo/calculator.py" — which then resolved one level below the workspace and
    made every single edit look like it was outside the plan.

    Relative paths are also what the Coder's edit_file takes, so this keeps one
    spelling of a path across all three agents — and keeps a throwaway workspace
    UUID out of the prompt.
    """
    chunks = retrieve(query, repo=repo, k=k)
    root = os.path.abspath(repo) if repo else None

    out_parts = []
    used = 0

    for c in chunks:
        md = c.get('metadata') or {}   # tolerate chunks with missing metadata
        fpath = md.get('file', '?')
        if root and isinstance(fpath, str) and fpath != '?':
            try:
                # Only rewrite paths that really live under the repo; relpath
                # would happily return '../../..' for anything else.
                if os.path.commonpath([root, os.path.abspath(fpath)]) == root:
                    fpath = os.path.relpath(fpath, root)
            except ValueError:
                pass   # different drives on Windows — leave it absolute
        header = f"\n# {fpath} (lines {md.get('start_line', '?')}-{md.get('end_line', '?')})\n"
        block  = header + c['code']
        cost   = count_tokens(block)

        if used + cost > token_budget:
            break
        out_parts.append(block)
        used += cost

    return '\n'.join(out_parts)


# ───────────────────────────────────────────────────────────────────────────
# Smoke test — runs only when this file is executed directly
#   usage: python retrieval.py [path-to-repo]
# ───────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import sys

    # Configure logging so that all log.info / log.warning messages are
    # printed to the terminal during a smoke-test run. Without this, every
    # log call is silently dropped because no handler is attached.
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s  %(message)s',
        datefmt='%H:%M:%S',
    )

    test_repo = sys.argv[1] if len(sys.argv) > 1 else str(BASE_DIR.parent)

    print(f"\n=== INDEXING {test_repo} ===")
    n = index_repo(test_repo)
    print(f"Indexed {n} chunks.\n")

    print("=== RETRIEVAL TEST ===")
    queries = [
        "function for extracting proofs",
        "how to handle rate diff problem"
    ]
    for q in queries:
        print(f"\n🔍 Query: {q!r}")
        for r in retrieve(q, repo=test_repo, k=3):
            md = r['metadata']
            fname = os.path.basename(md['file'])
            print(f"   [{md['kind']:8}] {md['name'][:40]:40}  ({fname}:{md['start_line']})  dist={r['distance']:.3f}")

    print("\n=== CALL GRAPH ===")
    graph = build_call_graph(test_repo)
    for caller, callees in graph.items():
        short = os.path.basename(caller)
        print(f"   {short} → {sorted(callees)}")

    print("\n=== CONTEXT ASSEMBLER (under 500 tokens) ===")
    ctx = assemble_context("arithmetic operations", repo=test_repo, k=5, token_budget=500)
    print(ctx)
    print(f"\n(Total ≈ {count_tokens(ctx)} tokens)")
