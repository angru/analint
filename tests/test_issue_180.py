# ty: ignore[invalid-argument-type, invalid-assignment]
"""Missing reads identify the scenario check that selected them."""

import pytest

from analint import Action, Entity, If, Old, Or, Scope, Set, Spec
from analint.models.scenario import Scenario
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Input(Entity):
    flag: bool = True


class Sample(Entity):
    bypass: bool = False


def _observe(location, assertion, *effects):
    action = Action(id="observe", effect=list(effects))
    if location != "then":
        getattr(action, location).append(assertion)
    return action


def _scenario(id_, action, location, assertion, **given):
    return Scenario(
        id=id_,
        action=action,
        given=[Sample(**given)],
        then=[assertion] if location == "then" else [],
    )


@pytest.mark.parametrize(
    ("location", "code"),
    [
        ("then", Code.THEN_EVALUATION_ERROR),
        ("post", Code.EVALUATION_ERROR),
        ("ensures", Code.ENSURE_EVALUATION_ERROR),
    ],
)
@pytest.mark.parametrize("mode", ["sliced", "whole", "fast"])
def test_missing_selected_input_and_bypassed_fixture(location, code, mode):
    assertion = If(Sample.bypass, True, Input.flag) == True  # noqa: E712
    action = _observe(location, assertion)
    missing = _scenario("missing", action, location, assertion)
    bypassed = _scenario("bypassed", action, location, assertion, bypass=True)
    spec = Spec(id="sample", name="Sample", actions=[action], scenarios=[missing, bypassed])

    result = validate_spec(spec, sliced=mode != "whole", fast=mode == "fast")
    (warning,) = [f for f in result.structural_findings if f.code == Code.MISSING_GIVEN]
    assert warning.location == "scenario:missing"
    assert f"{location} #1" in warning.message
    assert "If(Sample.bypass, True, Input.flag)" in warning.message
    assert "missing input Input.flag" in warning.message

    failed, passed = result.scenario_results
    assert not failed.passed
    assert passed.passed
    (error,) = failed.findings
    assert error.code == code
    assert location in error.message
    assert "If(Sample.bypass, True, Input.flag)" in error.message
    assert "missing input Input.flag" in error.message

    assert show(spec, "scenario", "missing")["findings"] == [warning.to_dict()]
    assert "findings" not in show(spec, "scenario", "bypassed")


@pytest.mark.parametrize("location", ["then", "post", "ensures"])
@pytest.mark.parametrize("bypass_after", [False, True])
def test_post_state_selects_arm_when_action_changes_condition(location, bypass_after):
    assertion = If(Sample.bypass, True, Input.flag) == True  # noqa: E712
    action = _observe(location, assertion, Set(Sample.bypass, bypass_after))
    scenario = _scenario("changed", action, location, assertion, bypass=not bypass_after)
    spec = Spec(id="sample", name="Sample", actions=[action], scenarios=[scenario])

    result = validate_spec(spec)
    assert not any(f.code == Code.MISSING_GIVEN for f in result.structural_findings)
    (checked,) = result.scenario_results
    assert checked.passed == bypass_after
    if not bypass_after:
        assert "missing input Input.flag" in checked.findings[0].message


@pytest.mark.parametrize("bypass", [False, True])
def test_short_circuit_skips_missing_input_only_when_bypassed(bypass):
    action = Action(id="observe", post=[Or(Sample.bypass, Input.flag == True)])  # noqa: E712
    scenario = Scenario(id="sample", action=action, given=[Sample(bypass=bypass)])
    spec = Spec(id="sample", name="Sample", actions=[action], scenarios=[scenario])
    result = validate_spec(spec)
    assert result.scenario_results[0].passed == bypass
    warnings = [f for f in result.structural_findings if f.code == Code.MISSING_GIVEN]
    if bypass:
        assert not warnings
    else:
        assert "missing input Input.flag" in warnings[0].message
        assert "missing input Input.flag" in result.scenario_results[0].findings[0].message


def test_old_reads_report_the_missing_scoped_input():
    inputs = Scope(Input, keys=["main"], id="inputs")
    (slot,) = inputs
    assertion = If(Sample.bypass, True, Old(slot.flag)) == True  # noqa: E712
    action = Action(id="observe", ensures=[assertion])
    missing = Scenario(id="missing", action=action, given=[Sample()])
    spec = Spec(id="sample", name="Sample", scopes=[inputs], actions=[action], scenarios=[missing])

    result = validate_spec(spec)
    (warning,) = [f for f in result.structural_findings if f.code == Code.MISSING_GIVEN]
    assert "ensures #1" in warning.message
    assert f"missing input {slot!r}.flag" in warning.message
    (checked,) = result.scenario_results
    assert not checked.passed
    assert f"missing input {slot!r}.flag" in checked.findings[0].message
    assert "is absent" in checked.findings[0].message
