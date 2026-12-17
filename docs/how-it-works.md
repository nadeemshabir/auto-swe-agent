# How Auto-SWE Agent Works

This document explains the whole system: what happens between someone opening
an issue and a pull request appearing, what each component does, how failures
are handled, and why it is built the way it is. The per-component docs in this
folder go deeper on each part; this is the map that connects them.

Throughout, the running example is a real run: issue #43 on a test repository,
*"`evaluate("2^3^2")` returns 64, but the answer should be 512"*. The agent
traced it to the `^` operator being left-associative in a Pratt parser, fixed
it, and opened PR #44 in 12 steps for about $0.04.

---

## 1. The big picture

```
                 ┌─────────────────────── one Docker Compose stack ───────────────────────┐
GitHub ─webhook─▶│ api (FastAPI) ──▶ redis (queue) ──▶ worker (Celery)                      │
                 │      │                                 │                                │
                 │      ▼                                 ├─▶ Planner ─▶ Coder ─▶ Reviewer │
                 │  postgres ◀──────── every step ────────┤                                │
                 │                                        └─▶ sandbox containers (optional)│
                 └────────────────────────────────────────────────────────────────────────┘
                                              │
                                              ▼
                                   branch + pull request on GitHub
```

| Service | Role |
|---|---|
| `api` | Receives webhooks and manual triggers, validates them, queues a run, serves the read API |
| `redis` | The job queue between the API and the worker |
| `worker` | Runs the whole pipeline for one issue: clone, gather code context, plan, code, verify, review, ship |
| `postgres` | System of record: every run, every step, every webhook delivery |
| `migrate` | One-shot container that applies database migrations, then exits |

The API answers GitHub within milliseconds with `202 Accepted`. All of the slow
work (cloning, model calls, test runs) happens in the worker, so a slow run
never makes GitHub time out and mark the delivery failed.

---

## 2. The life of a run

### Step 1: The webhook arrives (`app/main.py`)

GitHub sends a `POST /webhooks/github` when an issue is opened, reopened or
labelled. Before anything is queued, the gateway checks, in this order:

1. **Size.** Bodies over 1 MB (`MAX_WEBHOOK_BODY_BYTES`) are rejected with `413`.
2. **Signature.** The `X-Hub-Signature-256` header must be a valid HMAC of the
   body using `GITHUB_WEBHOOK_SECRET`, compared in constant time. If no secret is
   configured, every webhook is rejected. The endpoint fails closed.
3. **Duplicates.** The gateway claims the delivery by inserting its
   `X-GitHub-Delivery` ID into the `webhook_events` table, where that ID is
   unique, so only one copy can hold the claim. GitHub does not resend a
   failed delivery on its own, but a redelivery requested from its UI or API
   keeps the original ID, so the same delivery can arrive more than once. A
   later copy is answered `202` "duplicate webhook ignored" and starts
   nothing, unless the claim is still marked `received`. That means the first
   attempt is still in progress, stopped before recording what it did, or
   could not record it, and the gateway cannot tell which, so the copy is
   processed rather than risk losing the run. If the database is unreachable,
   the webhook is processed anyway. Either way a second run can be queued for
   the issue, and the one-active-run rule in Step 2 is the remaining guard:
   when the worker can reach the database, it keeps two runs for the same
   issue from running at the same time, though not from running one after
   the other.
4. **Event type.** Only `issues` events with action `opened`, `reopened` or
   `labeled` start a run. Everything else (pings, comments, other actions) gets
   `204` and is ignored.
5. **Allowlist.** When `AGENT_REPO_ALLOWLIST` is set, the repository must be
   in it; a webhook from any other repository gets `204` and starts nothing.
   When it is empty, every repository whose signed webhook arrives is accepted.

If everything passes, the gateway mints a `run_id`, puts the job on the queue
and returns `202` with that ID.

The same pipeline can be started without GitHub through `POST /runs`. It
checks the `AGENT_API_TOKEN` secret (as a bearer token or an `X-Agent-Token`
header; `401` without it, and `503` while the server has none set), then the
same allowlist (`403`), then the sandbox choice, then a per-client rate limit
(`429`). A request may turn the sandbox on for its run
(`"use_sandbox": true`), but turning it off while `USE_SANDBOX` is on is
refused with `400`, unless the server sets `ALLOW_UNSANDBOXED_RUNS=true`
(section 5). A refused request starts nothing.

### Step 2: The worker picks it up (`workers/tasks.py`)

`run_issue()` runs inside Celery with a hard time limit (`MAX_WALLCLOCK_S`,
30 minutes by default, with a graceful stop 60 seconds earlier).

