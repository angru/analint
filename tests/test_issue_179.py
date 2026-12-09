"""Correlated numeric updates must retain exact reachability in FAST."""

from random import Random

import pytest

from analint import (
    Action,
    Add,
    DeadActions,
    Entity,
    Field,
    If,
    Reachable,
    Spec,
    Subtract,
)
from analint.backends.fast.graph import Graph
from analint.backends.fast.native import Unsupported, load
from analint.validator.engine import validate_spec
from analint.validator.explorer import decode_state, explore


class Wallet(Entity):
    cash: int = Field(0, ge=0, le=10)
    restricted: int = 0


def deposit(step=1, share=1, cap=10):
    return Action(
        id="deposit",
        pre=[Wallet.cash < cap],
        effect=[Add(Wallet.cash, step), Add(Wallet.restricted, share)],
    )


@pytest.mark.parametrize(("fast", "sliced"), [(False, False), (False, True), (True, True)])
def test_guarded_deposit_coverage(fast, sliced):
    spec = Spec(
        id="wallet",
        name="Correlated balances",
        actions=[deposit()],
        queries=[DeadActions(id="coverage")],
    )

    result = validate_spec(spec, fast=fast, sliced=sliced, checks=["coverage"])

    [coverage] = result.query_results
    assert result.verdict == coverage.status == "PASS"
    assert coverage.states_explored == 11
    if fast:
        assert coverage.backend == "bdd"


@pytest.mark.parametrize("seed", range(16))
def test_deposit_states_and_witnesses_match_stock(seed):
    random = Random(seed)
    step = random.randint(1, 3)
    share = random.choice([-3, -2, -1, 1, 2, 3])
    cap = random.randint(2, 10 - step + 1)
    roots = [
        {Wallet: Wallet(cash=0, restricted=random.randint(-10, 10))},
        {Wallet: Wallet(cash=1, restricted=random.randint(-10, 10))},
    ]
    spec = Spec(id="wallet", name="Correlated balances", actions=[deposit(step, share, cap)])

    stock = explore(spec, roots, 100)
    graph = Graph(load(), spec, roots, [1, 2])

    assert not stock.capped and not stock.findings
    assert graph.bdd.cardinality(graph.reached) == stock.state_count
    for key in stock.keys:
        target = graph.encode(decode_state(key))
        assert graph.bdd.both(graph.reached, target)
        assert graph.witness(target).trace == stock.trace_to(key)


def test_unbounded_independent_writer_still_refuses_bdd():
    grow = Action(id="grow", effect=[Add(Wallet.restricted, 1)])
    spec = Spec(id="wallet", name="Unbounded balances", actions=[deposit(), grow])

    with pytest.raises(Unsupported, match="small finite domain for restricted"):
        Graph(load(), spec, [{Wallet: Wallet()}], [1])


def test_defect_at_correlated_balance_still_fails():
    defective = Action(
        id="defective",
        pre=[Wallet.restricted == 10],
        post=[Wallet.cash < 10],
    )
    spec = Spec(
        id="wallet",
        name="Correlated balances with a defect",
        actions=[deposit(), defective],
        queries=[Reachable(Wallet.restricted == 10, id="at_limit")],
    )

    for fast in (False, True):
        result = validate_spec(spec, fast=fast)
        assert result.verdict == "FAIL"
        assert any(
            finding.code == "transition.postcondition_violated"
            and finding.location == "action:defective"
            for finding in result.exploration_findings
        )


def test_guarded_closes_and_matched_volume():
    class Hedge(Entity):
        buy: int = 0
        sell: int = 0
        close_size: int = Field(5, values=[5, 10])

    matched = If(Hedge.buy <= Hedge.sell, Hedge.buy, Hedge.sell)
    spec = Spec(
        id="hedge",
        name="Staggered closes",
        actions=[
            Action(
                id="close_sell",
                pre=[Hedge.sell >= Hedge.close_size],
                effect=[Subtract(Hedge.sell, Hedge.close_size)],
            ),
            Action(
                id="close_by",
                pre=[Hedge.buy > 0, Hedge.sell > 0],
                effect=[Subtract(Hedge.buy, matched), Subtract(Hedge.sell, matched)],
            ),
        ],
    )
    roots = [
        {Hedge: Hedge(buy=10, sell=10, close_size=5)},
        {Hedge: Hedge(buy=5, sell=10, close_size=10)},
    ]

    stock = explore(spec, roots, 100)
    graph = Graph(load(), spec, roots, [1, 2])

    assert stock.fired == {"close_sell", "close_by"}
    assert not stock.capped and not stock.findings
    assert graph.bdd.cardinality(graph.reached) == stock.state_count
    for key in stock.keys:
        assert graph.bdd.both(graph.reached, graph.encode(decode_state(key)))
