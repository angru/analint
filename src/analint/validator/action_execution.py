"""Execution observations for the opt-in full change review."""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from analint.models.flow import Refused, step_action
from analint.models.scenario import Expect

if TYPE_CHECKING:
    from analint.reporter.base import InvariantResult, QueryResult, ValidationResult
    from analint.validator.selection import Selection


_scope: ContextVar[frozenset[str]] = ContextVar("action_execution_scope", default=frozenset())


@contextmanager
def collect_firings(scope: dict | None) -> Generator[None]:
    token = _scope.set(frozenset(scope["actions"]) if scope is not None else frozenset())
    try:
        yield
    finally:
        _scope.reset(token)


def report_exact_firings(
    result: InvariantResult | QueryResult, action_ids: Iterable[str], fired: set[str]
) -> None:
    """Record the property's own actions on a complete, exact passing graph."""
    missing = []
    scope = _scope.get()
    observations = {}
    for action_id in action_ids:
        did_fire = action_id in fired
        if not did_fire:
            missing.append(action_id)
        if action_id in scope:
            observations[action_id] = did_fire
    if missing:
        result.never_fired["canonical"] = sorted(missing)
    if observations:
        result.exact_firings["canonical"] = observations


def report_action_execution(result: ValidationResult, selection: Selection | None) -> None:
    if result.change_review is None or result.never_fired_scope is None:
        return
    rows: dict[str, dict] = {
        action_id: {
            "action_id": action_id,
            "accepted_scenarios": [],
            "refused_scenarios": [],
            "accepted_flows": [],
            "refused_flows": [],
            "property_firings": [],
            "property_misses": [],
            "property_evidence": "unavailable",
        }
        for action_id in sorted(result.never_fired_scope["actions"])
    }

    if selection is not None:
        # Structural validation has checked membership by identity. Use the
        # loaded concrete actions of completed, passing examples.
        passed_scenarios = {item.scenario_id for item in result.scenario_results if item.passed}
        for scenario in sorted(selection.scenarios, key=lambda item: item.id):
            if scenario.id in passed_scenarios and scenario.action.id in rows:
                group = (
                    "refused_scenarios"
                    if scenario.expected == Expect.FAIL
                    else "accepted_scenarios"
                )
                rows[scenario.action.id][group].append(scenario.id)
        passed_flows = {item.flow_id for item in result.flow_results if item.passed}
        for flow in sorted(selection.flows, key=lambda item: item.id):
            if flow.id in passed_flows:
                for entry in flow.steps:
                    action = step_action(entry)
                    if action is not None and action.id in rows:
                        group = "refused_flows" if isinstance(entry, Refused) else "accepted_flows"
                        examples = rows[action.id][group]
                        if flow.id not in examples:
                            examples.append(flow.id)

    for kind, checks in (("invariant", result.invariant_results), ("query", result.query_results)):
        for check in sorted(checks, key=lambda item: getattr(item, f"{kind}_id")):
            for root, observations in sorted(check.exact_firings.items()):
                for action_id, fired in observations.items():
                    if action_id in rows:
                        row = rows[action_id]
                        row["property_evidence"] = "exact"
                        row["property_firings" if fired else "property_misses"].append(
                            {"kind": kind, "id": getattr(check, f"{kind}_id"), "root_group": root}
                        )
    result.change_review["action_execution"] = list(rows.values())
