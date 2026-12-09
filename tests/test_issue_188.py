# ty: ignore[invalid-argument-type, invalid-assignment, unsupported-operator]
"""Equivalent flat-entry guards and exact short symbolic witnesses (#188)."""

from random import Random

import pytest

from analint import Action, Entity, Field, Not, Reachable, Set, Spec, Subtract
from analint.backends.fast.graph import Graph
from analint.backends.fast.native import BDD, load
from analint.validator.engine import validate_spec


class Account(Entity):
    equity: int = Field(10, ge=0, le=10)
    used_margin: int = Field(0, ge=0, le=2)
    opened: bool = False
    terminated: bool = False


def model(
    *, use_equity, threshold=2, margin=2, withdrawal=1, initial_equity=10, goal="termination"
):
    available = Account.equity if use_equity else Account.equity - Account.used_margin
    open_trade = Action(
        id="open_trade",
        pre=[Not(Account.opened), Account.used_margin == 0, available >= threshold],
        effect=[Set(Account.opened, True), Set(Account.used_margin, margin)],
    )
    close = Action(
        id="close",
        pre=[Account.opened],
        effect=[Set(Account.opened, False), Set(Account.used_margin, 0)],
    )
    withdraw = Action(
        id="withdraw",
        pre=[Not(Account.opened), Account.equity >= withdrawal],
        effect=[Subtract(Account.equity, withdrawal)],
    )
    terminate = Action(
        id="terminate",
        pre=[Account.equity == 0, Not(Account.opened)],
        effect=[Set(Account.terminated, True)],
    )
    query = Reachable(
        Account.terminated if goal == "termination" else Account.opened,
        id=goal,
        given=[Account(equity=initial_equity)],
    )
    return Spec(
        id="sample",
        name="Flat entry guard",
        actions=[open_trade, close, withdraw, terminate],
        queries=[query],
    )


@pytest.mark.parametrize("use_equity", [False, True])
@pytest.mark.parametrize("mode", ["stock", "whole", "bdd"])
def test_equivalent_opening_guards_reach_termination(use_equity, mode):
    result = validate_spec(model(use_equity=use_equity), sliced=mode != "whole", fast=mode == "bdd")
    [query] = result.query_results
    assert (query.status, query.states_explored) == ("PASS", 12 if mode == "stock" else 21)
    assert query.trace == ["withdraw"] * 10 + ["terminate"]
    if mode == "bdd":
        assert query.backend == "bdd"


@pytest.mark.parametrize("use_equity", [False, True])
def test_one_edge_witness_avoids_restricting_event_relations(monkeypatch, use_equity):
    events = Graph._events

    def check_events(graph, *args, witness=False, **kwargs):
        assert not witness
        return events(graph, *args, **kwargs)

    monkeypatch.setattr(Graph, "_events", check_events)
    spec = model(use_equity=use_equity, goal="opening")
    [query] = validate_spec(spec, fast=True, checks=["opening"]).query_results
    assert (query.status, query.backend, query.trace) == ("PASS", "bdd", ["open_trade"])


def test_ambiguous_one_edge_witness_keeps_existing_event_order(monkeypatch):
    spec = model(use_equity=True, goal="opening")
    spec.actions.append(
        Action(
            id="also_open",
            pre=[Not(Account.opened), Account.equity == 10],
            effect=[Set(Account.opened, True), Set(Account.used_margin, 2)],
        )
    )
    standard = validate_spec(spec, fast=True, checks=["opening"]).query_results[0]
    monkeypatch.setattr(Graph, "_one_edge_witness", lambda *args: None)
    original_order = validate_spec(spec, fast=True, checks=["opening"]).query_results[0]
    assert standard.backend == original_order.backend == "bdd"
    assert standard.trace == original_order.trace
    assert standard.witness_key == original_order.witness_key


@pytest.mark.parametrize("use_equity", [False, True])
def test_impossible_opening_stays_unreachable(use_equity):
    spec = model(use_equity=use_equity, threshold=11, goal="opening")
    [query] = validate_spec(spec, fast=True, checks=["opening"]).query_results
    assert (query.status, query.backend) == ("FAIL", "bdd")
    assert not query.trace


def test_random_flat_entry_guards_against_stock():
    random = Random(188)
    for _ in range(24):
        args = {
            "threshold": random.randint(0, 12),
            "margin": random.randint(1, 2),
            "withdrawal": random.randint(1, 4),
            "initial_equity": random.randint(1, 10),
            "goal": random.choice(["termination", "opening"]),
        }
        stock = validate_spec(model(use_equity=False, **args), sliced=False).query_results[0]
        counts = set()
        for use_equity in (False, True):
            [symbolic] = validate_spec(
                model(use_equity=use_equity, **args), fast=True
            ).query_results
            assert symbolic.backend == "bdd"
            assert (symbolic.status, symbolic.trace) == (stock.status, stock.trace)
            counts.add(symbolic.states_explored)
        assert len(counts) == 1
        if args["goal"] == "termination":
            assert counts == {stock.states_explored}


def test_native_intersection_matches_conjunction():
    bdd = BDD(load(), 4)
    x, y, z, w = (bdd.var(2 * i) for i in range(4))
    expressions = (0, 1, x, x ^ 1, bdd.both(x, y), bdd.either(z, w), bdd.ite(x, y, w))
    for left in expressions:
        for right in expressions:
            for other in (right, right ^ 1):
                assert bdd.intersects(left, other) == bool(bdd.both(left, other))
