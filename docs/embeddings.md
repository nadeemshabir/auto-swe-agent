# Choosing the embedding model

The decision record for which model embeds code chunks, why, and how to change
it. Companion to [master-plan.md](master-plan.md) §2, which decided that
embeddings are *one* retrieval signal rather than the backbone.

---

## TL;DR

Current default is `all-MiniLM-L6-v2` — a **general-purpose text** model with a
**256-token window**, chosen originally for size, not for code. The
recommended replacement is:

```bash
EMBED_MODEL=jinaai/jina-embeddings-v2-base-code
EMBED_TOKEN_LIMIT=8192
```

Both are already wired (`agent/retrieval.py`); the embedding cache is keyed by
model name, so switching can never serve stale vectors from the old model.

**Treat this as a hypothesis until experiment E5 runs.** Benchmark wins do not
automatically transfer to this workload (GitHub issue text → the one function
that needs changing, inside a single repo).

---

## Why this model

### 1. It fixes the truncation defect at the same time — the real reason

The measured defect in `future-goals.md` §2.3 is that chunks longer than the
embedder's window are embedded on their first ~256 tokens only; the rest is
invisible to search. The project's own fixture demonstrates it: a 397-token
function whose purpose is stated 40 lines in gets outranked on its own core
behaviour.

`jina-embeddings-v2-base-code` has an **8192-token window — 32× larger**. Nearly
every real function fits whole. That turns a model swap into a fix for a
separate, already-measured bug, which is why it outranks "the model with the
best leaderboard score" for this project.

### 2. It is trained on code, in the languages now being chunked

MiniLM is a general text model. Jina's code variant is trained on code and
covers ~30 programming languages — which matters more now that
`agent/languages.py` indexes JavaScript, TypeScript, Go, Java, Rust, C, C++
and Ruby, not just Python.

### 3. It fits the deployment

161M parameters, 768 dimensions, Apache 2.0. It runs on CPU in a worker
container, needs no API key, and sends no source code to a third party —
preserving the property that this system can be pointed at a private repo
without code leaving the machine.

---

## The alternatives, and why not them

| Model | Params | Context | Why not (here) |
|---|---|---|---|
| **jina-embeddings-v2-base-code** | 161M | **8192** | ← **recommended**: long context fixes §2.3, Apache 2.0, CPU-friendly, ~30 languages |
| `all-MiniLM-L6-v2` (current) | 22M | 256 | general text, not code; the 256-token window *is* defect §2.3 |
| CodeRankEmbed | 137M | 8192 | strong code-retrieval scores, similar size; a reasonable second candidate for E5 |
| nomic-embed-code | 7B | 8192 | best open code scores, but ~14 GB — unusable in a worker container and far too slow to index per run |
| SweRankEmbed-Large | 7B | — | trained specifically for *GitHub-issue localization* (exactly this task) — the right idea at an unusable size; watch for a small variant |
| jina-code-embeddings-0.5b / 1.5b | 0.5–1.5B | 32k | higher scores, but CC BY-NC (non-commercial) and heavy for per-run indexing |
| voyage-code-3 / voyage-code-4 | API | — | strong, but costs money per index **and ships your source to a third party** — breaks the private-repo property |
| EmbeddingGemma-300m | 300M | 2048 | fine general CPU option; no code specialization advantage over Jina here |

The published CoIR/CodeRAG numbers put the code-trained models clearly ahead of
general text models on code retrieval, and Jina's code variant ahead of
`voyage-code-002` on the CodeRAG average — but see the caveat below before
treating any of that as predictive.

---

## The honest caveats

**A leaderboard is not this workload.** CoIR measures things like docstring→
function and Stack Overflow Q&A. This system does GitHub-issue-text →
the-function-that-must-change, within one repository. SweRankEmbed exists
precisely because that is a different task. So E5 measures it here or the
claim stays a guess.

**No embedder survives bad naming.** Robustness work (CLARC, ICLR 2026) shows
every code embedder — code-specific ones included — degrades sharply when
identifiers are anonymized, because they lean heavily on identifier words. A
better embedder raises the ceiling; it does not remove the failure mode. That
is exactly why the layers above embeddings exist (`agent/localize.py`,
`agent/repomap.py`, `search_code`) and why `eval/cases/pagination-obfuscated/`
measures the degradation rather than hoping it away.

**Bigger costs indexing time.** Indexing happens per run, on the critical path
between clone and Planner. A 7B embedder would dominate end-to-end latency even
where it fits in memory.

---

## How to switch and verify

```bash
# 1. Point the indexer at the new model (cache is keyed by model name)
export EMBED_MODEL=jinaai/jina-embeddings-v2-base-code
export EMBED_TOKEN_LIMIT=8192

# 2. Confirm the truncation warnings disappear on a real repo
python -c "from agent import retrieval; retrieval.index_repo('.')" 2>&1 | grep -i truncat

# 3. Measure it (experiment E5) — the step that turns this into a claim
python -m eval.harness --json results-minilm.jsonl           # baseline first
EMBED_MODEL=jinaai/jina-embeddings-v2-base-code \
  EMBED_TOKEN_LIMIT=8192 python -m eval.harness --json results-jina.jsonl
```

Compare `resolution_rate`, `false_completion_rate` and `cost_per_resolved_usd`
across the two files. **Decision gate:** keep the new model only if resolution
rate improves or truncation warnings drop to zero without a regression. Record
the result here either way — a measured null result is a finding worth keeping,
and it is a better interview answer than an unmeasured upgrade.

Note: `sentence-transformers` must be able to download the model on first use.
In a network-restricted worker, pre-bake it into the image rather than relying
on runtime download.
