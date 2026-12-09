"""
tests/test_obfuscate.py
eval/tools/obfuscate.py makes a meaningless-name twin of an eval case. On a
small case written to a temporary directory, these tests show that:

  - every hidden test and repo test passes or fails in the twin exactly as in
    the original, on the buggy code, with reference/ and with naive_fix/
    (the tool's own side-by-side verification, and the harness's
    _run_hidden_tests for the exit codes)
  - no name the case defines survives anywhere in the twin's code, file
    names or issue, nor does any docstring or comment, while the library
    names it uses (pytest, pathlib, math, builtins) are left alone
  - case.json carries twin_of, the renamed expect_files and the TODO
    placeholder, and the same seed gives the same twin in any process
  - names the case shares with library objects are kept and reported, and
    the twin still behaves the same; --keep keeps any other name
  - data keeps its plain words: a dict key, a word of a message or a data
    file named after a local variable or a parameter stays as it is, and is
    reported; a compound name (an error message naming due_days) changes
    with the code, and strings that name code (parametrize argnames,
    getattr and monkeypatch targets, __all__) follow every rename
  - the twin and the mapping are written only outside the case, and
    --force replaces only an unfinished twin of the same case
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tokenize
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from eval.harness import EvalCase, _init_workspace, _run_hidden_tests  # noqa: E402
from eval.tools.obfuscate import (  # noqa: E402
    PLACEHOLDER, ObfuscateError, obfuscate_case, verify_twin,
)

CODE_PARTS = ("repo", "hidden_tests", "reference", "naive_fix")
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _d(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


# A small case: a class with attributes, a classmethod and an f-string repr,
# a module constant, a consumer module that imports the other as a module,
# keyword arguments, error messages that name parameters, docstrings and
# comments; hidden tests with a fixture, parametrize, pytest.raises(match=)
# and the harness's import convention; a reference fix, and a naive fix that
# fails other tests than the bug does.
WAREHOUSE = _d('''
    """Stock levels for the warehouse floor."""

    # Units that fit in one crate from the supplier.
    CRATE_SIZE = 12


    class Shelf:
        """One product's shelf: what is on it, and what it is short of."""

        def __init__(self, product_name, units_on_hand=0):
            if units_on_hand < 0:
                raise ValueError(f"units_on_hand must not be negative: {units_on_hand}")
            self.product_name = product_name
            self.units_on_hand = units_on_hand

        @classmethod
        def empty(cls, product_name):
            return cls(product_name, units_on_hand=0)

        def __repr__(self):
            return f"Shelf({self.product_name!r}, {self.units_on_hand})"

        def shortfall(self, target_units):
            """Units missing to reach target_units."""
            return max(target_units - self.units_on_hand, 0)


    def crates_needed(shelf, target_units, crate_size=CRATE_SIZE):
        """Crates to order so the shelf reaches target_units."""
        if crate_size <= 0:
            raise ValueError("crate_size must be positive")
        return shelf.shortfall(target_units) // crate_size
