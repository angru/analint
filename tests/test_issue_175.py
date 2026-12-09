"""A scenario selector scopes execution without changing model membership."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app

REPRO = """
from analint import Action, Entity, Flow, Invariant, Reachable, Scenario, Set, Spec

class Sample(Entity):
    ready: bool = False

prepare = Action(effect=[Set(Sample.ready, True)])
selected = Scenario(action=prepare, given=[Sample()])
unselected = Scenario(action=prepare, given=[Sample()])
journey = Flow(given=[Sample()], steps=[prepare])
invariant = Invariant(Sample.ready == Sample.ready)
ready = Reachable(Sample.ready)
spec = Spec(
    id="sample",
    name="Scenario selection",
    actions=[prepare],
    scenarios=[selected, unselected],
    flows=[journey],
    invariants=[invariant],
    queries=[ready],
)
"""


def check(tmp_path, *options, source=REPRO, code=0):
    entry = tmp_path / "spec.py"
    entry.write_text(source)
    result = CliRunner().invoke(
        app, ["check", str(entry), "--scenario", "selected", "-f", "json", *options]
    )
    assert result.exit_code == code, result.output
    return json.loads(result.stdout)


@pytest.mark.parametrize("options", [(), ("--no-slice",), ("--fast",), ("--tlc", "--explain-work")])
def test_scenario_only_executes_no_other_checks(tmp_path, options):
    report = check(tmp_path, *options)
    assert [row["id"] for row in report["scenarios"]] == ["selected"]
    assert report["flows"] == report["invariants"] == report["queries"] == []
    assert report["selection"]["requested"] == ["scenario:selected"]
    assert set(report["selection"]["not_selected"]) == {
        "scenario:unselected",
        "flow:journey",
        "invariant:invariant",
        "query:ready",
    }
    assert report["selection"]["action_coverage"] == "executed_steps_only"
    assert not (tmp_path / "analint.lock").exists()
    if "--explain-work" in options:
        work = report["exploration_work"]
        assert work["native_graphs"] == work["tlc_runs"] == []


@pytest.mark.parametrize("options", [(), ("--fast",)])
def test_scenario_and_check_select_both(tmp_path, options):
    report = check(tmp_path, "--check", "query:ready", *options)
    assert [row["id"] for row in report["scenarios"]] == ["selected"]
    assert [row["id"] for row in report["queries"]] == ["ready"]
    assert report["flows"] == report["invariants"] == []
    assert report["selection"]["requested"] == ["scenario:selected", "query:ready"]


def test_scenario_still_checks_step_invariants(tmp_path):
    source = REPRO.replace("Sample.ready == Sample.ready", "Sample.ready == False")
    report = check(tmp_path, source=source, code=1)
    assert report["verdict"] == "FAIL"
    assert report["invariants"] == []
    assert report["scenarios"][0]["passed"] is False


def test_scenario_does_not_explore_unselected_change_rules(tmp_path):
    source = REPRO.replace(
        "spec = Spec(",
        """
undo = Action(effect=[Set(Sample.ready, False)], ensures=[Sample.ready])
spec = Spec(""",
    ).replace("actions=[prepare]", "actions=[prepare, undo]")
    report = check(tmp_path, source=source)
    assert report["exploration"] == []
    assert report["selection"]["model_actions"] == ["prepare", "undo"]


def test_scenario_still_validates_unselected_structure(tmp_path):
    source = REPRO.replace(
        "unselected = Scenario(action=prepare, given=[Sample()])",
        "unselected = Scenario(action=Action(id='orphan'), given=[Sample()])",
    )
    report = check(tmp_path, source=source, code=1)
    assert report["scenarios"] == []
    assert any(item["severity"] == "ERROR" for item in report["structural"])
