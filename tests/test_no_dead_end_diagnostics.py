"""NoDeadEnd uses only the transition graph and its goal, independent of invariants."""

import json

import pytest
from typer.testing import CliRunner

from analint import Action, Entity, Invariant, NoDeadEnd, Not, Or, Set, Spec
from analint.cli import app
from analint.mcp_server import check_spec, trace_spec
from analint.reporter.base import Code
from analint.reporter.json_reporter import result_to_dict
from analint.validator.engine import prepare_model, validate, validate_spec
from analint.validator.exploration_service import trace_query
from analint.validator.kernel import Outcome, step

SPEC = """from analint import Action, And, Entity, Invariant, NoDeadEnd, Not, Set, Spec

class Account(Entity):
    disabled: bool = False
    has_position: bool = False

disable = Action(pre=[Not(Account.disabled), Not(Account.has_position)],
                 effect=[Set(Account.disabled, True)])
open_position = Action(pre=[Not(Account.has_position)], effect=[Set(Account.has_position, True)])
close_position = Action(pre=[Account.has_position], effect=[Set(Account.has_position, False)])
disabled_is_flat = Invariant(Not(And(Account.disabled, Account.has_position)))
can_go_flat = NoDeadEnd(goal=Not(Account.has_position))
spec = Spec(id="f13", name="F13", actions=[disable, open_position, close_position],
            invariants=[disabled_is_flat], queries=[can_go_flat])
"""


@pytest.fixture
def entry(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(SPEC)
    return path


def stable(value):
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != "elapsed_ms"}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_invariant_violation_does_not_create_a_dead_end(entry, sliced, selected):
    spec = prepare_model(entry).spec
    result = validate_spec(spec, sliced=sliced, checks=["can_go_flat"] if selected else None)
    [qr] = result.query_results
    assert qr.status == "PASS"
    assert qr.states_explored == (2 if sliced else 4)
    account = spec.entities[0]
    ctx = {account: account(disabled=True, has_position=True)}
    assert step(spec, spec.actions[2], ctx).outcome is Outcome.ACCEPTED
    if not selected:
        assert result.verdict == "FAIL"
        assert any(f.code is Code.INVARIANT_VIOLATED for f in result.exploration_findings)
    elif sliced:
        assert result.verdict == "PASS"
        assert not result.exploration_findings


def test_reports_cache_and_trace_preserve_recovery_and_dead_end(entry, monkeypatch):
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(entry.parent / "cache"))
    fresh = stable(result_to_dict(validate(entry, checks=["can_go_flat"])))
    fresh["selection"]["options"]["cache"] = True
    cold = stable(result_to_dict(validate(entry, checks=["can_go_flat"], cache=True)))
    assert cold == fresh

    def miss(*args, **kwargs):
        pytest.fail("expected warm exploration cache")

    monkeypatch.setattr("analint.validator.explorer._explore", miss)
    assert stable(result_to_dict(validate(entry, checks=["can_go_flat"], cache=True))) == cold
    for compact in (False, True):
        args = ["check", str(entry), "--check", "can_go_flat", "--cache", "-f", "json"]
        if compact:
            args.append("--compact")
        cli = CliRunner().invoke(app, args)
        assert cli.exit_code == 0, cli.output
        report = json.loads(cli.output)
        assert report["verdict"] == "PASS"
        assert stable(report) == stable(
            check_spec(str(entry), checks=["can_go_flat"], cache=True, compact=compact)
        )
    trace = trace_query(entry, "can_go_flat", cache=True)
    assert trace["verification_verdict"] == "PASS"
    assert trace == trace_spec(str(entry), "can_go_flat", cache=True)


def test_dead_end_and_unreachable_goal_keep_their_diagnostics():
    class Box(Entity):
        stuck: bool = False

    lock = Action(id="lock", effect=[Set(Box.stuck, True)])
    query = NoDeadEnd(Not(Box.stuck), id="recover")
    spec = Spec(id="s", name="S", actions=[lock], queries=[query])
    qr = validate_spec(spec).query_results[0]
    assert qr.status == "FAIL" and qr.trace == ["lock"]
    assert qr.findings[0].code is Code.DEAD_END
    assert "can no longer be reached" in qr.findings[0].message
    query.goal = Box.stuck == "impossible"
    assert validate_spec(spec).query_results[0].findings[0].code is Code.GOAL_UNREACHABLE


