# ADR-001: Pluggable LLM Provider (Anthropic Claude **or** Google Gemini)

**Status:** Accepted · **Date:** 2026-06-25 (implementation notes updated 2026-12) · **Applies to:** `agent/providers/`, used by `agent/loop.py` (the Coder's ReAct loop), `agent/planner.py` and `agent/reviewer.py`

## Context

The autonomous SWE agent's reasoning core is an LLM. We do **not** want the
agent loop hard-wired to one vendor. We want to switch between **Anthropic
Claude** and **Google Gemini** (and add others later) without touching the
ReAct loop, the tool definitions, or the retrieval layer.

Two consequences drive the design:

1. **The loop must speak one internal shape**, and a thin adapter per provider
   translates to/from each vendor's API.
2. **Token counting is provider-specific.** `agent/retrieval.py` therefore uses
   a cheap, provider-neutral *estimate* (`count_tokens`, ~3.5 chars/token) for
   context packing, and defers *exact* counts to the active provider's API at
   loop time. No provider tokenizer (and specifically not `tiktoken`, which is
   OpenAI's) lives in the retrieval hot path.

## Decision

A small `LLMProvider` interface. The loop depends only on this interface; each
provider is a self-contained adapter selected at runtime by config.

### Configuration (env / `.env`)

| Variable | Meaning | Example |
|---|---|---|
| `LLM_PROVIDER` | which adapter to load | `anthropic` \| `gemini` |
| `LLM_MODEL` | model id (provider-specific); empty = the provider's default | `claude-opus-4-8` / `gemini-3.5-flash` |
| `PLANNER_PROVIDER` / `PLANNER_MODEL`, `CODER_PROVIDER` / `CODER_MODEL`, `REVIEWER_PROVIDER` / `REVIEWER_MODEL` | per-role override; empty = use `LLM_*` | `CODER_MODEL=gemini-3.5-flash-lite` |
| `LLM_FALLBACK_MODEL` | model to retry on when the configured one fails; used only by roles on the provider it belongs to | built-in: `claude-opus-4-8` / `gemini-2.5-flash` |
| `LLM_EFFORT` | reasoning effort (Claude; default `high`) | `low`\|`medium`\|`high`\|`xhigh`\|`max` |
| `ANTHROPIC_API_KEY` | Claude credential | — |
| `GEMINI_API_KEY` | Gemini credential (`GOOGLE_API_KEY` also works, but docker-compose passes only `GEMINI_API_KEY`) | — |
| `ANTHROPIC_MAX_RETRIES` / `GEMINI_MAX_RETRIES` | retries inside the adapter before it raises `ProviderError` | `1` (default) |
| `GEMINI_THINKING_BUDGET` | tokens a Gemini model may spend thinking per call, given on top of the call's output cap; `0` = the model's default, where thinking shares the cap | `2048` (default) |

There is no output-cap variable. The caps are set in code: 8,192 tokens per
Coder call (`ReActAgent(max_output_tokens=...)`), 2,048 for the Planner and
1,024 for the Reviewer (the `max_tokens` arguments of `run_planner` and
`run_reviewer`). They bound the answer: on Gemini the thinking budget is
added on top (see the Gemini adapter below). Under docker-compose, `.env` only fills in
`docker-compose.yml`, whose `x-agent-env` block passes each of these
variables except `GOOGLE_API_KEY` to the containers; see
[deployment.md](deployment.md) §4.1.

Built-in defaults live in `agent/providers/__init__.py`: provider `anthropic`
(`DEFAULT_PROVIDER`), model `claude-opus-4-8` for Anthropic and
`gemini-3.5-flash` for Gemini (`DEFAULT_MODELS`). `.env.example` ships with
`LLM_PROVIDER=gemini` and `LLM_MODEL=gemini-3.5-flash`; `docker-compose.yml`
defaults `LLM_PROVIDER` to `gemini` and passes a missing `LLM_MODEL` as empty,
which means the provider's default. Provider and model are **configurable**
per role (effort is global), so a strong model can plan and review while a
cheaper one does the Coder's many turns, which is where most tokens go.

Each role resolves independently (`resolve_role`): its own `<ROLE>_PROVIDER` /
`<ROLE>_MODEL`, then `LLM_PROVIDER` / `LLM_MODEL`, then the built-in default.
A global `LLM_MODEL` is inherited only when the role ends up on the global
provider: model ids are provider-specific, and a Gemini id must never reach the
Anthropic API. An unknown provider name raises `ProviderError` rather than
silently falling back to a default.

**The provider guard.** The global pair can disagree too: switch
`LLM_PROVIDER` and `LLM_MODEL` still names the old vendor's model. When
`LLM_MODEL` or `LLM_FALLBACK_MODEL` recognisably belongs to one provider
(`claude-*` is Anthropic's; `gemini-*`, `gemma-*` and `models/*` are
Gemini's), a role on the other provider ignores it, logs a warning such as
`LLM_MODEL='gemini-3.5-flash' is a model for gemini, but the provider is
anthropic: ignoring it and using 'claude-opus-4-8' instead`, and uses its own
provider's `DEFAULT_MODELS` entry, or `FALLBACK_MODELS` entry for the fallback
(`_global_model`). An id that matches none of these prefixes is passed
through, and the provider's API decides. Switching `LLM_PROVIDER` alone
therefore runs the new provider's built-in default rather than a model you
chose, so change the two together. An explicit `<ROLE>_MODEL`, or a `model=`
argument in code, is sent as written: pair a `<ROLE>_MODEL` that names the
other vendor's model with its `<ROLE>_PROVIDER`. Because each role keeps only
a fallback id that belongs to its provider, `LLM_FALLBACK_MODEL` can stay set
when roles use different providers.

The adapters never read `LLM_MODEL`: an `AnthropicProvider` or
`GeminiProvider` built without a model uses its provider's `DEFAULT_MODELS`
entry. `get_provider()` and `resolve_role()` apply `LLM_MODEL`, with the
guard, so every entry point resolves it the same way: the pipeline's per-role
builds, the eval harness, the `agent.loop` CLI and `scripts/smoke_provider.py`.

**What a run records.** `runs.provider` and `runs.model` hold what the roles
resolve to (`_run_models` in `workers/tasks.py`), not the raw `LLM_PROVIDER` /
`LLM_MODEL`: the value itself when all three roles share it, otherwise one
entry per role (`planner=anthropic,coder=gemini,reviewer=gemini`), cut to the
columns' 50 and 100 characters. A role whose provider name is unknown, which
fails that agent too, is recorded as configured. A switch to the fallback
model during the run is not reflected there; the run announces it on the
issue. The eval harness records each role's provider and model in its result
rows (`models`), and any switch in `model_switches`.

### Interface

```python
# agent/providers/base.py (abridged)
from dataclasses import dataclass
from typing import Any, Protocol

@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]   # JSON Schema: the one canonical tool shape

@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]

@dataclass
class Usage:
    input_tokens: int = 0          # Usage + Usage sums, for the budget controller
    output_tokens: int = 0

@dataclass
class LLMResponse:
    text: str                      # text blocks joined (may be "")
    tool_calls: list[ToolCall]
    stop_reason: str               # "end_turn" | "tool_use" | "max_tokens" | "refusal" | "pause_turn" | ...
    usage: Usage
    raw: Any = None                # provider-native turn, echoed back verbatim next turn

class LLMProvider(Protocol):
    name: str
    model: str

    # One model turn. Must raise ProviderError on any unrecoverable API failure.
    def complete(self, *, system: str, messages: list[Any],
                 tools: list[ToolSpec], max_tokens: int) -> LLMResponse: ...

    # Turn construction, in the provider's native format (opaque to the loop).
    def user_message(self, text: str) -> Any: ...
    def assistant_turn(self, resp: LLMResponse) -> Any: ...
    def tool_result_message(self, results: list[tuple[ToolCall, str, bool]]) -> Any: ...

    # Accounting.
    def count_tokens(self, *, system: str, messages: list[Any], tools: list[ToolSpec]) -> int: ...
    def cost_usd(self, usage: Usage) -> float: ...
```

The `messages` list is provider-native and opaque to the loop: it only ever
appends what `user_message()`, `assistant_turn()` and `tool_result_message()`
return. `assistant_turn()` echoes `resp.raw`, so thinking and tool-call blocks
survive into the next turn.

`loop.py` runs a **manual agentic loop** against this: call `complete()`; if
the response carries tool calls, execute each `ToolCall` (`retrieve_context`,
`search_code`, `read_file`, `edit_file`, `run_tests`, `list_dir`), append the
results with `tool_result_message()`, and repeat until the model stops —
enforcing the step, token and USD caps of `Budget`, which accrues the `usage`
each response reports. The Planner and Reviewer make tool-less `complete()`
calls. The Reviewer makes one per review round, plus one on the fallback model
when the first gives no usable review. The Planner makes one, plus a second on
the same model asking for raw JSON when the reply yields no plan; if there is
still no plan, it repeats both on the fallback model (at most four calls).
Their calls count toward the run's shared `Budget`, and both check it before
each call, as the loop does before each step: once a cap is reached, the
Planner makes no further call (no nudge, no fallback) and returns the no-plan
outcome, and the Reviewer makes none and fails open as `approve` with
`review_status` `unavailable` and `budget_exhausted` naming the cap. What that
does to the run: [how-it-works.md](how-it-works.md#4-cost-control).

**Fallback.** A configured model can be reachable but unusable: overloaded, or
producing output the caller cannot parse. `get_fallback_for_role(role)` returns
the same provider on a stable model (`LLM_FALLBACK_MODEL` when it belongs to
that provider, else `FALLBACK_MODELS`: `claude-opus-4-8` /
`gemini-2.5-flash`), or `None` when that is the model the role is configured
with. That is the case on Anthropic's built-in defaults, where `DEFAULT_MODELS`
and `FALLBACK_MODELS` both name `claude-opus-4-8`: a role on that model has no
fallback unless `LLM_FALLBACK_MODEL` names another Anthropic model. The Coder
switches once on a `ProviderError` and keeps its conversation; the Planner and
Reviewer repeat their attempt once on the fallback model when the configured
model yields no usable plan or review, budget permitting. Only an agent that
resolved its own provider looks a fallback up: one handed a provider
(`provider=`) keeps it, though the Planner and Reviewer still use a
`fallback_provider` passed with it. The orchestrator posts an issue comment
whenever a switch happens. A fallback never crosses providers, because the
message history is in the vendor's native format.

### Provider notes

**Anthropic (default, concrete).**
- SDK: `anthropic`; default model `claude-opus-4-8`; **manual agentic loop**
  (not the auto tool-runner) so we keep budget caps and step logging.
- `client.messages.create(model=..., max_tokens=..., system=..., tools=...,
  messages=..., thinking={"type": "adaptive"},
  output_config={"effort": LLM_EFFORT})`. `thinking` and `output_config` are
  sent only to models listed as supporting them (`_ADAPTIVE_THINKING_MODELS`,
  `_EFFORT_MODELS`); if the API still rejects them, the adapter drops both and
  retries once.
- Tools: `{"name","description","input_schema"}` — this is our canonical shape;
  other adapters convert to/from it.
- **Always check `response.stop_reason` before reading content** — handle
  `tool_use`, `end_turn`, `max_tokens`, and `refusal`. Loop on `tool_use`,
  feeding `tool_result` blocks back as a user turn with matching `tool_use_id`.
- Exact counts: `client.messages.count_tokens(model=..., system=..., tools=...,
  messages=...)` — use for budget-critical checks, not per-step.
- Stream when `max_tokens` is large (≳16k) to avoid SDK HTTP timeouts. The
  adapter does not stream today: the largest cap in the pipeline is the
  Coder's 8,192 tokens, and the client timeout is 120 s.
- Retries: the SDK retries once (`ANTHROPIC_MAX_RETRIES`); after that the
  failure surfaces as `ProviderError`, so the role's fallback model, when it
  has one, can take over instead of the call waiting out a long backoff.
- `cost_usd()` prices usage from a static per-model table (`PRICING`;
  approximate: it drives the `MAX_USD` cap and the cost reported in the PR
  footer, the issue comments and the `runs` table). An unlisted model is priced
  at $5 / $25 per million input / output tokens.

**Google Gemini (implemented — `agent/providers/gemini_provider.py`).**
- SDK: `google-genai` (`from google import genai`), **manual** function calling
  (automatic function calling disabled so the loop keeps control).
- `client.models.generate_content(model, contents, config)` where `config =
  types.GenerateContentConfig(system_instruction=…, tools=[types.Tool(
  function_declarations=[…])], max_output_tokens=…, thinking_config=…,
  automatic_function_calling=AutomaticFunctionCallingConfig(disable=True))`.
- Thinking: a reasoning model's thinking counts against `max_output_tokens`.
  Left to its default, `gemini-3.1-pro-preview` spent about 1,960 of the
  Planner's 2,048 tokens thinking and stopped at the limit mid-JSON, so the
  role fell back to another model on every run; with a limit of 8,192 it
  thought for 7,754. The adapter sends `ThinkingConfig(thinking_budget=
  GEMINI_THINKING_BUDGET)` (default 2,048) and sets `max_output_tokens` to the
  caller's `max_tokens` plus the budget plus 25%, since the budget is a target
  the model can overshoot. `max_tokens` so stays room for the answer. Models
  that do not think (`gemini-1.*`, `gemini-2.0*`) get neither, and
  `GEMINI_THINKING_BUDGET=0` turns both off. A response that still stops at
  the limit is logged with its thinking and answer token counts, and the
  Planner then goes straight to its fallback model instead of nudging for
  JSON with the same limit.
- Our `{name, description, input_schema}` tools → `types.FunctionDeclaration(
  parameters_json_schema=…)` (falls back to `parameters=` on older SDKs).
- `messages` is a `list[types.Content]` with roles `user` | `model`; tool
  results go back as one `Content(role="user",
  parts=[Part.from_function_response(name=…, response={"output": …})])`, with
  `{"error": …}` for a failed call. The adapter does not use the SDK's
  optional call `id`: it assigns its own (`<name>-<i>`) and sends results back
  by function name only.
- Response → `response.function_calls`,
  `response.usage_metadata.{prompt,candidates,thoughts}_token_count`; usage's
  output tokens are the answer's plus the thinking's, which Gemini bills at the
  output rate, so costs and the `MAX_USD` and token caps include thinking. The text is
  joined from the first candidate's parts, **skipping `thought` parts**:
  otherwise a reasoning model's chain of thought lands in the text and breaks
  the JSON the Planner and Reviewer parse. Stop reasons: tool calls →
  `tool_use`; `MAX_TOKENS` → `max_tokens`; `SAFETY`, `RECITATION`,
  `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII` or no candidate → `refusal`;
  anything else → `end_turn`. Exact counts: `client.models.count_tokens`.
- Retries: HTTP 429/500/502/503 get one retry after 2 s
  (`GEMINI_MAX_RETRIES`, `GEMINI_RETRY_BASE_DELAY`), then `ProviderError`.
- `cost_usd()` uses a static `PRICING` table. A model missing from it is priced
  at the pro rate, with a one-time warning, so keep an entry for every model
  you configure.
- Credentials: `GEMINI_API_KEY` / `GOOGLE_API_KEY`. Default model
  `gemini-3.5-flash` (override with `LLM_MODEL` or a role's `<ROLE>_MODEL`;
  verify the id is current for your account — Gemini model names churn).

> The retrieval layer (`agent/retrieval.py`) is already provider-neutral: it
> embeds with a local sentence-transformer (the model is set by `EMBED_MODEL`,
> default `all-MiniLM-L6-v2`; see [retrieval.md](retrieval.md#embedding-model))
> and estimates tokens locally, so it works unchanged under either provider.

## Consequences

- **+** Swap providers through configuration (`LLM_PROVIDER` plus a matching
  `LLM_MODEL`); the loop and tools are untouched.
- **+** Easy A/B of Claude vs Gemini on the same issue set (feeds `eval/`).
- **−** A canonical tool/message shape must be maintained, plus one adapter per
  provider. Worth it for vendor independence.

## Open items

- **Resolved — Gemini function-calling shape.** The adapter is built; the
  shapes are under Provider notes above.
- **Open — default model ids.** The built-in ids in `DEFAULT_MODELS` are marked
  in the code as pending validation against each provider's current model
  list.
- **Resolved — estimated vs exact tokens in the budget.** `Budget.record()`
  accrues the `usage` each response reports, so the caps use the provider's own
  counts. `count_tokens()` exists on both adapters, but nothing calls it.
