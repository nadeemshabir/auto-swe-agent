# The ReAct Agent Loop (`loop.py`)

This document explains the architecture and workflow of the `agent/loop.py` module, together with the pluggable `agent/providers/` package it depends on. This module is the **brain** of the autonomous SWE agent: it takes a task (like a GitHub issue) and a workspace (a checked-out repo), then drives an LLM through a Reason → Act → Observe cycle until the task is done — making code edits and running tests along the way.

## Core Loop

The agent repeats a single cycle until it finishes or runs out of budget:

1. **Reason**: Send the conversation so far to the LLM and ask what to do next.
2. **Act**: If the LLM asks to use a tool (search, read, edit, test), run that tool.
3. **Observe**: Feed the tool's result back into the conversation.
4. **Repeat**: Loop back to step 1 with the new information, until the model says it's done.

This is the classic **ReAct** pattern (Reason + Act), implemented as a *manual* loop so we keep full control over budgets, logging, and safety.

---

### 1. The Provider Abstraction (`agent/providers/`)

The loop never talks to a specific AI company's code directly. Instead it talks to a generic `LLMProvider` interface, and a thin "adapter" translates to whichever vendor is selected. This means the agent can run on **Anthropic Claude** or **Google Gemini** by changing `LLM_PROVIDER` (and `LLM_MODEL` to match), with no change to the loop itself. The loop resolves its provider as the `coder` role (`get_provider_for_role("coder")`): `CODER_PROVIDER` / `CODER_MODEL` if set, otherwise `LLM_PROVIDER` / `LLM_MODEL`, otherwise a built-in default. An `LLM_MODEL` that names the other vendor's model is ignored, with a warning, and the provider's default model is used instead.

- **`base.py`**: Defines the contract — the `LLMProvider` interface plus shared data shapes (`ToolSpec`, `ToolCall`, `LLMResponse`, `Usage`). The loop only ever uses these neutral shapes.
- **`anthropic_provider.py`**: The Claude adapter. Defaults to `claude-opus-4-8`, uses adaptive thinking and the effort setting on models that support them, and reads the key from `ANTHROPIC_API_KEY`.
- **`gemini_provider.py`**: The Gemini adapter. Uses the `google-genai` SDK with manual function calling, defaults to `gemini-3.5-flash`, and reads `GEMINI_API_KEY` (or `GOOGLE_API_KEY`).
- **`get_provider()`**: A factory that picks the right adapter at runtime based on the `LLM_PROVIDER` env var (default `anthropic`).

Each adapter is responsible for the messy vendor-specific details: how to phrase a request, how tools are declared, what a tool call looks like coming back, how to count tokens, and how to price usage. Details, including the model guard and fallbacks: [llm-provider-abstraction.md](llm-provider-abstraction.md).

### 2. The Budget Controller (`Budget`)

Because every LLM call costs money and time, the agent runs on a strict allowance. Before *every* model call, the loop checks whether any limit has been hit:

- **`max_steps`**: the maximum number of model calls (`MAX_STEPS`, default 30).
- **`max_total_tokens`**: a cap on cumulative input + output tokens (`MAX_TOTAL_TOKENS`, default 500,000).
- **`max_usd`**: a hard ceiling on estimated dollar spend (`MAX_USD`, default 5.0).

After each call, `record()` adds the new token usage and cost. If any limit is reached, the run stops cleanly with that limit as its status (`max_steps`, `token_budget` or `usd_budget`), rather than running forever. In the full pipeline the orchestrator (`workers/tasks.py`) creates one `Budget` per run and shares it with the Planner and the Reviewer, so all three agents' calls count toward the same caps, and all three check them before every model call: the Planner before its JSON nudge and its fallback model as well, the Reviewer before its fallback. `MAX_STEPS` is therefore a hard ceiling for the whole run, and the token and USD caps can be overshot only by the one call that crossed them. What a spent budget does to each stage is in [how-it-works.md](how-it-works.md#4-cost-control).

### 3. The Tools (`default_tools`)

The model can't touch the repository directly — it can only *request* actions through a fixed set of tools. Each tool is a small Python function bound to the workspace (`default_tools(workspace, sandbox=None, retrieval=True)`). Every result is cut to its first 16,000 characters (`MAX_TOOL_RESULT_CHARS`) before it reaches the model, with a note saying so.