@pytest.mark.parametrize("tlc", [False, True])
def test_budget_returns_inconclusive(entry, tlc):
    result = validate(entry, max_states=1, tlc=tlc)
    qr = result.query_results[0]
    assert qr.status == "INCONCLUSIVE"
    assert not any(f.code is Code.DEAD_END for f in qr.findings)


@pytest.mark.parametrize("sliced", [False, True])
def test_violation_and_evaluation_error_do_not_block_recovery(entry, sliced):
    spec = prepare_model(entry).spec
    account = spec.entities[0]
    spec.invariants.append(
        Invariant(
            Or(Not(account.disabled), Not(account.has_position), account.has_position < "invalid"),
            id="broken_predicate",
        )
    )
    result = validate_spec(spec, sliced=sliced)
    qr = result.query_results[0]
    assert qr.status == "PASS"
    assert result.verdict == "FAIL"
    assert {Code.INVARIANT_VIOLATED, Code.INVARIANT_EVALUATION_ERROR} <= {
        f.code for f in result.exploration_findings
    }


DEAD_END_WITH_INVARIANT = """from analint import Action, Entity, Invariant, NoDeadEnd, Not, Set, Spec

class C(Entity):
    bad: bool = False
    step: bool = False
    done: bool = False

go_bad = Action(pre=[Not(C.bad), Not(C.step), Not(C.done)], effect=[Set(C.bad, True)])
s1 = Action(pre=[Not(C.step), Not(C.bad), Not(C.done)], effect=[Set(C.step, True)])
finish = Action(pre=[Not(C.bad), Not(C.step)], effect=[Set(C.done, True)])
legal = Invariant(Not(C.bad))
recover = NoDeadEnd(goal=C.done)
spec = Spec(id="c", name="C", actions=[go_bad, s1, finish], invariants=[legal], queries=[recover])
"""

RECOVERABLE_VIOLATING_ROOT = """from analint import Action, Entity, Initial, Invariant, NoDeadEnd, Not, Set, Spec

class B(Entity):
    ok: bool = True
    x: bool = False

inc = Action(pre=[Not(B.x)], effect=[Set(B.x, True)])
legal = Invariant(B.ok)
recover = NoDeadEnd(goal=B.x)
spec = Spec(id="b", name="B", actions=[inc], invariants=[legal], queries=[recover],
            initial=Initial(given=[B(ok=False)]))
"""


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_dead_end_bfs_witness_across_check_trace_and_cache(tmp_path, monkeypatch, sliced, selected):
    path = tmp_path / "spec.py"
    path.write_text(DEAD_END_WITH_INVARIANT)
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(tmp_path / "cache"))
    args = ["check", str(path), "--cache", "-f", "json"]
    if selected:
        args.extend(["--check", "recover"])
    if not sliced:
        args.append("--no-slice")
    cli = CliRunner().invoke(app, args)
    assert cli.exit_code == 1, cli.output
    report = json.loads(cli.output)
    [qr] = report["queries"]
    assert qr["status"] == "FAIL"
    assert qr["trace"] in (["go_bad"], ["s1"])
    assert qr["findings"][0]["code"] == Code.DEAD_END.value
    mcp = check_spec(str(path), checks=["recover"] if selected else None, slice=sliced, cache=True)
    assert stable(report) == stable(mcp)
    trace = trace_query(path, "recover", sliced=sliced, cache=True)
    assert [step["action"] for step in trace["steps"]] == qr["trace"]
    assert trace == trace_spec(str(path), "recover", slice=sliced, cache=True)


@pytest.mark.parametrize("sliced", [False, True])
def test_invariant_violating_root_still_expands_for_recovery(tmp_path, sliced):
    path = tmp_path / "spec.py"
    path.write_text(RECOVERABLE_VIOLATING_ROOT)
    full = validate(path, sliced=sliced)
    assert full.query_results[0].status == "PASS"
    assert full.verdict == "FAIL"
    assert full.invariant_results[0].status == "FAIL"
    assert full.invariant_results[0].trace == []
    only = validate(path, checks=["recover"], sliced=sliced)
    assert only.query_results[0].status == "PASS"
