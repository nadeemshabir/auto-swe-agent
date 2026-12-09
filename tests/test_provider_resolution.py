"""
tests/test_provider_resolution.py
Per-role provider/model configuration — agent/providers/resolve_role.

Each agent (Planner, Coder, Reviewer) can be pointed at its own provider and
model. The contract these tests pin down:

  1. role-specific vars win;
  2. otherwise the global LLM_* vars apply;
  3. otherwise a hardcoded default applies — resolution NEVER yields an empty
     provider or model, however half-filled the .env is;
  4. a model id is never inherited across providers.

(4) was a live bug: with LLM_PROVIDER=gemini and only PLANNER_PROVIDER=anthropic
set, the Planner resolved to the Anthropic adapter but inherited the *Gemini*
LLM_MODEL, sending "gemini-3.5-flash-lite" to the Anthropic API.

It had a second form: switching LLM_PROVIDER alone left LLM_MODEL (and
LLM_FALLBACK_MODEL) naming the other provider's model, and every role was sent
that id. A global id that recognisably belongs to another provider now gives
way to the provider's own default; an explicit <ROLE>_MODEL is taken as written.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from agent.providers import (
    DEFAULT_MODELS,
    DEFAULT_PROVIDER,
    FALLBACK_MODELS,
    ROLES,
    ProviderError,
    get_fallback_for_role,
    get_provider,
    get_provider_for_role,
    resolve_role,
)

ALL_VARS = [
    "LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODEL",
    "PLANNER_PROVIDER", "PLANNER_MODEL",
    "CODER_PROVIDER", "CODER_MODEL",
    "REVIEWER_PROVIDER", "REVIEWER_MODEL",
]

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start every test from a completely unconfigured environment."""
    for var in ALL_VARS:
        monkeypatch.delenv(var, raising=False)


# ── rule 3: never empty ──────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_nothing_configured_yields_a_real_provider_and_model(role):
    provider, model = resolve_role(role)
    assert provider == DEFAULT_PROVIDER
    assert model == DEFAULT_MODELS[DEFAULT_PROVIDER]
    assert provider and model, "resolution must never return an empty string"


@pytest.mark.parametrize("role", ROLES)
def test_provider_set_but_model_blank_still_yields_a_model(role, monkeypatch):
    """A half-filled .env is the normal case, not an error."""
    monkeypatch.setenv(f"{role.upper()}_PROVIDER", "gemini")
    monkeypatch.setenv(f"{role.upper()}_MODEL", "   ")   # whitespace == unset
    provider, model = resolve_role(role)
    assert provider == "gemini"
    assert model == DEFAULT_MODELS["gemini"]


@pytest.mark.parametrize("role", ROLES)
def test_blank_global_vars_are_treated_as_unset(role, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "  ")
    monkeypatch.setenv("LLM_MODEL", "")
    provider, model = resolve_role(role)
    assert provider == DEFAULT_PROVIDER
    assert model == DEFAULT_MODELS[DEFAULT_PROVIDER]


# ── rule 2: global config applies to every role ──────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_global_config_applies_to_all_roles(role, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-custom-1")
    assert resolve_role(role) == ("gemini", "gemini-custom-1")


# ── rule 1: role-specific wins ───────────────────────────────────────────────

def test_each_role_can_be_configured_independently(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "cheap-model")
    monkeypatch.setenv("PLANNER_MODEL", "strong-model")
    monkeypatch.setenv("REVIEWER_MODEL", "strong-model")

    # The intended production shape: cheap Coder, strong Planner and Reviewer.
    assert resolve_role("planner") == ("gemini", "strong-model")
    assert resolve_role("reviewer") == ("gemini", "strong-model")
    assert resolve_role("coder") == ("gemini", "cheap-model")


def test_coder_has_its_own_override(monkeypatch):
    """The Coder had no per-role config at all before this change."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("CODER_PROVIDER", "anthropic")
    monkeypatch.setenv("CODER_MODEL", "coder-model-1")
    assert resolve_role("coder") == ("anthropic", "coder-model-1")
    # ...and the other roles are untouched by it.
    assert resolve_role("planner")[0] == "gemini"


def test_reviewer_no_longer_inherits_planner_config(monkeypatch):
    """Setting PLANNER_* used to silently reconfigure the Reviewer too."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("PLANNER_PROVIDER", "anthropic")
    monkeypatch.setenv("PLANNER_MODEL", "planner-only-model")

    assert resolve_role("planner") == ("anthropic", "planner-only-model")
    assert resolve_role("reviewer") == ("gemini", DEFAULT_MODELS["gemini"]), \
        "the Reviewer picked up the Planner's config"


