"""A missing precondition input cannot satisfy an expected refusal."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app

SPEC = """\
from analint import Action, Entity, Expect, Flow, Scenario, Spec

class Gate(Entity):
    open: bool = True

class Account(Entity):
    balance: int = 0

trade = Action(pre=[Gate.open])
missing = Scenario(action=trade, given=[Account()], expected=Expect.{expected})
refusal = Scenario(action=trade, given=[Account(), Gate(open=False)], expected=Expect.FAIL)
journey = Flow(given=[Account()], steps=[trade])
spec = Spec(id="missing-given", name="Missing given", actions=[trade],
            scenarios=[missing, refusal], flows=[journey])
"""


@pytest.mark.parametrize("mode", [(), ("--no-slice",), ("--fast",), ("--tlc",)])
@pytest.mark.parametrize("expected", ["FAIL", "PASS"])
def test_missing_precondition_input_is_an_error(tmp_path, mode, expected):
    entry = tmp_path / "spec.py"
    entry.write_text(SPEC.format(expected=expected))

    cli = CliRunner().invoke(app, ["check", str(entry), "-f", "json", *mode])

    assert cli.exit_code == 1, cli.output
    result = json.loads(cli.stdout)
    assert result["verdict"] == "FAIL"
    missing, refusal = result["scenarios"]
    assert not missing["passed"]
    assert not any(f.get("expected") for f in missing["findings"])
    assert refusal["passed"]
    assert any(f["code"] == "transition.pre_failed" and f["expected"] for f in refusal["findings"])
    (journey,) = result["flows"]
    assert not journey["passed"]
    assert journey["actions_run"] == 0
    for check in (missing, journey):
        assert any(
            f["severity"] == "ERROR"
            and f["code"] == "transition.evaluation_error"
            and "Gate" in f["message"]
            and "Gate.open" in f["message"]
            for f in check["findings"]
        )
