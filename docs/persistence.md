# Database Persistence & Idempotency (`db/` package)

This document explains the architecture, schema design, and operational workflow of the PostgreSQL persistence layer.

The persistence layer converts the agent from a stateless task execution loop into a durable **system of record** capable of recording every execution run, step-by-step trace, and webhook event.

---

## Architecture Overview

The database subsystem is structured around three main objectives:
1. **Durable Observability**: Storing the history of every execution run, along with the precise step traces and LLM tool calls.
2. **Idempotency & Deduplication**: Ensuring the agent is resilient to network issues (such as duplicate webhook events from GitHub) and doesn't run duplicate tasks simultaneously for the same issue.
3. **Observation APIs**: Providing standard paginated API endpoints for querying run histories and replay trace playbacks.

```mermaid
graph TD
    Webhook[GitHub Webhook Ingress] -->|HMAC Verification| API[API Gateway: app/main.py]
    API -->|Claim delivery_id before enqueueing| DB_Dedupe[(PostgreSQL: webhook_events)]
    API -->|Enqueue Task| Celery[Celery Broker: Redis]
    Celery -->|Process Task| Worker[Celery Worker: workers/tasks.py]
    Worker -->|Insert run row, update it at the end| DB_Run[(PostgreSQL: runs)]
    Worker -->|Write steps as each agent returns| DB_Steps[(PostgreSQL: run_steps)]
    API_Query[Observability APIs: GET /runs] -->|Fetch History & Steps| DB_Run
```

---

## 1. Database Schema (`db/models.py`)

We define three SQLAlchemy ORM models:

### A. The `runs` Table
Tracks the lifecycle of an autonomous issue-fixing attempt.
* **`id`**: Unique UUID assigned to the run. The API mints it and hands the same value to the worker (as its `run_id`) and to Celery (as the task id), so the id returned by `POST /webhooks/github` or `POST /runs` resolves at `GET /runs/{id}`.
* **`repo` & `issue_number`**: Identifies the GitHub repository and issue. 
  * *Idempotency Guard*: The table is **append-only**. Every attempt inserts a new row, so re-running an issue keeps the earlier runs and their steps. A *partial* unique index, `uq_runs_active_issue` on `(repo, issue_number)` where `status = 'running'`, allows at most one **active** run per issue and any number of finished ones. Because the database enforces it, two workers racing on the same issue cannot both start (see §4). PostgreSQL and SQLite 3.8+ both support partial indexes, so tests get the same guarantee.
