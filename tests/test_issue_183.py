"""Change-rule coverage for separate immutable input lattices."""

import sys
from random import Random

import pytest

from analint import Action, Add, Entity, Field, Implies, Old, Reachable, Set, Spec
from analint.backends.fast import circuits, graph
from analint.reporter.base import Code, Severity
from analint.validator.engine import validate_spec


def _queries(result):
    return [(q.status, q.states_explored, q.trace) for q in result.query_results]


def _findings(result, code):
    return [f for f in result.exploration_findings if f.code == code]


@pytest.mark.parametrize(("fee", "count", "engine"), [(500, 11, "bdd"), (3, 1667, "stock")])
def test_issue_reproduction(fee, count, engine, monkeypatch):
    # Keep the BDD-to-stock comparison independent of the optional SMT solver.
    monkeypatch.setitem(sys.modules, "analint.backends.fast.smt_relation", None)

    class Wallet(Entity):
        cash: int = Field(0, ge=0, le=5000)
        fee: int = 500

    credit = Action(
        id="credit",
        pre=[Wallet.cash + Wallet.fee <= 5000],
        effect=[Add(Wallet.cash, Wallet.fee)],
        ensures=[Wallet.cash == Old(Wallet.cash) + Old(Wallet.fee)],
    )
    funded = Reachable(Wallet.cash > 0, id="funded", given=[Wallet(fee=fee)])
    spec = Spec(id="sample", name="Mixed immutable fee roots", actions=[credit], queries=[funded])
    results = [
        validate_spec(spec, sliced=False),
        validate_spec(spec),
        validate_spec(spec, fast=True),
    ]
    for result in results:
        assert result.verdict == "PASS"
        assert _queries(result) == [("PASS", count, ["credit"])]
    fast = results[-1]
    assert fast.query_results[0].backend == engine
    notices = _findings(fast, Code.FAST_ENSURE_FALLBACK)
    if fee == 500:
        assert not notices
    else:
        [notice] = notices
        assert notice.location == "action:credit"
        assert notice.severity == Severity.INFO
        assert "query:funded: ensures #1 using stock:" in notice.message
        assert "small finite domain for cash" in notice.message


def _model(steps, bound, *, bad=None, undefined=None, mutable=False):
    class Wallet(Entity):
        cash: int = Field(0, ge=0, le=bound)
        fee: int = bound + 1

    rule = Wallet.cash == Old(Wallet.cash) + Old(Wallet.fee)
    if bad is not None:
        rule = Implies(Old(Wallet.fee) == bad, Wallet.cash == Old(Wallet.cash))
    if undefined is not None:
        rule = Implies(Old(Wallet.fee) == undefined, Wallet.cash // Old(Wallet.cash) > 0)
    credit = Action(
        id="credit",
        pre=[Wallet.cash + Wallet.fee <= bound],
        effect=[Add(Wallet.cash, Wallet.fee)],
        ensures=[rule],
    )
    actions = [credit]
    if mutable:
        actions.append(
            Action(
                id="change_fee", pre=[Wallet.fee == steps[0]], effect=[Set(Wallet.fee, steps[1])]
            )
        )
    funded = Reachable(Wallet.fee > 0, id="funded", given_any=[[Wallet(fee=s)] for s in steps])
    return Spec(id="lattices", name="Separate fee lattices", actions=actions, queries=[funded])


def test_immutable_partitions_keep_change_rule_symbolic_at_tiny_stock_budget():
    # 1001 and 910 cash values fit separately. Their union exceeds the domain cap.
    spec = _model([10, 11], 10_000)
    fast = validate_spec(spec, fast=True, max_states=1)
    assert fast.verdict == "PASS"
    assert not _findings(fast, Code.FAST_ENSURE_FALLBACK)
    assert not _findings(fast, Code.ENSURE_NOT_CHECKED)


@pytest.fixture
def small_domains(monkeypatch):
    monkeypatch.setattr(circuits, "DOMAIN_LIMIT", 8)
    monkeypatch.setattr(graph, "DOMAIN_LIMIT", 8)


@pytest.mark.usefixtures("small_domains")
def test_immutable_partitions_match_stock_on_seeded_lattices():
    rng = Random(183)
    for _ in range(12):
        step = rng.randrange(2, 8)
        steps = rng.sample([step, step + 1], 2)
        bound = 7 * step
        bad = rng.choice([None, *steps])
        spec = _model(steps, bound, bad=bad)
        stock = validate_spec(spec)
        fast = validate_spec(spec, fast=True)
        assert fast.verdict == stock.verdict == ("PASS" if bad is None else "FAIL")
        assert _queries(fast) == _queries(stock)
        assert not _findings(fast, Code.FAST_ENSURE_FALLBACK)
        assert _findings(fast, Code.ENSURE_VIOLATED) == _findings(stock, Code.ENSURE_VIOLATED)


@pytest.mark.usefixtures("small_domains")
def test_partition_error_uses_original_root_number_after_projection():
    spec = _model([2, 2, 3], 14, undefined=3)
    fast = validate_spec(spec, fast=True, max_states=1)
    assert fast.verdict == "FAIL"
    assert not _findings(fast, Code.FAST_ENSURE_FALLBACK)
    [error] = _findings(fast, Code.ENSURE_EVALUATION_ERROR)
    assert "query:funded:" in error.message
    assert "init #3 ⊢ credit" in error.message


@pytest.mark.usefixtures("small_domains")
@pytest.mark.parametrize(("steps", "mutable"), [([2, 3], True), ([1, 3], False)])
def test_mutable_input_or_oversize_partition_retains_stock_fallback(steps, mutable):
    spec = _model(steps, 14, mutable=mutable)
    fast = validate_spec(spec, fast=True, max_states=1)
    assert fast.verdict == "INCONCLUSIVE"
    [notice] = _findings(fast, Code.FAST_ENSURE_FALLBACK)
    assert notice.location == "action:credit"
    assert "query:funded: ensures #1 using stock:" in notice.message
    assert _findings(fast, Code.ENSURE_NOT_CHECKED)


@pytest.mark.usefixtures("small_domains")
def test_oversize_partition_cannot_hide_a_replayed_violation():
    spec = _model([1, 3], 14, bad=3)
    fast = validate_spec(spec, fast=True, max_states=1)
    assert fast.verdict == "FAIL"
    assert _findings(fast, Code.FAST_ENSURE_FALLBACK)
    assert _findings(fast, Code.ENSURE_NOT_CHECKED)
    [violation] = _findings(fast, Code.ENSURE_VIOLATED)
    assert "init #2 ⊢ credit" in violation.message