- **One active run per issue.** The database allows at most one `running` row
  per `(repo, issue_number)`. A trigger that arrives while the issue has an
  active run stands down: the task returns the status `skipped_duplicate` and
  writes no `runs` row. That result can still be read through
  `GET /runs/{id}` (section 6).
- **Stale run cleanup.** If a worker dies mid-run (a crash, or the VM shutting
  down), its row stays `running` and blocks the issue. Nothing clears it on a
  timer. Instead, just before that check, each new run for the issue marks the
  issue's `running` rows that started more than the time limit plus five
  minutes earlier as `stale`. Until a trigger arrives after that point, the
  issue stays blocked and every trigger stands down as above.
- **The allowlist, again.** The worker reads `AGENT_REPO_ALLOWLIST` itself and
  refuses a repository outside it before touching it: status
  `repo_not_allowed`, and no comment on the issue. The gateway has already
  refused such a repository; this catches a task put on the queue some other
  way, since Redis has no password under Docker Compose.
- It then fetches the issue's title and body from the GitHub API.
- **No tests next to a Docker daemon.** A run without the sandbox executes the
  repository's tests in the worker. If the worker can reach a Docker daemon
  (its socket, or `DOCKER_HOST`), which is root on its host, the run is
  refused with status `sandbox_required` and a single comment on the issue,
  before anything is cloned or any model is called, unless
  `ALLOW_UNSANDBOXED_RUNS=true` (section 5).
- Otherwise it posts a short acknowledgement on the issue (unless
  `COMMENT_ON_START=false`), before the slow clone and indexing.

### Step 3: Clone, branch, gather code context (`agent/github.py`, `agent/localize.py`, `agent/repomap.py`, `agent/retrieval.py`)

