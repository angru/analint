"""Parameterized action bindings retain their family identity in loaded specs."""

import pytest

from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import prepare_model, validate

REPRO = """
import os

from analint import Action, Entity, Param, Reachable, Scenario, Set, Spec


class Sample(Entity):
    count: int = 0


count = Param("count", 1, 2)
change = Action(
    id="change" if os.getenv("TRIAGE_ID") else "",
    params=[count],
    effect=[Set(Sample.count, count)],
)
alias = change.bind(count=2)
changes = Scenario(action=alias, given=[Sample()], then=[Sample.count == 2])
reachable = Reachable(Sample.count == 2)
spec = Spec(
    id="sample",
    name="Alias identity",
    actions=[change],
    scenarios=[changes],
    queries=[reachable],
)
"""

BOUND_ID = "change(count=2)"


@pytest.mark.parametrize("explicit", [False, True], ids=["inferred", "explicit"])
@pytest.mark.parametrize("engine", ["sliced", "whole", "bdd", "tlc-sliced", "tlc-whole"])
def test_module_alias_preserves_binding_identity(tmp_path, monkeypatch, explicit, engine):
    if engine.startswith("tlc"):
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))
    if explicit:
        monkeypatch.setenv("TRIAGE_ID", "1")
    else:
        monkeypatch.delenv("TRIAGE_ID", raising=False)
    entry = tmp_path / "spec.py"
    entry.write_text(REPRO)

    use_tlc = engine.startswith("tlc")
    result = validate(
        entry,
        sliced=not engine.endswith("whole"),
        fast=engine == "bdd",
        tlc=use_tlc,
        max_states=1 if use_tlc else None,
    )
    assert result.verdict == "PASS"
    assert not result.structural_findings
    assert [scenario.passed for scenario in result.scenario_results] == [True]
    query = result.query_results[0]
    assert query.status == "PASS"
    assert query.trace == [BOUND_ID]
    if engine == "bdd" or use_tlc:
        assert query.backend == ("tlc" if use_tlc else "bdd")

    prepared = prepare_model(entry)
    spec = prepared.spec
    assert spec is not None, prepared.load_errors
    bound = spec.scenarios[0].action
    assert bound is spec.actions[1]
    assert (bound.id, bound.family) == (BOUND_ID, "change")
    family = show(spec, "action", "change")
    assert family["variants"] == ["change(count=1)", BOUND_ID]
    assert family["scenarios"] == ["changes"]
    assert show(spec, "action", BOUND_ID)["scenarios"] == ["changes"]
    assert "error" in show(spec, "action", "alias")


@pytest.mark.parametrize("fast", [False, True], ids=["stock", "fast"])
def test_bound_action_defect_remains_visible(tmp_path, monkeypatch, fast):
    monkeypatch.delenv("TRIAGE_ID", raising=False)
    entry = tmp_path / "spec.py"
    entry.write_text(
        REPRO.replace(
            "    effect=[Set(Sample.count, count)],",
            "    effect=[Set(Sample.count, count)],\n    post=[Sample.count != 2],",
        )
    )

    result = validate(entry, fast=fast)
    assert result.verdict == "FAIL"
    scenario = result.scenario_results[0]
    assert not scenario.passed
    assert (Code.POSTCONDITION_VIOLATED, f"action:{BOUND_ID}") in {
        (finding.code, finding.location) for finding in scenario.findings
    }


def test_binding_alias_alone_does_not_count_as_scenario_coverage(tmp_path, monkeypatch):
    monkeypatch.delenv("TRIAGE_ID", raising=False)
    entry = tmp_path / "spec.py"
    entry.write_text(
        REPRO.replace(
            "changes = Scenario(action=alias, given=[Sample()], then=[Sample.count == 2])\n",
            "",
        ).replace("    scenarios=[changes],\n", "")
    )

    result = validate(entry)
    assert result.verdict == "PASS"
    assert [
        finding.location
        for finding in result.structural_findings
        if finding.code == Code.NO_SCENARIOS
    ] == ["action:change"]
