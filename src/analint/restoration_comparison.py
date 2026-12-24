"""Compare the accepted transitions for each missed single-rule restoration."""

from __future__ import annotations

from collections.abc import Iterator
from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.deletion_comparison import _check_time, _unknown
from analint.guard_restorations import GUARD_REWRITE_REASONS, RESTORATION_SECTIONS
from analint.reporter.rule_deletions import _occurrence
from analint.validator.explorer import build_canonical_initials
from analint.validator.run_budget import bounded_deadline, current_budget

if TYPE_CHECKING:
    from collections.abc import Callable

    from analint.example_trials import Trial
    from analint.models.root import Spec

_SOLVER_UNAVAILABLE = "Optional Z3 solver is unavailable"


def _load_solver() -> Callable[[Spec, list[dict], Trial, float], dict] | None:
    try:
        from analint.mutation_smt import compare_restoration
    except (ImportError, OSError):
        return None
    return compare_restoration


def _misses(review: dict) -> Iterator[dict]:
    for component, section in RESTORATION_SECTIONS.items():
        for index, row in enumerate(review[section]["rows"]):
            if row["status"] == "missed":
                yield {
                    "component": component,
                    "row_index": index,
                    "action_id": row["action_id"],
                }


def _focus(location: str) -> None:
    if (timer := current_budget.get()) is not None:
        timer.stage = "restoration_comparison"
        timer.backend = "z3"
        timer.focus(location)
        timer.poll()


def compare_restorations(spec: Spec, review: dict, trials: dict[str, dict[int, Trial]]) -> None:
    timer = current_budget.get()
    rows: list[dict] = []
    review["restoration_comparison"] = {"rows": rows}
    misses = list(_misses(review))
    if misses:
        _focus("restoration comparison setup")
        solver = _load_solver()
        roots, error = None, _SOLVER_UNAVAILABLE
        if solver is not None:
            roots, error = build_canonical_initials(spec.model_copy(update={"explore_states": []}))

        candidates: dict[str, list[dict]] = {}
        for row in misses:
            candidates.setdefault(row["action_id"], []).append(row)
        for action_rows in candidates.values():
            deadline = bounded_deadline(monotonic() + 5)
            assert deadline is not None
            for row in action_rows:
                component, index = row["component"], row["row_index"]
                trial = trials.get(component, {}).get(index)
                _focus(f"action:{row['action_id']} {component} restoration row {index}")
                try:
                    if solver is None or not roots:
                        raise Unsupported(error or "No usable canonical roots")
                    if trial is None:
                        raise Unsupported("Prepared restoration is unavailable")
                    _check_time(deadline)
                    outcome = solver(spec, roots, trial, deadline)
                except (Unsupported, TimeoutError) as exc:
                    if timer is not None:
                        timer.poll()
                    outcome = _unknown(exc)
                rows.append({**row, **outcome})
                if timer is not None:
                    timer.poll()
    finish_restoration_comparison(review)


def finish_restoration_comparison(review: dict) -> None:
    """Keep completed decisions and show which eligible misses remain pending."""
    decided = {
        (row["component"], row["row_index"]): row
        for row in review.get("restoration_comparison", {}).get("rows", [])
    }
    rows = [
        decided.get((row["component"], row["row_index"]), {**row, "status": "pending"})
        for row in _misses(review)
    ]
    pending = sum(row["status"] == "pending" for row in rows)
    review["restoration_comparison"] = {
        "status": "interrupted" if pending else "completed",
        "rows": rows,
        "pending": pending,
    }


def resolve_source_rewrite(review: dict, rewrite: dict) -> dict | None:
    baseline = review["property_trials"]["baseline"]
    if baseline["verdict"] != "PASS" or not baseline["checks_present"]:
        return None
    if "definition" in rewrite or rewrite["component"] in ("description", "scenarios"):
        if review["example_trials"]["status"] != "completed":
            return None
        if "definition" in rewrite:
            section = "resolved_name_extraction"
            reason = "Expanding the fresh name reproduces the previous module exactly."
        elif rewrite["component"] == "description":
            section = "resolved_description_edit"
            reason = "Only the literal description changed, and all uses are declarative."
        else:
            section = "resolved_scenario_additions"
            reason = "Only checks were added. Removing them reproduces the previous source and model domain."
        return {
            **review,
            "open_reasons": {},
            section: {**rewrite, "reason": reason},
        }
    return resolve_guard_rewrite(review, rewrite)


def resolve_guard_rewrite(review: dict, rewrite: dict) -> dict | None:
    """Discharge only the reasons covered by the prepared identity proof and completed review."""
    action_id = rewrite["action_id"]
    occurrence = _occurrence(rewrite)
    if not any(
        row["action_id"] == action_id
        and (row["accepted_scenarios"] or row["accepted_flows"] or row["property_firings"])
        for row in review["action_execution"]
    ):
        return None
    deletions = review["rule_deletions"]
    comparison = review["deletion_comparison"]
    if (
        deletions["status"] != "completed"
        or comparison["status"] != "completed"
        or any(row["actionable"] for row in comparison["rows"])
        or not any(
            _occurrence(row) == occurrence and row["status"] == "detected"
            for stage in ("example_trials", "property_trials")
            for row in review[stage]["rows"]
        )
    ):
        return None
    restorations = review["guard_restorations"]
    decisions = review["restoration_comparison"]
    if (
        restorations["status"] != "completed"
        or restorations["pending"]
        or len(restorations["rows"]) != 1
        or restorations["rows"][0]["status"] != "missed"
        or decisions["status"] != "completed"
        or len(decisions["rows"]) != 1
    ):
        return None
    (decision,) = decisions["rows"]
    if (
        (decision["action_id"], decision["component"], decision["row_index"])
        != (action_id, "pre", 0)
        or not (
            (decision["status"] == "same_transition" and decision.get("never_accepted") is False)
            or (decision["status"] == "unknown" and decision.get("reason") == _SOLVER_UNAVAILABLE)
        )
        or review["open_reasons"].keys() != GUARD_REWRITE_REASONS
    ):
        return None
    return {
        **review,
        "open_reasons": {},
        "resolved_guard_rewrite": {
            **rewrite,
            "restoration_row_index": 0,
            "reason": "The isolated replacement produces the identical runtime predicate.",
        },
    }
