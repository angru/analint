"""Supplied event snapshots are local inputs to scenarios and flows."""

import pytest

from analint import (
    Action,
    Assert,
    Emitted,
    Entity,
    Event,
    Flow,
    Initial,
    Refused,
    Scenario,
    Set,
    Spec,
)
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Request(Event):
    verified: bool


class Sample(Entity):
    blocked: bool = False


block = Action(id="block", pre=[Request.verified], effect=[Set(Sample.blocked, True)])


@pytest.mark.parametrize(
    "options",
    [{}, {"sliced": False}, {"fast": True}, {"tlc": True}],
    ids=["sliced", "no-slice", "fast", "tlc"],
)
def test_flow_and_scenario_accept_the_same_event_input(options):
    given = [Sample(), Request(verified=True)]
    local = Scenario(id="local", action=block, given=given, then=[Sample.blocked])
    journey = Flow(id="journey", given=given, steps=[block, Assert(Sample.blocked)])
    spec = Spec(
        id="sample",
        name="Supplied event in a flow",
        events=[Request],
        actions=[block],
        scenarios=[local],
        flows=[journey],
    )

    result = validate_spec(spec, **options)
    assert result.is_successful, result.structural_findings
    assert result.scenario_results[0].passed
    assert result.flow_results[0].trace == ["block"]
    assert show(spec, "flow", "journey")["given"] == [
        "Sample(blocked=False)",
        "Request(verified=True)",
    ]


def test_supplied_payload_survives_an_emission_of_the_same_type():
    emit = Action(id="emit", emits=[Request(verified=False)])
    flow = Flow(
        id="journey",
        given=[Sample(), Request(verified=True)],
        steps=[emit, Emitted(Request), block, Assert(Sample.blocked)],
    )
    spec = Spec(id="sample", name="Sample", actions=[emit, block], flows=[flow])

    result = validate_spec(spec)
    assert result.is_successful
    assert result.flow_results[0].trace == ["emit", "block"]


@pytest.mark.parametrize(
    ("given", "steps", "expected_code"),
    [
        ([Sample(), Request(verified=False)], [block], Code.PRE_FAILED),
        ([Sample()], [Refused(block)], Code.EVALUATION_ERROR),
        (
            [Sample(), Request(verified=True)],
            [block, Emitted(Request)],
            Code.CHECKPOINT_EVENT_NOT_EMITTED,
        ),
    ],
)
def test_supplied_events_do_not_hide_flow_failures(given, steps, expected_code):
    flow = Flow(id="journey", given=given, steps=steps)
    spec = Spec(id="sample", name="Sample", actions=[block], flows=[flow])

    result = validate_spec(spec)
    assert not result.is_successful
    assert expected_code in {finding.code for finding in result.flow_results[0].findings}


@pytest.mark.parametrize(
    ("entries", "expected_code"),
    [
        ([Request(verified=True), Request(verified=False)], Code.DUPLICATE_GIVEN),
        ([Request], Code.INVALID_ENTRY),
        ([None], Code.INVALID_ENTRY),
    ],
)
def test_flow_and_scenario_reject_the_same_invalid_inputs(entries, expected_code):
    given = [Sample(), *entries]
    local = Scenario(id="local", action=block, given=given)
    journey = Flow(id="journey", given=given, steps=[block])
    spec = Spec(id="sample", name="Sample", actions=[block], scenarios=[local], flows=[journey])

    result = validate_spec(spec)
    assert not result.is_successful
    assert not result.scenario_results and not result.flow_results
    assert {
        finding.location for finding in result.structural_findings if finding.code == expected_code
    } == {"scenario:local", "flow:journey"}


def test_canonical_initial_rejects_event_snapshots():
    spec = Spec(
        id="sample",
        name="Sample",
        actions=[block],
        initial=Initial(given=[Sample(), Request(verified=True)]),
    )

    result = validate_spec(spec)
    assert not result.is_successful
    assert any(finding.code == Code.UNREGISTERED for finding in result.structural_findings)
