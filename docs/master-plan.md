# Master Plan — where this project is, and exactly what to do next

One document holding the whole arc: what the December 2026 audit found and
fixed, the retrieval redesign and why, and the ordered list of everything that
remains — each item with its effort, its files, and the evidence gate that
decides whether it ships. Companion docs: [audit-2026-12.md](audit-2026-12.md)
(full findings) and [future-goals.md](future-goals.md) (the original
measurements this plan builds on).

---

## 1. The thesis

This system's value is not "it has RAG" or "it has three agents." It is:

> **An issue→PR pipeline that never grades its own homework** — exact
> localization before guessed localization, structure before similarity,
> and an independent, deterministic verification gate deciding what the PR
> claims.

Every remaining work item below serves that thesis, and every architectural
claim gets a number from `eval/harness.py` before it is believed.

---

## 2. The retrieval decision (settled)

### The question
Dense embedding retrieval was the backbone: the Planner's entire view of the
codebase was top-k chunks for one query. Is that the right backbone — and what
happens when identifiers are meaningless?

### The evidence
- **Our own probes** (future-goals.md §2): dense retrieval is better than its
  reputation — identifiers are embedded inside chunk text, so exact-name
  recall@5 was 4/5. Its real failures were structural: constants never
  indexed, >256-token chunks silently truncated, no relevance floor, tests
  crowding out implementation.
- **The field** (checked 2026-12): Claude Code *dropped* its vector DB for
  agentic search (grep/glob/read), citing staleness, privacy and reliability;
  Sourcegraph Cody dropped required embeddings for its search engine; Aider
  uses no embeddings at all — a tree-sitter defs/refs graph ranked with
  personalized PageRank; a survey of 11 agent codebases found zero using
  built-in vector retrieval. Cursor is the counter-example: a custom-trained
  code embedder measurably helps (+12.5% answer accuracy), *as one tool
  beside grep*, with gains concentrated on 1,000+-file repos.
- **Robustness research** (CLARC, ICLR 2026): every tested code embedder —
  including code-specific ones — degrades sharply under identifier
  anonymization. Bad names hurt *all* lexical/semantic methods; only
  structure and execution signals survive.

### The decision
**Demote embeddings from backbone to optional tool; promote structure and
exact signals.** Localization now layers by trustworthiness:

| Trust | Signal | Mechanism | Named-blind? |
|---|---|---|---|
| 1 | Exact locations | `agent/localize.py` — tracebacks + named identifiers → file:line | ✅ |
| 2 | Structure | `agent/repomap.py` — defs/refs graph + personalized PageRank, token-budgeted map | ✅ |
| 3 | Exact text | `search_code` (grep tool) | ❌ needs literal text |
| 4 | Similarity | `retrieve_context` (embeddings) — helper, no longer load-bearing; indexing failure degrades instead of killing the run | ❌ degrades on bad names |
| 0 | Execution | Red→Green reproduction + independent verification — the only signal that cannot be fooled by naming at all | ✅ |

This is implemented (Phase A below). The honest answer to "what if every name
is meaningless?": layers 0–2 still work; 3–4 degrade — same as every major
tool, now with the experiment to prove it (E3 below).

---

## 3. State of the branch (`audit/p0-p1-improvements`)

### Phase 0 — audit fixes (done, tested)
- **P0-1** Host-side test subprocesses get a scrubbed environment (no
  GITHUB_TOKEN / API keys reachable from untrusted test code).
- **P0-2** Webhook dedup is an atomic insert-first claim on the unique
  `delivery_id`; stuck claims are redeliverable; DB-down fails open.
- **P1** Independent verification gate (baseline suite run after clone,
  verification run after the Coder, verdict `passed / failed_regression /
  failed_preexisting / no_tests / error` in PR + DB + Reviewer input).
- **P1** `search_code` tool; retrieval defect fixes (constants chunks,
  truncation flag, optional `RETRIEVAL_MAX_DISTANCE` floor, test-chunk
  de-prioritization, re-index on edit); sandbox-under-compose mount fix;
  eval harness + `pagination-offbyone` case.

