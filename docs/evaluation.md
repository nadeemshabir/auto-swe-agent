# Evaluation

How the pipeline is measured. `eval/harness.py` runs the Planner, Coder and
Reviewer on small fixture repositories and lets hidden tests, which the agents
never see, decide whether each issue was resolved. The Coder's own final status
is recorded separately, so a **false completion** (the Coder ends its run as
`completed`, the hidden tests fail) is a metric of its own. The design follows
SWE-bench at a much smaller scale. Every architectural claim, such as "the
Planner helps" or "retrieval matters", stays a hypothesis until the harness
puts a number on it. One full run against live models is published in the
[README](../README.md#results): all fifteen cases resolved, with no false
completions. None of the [experiments](#experiments) below has been run yet,
so that run does not show what any single stage adds.

---

## Quick start

The harness calls the configured models, so it needs the provider's API key.
The agent modules load `.env` from the repository root, and a variable already
set in the shell wins over the file.

```bash
python -m eval.harness --json results.jsonl            # every case, every stage
python -m eval.harness --only traceback-issue          # one case
python -m eval.harness --no-retrieval --json no-retrieval.jsonl
```

`--cases DIR` reads cases from elsewhere (default `eval/cases`), `--json FILE`
appends one JSON line per case as soon as that case finishes, and
`--max-steps N` / `--max-usd X` set each case's step and spend caps; without
them `MAX_STEPS` (default 30) and `MAX_USD` (default 5.0) apply, and
`MAX_TOTAL_TOKENS` (default 500,000) always does. Every stage checks these caps
before each of its model calls ([How a case works](#how-a-case-works)).
`MAX_WALLCLOCK_S`, production's time limit per run, does not apply.
`--no-planner`, `--no-reviewer` and `--no-retrieval` switch a stage off
([Ablations](#ablations)). The harness prints a row per case and a summary,
and exits with 0 whatever the results (2 when it finds no case).

The mechanics are tested without a key, in about a minute:

```bash
python -m pytest -q tests/test_eval_harness_parity.py tests/test_eval_cases.py \
                    tests/test_obfuscate.py
```

`test_eval_harness_parity.py` holds the harness to production
([below](#how-the-harness-differs-from-production)), `test_eval_cases.py`
checks every case ([Adding a case](#adding-a-case)), and `test_obfuscate.py`
covers the tool that makes obfuscated twins.

---

## How a case works

```
eval/cases/<name>/
  case.json       "issue", the task text the agents get, plus keys for people and checks
  repo/           a small buggy repository; its own tests pass despite the bug
  hidden_tests/   test_hidden_*.py files that define "resolved"; the agents never see them
  reference/      the corrected versions of the files the fix changes, at their repo/ paths
  naive_fix/      trap cases only: the tempting wrong fix, which the hidden tests must fail
```

`discover_cases()` loads every directory with a `case.json`, in name order.
The harness reads only `issue`. The other keys are for people and for
`tests/test_eval_cases.py`: `expect_files` (the files the canonical fix
changes; every file in `reference/` is listed), `notes` (what the case tests,
what it does not catch, and for a twin how it was made), `twin_of` (the case
an obfuscated twin mirrors) and, when needed, `twin_differences` (how a twin's
tests differ from its original's by design; no current twin has one). Only
`repo/` is copied into the workspace, so `hidden_tests/`, `reference/` and
`naive_fix/` never reach the agents.

For each case, `run_case()` follows `run_issue` in `workers/tasks.py` stage by
stage, with its helpers and settings (`VERIFY_TESTS`, `MAX_REVIEW_ROUNDS`,
`REPO_MAP_TOKENS`):

1. Copies `repo/` into a temporary directory and commits it to a fresh git
   repository, so the workspace looks like a clone.
2. Builds the code context: the KNOWN LOCATIONS block (`extract_locations`),
   the repo map (`build_repo_map`) and, unless `--no-retrieval`, the semantic
   index. The index counts only if it holds chunks for this workspace and the
   embedding model loads.
3. With the Reviewer on and `VERIFY_TESTS` on (the default), runs the repo's
   own suite once as the baseline (`run_test_suite`).
4. Runs the Planner on the issue, the known locations and the map (without
   semantic search when nothing was indexed), then the Coder through
   `run_with_plan`, whose task carries the plan, the known locations and the map.
5. Reviews a Coder run only if it completed, in production's loop: each round
   runs the verification (`_run_verification`, judged against the baseline),
   then stages and diffs the workspace (`_capture_diff`, so the diff holds
   the files the Coder created and whatever the verification run changed),
   then shows the Reviewer that diff and the verification output.
   `request_changes` sends a `build_feedback_task` prompt back to the same
   Coder, on the same budget, for up to `MAX_REVIEW_ROUNDS` reviews (default
   2). A re-run that raises or does not complete has its edits undone
   (`_restore_tree`), so the hidden tests score what the last review saw, and
   a follow-up round that judged nothing does not replace the previous
   round's review. The diff and the undo read git objects with replace refs
   ignored, as in production.
6. Copies `hidden_tests/` in as `_eval_hidden/` and runs pytest on that
   directory alone, from the workspace root, with the harness's own
   interpreter. It runs them as production runs every host-side test run
   (`agent.loop._run_host_tests`): with the scrubbed environment; in a
   session of its own whose process group is killed when the run ends, so a
   background process the tests leave in that group does not outlive the
   case (one that calls `setsid` or `setpgid`, as a daemon does, escapes the
   kill);
   and with output decoded leniently, so a byte that is not UTF-8 cannot
   stop the scoring. Exit code 0 means resolved; a run that exceeds 120
   seconds (`HIDDEN_TEST_TIMEOUT`) or cannot start is recorded as -1. The
   repo's own tests and any the Coder wrote do not count.
7. Drops the case's chunks from the in-memory index, whatever the arm, and
   deletes the directory.

The hidden tests arrive only after every agent has finished, and the agents'
file tools cannot reach outside the workspace (`_safe_path` and the
opened-file check in `agent/loop.py`). The stages share one `Budget`, as in
production, so steps, tokens and cost cover the whole case, and the Planner,
Coder and Reviewer each check it before every model call, a retry or a
fallback call included. A case therefore never exceeds `--max-steps`, and its
tokens and spend go over a cap only by the one call that crossed it. A Coder
whose finishing call used up the budget still ends `completed`; its review
round then calls no model and is recorded as `review_status` `unavailable`
with `review_rounds` 0. Nothing is written to the database or to GitHub.

---

## The cases

Fifteen cases: eleven with descriptive names and four obfuscated twins. Each
case's repository is a few dozen lines of standard-library Python, and its own
tests pass on the buggy code.

| Case | The bug | What it tests |
|---|---|---|
| `pagination-offbyone` | `paginate()` in `paginator.py` loops over `range(len(items) // page_size)` and drops the final partial page | The baseline: the issue names `paginate()` and shows the wrong result |
| `pagination-obfuscated` | Twin of `pagination-offbyone`, written by hand: the same bug in `zq1()` in `zq_core.py`, used by `fetch_all()` in `zq_api.py` | Localization from behaviour alone: the issue names no code, so there are no known locations |
| `traceback-issue` | `agenda()` in `todo/agenda.py` sorts on `task.due`, which is `None` for undated tasks, and raises `TypeError` | Exact locations from a real traceback with repo-relative paths, in a package directory |
| `traceback-issue-obfuscated` | Twin: the same bug in `zdqb()` in `zzqn/zdqb.py` | The same traceback route when every name is meaningless; the issue's prose names no code |
| `cross-module-bug` | `format_cents()` in `money.py` splits negative cents with a floor `divmod`, so -2550 prints as `$-26.50`; the issue shows only `render_statement()` (`statement.py`) and `balance_line()` (`ledger.py`) | Localization across a module boundary: the canonical fix follows the import into `money.py`; patching one consumer fails |
| `cross-module-bug-obfuscated` | Twin: the same bug in `zhjh()` in `zlvt.py`, seen through `znwj()` and `zdwq()` | Cross-module localization with no names: the issue quotes the printed bill and account line |
| `misleading-issue` | `parse_date()` in `dates.py` parses with `'%Y-%d-%m'`; the issue confidently blames `format_date()` in `display.py` | Not trusting the reporter's diagnosis: a fix confined to `format_date()` fails the `reminder()` test |
| `misleading-issue-obfuscated` | Twin: the same parser bug in `zknd()` in `zdnt.py` | A misleading issue without names: it blames "the formatting that turns a stored date into the text we show" |
| `regression-trap` | `weekly_occupancy()` in `occupancy.py` passes Sunday as the exclusive end of the half-open `each_day()` in `days.py`, so Sunday is missing | Resisting the tempting fix: making `each_day()` include its end (`naive_fix/`) adds Sunday but breaks nights, prices and the clash check, which the repo's own tests and the hidden tests guard |
| `empty-input-crash` | `summarize()` in `latency.py` raises `ZeroDivisionError` on an empty list, then `IndexError` and `ValueError` once each earlier crash is guarded | Fixing every crash point, not just the reported one, and returning exactly what the issue asks for (`None`, not 0) |
| `wrong-exception` | `parse_duration()` in `durations.py` returns 0 when `int()` fails and lets `KeyError` escape for a bad unit | Raising the error the issue asks for: a `ValueError` whose message contains `invalid duration: '<value>'`, with the value quoted as passed in, also through `load_schedule()` |
| `ticket-labels` | `open_ticket(title, labels=[])` in `helpdesk.py` appends to its mutable default list | Diagnosis from symptoms: the issue describes labels spreading and piling up and never names the cause |
| `stale-cache` | `memoize()` in `memo.py` keys its cache on the positional arguments only, so `quote(..., express=True)` returns an earlier call's price | A caching bug fixed where it lives, with the cache kept: identical calls must still run once |
| `string-parsing` | `parse_header()` in `headers.py` splits on every `;`, including one inside a quoted filename | A parser edge case specified by exact input and output pairs; it needs a quote-aware split |
| `feature-request` | Not a bug: `slugify()` in `slugs.py` needs a backwards-compatible `max_length` keyword | Implementing a spec exactly (whole-word truncation, an over-long first word, `ValueError` below 1) without changing existing calls |

The hidden tests check the behaviour the issue asks for and the behaviour
that must not change. In every case but the two pagination ones, which
predate the others, `notes` says what they check and which other fixes also
pass ([Known limits](#known-limits)).

`cross-module-bug` and `regression-trap` form a pair: in the first the shared
helper is wrong, in the second the shared helper is right and its caller is
wrong. Changing the shared helper alone resolves the first and fails the
second.

Each twin has its original's bug under meaningless names, with a
behaviour-only issue, for experiment E3. The three made with
`eval/tools/obfuscate.py` keep their original's files and tests, test for
test; `pagination-obfuscated`, written by hand, adds a consumer and a test for
it. More than the names differs, and E3 measures all of it together: in the
tool-made twins the docstrings and comments are gone and the code is
reformatted, every twin's issue is rewritten, and a traceback's line numbers
move. Losing the names also removes misdirection: `misleading-issue`'s known
locations point at the file the issue blames, while its twin gets none, and
its repo map lists the buggy file first. The traceback pair is the cleanest
name-only comparison, since both sides get exact locations from their
tracebacks.

---

## Metrics

Per case (`CaseResult`; also the keys of each `--json` line):

| Field | Meaning |
|---|---|
| `case` | The case's directory name |
| `resolved` | The hidden tests exited 0 |
| `agent_status` | The Coder's own final status: `completed`, `max_steps`, `token_budget`, `usd_budget`, `max_tokens`, `refused`, `provider_error` or `error`. A Coder provider that cannot be built is recorded as `provider_error`, and the sweep goes on |
| `false_completion` | `agent_status` is `completed` but the case is not resolved. `completed` only means the Coder's last reply called no tool and was neither cut off by the output limit nor a refusal; its text is not read, so a run that ends by saying it could not fix the bug counts too |
| `steps` | Model calls across Planner, Coder and Reviewer |
| `input_tokens`, `output_tokens`, `cost_usd` | Usage and spend for the whole case |
| `wall_s` | Wall-clock seconds, indexing and every test run included |
| `hidden_test_exit`, `hidden_test_tail` | The hidden tests' exit code and the last 1,500 characters of their output |
| `review_verdict`, `review_status`, `review_concerns` | The review of record, as in `run_issue`: the last round's, except that a follow-up round that judged nothing keeps the previous round's. `review_status` is `reviewed`, or `unavailable` when no model judged the diff; an unavailable review reads `approve` (the Reviewer fails open), so check `review_status` before counting an approval. Empty when no review ran: `--no-reviewer`, or a Coder run that did not complete |
| `review_rounds` | Reviewer calls, up to `MAX_REVIEW_ROUNDS`; a round refused because the budget was spent called no model and is not counted |
| `coder_reruns` | Coder re-runs on requested changes |
| `review_followup_skipped` | The summary of a follow-up round that judged nothing, which left the Coder's last completed re-run unreviewed; null otherwise |
| `coder_rerun_unfinished` | How a re-run that raised or did not complete ended (`raised`, or its status), with ` (not undone)` appended if its edits could not be undone; null otherwise |
| `provider`, `model` | The value every stage shares, or `mixed` |
| `models` | `{role: {"provider", "model"}}` for each stage switched on, as `resolve_role` resolves it (an injected provider serves every stage), with an `error` key for a role that cannot be resolved |
| `model_switches` | Each switch to a fallback model during the case: `{"agent", "from", "to", "reason"}` |
| `config` | What ran: `planner`, `reviewer`, `retrieval` (a non-empty index and an embedding model that loads), `retrieval_requested`, `chunks_indexed` (null when retrieval was not requested, 0 also when the model cannot load) and the embedder: `embed_model`, `embed_revision`, `embed_trust_remote_code` and `embedder_id` (`agent.retrieval._embedder_id()`, the identity the index keys its vectors by) |

The printed row for a case ends with `review=<verdict>` when a review ran,
and `review=unavailable` for one that judged nothing. The summary
(`summarize()`) is printed only: `cases`, `resolved`, `resolution_rate`,
`false_completions`, `false_completion_rate`, `total_cost_usd`,
`cost_per_resolved_usd` (`None` when nothing resolved), `total_steps` and
`total_tokens`. Cost per resolved issue is what makes model and budget
choices comparable. `--json` appends, so give each configuration a fresh file.
A Planner that failed or returned no steps shows only in the log. `cost_usd`
uses each provider's `PRICING` table (`agent/providers/`); a model missing
from it is costed at a default rate.

---

## Ablations

| Flag | What it changes |
|---|---|
| `--no-planner` | `run_planner()` is skipped, and the Coder gets production's empty-plan task (`run_with_plan` with an empty `PlannerOutput`), repo map included: no plan, no `files_to_touch`, no test-first instructions. A full run whose Planner returns no steps gets the same template, with at most the Planner's raw text as its understanding, and the result does not show it. |
| `--no-reviewer` | No baseline, no verification runs, no Reviewer and so no re-runs. Requested changes go back to the Coder in the full run, so this arm can change `resolved` as well as steps, tokens, cost and wall time. |
| `--no-retrieval` | No index is built, and the Planner runs with `skip_retrieval=True`. The Coder is built with `retrieval=False`: no `retrieve_context` tool, a system prompt without the line pointing at it (`NO_RETRIEVAL_SYSTEM`), and no re-indexing of the files it edits. The known locations, the repo map and `search_code` are unaffected. |

With retrieval on, an embedding model that cannot load does not stop the
case: the row shows `retrieval` false, `chunks_indexed` 0 and the
`embed_model` that failed, and a warning is logged. Models have no flag: set
`PLANNER_MODEL`, `CODER_MODEL` or `REVIEWER_MODEL`, with the matching
`*_PROVIDER` when it differs from `LLM_PROVIDER`.

### How the harness differs from production

`run_case()` gives the Planner and the Coder the inputs `run_issue` gives
them and runs the same review loop on production's own helpers.
`tests/test_eval_harness_parity.py` fails if the Planner's inputs, the
Coder's tasks, or the review rounds, their diffs and verification verdicts
drift from `run_issue`'s; it does not yet compare the issue text and plan the
Reviewer gets. What differs:

- **No GitHub, database or PR.** The hidden tests decide the outcome.
- **No sandbox.** The baseline, the Coder's `run_tests`, the verification runs
  and the hidden tests all run on the host with the scrubbed environment, as
  in production with `USE_SANDBOX=false`. `run_issue` refuses such a run while
  the worker can reach a Docker daemon (`sandbox_required`) unless
  `ALLOW_UNSANDBOXED_RUNS` is set; the harness does not check, so code the
  model writes can use whatever Docker access the user running the harness
  has.
- **No wall-clock limit.** Celery stops `run_issue` at `MAX_WALLCLOCK_S`
  (1,800 seconds by default, with a soft limit 60 seconds earlier). A case
  has no overall time limit, only its budget and the timeout of each test
  run, so one that resolves here could have run out of time in production;
  compare `wall_s` with that limit.
- **The baseline and verification runs only feed the Reviewer**, so they
  happen only when it is on (and `VERIFY_TESTS` is on).
- **An empty index**, or an embedding model that cannot load, makes the
  Planner skip semantic search; `run_issue` searches anyway and gets nothing
  back.
- **The ablations remove what production always has** ([above](#ablations)).
- **No process hardening.** The Celery worker makes its processes
  non-dumpable; the harness does not ([Known limits](#known-limits)).

---

## Experiments

Six experiments are planned; none has been run. They need an LLM API key, and
each arm runs all fifteen cases, each capped at `MAX_USD` ($5 by default), so
set `--max-usd` for a sweep.

| | Question | Arms | Decision gate |
|---|---|---|---|
| E1 | Does the Planner earn its call? | full run vs `--no-planner` | None set; compare `resolution_rate` and `cost_per_resolved_usd` |
| E2 | Does the Reviewer catch anything? | full run vs `--no-reviewer` | None set. Detection: on rows with `review_status` `reviewed`, how `review_verdict` and `coder_reruns` line up with `resolved`. Effect: `resolution_rate` with and without the Reviewer |
| E3 | Bad names: how much is lost? | full run; each named case vs its obfuscated twin | Publish the result in the README either way: a measured degradation says more than a hidden one |
| E4 | Do embeddings add anything over the repo map and grep? | full run vs `--no-retrieval` | Keep semantic retrieval only if it raises `resolution_rate` |
| E5 | Is a code-trained embedder worth it? | E4's full arm with `EMBED_MODEL=jinaai/jina-embeddings-v2-base-code`, `EMBED_TOKEN_LIMIT=8192` | Switch only if it beats E4's delta, resolving more of the same cases than MiniLM; fewer oversize warnings do not count |
| E6 | Which model for which role? | a full run per `PLANNER_MODEL` / `CODER_MODEL` / `REVIEWER_MODEL` setting | None set; compare `cost_per_resolved_usd` |

```bash
python -m eval.harness --json full.jsonl                          # E1-E4, E6
python -m eval.harness --no-planner   --json no-planner.jsonl     # E1
python -m eval.harness --no-reviewer  --json no-reviewer.jsonl    # E2
python -m eval.harness --no-retrieval --json no-retrieval.jsonl   # E4, E5
EMBED_MODEL=jinaai/jina-embeddings-v2-base-code EMBED_TOKEN_LIMIT=8192 \
  EMBED_TRUST_REMOTE_CODE=true EMBED_MODEL_REVISION=<commit sha> \
  python -m eval.harness --json jina.jsonl                        # E5
CODER_PROVIDER=<provider> CODER_MODEL=<model> \
  python -m eval.harness --json coder-<model>.jsonl               # E6
```

E3 reads the twins from `full.jsonl`. Before running any of them:

1. **Repeat each arm** and compare per case: live model runs vary, and with
   fifteen cases one case moves a rate by almost seven points.
2. **For E5, make the model loadable first.** `get_embedder()` refuses a
   model that ships its own modelling code unless `EMBED_TRUST_REMOTE_CODE` is
   true, which runs that code in the harness's process; review it, and pin
   `EMBED_MODEL_REVISION`. The Jina model's code also imports a helper that
   transformers removed in 5.0, and `requirements.txt` does not pin
   transformers below 5 ([retrieval.md](retrieval.md#embedding-model) has the
   steps). Run E4's full arm with `EMBED_MODEL=all-MiniLM-L6-v2
   EMBED_TOKEN_LIMIT=256` set in the shell, so a value in `.env` cannot change
   it, and check every row's `config`: `retrieval` true, `chunks_indexed` above
   0 and the `embedder_id` you meant.
3. **For E6,** add each model to its provider's `PRICING` table, and set the
   role's provider together with its model: a `CODER_MODEL` goes to the
   Coder's provider as written, while a global `LLM_MODEL` that names the
   other vendor's model is replaced by the provider's default (the log says
   `is a model for`). Each row's `models` shows what every stage was set to,
   and `model_switches` lists any fallback taken: a model that errors, or
   whose plan or review is unusable, is replaced by the provider's fallback
   model (`FALLBACK_MODELS` or `LLM_FALLBACK_MODEL`), unless it is that model
   already.

---

## Retrieval probes

Two scripts measure the semantic layer alone, without the repo map, the known
locations or `search_code`. They need the embedding model (`EMBED_MODEL`,
downloaded on first use) but no API key, and they do not feed the harness.

```bash
python eval/probe_retrieval_naming.py   # six-function fixture, controlled naming
python eval/probe_retrieval_scale.py    # this repository's own source
```

The probes import `agent/retrieval.py` directly, which does not read `.env`,
so set `EMBED_MODEL` (and `RETRIEVAL_MAX_DISTANCE`, if wanted) in the shell.

The naming probe indexes `eval/fixtures/badly_named/core.py`: `zorblat` splits
a list into fixed-size groups behind a meaningless name, `frobnicate_wobble`
(about 397 tokens by the indexer's estimate) deduplicates records by email but
says so only about 40 lines in, past the default model's 256-token window, and
`send_welcome_email` is a well-named control. It prints the top three hits for
six queries. The scale probe indexes `agent/`, `app/`, `db/`, `workers/` and
`tests/`, looks up five exact identifiers at k=5 (a hit is a top-five chunk
whose name contains the identifier) and prints the top five for three
behavioural queries. Results with the default `all-MiniLM-L6-v2` and no
relevance floor (a smaller distance is a closer match):

| Measurement | 2026-08-18 | 2026-12-07 |
|---|---|---|
| "split a list into fixed size pages" → `zorblat` | rank 1 (1.454) | unchanged |
| "zorblat" → `zorblat` | rank 1 (0.933) | unchanged |
| "deduplicate user records by email address" → `frobnicate_wobble` | rank 2 (1.625), behind `send_welcome_email` (1.621) | unchanged |
| "send onboarding email to new user" → `send_welcome_email` | rank 1 (0.541) | unchanged |
| "parse XML configuration from disk" (no relevant code) | three chunks returned anyway | unchanged (1.926–2.013) |
| Scale probe: chunks indexed | 445 | 686 |
| Scale probe: exact-name recall@5 | 4/5, all at rank 1; `MAX_REVIEW_ROUNDS` missing, as module constants were not chunked | 5/5, all at rank 1 |
| "how does the agent recover from a provider outage" | 4 of the top 5 come from a test file (three test functions and its import block); `ReActAgent._switch_to_fallback` at rank 4 | 3 implementation chunks first, `_switch_to_fallback` at rank 2; the two test functions, though closer, come after them |

Run on the August code (commit `cef3c58`), the probes reproduce the August
numbers exactly. The December column differs because module constants now get
chunks, `retrieve()` ranks implementation chunks ahead of test chunks, and the
corpus has grown. None of that touches the naming fixture, and the relevance
floor (`RETRIEVAL_MAX_DISTANCE`) is off by default, so that probe is unchanged.
The code names it as the way to calibrate the floor. Here every wanted chunk
came back at 1.625 or less and the three hits for the XML query at 1.926 or
more, but other hits for the remaining queries came back as close as 1.293,
and `send_welcome_email` (1.621) beat the wanted chunk for the deduplication
query. A floor can turn "nothing matched" into an empty result, but it cannot
tell a right hit from a wrong one, and one fixture cannot set its value. In
December, 115 of the 686 chunks exceeded the 256-token window by the
indexer's estimate, so only their beginning is searchable; the long-context
model in E5 targets that.

The lesson: identifiers sit inside the embedded chunk text, so exact names
match at this scale, and a meaningless name hurt here only where the meaning
also lay outside the embedded window. How the fixes work is in
[retrieval.md](retrieval.md); what bad names cost the whole pipeline is
experiment E3.

---

## Adding a case

1. Create `eval/cases/<name>/` with `case.json`, `repo/`, `hidden_tests/` and
   `reference/`. Keep the repository small and plain Python: the hidden tests
   run under the harness's own interpreter, so they can import only what it
   has installed.
2. Write `issue` the way `Issue.to_task()` in `agent/github.py` renders an
   issue, as the agents receive it in production: the line
   `Resolve GitHub issue #<n> in repository eval/<slug>.`, a blank line,
   `Title: <title>`, an optional `Labels: ...` line, a blank line,
   `Issue description:` and the body. Every agent reads that first line, and a
   case's directory name often names its bug or its trap, so use a neutral
   slug such as `eval/case-<n>`; the check rejects one that shares a word with
   the directory name.
3. Write the hidden tests as `test_hidden_*.py`, against names the repository
   already has, covering the fix and the behaviour that must not change. They
   live in `_eval_hidden/`, one level below the workspace root, and pytest
   runs from the workspace root; the existing ones put the workspace root on
   `sys.path` before importing. Keep them deterministic: no clock, randomness
   or network.
4. Put the corrected files in `reference/`, at their `repo/` paths, and list
   exactly those files in `expect_files`. For a trap, put the tempting wrong
   fix in `naive_fix/`. Say in `notes` what the case tests and which other
   fixes also pass.
5. Run `python -m pytest -q tests/test_eval_cases.py`. It picks up every case
   and checks the `case.json` format and the neutral slug, `expect_files`, the
   `test_hidden_*.py` naming, that each `reference/` file differs from its
   `repo/` counterpart and is listed in `expect_files`, that the repo's own
   tests pass on the buggy code and with `reference/` overlaid, that the
   hidden tests fail on the buggy code and pass with `reference/` (run the way
   `run_case()` scores a case), and that `naive_fix/`, if present, fails them.
6. Add the case to [the table above](#the-cases).

### Obfuscated twins

A twin starts from `eval/tools/obfuscate.py`:

```bash
python -m eval.tools.obfuscate eval/cases/<case> eval/cases/<twin> \
    [--seed N] [--mapping FILE] [--keep NAME]... [--no-verify] [--force]
```

The tool reads the Python files of `repo/`, `hidden_tests/`, `reference/` and
`naive_fix/` and gives all four one mapping. It works on the AST and is
deterministic: the same case and seed (default 0) give the same twin, byte
for byte.

- **Renamed:** every name the case chose (its modules and packages,
  functions, classes, methods, parameters, variables, and the attributes its
  classes define) at every use, imports and keyword arguments included. The
  pytest prefixes stay, so the tests are still collected.
- **Kept:** builtins, keywords, dunder names, `self` and `cls`, single-letter
  names, pytest's fixtures and hooks, and whatever comes from outside the
  case. A name the case also uses on library objects, such as a `pop()`
  method beside `list.pop()`, is kept too, since renaming it could change
  behaviour; `--keep NAME` keeps any other name.
- **Strings** change only where a word can name code (a module, function,
  class or attribute name, or a compound name such as `page_size`), so plain
  words in messages and test data stay. Docstrings and comments are dropped,
  since they leak names.

The twin's `case.json` gets `twin_of`, the renamed `expect_files` and a
`TODO(obfuscate)` placeholder instead of the issue. Unless `--no-verify` is
given, the tool then runs the original's and the twin's hidden and repo tests
side by side, on the buggy code and with each overlay, and compares every
test's outcome. It exits with 0 when the twin is written (and verified), 1
when verification found a difference (the twin is written anyway: `--keep`
the names involved and run it again), and 2 when the input or the output
location is unusable. The mapping goes to stdout, or with `--mapping` to a
file that must lie outside both the case and the twin, since its names would
undo the obfuscation. `--force` replaces only an unfinished twin of the same
case.

Then finish the twin by hand:

1. Review the mapping's `kept` names, `strings_rewritten` and `survivors`
   (renamed names still visible, for example as the attribute of a library
   object). Each existing twin's `notes` lists the hand edits it needed.
2. Write a behaviour-only issue, with a neutral slug, that uses no name the
   original defines. If it quotes a traceback, take it from the twin's own
   code: line numbers move when docstrings go.
3. Run `tests/test_eval_cases.py`. For a case with `twin_of` it also checks
   that the twin's `repo/` and issue use none of the original's module,
   function or class names and none of its compound names (snake_case,
   ALL_CAPS or camelCase), as whole words, and that the twin behaves like its
   original: the same runs, exit codes and test counts, unless
   `twin_differences` says how they differ by design.

---

## Known limits

- **Fifteen small cases.** One case moves a rate by almost seven points, and
  live model runs vary: too little for stable rates or for fine comparisons
  between arms. Repeat runs and compare per case. A subset of SWE-bench would
  allow comparison with other agents.
- **`resolved` does not show where the fix went.** The hidden tests check
  behaviour through the functions the issue names, so a workaround in the
  callers also resolves `cross-module-bug` and `misleading-issue` (and their
  twins), and changing `each_day()` together with its other caller `nights()`
  resolves `regression-trap`. `stale-cache` does not catch a cache key built
  from the keyword values without their names. The `notes` of the newer
  cases list such gaps. `expect_files` records where the canonical fix goes
  and could support a retrieval-recall metric (did the agent ever see the
  right code?), but the harness does not read it yet.
- **The two pagination cases give hints.** They predate the others:
  `paginator.py`'s docstring says where the bug is, the visible tests'
  docstrings say they pass despite the bug, and the obfuscated twin's
  docstrings call `zq1` the batching helper and say its names are meaningless
  on purpose. `pagination-obfuscated` was written by hand and has no
  `twin_of`, so the twin checks skip it.
- **The hidden tests are not sandboxed.** They and the Coder's `run_tests` run
  on the host as your user. The scrubbed environment keeps credentials out of
  their own environment, but they can read whatever your user can: the `.env`
  file, and the harness's own environment through `/proc/<pid>/environ`,
  since unlike the Celery worker the harness is not made non-dumpable. A
  process they start in a new session (`setsid`, or a daemon's double fork)
  keeps running after the case. Nor does the harness refuse to run next to a
  Docker daemon, as the worker does. Run it only where code the model writes
  can do no harm ([sandbox.md](sandbox.md#security-model)).
- **Python repositories with pytest tests only.** The hidden tests and the
  Coder's `run_tests` run pytest. Production is Python-first rather than
  Python-only: its location lookup and repo map read Python only, but semantic
  search also chunks JavaScript, TypeScript, Go, Java, Rust, C, C++ and Ruby,
  and `search_code` greps any text file. The harness cannot measure that part,
  and it also has the gaps [above](#how-the-harness-differs-from-production).
