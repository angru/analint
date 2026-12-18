"""Fixture diagnostics follow actual invariant checks without affecting the verdict."""

import json

from typer.testing import CliRunner

from analint import (
    Absent,
    Action,
    Assert,
    Create,
    Delete,
    Entity,
    Flow,
    Invariant,
    Not,
    Present,
    Refused,
    Scenario,
    Scope,
    Set,
    Spec,
)
from analint.cli import app
from analint.mcp_server import check_spec
from analint.reporter.json_reporter import result_to_dict
from analint.validator import validate, validate_spec

SOURCE = """
from analint import Action, Entity, Scenario, Invariant, Set, Spec

class Wallet(Entity):
    amount: int = 0

class Limit(Entity):
    cap: int = 1

credit = Action(effect=[Set(Wallet.amount, 1)])
within_limit = Invariant(Wallet.amount <= Limit.cap)
missing = Scenario(given=[Wallet()], action=credit)
complete = Scenario(given=[Wallet(), Limit()], action=credit)
exceeds = Scenario(given=[Wallet(), Limit(cap=0)], action=credit)
spec = Spec(id="sample", name="Wallet", actions=[credit],
            scenarios=[missing, complete, exceeds], invariants=[within_limit])
"""


def test_selected_coverage_agrees_across_interfaces_and_does_not_change_verdict(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(SOURCE)
    checks = ["missing", "complete"]
    result = validate(entry, checks=checks, explain_invariants=True)
    full = result_to_dict(result)
    coverage = full.pop("invariant_coverage")
    assert full == result_to_dict(validate(entry, checks=checks))
    assert coverage == {
        "fixture_count": 2,
        "without_invariants": ["scenario:missing"],
        "never_checked": [],
        "groups": [
            {
                "checked": [],
                "skipped": {"within_limit": ["Limit"]},
                "fixtures": {"scenario:missing": [0, 1]},
            },
            {"checked": ["within_limit"], "skipped": {}, "fixtures": {"scenario:complete": [0, 1]}},
        ],
    }
    args = ["check", str(entry), "--only", "missing", "--only", "complete", "--explain-invariants"]
    cli = CliRunner().invoke(app, [*args, "-f", "json", "--compact"])
    assert cli.exit_code == 0, cli.output
    compact = result_to_dict(result, compact=True)
    assert compact["schema"] == "analint.check.compact/v2"
    assert compact["invariant_coverage"] == coverage
    assert (
        compact
        == json.loads(cli.stdout)
        == check_spec(str(entry), checks=checks, explain_invariants=True, compact=True)
    )
    terminal = CliRunner().invoke(app, args)
    assert terminal.exit_code == 0, terminal.output
    assert "Skipped within_limit (missing Limit)" in terminal.stdout
    assert "Checked: within_limit" in terminal.stdout
    failing = validate(entry, checks=["exceeds"], explain_invariants=True)
    assert failing.verdict == "FAIL"
    assert failing.invariant_coverage["groups"][0]["fixtures"] == {"scenario:exceeds": [0, 1]}
    assert failing.invariant_coverage["never_checked"] == []


def test_presence_changes_and_refused_steps_use_real_flow_positions():
    class Token(Entity):
        valid: bool = True

    tokens = Scope(Token, keys=["slot"], id="tokens")
    slot = tokens["slot"]
    create = Action(id="create", pre=[Not(Present(slot))], effect=[Create(slot)])
    remove = Action(id="remove", pre=[Present(slot)], effect=[Delete(slot)])
    cycle = Flow(
        id="cycle",
        given=[Absent(slot)],
        steps=[Refused(remove), create, Assert(slot.valid), remove],
    )
    spec = Spec(
        id="token",
        name="Token",
        actions=[create, remove],
        invariants=[Invariant(slot.valid, id="valid")],
        flows=[cycle],
    )
    result = validate_spec(spec, checks=["cycle"], explain_invariants=True)
    assert result.verdict == "PASS", result
    assert result.invariant_coverage["groups"] == [
        {
            "checked": [],
            "skipped": {"valid": ["Token['slot']"]},
            "fixtures": {"flow:cycle": [0, 4]},
        },
        {"checked": ["valid"], "skipped": {}, "fixtures": {"flow:cycle": [2]}},
    ]
    assert result.invariant_coverage["without_invariants"] == []


def test_compact_selection_size_independent_of_unrequested_inventory():
    class Count(Entity):
        n: int = 0

    step = Action(id="step", effect=[Set(Count.n, 1)])
    scenarios = [Scenario(id=f"sample_{i}", action=step, given=[Count()]) for i in range(1200)]
    spec = Spec(id="counter", name="Counter", scenarios=scenarios, actions=[step])
    result = validate_spec(spec, checks=["sample_0"])
    full = result_to_dict(result)
    compact = result_to_dict(result, compact=True)
    assert len(json.dumps(compact)) < 1500
    assert compact["selection"]["counts"] == {"not_selected": 1199, "model_actions": 1}
    assert compact["selection"]["requested"] == ["scenario:sample_0"]
    assert "not_selected" not in compact["selection"]
    assert compact["summary"] == full["summary"]
    assert "invariant_coverage" not in compact
    assert result_to_dict(result) == full
    assert len(full["selection"]["not_selected"]) == 1199