The repo is cloned into a fresh workspace and a branch `agent/issue-43` is
created. The GitHub token reaches git only through the environment of the
commands that need it, never in a URL, on a command line or on disk
([github.md](github.md#clone--and-how-the-token-stays-off-disk)), and the
worker records the commit the new branch starts at, which it checks again
before committing (Step 8). With the sandbox on, the sandbox container starts
now, before anything runs the repository's code (section 5). The worker then
gathers three kinds of code context, ordered by how far each can be trusted;
[retrieval.md](retrieval.md#why-this-order) gives the evidence behind that
order.

1. **Known locations** (`agent/localize.py`). Exact `file:line` references
   taken from the issue itself: traceback frames that name a file in the
   workspace (matched by the path's trailing parts; symlinks and `.git` are
   skipped), and the lines in Python files that define identifiers the issue
   names (in backticks, or written as `name()`), found by plain text search.
   Nothing is ranked or guessed.
2. **Repo map** (`agent/repomap.py`). The definitions and references in each
   Python file, read with `ast`, form a graph of which files use which.
   Personalized PageRank ranks the files, boosted toward files and symbols the
   issue mentions, and the best-ranked files are listed with their signatures
   up to a token budget (`REPO_MAP_TOKENS`, 1500 by default). Ranking by
   structure keeps the map useful when the code is badly named.
3. **Semantic index** (`agent/retrieval.py`), built in three steps:
   - **Parse.** tree-sitter splits each file into meaningful chunks: one per
     function, method, class header and import, plus runs of module-level
     constants, rather than arbitrary line windows. Python has its own parser;
     JavaScript, TypeScript, Go, Java, Rust, C, C++ and Ruby go through a
     declarative grammar registry (`agent/languages.py`), and a language whose
     grammar package is not installed is skipped.
   - **Embed.** Each chunk is embedded by a sentence-transformer model running
     locally on CPU: `all-MiniLM-L6-v2` unless `EMBED_MODEL` names another
     (see [retrieval.md](retrieval.md#embedding-model)). Embeddings are cached
     on disk by model and content hash, so a chunk already in the cache is not
     embedded again. Chunks longer than `EMBED_TOKEN_LIMIT` (256 tokens by
     default, the default model's window) are flagged at index time, because
     only their beginning is searchable.
   - **Store.** Vectors go into the worker process's in-memory ChromaDB
     collection, tagged with the run's workspace path, and are deleted from it
     when the run cleans up (`drop_repo`).

Similarity is the least trustworthy of the three signals, so it is not
load-bearing: if indexing fails, the run continues with the known locations,
the repo map and the `search_code` tool (Step 5) instead of ending.

Later, the Coder can ask a question in plain language ("where is operator
precedence decided?") and get back the most relevant chunks, packed into a
fixed token budget so the context never overflows; the Planner gets the chunks
closest to the issue text. Implementation code ranks ahead of tests, which
describe behaviour in plain language and would otherwise crowd it out, and an
optional distance cutoff (`RETRIEVAL_MAX_DISTANCE`) lets a search return
nothing rather than weak matches. More in [retrieval.md](retrieval.md).

Finally, before any model has seen the issue, the worker runs the test suite
once on the untouched clone, in the sandbox when it is on, and records the
result as the **baseline** for Step 6 (skipped when `VERIFY_TESTS=false`).

### Step 4: The Planner (`agent/planner.py`)

The Planner normally makes one model call. It receives the issue followed by the
context from Step 3 in trust order: known locations first, then the repo map,
then the semantic search results. Its prompt says the same thing outright:
prefer exact locations and structure over similarity. It returns structured
output:

- **understanding**: what the issue is asking for,
- **root cause hypothesis**: where and why the code is wrong,
- **files to touch**: where it expects the fix to land,
- **steps**: the plan,
- **test strategy**: how the fix will be proven.

This is posted to the issue as a comment, so a human can see the agent's
reasoning before any code exists. For issue #43 it said:

> The parser in `expression.py` defines the `^` operator as left-associative
> rather than right-associative.

That was exactly right, and it was found from the symptom alone.

If the reply cannot be parsed into a plan, the Planner asks the same model once
more for raw JSON. If there is still no plan, or the call itself fails (the
model is overloaded or retired, say), it repeats both on the role's fallback
model: a stable model from the same provider (`LLM_FALLBACK_MODEL`, or a
built-in choice, which for Gemini is an older generation picked for its spare
capacity). That happens only when the fallback differs from the configured
model, so the Planner makes at most four calls, and the switch is announced on
the issue. Each of those calls first checks the run's budget (section 4). If no
structured plan comes out, the issue comment says so and the Coder proceeds
without plan steps. A run is not lost because one model is having a bad day.

### Step 5: The Coder (`agent/loop.py`)

The Coder is a tool-using loop: the model reasons, calls a tool, sees the
result, and repeats. Its task is the issue with the Planner's plan and the repo
map placed in front of it. It gets six tools that work inside the workspace. A
path that leads outside it, or into a `.git` directory, is refused, and
`read_file`, `edit_file` and `search_code` check the file they actually
opened, so a file swapped for a symlink in the meantime is not followed
([loop.md](loop.md)):

| Tool | What it does |
|---|---|
| `retrieve_context` | Semantic search over the index. The Coder is told to use it last, for code it can describe but not name: known locations, the plan's files, the repo map and `search_code` come first. |
| `search_code` | Regular-expression search over every file in the workspace, like grep, skipping junk folders. For exact identifiers, error messages from a traceback, config constants, and non-Python files. |
| `read_file` | Exact file contents. The Coder is told to read a file before editing it. |
| `edit_file` | Replace a unique string in a file, or create a new file. The file is then re-indexed, so semantic search sees the change. |
| `run_tests` | Run pytest, in the sandbox if it is enabled, otherwise in the worker, with secrets stripped from the environment and the whole process group killed when the run ends (section 5). |
| `list_dir` | List a directory, skipping junk folders like `__pycache__`. |

A tool failure (a missing file, an edit string that matches twice) goes back to
the model as an error it can react to. It does not crash the run. The loop ends
when the model says it is done or when the budget runs out.

If the model provider fails mid-run, the Coder switches once to its fallback
model (as in Step 4, only when that is a different model) and carries on with
the same conversation and the edits already made; the switch is announced on
the issue. Without a different fallback, or if the fallback fails too, the
Coder stops with `provider_error`.

### Step 6: Independent verification (`workers/tasks.py`)

"The Coder finished" only means the model stopped: nothing in the loop
guarantees that it ran the tests after its last edit, or that they passed. So
once the Coder completes, the orchestrator runs the whole suite itself (in the
sandbox, if it is enabled) and compares the result with the Step 3 baseline:

| Verdict | Meaning |
|---|---|
| `passed` | The suite passes after the change |
| `failed_regression` | It passed at baseline and fails now: most likely the change broke it |
| `failed_preexisting` | It fails now, and the baseline run had not passed either |
| `failed` | It fails now, with no usable baseline to compare against |
| `no_tests` | pytest collected no tests |
| `error` | The verification run itself could not complete, for example it timed out |

The baseline and the verification runs happen in the same place: in the
sandbox when it is on, otherwise in the worker. A test dependency missing from
the sandbox image therefore makes both fail, and the PR reports the failures as
pre-existing rather than as a regression. A run stopped by its time limit gives
no result: for verification that is `error`, and a baseline that timed out
counts as no baseline. A sandboxed run the kernel killed sooner (out of memory,
say) is an ordinary failure.

No model is involved. The verdict goes into the PR and is stored with the run,
and this run's output, not the Coder's last test run, is what the Reviewer
reads, because it is guaranteed to come after the final edit. The diff for the
Reviewer is taken after this run, so anything the run changed in the workspace
is in it. `VERIFY_TESTS=false` turns off both this run and the baseline, and
with them the concern audit (Step 7). Stage 6b of
[workflow_webhook_to_pr.md](workflow_webhook_to_pr.md) traces it through the
code.

### Step 7: The Reviewer (`agent/reviewer.py`)

The worker captures the full diff, staged so that files the Coder created
(usually the new test) are included, and the Reviewer reads it together with
the verification output the way a senior engineer would, in a fresh context
without the Coder's conversation. Before staging, the worker pauses the
sandbox, if there is one, and removes any git repository planted inside the
workspace, whose own config its git would otherwise act on (section 5). The
prompt carries the first 8,000 characters of the diff and
4,000 of the test output, and says so when it cut them. The Reviewer returns
`approve` or `request_changes` with specific concerns, and lists separately
the concerns a regression test could settle: unhandled edge cases, boundary
values, wrong error handling. Concerns a test cannot settle, such as naming or
style, are still reported, labelled as not verifiable by test.

- On `request_changes`, the concerns go back to the Coder for another round,
  together with the diff it has made so far, up to 2 review rounds
  (`MAX_REVIEW_ROUNDS`). Each testable concern is marked `[TEST REQUIRED]`:
  the Coder must add a test that fails against the current behaviour and
  passes after its fix. With verification on, the suite is run again before
  the next review, and the next diff is taken after that run.
- **Concern audit** (needs verification on). Whether the Coder did that is
  checked mechanically, with no extra model call: the orchestrator reads the
  test count from pytest's summary before and after the feedback round and
  records `tests_added`, `no_tests_added`, `unknown` (a count was
  unavailable) or `not_applicable` (no testable concerns). This shows that
  tests were added, not that each one covers its concern. Running each new
  test against the pre-fix code would show that, and is listed under
  [What's next](../README.md#whats-next) in the README.
- If concerns remain after the last round, the PR is still opened, with a note
  recommending human review.
- If a re-run stops early (a budget cap, a provider error) or raises, the
  review loop ends and the re-run's edits are undone: the workspace goes back
  to exactly what the last review saw, so the PR ships the reviewed change and
  its text comes from the last completed pass, with a note that the re-run's
  edits were undone. If they cannot be undone, the PR opens with a warning
  that it holds edits nobody reviewed or verified.
- If the Reviewer's answer cannot be parsed, or its model call fails, it tries
  once on its fallback model (when that is a different model and the budget
  allows another call). If that fails too, or the budget is already spent, the
  change is **not** silently approved as reviewed. On the first round the PR
  is opened with a visible "automated review was unavailable, please review
  manually" banner and the reason. On a later round the previous round's
  review stays in the PR, with a note that the Coder's latest changes were not
  reviewed. A missing review is never presented as a passed one.

### Step 8: Ship

The worker pauses the sandbox, if there is one, commits, pushes the branch, and
opens a pull request. Just before committing it checks for two things the
review could have missed when the tests ran in the worker: files that changed
in the workspace after the last diff for review was taken, and commits that
something other than the agent put on the agent's branch. Either one adds a
warning to the PR naming the files; neither stops it. The push runs from a
temporary copy of the branch, so the workspace's own git config cannot
redirect it, and replaces the remote branch under an explicit lease
([github.md](github.md#push--a-private-repository-and-an-explicit-lease)). When
an earlier run's PR for the issue is still open, it is adopted and its title
and description are rewritten for this run. The description is built from the
run itself:

- `Closes #43`, so merging the PR closes the issue,
- the issue as the Planner understood it, and the root cause,
- the Coder's summary of the fix,
- a warning, right after that summary, when files changed after the last
  review, when the branch holds commits nobody reviewed, or when a re-run's
  edits could not be undone,
- **independent verification**: the Step 6 verdict and the tail of that test
  run's output, with a do-not-merge warning on a regression,
- **test evidence**: the failing output before the fix and the passing output
  after, when the Coder's summary included them (otherwise the plan's test
  strategy),
- the Reviewer's notes: if no review round judged the change, only the banner
  from Step 7; otherwise the verdict of the last round that did, its concerns,
  each labelled with its test status (test coverage added this round, no test
  added, coverage unverified, or not verifiable by test), a warning, with the
  test counts, when the testable concerns sent back to the Coder left the
  suite no bigger, and a note when a later round did not review the latest
  changes. A testable concern takes the verdict of the latest concern audit
  (Step 7), which measured the most recent completed feedback round; when the
  review shown came after that round, a concern it raised for the first time
  carries a verdict about the earlier review's concerns
  ([github.md](github.md#what-the-orchestrator-puts-in-the-pr-body)),
- any files changed that the Planner did not expect to touch,
- steps, tokens and cost.

It then comments on the issue with a link to the PR ("opened", or "updated"
when it adopted an earlier run's). The workspace is deleted and the run's
final status, PR URL and cost are written to the database. If the agent
finished without changing any files, no PR is opened; the run ends as
`no_changes` with a comment on the issue saying so.

---

## 3. The three agents, and why there are three

One model doing everything tends to start editing before it understands the
problem, and then grades its own work generously. Splitting the job gives each
part one responsibility:

| Agent | Calls per run | What it optimises for |
|---|---|---|
| Planner | 1 (up to 4 with the JSON retry and the fallback) | Getting the diagnosis right; everything downstream depends on it |
| Coder | many (up to `MAX_STEPS`) | Cheap, fast iteration against the tests |
| Reviewer | 1 per round (2 if it falls back) | Catching what the Coder missed |

Because of that difference in call volume, each role can use a different model.
A typical setup plans and reviews with a strong model and codes with a cheap one:

```bash
PLANNER_MODEL=gemini-3.1-pro-preview
CODER_MODEL=gemini-3.5-flash
REVIEWER_MODEL=gemini-3.1-pro-preview
```

**Model resolution.** For each role the worker looks at the role's own variables
(`PLANNER_PROVIDER`, `PLANNER_MODEL`), then the global `LLM_PROVIDER` /
`LLM_MODEL`, then a built-in default. A model name is never carried across
providers. If the Planner is switched to Anthropic while the global model is a
Gemini model, it gets the Anthropic default instead of being handed a model name
Anthropic doesn't recognise. The global pair is checked too: if `LLM_MODEL`
names a model of another provider than `LLM_PROVIDER`, it is ignored with a
warning and the provider's default is used, and a mismatched
`LLM_FALLBACK_MODEL` is ignored the same way. The run record stores the
provider and model each role resolved to.

**Providers.** All agents talk to one small `LLMProvider` interface
(`agent/providers/`), with an implementation for Anthropic and one for Gemini.
Adding another provider means implementing that interface; no agent code
changes. See [llm-provider-abstraction.md](llm-provider-abstraction.md).

---

## 4. Cost control

All three agents charge their model calls to one budget object for the whole
run, and all three check it before each call, the Planner's JSON retry and
every fallback-model call included. The budget has three caps, and the run as a
whole has a time limit (Step 2):

| Limit | Variable | Default |
|---|---|---|
| Dollars spent | `MAX_USD` | 5.0 |
| Tokens used | `MAX_TOTAL_TOKENS` | 500,000 |
| Model calls | `MAX_STEPS` | 30 |
| Wall-clock time | `MAX_WALLCLOCK_S` | 1800 s |

Because the budget is shared, a Planner that used a lot leaves less for the
Coder, and the three budget caps bound the run's total rather than each
agent's share. A run never makes more than `MAX_STEPS` model calls. The token
and dollar caps can be passed only by the one call that crosses them, because
each call is checked before it starts and its usage is known only after it.
Once a cap is reached:

- the **Planner** makes no further call (no JSON retry, no fallback), so it
  ends without a plan unless it already had one; the Coder is then refused
  before its first call, and the run ends with that cap as its status
  (`max_steps`, `token_budget` or `usd_budget`), without a PR;
- the **Coder** stops before its next call. On its first pass the run ends with
  the cap as its status; in a review round its edits are undone and the PR is
  opened from the last reviewed pass (Step 7);
- the **Reviewer** makes no call. On the first round the PR is opened with the
  "review unavailable" banner, giving the budget as the reason; on a later
  round the previous review stays, with a note that the latest changes were
  not reviewed.

The time limit is not part of the budget, and the Coder never checks it:
Celery enforces it on the whole task (Step 2).

---

## 5. The sandbox

Running a repository's tests means executing code the agent did not write, and
where that code runs is the main security decision. The
[security model](sandbox.md#security-model) in sandbox.md sets out in full what
runs where and what each place exposes; this is the summary.

**With the sandbox off** (`USE_SANDBOX=false`, the Docker Compose default), the
tests run in the worker as the worker's user, so this mode is for repositories
you trust. Some things still hold there. The test process gets a copy of the
environment with `GITHUB_TOKEN`, the LLM API keys, the database and Redis URLs
and anything named like a token, secret, key or password removed
(`agent/envscrub.py`); the worker's own processes are non-dumpable, so code
running as the same user cannot read their environment or memory through
`/proc`; the test run's whole process group is killed when it ends; the
agent's own code in the worker image is read-only to that user; host-side git
runs no hooks, fsmonitor or `ext::` remotes and reads no system or global
config (below); and a run is refused while the worker can reach a Docker
daemon (Step 2). Much does not hold. The tests have the worker's network,
including Redis, which has no password, and Postgres; they can read and write
whatever the worker's user can, other runs' workspaces included, and leave
files or processes behind until the worker is recreated. A process that
escapes the test run's process group (one that detaches as a daemon, say), or
the tests of another run going on at the same time (the compose worker runs
two at a time), can read the GitHub credential from the environment of the git
commands that carry it while they run, or plant proxy settings in the
temporary repository the push runs from, and can change the workspace or
commit to the agent's branch after the review; the PR then names such changes
(Step 8), but that is detection, not a guarantee.

**With `USE_SANDBOX=true`**, each run gets a throwaway container
(`agent/sandbox.py`), started right after the clone, before anything runs the
repository's code, and every test run happens there: the baseline, `run_tests`
and the verification runs.

| Protection | Flag |
|---|---|
| No network at all | `--network none` |
| Read-only root filesystem, small writable `/tmp` | `--read-only`, `--tmpfs` |
| Not root, no capabilities, can't regain privileges | `--user`, `--cap-drop ALL`, `no-new-privileges` |
| Resource limits | `--cpus`, `--memory`, `--pids-limit` |
| `.git` hidden from test code | read-only tmpfs over `/work/.git` |
| None of the worker's environment | only `HOME=/tmp` and `PYTHONDONTWRITEBYTECODE=1` are passed in |

Between commands the container is paused, so nothing a test leaves running can
touch the workspace while the worker reads, stages or commits it. If it can be
neither paused nor stopped, the run ends as `sandbox_error` before anything is
committed.

The `.git` mask matters more than it looks: a test that planted a git hook, or
an `fsmonitor` command or filter driver in `.git/config`, would get it executed
later by the worker's own git commands, outside the sandbox. The worker's git
adds layers of its own
([github.md](github.md#how-every-git-command-is-hardened)): every git command
runs with hooks, fsmonitor and `ext::` remotes disabled, without system or
global config, replace refs or the worker's secrets; any git repository
planted inside the workspace is removed before staging; the Coder's file tools
refuse `.git` paths; and the commands that carry the GitHub token run outside
the workspace, where its config cannot redirect them. With the sandbox off
nothing masks `.git`, so a filter driver the tests write into `.git/config`
does run when the worker stages the change, as the same user the tests
already run as.

The trade-off is dependencies. With no network the sandbox cannot `pip install`
anything, so the target repo's test dependencies must be built into the sandbox
image. That is why the sandbox is off by default and documented as a choice
rather than hidden. Full details: [sandbox.md](sandbox.md).

The worker needs the Docker socket to start sandbox containers, which is
effectively root on the host. With the sandbox on, no repository code runs in
the worker; with it off, the worker refuses the run while it can reach a
daemon (Step 2), so the socket and repository code meet only if an operator
sets `ALLOW_UNSANDBOXED_RUNS=true`. The reference deployment accepts the socket
only on a dedicated VM that runs nothing else ([deployment.md](deployment.md)).
Isolating the socket itself (a socket proxy that passes only the commands and
options the sandbox uses, a rootless Docker daemon, or one Kubernetes Job per
run) is still an open question; the
[security model](sandbox.md#security-model) sets out what each option would
take.

---

## 6. What gets recorded

Three tables in Postgres (`db/models.py`):

| Table | One row per | Holds |
|---|---|---|
| `runs` | run | repo, issue, status, branch, PR URL, cost, tokens, timings, the provider and model each agent resolved to, the plan, the review of record (the first round's review, replaced by each later round that judged the change), and the test evidence (the Coder's Red/Green output, the verification verdict, the concern audit) |
| `run_steps` | agent step | the plan, each tool call and its result, each review round |
| `webhook_events` | GitHub delivery | the delivery ID that claims it, and what was done with it (`received`, then `skipped` or `enqueued`) |

Steps are stored as each agent returns, not one by one: the plan when the
Planner returns, each review when the Reviewer does, and the Coder's steps all
at once when its pass ends (the first pass, then each review-round re-run).
The trace can be followed agent by agent, then, but not tool call by tool
call, and a worker that dies while the Coder is working loses that pass's
steps; whatever was stored before remains. The run's status, cost and test
evidence are written when the run finishes, and until then its row reads
`running`. Runs are append-only: a re-run of the same issue adds a new row
instead of overwriting history.

Everything is readable over the API:

| Endpoint | Returns |
|---|---|
| `GET /runs` | Recent runs, filterable by status |
| `GET /runs/{id}` | One run: status, PR link, cost, plan, review of record and test evidence; for an ID with no row, the task's result from Celery |
| `GET /runs/{id}/steps` | The full trace: plan, every tool call, every review |
| `GET /healthz` | The API process is up |
| `GET /readyz` | Redis and Postgres are reachable, and whether the sandbox is on |

Final run statuses include `completed` (a PR opened, or an earlier run's PR
updated), `no_changes` (the agent decided nothing needed changing), `stale`
(Step 2), the budget limit that stopped the run (`max_steps`, `token_budget`,
`usd_budget`), the refusals made before any work (`repo_not_allowed`,
`sandbox_required`, Step 2), and specific failures such as `provider_error`,
`github_error` and `sandbox_error`, so a failed run says which part failed. A
failed semantic index does not end a run (Step 3).

`skipped_duplicate` is not among them. A trigger that stands down because its
issue already has an active run writes no `runs` row, so that status exists
only as the task's own result. `GET /runs/{id}` returns it from Celery's result
backend, which keeps results for a day (`result_expires` in
`workers/__init__.py`).

---

## 7. When things go wrong

| Failure | What happens |
|---|---|
| Forged or unsigned webhook | Rejected before parsing |
| The same delivery arrives again | Its delivery ID is already claimed, so the copy starts nothing, unless the claim is still marked `received`; then the copy is processed, and can start a second run (Step 1) |
| Database unreachable at the gateway | Webhook processed anyway rather than dropped |
| Issue triggered again while a run for it is active | The new task stands down with the result `skipped_duplicate` and writes no `runs` row |
| Repo not on the allowlist, when `AGENT_REPO_ALLOWLIST` is set | Webhook ignored with `204`; `POST /runs` refused with `403`; a task that reaches the worker anyway ends as `repo_not_allowed`, with no comment on the issue. An empty allowlist accepts every repository |
| `POST /runs` turns the sandbox off while `USE_SANDBOX` is on | Refused with `400` and nothing queued, unless the server sets `ALLOW_UNSANDBOXED_RUNS=true` |
| A run without the sandbox while the worker can reach a Docker daemon | Refused as `sandbox_required` before the clone, with one comment on the issue, unless `ALLOW_UNSANDBOXED_RUNS=true` |
| The sandbox cannot start (no daemon, or the container fails) | `sandbox_error` before any test run or model call |
| The sandbox can be neither paused nor stopped before the worker stages the workspace | `sandbox_error`; nothing is committed or pushed |
| GitHub token invalid or expired | The issue fetch, the run's first GitHub call, fails with `401` ("Bad credentials"): `github_error` before anything is cloned or any model is called, and no comment on the issue |
| Semantic indexing fails | Run continues with known locations, the repo map and `search_code` |
| Planner gives no usable plan | A reply that cannot be parsed into a plan gets one retry asking for raw JSON; then the fallback model gets the same chance, if it is a different model (at most four calls, while budget remains). Failing that, the Coder proceeds without plan steps |
| Provider outage during coding | The Coder switches once to its fallback model and keeps its edits. With no different fallback, or if that fails too, the run ends as `provider_error`, or, in a review round, the re-run's edits are undone and the PR is opened from the last completed pass |
| Budget exhausted | Every agent checks the caps before each call. The run ends with the cap as its status when the Planner or the Coder's first pass hits it; in a review round the re-run's edits are undone and the PR opens from the last completed pass; a review refused for budget gives the "review unavailable" banner, or, after an earlier round, keeps that round's review (section 4) |
| The change breaks the test suite | Verification reports a regression; the PR carries a do-not-merge warning |
| Testable concerns sent back to the Coder get no new test | With verification on, once the Coder's re-run completes, the PR warns that the suite did not grow, with the test counts, and marks a testable concern of the review it shows "no test added". If the re-run stops early, a test count is unavailable, or verification is off, the testable concerns are labelled unverified |
| A later review round judges nothing (budget, provider error, unusable output) | The previous round's review stays in the PR, with a note that the Coder's latest changes were not reviewed |
| Reviewer output unparseable, or its call fails | Retried once on the fallback model, if it is a different model and budget remains. Failing that, on the first round the PR is opened with a "review unavailable" banner, never marked as reviewed; a later round keeps the previous review, as above |
| Files change, or commits land on the agent's branch, after the last review (possible with the sandbox off) | The PR opens with a warning naming the files |
| Issue re-triggered after an earlier run opened a PR | The branch is replaced under an explicit lease, the open PR is adopted and its title and description rewritten, and the issue gets "Pull request updated" |
| Someone pushes to the agent's branch while the agent pushes | The lease rejects the push: `github_error` |
| GitHub API rate limit | Backs off and retries |
| Worker dies mid-run | The row stays `running` and the crashed run is not retried. Every trigger for the issue stands down until one arrives more than `MAX_WALLCLOCK_S` plus five minutes after the crashed run started; that run marks the row `stale` (Step 2, and [persistence.md](persistence.md#4-idempotency--webhook-deduplication)) |
| Agent changes nothing | Status `no_changes`; no empty PR |

---

## 8. Running it

**Locally:** `docker compose up`, plus a tunnel such as ngrok so GitHub can reach
`localhost:8000`. `scripts/setup_webhook.sh` registers the webhook and, when
ngrok gives you a new URL, updates it rather than adding another.

**On a server:** the same Compose file on a small VM, with Caddy in front for
HTTPS via Let's Encrypt. The reference deployment is a 2 vCPU / 4 GB ARM VM on
Azure. A VM was chosen over a container platform because the sandbox needs a
Docker daemon, which managed container platforms don't provide, and because
running Postgres and Redis as containers is far cheaper than managed versions.
The reasoning and every problem met along the way are in
[deployment.md](deployment.md).

---

## 9. Measuring it

`eval/harness.py` runs the Planner, Coder and Reviewer on fixture cases in
`eval/cases/`. Each case is a small repository with a bug or a missing
feature, an issue text, and hidden tests the agent never sees; a case counts as
resolved only if the hidden tests pass afterwards. The agent's own status is
recorded separately, so the harness also counts false completions (the agent
reported success, the hidden tests fail) and reports cost per resolved issue.
Flags turn off the Planner, the Reviewer or semantic retrieval, for ablations.

There are 15 cases: eleven built around one difficulty each (an issue that
blames the wrong function, a bug that crosses modules, a traceback, a feature
request, a fix that tempts a regression, and so on), and four twins that
repeat a case with meaningless names and an issue whose prose names no code
(the traceback twin's issue still carries its traceback, so it keeps its exact
locations), for measuring what bad naming costs. The harness follows
`run_issue` stage by stage: the Planner gets the known locations and the repo
map, requested changes go back to the Coder, and
`tests/test_eval_harness_parity.py` fails if the two drift apart. Unlike
production it opens no PR and has no sandbox. The cases, the metrics, and the
experiments with the decisions they gate are in
[evaluation.md](evaluation.md#experiments). The first full run resolved all 15
cases for $0.73 in total; the [README](../README.md#results) has the numbers.

---

## 10. Known limits

- **Python-first.** Tests run through pytest, and the known-location lookup
  (Python tracebacks and definitions) and the repo map cover Python only.
  Semantic search also chunks JavaScript, TypeScript, Go, Java, Rust, C, C++
  and Ruby, and `search_code` reads any file, so a repo in another language
  gets code context but no structural map, and only pytest suites are run.
  A repo map for the other languages, built on the grammars that semantic
  search already loads (`agent/languages.py`), is listed under
  [What's next](../README.md#whats-next) in the README.
- **Long chunks are only partly searchable.** The default embedder reads about
  256 tokens, so a longer function is found only by its beginning; such chunks
  are flagged at index time. `EMBED_MODEL` selects another model, but the
  long-context, code-trained candidate does not load yet: its custom code
  needs a transformers version that `requirements.txt` does not pin. No
  replacement has been measured; see [Embedding model](retrieval.md#embedding-model)
  in retrieval.md.
- **The sandbox-off mode is for trusted code.** With `USE_SANDBOX=false` the
  repository's tests run in the worker as its user (section 5). Untrusted
  repositories need `USE_SANDBOX=true` and a sandbox image that carries their
  test dependencies.
- **The evaluation is small and easy.** The one published run resolved all 15
  cases ([README](../README.md#results)), but each is a tiny repository, it
  was a single run, and the experiments in section 9 have not been run, so
  there is no measured contribution for any one stage.

---

## Where to read next

| To understand | Read |
|---|---|
| Every stage with code references | [workflow_webhook_to_pr.md](workflow_webhook_to_pr.md) |
| Localization, indexing and search | [retrieval.md](retrieval.md) |
| Choosing the embedding model | [retrieval.md](retrieval.md#embedding-model) |
| The Coder's loop | [loop.md](loop.md) |
| Providers, per-role models and fallbacks | [llm-provider-abstraction.md](llm-provider-abstraction.md) |
| GitHub integration | [github.md](github.md) |
| Database and idempotency | [persistence.md](persistence.md) |
| The sandbox | [sandbox.md](sandbox.md) |
| What runs where, and what each place exposes | [sandbox.md](sandbox.md#security-model) |
| Deployment | [deployment.md](deployment.md) |
| The eval harness, its cases and the planned experiments | [evaluation.md](evaluation.md) |
| The retrieval measurements | [evaluation.md](evaluation.md#retrieval-probes) |
| What comes next, and the open questions | [README](../README.md#whats-next) |
