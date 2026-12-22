"""Enabled exposes its business inputs to property applicability."""

from enum import Enum

import pytest

from analint import (
    Action,
    AlwaysHolds,
    And,
    Create,
    Enabled,
    Entity,
    Field,
    If,
    Implies,
    Invariant,
    Lifecycle,
    NoDeadEnd,
    Not,
    Present,
    Scenario,
    Scope,
    Set,
    Spec,
)
from analint.backends.tla import Target, export_tla
from analint.backends.tlc import TlcUnavailable, find_tlc, run_tlc
from analint.query import describe
from analint.reporter.base import Code
from analint.validator.enabled import lower_enabled
from analint.validator.engine import validate_spec
from analint.validator.engine_lock import _key
from analint.validator.engine_routes import Preference, Route
from analint.validator.exploration_cache import _canon, digest
from analint.validator.explorer import build_canonical_initials
from analint.validator.slicing import PRESENT, SliceAnalysis, _pred_vars
from analint.validator.structural import _collect_field_refs


class Market(Entity):
    priced: bool = False


class Client(Entity):
    open: bool = True


@pytest.mark.parametrize("with_client", [False, True])
def test_enabled_invariant_on_partial_scenario(with_client):
    entry = Action(id="entry", pre=[Client.open])
    close_quote = Action(id="close_quote", effect=[Set(Market.priced, False)])
    probe = Invariant(Not(And(Enabled(entry), Market.priced)), id="probe")
    partial = Scenario(
        id="partial",
        action=close_quote,
        given=[Market(priced=with_client), *([Client()] if with_client else [])],
    )
    spec = Spec(
        id="enabled_fixture",
        name="Enabled fixture",
        entities=[Market, Client],
        actions=[entry, close_quote],
        invariants=[probe],
        scenarios=[partial],
    )

    result = validate_spec(spec, scenario_ids=["partial"])

    [checked] = result.scenario_results
    assert checked.passed is not with_client
    assert {finding.code for finding in checked.findings} == (
        {Code.INVARIANT_VIOLATED} if with_client else set()
    )


class Status(Enum):
    OPEN = "open"
    CLOSED = "closed"


class Wallet(Entity):
    amount: int = Field(0, ge=0, le=1)
    status: Status = Lifecycle(initial=Status.OPEN, terminal=[Status.CLOSED])


class Quote(Entity):
    amount: int = 1


def test_applicability_slice_show_cache_and_lock_share_the_lowered_reads():
    entry = Action(
        id="entry",
        pre=[Market.priced],
        effect=[Set(Wallet.amount, If(Client.open, 1, Quote.amount))],
        post=[Wallet.amount == 1],
    )
    probe = Invariant(Not(Enabled(entry)), id="probe")
    spec = Spec(id="reads", name="Enabled reads", actions=[entry], invariants=[probe])
    spec.close_references()

    lowered = lower_enabled(probe.expression.expr)
    reads = set()
    _pred_vars(lowered, reads)
    assert {
        (ref.entity_cls, ref.field_name) for ref in _collect_field_refs(probe.expression, {})
    } == reads - {(owner, member) for owner, member in reads if member == PRESENT}
    assert {(Market, "priced"), (Client, "open"), (Quote, "amount"), (Wallet, "status")} <= reads
    assert describe(spec, "invariant", "probe")["entities"] == [
        "Client",
        "Market",
        "Quote",
        "Wallet",
    ]
    assert _canon(probe.expression.expr, {}) == ["enabled", _canon(lowered, {})]

    roots, error = build_canonical_initials(spec)
    assert error is None
    route = Route(Preference("bdd"), "test")

    def keys():
        analysis = SliceAnalysis(spec)
        piece = analysis.invariant_slice(probe, roots)
        return digest(spec, roots, 100, None)[0], _key(probe, route, analysis, piece, roots, 100)

    cache_before, lock_before = keys()
    entry.effect = [Set(Wallet.amount, 1)]
    assert {ref.entity_cls for ref in _collect_field_refs(probe.expression, {})} == {Market, Wallet}
    cache_after, lock_after = keys()
    assert cache_after != cache_before
    assert lock_after != lock_before


def scoped_probe(guard):
    quotes = Scope(Quote, keys=["one"], initially_present=False)
    one = quotes["one"]
    entry = Action(id="entry", pre=[Present(one), one.amount == 1])
    create = Action(id="create", effect=[Create(one)])
    # And requires the slot immediately. Implies checks the probe after creation.
    inv = Invariant(guard(Present(one), Not(Enabled(entry))), id="probe")
    spec = Spec(
        id="scoped_probe",
        name="Scoped probe",
        actions=[entry, create],
        invariants=[inv],
        queries=[
            AlwaysHolds(Not(And(Enabled(entry), Not(Present(one)))), id="safe"),
            NoDeadEnd(Present(one), where=Enabled(entry), id="can_recover"),
        ],
    )
    return spec, inv


@pytest.mark.parametrize("mode", ["sliced", "whole", "bdd"])
@pytest.mark.parametrize("guard,trace", [(And, []), (Implies, ["create"])])
def test_scoped_enabled_invariant_and_queries(mode, guard, trace):
    spec, _ = scoped_probe(guard)
    result = validate_spec(spec, sliced=mode != "whole", fast=mode == "bdd")

    [checked] = result.invariant_results
    assert checked.status == "FAIL"
    assert checked.trace == trace
    assert {query.query_id: query.status for query in result.query_results} == {
        "safe": "PASS",
        "can_recover": "PASS",
    }
    if mode == "bdd":
        assert checked.backend == "bdd"


@pytest.mark.parametrize("guard,trace", [(And, []), (Implies, ["create"])])
def test_tlc_enabled_invariant_respects_presence_guard(guard, trace):
    try:
        find_tlc()
    except TlcUnavailable as exc:
        pytest.skip(str(exc))
    spec, inv = scoped_probe(guard)
    spec.close_references()
    roots, error = build_canonical_initials(spec)
    assert error is None

    result = run_tlc(export_tla(spec, roots, target=Target("holds", inv.expression)))

    assert result.status == "violation"
    assert result.violated == "Target"
    assert result.trace == trace
