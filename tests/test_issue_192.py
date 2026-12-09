"""Emitted assertions require annotation-compatible, type-exact payloads."""

from enum import StrEnum

import pytest

from analint import Action, Emitted, Event, Flow, Scenario, Spec
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Color(StrEnum):
    RED = "r"


class Sample(Event):
    n: int
    f: float
    color: Color
    flag: bool
    nullable: str | None
    choice: bool | int


def _spec(**expected):
    action = Action(
        id="emit",
        emits=[Sample(n=1, f=1.0, color=Color.RED, flag=True, nullable=None, choice=1)],
    )
    checkpoint = Emitted(Sample, **expected)
    return Spec(
        id="sample",
        name="Sample",
        actions=[action],
        scenarios=[Scenario(id="scenario", action=action, then=[checkpoint])],
        flows=[Flow(id="flow", given=[], steps=[action, checkpoint])],
    )


@pytest.mark.parametrize(
    "options",
    [{}, {"sliced": False}, {"fast": True}, {"tlc": True}],
    ids=["sliced", "no-slice", "fast", "tlc"],
)
@pytest.mark.parametrize(
    ("expected", "outcome"),
    [
        ({"n": True}, "structural"),
        ({"flag": 1}, "structural"),
        ({"color": "r"}, "structural"),
        ({"n": "1"}, "structural"),
        ({"n": None}, "structural"),
        ({"n": 2}, "mismatch"),
        ({"choice": True}, "mismatch"),
        ({"f": 1}, "match"),
        ({"n": 1, "f": 1.0, "color": Color.RED, "flag": True, "nullable": None}, "match"),
    ],
)
def test_payload_assertions(options, expected, outcome):
    result = validate_spec(_spec(**expected), **options)

    assert result.is_successful is (outcome == "match")
    if outcome == "structural":
        assert not result.scenario_results and not result.flow_results
        field = next(iter(expected))
        assert {(finding.location, finding.code) for finding in result.structural_findings} == {
            ("scenario:scenario", Code.TYPE_CONFLICT),
            ("flow:flow", Code.TYPE_CONFLICT),
        }
        assert all(f"'Sample.{field}'" in finding.message for finding in result.structural_findings)
        return

    assert not result.structural_findings
    (scenario,) = result.scenario_results
    (flow,) = result.flow_results
    assert scenario.passed is flow.passed is (outcome == "match")
    if outcome == "mismatch":
        assert any(f.code == Code.EVENT_NOT_EMITTED for f in scenario.findings)
        assert any(f.code == Code.CHECKPOINT_EVENT_NOT_EMITTED for f in flow.findings)


def test_show_distinguishes_expected_payload_types():
    spec = _spec(choice=True, f=1.0)
    label = "emitted: Sample(choice=True, f=1.0)"
    assert show(spec, "scenario", "scenario")["then"] == [label]
    assert show(spec, "flow", "flow")["steps"] == ["emit", label]
