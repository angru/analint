# ty: ignore[invalid-argument-type, invalid-assignment]
"""Action coverage from supplementary roots survives symbolic closure reuse."""

import pytest

from analint import Action, DeadActions, Entity, Reachable, Set, Spec
from analint.backends.fast.graph import Graph, GraphRules
from analint.backends.fast.native import LimitReached
from analint.reporter.base import Code, QueryStatus, Verdict
from analint.validator.engine import validate_spec


class World(Entity):
    ready: bool = False
    broken: bool = False
    variant: bool = False


def model(broken):
    advance = Action(id="advance", effect=[Set(World.ready, True)])
    observe = Action(id="observe", pre=[World.ready == True], post=[World.broken == False])  # noqa: E712
    roots = [[World(broken=broken)], [World(broken=broken, variant=True)]]
    reachable = Reachable(World.ready == True, id="ready", given_any=roots)  # noqa: E712
    usable = DeadActions(id="usable", given_any=roots)
    return Spec(
        id="supplementary",
        name="Supplementary coverage",
        actions=[advance, observe],
        queries=[reachable, usable],
    )


@pytest.mark.parametrize("sliced", [True, False])
@pytest.mark.parametrize("broken", [False, True])
def test_supplementary_roots_stock(sliced, broken):
    result = validate_spec(model(broken), sliced=sliced)
    assert result.query_results[0].status == QueryStatus.PASS
    assert result.verdict == (Verdict.FAIL if broken else Verdict.PASS)
    assert (
        any(
            finding.code == Code.POSTCONDITION_VIOLATED and finding.location == "action:observe"
            for finding in result.exploration_findings
        )
        is broken
    )


class Uncached(dict):
    def __setitem__(self, key, value):
        pass


@pytest.mark.parametrize("broken", [False, True])
def test_supplementary_roots_fast(monkeypatch, broken):
    spec = model(broken)
    reused = validate_spec(spec, fast=True, explain_work=True)

    original = GraphRules.__init__

    def disable_reuse(self, spec):
        original(self, spec)
        self.closures = Uncached()
        self.domains = Uncached()

    monkeypatch.setattr(GraphRules, "__init__", disable_reuse)
    fresh = validate_spec(spec, fast=True, explain_work=True)

    assert reused.verdict == fresh.verdict == (Verdict.FAIL if broken else Verdict.PASS)
    assert reused.exploration_findings == fresh.exploration_findings
    assert (
        any(
            finding.code == Code.POSTCONDITION_VIOLATED and finding.location == "action:observe"
            for finding in reused.exploration_findings
        )
        is broken
    )
    assert [
        (query.status, query.backend, query.states_explored, query.findings, query.slice)
        for query in reused.query_results
    ] == [
        (query.status, query.backend, query.states_explored, query.findings, query.slice)
        for query in fresh.query_results
    ]

    assert reused.exploration_work is not None
    coverage = [row for row in reused.exploration_work["stages"] if row["phase"] == "query:ready"]
    assert any(
        row["stage"] == "closure_cache_hit" and row["coverage_self_ms"] > 0 for row in coverage
    )
    total = sum(row["elapsed_ms"] for row in coverage if row["stage"] == "action_coverage")
    assert sum(row["coverage_self_ms"] for row in coverage) == pytest.approx(total)


def test_closure_import_limit_retries_saturation(monkeypatch):
    original = Graph._import_refs
    refused = []

    def limit_closure_import(self, source, imports, refs):
        if refs == [source.reached]:
            refused.append(source)
            raise LimitReached("simulated closure import limit")
        return original(self, source, imports, refs)

    monkeypatch.setattr(Graph, "_import_refs", limit_closure_import)
    result = validate_spec(model(False), fast=True)

    assert refused
    assert result.verdict == Verdict.PASS
    assert all(query.backend == "bdd" for query in result.query_results)
    assert not result.exploration_findings