''')

CASE_FILES = {
    "case.json": json.dumps({
        "issue": "Resolve GitHub issue #7 in repository eval/stock-case.\n\n"
                 "Title: restock_plan() orders one crate too few\n\n"
                 "Issue description:\nA shelf 14 units short gets 1 crate of 12.",
        "expect_files": ["warehouse.py"],
        "notes": "fixture for tests/test_obfuscate.py",
    }),
    "repo/warehouse.py": WAREHOUSE,
    "repo/orders.py": _d('''
        """Turns stock levels into a restock order."""
        import warehouse


        def restock_plan(levels, target_units):
            """Crates to order per product, by product name."""
            plan = {}
            for product_name, units in sorted(levels.items()):
                shelf = warehouse.Shelf(product_name, units_on_hand=units)
                plan[product_name] = warehouse.crates_needed(shelf, target_units=target_units)
            return plan
    '''),
    "repo/test_warehouse.py": _d('''
        """The repo's own tests."""
        from warehouse import Shelf, crates_needed


        def test_full_shelf_needs_nothing():
            assert crates_needed(Shelf("nuts", 30), 24) == 0


        def test_whole_crates():
            assert crates_needed(Shelf.empty("nuts"), 24) == 2


        def test_repr_names_the_product():
            assert repr(Shelf("bolts", 3)) == "Shelf('bolts', 3)"
    '''),
    "hidden_tests/test_hidden_restock.py": _d('''
        """Hidden acceptance tests."""
        import sys
        from pathlib import Path

        import pytest

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

        from orders import restock_plan  # noqa: E402
        from warehouse import CRATE_SIZE, Shelf, crates_needed  # noqa: E402


        @pytest.fixture
        def half_empty_shelf():
            return Shelf("bolts", units_on_hand=6)


        def test_partial_crate_is_ordered(half_empty_shelf):
            # 14 units short: one crate is not enough.
            assert crates_needed(half_empty_shelf, target_units=20) == 2


        @pytest.mark.parametrize("units_on_hand,expected_crates", [(0, 2), (12, 1), (24, 0)])
        def test_exact_multiples_unchanged(units_on_hand, expected_crates):
            assert crates_needed(Shelf("nuts", units_on_hand), 24) == expected_crates


        def test_plan_covers_every_product():
            assert restock_plan({"nuts": 0, "bolts": 23}, target_units=24) == {"bolts": 1, "nuts": 2}


        def test_negative_stock_is_rejected():
            with pytest.raises(ValueError, match="units_on_hand must not be negative: -1"):
                Shelf("washers", units_on_hand=-1)


        def test_crate_size_must_be_positive():
            with pytest.raises(ValueError, match="crate_size must be positive"):
                crates_needed(Shelf.empty("nuts"), 5, crate_size=0)


        def test_default_crate_size():
            assert CRATE_SIZE == 12
    '''),
    "reference/warehouse.py": "import math\n" + WAREHOUSE.replace(
        "return shelf.shortfall(target_units) // crate_size",
        "return math.ceil(shelf.shortfall(target_units) / crate_size)"),
    "naive_fix/warehouse.py": WAREHOUSE.replace(
        "return shelf.shortfall(target_units) // crate_size",
        "return shelf.shortfall(target_units) // crate_size + 1"),
}

# Every identifier in the case's Python files is one or the other.
CASE_NAMES = {
    "warehouse", "orders", "test_warehouse", "test_hidden_restock",
    "CRATE_SIZE", "Shelf", "empty", "shortfall", "product_name",
    "units_on_hand", "crates_needed", "restock_plan",
    "target_units", "crate_size", "shelf", "levels", "plan", "units",
    "test_full_shelf_needs_nothing", "test_whole_crates",
    "test_repr_names_the_product", "half_empty_shelf",
    "test_partial_crate_is_ordered", "test_exact_multiples_unchanged",
    "expected_crates", "test_plan_covers_every_product",
    "test_negative_stock_is_rejected", "test_crate_size_must_be_positive",
    "test_default_crate_size",
}
LIBRARY_NAMES = {
    "math", "ceil", "sys", "pathlib", "Path", "path", "insert", "resolve",
    "parent", "pytest", "fixture", "mark", "parametrize", "raises", "match",
    "items", "self", "cls", "classmethod", "ValueError", "max", "sorted",
    "repr", "str", "__init__", "__repr__", "__file__",
}

# Names the case shares with library objects.
POLICY_FILES = {
    "case.json": json.dumps({"issue": "fixture", "expect_files": ["registry.py"]}),
    "repo/registry.py": _d('''
        class Registry(dict):
            def get(self, key, default=None):
                return super().get(key.lower(), default)


        class Batch:
            def __init__(self):
                self.entries = []

            def pop(self):
                return self.entries.pop() if self.entries else None


        def drain(batch):
            found = []
            while (entry := batch.pop()) is not None:
                found.append(entry)
            return found


        def parent_name(path_text):
            from pathlib import PurePosixPath
            parent = PurePosixPath(path_text).parent
            return parent.name
    '''),
    "repo/test_registry.py": _d('''
        from registry import Batch, drain


        def test_empty_batch_drains_to_nothing():
            assert drain(Batch()) == []
    '''),
    "hidden_tests/test_hidden_registry.py": _d('''
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

        from registry import Batch, Registry, drain, parent_name  # noqa: E402


        def test_lookup_ignores_case():
            reg = Registry(alpha=1)
            assert reg.get("ALPHA") == 1
            assert reg.get("beta", 0) == 0


        def test_drain_empties_the_batch():
            batch = Batch()
            batch.entries.extend([1, 2, 3])
            assert drain(batch) == [3, 2, 1]
            assert batch.pop() is None


        def test_parent_name():
            assert parent_name("a/b/c.txt") == "b"
    '''),
}


# Python features a case may use: a package with relative imports and
# __all__, a dataclass, an Enum with a property, an exception whose
# attributes a test reads through pytest.raises(...).value, match/case class
# patterns, a closure with nonlocal, super() with keyword arguments, a
# decorator with arguments, format specs and a string annotation.
ACCOUNTS = _d('''
    from dataclasses import dataclass, field
    from functools import lru_cache
    from typing import Optional

    from .kinds import AccountKind


    class InsufficientFunds(Exception):
        def __init__(self, needed, available):
            super().__init__(f"needed {needed:.2f}, available {available:.2f}")
            self.needed = needed
            self.available = available


    @dataclass
    class Account:
        owner: str
        balance: float = 0.0
        kind: AccountKind = AccountKind.CHECKING
        history: list = field(default_factory=list)

        @property
        def is_overdrawn(self) -> bool:
            return self.balance < 0

        def withdraw(self, amount: float) -> "Account":
            if amount > self.balance:
                raise InsufficientFunds(needed=amount, available=self.balance)
            self.balance -= amount
            self.history.append(("withdraw", amount))
            return self


    class SavingsAccount(Account):
        __slots__ = ()

        def __init__(self, owner, balance=0.0, rate=0.01):
            super().__init__(owner=owner, balance=balance, kind=AccountKind.SAVINGS)
            self.rate = rate


    @lru_cache(maxsize=None)
    def fee_for(kind_name: str) -> float:
        return {"checking": 1.0, "savings": 0.0}[kind_name]


    def make_counter():
        count = 0

        def bump(step=1):
            nonlocal count
            count += step
            return count
        return bump


    def describe(account: Optional[Account]) -> str:
        match account:
            case None:
                return "no account"
            case Account(owner=who, balance=amount) if amount < 0:
                return f"{who} owes {-amount:>6.2f}"
            case Account(owner=who):
                return f"{who}: " + getattr(account, "kind").label


    def transfer(source, target, amount):
        fee = fee_for(source.kind.value)
        source.withdraw(amount + fee)
        target.balance += amount
        return {"moved": amount, "fee": fee}
