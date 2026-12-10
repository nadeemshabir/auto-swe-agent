"""
tests/test_gemini_thinking.py
Gemini's thinking gets its own budget, and is counted as output.

A reasoning model's thinking counts against max_output_tokens. With its
default thinking, gemini-3.1-pro-preview spent about 1,960 of the Planner's
2,048 tokens thinking and stopped at the limit mid-JSON, so the Planner and
the Reviewer fell back to another model on every run. The adapter now caps the
thinking (thinking_budget) and adds that cap, plus a margin, on top of the
caller's max_tokens; it counts the thinking tokens, which Gemini bills at the
output rate, in the usage; and a reply still cut off is logged with its
thinking/answer split. The Planner no longer nudges for JSON after a reply cut
off at the limit, since the same call with the same limit is cut off again.

No network: the SDK client is replaced by a fake that records the request.
"""

from __future__ import annotations

import logging
import socket
from types import SimpleNamespace

import pytest

import agent.providers.gemini_provider as gemini_mod
from agent.planner import run_planner
from agent.providers.base import LLMResponse, Usage

GOOD_PLAN = ('{"understanding": "u", "root_cause_hypothesis": "r", '
             '"files_to_touch": ["a.py"], "plan_steps": ["edit a.py"], '
             '"test_strategy": "t", "risk_notes": "n"}')


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini-THINKING-0001")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    def refuse(*args, **kwargs):
        raise OSError("network access is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


class _FakeModels:
    """Stands in for client.models: records each request, plays one reply."""

    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def generate_content(self, *, model, contents, config):
        self.requests.append(SimpleNamespace(model=model, contents=contents, config=config))
        return self.reply


def _reply(text="ok", *, finish="STOP", prompt=100, answer=10, thoughts=None):
    part = SimpleNamespace(text=text, thought=False)
    candidate = SimpleNamespace(content=SimpleNamespace(parts=[part]),
                                finish_reason=SimpleNamespace(name=finish))
    meta = SimpleNamespace(prompt_token_count=prompt, candidates_token_count=answer,
                           thoughts_token_count=thoughts)
    return SimpleNamespace(candidates=[candidate], function_calls=None, usage_metadata=meta)


def _adapter(model, reply):
    provider = gemini_mod.GeminiProvider(model=model)
    provider.client = SimpleNamespace(models=_FakeModels(reply))
    return provider


def _call(provider, max_tokens):
    resp = provider.complete(system="s", messages=[provider.user_message("hi")],
                             tools=[], max_tokens=max_tokens)
    return resp, provider.client.models.requests[-1].config


@pytest.mark.parametrize("model", ["gemini-3.1-pro-preview", "gemini-3.5-flash",
                                   "gemini-2.5-flash"])
def test_a_thinking_model_gets_its_budget_on_top_of_max_tokens(model, offline, monkeypatch):
    monkeypatch.setattr(gemini_mod, "GEMINI_THINKING_BUDGET", 2048)
    _, config = _call(_adapter(model, _reply()), max_tokens=2048)
    assert config.thinking_config.thinking_budget == 2048
    # answer room + thinking budget + 25% margin for overshoot
    assert config.max_output_tokens == 2048 + 2048 + 512


@pytest.mark.parametrize("model", ["gemini-2.0-flash", "gemini-1.5-pro"])
def test_a_model_that_does_not_think_gets_no_thinking_config(model, offline, monkeypatch):
    monkeypatch.setattr(gemini_mod, "GEMINI_THINKING_BUDGET", 2048)
    _, config = _call(_adapter(model, _reply()), max_tokens=1024)
    assert config.thinking_config is None
    assert config.max_output_tokens == 1024


def test_a_budget_of_zero_sends_none_and_adds_nothing(offline, monkeypatch):
    monkeypatch.setattr(gemini_mod, "GEMINI_THINKING_BUDGET", 0)
    _, config = _call(_adapter("gemini-3.1-pro-preview", _reply()), max_tokens=1024)
    assert config.thinking_config is None
    assert config.max_output_tokens == 1024


def test_thinking_tokens_are_counted_and_costed_as_output(offline):
    provider = _adapter("gemini-3.1-pro-preview",
                        _reply(prompt=2844, answer=422, thoughts=1327))
    resp, _ = _call(provider, max_tokens=2048)
    assert resp.usage == Usage(input_tokens=2844, output_tokens=422 + 1327)
    p_in, p_out = gemini_mod.PRICING["gemini-3.1-pro-preview"]
    assert provider.cost_usd(resp.usage) == pytest.approx(
        2844 / 1e6 * p_in + (422 + 1327) / 1e6 * p_out)


def test_a_reply_without_thinking_counts_only_the_answer(offline):
    resp, _ = _call(_adapter("gemini-2.5-flash", _reply(answer=339, thoughts=None)), 2048)
    assert resp.usage.output_tokens == 339


def test_a_reply_cut_off_at_the_limit_is_logged_with_its_split(offline, monkeypatch, caplog):
    monkeypatch.setattr(gemini_mod, "GEMINI_THINKING_BUDGET", 2048)
    provider = _adapter("gemini-3.1-pro-preview",
                        _reply('{"understanding": "cut', finish="MAX_TOKENS",
                               answer=80, thoughts=4500))
    with caplog.at_level(logging.WARNING, logger="agent.providers.gemini"):
        resp, _ = _call(provider, max_tokens=2048)
    assert resp.stop_reason == "max_tokens"
    assert "output limit of 4608 tokens (4500 thinking, 80 answer, thinking budget 2048)" in caplog.text


# ── the Planner after a cut-off reply ────────────────────────────────────────

class _Scripted:
    """A provider that plays one reply per call, with a stop reason."""
    name = "scripted"

    def __init__(self, model, replies):
        self.model, self.replies, self.calls = model, list(replies), 0

    def complete(self, **kw):
        text, stop = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return LLMResponse(text=text, tool_calls=[], stop_reason=stop,
                           usage=Usage(100, 10), raw=None)

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, r):
        return {"role": "assistant", "content": r.text}

    def cost_usd(self, usage):
        return 0.0


def test_the_planner_does_not_nudge_after_a_reply_cut_off_at_the_limit():
    primary = _Scripted("pro", [('{"understanding": "the issue asks', "max_tokens"),
                                (GOOD_PLAN, "end_turn")])
    backup = _Scripted("flash", [(GOOD_PLAN, "end_turn")])
    plan, _ = run_planner("Fix it.", ".", provider=primary, fallback_provider=backup,
                          skip_retrieval=True)
    assert primary.calls == 1          # no nudge with the same limit
    assert backup.calls == 1
    assert plan.plan_steps == ["edit a.py"]


def test_the_planner_still_nudges_after_an_unparseable_reply_that_finished():
    primary = _Scripted("pro", [("Here is my plan: edit a.py", "end_turn"),
                                (GOOD_PLAN, "end_turn")])
    backup = _Scripted("flash", [(GOOD_PLAN, "end_turn")])
    plan, _ = run_planner("Fix it.", ".", provider=primary, fallback_provider=backup,
                          skip_retrieval=True)
    assert primary.calls == 2
    assert backup.calls == 0
    assert plan.plan_steps == ["edit a.py"]
