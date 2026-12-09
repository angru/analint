"""Work diagnostics for portfolio checks."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app

MODEL = """\
from analint import Action, Entity, Reachable, Set, Spec

class Sample(Entity):
    done: bool = False

finish = Action(effect=[Set(Sample.done, True)])
done = Reachable(Sample.done)
spec = Spec(id="sample", name="Fast work report", actions=[finish], queries=[done])
"""


@pytest.fixture
def entry(tmp_path, monkeypatch):
    path = tmp_path / "spec.py"
    path.write_text(MODEL)
    monkeypatch.setenv("ANALINT_FAST_CACHE_DIR", str(tmp_path / "fast-cache"))
    return path


def check(entry, *options, code=0):
    run = CliRunner().invoke(app, ["check", str(entry), "-f", "json", *options])
    assert run.exit_code == code, (run.output, run.exception)
    return json.loads(run.stdout)


@pytest.mark.parametrize("options", [(), ("--no-slice",)])
def test_stock_reproduction(entry, options):
    report = check(entry, *options, "--explain-work")
    work = report["exploration_work"]
    assert work["native_states_built"] == 2
    assert work["properties"]["query:done"]["native_graph_id"] is not None


def test_fast_and_locked_reproduction(entry):
    plain = check(entry, "--fast")
    assert "exploration_work" not in plain
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()

    for options in [("--fast",), ("--locked",), ()]:
        report = check(entry, *options, "--explain-work", "--compact")
        work = report["exploration_work"]
        assert report["verdict"] == plain["verdict"] == "PASS"
        assert work["properties"]["query:done"]["backend"] == "bdd"
        assert work["properties"]["query:done"]["reported_states"] == 2
        stages = {row["stage"] for row in work["stages"] if row["backend"] == "bdd"}
        assert {
            "graph_build",
            "graph_cache_hit",
            "action_coverage",
            "property_decision",
            "solve",
            "witness_extraction",
            "witness_replay",
        } <= stages
        assert all(row["calls"] > 0 and row["elapsed_ms"] >= 0 for row in work["stages"])
        assert lock.read_bytes() == original

    run = CliRunner().invoke(app, ["check", str(entry), "--locked", "--explain-work"])
    assert run.exit_code == 0, run.output
    assert "EXPLORATION WORK" in run.stdout
    assert "witness replay" in run.stdout


def test_change_rule_fallback_preserves_violation(entry):
    entry.write_text(
        MODEL.replace(
            "    done: bool = False", "    done: bool = False\n    rate: float = 1.5"
        ).replace(
            "effect=[Set(Sample.done, True)]",
            "effect=[Set(Sample.done, True)], ensures=[Sample.rate == 2.5]",
        )
    )
    report = check(entry, "--fast", "--explain-work", code=1)
    work = report["exploration_work"]
    assert work["properties"]["query:done"]["backend"] == "bdd"
    (fallback,) = work["change_rule_fallbacks"]
    assert fallback["location"] == "action:finish"
    assert fallback["rule"] == 1
    assert fallback["root_source"] == "canonical"
    assert "float" in fallback["reason"]
    assert {row["backend"] for row in work["stages"] if row["stage"] == "change_rule"} == {
        "bdd",
        "stock",
    }
    assert {finding["code"] for finding in report["exploration"]} >= {
        "fast.ensure_fallback",
        "transition.ensure_violated",
    }


def test_smt_solve_and_replay(entry):
    pytest.importorskip("z3")
    report = check(entry, "--fast", "--engine", "done=smt-bmc", "--explain-work")
    work = report["exploration_work"]
    assert work["properties"]["query:done"]["backend"] == "smt-bmc"
    assert {row["stage"] for row in work["stages"] if row["backend"] == "smt-bmc"} >= {
        "property_decision",
        "solve",
        "witness_replay",
    }
