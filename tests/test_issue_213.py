# ty: ignore[invalid-argument-type, invalid-assignment]
"""Repeated uses of the same declarations share preparation within a check."""

import pytest

from analint import Action, And, Entity, Field, Flow, Invariant, Reachable, Scenario, Set, Spec
from analint.reporter.base import Code, QueryStatus, Verdict
from analint.validator import kernel
from analint.validator.engine import validate_spec


class Counter(Entity):
    value: int = Field(0, ge=0, le=2)


def repeated_model():
    lower_bound = And(Counter.value >= 0)
    increment = Action(
        id="increment",
        pre=[lower_bound, Counter.value < 2],
        effect=[Set(Counter.value, Counter.value + 1)],
    )
    spec = Spec(
        id="repeated",
        name="Repeated preparation",
        actions=[increment],
        invariants=[Invariant(lower_bound, id="lower_bound")],
        queries=[Reachable(Counter.value == 2, id="two")],
        scenarios=[
            Scenario(
                id=f"sample_{i}",
                action=increment,
                given=[Counter()],
                then=[Counter.value == 1],
            )
            for i in range(10)
        ],
        flows=[Flow(id="twice", given=[Counter()], steps=[increment, increment])],
    )
    return spec, lower_bound


def test_repeated_fixtures_prepare_action_once_per_run(monkeypatch):
    spec, _ = repeated_model()
    compile_effect = kernel._compile_effect_value
    calls = []

    def count(effect):
        calls.append(effect)
        return compile_effect(effect)

    monkeypatch.setattr(kernel, "_compile_effect_value", count)
    scenario_ids = [scenario.id for scenario in spec.scenarios]
    for run in (1, 2):
        result = validate_spec(spec, scenario_ids=scenario_ids)
        assert result.verdict == Verdict.PASS
        assert len(result.scenario_results) == 10
        assert len(calls) == run


@pytest.mark.parametrize("mode", ["sliced", "whole", "fast"])
def test_edit_of_shared_nested_guard_is_visible_on_next_run(mode):
    spec, lower_bound = repeated_model()
    options = dict(sliced=mode != "whole", fast=mode == "fast")

    before = validate_spec(spec, **options)
    assert before.verdict == Verdict.PASS
    assert before.query_results[0].status == QueryStatus.PASS
    assert before.flow_results[0].actions_run == 2

    lower_bound.exprs[0] = Counter.value > 0
    after = validate_spec(spec, **options)
    assert after.verdict == Verdict.FAIL
    assert all(
        any(finding.code == Code.INVARIANT_VIOLATED for finding in result.findings)
        for result in [*after.scenario_results, *after.flow_results]
    )
    assert after.query_results[0].status == QueryStatus.FAIL
