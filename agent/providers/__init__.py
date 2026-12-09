"""
agent/providers
Pluggable LLM providers, and the per-role configuration that selects them.

Every agent in the pipeline (Planner, Coder, Reviewer) can be pointed at its own
provider and model, so a strong model can plan and review while a cheap one does
the mechanical coding turns — which is where most tokens go.

Configuration, per role:

    PLANNER_PROVIDER  / PLANNER_MODEL
    CODER_PROVIDER    / CODER_MODEL
    REVIEWER_PROVIDER / REVIEWER_MODEL

Resolution for each of the six values (see `resolve_role`):

    1. the role-specific variable, if set
    2. the global LLM_PROVIDER / LLM_MODEL, if set
    3. a hardcoded default that is never empty

Rule 3 is the important one: resolution always terminates at a real provider and
a real model, so a half-filled .env can never produce an empty model name.

One subtlety that used to be a live bug: a MODEL NAME IS PROVIDER-SPECIFIC. If
the global config is Gemini and you override just PLANNER_PROVIDER=anthropic,
the Planner must NOT inherit the global Gemini LLM_MODEL — that would send
"gemini-3.5-flash-lite" to the Anthropic API. So step 2 applies to the model
only when the resolved provider matches the global provider; otherwise
resolution falls through to that provider's own default.

The global pair can disagree too: switch LLM_PROVIDER and leave LLM_MODEL
naming the old vendor's model. So a global model id — LLM_MODEL, and
LLM_FALLBACK_MODEL in `get_fallback_for_role` — is also dropped, with a
warning, when it recognisably names ANOTHER provider's model; that provider's
own default is used instead (`_global_model`). An id that matches no known
prefix is passed through, and an explicit <ROLE>_MODEL is taken as written.

See docs/llm-provider-abstraction.md.
"""

from __future__ import annotations

import logging
import os

from .base import (
    LLMProvider,
    LLMResponse,
    ProviderError,
    ToolCall,
    ToolSpec,
    Usage,
)

log = logging.getLogger("agent.providers")

__all__ = [
    "get_provider",
    "get_provider_for_role",
    "resolve_role",
    "DEFAULT_PROVIDER",
    "DEFAULT_MODELS",
    "ROLES",
    "LLMProvider",
    "LLMResponse",
    "ProviderError",
    "ToolCall",
    "ToolSpec",
    "Usage",
]


# ── defaults — the floor that resolution can never fall below ────────────────

DEFAULT_PROVIDER = "anthropic"

# One default model per provider. These MUST be non-empty: they are the last
# resort when nothing is configured.
#
# NOTE: these ids predate several provider releases and are pending validation
# against each provider's live model catalogue. Update them here — this dict is
# the single source of truth for "what model do we use when nobody said" — not
# in the adapters.
DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-opus-4-8",
    "gemini": "gemini-3.5-flash",
}

# A stable, high-availability model per provider, used when the configured one
# fails. It must be a NON-PREVIEW model: preview models are capacity-limited
# (503 "experiencing high demand") and change behaviour without notice, which is
# exactly what a fallback must not do.
#
# Override with LLM_FALLBACK_MODEL when the configured provider needs something
# different. It is one id for every role, so a role on a provider it does not
# belong to keeps this table's entry (see `_global_model`). A fallback is only
# attempted when it differs from the model that just failed — otherwise it
# would just repeat the same call.
FALLBACK_MODELS: dict[str, str] = {
    "anthropic": "claude-opus-4-8",
    # An OLDER generation on purpose. The point of a fallback is spare capacity,
    # not quality: current-generation models are the contended ones, and
    # `gemini-3.5-flash` — the obvious choice, and a common Coder setting — was
    # itself returning 503 during the outage this was written for. Falling back
    # to the model that is already failing is not a fallback.
    "gemini": "gemini-2.5-flash",
}

ROLES = ("planner", "coder", "reviewer")


def _env(name: str) -> str:
    """Read an env var, treating whitespace-only as unset."""
    return (os.getenv(name) or "").strip()


def _known(provider: str) -> str:
    """Normalize and validate a provider name, or raise."""
    provider = provider.strip().lower()
    if provider not in DEFAULT_MODELS:
        raise ProviderError(
            f"Unknown LLM provider {provider!r}. "
            f"Supported: {', '.join(sorted(DEFAULT_MODELS))}."
        )
    return provider


# Model-id prefixes that identify each provider's models. They only catch a
# global model id about to reach the wrong provider (`_global_model`); they do
# not validate ids. One that matches no entry — a new or custom model — passes
# through, and the provider's API decides. "models/" is the resource-name form
# Gemini also accepts ("models/gemini-2.5-flash").
_MODEL_PREFIXES: dict[str, tuple[str, ...]] = {
    "anthropic": ("claude-",),
    "gemini": ("gemini-", "gemma-", "models/"),
}


def _model_owner(model: str) -> str | None:
    """The provider `model` recognisably belongs to, or None if it is unknown."""
    model = model.strip().lower()
    for provider, prefixes in _MODEL_PREFIXES.items():
        if model.startswith(prefixes):
            return provider
    return None


