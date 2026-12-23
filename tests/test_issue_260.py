"""Incidental invariants from a DeadActions coverage pass stay diagnostic."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app

MODEL = """\
from analint import Action, Add, DeadActions, Entity, Expect, Field, Invariant, Scenario, Spec

class Door(Entity):
    n: int = Field(0, ge=0, le=3)

up = Action(pre=[Door.n < 3], effect=[Add(Door.n, 1)])
example = Scenario(action=up, given=[Door(n=0)], expected=Expect.PASS)
not_two = Invariant(Door.n != 2)
live = DeadActions(given_any=[[Door(n=1)]])
spec = Spec(id="s", name="S", actions=[up], scenarios=[example],
            invariants=[not_two], queries=[live])
"""


@pytest.mark.parametrize("engine", ["--fast", "--no-fast"])
@pytest.mark.parametrize("selection", ["live", "both", "all", "defect"])
def test_dead_actions_selects_actions_but_not_other_invariants(tmp_path, engine, selection):
    entry = tmp_path / "spec.py"
    source = MODEL
    if selection == "defect":
        source = source.replace("pre=[Door.n < 3]", "pre=[Door.n < 3], post=[Door.n != 3]")
    entry.write_text(source)
    args = [] if selection == "all" else ["--only", "live"]
    if selection == "both":
        args += ["--only", "not_two"]
    run = CliRunner().invoke(app, ["check", str(entry), engine, "--strict", "-f", "json", *args])
    assert run.exit_code == (0 if selection == "live" else 1), run.output
    report = json.loads(run.stdout)
    assert report["verdict"] == ("PASS" if selection == "live" else "FAIL")
    assert report["queries"][0]["status"] == "PASS"
    errors = {f["code"] for f in report["exploration"]}
    if selection in ("both", "all"):
        assert "invariant.violated" in errors
        return
    assert "invariant.violated" not in errors
    violations = [
        f["message"]
        for f in report["model_findings"]
        if f["code"] == "invariant.violated" and f["location"] == "invariant:not_two"
    ]
    assert violations
    if engine == "--fast":
        # The canonical witness takes two steps, the supplementary one takes one.
        assert any("up → up" in message for message in violations)
    if selection == "defect":
        assert "transition.postcondition_violated" in errors
