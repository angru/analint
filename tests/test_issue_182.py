import operator

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    AlwaysHolds,
    And,
    Entity,
    Expect,
    Implies,
    Not,
    Or,
    Reachable,
    Scenario,
    Set,
    Spec,
)
from analint.backends.tla import Target, export_tla
from analint.backends.tlc import TlcUnavailable, find_tlc, run_tlc
from analint.cli import app
from analint.reporter.base import Code
from analint.validator.engine import validate_spec
from analint.validator.explorer import build_canonical_initials


class Market(Entity):
    closed: bool = False


def test_boolean_literal_in_guard(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Action, Entity, Not, Or, Spec\n"
        "class Market(Entity):\n"
        "    closed: bool = False\n"
        "trade = Action(pre=[Or(Not(Market.closed), False)])\n"
        "spec = Spec(id='sample', name='Boolean literal in guard', actions=[trade])\n"
    )
    runner = CliRunner()
    checked = runner.invoke(app, ["check", str(entry)])
    assert checked.exit_code == 0, checked.output
    shown = runner.invoke(app, ["show", "action", "trade", "-p", str(entry)])
    assert shown.exit_code == 0, shown.output
    assert "OR(NOT(Market.closed == True), False)" in shown.output


def _market_spec():
    close = Action(
        id="close",
        pre=[And(True, Or(Not(Market.closed), False), Implies(True, Not(False)))],
        effect=[Set(Market.closed, True)],
    )
    return Spec(
        id="market",
        name="Market",
        actions=[close],
        scenarios=[
            Scenario(id="open", action=close, given=[Market()]),
            Scenario(id="closed", action=close, given=[Market(closed=True)], expected=Expect.FAIL),
        ],
        queries=[Reachable(Or(False, Market.closed), id="closed_reachable")],
    )


@pytest.mark.parametrize("mode", ["sliced", "whole", "fast"])
def test_literal_guards_and_reachability(mode):
    result = validate_spec(_market_spec(), sliced=mode != "whole", fast=mode == "fast")
    assert result.verdict == "PASS", result
    [query] = result.query_results
    assert query.states_explored == 2
    if mode == "fast":
        assert query.backend == "bdd"


def test_tlc_literal_guards_and_reachability():
    try:
        find_tlc()
    except TlcUnavailable as exc:
        pytest.skip(str(exc))
    spec = _market_spec()
    roots, _ = build_canonical_initials(spec)
    assert roots is not None
    export = export_tla(spec, roots, target=Target("always", Or(True, Market.closed)))
    result = run_tlc(export, timeout=30)
    assert result.status == "ok", result.output
    assert result.distinct_states == 2


class Quote(Entity):
    units: int = 0


@pytest.mark.parametrize("mode", ["sliced", "whole", "fast"])
def test_literals_preserve_short_circuit_order(mode):
    bad = 1 // Quote.units > 0
    spec = Spec(
        id="short_circuit",
        name="Short circuit",
        actions=[Action(id="noop")],
        queries=[
            AlwaysHolds(Or(True, bad), id="skip_or"),
            AlwaysHolds(Not(And(False, bad)), id="skip_and"),
            AlwaysHolds(Implies(False, bad), id="skip_implies"),
            AlwaysHolds(Or(bad, True), id="error_or"),
            AlwaysHolds(And(bad, False), id="error_and"),
            AlwaysHolds(Implies(bad, True), id="error_implies"),
            AlwaysHolds(And(False, bad), id="ordinary_false"),
        ],
    )
    result = validate_spec(spec, sliced=mode != "whole", fast=mode == "fast")
    queries = {query.query_id: query for query in result.query_results}
    for query_id in ("skip_or", "skip_and", "skip_implies"):
        assert queries[query_id].status == "PASS"
    for query_id in ("error_or", "error_and", "error_implies"):
        query = queries[query_id]
        assert query.status == "FAIL"
        assert any(f.code == Code.QUERY_EVALUATION_ERROR for f in query.findings)
    ordinary = queries["ordinary_false"]
    assert ordinary.status == "FAIL"
    assert all(f.code != Code.QUERY_EVALUATION_ERROR for f in ordinary.findings)
    if mode == "fast":
        assert {query.backend for query in queries.values()} == {"bdd"}


def test_non_boolean_operand_still_rejected_even_when_skipped():
    action = Action(id="trade", pre=[Or(True, 1)])  # type: ignore[arg-type]
    spec = Spec(id="invalid", name="Invalid operand", actions=[action])
    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert any("is not a predicate" in f.message for f in result.structural_findings)


@pytest.mark.parametrize("coerce", [bool, operator.not_])
def test_python_truth_coercion_still_rejected(coerce):
    with pytest.raises(TypeError, match="no Python truth value"):
        Or(coerce(Market.closed == False), True)  # noqa: E712
