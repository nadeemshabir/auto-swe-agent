"""
tests/test_concern_verification.py
Tests for the reviewer-concern verification gap and multi-language chunking
(described in docs/how-it-works.md and docs/retrieval.md).

The gap being closed: the Reviewer would name an edge case ("empty input is
not handled"), the Coder would say it fixed it, the suite would pass — and the
PR printed "Concerns addressed" though nothing had checked that a test for
that edge case existed. Concerns are now split into testable and not, testable
ones demand a regression test, and the orchestrator compares the suite's test
count across the review round.

  C1  ReviewerOutput.testable_concerns parsing/validation
  C2  _count_tests — pytest summary parsing
  C3  _audit_concerns — verdict classification
  C4  feedback task makes the test requirement explicit
  C5  PR body reports honestly (no unverified "addressed" claim)
  L1  multi-language chunking: registry, extraction, dispatch, fallback
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.reviewer import build_feedback_task
from agent.schemas import PlannerOutput, ReviewerOutput
from workers.tasks import _audit_concerns, _count_tests


# ═════════════════════════════════════════════════════════════════════════════
# C1 — schema
# ═════════════════════════════════════════════════════════════════════════════

class TestTestableConcerns:
    def test_parsed_from_llm_json(self):
        r = ReviewerOutput.from_llm_text('''{
            "verdict": "request_changes",
            "concerns": ["empty list not handled", "variable naming is unclear"],
            "testable_concerns": ["empty list not handled"],
            "confidence": "high",
            "summary": "needs an edge case"
        }''')
        assert r.testable_concerns == ["empty list not handled"]
        assert len(r.concerns) == 2

    def test_unlisted_testable_concern_is_added_to_concerns(self):
        """A model may put something in testable_concerns that it forgot to
        list in concerns. It must not vanish."""
        r = ReviewerOutput.from_dict({
            "verdict": "request_changes",
            "concerns": ["naming"],
            "testable_concerns": ["negative size crashes"],
        })
        assert "negative size crashes" in r.concerns
        assert "negative size crashes" in r.testable_concerns

    def test_absent_field_defaults_empty(self):
        r = ReviewerOutput.from_dict({"verdict": "approve", "concerns": []})
        assert r.testable_concerns == []

    def test_round_trips_through_dict(self):
        r = ReviewerOutput(verdict="request_changes", concerns=["a", "b"],
                           testable_concerns=["a"])
        assert ReviewerOutput.from_dict(r.to_dict()).testable_concerns == ["a"]

    def test_garbage_testable_field_does_not_crash(self):
        r = ReviewerOutput.from_dict({"concerns": ["x"], "testable_concerns": "nope"})
        assert isinstance(r.testable_concerns, list)


# ═════════════════════════════════════════════════════════════════════════════
# C2 — test counting
# ═════════════════════════════════════════════════════════════════════════════

class TestCountTests:
    @pytest.mark.parametrize("output,expected", [
        ("5 passed in 0.12s", 5),
        ("3 passed, 1 failed in 0.3s", 4),
        ("1 failed, 2 passed, 1 skipped in 1.0s", 4),
        ("12 passed, 2 xfailed in 2s", 14),
        ("no tests ran in 0.01s", None),
        ("", None),
        ("ERROR: collection failed", None),
    ])
    def test_parsing(self, output, expected):
        assert _count_tests(output) == expected

    def test_real_pytest_output(self, tmp_path):
        """Parse the real thing, not a hand-written imitation."""
        from agent.loop import run_test_suite
        (tmp_path / "test_x.py").write_text(
            "def test_a(): assert True\n"
            "def test_b(): assert True\n"
            "def test_c(): assert False\n")
        _, out = run_test_suite(tmp_path)
        assert _count_tests(out) == 3


# ═════════════════════════════════════════════════════════════════════════════
# C3 — concern-audit verdicts
# ═════════════════════════════════════════════════════════════════════════════

class TestAuditConcerns:
    def _review(self, testable):
        return ReviewerOutput(verdict="request_changes",
                              concerns=list(testable),
                              testable_concerns=list(testable))

    def test_no_testable_concerns_is_not_applicable(self):
        r = ReviewerOutput(concerns=["naming is unclear"], testable_concerns=[])
        assert _audit_concerns(r, 5, 5)["verdict"] == "not_applicable"

    def test_tests_added_when_count_grows(self):
        a = _audit_concerns(self._review(["empty input"]), 5, 7)
        assert a["verdict"] == "tests_added"
        assert a["tests_delta"] == 2

    def test_no_tests_added_is_flagged(self):
        """The core failure this exists to catch: a testable concern, a claim
        that it was fixed, and a suite that never grew."""
        a = _audit_concerns(self._review(["empty input"]), 5, 5)
        assert a["verdict"] == "no_tests_added"
        assert a["tests_delta"] == 0

    def test_shrinking_suite_also_flagged(self):
        assert _audit_concerns(self._review(["x"]), 5, 4)["verdict"] == "no_tests_added"

    def test_unknown_counts_never_claim_failure(self):
        """A crashed/timed-out verification yields None, which must read as
        'cannot judge', never as 'no tests added'."""
        assert _audit_concerns(self._review(["x"]), None, 5)["verdict"] == "unknown"
        assert _audit_concerns(self._review(["x"]), 5, None)["verdict"] == "unknown"


# ═════════════════════════════════════════════════════════════════════════════
# C4 — the feedback task demands tests
# ═════════════════════════════════════════════════════════════════════════════

class TestFeedbackTask:
    def test_testable_concerns_marked_and_mandated(self):
        review = ReviewerOutput(
            verdict="request_changes",
            concerns=["empty list returns None", "name `x` is unclear"],
            testable_concerns=["empty list returns None"],
        )
        task = build_feedback_task("fix pagination", PlannerOutput(), review)
        assert "[TEST REQUIRED]" in task
        assert "MANDATORY" in task
        # only the testable one is marked
        numbered = [l for l in task.splitlines() if l.startswith("  ") and ". " in l]
        marked = [l for l in numbered if "[TEST REQUIRED]" in l]
        assert len(marked) == 1 and "empty list" in marked[0]
        assert len(numbered) == 2        # both concerns listed, one marked

    def test_no_mandate_when_nothing_is_testable(self):
        review = ReviewerOutput(verdict="request_changes",
                                concerns=["naming"], testable_concerns=[])
        task = build_feedback_task("fix", PlannerOutput(), review)
        assert "[TEST REQUIRED]" not in task and "MANDATORY" not in task


# ═════════════════════════════════════════════════════════════════════════════
# C5 — the PR body stops over-claiming
# ═════════════════════════════════════════════════════════════════════════════

class TestPRHonesty:
    def test_never_claims_concerns_addressed(self, pipeline):
        """The old body printed 'Concerns addressed:' with no evidence. It must
        not reappear, in any run."""
        _, cap = pipeline(reviewer_verdicts=("request_changes", "approve"))
        assert "Concerns addressed" not in cap["pr_body"]

    def test_concerns_appear_with_verification_status(self, pipeline):
        """When concerns survive to the final review they are listed, and each
        carries an explicit statement of what is known about its coverage."""
        _, cap = pipeline(reviewer_verdicts=("request_changes", "request_changes"))
        body = cap["pr_body"]
        assert "Concerns raised by the reviewer" in body
        concern_lines = [l for l in body.splitlines()
                         if l.startswith("- ") and "_" in l]
        assert concern_lines, f"no annotated concerns in body:\n{body}"
        assert "not verifiable by test" in body

    def test_missing_regression_test_is_called_out(self, pipeline):
        """The headline case: a testable concern, a Coder that changes code
        without adding a test, and a PR that says so instead of claiming the
        concern was addressed."""
        _, cap = pipeline(reviewer_verdicts=("request_changes", "request_changes"),
                          reviewer_testable=True, verify_tests=True)
        body = cap["pr_body"]
        assert "no test was added for this" in body
        assert "suite did not grow" in body
        assert "Concerns addressed" not in body


# ═════════════════════════════════════════════════════════════════════════════
# L1 — multi-language chunking
# ═════════════════════════════════════════════════════════════════════════════

from agent import languages  # noqa: E402

pytestmark_lang = pytest.mark.skipif(
    not languages.get_registry(), reason="no extra tree-sitter grammars installed")


@pytestmark_lang
class TestMultiLanguage:
    SAMPLES = {
        "a.js": (b'import x from "y";\nconst LIMIT = 5;\n'
                 b'export function paginate(items, size) { return []; }\n'
                 b'class Server { listen(p) { return p; } }\n',
                 {"paginate", "Server", "Server.listen", "LIMIT"}),
        "a.go": (b'package main\nimport "fmt"\nconst MaxRetries = 3\n'
                 b'func Paginate(items []int) []int { return nil }\n',
                 {"Paginate", "MaxRetries"}),
        "a.rs": (b'use std::fmt;\nconst LIMIT: u32 = 5;\n'
                 b'fn paginate(a: u32) -> u32 { a }\n', {"paginate", "LIMIT"}),
        "a.java": (b'import java.util.List;\n'
                   b'public class Paginator { public int size(int q) { return q; } }\n',
                   {"Paginator", "Paginator.size"}),
    }

    def test_extracts_expected_symbols(self, tmp_path):
        for fname, (src, expected) in self.SAMPLES.items():
            if Path(fname).suffix not in languages.supported_extensions():
                continue
            p = tmp_path / fname
            p.write_bytes(src)
            names = set()
            for c in languages.parse_file(str(p)) or []:
                names.update(n.strip() for n in c["name"].split(","))
            assert expected <= names, f"{fname}: missing {expected - names}"

    def test_chunks_have_the_retrieval_schema(self, tmp_path):
        p = tmp_path / "a.js"
        p.write_bytes(b"function f(a) { return a; }\n")
        for c in languages.parse_file(str(p)):
            assert set(c) == {"kind", "name", "code", "start_line", "end_line", "file"}
            assert c["kind"] in {"function", "method", "class", "import", "constants"}
            assert c["end_line"] >= c["start_line"] >= 1

    def test_retrieval_parse_file_dispatches_by_extension(self, tmp_path):
        """agent.retrieval.parse_file must route non-Python through here while
        Python keeps its own dedicated path."""
        from agent.retrieval import parse_file
        (tmp_path / "m.js").write_bytes(b"function jsFunc() { return 1; }\n")
        (tmp_path / "m.py").write_text("def py_func():\n    return 1\n")
        js = {c["name"] for c in parse_file(str(tmp_path / "m.js"))}
        py = {c["name"] for c in parse_file(str(tmp_path / "m.py"))}
        assert "jsFunc" in js and "py_func" in py

    def test_walk_source_files_includes_polyglot(self, tmp_path):
        from agent.retrieval import walk_source_files
        (tmp_path / "a.py").write_text("x = 1\n")
        (tmp_path / "b.js").write_text("const y = 2;\n")
        (tmp_path / "notes.md").write_text("# hi\n")
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "dep.js").write_text("const z = 3;\n")
        found = {Path(f).name for f in walk_source_files(str(tmp_path))}
        assert found == {"a.py", "b.js"}, found

    def test_unsupported_language_returns_none(self, tmp_path):
        p = tmp_path / "x.zzz"
        p.write_text("whatever\n")
        assert languages.parse_file(str(p)) is None

    def test_malformed_source_never_raises(self, tmp_path):
        p = tmp_path / "broken.go"
        p.write_bytes(b"func ((( {{{ not go at all")
        assert isinstance(languages.parse_file(str(p)), list)

    def test_binary_file_skipped(self, tmp_path):
        p = tmp_path / "blob.js"
        p.write_bytes(b"\x00\x01\x02binary\x00")
        assert languages.parse_file(str(p)) == []


class TestMultiLanguageFallback:
    def test_python_indexing_unaffected_without_grammars(self, tmp_path, monkeypatch):
        """With no extra grammars, everything must behave exactly as before."""
        monkeypatch.setattr(languages, "_REGISTRY", {})
        from agent.retrieval import parse_file, walk_source_files
        (tmp_path / "a.py").write_text("def f():\n    return 1\n")
        (tmp_path / "b.js").write_text("function g() { return 2; }\n")
        assert {Path(f).name for f in walk_source_files(str(tmp_path))} == {"a.py"}
        assert {c["name"] for c in parse_file(str(tmp_path / "a.py"))} == {"f"}
        assert parse_file(str(tmp_path / "b.js")) == []
