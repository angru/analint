# ty: ignore[invalid-argument-type]
"""Bound arithmetic work and reuse only complete change-rule proofs."""

import operator

import pytest

from analint import (
    Action,
    Add,
    DeadActions,
    Entity,
    Field,
    If,
    Invariant,
    Old,
    Reachable,
    Set,
    Spec,
)
from analint.backends.fast import circuits
from analint.backends.fast.check import FastRun
from analint.backends.fast.native import BDD, load
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


@pytest.mark.parametrize("reverse", [False, True])
def test_conditional_operand_pairs_preserve_order_and_undefined_states(monkeypatch, reverse):
    bdd = BDD(load(), 8)
    symbolic = circuits.Circuits(bdd, {}, frozenset())
    bits = tuple(bdd.var(2 * i) for i in range(4))
    values = {circuits.atom(i - 8): bdd.cube(bits, i) for i in range(16)}
    # min(x, 0) equals x on eight negative inputs. Zero still has to
    # pair with each possible input, including a zero denominator.
    negative = bdd.any(mask for (_, value), mask in values.items() if value < 0)
    clipped = symbolic.choose(negative, values, circuits.literal(0))
    left, right = (clipped, values) if reverse else (values, clipped)
    expected = symbolic.binary(left, right, operator.floordiv)
    monkeypatch.setattr(circuits, "PAIR_LIMIT", 24)
    assert symbolic.binary(left, right, operator.floordiv) == expected
    other_bits = tuple(bdd.var(2 * i) for i in range(4, 8))
    independent = {circuits.atom(i - 8): bdd.cube(other_bits, i) for i in range(16)}
    with pytest.raises(circuits.TooManyPairs):
        symbolic.binary(values, independent, operator.sub)


@pytest.mark.parametrize("broken", [False, True])
def test_conditional_change_rule_preserves_counterexamples(monkeypatch, broken):
    class Wallet(Entity):
        cash: int = Field(-10, ge=-10, le=10)

    cash = Wallet.cash
    debit = If(cash < 0, cash, 0)
    step = Action(
        id="advance",
        pre=[cash < 10],
        effect=[Add(cash, 1)],
        ensures=[Old(cash - debit) == If(cash <= 1, 0, cash - (2 if broken else 1))],
    )
    model = Spec(id="wallet", name="Wallet", actions=[step])
    stock = validate_spec(model, fast=False)
    monkeypatch.setattr(circuits, "PAIR_LIMIT", 100)
    fast = validate_spec(model, fast=True, explain_work=True)
    assert fast.verdict == stock.verdict == ("FAIL" if broken else "PASS")
    assert fast.exploration_work and not fast.exploration_work["change_rule_fallbacks"]
    assert any(f.code == Code.ENSURE_VIOLATED for f in fast.exploration_findings) == broken


@pytest.mark.parametrize("case", ["covered", "new_root", "failure", "incomplete"])
def test_union_reuses_only_individually_proved_rules(monkeypatch, case):
    class Ledger(Entity):
        tier: int = 0
        count: int = 0

    post = Action(
        id="post",
        effect=[Set(Ledger.count, 1)],
        ensures=[Ledger.count == 1, Ledger.tier != (1 if case == "failure" else 2)],
    )
    roots = [[Ledger()], [Ledger(tier=1)]]
    if case == "new_root":
        roots.append([Ledger(tier=2)])
    # Declare the union first. Its last root alone may expose a new defect.
    combined = Reachable(Ledger.count == 1, id="combined", given_any=roots)
    single = Reachable(Ledger.count == 1, id="single", given=[Ledger(tier=1)])
    spec = Spec(id="ledger", name="Ledger", actions=[post], queries=[combined, single])
    stock = validate_spec(spec, fast=False)
    original = FastRun.ensure_rules
    requested = []

    def record(self, entries, analysis, initials, source, **kwargs):
        if source == "query:combined":
            requested.extend(plan.index for plan, _ in entries)
        result = original(self, entries, analysis, initials, source, **kwargs)
        if source == "query:single" and case == "incomplete":
            result[1] = ([], False)
        return result

    monkeypatch.setattr(FastRun, "ensure_rules", record)
    fast = validate_spec(spec, fast=True, explain_work=True)
    assert requested == {"covered": [], "new_root": [0, 1], "failure": [1], "incomplete": [1]}[case]
    assert fast.verdict == stock.verdict == ("FAIL" if case in ("new_root", "failure") else "PASS")
    assert fast.exploration_findings == stock.exploration_findings
    assert fast.exploration_work
    hits = sum(
        row["calls"]
        for row in fast.exploration_work["stages"]
        if row["stage"] == "change_rule_cache_hit"
    )
    assert hits == 2 - len(requested)


@pytest.mark.parametrize("broken", [False, True])
def test_focused_dead_actions_reuses_proved_canonical_suffix(monkeypatch, broken):
    class Ledger(Entity):
        tier: int = 0
        count: int = 0

    post = Action(
        id="post",
        effect=[Set(Ledger.count, 1)],
        ensures=[Ledger.count == 1, Ledger.tier != (1 if broken else 2)],
    )
    spec = Spec(
        id="ledger",
        name="Ledger",
        actions=[post],
        invariants=[Invariant(Ledger.count >= 0, id="nonnegative")],
        queries=[DeadActions(id="live", given_any=[[Ledger(tier=1)]])],
    )
    original = FastRun.ensure_rules
    sizes = []

    def record(self, entries, analysis, initials, source, **kwargs):
        sizes.append(len(initials))
        return original(self, entries, analysis, initials, source, **kwargs)

    monkeypatch.setattr(FastRun, "ensure_rules", record)
    full = validate_spec(spec, fast=True, explain_work=True)
    assert sizes and max(sizes) == 1
    sizes.clear()
    focused = validate_spec(spec, fast=True, checks=["query:live"], explain_work=True)
    assert sizes == [1, 1]
    assert focused.verdict == full.verdict == ("FAIL" if broken else "PASS")
    assert focused.exploration_work and not focused.exploration_work["change_rule_fallbacks"]
    errors = [f for f in focused.exploration_findings if f.code == Code.ENSURE_VIOLATED]
    assert len(errors) == int(broken)
    if broken:
        assert "init #1" in errors[0].message
