"""Root invariant failures are reported under the invariant without blocking queries."""

import json

import pytest
from typer.testing import CliRunner

from analint import AlwaysHolds, Initial
from analint.cli import app
from analint.mcp_server import check_spec, trace_spec
from analint.reporter.base import Code
from analint.reporter.json_reporter import result_to_dict
from analint.validator.engine import prepare_model, validate, validate_spec
from analint.validator.exploration_service import trace_query


@pytest.fixture
def entry(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text("""from analint import *

class A(Entity):
    n: int = Field(0, ge=0, le=1)

class B(Entity):
    n: int = Field(0, ge=0, le=3)

advance_a = Action(pre=[A.n < 1], effect=[Add(A.n, 1)])
advance_b = Action(pre=[B.n < 3], effect=[Add(B.n, 1)])
limit = Invariant(B.n <= 1)
safe = AlwaysHolds(A.n <= 1, given=[B(n=3)])
spec = Spec(id="roots", name="Root diagnostics", entities=[A, B], actions=[advance_a, advance_b],
            invariants=[limit], queries=[safe])
""")
    return path


def stable(value):
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != "elapsed_ms"}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


@pytest.mark.parametrize("roots", ["given", "given_any", "initial", "canonical"])
@pytest.mark.parametrize("error", [False, True])
@pytest.mark.parametrize("sliced", [False, True])
def test_root_invariant_failure_does_not_block_unrelated_query(entry, roots, error, sliced):
    spec = prepare_model(entry).spec.model_copy(deep=True)
    b = spec.entities[1]
    query = spec.queries[0]
    if error:
        spec.invariants[0].expression = b.n < "wrong type"
    if roots != "given":
        query.given = []
        if roots == "given_any":
            query.given_any = [[b(n=2)], [b(n=3)]]
        elif roots == "initial":
            query.initial = Initial(given=[b(n=3)])
        else:
            spec.initial = Initial(given=[b(n=3)])

    query_only = validate_spec(spec, checks=["safe"], sliced=sliced)
    assert query_only.query_results[0].status == "PASS"
    code = Code.INVARIANT_EVALUATION_ERROR if error else Code.INVARIANT_VIOLATED
    assert query_only.verdict == "PASS"
    assert not query_only.exploration_findings
    assert any(
        f.code == code and f.location == "invariant:limit" for f in query_only.model_findings
    ) is (roots != "canonical" or not sliced)

    full = validate_spec(spec, sliced=sliced)
    assert full.verdict == "FAIL"
    assert any(
        f.code == code and f.location == "invariant:limit" for f in full.exploration_findings
    )
    assert not full.model_findings


@pytest.mark.parametrize("roots", ["given_any", "separate_queries"])
def test_shortest_witness_per_exploration_under_root_and_later_violations(entry, roots):
    spec = prepare_model(entry).spec.model_copy(deep=True)
    a, b = spec.entities
    if roots == "given_any":
        spec.queries[0].given = []
        spec.queries[0].given_any = [[b(n=3)], [b()]]
    else:
        spec.queries.append(AlwaysHolds(a.n <= 1, given=[b()], id="legal"))
    result = validate_spec(spec, checks=[q.id for q in spec.queries], sliced=False)
    assert result.verdict == "PASS"
    assert all(qr.status == "PASS" for qr in result.query_results)
    violations = sorted(f.message for f in result.model_findings if f.location == "invariant:limit")
    if roots == "given_any":
        assert violations == [
            "query:safe (given_any): invariant 'B.n <= 1' is violated: init #1 ⊢ (initial state)"
        ]
    else:
        assert violations == [
            "query:legal (given): invariant 'B.n <= 1' is violated: advance_b → advance_b",
            "query:safe (given): invariant 'B.n <= 1' is violated: (initial state)",
        ]


