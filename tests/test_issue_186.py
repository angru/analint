# ty: ignore[invalid-argument-type, invalid-assignment, unsupported-operator]
"""BDD conditional effect domains, including the stock semantics they preserve."""

from random import Random

import pytest

from analint import (
    Action,
    AlwaysHolds,
    Create,
    Entity,
    If,
    Initial,
    Invariant,
    Param,
    Present,
    Scope,
    Set,
    Spec,
)
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Wallet(Entity):
    cash: int = 0
    pnl: int = 0
    supplied: int = 0


@pytest.mark.parametrize("arithmetic", [False, True])
@pytest.mark.parametrize("mode", ["sliced", "whole", "bdd"])
def test_fixed_selector_keeps_cash_finite(arithmetic, mode):
    tick = Param("tick", 0, 1, 2)
    if arithmetic:
        cash_after = Wallet.cash + Wallet.supplied * Wallet.pnl
    else:
        cash_after = If(Wallet.supplied == 1, Wallet.cash + Wallet.pnl, Wallet.cash)
    spec = Spec(
        id="sample",
        name="Inference for unreachable effect arm",
        actions=[
            Action(id="change_pnl", params=[tick], effect=[Set(Wallet.pnl, tick)]),
            Action(id="settle", effect=[Set(Wallet.cash, cash_after)]),
        ],
        invariants=[Invariant(Wallet.cash >= 0, id="nonnegative")],
    )
    result = validate_spec(spec, checks=["nonnegative"], sliced=mode != "whole", fast=mode == "bdd")
    assert result.verdict == "PASS"
    (invariant,) = result.invariant_results
    assert invariant.states_explored == 3
    if mode == "bdd":
        assert invariant.backend == "bdd"


@pytest.mark.parametrize("failure", ["condition", "selected_arm", "unselected_arm"])
def test_conditional_effect_preserves_lazy_errors(failure):
    invalid = Wallet.cash // Wallet.supplied
    condition = invalid == 0 if failure == "condition" else failure == "unselected_arm"
    spec = Spec(
        id="lazy_effect",
        name="Lazy effect",
        actions=[Action(id="settle", effect=[Set(Wallet.cash, 1 + If(condition, 0, invalid))])],
        invariants=[Invariant(Wallet.cash >= 0, id="nonnegative")],
    )
    for fast in (False, True):
        result = validate_spec(spec, fast=fast)
        if failure == "unselected_arm":
            assert result.verdict == "PASS"
            if fast:
                assert result.invariant_results[0].backend == "bdd"
        else:
            assert result.verdict == "FAIL"
            assert any(f.code == Code.EVALUATION_ERROR for f in result.exploration_findings)


@pytest.mark.parametrize("create", [False, True])
def test_scoped_presence_is_fixed_only_without_a_writer(create):
    class Supply(Entity):
        value: int = 1

    supplies = Scope(Supply, keys=["main"], initially_present=False, id="supplies")
    (supply,) = supplies
    actions = [
        Action(id="settle", effect=[Set(Wallet.cash, If(Present(supply), 0 - supply.value, 0))])
    ]
    if create:
        actions.insert(0, Action(id="supply", effect=[Create(supply)]))
    spec = Spec(
        id="presence",
        name="Presence",
        scopes=[supplies],
        actions=actions,
        invariants=[Invariant(Wallet.cash >= 0, id="nonnegative")],
    )
    stock, fast = (
        validate_spec(spec, fast=enabled).invariant_results[0] for enabled in (False, True)
    )
    assert fast.backend == "bdd"
    assert fast.status == stock.status == ("FAIL" if create else "PASS")
    assert fast.states_explored == stock.states_explored
    assert fast.trace == stock.trace == (["supply", "settle"] if create else None)


@pytest.mark.parametrize("seed", range(24))
def test_random_conditional_effects_match_stock(seed):
    rng = Random(seed)
    # One nonzero P/L per model keeps any counterexample path unique.
    tick = Param("tick", 0, rng.choice([-3, -2, -1, 1, 2, 3]))
    supplied = rng.choice([0, 1])
    actions = [
        Action(id="change_pnl", params=[tick], effect=[Set(Wallet.pnl, tick)]),
        Action(
            id="settle",
            pre=[Wallet.cash == 0],
            effect=[Set(Wallet.cash, If(Wallet.supplied == 1, Wallet.cash + Wallet.pnl, 0))],
        ),
    ]
    queries = [AlwaysHolds(Wallet.cash >= 0, id="canonical_check")]
    if seed % 3 == 1:
        actions.append(Action(id="supply", effect=[Set(Wallet.supplied, 1 - supplied)]))
    elif seed % 3 == 2:
        # A graph with both values must not reuse inference from a fixed root.
        queries.append(
            AlwaysHolds(
                Wallet.cash >= 0,
                given_any=[[Wallet(supplied=0)], [Wallet(supplied=1)]],
                id="both_roots",
            )
        )
    spec = Spec(
        id="differential",
        name="Conditional effect differential",
        initial=Initial(given=[Wallet(supplied=supplied)]),
        actions=actions,
        queries=queries,
    )
    stock, fast = (validate_spec(spec, fast=enabled) for enabled in (False, True))
    assert fast.verdict == stock.verdict
    for want, got in zip(stock.query_results, fast.query_results, strict=True):
        assert got.backend == "bdd"
        assert (got.status, got.states_explored) == (want.status, want.states_explored)
        if seed % 3 != 1:
            assert got.trace == want.trace