- **`retrieve_context`**: semantic code search over the vector index (`retrieval.assemble_context`): a natural-language `query` and an optional `k` (default 8 chunks), packed into at most 4,000 tokens (`RETRIEVE_TOKEN_BUDGET`). How the index is built and searched: [retrieval.md](retrieval.md).
- **`search_code`**: exact/regex text search, like grep and in pure Python, over every file type: the Coder's system prompt points it at identifiers quoted in the issue or a stack trace, config constants and non-Python files, and it reaches files the semantic index never holds, such as configuration, Markdown and code in a language without a loaded grammar ([retrieval.md](retrieval.md) has its place among the localization layers). It returns `path:line: text` matches, each line cut to 200 characters, and takes an optional `path` to narrow the search to a file or directory. It skips `.git`, virtualenvs, `node_modules`, caches and build output; symlinked files and anything else that resolves outside the workspace; anything but a regular file, such as a FIFO; files over 2,000,000 bytes (`MAX_WHOLE_FILE_BYTES`); and binary files (a NUL byte in the first 1,024 characters). It stops after 100 matches (`MAX_SEARCH_RESULTS`) with a note to narrow the pattern or path.
- **`read_file`**: read a file's exact contents before editing. It reads at most 200,000 bytes (`MAX_READ_BYTES`, with a note when the file is longer), so a sparse file cannot make it allocate its claimed size. The 16,000-character cap on every result applies on top, and the tool takes no offset, so the model sees only the first 16,000 characters of a longer file; `search_code` still finds lines further in.
- **`edit_file`**: make a precise change by replacing an exact string that must occur exactly once (no match, or several, is an error that says which), or create a new file by passing an empty `old_string`. A create refuses a path that already exists and makes any missing parent directories. A replacement needs a regular file of at most 2,000,000 bytes (`not a file` and `too large to edit` otherwise). After each successful edit or create it re-indexes that one file (`retrieval.index_file`), so `retrieve_context` searches the working tree rather than the clone-time snapshot. The re-index is best-effort: a failure is logged and never fails the edit.
- **`run_tests`**: run `pytest -q` on the whole suite or on an optional target (a file, directory or node id), and return `exit code: N` with the tail of the output. On the host it uses the workspace's own `.venv` interpreter when there is one (otherwise the agent's), gives up after 300 s (`RUN_TESTS_TIMEOUT`), and runs as described under *Host-side test runs* below. With a sandbox it runs in the container instead — see [sandbox.md](sandbox.md).
- **`list_dir`**: list a directory's entries, directories with a trailing `/`, skipping `.git`, `.venv`, `__pycache__`, `node_modules` and the agent's own cache directories, and stopping at 500 entries.

`default_tools(..., retrieval=False)`, which `ReActAgent(retrieval=False)` passes on, builds the tools without semantic retrieval: no `retrieve_context`, and no re-index after an edit, so nothing reads or writes the vector index. The agent then uses `NO_RETRIEVAL_SYSTEM`, the default system prompt without the line that points at `retrieve_context`; an explicit `system` or `tools` argument still wins. The eval harness's `--no-retrieval` arm uses this; the pipeline keeps the default.

Three safety properties are built into the file tools:

