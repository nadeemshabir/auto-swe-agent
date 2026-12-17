# Auto-SWE Agent: End-to-End Workflow (Webhook to Pull Request)

This document describes, stage by stage, the execution pipeline inside **auto-swe-agent**, from the arrival of a GitHub webhook event to the pull request.

Code references give the file and the function rather than line numbers, which drift. The stages are this document's grouping. Inside `run_issue` (`workers/tasks.py`), "step N" refers to the numbered `── N. … ──` comments that mark each phase of the task:

| Stage | `run_issue` steps | What happens |
|---|---|---|
| 1 | (`app/main.py`) | A webhook or `POST /runs` is checked and queued |
| 2 | 0, 1, 1a, 1b | Run row, allowlist re-check, issue fetch, the Docker refusal, acknowledgement |
| 3 | 2, 3, 3b, 4 | Clone, branch, sandbox start, code context |
| 3b | 4b | Baseline test run |
| 4 | 5 | Planner |
| 5 | 6 | The plan posted on the issue |
| 6 | 8 | Coder |
| 6b | 8b | Independent verification |
| 7 | 9 | Review rounds |
| 8 | 10 | Commit, push, pull request |
| 9 | 11, 12 and the `finally` block | Result comment, cleanup, final row update |

---

```mermaid
sequenceDiagram
    autonumber
    actor GitHub as "GitHub Webhook"
    participant Gateway as "FastAPI Gateway (app/main.py)"
    participant Broker as "Redis / Celery worker (workers/tasks.py)"
    participant DB as "PostgreSQL (db/models.py)"
    participant LocalGit as "Git & Code Context (agent/github.py, localize.py, repomap.py, retrieval.py)"
    participant Sandbox as "Docker Sandbox (agent/sandbox.py)"
    participant Planner as "Planner Agent (agent/planner.py)"
    participant Coder as "Coder Agent ReAct (agent/loop.py)"
    participant Reviewer as "Reviewer Agent (agent/reviewer.py)"
    participant GHRest as "GitHub REST API"
    participant GHGit as "GitHub git remote (HTTPS)"

    GitHub->>Gateway: POST /webhooks/github (HMAC Signature)
    Gateway->>Gateway: Size check & _verify_signature()
    Gateway->>DB: INSERT WebhookEvent "received" (atomic dedup claim on delivery_id)
    Gateway->>Gateway: parse_webhook_event() & allowlist check
    Gateway->>Broker: _enqueue_run() mints run_id, run_issue.apply_async(task_id=run_id)
    Gateway->>DB: Mark WebhookEvent "enqueued"
    Gateway-->>GitHub: 202 Accepted (run_id)

    Broker->>DB: Reap stale runs, INSERT Run (status="running")
    Broker->>Broker: Step 0, allowlist re-check (else repo_not_allowed)
    Broker->>GHRest: client.get_issue(repo, issue_number)
    GHRest-->>Broker: Issue metadata
    Broker->>Broker: Step 1a, no run without the sandbox next to a Docker daemon (else sandbox_required)
    Broker->>GHRest: client.comment_on_issue() [Acknowledgement]

    Broker->>LocalGit: clone() (token in the environment), create_branch("agent/issue-N"), record the branch tip
    opt If use_sandbox == True
        Broker->>Sandbox: docker_available(), Sandbox(workspace).start()
        Sandbox->>Sandbox: Container with --network none, --read-only, non-root user, .git masked
    end
    Broker->>LocalGit: extract_locations(), build_repo_map(), index_repo() (each non-fatal)
    opt If VERIFY_TESTS == True
        Broker->>Broker: Baseline run_test_suite(), in the sandbox when it is on, else on the host
    end

    Broker->>Planner: run_planner(task, workspace, budget, repo_map, known_locations)
    LocalGit-->>Planner: KNOWN LOCATIONS, then REPO MAP, then semantic snippets
    Planner-->>Broker: PlannerOutput (understanding, steps, hypothesis, test_strategy)
    Broker->>DB: Persist Planner Step
    Broker->>GHRest: client.comment_on_issue() [Plan comment]

    Broker->>Coder: ReActAgent.run_with_plan(task, plan, repo_map, known_locations)
    loop ReAct Tool Execution Loop
        alt Tool == run_tests (sandbox on)
            Coder->>Sandbox: sandbox.run_tests(target), unpaused for the command only
            Sandbox-->>Coder: Exit code + output
        else Host-side tools (and run_tests when the sandbox is off)
            Coder->>LocalGit: retrieve_context / search_code / read_file / edit_file / list_dir
            LocalGit-->>Coder: Results / edit status
        end
    end
    Coder-->>Broker: RunResult (status, final_text, steps)
    Broker->>DB: Persist Coder Steps

    opt If VERIFY_TESTS == True and the Coder completed
        Broker->>Broker: Independent verification, run_test_suite() compared with baseline
    end
    Broker->>Sandbox: ensure_frozen() (when a sandbox runs)
    Broker->>LocalGit: _capture_diff() (stage_all, then git diff --cached), _staged_tree()
    Broker->>Reviewer: run_reviewer(task, plan, diff, verification output, budget)
    Reviewer-->>Broker: ReviewerOutput (verdict, concerns, testable_concerns)
    Broker->>DB: Persist Reviewer Step, review of record

    alt Verdict == request_changes (up to MAX_REVIEW_ROUNDS reviews)
        Broker->>Coder: agent.run(feedback_task with prior diff and [TEST REQUIRED] concerns)
        Broker->>Broker: Re-verify, _audit_concerns(), freeze, re-capture the diff
        Broker->>Reviewer: Next review round
    end

    Broker->>Sandbox: ensure_frozen() (when a sandbox runs)
    Broker->>LocalGit: _changed_since(), _committed_since() (notes for unreviewed changes)
    Broker->>LocalGit: submit_changes(), commit_all()
    LocalGit->>GHGit: From a temporary bare repo, ls-remote, then push --force-with-lease=ref:sha
    Broker->>GHRest: create_pull_request() (on 422, adopt the open PR and update_pull_request())
    GHRest-->>Broker: PullRequest (number, html_url, created)

    Broker->>GHRest: client.comment_on_issue() [Pull request opened / updated]
    opt If use_sandbox == True
        Broker->>Sandbox: sandbox.close() (docker rm -f container)
    end
    Broker->>LocalGit: drop_repo() & Cleanup workspace
    Broker->>DB: Final update (status, pr_url, cost, test_evidence, finished_at)
```