def test_root_diagnostics_across_reports_cache_and_trace(entry, monkeypatch):
    from analint.validator import explorer

    entry.write_text(
        entry.read_text().replace(
            "spec = Spec(",
            "spec = Spec(initial=Initial(given=[B(n=3)]), ",
        )
    )
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(entry.parent / "cache"))
    fresh = stable(result_to_dict(validate(entry, checks=["limit"])))
    assert fresh["verdict"] == "FAIL" and fresh["model_findings"] == []
    fresh["selection"]["options"]["cache"] = True
    cold = stable(result_to_dict(validate(entry, checks=["limit"], cache=True)))
    assert cold == fresh
    warm_trace = trace_query(entry, "safe", cache=True)

    def miss(*args, **kwargs):
        pytest.fail("expected warm exploration cache")

    monkeypatch.setattr(explorer, "_explore", miss)
    assert stable(result_to_dict(validate(entry, checks=["limit"], cache=True))) == cold
    for compact in (False, True):
        args = ["check", str(entry), "--check", "limit", "--cache", "--strict", "-f", "json"]
        if compact:
            args.append("--compact")
        cli = CliRunner().invoke(app, args)
        assert cli.exit_code == 1, cli.output
        report = json.loads(cli.output)
        assert report["verdict"] == "FAIL" and report["model_findings"] == []
        assert stable(
            check_spec(str(entry), checks=["limit"], cache=True, compact=compact)
        ) == stable(report)
    terminal = CliRunner().invoke(app, ["check", str(entry), "--check", "limit", "--cache"])
    assert terminal.exit_code == 1
    assert "initial state" in terminal.output or "limit" in terminal.output
    trace = trace_query(entry, "safe", cache=True)
    assert trace["verification_verdict"] == "PASS"
    assert [f["code"] for f in trace["model_findings"]] == [Code.INVARIANT_VIOLATED]
    assert trace == warm_trace == trace_spec(str(entry), "safe", cache=True)


@pytest.mark.parametrize("error", [False, True])
def test_root_invariant_survives_cache_in_a_new_process(entry, monkeypatch, error):
    import subprocess
    import sys

    text = entry.read_text().replace(
        "spec = Spec(",
        "spec = Spec(initial=Initial(given=[B(n=3)]), ",
    )
    if error:
        text = text.replace("B.n <= 1", 'B.n < "wrong type"')
    entry.write_text(text)
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(entry.parent / "cache"))
    expected = stable(result_to_dict(validate(entry, checks=["limit"], cache=True)))
    script = """import json, sys
from pathlib import Path
from analint.validator import explorer
from analint.validator.engine import validate
from analint.reporter.json_reporter import result_to_dict
def miss(*args, **kwargs):
    raise AssertionError("warm cache missed in child process")
explorer._explore = miss
print(json.dumps(result_to_dict(validate(Path(sys.argv[1]), checks=["limit"], cache=True))))
"""
    output = subprocess.run(
        [sys.executable, "-c", script, str(entry)], check=True, capture_output=True, text=True
    )
    assert stable(json.loads(output.stdout)) == expected
    assert expected["model_findings"] == [] and expected["verdict"] == "FAIL"


@pytest.mark.parametrize("damage", ["missing", "bad_finding", "bad_state", "empty"])
def test_invalid_cached_provenance_falls_back_to_fresh_exploration(entry, monkeypatch, damage):
    import zlib

    from analint.validator import explorer

    directory = entry.parent / "cache"
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(directory))
    cold = stable(result_to_dict(validate(entry, checks=["safe"], sliced=False, cache=True)))
    for path in directory.glob("*.json.z"):
        data = json.loads(zlib.decompress(path.read_bytes()))
        if damage == "missing":
            del data["finding_states"]
        elif damage == "bad_finding":
            data["finding_states"] = [[-1, [0]]]
        elif damage == "bad_state":
            data["finding_states"] = [[0, [-1]]]
        else:
            data["finding_states"] = [[0, []]]
        path.write_bytes(zlib.compress(json.dumps(data).encode()))
    calls = []
    run = explorer._explore

    def record(*args, **kwargs):
        calls.append(1)
        return run(*args, **kwargs)

    monkeypatch.setattr(explorer, "_explore", record)
    assert (
        stable(result_to_dict(validate(entry, checks=["safe"], sliced=False, cache=True))) == cold
    )
    assert calls