### Phase A — retrieval redesign (done, tested)
- `agent/repomap.py` — stdlib-only structural map (ast defs/refs → file graph
  → personalized PageRank → token-budgeted render; `REPO_MAP_TOKENS`, default
  1500). Given to the Planner *and* the Coder.
- `agent/localize.py` — deterministic KNOWN LOCATIONS block from tracebacks
  and issue-named identifiers; shown to the Planner first.
- Planner prompt restructured: locations → map → semantic snippets, in trust
  order; Coder task carries the map once.
- Semantic indexing failure is now non-fatal (`index_error` no longer ends a
  run); embedder swappable via `EMBED_MODEL` + `EMBED_TOKEN_LIMIT`.

### Phase C — concern verification + multi-language (done, tested)
**The gap:** the Reviewer would name an edge case, the Coder would claim it was
handled, the suite would pass — and the PR printed *"Concerns addressed"*
although nothing had checked that a test for that case existed. The system's
only deterministic oracle was never pointed at the Reviewer's findings.

- `ReviewerOutput.testable_concerns` — the Reviewer must now split concerns
  into those a regression test could settle and those it could not.
- Testable concerns become a hard demand in the feedback task
  (`[TEST REQUIRED]` + an explicit mandate to add a failing-then-passing test).
- `_count_tests()` parses pytest's summary; `_audit_concerns()` compares the
  suite's size across the review round → `tests_added` / `no_tests_added` /
  `unknown` / `not_applicable`. No extra model call.
- The PR body no longer claims anything it did not check: every concern is
  labelled *test coverage added* / *no test was added for this* / *not
  verifiable by test*, and a missing regression test gets a ❗ callout.
  `"Concerns addressed"` is gone and a test forbids its return.
- **Limit, stated plainly:** this proves tests were *added*, not that they
  cover the specific concern. Proving that needs each new test run against the
  pre-fix code (Red→Green per concern) — listed as N6.

**Multi-language chunking** (`agent/languages.py`): a declarative tree-sitter
registry — each language declares which node types are functions, classes,
imports and constants; one generic walker emits the existing chunk schema.
JavaScript, TypeScript, TSX, Go, Java, Rust, C, C++, Ruby. Pinned per-language
wheels (not `tree-sitter-language-pack` 2.x, which downloads grammars at
runtime — wrong for a worker container). Every grammar is optional: a missing
package disables that language only, and Python is untouched. `parse_file`
dispatches by extension; `walk_source_files` replaces `walk_py_files` in
`index_repo`.
*Known limit:* `agent/repomap.py` is still Python-only (it uses `ast`).
Extending it to the tree-sitter registry is N7.

### Phase B — measurement of the naming question (done, tested)
- `eval/cases/pagination-obfuscated/` — identical bug to
  `pagination-offbyone`, meaningless names (`zq1`, `zq2`), issue text that
  deliberately names nothing. Harness tests prove: the bug is real, the repo
  map surfaces the right file with zero naming signal, a structure-guided
  scripted agent resolves it, a lying agent is still caught.

Test suite: 59 (baseline) → 96 (audit) → 114 (redesign) → **145 passing**. Nothing weakened.

---

## 4. The experiments to run (needs API keys + ~$5–15; not run here)

These produce the numbers that make every claim defensible. Grow
`eval/cases/` to ~10 cases first (each fixture <50 lines; add 2–3 obfuscated
twins), then:

| # | Question | Command |
|---|---|---|
| E1 | Does the Planner earn its call? | `python -m eval.harness --json r.jsonl` vs `--no-planner` |
| E2 | Does the Reviewer catch anything? | vs `--no-reviewer` |
| E3 | **Bad names: how much do we lose?** | full suite on normal vs obfuscated twins |
| E4 | Do embeddings add anything over map+grep? | vs `--no-retrieval` |
| E5 | Code-trained embedder worth it? | re-run E4 with `EMBED_MODEL=jinaai/jina-embeddings-v2-base-code`, `EMBED_TOKEN_LIMIT=8192` — see [embeddings.md](embeddings.md) |
| E6 | Model routing | per-role `*_MODEL` sweeps; compare cost_per_resolved_usd |

