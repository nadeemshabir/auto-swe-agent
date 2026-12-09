"""
tests/test_embedding_config.py
The embedder settings in agent/retrieval.py: how EMBED_TRUST_REMOTE_CODE,
EMBED_MODEL_REVISION and EMBEDDING_CACHE_DIR are parsed, what reaches
SentenceTransformer, and what goes into the embedding-cache key.

Some models — jinaai/jina-embeddings-v2-base-code, the code-trained candidate
in docs/retrieval.md — ship their own modelling code, which transformers runs
only with trust_remote_code=True. get_embedder() used to call
SentenceTransformer(name) with nothing else, so such a model could not load as
designed whatever the configuration said.

Without trust_remote_code such a model is worse than unloadable: when its
config's model_type is one transformers knows (Jina's says 'bert'), it loads
without error as transformers' own class with randomly initialised weights,
so get_embedder() now refuses it.

The settings are read when the module is imported, so each test executes a
fresh, private copy of agent/retrieval.py under exactly the environment it
needs. The shared agent.retrieval module that other tests use is never
touched, and SentenceTransformer is replaced by a recorder: nothing is
downloaded and no model is loaded — except in one test, which loads a tiny
model it builds in tmp_path, with the network blocked.
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import json
import logging
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

RETRIEVAL_PY = Path(__file__).resolve().parent.parent / "agent" / "retrieval.py"

# Every variable agent/retrieval.py reads. Each test starts with all of them
# unset, because the process may already hold values that another module
# loaded from a developer's .env.
SETTINGS = (
    "EMBED_MODEL", "EMBED_TOKEN_LIMIT", "EMBED_TRUST_REMOTE_CODE",
    "EMBED_MODEL_REVISION", "EMBEDDING_CACHE_DIR", "RETRIEVAL_MAX_DISTANCE",
)

PINNED = "0123456789abcdef0123456789abcdef01234567"   # a made-up commit sha
CODE = "def paginate(items, size):\n    return items[:size]\n"

_module_ids = itertools.count()


@pytest.fixture
def load(monkeypatch):
    """load(returns=None, **env) -> (module, calls).

    Imports a private copy of agent/retrieval.py with exactly `env` set among
    SETTINGS; its SentenceTransformer only appends (args, kwargs) to `calls`
    and returns `returns` (a bare object when None).
    """
    def _load(returns: object = None, **env: str):
        for name in SETTINGS:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        spec = importlib.util.spec_from_file_location(
            f"_retrieval_under_test_{next(_module_ids)}", RETRIEVAL_PY)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        calls: list[tuple[tuple, dict]] = []

        def recording_sentence_transformer(*args, **kwargs):
            calls.append((args, kwargs))
            return object() if returns is None else returns

        monkeypatch.setattr(module, "SentenceTransformer", recording_sentence_transformer)
        return module, calls

    return _load


# ── what reaches SentenceTransformer ─────────────────────────────────────────

def test_default_load_is_a_plain_call(load):
    """Nothing set: the call is exactly what it always was."""
    module, calls = load()
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {})]


def test_trust_remote_code_and_revision_reach_sentence_transformer(load):
    module, calls = load(
        EMBED_MODEL="jinaai/jina-embeddings-v2-base-code",
        EMBED_TRUST_REMOTE_CODE="true",
        EMBED_MODEL_REVISION=PINNED,
    )
    module.get_embedder()
    assert calls == [(
        ("jinaai/jina-embeddings-v2-base-code",),
        {"trust_remote_code": True, "revision": PINNED},
    )]


def test_a_revision_pin_alone_does_not_trust_remote_code(load):
    module, calls = load(EMBED_MODEL_REVISION=f"  {PINNED}  ")
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {"revision": PINNED})]


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_truthy_values_turn_remote_code_on(load, raw):
    module, calls = load(EMBED_TRUST_REMOTE_CODE=raw)
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {"trust_remote_code": True})]


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "off", "tru", "enabled"])
def test_anything_else_keeps_remote_code_off(load, raw):
    """Fail closed: a typo must never run a model repository's code."""
    module, calls = load(EMBED_TRUST_REMOTE_CODE=raw)
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {})]


def test_remote_code_is_announced_in_the_log(load, caplog):
    module, _ = load(EMBED_TRUST_REMOTE_CODE="true")
    with caplog.at_level(logging.WARNING, logger="agent.retrieval"):
        module.get_embedder()
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("EMBED_TRUST_REMOTE_CODE" in m and "unpinned" in m for m in warnings), warnings


# ── a model that ships its own modelling code ────────────────────────────────

JINA = "jinaai/jina-embeddings-v2-base-code"
# From jina-embeddings-v2-base-code's config.json, whose model_type is 'bert'.
JINA_AUTO_MAP = {
    "AutoConfig": "jinaai/jina-bert-v2-qk-post-norm--configuration_bert.JinaBertConfig",
    "AutoModel": "jinaai/jina-bert-v2-qk-post-norm--modeling_bert.JinaBertModel",
}


def loaded_model(**config) -> SimpleNamespace:
    """A stand-in for what SentenceTransformer returns, as far as get_embedder
    looks: the underlying transformers model and its config."""
    return SimpleNamespace(transformers_model=SimpleNamespace(config=SimpleNamespace(**config)))


