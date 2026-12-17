"""
tests/test_read_file_window.py
read_file shows every part of a long file, and a budget stop says why.

Every tool result is clipped to MAX_TOOL_RESULT_CHARS before it reaches the
model. read_file used to return a whole file and let that clip cut it, so the
lines past the first ~16,000 chars could never be read: a Coder hunting a
class near the end of a long file re-read the file's head until the token
budget ran out, and the issue comment then said "Reason: unknown".

The contract pinned here:
  * a file that fits comes back byte for byte, with no note;
  * a longer one comes back cut on a line boundary, under the dispatch clip,
    with a note naming the lines shown and the start_line for the next part;
  * following those notes reaches every line of the file, exactly once;
  * start_line / end_line select a range; bad values are a tool error;
  * a budget stop with no model text carries a reason naming the cap.
"""

from __future__ import annotations

import re

import pytest

from agent.loop import (MAX_TOOL_RESULT_CHARS, Budget, ReActAgent, ToolError,
                        default_tools)
from agent.providers import ToolCall, Usage


def _read(ws, **args):
    _, handler = default_tools(ws)["read_file"]
    return handler(args)


def _long_file(ws, n=900):
    lines = [f"line {i:04d} " + "x" * 40 + "\n" for i in range(1, n + 1)]
    (ws / "big.py").write_text("".join(lines))
    return lines


def test_short_file_is_returned_unchanged(tmp_path):
    body = "a = 1\nb = 2\n"
    (tmp_path / "s.py").write_text(body)
    assert _read(tmp_path, path="s.py") == body


def test_long_file_first_part_names_next_start_line(tmp_path):
    lines = _long_file(tmp_path)
    out = _read(tmp_path, path="big.py")
    assert len(out) <= MAX_TOOL_RESULT_CHARS
    m = re.search(r"showing lines 1-(\d+) of 900 in big.py; call read_file "
                  r"with start_line=(\d+)", out)
    assert m, out[-200:]
    last, nxt = int(m.group(1)), int(m.group(2))
    assert nxt == last + 1
    assert out.startswith("".join(lines[:last]))


def test_following_the_notes_reaches_every_line_once(tmp_path):
    lines = _long_file(tmp_path)
    seen, start = [], 1
    for _ in range(50):
        out = _read(tmp_path, path="big.py", start_line=start)
        body, note = out.rsplit("... [showing lines ", 1)
        seen.extend(body.splitlines(keepends=True))
        m = re.search(r"start_line=(\d+)", note)
        if not m:
            break
        start = int(m.group(1))
    assert seen == lines


def test_range_near_the_end_is_reachable(tmp_path):
    lines = _long_file(tmp_path)
    out = _read(tmp_path, path="big.py", start_line=800, end_line=810)
    assert out.startswith("".join(lines[799:810]))
    assert "showing lines 800-810 of 900" in out
    assert "start_line=" not in out   # the asked range was shown in full


def test_range_of_a_short_file_is_noted(tmp_path):
    (tmp_path / "s.py").write_text("a\nb\nc\n")
    out = _read(tmp_path, path="s.py", start_line=2, end_line=2)
    assert out.startswith("b\n")
    assert "showing lines 2-2 of 3" in out


@pytest.mark.parametrize("args, msg", [
    ({"start_line": 99}, "past the end"),
    ({"start_line": 3, "end_line": 2}, "before start_line"),
    ({"start_line": "abc"}, "whole number"),
])
def test_bad_ranges_are_tool_errors(tmp_path, args, msg):
    (tmp_path / "s.py").write_text("a\nb\nc\n")
    with pytest.raises(ToolError, match=msg):
        _read(tmp_path, path="s.py", **args)


def test_one_huge_line_still_makes_progress(tmp_path):
    (tmp_path / "min.js").write_text("y" * 50_000 + "\nsecond\n")
    out = _read(tmp_path, path="min.js")
    assert len(out) <= MAX_TOOL_RESULT_CHARS + 100
    assert "start_line=2" in out


# ── budget stop reason ──────────────────────────────────────────────────────

class _Resp:
    def __init__(self):
        self.text = ""
        self.tool_calls = [ToolCall("t1", "list_dir", {"path": "."})]
        self.stop_reason = "tool_use"
        self.usage = Usage(100, 50)
        self.raw = None


class _Prov:
    name, model = "scripted", "m"

    def complete(self, **kw):
        return _Resp()

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, r):
        return {"role": "assistant", "content": ""}

    def tool_result_message(self, results):
        return {"role": "user", "content": "r"}

    def cost_usd(self, usage):
        return 0.0


@pytest.mark.parametrize("caps, status, words", [
    ({"max_total_tokens": 300}, "token_budget", "MAX_TOTAL_TOKENS"),
    ({"max_steps": 2}, "max_steps", "MAX_STEPS"),
])
def test_budget_stop_says_which_cap(tmp_path, caps, status, words):
    budget = Budget(**{"max_steps": 1_000, "max_total_tokens": 10**9,
                       "max_usd": 1_000.0, **caps})
    agent = ReActAgent(workspace=tmp_path, provider=_Prov(), budget=budget,
                       auto_index=False, retrieval=False)
    result = agent.run("do it")
    assert result.status == status
    assert words in result.final_text