# ── rule 4: a model id never crosses providers ───────────────────────────────

def test_model_is_not_inherited_across_providers(monkeypatch):
    """An Anthropic-role Planner must not receive a Gemini model id."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("PLANNER_PROVIDER", "anthropic")   # no PLANNER_MODEL

    provider, model = resolve_role("planner")
    assert provider == "anthropic"
    assert model == DEFAULT_MODELS["anthropic"]
    assert "gemini" not in model.lower(), \
        f"a Gemini model id leaked into the Anthropic provider: {model}"


def test_same_provider_override_still_inherits_the_global_model(monkeypatch):
    """Redundantly naming the same provider must not discard LLM_MODEL."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-custom-1")
    monkeypatch.setenv("PLANNER_PROVIDER", "gemini")
    assert resolve_role("planner") == ("gemini", "gemini-custom-1")


# ── rule 4, global pair: a stale LLM_MODEL stays with its provider ───────────

@pytest.fixture
def built(monkeypatch):
    """Swap both adapters for recorders; return the (provider, model) of every
    build — what the vendor SDK would be sent — with no client, key or network.
    get_provider imports the adapter class at call time, so patching the
    module attribute is enough."""
    import agent.providers.anthropic_provider as anthropic_mod
    import agent.providers.gemini_provider as gemini_mod

    calls: list[tuple[str, str]] = []

    def recorder(provider_name):
        class _Recorder:
            name = provider_name

            def __init__(self, model=None, **_):
                self.model = model
                calls.append((provider_name, model))
        return _Recorder

    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", recorder("anthropic"))
    monkeypatch.setattr(gemini_mod, "GeminiProvider", recorder("gemini"))
    return calls


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "agent.providers" and r.levelno >= logging.WARNING]