def test_a_model_with_its_own_code_is_refused_without_remote_code(load):
    """Loaded without trust_remote_code it would embed with transformers' own
    BERT and random weights, cached and reported under Jina's name."""
    module, calls = load(returns=loaded_model(model_type="bert", auto_map=JINA_AUTO_MAP),
                         EMBED_MODEL=JINA)
    with pytest.raises(RuntimeError, match="EMBED_TRUST_REMOTE_CODE is off"):
        module.get_embedder()
    assert module._EMB_MODEL is None

    # Final for the process: indexing embeds file by file, and each file must
    # not load the whole model again just to refuse it.
    with pytest.raises(RuntimeError, match="EMBED_TRUST_REMOTE_CODE is off"):
        module.get_embedder()
    assert len(calls) == 1


def test_with_remote_code_on_the_same_model_loads(load):
    model = loaded_model(model_type="bert", auto_map=JINA_AUTO_MAP)
    module, calls = load(returns=model, EMBED_MODEL=JINA, EMBED_TRUST_REMOTE_CODE="true")
    assert module.get_embedder() is model
    assert calls == [((JINA,), {"trust_remote_code": True})]


def test_a_model_without_its_own_code_loads_as_before(load):
    """MiniLM's config has no auto_map: the default path is unchanged."""
    model = loaded_model(model_type="bert")
    module, calls = load(returns=model)
    assert module.get_embedder() is model
    assert module.get_embedder() is model
    assert calls == [(("all-MiniLM-L6-v2",), {})]


@pytest.fixture
def no_network(monkeypatch):
    """Fail any connection or name lookup, and record the attempt."""
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("network access is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts


def _tiny_bert(path: Path, auto_map: dict | None = None) -> Path:
    """Save a tiny BERT with a tokenizer at `path`; with `auto_map`, its
    config names custom code the way Jina's does, model_type staying 'bert'."""
    from transformers import BertConfig, BertModel, BertTokenizerFast

    BertModel(BertConfig(vocab_size=16, hidden_size=8, num_hidden_layers=1,
                         num_attention_heads=2, intermediate_size=16)).save_pretrained(path)
    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]"] + [f"w{i}" for i in range(11)]
    (path / "vocab.txt").write_text("\n".join(words) + "\n")
    BertTokenizerFast(vocab_file=str(path / "vocab.txt")).save_pretrained(path)
    if auto_map:
        config = json.loads((path / "config.json").read_text())
        config["auto_map"] = auto_map
        (path / "config.json").write_text(json.dumps(config))
    return path


def test_the_refusal_sees_what_the_real_libraries_load(load, monkeypatch, tmp_path, no_network):
    """The same check against the pinned sentence-transformers and
    transformers: they load the auto_map model without error, as their own
    BertModel, and get_embedder refuses it; a plain model still loads."""
    from sentence_transformers import SentenceTransformer

    own_code = _tiny_bert(tmp_path / "own-code", auto_map={
        "AutoModel": "someorg/custom-code--modeling_bert.CustomModel"})
    plain = _tiny_bert(tmp_path / "plain")

    stand_in = SentenceTransformer(str(own_code))
    assert type(stand_in.transformers_model).__name__ == "BertModel"

    module, _ = load(EMBED_MODEL=str(own_code))
    monkeypatch.setattr(module, "SentenceTransformer", SentenceTransformer)
    with pytest.raises(RuntimeError, match=r"auto_map in its config"):
        module.get_embedder()

    module, _ = load(EMBED_MODEL=str(plain))
    monkeypatch.setattr(module, "SentenceTransformer", SentenceTransformer)
    assert module.get_embedder().transformers_model is not None
    assert no_network == []


# ── the embedding-cache key ──────────────────────────────────────────────────

def test_cache_key_is_unchanged_when_neither_setting_is_used(load):
    """Existing caches stay valid: the default key is the one earlier versions
    wrote, sha1 of "<model>\\0<chunk text>"."""
    module, _ = load()
    expected = hashlib.sha1(f"all-MiniLM-L6-v2\0{CODE}".encode()).hexdigest()
    assert module.chunk_hash(CODE) == expected


def test_cache_key_separates_revisions_and_the_remote_code_flag(load):
    """A different revision can carry different weights, and the same model
    loaded with and without its own code can embed differently, so none of
    these may share cached vectors."""
    keys = {
        "default": load()[0].chunk_hash(CODE),
        "pinned": load(EMBED_MODEL_REVISION=PINNED)[0].chunk_hash(CODE),
        "another pin": load(EMBED_MODEL_REVISION="f" * 40)[0].chunk_hash(CODE),
        "remote code": load(EMBED_TRUST_REMOTE_CODE="true")[0].chunk_hash(CODE),
        "both": load(EMBED_TRUST_REMOTE_CODE="true",
                     EMBED_MODEL_REVISION=PINNED)[0].chunk_hash(CODE),
    }
    assert len(set(keys.values())) == len(keys), keys


# ── EMBEDDING_CACHE_DIR ──────────────────────────────────────────────────────

def test_blank_embedding_cache_dir_means_the_default(load):
    """A blank EMBEDDING_CACHE_DIR — an `EMBEDDING_CACHE_DIR=` line in a .env
    given to `docker run --env-file`, or a compose file passing
    ${EMBEDDING_CACHE_DIR:-} — must not become Path(''), the working
    directory. (The shipped docker-compose.yml passes the worker image's cache
    directory instead; tests/test_compose_env.py checks that.)"""
    module, _ = load(EMBEDDING_CACHE_DIR="")
    assert module.CACHE_DIR == RETRIEVAL_PY.parent / ".embedding_cache"


def test_embedding_cache_dir_is_honoured(load, tmp_path):
    module, _ = load(EMBEDDING_CACHE_DIR=str(tmp_path / "vectors"))
    assert module.CACHE_DIR == tmp_path / "vectors"
