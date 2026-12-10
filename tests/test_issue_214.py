# Class-level field annotations describe instance values.
# ty: ignore[invalid-argument-type, invalid-assignment, unsupported-operator]
"""Bounded assignments can use wider conditional intermediate values."""

import pytest

from analint import (
    Action,
    Add,
    And,
    Entity,
    If,
    Invariant,
    Reachable,
    Set,
    Spec,
    Unreachable,
)
from analint.reporter.base import Code, Verdict
from analint.validator.engine import validate_spec


class Cash(Entity):
    balance: int = 0
    pnl: int = 0
    blocked: bool = False


def settlement(cap: int, wrapped: bool) -> Spec:
    step = 500
    equity = Cash.balance + Cash.pnl
    credit = Action(id="credit", pre=[Cash.balance <= cap - step], effect=[Add(Cash.balance, step)])
    rise = Action(id="rise", pre=[Cash.pnl <= cap - step], effect=[Add(Cash.pnl, step)])
    fall = Action(id="fall", pre=[Cash.pnl >= -cap + step], effect=[Add(Cash.pnl, -step)])
    block = Action(
        id="block",
        pre=[Cash.blocked == False],  # noqa: E712
        effect=[Set(Cash.blocked, True)],
    )
    unblock = Action(
        id="unblock",
        pre=[Cash.blocked == True],  # noqa: E712
        effect=[Set(Cash.blocked, False)],
    )
    next_balance = If(Cash.blocked, Cash.balance, equity) if wrapped else equity
    next_pnl = If(Cash.blocked, Cash.pnl, 0) if wrapped else 0
    settle = Action(
        id="settle",
        pre=[equity >= 0, equity <= cap],
        effect=[Set(Cash.balance, next_balance), Set(Cash.pnl, next_pnl)],
    )
    return Spec(
        id="bounded-sum",
        name="Settlement within a cash envelope",
        actions=[credit, rise, fall, block, unblock, settle],
        invariants=[Invariant(And(Cash.balance >= 0, Cash.balance <= cap), id="within")],
        explore_states=[Cash.balance >= 0, Cash.balance <= cap, Cash.pnl >= -cap, Cash.pnl <= cap],
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_settlement_at_full_cap_decides_on_bdd(wrapped):
    result = validate_spec(settlement(101_000, wrapped), fast=True, max_states=2048)
    (within,) = result.invariant_results
    assert result.verdict is Verdict.PASS
    assert within.backend == "bdd"
    assert within.states_explored == 203 * 405 * 2


@pytest.mark.parametrize("wrapped", [False, True])
def test_settlement_agrees_with_complete_stock(wrapped):
    spec = settlement(1500, wrapped)
    results = [
        validate_spec(spec, **options) for options in ({}, {"sliced": False}, {"fast": True})
    ]
    for result in results:
        (within,) = result.invariant_results
        assert result.verdict is Verdict.PASS
        # The sliced stock check projects out the unused flag in the direct sum.
        assert within.states_explored == 4 * 7 * (1 if result is results[0] and not wrapped else 2)
    assert results[-1].invariant_results[0].backend == "bdd"


@pytest.mark.parametrize("options", [{}, {"sliced": False}, {"fast": True}])
@pytest.mark.parametrize("bad_post", [False, True])
def test_conditional_assignment_filters_after_business_checks(options, bad_post):
    class Settlement(Entity):
        balance: int = 500
        pnl: int = 500
        blocked: bool = False
        settled: bool = False

    block = Action(
        id="block",
        effect=[Set(Settlement.blocked, True)],
        pre=[Settlement.settled == False],  # noqa: E712
    )
    raise_pnl = Action(id="raise_pnl", effect=[Set(Settlement.pnl, 1000)])
    settle = Action(
        id="settle",
        effect=[
            Set(
                Settlement.balance,
                If(Settlement.blocked, Settlement.balance, Settlement.balance + Settlement.pnl),
            ),
            Set(Settlement.settled, True),
        ],
        post=[Settlement.balance <= 1000] if bad_post else [],
    )
    spec = Spec(
        id="branches",
        name="Settlement branches",
        actions=[block, raise_pnl, settle],
        explore_states=[Settlement.balance <= 1000],
        queries=[
            Reachable(And(Settlement.settled, Settlement.balance == 1000), id="paid"),
            Reachable(And(Settlement.settled, Settlement.balance == 500), id="blocked"),
            Unreachable(Settlement.balance > 1000, id="outside"),
        ],
    )
    result = validate_spec(spec, **options)
    paid, blocked, outside = result.query_results
    assert paid.trace == ["settle"]
    assert blocked.trace == ["block", "settle"]
    assert outside.status == "PASS"
    if options.get("fast"):
        assert all(query.backend == "bdd" for query in result.query_results)
    defects = {(finding.code, finding.location) for finding in result.exploration_findings}
    if bad_post:
        assert result.verdict is Verdict.FAIL
        assert (Code.POSTCONDITION_VIOLATED, "action:settle") in defects
    else:
        assert result.verdict is Verdict.PASS
        assert not defects