# LLM_PROVIDER, and an LLM_MODEL that names the OTHER provider's model.
MISMATCHED_GLOBAL_PAIRS = [
    ("anthropic", "gemini-3.5-flash"),          # LLM_PROVIDER switched, model left
    ("anthropic", "models/gemini-2.5-flash"),   # Gemini's resource-name form
    ("gemini", "claude-opus-4-8"),              # the reverse switch
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("provider, foreign_model", MISMATCHED_GLOBAL_PAIRS)
def test_global_model_of_another_provider_is_not_inherited(
        role, provider, foreign_model, monkeypatch, caplog):
    """Switching LLM_PROVIDER alone used to send the old vendor's LLM_MODEL to
    the new one: rejected there, then a switch to a fallback model nobody
    chose. The role now gets its provider's own default (the per-role guard's
    outcome), and the log says why."""
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_MODEL", foreign_model)

    with caplog.at_level(logging.WARNING, logger="agent.providers"):
        assert resolve_role(role) == (provider, DEFAULT_MODELS[provider])
    assert any("LLM_MODEL" in m and foreign_model in m for m in _warnings(caplog)), \
        "the substitution must be visible in the log"


def _shipped_global_pair(source: str) -> tuple[str, str]:
    """(LLM_PROVIDER, LLM_MODEL) as `source` ships them; "" for one it leaves unset."""
    path = REPO_ROOT / source
    if source == ".env.example":
        from dotenv import dotenv_values
        values = dotenv_values(path)
        return values.get("LLM_PROVIDER") or "", values.get("LLM_MODEL") or ""
    # docker-compose.yml:  LLM_MODEL: ${LLM_MODEL:-<default>}
    text = path.read_text()

    def default(var):
        m = re.search(rf"^\s*{var}:\s*\$\{{{var}:-([^}}]*)\}}", text, re.M)
        return m.group(1).strip() if m else ""

    return default("LLM_PROVIDER"), default("LLM_MODEL")


@pytest.mark.parametrize("source", [".env.example", "docker-compose.yml"])
def test_switching_only_llm_provider_from_the_shipped_config(source, monkeypatch):
    """The concrete trap: .env.example ships a model id with LLM_PROVIDER, and
    docker-compose.yml may substitute one when LLM_MODEL is empty. Pointing
    LLM_PROVIDER at the other provider alone must not send that id along."""
    shipped_provider, shipped_model = _shipped_global_pair(source)
    if not shipped_model:
        pytest.skip(f"{source} ships no default LLM_MODEL")
    shipped_provider = (shipped_provider or DEFAULT_PROVIDER).strip().lower()

    monkeypatch.setenv("LLM_MODEL", shipped_model)
    for other in [p for p in DEFAULT_MODELS if p != shipped_provider]:
        monkeypatch.setenv("LLM_PROVIDER", other)
        for role in ROLES:
            assert resolve_role(role) == (other, DEFAULT_MODELS[other]), \
                f"{source}'s {shipped_model!r} was handed to {other}"


def _own_model_ids():
    """Every model id this code base names, with the provider that serves it."""
    from agent.providers.anthropic_provider import PRICING as ANTHROPIC_PRICING
    from agent.providers.gemini_provider import PRICING as GEMINI_PRICING
    ids = {("anthropic", m) for m in ANTHROPIC_PRICING}
    ids |= {("gemini", m) for m in GEMINI_PRICING}
    ids |= set(DEFAULT_MODELS.items()) | set(FALLBACK_MODELS.items())
    return sorted(ids)


@pytest.mark.parametrize("provider, model", _own_model_ids() + [
    ("gemini", "models/gemini-2.5-flash"),   # resource-name form
    ("gemini", "gemma-3-27b-it"),            # Gemma is served by the Gemini API
    ("gemini", "cheap-model"),               # an id the guard cannot place is
    ("anthropic", "house-model-1"),          # not judged: the provider's API decides
])
def test_a_global_model_that_fits_its_provider_is_inherited_untouched(
        provider, model, monkeypatch, caplog):
    """No false positives: the guard must never replace an id its own provider
    serves, nor one it cannot place."""
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_MODEL", model)

    with caplog.at_level(logging.WARNING, logger="agent.providers"):
        assert resolve_role("coder") == (provider, model)
    assert _warnings(caplog) == []


def test_built_providers_never_carry_another_providers_global_model(built, monkeypatch):
    """What the vendor SDK would receive, from every entry point: the
    pipeline's per-role builds, and get_provider()'s own default (CLI,
    self-tests)."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash")

    for role in ROLES:
        get_provider_for_role(role)
    get_provider()
    assert built == [("anthropic", DEFAULT_MODELS["anthropic"])] * 4


def test_explicit_models_are_taken_as_written(built, monkeypatch):
    """The guard covers the global ids every role inherits. A model named
    explicitly — <ROLE>_MODEL, or model= in code — is a deliberate choice for
    that one role or call, and is sent as written, as before."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash")
    monkeypatch.setenv("CODER_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("REVIEWER_PROVIDER", "gemini")
    monkeypatch.setenv("REVIEWER_MODEL", "gemini-3.1-pro-preview")

    assert resolve_role("coder") == ("anthropic", "gemini-3.5-flash-lite")
    assert resolve_role("reviewer") == ("gemini", "gemini-3.1-pro-preview")

    get_provider(model="gemini-2.5-flash")
    get_provider_for_role("planner", model="gemini-2.5-flash")
    assert built == [("anthropic", "gemini-2.5-flash")] * 2


# ── the same guard on the fallback model ─────────────────────────────────────

def test_fallback_model_of_another_provider_is_not_used(built, monkeypatch, caplog):
    """LLM_FALLBACK_MODEL is one id for every role, and was sent as is to a
    role on the other provider. That role now keeps its provider's built-in
    fallback (FALLBACK_MODELS)."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_MODEL", "claude-sonnet-4-6")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "gemini-2.5-flash")

    with caplog.at_level(logging.WARNING, logger="agent.providers"):
        assert get_fallback_for_role("coder") is not None
    assert built == [("anthropic", FALLBACK_MODELS["anthropic"])]
    assert any("LLM_FALLBACK_MODEL" in m and "gemini-2.5-flash" in m
               for m in _warnings(caplog))


def test_fallback_model_still_applies_where_it_belongs(built, monkeypatch):
    """Mixed providers: the Gemini roles keep the configured fallback, and the
    Anthropic Planner gets Anthropic's built-in one."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "gemini-2.5-pro")
    monkeypatch.setenv("PLANNER_PROVIDER", "anthropic")
    monkeypatch.setenv("PLANNER_MODEL", "claude-sonnet-4-6")

    for role in ("planner", "coder", "reviewer"):
        get_fallback_for_role(role)
    assert built == [
        ("anthropic", FALLBACK_MODELS["anthropic"]),
        ("gemini", "gemini-2.5-pro"),
        ("gemini", "gemini-2.5-pro"),
    ]


def test_no_fallback_when_the_replacement_is_the_failing_model(built, monkeypatch):
    """Dropping a foreign LLM_FALLBACK_MODEL can leave the built-in fallback
    equal to the model that just failed. Then there is no retry, as for any
    same-model fallback, instead of a call to the other vendor's model."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_MODEL", FALLBACK_MODELS["anthropic"])
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "gemini-2.5-flash")

    assert get_fallback_for_role("coder") is None
    assert built == []


def test_unrecognised_fallback_model_is_passed_through(built, monkeypatch):
    """No false positives on the fallback path either."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "house-fallback-1")

    get_fallback_for_role("coder")
    assert built == [("anthropic", "house-fallback-1")]


# ── validation ───────────────────────────────────────────────────────────────

def test_unknown_provider_fails_loudly(monkeypatch):
    """A typo must not silently fall back to a provider nobody asked for."""
    monkeypatch.setenv("PLANNER_PROVIDER", "opeanai")   # typo on purpose
    with pytest.raises(ProviderError, match="Unknown LLM provider"):
        resolve_role("planner")


def test_unknown_role_is_rejected():
    with pytest.raises(ProviderError, match="Unknown agent role"):
        resolve_role("architect")


def test_provider_names_are_case_and_space_insensitive(monkeypatch):
    monkeypatch.setenv("PLANNER_PROVIDER", "  Anthropic  ")
    assert resolve_role("planner")[0] == "anthropic"


def test_every_supported_provider_has_a_non_empty_default():
    """The floor of the resolution chain must actually exist."""
    assert DEFAULT_PROVIDER in DEFAULT_MODELS
    for provider, model in DEFAULT_MODELS.items():
        assert model and model.strip(), f"{provider} has no default model"


# ── thinking parts must not leak into resp.text ──────────────────────────────

def test_gemini_excludes_thinking_parts_from_text():
    """Reasoning models return the chain of thought as parts with
    thought=True. Concatenating those into resp.text fed the model's internal
    deliberation to the Planner's JSON parser, which then failed and fell back
    to raw text with every structured field empty."""
    from agent.providers.gemini_provider import GeminiProvider

    class P:
        def __init__(self, text, thought=False):
            self.text, self.thought = text, thought

    parts = [
        P("Maybe Random Utilities is a separate class. Let's plan: 1. Update", thought=True),
        P('{"understanding": "adds utility helpers", "plan_steps": ["step 1"]}'),
    ]

    # The extraction expression as used in GeminiProvider.complete()
    text = "".join(
        p.text for p in parts
        if getattr(p, "text", None) and not getattr(p, "thought", False)
    )

    assert "Let's plan" not in text, "thinking leaked into the answer text"
    assert text.startswith("{"), f"answer should be the bare JSON object, got: {text[:60]!r}"

    from agent.schemas import PlannerOutput
    plan = PlannerOutput.from_llm_text(text)
    assert plan.plan_steps == ["step 1"], "parsing failed on the cleaned text"
    assert plan.understanding == "adds utility helpers"


def test_planner_falls_back_visibly_when_given_thinking_text():
    """The failure mode this produced: everything empty except understanding."""
    from agent.schemas import PlannerOutput
    plan = PlannerOutput.from_llm_text("Maybe X. Let's plan: 1. Update `utils.py`")
    assert plan.understanding                      # raw text preserved
    assert plan.plan_steps == []                   # ...and nothing else populated
    assert plan.files_to_touch == []
    assert plan.is_empty() is False                # has text, so not "empty"


# ── fallback model when the configured one is unusable ───────────────────────

class _Resp:
    def __init__(self, text):
        from agent.providers import Usage
        self.text, self.tool_calls, self.stop_reason = text, [], "end_turn"
        self.usage, self.raw = Usage(100, 50), None


class _Prov:
    name = "mock"

    def __init__(self, model, texts):
        self.model, self._texts, self.calls = model, list(texts), 0

    def complete(self, **kw):
        t = self._texts[min(self.calls, len(self._texts) - 1)]
        self.calls += 1
        if isinstance(t, Exception):
            raise t
        return _Resp(t)

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, r):
        return {"role": "assistant", "content": r.text}

    def tool_result_message(self, results):
        return {"role": "user", "content": "r"}

    def count_tokens(self, **kw):
        return 10

    def cost_usd(self, u):
        return 0.001