---

## Detailed Pipeline Breakdown

### Stage 1: GitHub Webhook Ingestion, Signature Verification & Deduplication
* **Primary Module:** `app/main.py`
* **Purpose:** Receive external webhooks, authenticate HTTP requests, deduplicate deliveries, and dispatch background jobs.

#### Key Functions & Code References:
1. `webhook_github(request, x_hub_signature_256, x_github_event, x_github_delivery)` (`app/main.py`)
   - Entry point for `POST /webhooks/github`. Reads the raw request body and rejects it with `413` if it exceeds `MAX_WEBHOOK_BODY_BYTES` (default 1 MB).
2. `_verify_signature(body, signature, secret)` (`app/main.py`)
   - Computes the HMAC-SHA256 of the body with `GITHUB_WEBHOOK_SECRET` and compares it in constant time (`hmac.compare_digest`). Fails closed: a bad signature gets `403`, and with no secret configured every webhook is rejected.
   - Malformed JSON or a missing `X-GitHub-Event` header then gets `400`.
3. **Atomic Deduplication Claim** (`app/main.py`, inside `webhook_github`)
   - INSERTs a `db.models.WebhookEvent` row for the `X-GitHub-Delivery` ID with `action_taken="received"` *before* deciding whether the event is actionable. The unique constraint on `delivery_id` makes the INSERT atomic: of two deliveries with the same ID, exactly one INSERT succeeds. A request without that header gets a random `unknown-<uuid>` ID, so it is never deduplicated.
   - A failed INSERT (`IntegrityError`) gets `202 Accepted` ("duplicate webhook ignored") when the existing row has already moved on to `enqueued` or `skipped`. A row still at `received` is processed again, because its attempt may have died before enqueueing. The gateway cannot tell that from an attempt still in flight, or from one that enqueued but failed to record it, so near-simultaneous duplicates can both be enqueued, each under its own `run_id`. The partial unique index on active runs (Stage 2) then stops the two runs from overlapping, but not from running one after the other.
   - If the database is unreachable, the webhook is processed without deduplication (fail-open). Details: [persistence.md §4](persistence.md#4-idempotency--webhook-deduplication).
4. `parse_webhook_event(payload, event_type)` (`agent/github.py`)
   - Validates the payload: `event_type == "issues"`, an actionable action (`opened`, `reopened`, `labeled`), not a pull request, a valid repository slug, and not a Bot author (`user.type == "Bot"`).
   - A non-actionable event is marked `skipped` and gets `204`, as does a repository outside `AGENT_REPO_ALLOWLIST` when one is set.
5. `_enqueue_run(run_issue, repo, issue_number, use_sandbox)` (`app/main.py`)
   - Mints `run_id = uuid.uuid4()` and enqueues `run_issue.apply_async(args=[repo, issue_number, use_sandbox], kwargs={"run_id": str(run_id)}, task_id=str(run_id))`. The same UUID is the Celery task id and the `runs.id` the worker writes, so the returned id resolves at `GET /runs/{id}`. For a webhook, `use_sandbox` is `USE_SANDBOX` (default off).
   - Marks the delivery's row `enqueued` (`_mark_event`) and returns `202 Accepted` with the `run_id`.
6. `manual_trigger(req, ...)` (`app/main.py`, `POST /runs`)
   - Starts the same pipeline without GitHub, through the same helper. It checks, in this order: the token (`503` while `AGENT_API_TOKEN` is unset, `401` for a missing or wrong `Authorization: Bearer` or `X-Agent-Token`); the allowlist (`403`); the sandbox opt-out (`400` for `"use_sandbox": false`, or any value read as false, while `USE_SANDBOX` is on, unless the server sets `ALLOW_UNSANDBOXED_RUNS=true`); and the per-client rate limit (`429` beyond `RUNS_RATE_LIMIT` starts per `RUNS_RATE_WINDOW_S`, counted in each API process). A refused request starts nothing, writes no audit row and uses no rate-limit slot; `tests/test_api_sandbox_optout.py` pins the order.
   - An omitted or `null` `use_sandbox` follows `USE_SANDBOX`, and `true` always runs sandboxed. An accepted request is recorded as a `webhook_events` row with the delivery ID `manual-<run_id>` and answered `202` with the `run_id`.

---

### Stage 2: Orchestrator Initialization, Run Persistence & Early Refusals
* **Primary Module:** `workers/tasks.py`
* **Purpose:** The Celery worker picks up the job, records the run in PostgreSQL, and refuses what this deployment must not run before anything touches the repository.

#### Key Functions & Code References:
1. `run_issue(self, repo, issue_number, use_sandbox, run_id)` (`workers/tasks.py`)
   - Core Celery task function (`workers.run_issue`), with a hard time limit of `MAX_WALLCLOCK_S` (default 1800 s) and a soft limit 60 s earlier. `_resolve_run_id` takes the `run_id` passed from the API gateway, falling back to the Celery task id and then to a fresh UUID.
2. **Idempotency Guard & Race Arbiter** (`run_issue`, before step 0)
   - `_reap_stale_runs` marks `running` rows for this issue older than `MAX_WALLCLOCK_S + 300` s as `stale`; their worker crashed.
   - Checks whether an active run already exists for `(repo, issue_number)` with status `"running"`. If so, the task returns `skipped_duplicate` without writing a row.
3. `Run(id=run_id, repo=repo, issue_number=issue_number, status="running")` (`run_issue`)
   - Inserts an append-only row (`db.models.Run`) with status `"running"`. Its `provider` and `model` are what each agent role resolves to (`_run_models`, through `agent.providers.resolve_role`): one value when the roles agree, `planner=…,coder=…,reviewer=…` when they differ, cut to the column widths. The partial unique index `uq_runs_active_issue` enforces a single active run: a worker that loses the insert race gets `IntegrityError` and stands down as `skipped_duplicate`. A database failure here is non-fatal; the run continues without persistence.
4. **Allowlist re-check** (`run_issue` step 0)
   - The worker reads `AGENT_REPO_ALLOWLIST` itself, at import, so it must be restarted after a change, as the API must. A repository outside it ends as `repo_not_allowed` before the issue fetch, the clone or any model call, and without a comment on the issue, which would itself be a write to a repository the operator did not allow. The gateway already refuses such repositories (Stage 1); this check covers a task put on Redis directly, which under docker-compose has no password. The row is finished with the reason in `error_detail`, zero steps and cost, and no issue title.
5. `Budget()` (`agent/loop.py`)
   - One budget for the whole run. The Planner, Coder and Reviewer all accrue into it and all check it before every model call (the Planner's JSON nudge and fallback model, and the Reviewer's fallback, included). Steps therefore never exceed `MAX_STEPS`, and `MAX_TOTAL_TOKENS` or `MAX_USD` can be passed only by the one call that crossed it. What each agent does at a cap is in its stage below. The totals are copied into the run's result when the Coder returns, after each review round and at the end, so a run that ends before the Coder returns (a `provider_error` raised while building or running it, say) records zero spend even if the Planner has spent.
6. `client.get_issue(repo, issue_number)` (`agent/github.py`, step 1)
   - Fetches the issue's title, description and labels and converts them into an `Issue`. A `GitHubError` ends the run as `github_error`. This is the run's first GitHub call, and it sends `GITHUB_TOKEN` when one is set, so an invalid or expired token ends the run here: GitHub answers `401` ("Bad credentials"), before the clone, any model call or any comment.
7. **No host-side test runs next to a Docker daemon** (`_docker_access`, step 1a)
   - Applies to a run without the sandbox. The worker counts as able to reach a daemon when it may read and write `/var/run/docker.sock` (checked with `os.access`, so a group added by compose's `group_add` counts) or `DOCKER_HOST` is set; nothing is probed. Such a run would execute the repository's tests in the worker, where they could drive the daemon, which is root on its host. Unless `ALLOW_UNSANDBOXED_RUNS` is set, the run ends as `sandbox_required` before the acknowledgement, the clone or any model call. It posts one issue comment saying so, its only comment, and the row is finished with the reason. With `ALLOW_UNSANDBOXED_RUNS` set, the run goes ahead and the worker logs a warning.
8. **Acknowledgement comment** (`run_issue` step 1b)
   - When `COMMENT_ON_START` is true (default), posts "Got it — I'm on this" on the issue before the slow clone and indexing, so the issue does not sit silent. A failed comment never affects the run.

---

### Stage 3: Workspace Preparation, Sandbox & Code Context
* **Primary Modules:** `agent/github.py`, `agent/sandbox.py`, `agent/localize.py`, `agent/repomap.py`, `agent/retrieval.py`
* **Purpose:** Clone the repository, create the agent's branch, start the sandbox before any repository code runs, and build the code context the agents start from: exact locations, a structural map, and a semantic index.

#### Key Functions & Code References:
1. `clone(repo, workspace)` (`agent/github.py`, step 2)
   - Shallow-clones the repository's default branch into the local workspace (`{WORKSPACE_ROOT}/{run_id}/repo`, by default `/var/agent/workspaces/{run_id}/repo`) from its plain HTTPS URL. `GITHUB_TOKEN` reaches git only through the clone's environment, as an `Authorization` header in `GIT_CONFIG_*` entries scoped to the repository's URL (`_auth_env`), so it is neither on a command line nor in `.git/config`, and a git command that carries it may use HTTPS only. That needs git 2.31 or newer. A token that git rejects fails here, with a hint in the error; an invalid or expired token normally never gets this far, because the issue fetch (Stage 2) sends it too and ends the run there. Details: [github.md](github.md#clone--and-how-the-token-stays-off-disk). The clone also ignores the bytecode and test caches that running the code writes, in its own `.git/info/exclude`, so they reach neither the Reviewer's diff nor the PR ([github.md](github.md#ignore_run_artifacts--what-running-the-code-writes-stays-out-of-the-pr)).
   - A failed or timed-out clone ends the run as `github_error`.
2. `configure_identity(workspace)` (`agent/github.py`, called by `clone`)
   - Writes the committer name and email (`GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL`, default `auto-swe-agent`) into the clone's own config. Host-side git reads no system or global config, so the agent's commits take their identity from here (git also honours `GIT_AUTHOR_*` and `GIT_COMMITTER_*` variables in its environment).
3. `branch_for_issue(issue_number)` and `create_branch(workspace, branch)` (`agent/github.py`, step 3)
   - Creates the deterministic branch `agent/issue-{number}` from the checked-out default branch (`git checkout -B`) and returns that base for the PR. A re-run therefore targets the same branch and the same PR (Stage 8).
   - `_branch_tip` then records the commit the branch points at (`base_head`) before any repository code runs; Stage 8 checks the branch against it. A failure of either ends the run as `github_error`.
4. `docker_available()` and `Sandbox(workspace).start()` (`agent/sandbox.py`, `run_issue` step 3b)
   - Only when `use_sandbox` is true. The sandbox starts here, before anything executes the repository's code, so every test run of the run (the baseline in Stage 3b, the Coder's `run_tests`, the verification runs) happens in this one container. Nothing falls back to the host: with no reachable daemon, or a container that fails to start, the run ends as `sandbox_error` before any test run or model call.
   - The throwaway container (`aswe-sbx-{id}`) is started with these flags:
     - `--network none`: no network at all, so nothing can be sent anywhere.
     - `--read-only`, with a small writable `--tmpfs /tmp`: the root filesystem cannot be changed.
     - `-v {workspace}:/work:rw`: the workspace, mounted writable, is the only host directory in the container.
     - `--tmpfs /work/.git:ro`, added when `.git` is a directory (as in every clone): test code can neither read nor change the real `.git`, whose hooks or config host-side git would otherwise act on.
     - `--user`: the worker's own `uid:gid`, or `65534:65534` when the worker runs as root (`SANDBOX_USER` overrides it).
     - `--cap-drop ALL` and `--security-opt no-new-privileges`: no Linux capabilities, and no way to regain them.
     - Resource caps: `--cpus 1`, `--memory 2g`, `--pids-limit 256` by default (guard against OOM and fork bombs).
     - `--env HOME=/tmp` and `--env PYTHONDONTWRITEBYTECODE=1`: the only variables passed in. The docker CLI itself runs with a copy of the worker's environment without its secrets (`DOCKER_*` kept).
   - Between commands the container is paused (`docker pause`), and killed when it cannot be paused or unpaused, so nothing a test leaves running can act while the worker reads, stages or commits the workspace. More in [sandbox.md](sandbox.md).
   - Under docker-compose the worker starts the container through the host's Docker daemon, as a sibling rather than a child, so `{workspace}` must exist at the same path on the host. `docker-compose.yml` therefore bind-mounts the host's `/var/agent/workspaces` at the same path in the worker rather than using a named volume. `WORKSPACES_HOST_DIR` changes only the host side of that mount (the worker's `WORKSPACE_ROOT` stays `/var/agent/workspaces`), so with the sandbox on it must stay at `/var/agent/workspaces`: any other value leaves the sandbox mounting an empty directory (see [sandbox.md](sandbox.md#under-docker-compose-the-workspace-mount)).
5. `extract_locations(issue_text, workspace)` (`agent/localize.py`, step 4)
   - Builds the **KNOWN LOCATIONS** block deterministically from the issue text: traceback frames whose path, matched by its trailing components, names a regular file inside the workspace (not a symlink, not under `.git`), and identifiers the issue names (backticked names and bare `name()` calls) found at their definition sites in the workspace's Python files. Empty when the issue carries no exact signal.
6. `build_repo_map(workspace, mention_text, token_budget)` (`agent/repomap.py`, step 4)
   - Builds the **REPO MAP**: files ranked by structure (definitions and references extracted with `ast`, then personalized PageRank boosted toward files and symbols the issue mentions), rendered within `REPO_MAP_TOKENS` (default 1500). Python files only. Given to both the Planner and the Coder.
7. `retrieval.index_repo(str(workspace))` (`agent/retrieval.py`, step 4)
   - Parses code files using Tree-Sitter (Python always, plus eight more languages when their grammar packages are installed: JavaScript, TypeScript including TSX, Go, Java, Rust, C, C++ and Ruby), builds semantic code chunks, generates vector embeddings (SentenceTransformers, `EMBED_MODEL`), and indexes them into ChromaDB (`EphemeralClient`).
   - **Non-fatal:** each of these three context builders only logs a warning when it fails. Without a semantic index the agents still have the locations, the map and `search_code`. The reasoning behind this order of trust is in [retrieval.md](retrieval.md).

---

### Stage 3b: Baseline Test Run
* **Primary Modules:** `workers/tasks.py`, `agent/loop.py`
* **Purpose:** Record the state of the test suite *before* the agent changes anything, so the verification run in Stage 6b can tell a regression from pre-existing breakage.

#### Key Functions & Code References:
1. `run_test_suite(workspace, sandbox=sandbox)` (`agent/loop.py`, called in `run_issue` step 4b)
   - Runs only when `VERIFY_TESTS` is true (default), in the same place as verification will: in the sandbox from Stage 3 when there is one (`python -m pytest -q` in `/work`, through `docker exec`), otherwise host-side. No LLM is involved, and the agent has not edited anything yet, so this runs the code as the maintainer pushed it. The exit code is kept as `baseline_exit`.
   - Host-side it runs `python -m pytest -q` over the workspace, using the repository's own `.venv` Python if it has one, through `_run_host_tests`: with `_scrubbed_env()`, a copy of the environment without secret-looking variables (`GITHUB_TOKEN`, the LLM API keys, `DATABASE_URL`, `REDIS_URL`, and any name containing `TOKEN`, `SECRET`, `KEY`, `PASSWORD` and similar), plus `PYTHONDONTWRITEBYTECODE=1`; in a session of its own, whose whole process group is killed when the run ends; and with its output decoded as UTF-8, any invalid byte replaced. The tests still run as the worker's user, with its network and files, so the sandbox-off mode is for repositories you trust ([sandbox.md](sandbox.md#security-model)).
   - A run that gives no result returns exit code `-1`: one stopped by its 300 s limit, on the host or in the sandbox, one that could not launch, or a sandbox failure. Stage 6b treats such a baseline as none. A sandboxed run the kernel killed sooner (out of memory, say) keeps its exit code 137 and counts as a failed suite.

---

### Stage 4: Stage 1 Multi-Agent — Planner Agent Analysis
* **Primary Module:** `agent/planner.py`
* **Purpose:** Perform static reasoning on the issue text and the code context to generate a structured implementation plan.

#### Key Functions & Code References:
1. `run_planner(issue_text, workspace, budget, on_model_switch, repo_map, known_locations)` (`agent/planner.py`, step 5)
   - Runs **after** the clone and the context build so `files_to_touch` and `plan_steps` are grounded in the repository. Its input is ordered by trust: the issue, then KNOWN LOCATIONS, then the REPO MAP, then semantic snippets from `_retrieve_context` (up to `PLANNER_RETRIEVAL_K` = 10 chunks within `PLANNER_TOKEN_BUDGET` = 6000 tokens; empty if retrieval fails). The system prompt tells the model to trust locations and structure over similarity.
2. `_get_planner_provider()` (`agent/planner.py`)
   - Resolves the Planner's LLM provider and model: `PLANNER_PROVIDER` / `PLANNER_MODEL`, then `LLM_PROVIDER` / `LLM_MODEL`, then a built-in default. A reply that cannot be parsed gets one nudge for raw JSON. If there is still no plan, or the call failed, the Planner tries the same once on a fallback model (`LLM_FALLBACK_MODEL`, or a per-provider default) when that is a different model, and the switch is announced on the issue: at most four calls.
   - The shared budget is checked before each of those calls. Once a cap is reached the Planner makes no further call (no nudge, no fallback, no announcement); if it has no plan by then, it returns none, and a plan it already has is posted as usual (Stage 5). The Coder, on the same budget, is then refused before its first call, and the run ends with the cap as its status.
3. `PlannerOutput.from_llm_text(resp.text)` (`agent/schemas.py`)
   - Parses LLM JSON response into a structured schema containing:
     - `understanding`
     - `root_cause_hypothesis`
     - `files_to_touch`
     - `plan_steps`
     - `test_strategy`
     - `risk_notes`
4. `_persist_agent_step(session, run_id, step_n, "planner", plan_dict, usage)` (`workers/tasks.py`)
   - Stores the Planner output in the `run_steps` table, and on the run row as `planner_output`. If the Planner raises, the run continues with an empty plan.

---

### Stage 5: Posting the Plan
* **Primary Module:** `workers/tasks.py`
* **Purpose:** Show a human the agent's reasoning before any code exists.

#### Key Functions & Code References:
1. `client.comment_on_issue(repo, issue_number, comment_body)` (`agent/github.py`, step 6)
   - When `COMMENT_ON_START` is on, posts the plan as the follow-up to the acknowledgement: the Planner's understanding, root-cause hypothesis, the files it expects to touch, and the plan steps. If no usable plan came back, the comment says so and warns that the Coder will work from the issue text alone. A failed comment never affects the run.

---

### Stage 6: Stage 2 Multi-Agent — Coder Agent (ReAct Loop)
* **Primary Module:** `agent/loop.py`
* **Purpose:** Iteratively execute code inspection, edits, and test runs to implement the Planner's plan.

#### Key Functions & Code References:
1. `ReActAgent(workspace=..., auto_index=False, sandbox=..., budget=..., on_model_switch=...)` (`agent/loop.py`, step 8)
   - Initializes the ReAct loop with the optional `sandbox` and the run's shared `Budget`. `auto_index` is off because Stage 3 already indexed the workspace. The loop checks the budget before each model call and stops with the cap's name as its status once one is reached. On a provider failure it switches once to its fallback model, when that is a different model, and carries on with the same conversation.
2. `agent.run_with_plan(task, plan, repo_map)` (`agent/loop.py`)
   - Prepends the `PlannerOutput` to the task as a REPAIR PLAN block, adds TEST-FIRST INSTRUCTIONS (write a failing test, then fix, keeping the Red and Green outputs) when the plan has a `test_strategy`, includes the REPO MAP once, and starts the tool-use loop. Edits outside `files_to_touch` are flagged as plan deviations, not blocked.
3. **Tool Execution Loop** (`default_tools`):
   - Host inspection/edit tools: `retrieve_context` (semantic search), `search_code` (regex search across every file type, for exact identifiers, stack-trace strings, config and non-Python files), `read_file`, `edit_file`, `list_dir`. Every path is confined to the workspace, and anything at or under a `.git` directory (nested, in any letter case, or reached through a symlink) is refused, because host-side git acts on what a repository's config names. `read_file`, `edit_file` and `search_code` also check the file they actually opened, so a file swapped for a symlink after the check is not followed: the tools refuse it, and `search_code` skips it. Details: [loop.md](loop.md).
   - After each edit, `edit_file` re-indexes the touched file (`retrieval.index_file`, best-effort), so semantic search reflects the working tree rather than the clone-time snapshot.
   - Test execution, `run_tests`:
     - Sandboxed: `sandbox.run_tests(target)` (`agent/sandbox.py`) runs `docker exec aswe-sbx-XXX timeout --signal=KILL 300s sh -lc "python -m pytest -q <target>"` (the limit is `SANDBOX_TIMEOUT_S`), unpausing the container for the command and pausing it again afterwards. `ExecResult.format()` formats the exit code and stdout/stderr (tail-clipped to 16,000 chars) for the LLM.
     - Host-side, when the sandbox is off: `python -m pytest -q [target]` through the same runner as the baseline (Stage 3b), with a 300 s timeout.
4. `_persist_step(session, run_id, step_n, step_data, "coder")` (`workers/tasks.py`)
   - Saves each ReAct step to `run_steps`, one row per step, once the Coder run returns; the loop keeps its steps in memory until then.
5. `ReActAgent.extract_test_evidence(final_text)` (`agent/loop.py`)
   - Extracts the Coder's own Red (before fix) and Green (after fix) test output from its final summary, for the PR body and `test_evidence`.
   - If the Coder stops without completing (a budget cap, refusal, provider error), no PR is opened and the run takes the Coder's status, which Stage 9 posts on the issue. A `ProviderError` or `ValueError` raised while creating or running the agent ends the run as `provider_error`, with no final comment.

---

### Stage 6b: Independent Verification
* **Primary Module:** `workers/tasks.py`
* **Purpose:** Run the test suite again after the Coder, without relying on the Coder's own account, and classify the result against the baseline. A `completed` Coder only means the model stopped, and its last `run_tests` output may predate its final edit.

#### Key Functions & Code References:
1. `_run_verification(workspace, sandbox, baseline_exit)` (`workers/tasks.py`, step 8b)
   - Runs when `VERIFY_TESTS` is on and the Coder completed, and again after each completed review-round re-run (Stage 7). Calls `run_test_suite(workspace, sandbox=sandbox)` as the baseline did (Stage 3b), in the same place, and maps the exit code to a verdict:
     - `passed`: exit 0.
     - `no_tests`: exit 5 (pytest collected nothing).
     - `error`: exit -1, meaning the run gave no result: it was stopped by its time limit, could not launch, or the sandbox failed. Output that is not valid UTF-8 is decoded with replacement characters, so it never causes this.
     - `failed_regression`: red now, green at baseline.
     - `failed_preexisting`: red now, and the baseline exit code was positive (including 5, a baseline that collected no tests). Because both runs happen in the same place, a test dependency missing from the sandbox image makes both red and shows up here, not as a false regression.
     - `failed`: red now, with no usable baseline to compare against (the baseline gave no result, `-1`).
2. `_count_tests(output)` (`workers/tasks.py`)
   - Sums every outcome in pytest's summary ("3 passed, 1 failed" → 4) to get the size of the suite. Returns `None` when no summary can be parsed, so a crashed run is never read as "no tests". The concern audit in Stage 7 compares these counts.
   - The verdict and the output go to the Reviewer (Stage 7) and the PR body (Stage 8). The count feeds the concern audit (Stage 7), whose before/after counts appear in the PR's ❗/✅ notes. Verdict, exit code, baseline exit code and count are stored in `runs.test_evidence` (Stage 9).

---

### Stage 7: Stage 3 Multi-Agent — Reviewer Agent Audit & Feedback
* **Primary Modules:** `agent/reviewer.py`, `workers/tasks.py`
* **Purpose:** Perform a fresh-context code review of the Coder's diff before submitting a PR, and require tests for the concerns a test can settle.

Every round follows the same order: the verification run (Stage 6b), then the sandbox is frozen, then the diff is captured, then the Reviewer reads it. Whatever the verification run changes in the workspace is therefore in the diff the Reviewer judges.

#### Key Functions & Code References:
1. `_sandbox_frozen()` (`workers/tasks.py`) and `Sandbox.ensure_frozen()` (`agent/sandbox.py`)
   - With a sandbox, before host-side git stages the workspace (each diff capture, undoing an unfinished re-run, and the commit in Stage 8), the worker asks Docker to pause the container; one already paused counts. If it can be neither paused nor stopped, the run ends there as `sandbox_error` ("sandbox could not be stopped: …"), before git stages anything: nothing is committed or pushed, no final comment is posted, and the cleanup tries again to remove the container.
2. `_capture_diff(workspace)` and `_staged_tree(workspace)` (`workers/tasks.py`)
   - Stages through `agent.github.stage_all`, which first removes any `.git` planted below the workspace's top level (a nested repository whose own config `git add -A` would otherwise act on, on the host), then diffs the index with `git --no-replace-objects diff --cached --no-ext-diff --no-textconv`, through the hardened `agent.github._git` (Stage 8). Diffing the staged index makes files the Coder created, usually the new test, visible to the Reviewer. Replace refs a test may have added are ignored, and no diff command the repository's config names runs. Output that is not valid UTF-8 comes back with U+FFFD in place of the bad bytes. If staging fails, the Reviewer gets no diff.
   - `_staged_tree` then records the tree of the staged index (`git write-tree`): exactly what the Reviewer was shown. It is what an unfinished re-run is undone to, and what Stage 8 compares the commit with.
3. `run_reviewer(issue_text, plan, diff, test_output, budget, on_model_switch)` (`agent/reviewer.py`, step 9)
   - Runs a single-turn LLM review with adversarial prompting (correctness, completeness, regressions, security, and whether a new test was added). The prompt carries the first 8,000 characters of the diff and the first 4,000 of `test_output`, each followed by a `[… truncated: first N of M characters shown]` line when it was cut. `test_output` is the independent verification output from Stage 6b, prefixed with its verdict, when that ran; otherwise it is the Coder's last `run_tests` output.
4. `ReviewerOutput.from_llm_text(resp.text)` (`agent/schemas.py`)
   - Parses the verdict (`approve` vs `request_changes`), `concerns`, `testable_concerns` (the subset a regression test could settle) and a confidence rating. A testable concern missing from `concerns` is added to it, so nothing is dropped.
   - If no usable review comes back, even after one retry on a fallback model (when that is a different model and the budget allows another call), the Reviewer fails open: `approve` with `review_status = "unavailable"`, which the PR body states plainly. With the run budget already spent it calls no model at all and returns the same `unavailable` result, with `budget_exhausted` set to the cap and the reason "Review skipped because the run budget is exhausted (<cap>)."
5. `_persist_agent_step(session, run_id, step_n, "reviewer", review_dict, usage)` (`workers/tasks.py`)
   - Records every round in `run_steps`. The run row's `reviewer_output` holds the review of record: the first round's review, replaced by each later round that judged the diff.
6. **Feedback Loop (Iterative Re-Run)** (`run_issue` step 9):
   - The Reviewer runs up to `MAX_REVIEW_ROUNDS` times (default 2). After a `request_changes` verdict, if another round remains:
     - Calls `build_feedback_task(issue_text, plan, last_review, prior_diff, prior_summary)` to package the reviewer feedback, the Coder's previous summary and its diff so far (cut like the Reviewer's) into a new prompt. Testable concerns are marked `[TEST REQUIRED]`, with the instruction to add a test that fails against the current behaviour and passes after the fix.
     - Calls `agent.run(feedback_task)` to re-invoke the same Coder on the same budget. When the re-run completes, the verification runs again (with `VERIFY_TESTS`), the concern audit is taken, the sandbox is frozen, the diff is captured again, and the next round reviews it.
     - If the re-run raises or does not complete (a budget cap, refusal, provider error), the loop stops and its edits are undone (`_restore_tree`): the sandbox is frozen, the workspace staged with `stage_all`, `git --no-replace-objects read-tree --reset -u <reviewed tree>` run, and untracked files that are not ignored deleted. Changed files get their reviewed content back, deleted files return and created files go; ignored files stay. The PR then ships exactly what the last review saw and the verification checked. Its reviewer notes say the re-run stopped before finishing (with its status, or that it raised an error) and that its edits were undone, and that re-run's plan deviations are left out. If the reviewed change was empty, the run ends as `no_changes`. If the undo fails, the PR still opens, with a warning right after the Fix section that it holds edits nobody reviewed or verified.
   - A later round that judges nothing (refused because the budget is spent, a provider error, unusable output) does not replace the review of record. The loop stops, and the PR keeps the previous round's review, its concerns and their audit, with a ⚠️ note that the Coder's latest changes were not reviewed and why. A first round that judges nothing gives the PR the "review unavailable" banner instead.
   - If the last round still asks for changes, the PR is opened with a note recommending human review.
7. `_audit_concerns(review, tests_before, tests_after)` (`workers/tasks.py`)
   - After each completed feedback re-run (with `VERIFY_TESTS` on), checks mechanically whether the testable concerns produced tests by comparing the suite's test count before and after the round, without an extra model call. Verdicts: `tests_added`, `no_tests_added`, `unknown` (a count was unavailable) and `not_applicable` (no testable concerns). It shows that tests were *added*, not that they cover each concern. The latest concern audit is stored in `test_evidence` (as `concern_audit`), and its verdict labels the testable concerns of the review of record in the PR body. When that review came after the audited round, a testable concern it raised for the first time carries a verdict about the earlier review's concerns.

---

### Stage 8: Commit, Push & PR Creation
* **Primary Modules:** `workers/tasks.py`, `agent/github.py`
* **Purpose:** Commit the change, push the branch to GitHub, and open the pull request, or refresh the one an earlier run opened.

#### Key Functions & Code References:
1. **PR title and body** (`run_issue` step 10)
   - The sandbox is frozen first (Stage 7, item 1), since committing stages the workspace.
   - Title `Fix #N: <issue title>`. The body is built deterministically from the run's outputs, with no extra LLM call: issue, root cause, the fix summary, any of the warning notes below, an **Independent verification** section with the Stage 6b verdict (a regression carries a do-not-merge warning), the Coder's Red/Green evidence, reviewer notes in which every concern is labelled with its test status, testable ones from the latest concern audit (❗ when that audit found no test added), plan deviations, and a cost footer. Section by section: [github.md](github.md#what-the-orchestrator-puts-in-the-pr-body).
   - A PR is opened whenever some Coder run completed, even if a later feedback re-run did not, so a failed re-run does not stop an earlier fix from being proposed; that re-run's edits were undone (Stage 7).
2. `_changed_since(workspace, captured_tree)` and `_committed_since(workspace, branch, base_head)` (`workers/tasks.py`)
   - Just before the commit, the workspace, staged as the commit will stage it, is compared with the tree of the last diff for review (`git --no-replace-objects diff-index --cached --name-only <tree>`). Any file that differs is named, up to ten and then "and N more", in a "⚠️ This PR holds changes nobody reviewed." note after the Fix section. The check is skipped when an unfinished re-run could not be undone; that warning already covers it.
   - The branch is then checked against `base_head` from Stage 3. The check reads `refs/heads/<branch>`, which the push sends, not `HEAD`. If the branch moved, every file the commits on it changed (`git --no-replace-objects diff-tree -r --name-only`, which lists both paths of a rename) is named in a "⚠️ This PR holds commits nobody reviewed." note, after the previous note and before the verification section. This check runs whatever became of a re-run.
   - Both notes only name files: the PR is still opened. With the sandbox on, nothing can change the workspace in that window (the container is paused) and test code cannot commit (its `.git` is masked). With the sandbox off they detect, and do not guarantee: a process a test left behind, the tests of another run going on at the same time, or a filter driver written into `.git/config`, can still change what is committed after the check, and code that can write `.git` can change it in ways these checks do not look for.
3. `submit_changes(workspace, repo, branch, base, title, body)` (`agent/github.py`)
   - Commit, push, then open or refresh the PR in one call. It returns `None` when there is nothing to commit, which ends the run as `no_changes`; a `GitHubError` ends it as `github_error`, with no final comment.
4. `commit_all(workspace, message)` (`agent/github.py`)
   - Stages everything through `stage_all` (nested `.git` entries removed, then `git add -A`) and commits with `git commit --no-verify`. Every host-side git command runs hardened: `-c` overrides that disable hooks, fsmonitor, `ext::` remotes and the user-level attributes and ignore files (`_GIT_HARDENING`), no system or global config and no replace refs (`_GIT_ENV_HARDENING`), and an environment without the worker's secrets (`_git_env`). The full list and the reasons: [github.md](github.md#how-every-git-command-is-hardened).
5. `push(workspace, branch, repo=repo)` (`agent/github.py`)
   - Copies `refs/heads/<branch>` into a fresh bare repository in a private temporary directory, through a local fetch that carries no credential and may use only the file transport; reads the branch's current commit on GitHub with `git ls-remote`; pushes with `--force-with-lease=refs/heads/<branch>:<sha>`, where an empty sha means the branch must not exist yet; then deletes the temporary repository, on failure too. Neither command that carries the token runs in the workspace, whose `.git/config` the repository's code can write when the sandbox is off. Why this matters: [github.md](github.md#push--a-private-repository-and-an-explicit-lease).
   - The first run's push creates `agent/issue-N`. A later run on the same issue (a `reopened` or `labeled` event, or a manual `POST /runs`) replaces the branch with its own commit on the default branch and logs the commit it replaced; commits already on the branch, including a person's, are dropped from it. If the branch moves between the lookup and the push, the lease rejects the push and the run ends as `github_error`.
6. `client.create_pull_request(repo, head=branch, base=base, title, body)` (`agent/github.py`)
   - Issues `POST /repos/{repo}/pulls`. If a PR is already open for the branch (HTTP 422), the client finds it with `find_pull_request` and adopts it (`created=False`), and `submit_changes` rewrites its title and body to describe this run (`update_pull_request`, `PATCH /repos/{repo}/pulls/{number}`). A failed PATCH ends the run as `github_error`, although the branch has already been updated.

---

### Stage 9: Post-Execution Notification, DB Finalization & Resource Teardown
* **Primary Modules:** `workers/tasks.py`, `agent/sandbox.py`
* **Purpose:** Inform maintainers on GitHub, destroy the sandbox container, update the database, and clean up the workspace.

#### Key Functions & Code References:
1. `client.comment_on_issue(repo, issue_number, comment_body)` (`agent/github.py`, step 11)
   - With a PR, posts "🤖 Pull request opened: <url>", or "🤖 Pull request updated: <url>" when a re-run adopted the PR an earlier run opened, with total steps, tokens and USD cost. Without a PR it posts the `no_changes` note, or the final status and reason. The totals come from the shared budget, so they cover all three agents. Runs that end earlier return before this step and post no final comment: a failed issue fetch, clone or branch, a `sandbox_error` (start or freeze), an exception from the Coder, a failed submit, or an unexpected error. A `repo_not_allowed` run comments nothing at all, and a `sandbox_required` run only its own notice (Stage 2).
2. `sandbox.close()` (`agent/sandbox.py`, step 12)
   - Issues `docker rm -f aswe-sbx-XXX` to force-remove the container, paused or not, and release host resources.
3. `retrieval.drop_repo(str(workspace))` (`agent/retrieval.py`)
   - Deletes this run's chunks from the in-memory vector store, so a long-lived worker does not accumulate every run's index.
4. `shutil.rmtree(workspace.parent)` (`workers/tasks.py`)
   - Deletes the run's workspace directory from disk (`/var/agent/workspaces/{run_id}`).
5. **Final Database Update** (`run_issue`, `finally` block)
   - Updates the run's row in PostgreSQL:
     - `status`: `completed` (a PR opened or updated), `no_changes`, the status of a Coder run that did not complete (`refused`, `max_steps`, `token_budget`, `usd_budget`, `max_tokens`, `provider_error`, `error`), `github_error`, `sandbox_error`, `sandbox_required`, `repo_not_allowed`, or `error` for an unexpected failure. A crashed worker's row is marked `stale` later (Stage 2), and `skipped_duplicate` is only a task result, never a row. The `Run` model in `db/models.py` and [persistence.md](persistence.md) have the full list.
     - `pr_number`, `pr_url`
     - `steps_used`, `input_tokens`, `output_tokens`, `cost_usd`
     - `error_detail`, `final_text`
     - `test_evidence`: the Coder's Red/Green excerpts plus `verification` (verdict, exit code, baseline exit code, test count) and `concern_audit`, when they were produced
     - `finished_at = datetime.now(timezone.utc)`
   - Teardown and this update run in a `finally` block, so they also happen when the run fails or is refused early.
