"""Frontier inference for conditional and repeated self-reads."""

import pytest

from analint import Action, Entity, If, Invariant, Set, Spec
from analint.backends.fast import graph
from analint.validator.engine import validate_spec


class Ledger(Entity):
    balance: int = 0
    bonus: bool = False


@pytest.mark.parametrize("clamp", [False, True])
def test_conditional_updates_process_only_the_frontier(clamp, monkeypatch):
    cap, step = 101_000, 125
    balance = Ledger.balance
    value = (
        If(balance + step > cap, cap, balance + step)
        if clamp
        else If(Ledger.bonus == True, balance + 2 * step, balance + step)  # noqa: E712
    )
    spec = Spec(
        id="conditional-grid",
        name="Conditional grid",
        actions=[
            Action(id="credit", effect=[Set(balance, value)]),
            Action(id="enable_bonus", effect=[Set(Ledger.bonus, True)]),
        ],
        explore_states=[balance <= cap],
        invariants=[
            Invariant(balance != cap - 1, id="grid_hole"),
            Invariant(balance < cap, id="cap_is_reachable"),
        ],
    )
    examined = 0
    original = graph._update_domain

    def count_inputs(update, operands, *args):
        nonlocal examined
        examined += len(operands.get(update.variable, ()))
        return original(update, operands, *args)

    monkeypatch.setattr(graph, "_update_domain", count_inputs)
    modes = [
        validate_spec(spec, sliced=False),
        validate_spec(spec),
        validate_spec(spec, fast=True, max_states=1),
    ]
    for index, result in enumerate(modes):
        assert result.verdict == "FAIL"
        count = 809 if clamp and index == 1 else 1618
        assert [(inv.status, inv.states_explored) for inv in result.invariant_results] == [
            ("PASS", count),
            ("FAIL", count),
        ]
    assert all(inv.backend == "bdd" for inv in modes[-1].invariant_results)
    # Each newly enabled input may cause a rescan, but a growing grid must
    # not cause a scan of all its prior values once per credit.
    assert 808 <= examined < 5_000


def test_repeated_self_reads_and_a_growing_operand():
    class Counter(Entity):
        value: int = 1
        increment: int = 0

    value = Counter.value
    spec = Spec(
        id="repeated-reads",
        name="Repeated self-reads",
        actions=[
            Action(id="double", effect=[Set(value, value + value + Counter.increment)]),
            Action(id="enable", effect=[Set(Counter.increment, 3)]),
        ],
        explore_states=[value <= 63],
        invariants=[
            Invariant(value != 3, id="hole"),
            Invariant(value != 37, id="reachable_with_increment"),
        ],
    )
    for fast, sliced in [(False, False), (False, True), (True, True)]:
        result = validate_spec(spec, fast=fast, sliced=sliced)
        assert result.verdict == "FAIL"
        assert [inv.status for inv in result.invariant_results] == ["PASS", "FAIL"]
        if fast:
            assert all(inv.backend == "bdd" for inv in result.invariant_results)
