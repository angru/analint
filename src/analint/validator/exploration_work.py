"""Invocation-local accounting for exploration and engine work."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import TYPE_CHECKING, TypedDict, cast
from weakref import WeakKeyDictionary

from analint.models.query import query_budget
from analint.reporter.base import QueryResult
from analint.validator.run_budget import current_budget

if TYPE_CHECKING:
    from analint.models.root import Query, Spec
    from analint.reporter.base import ValidationResult
    from analint.validator.explorer import Exploration


class Stage(TypedDict):
    stage: str
    backend: str
    phase: str
    root_source: str
    location: str
    calls: int
    elapsed_ms: float
    coverage_self_ms: float
    nested_coverage_ms: float


class ExplorationWork:
    def __init__(self, *, portfolio: bool) -> None:
        self.portfolio = portfolio
        self.phase = "canonical"
        self.root_source = "canonical"
        self.location: str | None = None
        self.coverage_depth = 0
        self.child_ms = 0.0
        self.coverage_ms = 0.0
        self.stages: dict[tuple[str, str, str, str, str], Stage] = {}
        self.change_rule_fallbacks: list[dict] = []
        self.change_rule_groups: list[dict] = []
        self.graphs: list[dict] = []
        self.tlc_runs: list[dict] = []
        self.ids: WeakKeyDictionary[Exploration, int] = WeakKeyDictionary()
        self.native_results: dict[str, int | None] = {}

    def query_phase(self, query: Query) -> None:
        from analint.validator.derived_proof import root_source

        self.phase = f"query:{query.id}"
        self.root_source = root_source(query)

    def shared_rules(self, backend: str, location: str, indices: list[int]) -> None:
        if len(indices) > 1:
            self.change_rule_groups.append(
                {
                    "backend": backend,
                    "location": location,
                    "root_source": self.root_source,
                    "rules": [index + 1 for index in indices],
                }
            )

    def native(self, exp: Exploration, budget: int, *, projected: bool, origin: str) -> None:
        number = len(self.graphs) + 1
        self.ids[exp] = number
        self.graphs.append(
            {
                "id": number,
                "phase": self.phase,
                "root_source": self.root_source,
                "roots": len(exp.roots),
                "budget": budget,
                "projection": projected,
                "origin": origin,
                "states": exp.state_count,
                "complete": not exp.capped and not exp.excluded,
                "capped": exp.capped,
                "excluded_actions": len(exp.excluded),
            }
        )

    def link(self, prop: str, graph: Exploration | None) -> None:
        self.native_results[prop] = self.ids.get(graph) if graph is not None else None

    def stage(
        self,
        stage: str,
        backend: str,
        elapsed_ms: float,
        coverage_self_ms: float,
        nested_coverage_ms: float,
    ) -> None:
        location = self.location or self.phase
        key = stage, backend, self.phase, self.root_source, location
        row = self.stages.get(key)
        if row is None:
            row = Stage(
                stage=stage,
                backend=backend,
                phase=self.phase,
                root_source=self.root_source,
                location=location,
                calls=0,
                elapsed_ms=0.0,
                coverage_self_ms=0.0,
                nested_coverage_ms=0.0,
            )
            self.stages[key] = row
        row["calls"] += 1
        row["elapsed_ms"] += elapsed_ms
        row["coverage_self_ms"] += coverage_self_ms
        row["nested_coverage_ms"] += nested_coverage_ms

    def report(
        self, result: ValidationResult, spec: Spec | None, budget: int | None, tlc: bool
    ) -> dict:
        from analint.validator.derived_proof import root_source

        properties = {}
        if spec is not None:
            queries = {q.id or type(q).__name__: q for q in spec.queries}
            for check in [*result.invariant_results, *result.query_results]:
                if isinstance(check, QueryResult):
                    name = f"query:{check.query_id}"
                    query = queries[check.query_id]
                else:
                    name = f"invariant:{check.invariant_id}"
                    query = queries.get(check.root_query_id) if check.root_query_id else None
                source, limit = (
                    (root_source(query), query_budget(query, spec.max_states, budget))
                    if query is not None
                    else ("canonical", budget or spec.max_states)
                )
                properties[name] = {
                    "root_source": source,
                    "budget": limit,
                    "reported_states": check.states_explored,
                    "backend": check.backend or "native",
                    "native_graph_id": self.native_results.get(name),
                }
        native_states = sum(g["states"] for g in self.graphs if g["origin"] == "built")
        tlc_states = [run["distinct_states"] for run in self.tlc_runs]
        return {
            "native_graphs": self.graphs,
            "native_states_built": native_states,
            "total_search_states": None if None in tlc_states else native_states + sum(tlc_states),
            "tlc_requested": tlc,
            "max_reported_states_per_check": max(
                (cast(int, p["reported_states"]) for p in properties.values()), default=None
            ),
            "properties": properties,
            "tlc_runs": self.tlc_runs,
            "change_rule_groups": self.change_rule_groups,
            **(
                {
                    "stages": list(self.stages.values()),
                    "change_rule_fallbacks": self.change_rule_fallbacks,
                }
                if self.portfolio
                else {}
            ),
        }


current_work: ContextVar[ExplorationWork | None] = ContextVar(
    "analint_exploration_work", default=None
)


@contextmanager
def measure_work(enabled: bool, *, portfolio: bool) -> Generator[ExplorationWork | None]:
    work = ExplorationWork(portfolio=portfolio) if enabled else None
    token = current_work.set(work)
    try:
        yield work
    finally:
        current_work.reset(token)


@contextmanager
def measure_stage(stage: str, backend: str, location: str | None = None) -> Generator[None]:
    if (budget := current_budget.get()) is not None:
        with budget.measure(stage, backend, location), _record_stage(stage, backend, location):
            yield
        return
    with _record_stage(stage, backend, location):
        yield


@contextmanager
def _record_stage(stage: str, backend: str, location: str | None) -> Generator[None]:
    work = current_work.get()
    if work is None or not work.portfolio:
        yield
        return
    previous = work.location
    if location is not None:
        work.location = location
    previous_coverage = work.coverage_ms
    parent_child_ms = work.child_ms
    work.child_ms = 0.0
    is_coverage = stage == "action_coverage"
    work.coverage_depth += is_coverage
    started = perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (perf_counter() - started) * 1000
        coverage_self_ms = elapsed_ms - work.child_ms if work.coverage_depth else 0.0
        work.stage(
            stage, backend, elapsed_ms, coverage_self_ms, work.coverage_ms - previous_coverage
        )
        if is_coverage and work.coverage_depth == 1:
            work.coverage_ms += elapsed_ms
        work.child_ms = parent_child_ms + elapsed_ms
        work.coverage_depth -= is_coverage
        work.location = previous