def _global_model(var: str, provider: str, default: str) -> str:
    """The model id in global variable `var`, for use with `provider`.

    Returns `default` when `var` is unset, or when it names ANOTHER provider's
    model. LLM_MODEL and LLM_FALLBACK_MODEL are single ids shared by every
    role, so they go stale: switch LLM_PROVIDER and LLM_MODEL still names the
    old vendor's model. Sending it would only earn a rejection and a switch to
    a fallback model nobody chose. The outcome mirrors the per-role guard in
    `resolve_role` (that provider's own default), but logged as a warning:
    there the global id was never meant for the role, while here an id meant
    for it is dropped. That id need not be the operator's own: a deployment
    that fills in a default for an empty variable can supply it.
    """
    model = _env(var)
    owner = _model_owner(model)
    if owner and owner != provider:
        log.warning(
            "%s=%r is a model for %s, but the provider is %s: ignoring it "
            "and using %r instead",
            var, model, owner, provider, default,
        )
        return default
    return model or default


def resolve_role(role: str) -> tuple[str, str]:
    """Resolve (provider, model) for one agent role.

    Parameters
    ----------
    role : str
        One of ROLES — 'planner', 'coder', 'reviewer'.

    Returns
    -------
    tuple[str, str]
        A validated provider name and a non-empty model id. Never returns an
        empty string for either, nor an inherited LLM_MODEL that names another
        provider's model (see `_global_model`).

    Raises
    ------
    ProviderError
        If a configured provider name is not supported. A typo fails loudly
        here rather than silently falling back to a default the user did not
        ask for.
    """
    role = role.strip().lower()
    if role not in ROLES:
        raise ProviderError(f"Unknown agent role {role!r}. Expected one of {ROLES}.")
    prefix = role.upper()

    # The provider actually in effect globally, with the hardcoded floor applied.
    global_provider = _known(_env("LLM_PROVIDER") or DEFAULT_PROVIDER)

    role_provider = _env(f"{prefix}_PROVIDER")
    provider = _known(role_provider) if role_provider else global_provider

    model = _env(f"{prefix}_MODEL")
    if not model and provider == global_provider:
        # Same provider, so the global model id is meant for this role, unless
        # it names another provider's model; then this one's default applies.
        model = _global_model("LLM_MODEL", provider, DEFAULT_MODELS[provider])
    if not model:
        model = DEFAULT_MODELS[provider]
        if role_provider:
            log.debug(
                "%s: %s_PROVIDER=%s with no %s_MODEL — using that provider's "
                "default %r rather than the global LLM_MODEL, which belongs to %s",
                role, prefix, provider, prefix, model, global_provider,
            )

    return provider, model


def get_fallback_for_role(role: str) -> LLMProvider | None:
    """A provider on the fallback model for `role`, or None if there isn't one.

    Returns None when the role is already configured to use the fallback model —
    retrying the identical call would just fail the same way.

    This exists because a configured model can be *reachable but unusable*: a
    preview model returning 503 under load, or one whose output the caller
    cannot parse. Both leave the pipeline running with no plan rather than
    failing outright, which is worse than switching to a duller model that
    works.
    """
    try:
        provider, model = resolve_role(role)
    except ProviderError:
        return None

    # LLM_FALLBACK_MODEL serves every role; one on another provider keeps its
    # own FALLBACK_MODELS entry instead of being sent a foreign id.
    fallback = _global_model("LLM_FALLBACK_MODEL", provider,
                             FALLBACK_MODELS.get(provider, ""))
    if not fallback or fallback == model:
        return None

    log.warning("%s: falling back from %r to %r", role, model, fallback)
    try:
        return get_provider(name=provider, model=fallback)
    except ProviderError as e:
        log.error("%s: fallback provider could not be built: %s", role, e)
        return None


def get_provider_for_role(role: str, **kwargs) -> LLMProvider:
    """Build the configured provider for one agent role.

    Explicit kwargs win over resolution, so callers and tests can still force a
    specific model.
    """
    provider, model = resolve_role(role)
    kwargs.setdefault("model", model)
    log.info("%s agent -> provider=%s model=%s", role, provider, kwargs["model"])
    return get_provider(name=provider, **kwargs)


def get_provider(name: str | None = None, **kwargs) -> LLMProvider:
    """Return a configured provider.

    `name` defaults to $LLM_PROVIDER, then DEFAULT_PROVIDER. When no `model` is
    supplied, one is resolved the same way `resolve_role` does — inheriting
    $LLM_MODEL only when it belongs to the provider being built (configured for
    it, and not another provider's model id), otherwise falling back to that
    provider's own default. This keeps direct callers (`agent.loop`'s CLI,
    self-tests) safe from the cross-provider model mix-ups described in the
    module docstring.
    """
    global_provider = _known(_env("LLM_PROVIDER") or DEFAULT_PROVIDER)
    provider = _known(name) if name else global_provider

    if not kwargs.get("model"):
        default = DEFAULT_MODELS[provider]
        kwargs["model"] = (_global_model("LLM_MODEL", provider, default)
                           if provider == global_provider else default)

    if provider == "anthropic":
        from .anthropic_provider import AnthropicProvider
        return AnthropicProvider(**kwargs)
    if provider == "gemini":
        from .gemini_provider import GeminiProvider
        return GeminiProvider(**kwargs)

    # Unreachable: _known() already validated the name.
    raise ProviderError(f"Unsupported provider {provider!r}")
