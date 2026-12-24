"""Compare the accepted transitions for each missed single-rule restoration."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.deletion_comparison import _check_time, _unknown
from analint.example_trials import deletion_id, occurrence
from analint.guard_restorations import GUARD_REWRITE_REASONS, RESTORATION_SECTIONS
from analint.property_trials import deletion_status
from analint.validator.explorer import build_canonical_initials
from analint.validator.run_budget import bounded_deadline, current_budget

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from analint.example_trials import Trial
    from analint.models.root import Spec

_SOLVER_UNAVAILABLE = "Optional Z3 solver is unavailable"


def _load_solver() -> Callable[[Spec, list[dict], Trial, float], dict] | None:
    try:
        from analint.mutation_smt import compare_restoration
    except (ImportError, OSError):
        return None
    return compare_restoration


def _focus(location: str) -> None:
    if (timer := current_budget.get()) is not None:
        timer.stage = "restoration_comparison"
        timer.backend = "z3"
        timer.focus(location)
        timer.poll()


def _misses(review: dict) -> Iterator[tuple[str, int, dict]]:
    for component, section in RESTORATION_SECTIONS.items():
        for index, row in enumerate(review[section]["rows"]):
            if row["status"] == "missed":
                yield component, index, row


def compare_restorations(spec: Spec, review: dict, trials: dict[str, dict[int, Trial]]) -> None:
    timer = current_budget.get()
    misses = list(_misses(review))
    if misses:
        _focus("restoration comparison setup")
        solver = _load_solver()
        roots, error = None, _SOLVER_UNAVAILABLE
        if solver is not None:
            roots, error = build_canonical_initials(spec.model_copy(update={"explore_states": []}))

        candidates: dict[str, list[tuple[str, int, dict]]] = {}
        for component, index, row in misses:
            candidates.setdefault(row["action_id"], []).append((component, index, row))
        for action_rows in candidates.values():
            deadline = bounded_deadline(monotonic() + 5)
            assert deadline is not None
            for component, index, row in action_rows:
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
                row["comparison"] = outcome
                if timer is not None:
                    timer.poll()
    finish_restoration_comparison(review)


def finish_restoration_comparison(review: dict) -> None:
    """Keep completed decisions and show which eligible misses remain pending."""
    for section in RESTORATION_SECTIONS.values():
        report = review[section]
        report["pending_comparisons"] = sum(
            row.setdefault("comparison", {"status": "pending"})["status"] == "pending"
            for row in report["rows"]
            if row["status"] == "missed"
        )


def resolve_source_rewrite(review: dict, rewrite: dict) -> dict | None:
    baseline = review["property_trials"]["baseline"]
    if baseline["verdict"] != "PASS" or not baseline["checks_present"]:
        return None
    if rewrite["component"] == "action":
        return resolve_action_addition(review, rewrite)
    if rewrite["component"] == "effect" and "definition" not in rewrite:
        return resolve_integer_effect_edit(review, rewrite)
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


def _completed_trials(review: dict) -> bool:
    examples, properties = review["example_trials"], review["property_trials"]
    return (
        examples["status"] == "completed"
        and not examples["pending"]
        and (
            (properties["status"] == "completed" and not properties["pending"])
            or (
                properties["status"] == "skipped"
                and properties.get("skip_code") == "no_obligations"
            )
        )
    )


def _accepted(row: dict) -> bool:
    return bool(row["accepted_scenarios"] or row["accepted_flows"] or row["property_firings"])


def _deletion_evidence(review: dict, identity: tuple[str, str, int, str]) -> str:
    rows = [r for r in review["rule_deletions"]["rows"] if occurrence(r) == identity]
    if len(rows) != 1:
        return "unresolved"
    (row,) = rows
    if (
        row.get("property_status") == "detected"
        and review["property_trials"]["status"] != "completed"
    ):
        return "unresolved"
    if row.get("status") == deletion_status(row):
        return row["status"]
    return "unresolved"


def resolve_action_addition(review: dict, rewrite: dict) -> dict | None:
    """Require accepted execution and detection of each expected deletion."""
    action_id = rewrite["action_id"]
    rows = [row for row in review["action_execution"] if row["action_id"] == action_id]
    if len(rows) != 1 or not _completed_trials(review):
        return None
    (row,) = rows
    if not _accepted(row):
        row["review_resolution"] = "Add an example that accepts the new action."
        return None
    for identity in rewrite["occurrences"]:
        if (status := _deletion_evidence(review, identity)) != "detected":
            advice = (
                "Test an acceptance or refusal that depends on this guard."
                if identity[1] == "pre"
                else "Assert a result that distinguishes this effect or branch."
            )
            row["review_resolution"] = (
                f"Deletion probe {status} for {deletion_id(*identity)}. {advice}"
            )
            return None
    resolved = {
        **row,
        "review_resolution": (
            "All rule deletions detected. Removing the new action and scenarios "
            "reproduces the previous source and model domain."
        ),
    }
    return {
        **review,
        "open_reasons": {},
        "action_execution": [
            resolved if item is row else item for item in review["action_execution"]
        ],
    }


def resolve_integer_effect_edit(review: dict, rewrite: dict) -> dict | None:
    """Require independent detections of the current write's deletion and old value."""
    action_id = rewrite["action_id"]
    identity = occurrence(rewrite)
    restorations = review["effect_restorations"]
    if (
        not _completed_trials(review)
        or len(restorations["rows"]) != 1
        or not any(
            row["action_id"] == action_id and _accepted(row) for row in review["action_execution"]
        )
    ):
        return None
    (row,) = restorations["rows"]
    if (row["action_id"], row.get("target_index")) != (action_id, rewrite["index"]) or row.get(
        "target_path"
    ):
        return None

    deletion = _deletion_evidence(review, identity)
    restoration_detected = (
        restorations["status"] == "completed"
        and not restorations["pending"]
        and row["status"] == "detected"
        and bool(row.get("first_failure"))
        and (
            (row["example_status"], row["property_status"]) == ("detected", "not_needed")
            or (
                row["example_status"] in ("missed", "untested")
                and row["property_status"] == "detected"
            )
        )
    )
    reasons = []
    if deletion != "detected":
        reasons.append(
            f"Deletion probe {deletion}. Assert a result that differs from leaving the field unchanged."
        )
    if not restoration_detected:
        status = "missed" if row["status"] == "missed" else "unresolved"
        reasons.append(
            f"Restoration probe {status}. Assert a result that distinguishes the new operand from the old value."
        )
    if reasons:
        row["review_resolution"] = " ".join(reasons)
        return None
    # Return a separate inventory so interruption retains the original open review.
    resolved = {
        **row,
        "review_resolution": (
            "Deletion and restoration were independently detected. Restoring the old operand"
            + (" and removing only added scenarios" if rewrite["scenario_ids"] else "")
            + " reproduces the previous source."
        ),
    }
    return {
        **review,
        "open_reasons": {},
        "effect_restorations": {**restorations, "rows": [resolved]},
    }


def resolve_guard_rewrite(review: dict, rewrite: dict) -> dict | None:
    """Discharge only the reasons covered by the prepared identity proof and completed review."""
    action_id = rewrite["action_id"]
    identity = occurrence(rewrite)
    if not any(
        row["action_id"] == action_id
        and (row["accepted_scenarios"] or row["accepted_flows"] or row["property_firings"])
        for row in review["action_execution"]
    ):
        return None
    deletions = review["rule_deletions"]
    if (
        deletions["status"] != "completed"
        or deletions["pending_comparisons"]
        or deletions["pending_groups"]
        or not _completed_trials(review)
        or any(row["actionable"] for row in deletions["rows"] if row["status"] == "missed")
        or _deletion_evidence(review, identity) != "detected"
    ):
        return None
    restorations = review["guard_restorations"]
    if (
        restorations["status"] != "completed"
        or restorations["pending"]
        or len(restorations["rows"]) != 1
        or restorations["rows"][0]["status"] != "missed"
        or restorations["pending_comparisons"]
        or any(row["status"] == "missed" for row in review["effect_restorations"]["rows"])
    ):
        return None
    (row,) = restorations["rows"]
    decision = row["comparison"]
    if (
        row["action_id"] != action_id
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