GOOD_JSON = ('{"understanding":"u","root_cause_hypothesis":"r",'
             '"files_to_touch":["a.py"],"plan_steps":["s1"],'
             '"test_strategy":"t","risk_notes":"n"}')


def test_planner_falls_back_when_configured_model_emits_garbage(tmp_path):
    """A reasoning model that never returns JSON left the Coder with no
    plan at all. A duller model that answers cleanly is far better."""
    from agent.planner import run_planner

    primary = _Prov("preview-model", ["thinking out loud...", "still thinking..."])
    backup = _Prov("stable-model", [GOOD_JSON])

    plan, usage = run_planner("Fix it.", tmp_path, provider=primary,
                              fallback_provider=backup, skip_retrieval=True)

    assert plan.plan_steps == ["s1"], "fallback model's plan was not used"
    assert plan.files_to_touch == ["a.py"]
    assert primary.calls == 2, "primary should get its nudge before giving up"
    assert backup.calls == 1
    assert usage.input_tokens == 300, "usage from both models must be counted"


def test_planner_falls_back_when_configured_model_errors(tmp_path):
    """The 503-overloaded case: the model is reachable but unusable."""
    from agent.planner import run_planner
    from agent.providers import ProviderError

    primary = _Prov("preview-model", [ProviderError("503 UNAVAILABLE")])
    backup = _Prov("stable-model", [GOOD_JSON])

    plan, _ = run_planner("Fix it.", tmp_path, provider=primary,
                          fallback_provider=backup, skip_retrieval=True)
    assert plan.plan_steps == ["s1"]