Decision gates: keep embeddings only if E4 shows a resolution-rate gain;
swap the embedder only if E5 beats E4's delta; publish E3 in the README
either way — a measured degradation story is stronger than a hidden one.

---

## 5. Remaining work, in order

### Next (build in this order)
| # | Item | What it is | Effort | Files | Gate / note |
|---|---|---|---|---|---|
| N1 | **Run E1–E4** | the ablation numbers; README gets a results table | ½ day + ~$10 | eval/ | blocks every "it works" claim |
| N2 | **CI failure recovery** (M16) | `check_suite` webhook → fetch failing log → re-enter Coder with log as KNOWN LOCATIONS-style context → push fix commit | 1–2 days | app/main.py, workers/tasks.py, agent/github.py | biggest capability gap vs Devin |
| N3 | **Respond to PR review comments** | `pull_request_review_comment` → same feedback loop as the Reviewer's | 1 day | same as N2 | human-in-the-loop story |
| N4 | **Context compaction** | summarize/evict old tool results when history nears the model's window; must be provider-aware (messages are vendor-native) | 1–2 days | agent/loop.py, providers | closes the context-exhaustion open item |
| N5 | **Plan-approval mode** | optional: post plan, act only after a maintainer 👍 / label | ½ day | app, workers | Devin-style interactive planning, cheap |
| N6 | **Per-concern Red→Green** | run each newly added test against the pre-fix code (stash the source fix, keep the tests) to prove it actually catches the concern | 1 day | workers/tasks.py | upgrades the concern audit from "tests grew" to "this test proves that case" |
| N7 | **Repo map for all languages** | port `agent/repomap.py` off `ast` onto the `agent/languages.py` registry so non-Python repos get structural ranking too | 1 day | agent/repomap.py, agent/languages.py | currently non-Python repos get chunking but no structural map |

### Open decisions (yours, documented in audit §2)
| # | Decision | Options |
|---|---|---|
| D1 | Docker socket in the worker (root-equivalent) | socket proxy allowlisting run/exec/rm · rootless daemon · per-run K8s Jobs |
| D2 | Crash-redelivery gap (~35 min issue lockout) | redelivery-aware reap keyed on run_id + Redis `visibility_timeout` tuning |

### Later (P3 — only with eval evidence or real demand)
Indentation-tolerant `edit_file` · `run_command` allowlist (linter,
type-checker) · reranking stage · chunk-splitting for oversized defs (likely
moot once E5 settles the long-context embedder) · trace-viewer dashboard over
`/runs/{id}/steps` · distributed rate limiting · more grammars in the language
registry (each is ~8 lines + a pinned wheel).

### Deliberately not doing
- **BM25/hybrid** — `search_code` covers exact-match more directly; your own
  §2.1 correction stands.
- **Persistent/cross-run vector store** — D19's reasoning holds; staleness
  and cleanup costs outweigh re-index cost at this scale.
- **A fourth agent** — verification stayed deterministic on purpose.

---

## 6. The interview narrative (memorize this shape)

1. *"I built the standard RAG pipeline — then measured it"* (probes: recall,
   truncation, constants gap).
2. *"The measurements and the field pointed the same way"* — Claude Code
   dropped vector search; Aider ranks structure; Cursor keeps embeddings but
   only as one tool with a custom model. So I re-layered localization by
   trust: exact → structural → lexical → semantic, with execution as judge.
3. *"I made the failure mode I feared into a benchmark"* — the obfuscated
   twin cases measure exactly how much bad naming costs each configuration.
4. *"And the PR never takes the agent's word for it"* — baseline-vs-after
   independent verification, regression called out in red.

Every sentence above is backed by code on this branch and (after N1) by a
number in the README.