''')

FEATURES_FILES = {
    "case.json": json.dumps({"issue": "fixture", "expect_files": ["ledger/accounts.py"]}),
    "repo/ledger/__init__.py": _d('''
        """Ledger package."""
        from .accounts import Account, InsufficientFunds, transfer
        from .kinds import AccountKind

        __all__ = ["Account", "AccountKind", "InsufficientFunds", "transfer"]
    '''),
    "repo/ledger/kinds.py": _d('''
        from enum import Enum


        class AccountKind(Enum):
            CHECKING = "checking"
            SAVINGS = "savings"

            @property
            def label(self):
                return self.value.title()
    '''),
    "repo/ledger/accounts.py": ACCOUNTS,
    "reference/ledger/accounts.py": ACCOUNTS.replace('"savings": 0.0', '"savings": 0.5'),
    "repo/test_ledger.py": _d('''
        from ledger import Account, transfer


        def test_transfer_moves_money():
            a, b = Account("ann", 10.0), Account("bob")
            assert transfer(a, b, 5.0) == {"moved": 5.0, "fee": 1.0}
            assert (a.balance, b.balance) == (4.0, 5.0)
    '''),
    "hidden_tests/test_hidden_ledger.py": _d('''
        import sys
        from pathlib import Path

        import pytest

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

        from ledger import Account, AccountKind, InsufficientFunds, transfer  # noqa: E402
        from ledger.accounts import SavingsAccount, describe, make_counter  # noqa: E402
        import ledger  # noqa: E402


        def test_savings_fee():
            s, t = SavingsAccount("sue", 10.0), Account("tom")
            assert transfer(s, t, 2.0) == {"moved": 2.0, "fee": 0.5}


        def test_insufficient():
            with pytest.raises(InsufficientFunds, match=r"needed 5.00, available 1.00") as info:
                Account("ann", 1.0).withdraw(5.0)
            assert (info.value.needed, info.value.available) == (5.0, 1.0)


        def test_describe():
            assert describe(None) == "no account"
            assert describe(Account("ann", -3.5)) == "ann owes   3.50"
            assert describe(Account("bob", 2.0, AccountKind.SAVINGS)) == "bob: Savings"


        def test_counter_and_all():
            bump = make_counter()
            bump()
            bump(step=2)
            assert bump() == 4
            assert sorted(ledger.__all__) == ["Account", "AccountKind", "InsufficientFunds", "transfer"]
            assert repr(Account("x")).startswith("Account(owner='x', balance=0.0")
            assert SavingsAccount("q").rate == 0.01 and not Account("z", 1.0).is_overdrawn
    '''),
}


# Data beside the code: dict keys and a str.format() template made from
# parameter names, an error message that names a compound parameter, a data
# file named after a local variable, and strings that name code (__all__
# with a plain module-level name, parametrize argnames, getattr and
# monkeypatch targets).
DESK_FILES = {
    "case.json": json.dumps({"issue": "fixture", "expect_files": ["desk.py"]}),
    "repo/desk.py": _d('''
        from pathlib import Path

        __all__ = ["open_ticket", "summary", "load_titles", "greeting"]

        HERE = Path(__file__).resolve().parent
        greeting = "Thanks for your ticket"
        level = "normal"


        def open_ticket(title, labels=None, due_days=3):
            if due_days < 0:
                raise ValueError(f"due_days must not be negative: {due_days}")
            return dict(title=title, labels=list(labels or []), due_days=due_days)


        def summary(ticket):
            return "{title}: {count} labels, due in {due_days} days".format(
                title=ticket["title"], count=len(ticket["labels"]),
                due_days=ticket["due_days"])


        def load_titles():
            tasks = (HERE / "tasks.txt").read_text(encoding="utf-8").splitlines()
            return [task for task in tasks if task]
    '''),
    "repo/tasks.txt": "Returned item\nCall the plumber\n",
    "repo/test_desk.py": _d('''
        from desk import open_ticket, summary


        def test_summary():
            assert summary(open_ticket("Printer jam")) == "Printer jam: 0 labels, due in 3 days"
    '''),
    "hidden_tests/test_hidden_desk.py": _d('''
        import sys
        from pathlib import Path

        import pytest

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

        import desk  # noqa: E402
        from desk import *  # noqa: E402,F403


        def test_ticket_keys():
            assert open_ticket("VPN down", ["network"], due_days=1) == {
                "title": "VPN down", "labels": ["network"], "due_days": 1}


        @pytest.mark.parametrize("title, labels", [("Login fails", ["auth"])])
        def test_summary_counts_labels(title, labels):
            assert summary(open_ticket(title, labels)) == "Login fails: 1 labels, due in 3 days"


        def test_negative_due_days():
            with pytest.raises(ValueError, match="due_days must not be negative: -1"):
                open_ticket("x", due_days=-1)


        def test_titles_come_from_the_task_file():
            assert load_titles() == ["Returned item", "Call the plumber"]


        def test_names_given_as_strings(monkeypatch):
            assert greeting.startswith("Thanks")
            assert getattr(desk, "level") == "normal"
            monkeypatch.setattr("desk.level", "high")
            assert getattr(desk, "level") == "high"
    '''),
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _cli(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "eval.tools.obfuscate", *args],
                          cwd=str(ROOT), capture_output=True, text=True,
                          timeout=300, env=env)


def _code_files(case_dir: Path):
    for part in CODE_PARTS:
        root = case_dir / part
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    yield path.relative_to(case_dir), path


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _identifiers(path: Path) -> set[str]:
    """Every identifier a Python file uses, its own module name included."""
    out = {path.stem}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.arg):
            out.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            out.add(node.arg)
        elif isinstance(node, ast.alias):
            out.update(node.name.split("."))
            out.update([node.asname] if node.asname else [])
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.update(node.module.split("."))
    return out


def _hidden_exit(case_dir: Path, overlay: str | None, tmp: Path) -> int:
    """The hidden tests' exit code, exactly as run_case() would score it."""
    case = EvalCase.load(case_dir)
    ws = _init_workspace(case, tmp)
    if overlay:
        for rel, path in _code_files(case_dir):
            if rel.parts[0] == overlay:
                dest = ws.joinpath(*rel.parts[1:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
    return _run_hidden_tests(case, ws)[0]


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """The fixture case and its twin, made through the CLI with verification."""
    base = tmp_path_factory.mktemp("obfuscate")
    case_dir, twin_dir, mapping = base / "stock-case", base / "twin", base / "mapping.json"
    _write(case_dir, CASE_FILES)
    proc = _cli(str(case_dir), str(twin_dir), "--seed", "5", "--mapping", str(mapping))
    report = json.loads(mapping.read_text(encoding="utf-8")) if mapping.is_file() else {}
    return case_dir, twin_dir, report, proc


# ─────────────────────────────────────────────────────────────────────────────
# Behaviour
# ─────────────────────────────────────────────────────────────────────────────

def test_cli_verifies_the_twin_and_writes_the_mapping_outside_it(made):
    case_dir, twin_dir, report, proc = made
    assert proc.returncode == 0, proc.stderr
    assert report, "no mapping file was written"
    assert proc.stdout == "", "the mapping went to the file, not to stdout"
    assert not any(p.name == "mapping.json" for p in twin_dir.rglob("*"))
    assert report["verification"]["differences"] == []
    assert proc.stderr.count("the same in the twin") == 6


def test_every_test_passes_or_fails_in_the_twin_as_in_the_original(made):
    _, _, report, _ = made
    assert report["verification"]["runs"] == [
        "buggy/hidden: 6 passed, 2 failed (exit 1), the same in the twin",
        "buggy/repo: 3 passed (exit 0), the same in the twin",
        "reference/hidden: 8 passed (exit 0), the same in the twin",
        "reference/repo: 3 passed (exit 0), the same in the twin",
        "naive_fix/hidden: 4 passed, 4 failed (exit 1), the same in the twin",
        "naive_fix/repo: 1 passed, 2 failed (exit 1), the same in the twin",
    ]


def test_harness_scores_the_twin_like_the_original(made, tmp_path):
    case_dir, twin_dir, _, _ = made
    jobs = [(side, root, overlay) for side, root in (("original", case_dir), ("twin", twin_dir))
            for overlay in (None, "reference", "naive_fix")]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        codes = dict(zip(
            [(side, overlay) for side, _, overlay in jobs],
            pool.map(lambda j: _hidden_exit(j[1], j[2], tmp_path / f"{j[0]}-{j[2]}"), jobs)))
    for overlay, expected in ((None, 1), ("reference", 0), ("naive_fix", 1)):
        assert codes[("original", overlay)] == codes[("twin", overlay)] == expected, codes


def test_verification_catches_a_twin_that_behaves_differently(made, tmp_path):
    case_dir, twin_dir, report, _ = made
    broken = tmp_path / "broken"
    shutil.copytree(twin_dir, broken)
    module = broken / report["files"]["reference/warehouse.py"]
    module.write_text(module.read_text(encoding="utf-8").replace("math.ceil(", "round("),
                      encoding="utf-8")
    differences, _ = verify_twin(case_dir, broken, report)
    assert differences and all(d.startswith("reference/") for d in differences), differences


# ─────────────────────────────────────────────────────────────────────────────
# Names
# ─────────────────────────────────────────────────────────────────────────────

def test_fixture_name_lists_are_complete(made):
    case_dir = made[0]
    assert not CASE_NAMES & LIBRARY_NAMES
    found = set().union(*(_identifiers(p) for _, p in _code_files(case_dir)))
    assert found == CASE_NAMES | LIBRARY_NAMES


def test_no_name_the_case_defines_survives(made):
    _, twin_dir, report, _ = made
    assert set(report["names"]) == CASE_NAMES
    assert report["kept"] == {} and report["survivors"] == []
    assert report["kept_as_data"] == []
    leftovers = []
    for rel, path in _code_files(twin_dir):
        words = set(WORD.findall(rel.as_posix())) | set(WORD.findall(
            path.read_text(encoding="utf-8")))
        leftovers += [f"{rel.as_posix()}: {w}" for w in sorted(words & CASE_NAMES)]
    issue = json.loads((twin_dir / "case.json").read_text(encoding="utf-8"))["issue"]
    leftovers += [f"issue: {w}" for w in sorted(set(WORD.findall(issue)) & CASE_NAMES)]
    assert leftovers == []


def test_library_names_are_left_alone(made):
    twin_dir = made[1]
    found = set().union(*(_identifiers(p) for _, p in _code_files(twin_dir)))
    assert LIBRARY_NAMES <= found
    hidden = next(p for rel, p in _code_files(twin_dir) if rel.parts[0] == "hidden_tests")
    assert ("sys.path.insert(0, str(Path(__file__).resolve().parent.parent))"
            in hidden.read_text(encoding="utf-8"))


def test_docstrings_and_comments_are_dropped(made):
    for rel, path in _code_files(made[1]):
        text = path.read_text(encoding="utf-8")
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        assert not [t for t in tokens if t.type == tokenize.COMMENT], rel
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)):
                assert ast.get_docstring(node) is None, rel


def test_messages_and_argnames_change_with_the_names(made):
    _, twin_dir, report, _ = made
    names = report["names"]
    hidden = (twin_dir / report["files"]["hidden_tests/test_hidden_restock.py"]).read_text(
        encoding="utf-8")
    assert f"'{names['units_on_hand']},{names['expected_crates']}'" in hidden
    assert f"match='{names['crate_size']} must be positive'" in hidden
    rewritten = {(r["from"], r["to"]) for r in report["strings_rewritten"]}
    assert ("Shelf('bolts', 3)", f"{names['Shelf']}('bolts', 3)") in rewritten


def test_files_follow_their_modules(made):
    _, twin_dir, report, _ = made
    files, names = report["files"], report["names"]
    assert files["repo/warehouse.py"] == f"repo/{names['warehouse']}.py"
    assert files["repo/test_warehouse.py"] == f"repo/test_{names['warehouse']}.py"
    assert files["reference/warehouse.py"] == f"reference/{names['warehouse']}.py"
    assert files["hidden_tests/test_hidden_restock.py"].startswith("hidden_tests/test_hidden_")
    assert all((twin_dir / f).is_file() for f in files.values())


def test_twin_case_json(made):
    _, twin_dir, report, _ = made
    meta = json.loads((twin_dir / "case.json").read_text(encoding="utf-8"))
    assert meta["twin_of"] == "stock-case"
    assert meta["issue"].startswith(PLACEHOLDER)
    # It asks for a neutral repository slug, not the twin's directory name.
    assert "repository eval/<slug>." in meta["issue"]
    assert "no word of 'twin' or 'stock-case'" in meta["issue"]
    assert meta["expect_files"] == [f"{report['names']['warehouse']}.py"]
    assert (twin_dir / "repo" / meta["expect_files"][0]).is_file()


def test_a_seed_gives_the_same_twin_in_any_process(tmp_path):
    case_dir = tmp_path / "stock-case"
    _write(case_dir, CASE_FILES)
    runs = []
    for hash_seed in ("1", "2"):
        out = tmp_path / hash_seed / "twin"
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        proc = _cli(str(case_dir), str(out), "--seed", "3", "--no-verify", env=env)
        assert proc.returncode == 0, proc.stderr
        runs.append((_tree(out), json.loads(proc.stdout)))
    assert runs[0] == runs[1]
    other = obfuscate_case(case_dir, tmp_path / "other" / "twin", seed=4)
    assert other["names"].keys() == runs[0][1]["names"].keys()
    assert other["names"] != runs[0][1]["names"]


def test_names_shared_with_library_objects_are_kept(tmp_path):
    case_dir, twin_dir = tmp_path / "policy-case", tmp_path / "twin"
    _write(case_dir, POLICY_FILES)
    report = obfuscate_case(case_dir, twin_dir)
    assert report["kept"] == {
        "get": "overrides an attribute of dict",
        "pop": "also the name of an attribute of built-in or library objects, "
               "read where the object's origin is unknown",
    }
    # The local variable `parent` is renamed; PurePosixPath(...).parent and
    # the hidden tests' Path(...).parent are a library attribute and stay.
    assert "parent" in report["names"]
    assert report["survivors"] and all(s.endswith(": parent") for s in report["survivors"])
    differences, _ = verify_twin(case_dir, twin_dir, report)
    assert differences == []

    kept = obfuscate_case(case_dir, tmp_path / "kept", keep=["drain"])
    assert kept["kept"]["drain"] == "kept with --keep"
    module = tmp_path / "kept" / kept["files"]["repo/registry.py"]
    assert "def drain(" in module.read_text(encoding="utf-8")


def test_python_features_keep_working_in_the_twin(tmp_path):
    case_dir, twin_dir = tmp_path / "ledger-case", tmp_path / "twin"
    _write(case_dir, FEATURES_FILES)
    report = obfuscate_case(case_dir, twin_dir)
    names = report["names"]
    assert set(report["kept"]) == {"a", "b", "s", "t"}      # single letters only
    assert report["survivors"] == []
    # "no account" and the "fee" key keep the words of a parameter and a
    # local variable; the attribute names in the message change.
    assert {line.rsplit(": ", 1)[1] for line in report["kept_as_data"]} == {"account", "fee"}
    assert report["files"]["repo/ledger/accounts.py"] == \
        f"repo/{names['ledger']}/{names['accounts']}.py"
    # Names of one shape keep their order, so sorted(__all__) still matches
    # (three Capitalized names and a lower-case one).
    exported = ["Account", "AccountKind", "InsufficientFunds", "transfer"]
    assert sorted(names[n] for n in exported) == [names[n] for n in exported]
    differences, runs = verify_twin(case_dir, twin_dir, report)
    assert differences == [], differences
    assert runs == [
        "buggy/hidden: 3 passed, 1 failed (exit 1), the same in the twin",
        "buggy/repo: 1 passed (exit 0), the same in the twin",
        "reference/hidden: 4 passed (exit 0), the same in the twin",
        "reference/repo: 1 passed (exit 0), the same in the twin",
    ]


def test_data_keeps_plain_words_and_follows_code_names(tmp_path):
    case_dir, twin_dir = tmp_path / "desk-case", tmp_path / "twin"
    _write(case_dir, DESK_FILES)
    report = obfuscate_case(case_dir, twin_dir)
    names = report["names"]
    differences, _ = verify_twin(case_dir, twin_dir, report)
    assert differences == [], differences
    module = (twin_dir / report["files"]["repo/desk.py"]).read_text(encoding="utf-8")
    hidden = (twin_dir / report["files"]["hidden_tests/test_hidden_desk.py"]).read_text(
        encoding="utf-8")
    # Plain parameter and local names stay as data: dict keys, the format
    # template's fields, the task file's name.
    assert "dict(title=" in module and "'{title}: {count} labels" in module
    assert "'title': 'VPN down', 'labels': ['network']" in hidden
    assert report["files"]["repo/tasks.txt"] == "repo/tasks.txt"
    assert "'tasks.txt'" in module
    # A compound name is a reference to the code: it changes everywhere.
    assert f"'{names['due_days']}': 1" in hidden
    assert f"match='{names['due_days']} must not be negative: -1'" in hidden
    assert "due_days" not in module + hidden
    # Strings that name code follow every rename, plain names included.
    assert f"'{names['title']}, {names['labels']}'" in hidden      # argnames
    assert f"getattr({names['desk']}, '{names['level']}')" in hidden
    assert f"setattr('{names['desk']}.{names['level']}', 'high')" in hidden
    assert f"'{names['greeting']}']" in module                       # __all__
    # The words left as data are reported, apart from the survivors (ticket
    # is a parameter, and a word of the greeting).
    assert {line.rsplit(": ", 1)[1] for line in report["kept_as_data"]} == {
        "labels", "tasks", "ticket", "title"}
    assert "repo/tasks.txt (file name): tasks" in report["kept_as_data"]
    assert report["survivors"] == []


def test_twin_of_a_real_case_behaves_like_it(tmp_path):
    case_dir = ROOT / "eval" / "cases" / "pagination-offbyone"
    twin_dir = tmp_path / "twin"
    report = obfuscate_case(case_dir, twin_dir)
    differences, runs = verify_twin(case_dir, twin_dir, report)
    assert differences == [], differences
    assert "reference/hidden: 5 passed (exit 0), the same in the twin" in runs
    defined = {"paginator", "paginate", "page_count", "test_paginator",
               "test_even_split", "test_single_full_page"}
    for rel, path in _code_files(twin_dir):
        if rel.parts[0] == "repo":
            words = set(WORD.findall(rel.as_posix() + "\n" + path.read_text(encoding="utf-8")))
            assert not words & defined, rel


# ─────────────────────────────────────────────────────────────────────────────
# Where things are written
# ─────────────────────────────────────────────────────────────────────────────

def test_the_twin_and_the_mapping_stay_outside_the_case(tmp_path):
    case_dir, twin_dir = tmp_path / "stock-case", tmp_path / "twin"
    _write(case_dir, CASE_FILES)
    with pytest.raises(ObfuscateError, match="outside the case"):
        obfuscate_case(case_dir, case_dir / "twin")

    proc = _cli(str(case_dir), str(twin_dir), "--no-verify",
                "--mapping", str(twin_dir / "mapping.json"))
    assert proc.returncode == 2 and "outside the twin" in proc.stderr
    assert not twin_dir.exists()

    proc = _cli(str(case_dir), str(twin_dir), "--no-verify")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["twin"] == "twin"        # printed, not written
    with pytest.raises(ObfuscateError, match="not empty"):
        obfuscate_case(case_dir, twin_dir)
    obfuscate_case(case_dir, twin_dir, force=True)      # an unfinished twin of it

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "notes.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(ObfuscateError, match="not a twin this tool wrote"):
        obfuscate_case(case_dir, unrelated, force=True)
    assert (unrelated / "notes.txt").is_file()


def test_force_never_replaces_work_done_by_hand(tmp_path):
    """--force replaces an unfinished twin of the same case, never a twin of
    another case or one whose issue or notes were written by hand."""
    case_dir, other_case, twin_dir = (tmp_path / "stock-case", tmp_path / "policy-case",
                                      tmp_path / "twin")
    _write(case_dir, CASE_FILES)
    _write(other_case, POLICY_FILES)
    obfuscate_case(case_dir, twin_dir)
    before = _tree(twin_dir)
    with pytest.raises(ObfuscateError, match="a twin of 'stock-case', not of 'policy-case'"):
        obfuscate_case(other_case, twin_dir, force=True)
    assert _tree(twin_dir) == before

    meta_path = twin_dir / "case.json"
    unfinished = json.loads(meta_path.read_text(encoding="utf-8"))
    for key in ("issue", "notes"):
        meta_path.write_text(json.dumps({**unfinished, key: "written by hand"}),
                             encoding="utf-8")
        with pytest.raises(ObfuscateError, match=f"'{key}' in its case.json is no longer"):
            obfuscate_case(case_dir, twin_dir, force=True)
        assert json.loads(meta_path.read_text(encoding="utf-8"))[key] == "written by hand"

    proc = _cli(str(case_dir), str(twin_dir), "--force", "--no-verify")
    assert proc.returncode == 2 and "Delete it yourself" in proc.stderr
    assert json.loads(meta_path.read_text(encoding="utf-8"))["notes"] == "written by hand"