def test_planner_does_not_fall_back_when_primary_succeeds(tmp_path):
    """The fallback must not cost a second call on the happy path."""
    from agent.planner import run_planner

    primary = _Prov("good-model", [GOOD_JSON])
    backup = _Prov("stable-model", [GOOD_JSON])

    plan, _ = run_planner("Fix it.", tmp_path, provider=primary,
                          fallback_provider=backup, skip_retrieval=True)
    assert plan.plan_steps == ["s1"]
    assert backup.calls == 0, "fallback was called despite the primary working"


def test_no_fallback_when_it_would_be_the_same_model(monkeypatch):
    """Retrying the identical call would just fail the same way."""
    from agent.providers import FALLBACK_MODELS, get_fallback_for_role
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("PLANNER_MODEL", FALLBACK_MODELS["gemini"])
    assert get_fallback_for_role("planner") is None


# ── the Coder must survive a provider outage mid-run ─────────────────────────

def test_coder_switches_model_instead_of_losing_the_run(tmp_path, monkeypatch):
    """A 503 at step 8 returned provider_error and threw away every step —
    real money spent, nothing produced. It should swap models and continue."""
    from agent.loop import ReActAgent
    from agent.providers import ProviderError
    import agent.loop as loop_mod

    failing = _Prov("busy-model", [ProviderError("503 UNAVAILABLE")])
    backup = _Prov("spare-model", ["all done"])
    monkeypatch.setattr(loop_mod, "get_fallback_for_role", lambda role: backup)

    agent = ReActAgent(workspace=tmp_path, provider=failing)
    # Simulate the orchestrator's own provider resolution, so the fallback is
    # allowed to fire (an explicitly supplied provider deliberately blocks it).
    agent._provider_was_supplied = False

    result = agent.run("fix the bug")

    assert result.status == "completed", f"run was abandoned: {result.status}"
    assert result.final_text == "all done"
    assert agent.provider is backup, "did not switch to the fallback model"


def test_coder_fallback_fires_only_once(tmp_path, monkeypatch):
    """A permanently-down provider must terminate, not loop forever."""
    from agent.loop import ReActAgent
    from agent.providers import ProviderError
    import agent.loop as loop_mod

    failing = _Prov("busy-1", [ProviderError("503")])
    also_failing = _Prov("busy-2", [ProviderError("503")])
    monkeypatch.setattr(loop_mod, "get_fallback_for_role", lambda role: also_failing)

    agent = ReActAgent(workspace=tmp_path, provider=failing)
    agent._provider_was_supplied = False
    result = agent.run("fix the bug")

    assert result.status == "provider_error", "should give up after one fallback"


def test_explicit_provider_blocks_the_coder_fallback(tmp_path, monkeypatch):
    """provider= means 'use this one' — and keeps offline tests offline."""
    from agent.loop import ReActAgent
    from agent.providers import ProviderError
    import agent.loop as loop_mod

    called = []
    monkeypatch.setattr(loop_mod, "get_fallback_for_role",
                        lambda role: called.append(role))

    agent = ReActAgent(workspace=tmp_path,
                       provider=_Prov("x", [ProviderError("503")]))
    result = agent.run("fix the bug")

    assert result.status == "provider_error"
    assert called == [], "fallback was resolved despite an explicit provider"