- **Path confinement**: `_safe_path()` resolves every path the model passes (to `read_file`, `edit_file`, `list_dir`, `search_code`, and `run_tests` on the host), following symlinks, and refuses anything outside the workspace root, blocking path-traversal attacks like `../../etc/passwd`. It also refuses anything at or under a directory named `.git`, at the top level or nested, in any letter case, a symlink into one included. The reason: `agent/github.py` runs git on the host in this workspace, and git runs commands that a repository's config names (a filter driver, `diff.external`, an `ext::` remote), so a `.git/config` written through `edit_file` would run code as the worker. Names such as `.gitignore`, `.gitattributes` and `.github/` are unaffected, and git never tracks a `.git` path, so no repository content is lost to the rule. The sandbox applies the same workspace-root check to its `run_tests` target (`Sandbox._container_path`).
- **The file actually opened**: with the sandbox off, a process a test run left behind (one that moved out of the run's process group, below) can still be changing the workspace. Between the path check and the open it could swap a directory on the path for a symlink, to a file outside the workspace or to `/proc/self`, whose `environ` holds every secret the worker has, or leave a FIFO there, whose open would block. So `read_file`, `edit_file` (its read, its rewrite and its create) and `search_code` open without following a symlink in the last component and without blocking (`O_NOFOLLOW | O_NONBLOCK`), and use the file only if it is a regular file (for a create, the directory it goes into) whose real path, as the kernel reports it in `/proc/self/fd`, lies inside the workspace, outside any `.git` and outside `/proc`, and which is not on the procfs mounted at `/proc` either (`_check_opened`; the device is compared because, through another mount namespace, the kernel can report a `/proc` file under a path inside the workspace). Reads and writes go through that same descriptor: a rewrite truncates the file only after the check, and a create makes the file exclusively (`O_CREAT | O_EXCL`) in the directory it checked. A failed check reads `path 'X' changed while it was being read` (or `written`, `created`), or `path 'X' is in /proc, which the tools never read or write`; `search_code` skips such a file silently. (The kernel already withholds `environ` from the compose worker, which is non-root and non-dumpable; a worker running as root, or a dumpable process such as the CLI or the eval harness, could read its own.) A symlink that stays inside the workspace works: the tools use the file it points to. Without `/proc/self/fd` (not Linux) only the path checks and the file-type check apply. `list_dir` still lists by path, and the indexers that `edit_file` and the orchestrator call still open files by path ([retrieval.md](retrieval.md), *Known limits*).
- **Consistent newlines**: the tools read and write bytes, never text mode. Text is decoded as UTF-8 (an invalid byte becomes U+FFFD) with CRLF and CR turned into LF, so the model's `\n`-based edits match on every platform, and a file `edit_file` changes is written back as UTF-8 with LF line endings throughout.

**Host-side test runs.** The repo's tests are code the agent did not write. With the sandbox off, `run_tests` (and `run_test_suite`, below) run them through `_run_host_tests()`:

- **Environment**: pytest starts with `_scrubbed_env()`, a copy of the environment without `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GITHUB_WEBHOOK_SECRET`, `AGENT_API_TOKEN`, `DATABASE_URL`, `REDIS_URL`, or any variable whose name contains `TOKEN`, `SECRET`, `KEY`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `PRIVATE`. The rules live in `agent/envscrub.py`, which host-side git and the docker CLI use as well.
- **Lifetime**: pytest runs in a session of its own, and when the run ends, normally, by its timeout, or by an exception such as Celery's soft time limit, its whole process group is killed (SIGKILL), so a server or other background process the tests started does not outlive the run. One that holds pytest's output pipes cannot stall it either: once pytest exits, the group is killed and the rest of the output collected, waiting at most 5 s (`HOST_TESTS_DRAIN_S`) for a process outside the group that still holds them.
- **Output** is decoded as UTF-8 with invalid bytes replaced, so nothing the tests print can make the run itself fail.

That keeps the credentials out of the tests' own environment and leaves nothing running in their process group, nothing more. The tests still run as the worker's user, with its network and files, and a process that leaves the group (`setsid`, or a daemon's double fork) survives the run. A started Celery worker on Linux makes its own processes non-dumpable (`workers/__init__.py`), so such code cannot read their environment through `/proc`; the CLI and the eval harness do not. Keep the sandbox off only for repositories you trust. For any other, turn it on: `USE_SANDBOX=true` in the service, `--sandbox` with the CLI, which does not read `USE_SANDBOX`. The eval harness has no sandbox option and runs every test on the host. [sandbox.md](sandbox.md#security-model) lists what host-side tests can still reach.

### 4. The Agent (`ReActAgent.run`)

This is the engine that ties it all together. Given a task, it builds the conversation and runs the loop:

1. Check the budget — stop if exhausted.
2. Ask the provider for the next step (`provider.complete`, at most 8,192 output tokens: `max_output_tokens`; on Gemini the thinking budget comes on top). If the call fails with a `ProviderError`, switch once to the `coder` role's fallback model and carry on with the same conversation (`_switch_to_fallback`; the fallback stays on the same provider, so the vendor-native message history stays valid). The switch is reported through `on_model_switch`, which the orchestrator turns into an issue comment. There is no second switch, none when the caller passed in its own provider, and none when the `coder` role has no distinct fallback: `get_fallback_for_role` returns `None` when the fallback is the model already configured, as with the Anthropic defaults, where `DEFAULT_MODELS` and `FALLBACK_MODELS` both name `claude-opus-4-8`. The run then ends as `provider_error`. Any other exception from the call ends it as `error`.
3. Record the usage and cost, and append the model's reply to the conversation. A reply the provider cannot turn back into a turn ends the run as `provider_error`.
4. Decide what happened based on the model's `stop_reason`:
   - **Refusal** → stop and report it (`refused`).
   - **Tool calls** → run each one via `_dispatch`, send the results back, and loop again. Results the provider cannot take end the run as `provider_error`.
   - **Pause** (`pause_turn`) → call the model again.
   - **Finished** (`end_turn`, or any other stop reason) → return the final answer (status `completed`; a reply cut off at the output cap ends as `max_tokens`).

A key robustness feature is `_dispatch`: when a tool fails, the error is captured and handed *back to the model* as a failed result (so it can try a different approach), instead of crashing the whole run. A buggy tool can never kill the loop. `_dispatch` also keeps the latest `run_tests` output (`last_test_output`), which the Reviewer reads when the orchestrator's own verification run is switched off, and flags plan deviations in plan-guided runs (next section).

### 5. Plan-guided runs (`run_with_plan`)

In the full pipeline this loop is the **Coder**. The orchestrator calls `run_with_plan(task, plan, repo_map=...)`, and `_build_planned_task()` puts structured context above the original issue text:

- **Repair plan** — the Planner's understanding, root-cause hypothesis, `files_to_touch`, steps, test strategy and risk notes.
- **Test-first instructions** — when the plan has a `test_strategy`: write the test, watch it fail (Red), fix the code, watch it pass (Green), and report both outputs under `### Red (before fix)` and `### Green (after fix)`. `extract_test_evidence()` later pulls those sections into the PR body.
- **Repository map** — files ranked by structural relevance (`agent/repomap.py`, `build_repo_map`; budget `REPO_MAP_TOKENS`, default 1500 tokens). It is included once, so the Coder starts with the repo's layout instead of discovering it one `list_dir` at a time, and still has it when names are unhelpful and `retrieve_context` misleads. The map currently covers Python files only (it is built with `ast`).

During the run, `_dispatch` flags, but does not block, any `edit_file` outside `files_to_touch`: a `[PLAN DEVIATION]` note is appended to the tool result and recorded in `plan_deviations`, which the PR body lists.

---

### Additional Features

#### Structured Trace & Result (`RunResult`)
Every run returns a `RunResult` containing a status (`completed`, `refused`, `max_steps`, `token_budget`, `usd_budget`, `max_tokens`, `provider_error`, `index_error` or `error`), the final text, the budget summary (steps, tokens, cost), and a step-by-step trace of what the agent did — which tools it called, with what arguments, and the outcomes. This makes the agent's behaviour observable: the orchestrator writes each step to the `run_steps` table ([persistence.md](persistence.md)), which `GET /runs/{id}/steps` serves.

#### Independent Test Run (`run_test_suite`)
`run_test_suite(workspace, sandbox=None, timeout=300)` runs the whole suite and returns `(exit_code, output)`. It is not a tool the model calls. `completed` only means the model *stopped*; nothing in the loop proves it ran the tests after its last edit, or that they passed. So, when `VERIFY_TESTS` is on (the default), the orchestrator calls this itself: once before the Planner (the baseline), and again after each Coder run that completes, whether the first run or a feedback re-run (verification). Each verification is judged against the baseline, and the PR's *Independent verification* section shows the latest one. A feedback re-run that raises or ends with any other status is not verified: the orchestrator undoes its edits (`_restore_tree` in `workers/tasks.py`), so the PR holds the change as last reviewed and verified, and says so if the undo fails. `run_test_suite` picks the interpreter the same way as `run_tests` and runs host-side through `_run_host_tests()`, or in the sandbox when given one. A timeout, a launch failure or a sandbox error comes back as exit code `-1` with the reason in the output, and so does a sandbox run that its time limit killed (`TIMED OUT`): for the baseline that means there is nothing to compare against, and for a verification the verdict `error`. A sandbox run killed sooner, by the OOM killer say, keeps its exit code 137 and counts as a failed suite, and output that is not valid UTF-8 never turns a run into `-1`. The eval harness uses it for its own baseline and verification runs. The orchestrator's side is in [workflow_webhook_to_pr.md](workflow_webhook_to_pr.md): the baseline is [Stage 3b](workflow_webhook_to_pr.md#stage-3b-baseline-test-run) and the verification [Stage 6b](workflow_webhook_to_pr.md#stage-6b-independent-verification).

#### Offline Self-Test (`_selftest`)
Running `python -m agent.loop` with no arguments runs a self-test that exercises the file tools and safety guards (creating, listing, reading, editing, the traversal block, and the ambiguous-edit guard) **without needing an API key or an LLM call**. This lets you verify the tooling works before spending money on a real run. Its edits go through `edit_file`'s best-effort re-index, so if the retrieval dependencies are installed the local embedding model is loaded (and downloaded on first use); a failure there is ignored.

#### Command-Line Interface (`_main`)
The module is runnable directly. `python -m agent.loop "Fix the bug in X" --workspace /path/to/repo` runs a real task, with flags to control the budget (`--max-steps`, `--max-usd`), to index the repo first (`--auto-index`), and to run tests in the sandbox (`--sandbox`, `--sandbox-image`; see [sandbox.md](sandbox.md)). The vector index lives in memory for the life of the process, so without `--auto-index`, `retrieve_context` starts with an empty index. With it, a failure that stops indexing outright (a missing retrieval dependency, for example) ends the run as `index_error`; a file that fails to parse or embed is logged and skipped instead, and the run continues with whatever was indexed. If the embedding model cannot be loaded, that can be every file, leaving the index empty. (The orchestrator indexes the repo itself and carries on without the index if that fails.) The command exits 0 when the run ends `completed` or `max_tokens`, and 1 otherwise, or when the sandbox, the provider or the workspace cannot be set up.
