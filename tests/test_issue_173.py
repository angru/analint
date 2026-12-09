import json

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    Assert,
    Delete,
    Emitted,
    Entity,
    Event,
    Flow,
    Invariant,
    Not,
    Present,
    Refused,
    Scope,
    Spec,
)
from analint.cli import app
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


@pytest.mark.parametrize("flags", [[], ["--no-slice"], ["--fast"], ["--tlc"]])
def test_refusal_uses_state_reached_by_earlier_steps(tmp_path, flags):
    entry = tmp_path / "spec.py"
    entry.write_text(
        """\
from analint import Action, Assert, Emitted, Entity, Event, Flow, Not, Refused, Set, Spec

class Market(Entity):
    closed: bool = False

class Reopened(Event):
    pass

close = Action(effect=[Set(Market.closed, True)])
trade = Action(pre=[Not(Market.closed)])
reopen = Action(pre=[Market.closed], effect=[Set(Market.closed, False)], emits=[Reopened])
journey = Flow(given=[Market()], steps=[
    close, Refused(trade), Assert(Market.closed), reopen, Assert(Not(Market.closed)),
    Emitted(Reopened),
])
spec = Spec(id="sample", name="Expected flow refusal", actions=[close, trade, reopen], flows=[journey])
""",
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(app, ["check", str(entry), "-f", "json", *flags])
    assert result.exit_code == 0, result.output
    flow = json.loads(result.output)["flows"][0]
    assert flow["passed"]
    assert flow["trace"] == ["close", "reopen"]
    assert flow["actions_run"] == 2
    assert len(flow["findings"]) == 1
    assert flow["findings"][0]["expected"] is True
    assert "PRE failed" in flow["findings"][0]["message"]

    shown = runner.invoke(app, ["show", "flow", "journey", "-p", str(entry)])
    assert shown.exit_code == 0, shown.output
    assert "refused: trade" in shown.output
    shown = runner.invoke(app, ["show", "action", "trade", "-p", str(entry)])
    assert shown.exit_code == 0, shown.output
    assert "journey" in shown.output
    affected = runner.invoke(app, ["affects", "trade", "-p", str(entry)])
    assert affected.exit_code == 0, affected.output
    assert "journey" in affected.output


class Market(Entity):
    closed: bool = False


class Ticket(Event):
    pass


trade = Action(id="trade", pre=[Not(Market.closed)], emits=[Ticket])


@pytest.mark.parametrize(
    ("given", "outcome"),
    [([Market()], "accepted"), ([], "defect")],
)
def test_acceptance_and_evaluation_error_fail_the_refusal(given, outcome):
    flow = Flow(id="journey", given=given, steps=[Refused(trade)])
    result = validate_spec(Spec(id="sample", name="Market", actions=[trade], flows=[flow]))
    (journey,) = result.flow_results
    assert result.verdict == "FAIL"
    assert not journey.passed
    assert not any(f.expected for f in journey.findings)
    assert journey.findings[-1].code is Code.FLOW_NOT_REJECTED
    assert f"got {outcome}" in journey.findings[-1].message
    if outcome == "defect":
        assert any("Market" in f.message for f in journey.findings[:-1])


def test_refusal_does_not_emit_or_hide_a_later_failed_checkpoint():
    flow = Flow(id="journey", given=[Market(closed=True)], steps=[Refused(trade), Emitted(Ticket)])
    result = validate_spec(Spec(id="sample", name="Market", actions=[trade], flows=[flow]))
    (journey,) = result.flow_results
    assert not journey.passed
    assert journey.actions_run == 0
    rejection, failure = journey.findings
    assert rejection.expected
    assert failure.code is Code.CHECKPOINT_EVENT_NOT_EMITTED
    assert not failure.expected


def test_postcondition_defect_is_not_a_refusal():
    broken = Action(id="broken", post=[Market.closed])
    flow = Flow(id="journey", given=[Market()], steps=[Refused(broken)])
    result = validate_spec(Spec(id="sample", name="Market", actions=[broken], flows=[flow]))
    (journey,) = result.flow_results
    assert not journey.passed
    assert [f.code for f in journey.findings] == [
        Code.POSTCONDITION_VIOLATED,
        Code.FLOW_NOT_REJECTED,
    ]
    assert not any(f.expected for f in journey.findings)


def test_presence_guard_is_a_refusal():
    scope = Scope(Market, keys=["main"], id="markets", initially_present=False)
    market = scope["main"]
    remove = Action(id="remove", effect=[Delete(market)])
    flow = Flow(id="journey", given=[], steps=[Refused(remove), Assert(Not(Present(market)))])
    result = validate_spec(Spec(id="sample", name="Market", actions=[remove], flows=[flow]))
    (journey,) = result.flow_results
    assert journey.passed
    (finding,) = journey.findings
    assert finding.code is Code.PRESENCE_REJECTED
    assert finding.expected


def test_illegal_starting_state_cannot_satisfy_refusal():
    flow = Flow(id="journey", given=[Market(closed=True)], steps=[Refused(trade)])
    spec = Spec(
        id="sample",
        name="Market",
        actions=[trade],
        flows=[flow],
        invariants=[Invariant(Not(Market.closed), id="open")],
    )
    (journey,) = validate_spec(spec).flow_results
    assert not journey.passed
    assert journey.findings[-1].code is Code.FLOW_INVARIANT_VIOLATED
    assert not any(f.expected for f in journey.findings)


def test_refusal_must_reference_the_registered_action():
    copy = Action(id=trade.id)
    flow = Flow(id="journey", given=[Market()], steps=[Refused(copy)])
    result = validate_spec(Spec(id="sample", name="Market", actions=[trade], flows=[flow]))
    assert not result.flow_results
    assert any(f.code is Code.STALE_REFERENCE for f in result.structural_findings)


def test_family_description_lists_flows_that_refuse_a_variant():
    from analint import Not, Param, Set
    from analint.query import describe

    class Box(Entity):
        done: bool = False

    p = Param("p", 1, 2)
    settle = Action(
        id="settle",
        params=[p],
        where=[p > 0],
        pre=[Not(Box.done)],
        effect=[Set(Box.done, True)],
    )
    spec = Spec(id="s", name="S", actions=[settle], max_states=50)
    variant = spec.actions[0]
    spec.flows = [
        Flow(id="plain", given=[Box()], steps=[variant]),
        Flow(id="refused", given=[Box(done=True)], steps=[Refused(variant)]),
    ]
    assert describe(spec, "action", "settle")["flows"] == ["plain", "refused"]