* **`issue_title`**: Set once the worker has fetched the issue, so it stays NULL for a run refused or failed before that (`repo_not_allowed`, or a `github_error` from the fetch).
* **`provider` & `model`**: What each agent role resolves to (`agent.providers.resolve_role`, called by `_run_models()` in `workers/tasks.py`), not the raw `LLM_PROVIDER` / `LLM_MODEL`: per-role settings override those, and an `LLM_MODEL` that names another provider's model is dropped ([llm-provider-abstraction.md](llm-provider-abstraction.md)). A value the Planner, Coder and Reviewer share is stored as it is; otherwise each role is listed, e.g. `planner=anthropic,coder=gemini,reviewer=gemini`. A role whose provider name is unknown (which fails that agent too) is recorded as configured. Values are cut to the column widths, 50 and 100 characters. A switch to the fallback model during the run is not reflected here; the run announces it on the issue.
* **`status`**: `running` while a worker owns the run, then one final value. `queued` is only the column default, because the worker inserts its row as `running`.
  * `completed`: a PR was opened, or a re-run updated the PR an earlier run had opened.
  * `no_changes`: the Coder finished but left nothing to commit.
  * `refused`, `max_steps`, `token_budget`, `usd_budget`, `max_tokens`, `error`: how a Coder run that did not complete ended. `error` is also any unexpected failure in `run_issue` itself.
  * `provider_error`: the Coder's run ended on a provider failure, i.e. a provider error that one switch to the fallback model (when there is one) did not get past, a malformed response, or tool results the provider could not take; or building or running the Coder raised a `ProviderError` or `ValueError` (an unknown provider, say). A provider outage in the middle of a run is therefore recorded as `provider_error`, not `error`.
  * `github_error`: fetching the issue, the clone, the branch or the submit (commit, push, PR) failed.
  * `sandbox_error`: with the sandbox on, no Docker daemon answered, the container did not start, or it could be neither paused nor stopped before host-side git staged the workspace, in which case nothing is committed or pushed.
  * `sandbox_required`: a run without the sandbox, refused before the clone because the worker can reach a Docker daemon (it can read and write `/var/run/docker.sock`, or `DOCKER_HOST` is set) and `ALLOW_UNSANDBOXED_RUNS` is off. The issue gets one comment saying so, with no acknowledgement before it ([sandbox.md](sandbox.md#security-model)).
  * `repo_not_allowed`: `AGENT_REPO_ALLOWLIST` is set and does not name the repository. The worker checks it before it fetches the issue, clones or calls a model, and posts no comment. This catches tasks that reach Redis without passing the gateway's own check.
  * `stale`: abandoned by a crashed worker and reaped (see §4).
  * `index_error`: older rows only; an indexing failure no longer ends a run.

  A task that stands down because the issue already has an active run returns `skipped_duplicate` but writes no row.
* **`branch`, `pr_number`, `pr_url`**: PR and git metadata.
* **Cost & Token tracking**: Captures `steps_used`, `input_tokens`, `output_tokens`, and `cost_usd` for budget auditing. These are run totals: the Planner, Coder and Reviewer share one budget. They are copied to the row once the Coder has returned. The refusals and failures before the Planner (`repo_not_allowed`, `sandbox_required`, `sandbox_error` at start, a `github_error` from the fetch, clone or branch) spend nothing anyway, but a `provider_error` raised while building or running the Coder records zeros even if the Planner has already spent.
* **`error_detail` & `final_text`**: Why a run that did not complete ended (the refusal or error message, or the first 500 characters of a stopped Coder's last text), and the Coder's final summary, cut to 2,000 characters. The API's view of a row (`Run.to_dict()`) leaves `final_text` out.
* **Agent outputs (JSON)**:
  * `planner_output`: the Planner's plan, written when `run_planner` returns.
  * `reviewer_output`: the **review of record**: the first round's review, replaced by every later round that judged the diff. A later round that judged nothing (refused because the budget is spent, a provider error, unusable output) does not replace it and is recorded only in `run_steps`; the PR keeps the earlier review and says the Coder's latest changes went unreviewed. Keys: `verdict`, `concerns`, `testable_concerns`, `confidence`, `summary`, `review_status` (`reviewed`, or `unavailable` when no model judged the diff) and `budget_exhausted` (the cap, `max_steps`, `token_budget` or `usd_budget`, when `run_reviewer` refused to call any model because the run budget was spent; otherwise null). NULL when no review ran, as when the Coder did not complete.
  * `test_evidence`: written once the Coder has returned. `red` and `green` hold the Coder's own Red/Green excerpts from its final summary (empty strings when it gave none; after a review round, from the last re-run that completed). Next to them, the orchestrator's independent evidence:
    * `verification`: `verdict`, `exit_code`, `baseline_exit` and `test_count` from the orchestrator's last test run after the Coder. Present when `VERIFY_TESTS` is on and the Coder completed.
    * `concern_audit`: `verdict` (`tests_added` / `no_tests_added` / `unknown` / `not_applicable`), `testable_concerns`, `tests_before`, `tests_after` and `tests_delta`. Present once a feedback re-run of the Coder has completed with `VERIFY_TESTS` on.

  The three columns came with the migrations in [§3](#3-database-migrations-alembic). The keys inside them are JSON, so adding one, such as `review_status`, `budget_exhausted`, `verification` or `concern_audit`, needs no schema change. [workflow_webhook_to_pr.md](workflow_webhook_to_pr.md) describes the stages that produce these outputs.
* **Timestamps**: Timezone-aware `started_at` and `finished_at`.

### B. The `run_steps` Table
Logs each ReAct cycle step (Reason -> Act -> Observe) in a run, plus one row for each Planner and Reviewer call.
* **When rows are written**: Each row is committed on its own as soon as the agent that produced it returns: the plan after `run_planner`, each review after `run_reviewer` (every round, including one refused for budget or one that failed open), and the Coder's steps (one row per ReAct step) after each Coder run, both the first run and every feedback re-run. The ReAct loop keeps its steps in memory until it returns, so if the Celery worker crashes in the middle of a Coder run, or the run raises, that Coder run's steps are lost; everything written before it is still stored for observation.
* **`run_id`**: Foreign key to `runs.id` with `ondelete="CASCADE"`.
* **`n`**: 0-indexed step number, shared by the three agents so it orders the whole run. A unique constraint on `(run_id, n)` prevents trace duplication.
* **`agent_name`**: `planner`, `coder` or `reviewer` (nullable for rows written before the multi-agent pipeline).
* **`text`**: For a Coder step, the model's text, cut to 500 characters. Planner and Reviewer rows store the agent's JSON output here (cut to 5,000 characters), with the tokens the agent used.
* **`stop_reason`**: The reason the model returned (e.g. `tool_use`, `end_turn`, `max_tokens`, `refusal`); `end_turn` for Planner and Reviewer rows.
* **`tools`**: Stored as a JSON list of the step's tool calls: `name`, `args` as the model sent them (so an `edit_file` call carries the code it wrote), the first 300 characters of the `result`, and `is_error`.
  * *Portability*: Renders as a native `JSONB` column on PostgreSQL for indexability, falling back to standard `JSON` on SQLite during unit tests.

### C. The `webhook_events` Table
An audit log and deduplication registry for webhooks.
* **`delivery_id`**: The unique GitHub event ID (`X-GitHub-Delivery` header).
  * *Deduplication Guard*: A unique index on `delivery_id` rejects a second row for the same delivery. The gateway inserts the row *before* acting on the event, which turns the index into an atomic claim (§4).
* **`action_taken`**: Records what was done: `received` (claimed, outcome not yet decided), then `skipped` (not actionable, or repository not allowlisted) or `enqueued`. A row left at `received` means its outcome was never recorded: the request is still in flight, died before finishing, or could not write the update. A duplicate delivery adds no row. Manual `POST /runs` triggers are recorded too, after enqueueing, as `manual-<run_id>` with `event_type = "manual"`; a refused one (401, 403, 400, 429 or 503) writes no row.

---

## 2. Session & Engine Management (`db/session.py`)

Database connectivity is managed through a lazy engine singleton:
- **Connection Pooling**: Configured with `pool_size=5` and `max_overflow=10` to support concurrent Celery workers, and `pool_pre_ping=True` to automatically drop stale connections.
- **SQLite Fallback**: If the URL starts with `sqlite://`, the factory automatically injects `StaticPool` and disables thread checks. This allows in-memory SQLite instances to share state across sessions in unit tests without dropping the database between connections.
- **`get_session()`**: A context manager that handles transactions. It auto-commits on success, auto-rolls back on exception, and guarantees connection return.

---

## 3. Database Migrations (Alembic)

Database schema updates are managed using **Alembic**.

### Key Configurations
* **`alembic.ini`**: Points to the target PostgreSQL URL (`postgresql://agent:agent@localhost:5432/auto_swe_agent`). `DATABASE_URL`, when set, takes precedence (`db/migrations/env.py`).
* **`db/migrations/env.py`**: Reads `Base.metadata` from `db.models` to enable the `--autogenerate` engine, making schema diffing automatic.

### Revisions
Applied in this order (`db/migrations/versions/`):

| Revision | Change |
|---|---|
| `ce67fdd77d09` | Initial schema: `runs`, `run_steps`, `webhook_events` |
| `a3f82c1d4e91` | Multi-agent columns: `runs.planner_output`, `runs.reviewer_output`, `run_steps.agent_name` |
| `b7e4a9f12c03` | `runs.test_evidence` |
| `c4d1e88a5f27` | Append-only `runs`: the `(repo, issue_number)` unique constraint is replaced by the partial index `uq_runs_active_issue` |

### Migration Commands
To apply the database schema or bring it up to date:
```bash
# Run from the project root inside the venv
alembic upgrade head
```

---

## 4. Idempotency & Webhook Deduplication

To prevent duplicate work and race conditions, the system uses two layers of idempotency guards:

1. **Ingress Deduplication (API level)**:
   `webhook_github` (`app/main.py`) claims each delivery before acting on it. Once the signature, JSON and event-header checks pass, it INSERTs a `webhook_events` row for the `X-GitHub-Delivery` ID with `action_taken = 'received'`. The unique index on `delivery_id` makes that INSERT atomic: when the same delivery arrives twice, exactly one INSERT succeeds, with no application-level locking. (A check-then-insert would let two concurrent deliveries both pass the check, and recording the event only after enqueueing would leave no record of a crash in between. Concurrent duplicates can still both get through in one case; see **Duplicate**.)
   - **Duplicate**: The INSERT fails with `IntegrityError`. If the existing row is already `enqueued` or `skipped`, the gateway responds immediately with `202 Accepted ("duplicate webhook ignored")` without enqueuing the Celery job. A row still at `received` is processed again: its attempt may have died after claiming but before enqueueing, and reprocessing keeps that delivery from being lost. The gateway cannot distinguish that from an attempt still in flight, or from one that enqueued but failed to record it, so near-simultaneous duplicates can both be enqueued, each under its own `run_id`. The worker-level guard below keeps those runs from overlapping, not from running one after the other.
   - **Resolution**: Once the gateway has decided, it updates the row to `skipped` (`204`) or `enqueued` (`202` with the `run_id`).
   - **Database down**: Deduplication fails open. The webhook is processed without it and a warning is logged, because dropping real work is worse than a short window without dedup. The worker-level guard below still applies whenever the worker can reach the database.
   - A request without an `X-GitHub-Delivery` header is given a random `unknown-<uuid>` ID, so it is never treated as a duplicate.

   Tests: `TestWebhookDedup` in `tests/test_audit_improvements.py` covers a duplicate delivery, a crash between claim and enqueue, and deduplication of a skipped event.

2. **Execution Serialization (Worker level)**:
   When `run_issue` (`workers/tasks.py`) starts, it:
   1. Marks `running` rows for the same `(repo, issue_number)` that are older than `MAX_WALLCLOCK_S + 300` seconds as `stale` (`_reap_stale_runs`). Their worker crashed, and left alone they would block the issue forever.
   2. Looks for a run that is still `running` for that issue. If there is one, the task logs a skip message and returns `skipped_duplicate` without writing a row.
   3. Inserts its own `running` row under the `run_id` minted by the API. If another worker inserted first, the partial unique index `uq_runs_active_issue` rejects the INSERT with `IntegrityError` and this task stands down as `skipped_duplicate`. The database is the arbiter; no lock is needed.

   Only then does it check the repository allowlist, so a refused task still leaves a finished row (`repo_not_allowed`). Finished runs are never modified by a later attempt: a re-run adds a new row with its own steps. If the database is unreachable at this point, the run continues without persistence (with a logged warning) rather than failing.

   *Known gap:* the task is acknowledged late (`acks_late=True`), so a worker crash redelivers it. The redelivered task finds its own `running` row and exits as `skipped_duplicate` (arriving after the reap, it would instead collide with that row's primary key, because the `run_id` is also the task id, and stand down the same way). The crashed run is therefore not retried, and new runs for the issue are refused until the row is more than `MAX_WALLCLOCK_S + 300` seconds old, when the next run reaps it. Closing the gap is still an open design decision (see [What's next](../README.md#whats-next) in the README); the candidate fix is a reap that recognises a redelivery of the same task by its `run_id`, tuned together with the Redis broker's `visibility_timeout`.

---

## 5. REST Query API (`app/main.py`)

Several database-backed observability endpoints are available:

* **`GET /runs`**: Fetches the execution history, sorted by `started_at` DESC, as `{"runs": [...], "next_cursor": ...}`.
  * *Parameters*: `status` (filter), `repo` (filter), `limit` (default 20, max 100).
  * *Keyset Pagination*: Implemented using a `cursor` parameter. Clients pass the UUID of the last item received to retrieve the next page cleanly; a full page returns it as `next_cursor`.
* **`GET /runs/{run_id}`**: Retrieves a specific run: every `runs` column described in §1 except `final_text`, including `provider`, `model`, `error_detail`, `planner_output`, `reviewer_output` and `test_evidence`. If the run is not in the database (still queued, persistence failed, or the task stood down as `skipped_duplicate`), it falls back to polling Celery's result backend. A malformed id gets `400`.
* **`GET /runs/{run_id}/steps`**: Returns the run's `run_steps` rows in step order, as `{"run_id", "agent_filter", "steps": [...]}`. Each step carries `n`, `agent_name`, `stop_reason`, `text`, `input_tokens`, `output_tokens`, `tools` and `created_at`, with the contents and limits described in §1.B. The optional `agent` parameter filters to `planner`, `coder` or `reviewer` steps. A run with no row gets `404`.
* **`GET /readyz`**: Readiness probe. Returns `200` only when both Redis and PostgreSQL are reachable (`503` otherwise), and reports whether the sandbox is on. `GET /healthz` is the liveness probe.

**None of these endpoints takes a token.** `AGENT_API_TOKEN` guards only `POST /runs`, so anyone who can reach the API can list every run and read every trace: the plans and reviews, the code the Coder wrote (in `edit_file` arguments) and the start of everything it read, test output included. Under docker-compose the API listens on `127.0.0.1:8000` only. Anything that exposes it, such as a TLS reverse proxy, exposes these endpoints too unless it restricts them, which matters as soon as a target repository is private.

---

## 6. Offline Testing & Verification

Each layer includes a mock-backed offline test suite that can be run without Redis or PostgreSQL:

* **Models Self-Test**: Validates schemas, constraints, and serialization logic:
  ```bash
  python -m db.models
  ```
* **Task Self-Test**: Validates worker orchestrator wiring, run updates, and step-saving routines:
  ```bash
  python -m workers.tasks
  ```
* **API Gateway Self-Test**: Runs the FastAPI app in-process with `starlette.testclient` against in-memory SQLite, and tests HMAC verification, webhook deduplication, the manual trigger's authentication, allowlist, sandbox opt-out refusal and rate limit, the read endpoints, and the health routes:
  ```bash
  python -m app.main
  ```
* **pytest suite**: `tests/` covers the same layers in more depth: the deduplication claim (`TestWebhookDedup`), the run row's `provider` and `model`, `sandbox_required` and the review of record (`tests/test_orchestrator_hardening.py`), and `repo_not_allowed` (`tests/test_orchestrator_review_order.py`):
  ```bash
  python -m pytest tests/test_audit_improvements.py -k WebhookDedup
  ```
