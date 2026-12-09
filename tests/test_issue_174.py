"""Generated scenarios retain enough context to fix a missing ID."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app

REPRO = """
import os

from analint import Action, Entity, Scenario, Spec


class Sample(Entity):
    ready: bool = True


act = Action(pre=[Sample.ready])
cases = [
    Scenario(
        id=f"case_{i}" if os.getenv("TRIAGE_IDS") else "",
        name=f"Generated case {i}",
        action=act,
        given=[Sample()],
    )
    for i in range(2)
]
spec = Spec(id="sample", name="Generated scenarios", actions=[act], scenarios=cases)
"""


@pytest.mark.parametrize("options", [(), ("--no-slice",), ("--fast",), ("--tlc",)])
def test_missing_generated_ids_name_both_scenarios(tmp_path, monkeypatch, options):
    monkeypatch.delenv("TRIAGE_IDS", raising=False)
    entry = tmp_path / "spec.py"
    entry.write_text(REPRO)
    runner = CliRunner()
    result = runner.invoke(app, ["check", str(entry), "-f", "json", *options])
    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["verdict"] == "FAIL"
    assert report["scenarios"] == []
    findings = [
        finding for finding in report["structural"] if finding["code"] == "structural.missing_id"
    ]
    assert [finding["location"] for finding in findings] == [
        "scenario:scenarios[0]",
        "scenario:scenarios[1]",
    ]
    for i, finding in enumerate(findings):
        assert finding["severity"] == "ERROR"
        assert f"Generated case {i}" in finding["message"]
        assert "pass id= explicitly for generated scenarios" in finding["message"]


def test_unnamed_generated_scenarios_report_positions_in_terminal(tmp_path, monkeypatch):
    monkeypatch.delenv("TRIAGE_IDS", raising=False)
    entry = tmp_path / "spec.py"
    entry.write_text(REPRO.replace('name=f"Generated case {i}",', ""))
    result = CliRunner().invoke(app, ["check", str(entry)], terminal_width=120)
    assert result.exit_code == 1, result.output
    for i in range(2):
        assert f"scenario at scenarios[{i}] has no id" in result.output
    assert "pass id= explicitly" in result.output


@pytest.mark.parametrize("duplicate", [False, True])
def test_explicit_generated_ids_preserve_selection_and_duplicate_checks(
    tmp_path, monkeypatch, duplicate
):
    monkeypatch.setenv("TRIAGE_IDS", "1")
    entry = tmp_path / "spec.py"
    entry.write_text(REPRO.replace('f"case_{i}"', '"case_0"') if duplicate else REPRO)
    runner = CliRunner()
    result = runner.invoke(app, ["check", str(entry), "-f", "json"])
    report = json.loads(result.stdout)
    if duplicate:
        assert result.exit_code == 1, result.output
        assert report["scenarios"] == []
        assert [finding["code"] for finding in report["structural"]] == ["structural.duplicate_id"]
    else:
        assert result.exit_code == 0, result.output
        assert [(row["id"], row["passed"]) for row in report["scenarios"]] == [
            ("case_0", True),
            ("case_1", True),
        ]
        result = runner.invoke(app, ["show", "scenario", "case_1", "-p", str(entry)])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["name"] == "Generated case 1"
