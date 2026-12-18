"""Selected verdicts use dependency proofs, with separate global diagnostics."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    Add,
    AlwaysHolds,
    DeadActions,
    Entity,
    Event,
    Field,
    Initial,
    Invariant,
    NoDeadEnd,
    Or,
    Reachable,
    Set,
    Spec,
)
from analint.cli import app
from analint.mcp_server import check_spec, trace_spec
from analint.reporter.json_reporter import result_to_dict
from analint.validator import validate, validate_spec
from analint.validator.engine import prepare_model
from analint.validator.exploration_service import trace_query

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks/independent_checks.py"


@pytest.fixture
def entry(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(BENCHMARK.read_text())
    return path


def stable(value):
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != "elapsed_ms"}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("cache", [False, True])
@pytest.mark.parametrize("check", ["safe_a", "bounded_a"])
def test_independent_failure_is_diagnostic_not_a_supporting_proof(
    entry, monkeypatch, sliced, cache, check
):
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(entry.parent / "cache"))
    spec = prepare_model(entry).spec
    before = repr(spec)
    full = validate_spec(spec, sliced=sliced, cache=cache)
    assert full.verdict == "FAIL"
    for _ in range(2):  # also exercise disk cache hits and repeat request isolation
        chosen = validate_spec(spec, checks=[check], sliced=sliced, cache=cache)
        assert chosen.verdict == chosen.effective_verdict(strict=True) == "PASS"
        assert [r.invariant_id for r in chosen.invariant_results] == (
            ["bounded_a"] if check == "bounded_a" else []
        )
        assert "invariant:bounded_b" in chosen.selection["not_selected"]
        assert chosen.selection["model_actions"] == ["bump_a", "bump_b"]
        assert any(f.location == "invariant:bounded_b" for f in chosen.model_findings) is not sliced
        assert chosen.selection["covered_actions"] == (
            ["bump_a"] if sliced else ["bump_a", "bump_b"]
        )
        assert not chosen.exploration_findings
        assert chosen.model_coverage["capped_explorations"] == 0
        selected_results = chosen.query_results or chosen.invariant_results
        full_results = full.query_results if chosen.query_results else full.invariant_results
        assert selected_results[0].status == full_results[0].status
    assert repr(spec) == before
    assert stable(result_to_dict(full)) == stable(
        result_to_dict(validate_spec(spec, sliced=sliced, cache=cache))
    )


def test_only_dependency_proofs_are_executed(entry, monkeypatch):
    from analint.validator import explorer

    verified = []
    original = explorer._verify_grouped

    def record(pairs):
        verified.extend(inv.id for inv, _ in pairs)
        return original(pairs)

    monkeypatch.setattr(explorer, "_verify_grouped", record)
    result = validate(entry, checks=["safe_a"])
    assert result.verdict == "PASS"
    assert verified == []
    # A witness still needs the original support strategy.
    spec = prepare_model(entry).spec
    spec.queries[0] = Reachable(spec.queries[0].predicate, id="safe_a")
    assert validate_spec(spec, checks=["safe_a"]).verdict == "PASS"
    assert verified == []


@pytest.mark.parametrize("check", ["safe_a", "bounded_a"])
@pytest.mark.parametrize("sliced", [False, True])
def test_unrelated_action_defects_are_separate_but_related_ones_block(entry, sliced, check):
    spec = prepare_model(entry).spec
    a = next(cls for cls in spec.entities if cls.__name__ == "A")
    b = next(cls for cls in spec.entities if cls.__name__ == "B")
    spec.actions[1].post = [b.n == 0]
    report = validate_spec(spec, checks=[check], sliced=sliced)
    assert report.verdict == "PASS"
    assert any(
        f.location == "action:bump_b"
        for f in validate_spec(spec, sliced=sliced).exploration_findings
    )
    assert any(f.location == "action:bump_b" for f in report.model_findings) is not sliced
    assert report.selection["unassessed_actions"] == (["bump_b"] if sliced else [])
    assert report.effective_verdict(strict=True) == "PASS"
    spec.actions[0].post = [a.n == 0]
    broken = validate_spec(spec, checks=[check], sliced=sliced)
    assert broken.verdict == "FAIL"
    assert any(f.location == "action:bump_a" for f in broken.exploration_findings)
    assert all(f.location != "action:bump_a" for f in broken.model_findings)


def test_unrelated_invariants_do_not_couple_witness_checks(entry):
    spec = prepare_model(entry).spec
    a = next(cls for cls in spec.entities if cls.__name__ == "A")
    b = next(cls for cls in spec.entities if cls.__name__ == "B")
    spec.invariants.append(Invariant(a.n <= b.n, id="bridge"))
    spec.queries[0] = Reachable(a.n == 3, id="safe_a")
    result = validate_spec(spec, checks=["safe_a"])
    assert result.verdict == "PASS"
    assert result.selection["dependencies"]["query:safe_a"]["actions"] == ["bump_a"]


@pytest.mark.parametrize("sliced", [False, True])
def test_own_roots_do_not_borrow_canonical_proofs(entry, sliced):
    spec = prepare_model(entry).spec
    a = next(cls for cls in spec.entities if cls.__name__ == "A")
    b = next(cls for cls in spec.entities if cls.__name__ == "B")
    spec.initial = Initial(given=[a(n=3), b()])
    spec.invariants[0].expression = a.n <= 2  # broken canonically, valid along the own-root path
    spec.actions[0].pre = [a.n < 2]
    spec.queries[0].given = [a(), b()]
    report = validate_spec(spec, checks=["safe_a"], sliced=sliced)
    assert report.verdict == "PASS"
    assert report.invariant_results == []
    assert report.query_results[0].states_explored > 1
    assert validate_spec(spec).verdict == "FAIL"


@pytest.mark.parametrize("sliced", [False, True])
def test_unrelated_root_violation_does_not_block_selected_query(entry, sliced):
    spec = prepare_model(entry).spec
    b = next(cls for cls in spec.entities if cls.__name__ == "B")
    spec.queries[0].given = [b(n=20)]
    report = validate_spec(spec, checks=["safe_a"], sliced=sliced)
    assert report.verdict == "PASS"
    assert not report.exploration_findings
    assert any(f.location == "invariant:bounded_b" for f in report.model_findings)


def test_diagnostic_routing_keeps_different_query_roots_separate():
    class A(Entity):
        n: int = Field(0, ge=0, le=1)

    class B(Entity):
        n: int = Field(0, ge=0, le=1)

    bad = Action(id="bad_b", pre=[B.n == 1], effect=[Add(B.n, 1)])
    spec = Spec(
        id="roots",
        name="Roots",
        actions=[bad],
        queries=[
            AlwaysHolds(A.n == 0, id="a", given=[B(n=1)]),
            AlwaysHolds(B.n == 0, id="b", given=[B(n=0)]),
        ],
    )
    for sliced in (False, True):
        result = validate_spec(spec, checks=["a", "b"], sliced=sliced)
        assert result.verdict == "PASS"
        assert any(f.location == "action:bad_b" for f in result.model_findings) is not sliced
        assert not result.exploration_findings


@pytest.mark.parametrize("kind", [NoDeadEnd, DeadActions])
def test_global_queries_retain_action_coverage_without_invariant_coupling(entry, kind):
    spec = prepare_model(entry).spec
    a = next(cls for cls in spec.entities if cls.__name__ == "A")
    query = DeadActions(id="global") if kind is DeadActions else NoDeadEnd(a.n == 3, id="global")
    spec.queries.append(query)
    report = validate_spec(spec, checks=["global"])
    assert report.verdict == "PASS"
    if kind is DeadActions:
        assert report.selection["dependencies"]["query:global"]["whole_model"] is True
        assert report.selection["covered_actions"] == ["bump_a", "bump_b"]
        assert report.selection["unassessed_actions"] == []
    else:
        assert report.selection["dependencies"]["query:global"]["whole_model"] is False
        assert report.selection["covered_actions"] == ["bump_a"]
        assert report.selection["unassessed_actions"] == ["bump_b"]


def test_irrelevant_exclusions_and_budget_are_diagnostic():
    class Signal(Event):
        ok: bool

    class A(Entity):
        n: int = Field(0, ge=0, le=1)

    class B(Entity):
        n: int = Field(0, ge=0, le=100)

    spec = Spec(
        id="excluded",
        name="Excluded",
        actions=[
            Action(id="a", pre=[A.n < 1], effect=[Add(A.n, 1)]),
            Action(id="b", pre=[B.n < 100], effect=[Add(B.n, 1)]),
            Action(id="event", pre=[Signal.ok], effect=[Set(B.n, 0)]),
        ],
        queries=[AlwaysHolds(A.n <= 1, id="safe")],
    )
    result = validate_spec(spec, checks=["safe"], max_states=3)
    assert result.verdict == "PASS"
    assert result.model_coverage["capped_explorations"] == 0
    assert result.selection["unassessed_actions"] == ["b", "event"]
    assert not result.selection["excluded_actions"]
    assert not result.model_findings
    assert validate_spec(spec, checks=["safe"], max_states=1).verdict == "INCONCLUSIVE"
    spec.actions[2].effect = [Set(A.n, 0)]  # now the exclusion affects the property
    assert validate_spec(spec, checks=["safe"], max_states=3).verdict == "INCONCLUSIVE"


def test_cli_mcp_trace_compact_and_library_agree(entry):
    expected = result_to_dict(validate(entry, checks=["safe_a"]))
    assert expected["verdict"] == "PASS" and expected["model_findings"] == []
    cli = CliRunner().invoke(
        app, ["check", str(entry), "--check", "safe_a", "--strict", "-f", "json"]
    )
    assert cli.exit_code == 0, cli.output
    assert stable(json.loads(cli.stdout)) == stable(expected)
    assert stable(check_spec(str(entry), checks=["safe_a"])) == stable(expected)
    compact = check_spec(str(entry), checks=["safe_a"], compact=True)
    short = compact
    assert short["verdict"] == expected["verdict"]
    assert short["selection"]["requested"] == expected["selection"]["requested"]
    assert short["selection"]["counts"]["unassessed_actions"] == len(
        expected["selection"]["unassessed_actions"]
    )
    assert compact["verdict"] == "PASS"
    terminal = CliRunner().invoke(app, ["check", str(entry), "--check", "safe_a"])
    assert terminal.exit_code == 0
    assert "Included in bounded exploration or safety proofs: bump_a" in terminal.stdout
    assert "Transition defects and fireability not assessed for: bump_b" in terminal.stdout
    native = trace_query(entry, "safe_a")
    assert native["verification_verdict"] == native["status"] == "PASS"
    assert native["selection"] == expected["selection"]
    assert stable(native["model_findings"]) == stable(expected["model_findings"])
    assert native == trace_spec(str(entry), "safe_a")


def test_tlc_export_only_filters_defect_assertions_not_transitions(entry):
    from analint.backends.tla import Target, export_tla
    from analint.validator.explorer import build_canonical_initials

    spec = prepare_model(entry).spec
    roots, _ = build_canonical_initials(spec)
    full = export_tla(spec, roots, target=Target("always", spec.queries[0].predicate))
    selected = export_tla(
        spec, roots, target=Target("always", spec.queries[0].predicate), defect_actions={"bump_a"}
    )
    assert selected.module == full.module
    assert selected.actions == full.actions
    assert "INVARIANT NoDefect_A0_bump_a" in selected.config
    assert "INVARIANT NoDefect_A1_bump_b" not in selected.config
    assert "INVARIANT NoDefect_A1_bump_b" in full.config


def test_unknown_dependency_analysis_keeps_the_whole_model(entry, monkeypatch):
    from analint.validator import slicing

    def unknown(*args):
        raise slicing._Unsliceable("future AST")

    monkeypatch.setattr(slicing, "_pred_vars", unknown)
    result = validate(entry, checks=["safe_a"])
    assert result.verdict == "PASS"
    assert result.selection["dependencies"]["query:safe_a"]["whole_model"] is True
    assert any(f.location == "invariant:bounded_b" for f in result.model_findings)


def test_proved_bridge_does_not_pull_in_unneeded_transitive_proofs(entry, monkeypatch):
    from analint.validator import explorer

    spec = prepare_model(entry).spec
    a = next(cls for cls in spec.entities if cls.__name__ == "A")
    b = next(cls for cls in spec.entities if cls.__name__ == "B")
    spec.invariants.append(Invariant(Or(a.n >= 0, b.n >= 0), id="bridge"))
    proved = []
    original = explorer._verify_grouped

    def record(pairs):
        proved.extend(inv.id for inv, _ in pairs)
        return original(pairs)

    monkeypatch.setattr(explorer, "_verify_grouped", record)
    result = validate_spec(spec, checks=["safe_a"])
    assert result.verdict == "PASS"
    assert proved == []
    assert result.selection["unassessed_actions"] == ["bump_b"]
    # A direct invariant proved without constraints needs no supporting proof,
    # including the bridge that mentions the same field.
    proved.clear()
    direct = validate_spec(spec, checks=["bounded_a"])
    assert direct.verdict == "PASS"
    assert proved == ["bounded_a"]


@pytest.mark.parametrize("sliced", [False, True])
def test_same_root_defect_routing_respects_selected_coverage_and_budgets(sliced):
    class A(Entity):
        n: int = 0

    class B(Entity):
        n: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="budget",
        name="Budget",
        actions=[Action(id="b", effect=[Add(B.n, 1)])],
        queries=[
            AlwaysHolds(A.n == 0, id="a", max_states=10),
            Reachable(B.n == 0, id="b", max_states=1),
        ],
    )
    a_only = validate_spec(spec, checks=["query:a"], sliced=sliced)
    assert a_only.verdict == "PASS"
    assert bool(a_only.model_findings) is not sliced
    assert a_only.selection["unassessed_actions"] == (["b"] if sliced else [])

    both = validate_spec(spec, checks=["query:a", "query:b"], sliced=sliced)
    assert all(q.status == "PASS" for q in both.query_results)
    assert both.selection["unassessed_actions"] == []
    assert both.verdict == ("PASS" if sliced else "FAIL")
    assert any(f.location == "action:b" for f in both.exploration_findings) is not sliced
    assert both.model_coverage["capped_explorations"] == 1
    assert both.model_coverage["scope"] == (
        "selected_slices_from_verification_roots" if sliced else "actions_from_verification_roots"
    )

    if sliced:
        # Give the check that owns b enough budget to find the same defect.
        spec.queries[1].max_states = 10
        enough = validate_spec(spec, checks=["query:a", "query:b"])
        assert enough.verdict == "FAIL"
        assert any(f.location == "action:b" for f in enough.exploration_findings)


def test_selected_invariant_explores_fewer_states(entry, monkeypatch):
    from analint.validator import explorer

    calls = []
    original = explorer._explore

    def record(spec, *args, **kwargs):
        graph = original(spec, *args, **kwargs)
        calls.append(([action.id for action in spec.actions], len(graph.states)))
        return graph

    monkeypatch.setattr(explorer, "_explore", record)
    full = validate(entry)
    full_states = sum(states for _, states in calls)
    calls.clear()
    selected = validate(entry, checks=["bounded_a"])
    assert full.verdict == "FAIL" and selected.verdict == "PASS"
    assert selected.invariant_results[0].status == full.invariant_results[0].status
    assert calls == [(["bump_a"], 4)]
    assert sum(states for _, states in calls) < full_states
