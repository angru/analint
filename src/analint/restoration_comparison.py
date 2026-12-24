"""Resolve source edits using completed full-review evidence."""

from __future__ import annotations

from analint.deletion_comparison import SOLVER_UNAVAILABLE
from analint.example_trials import deletion_id, occurrence, trial_status
from analint.guard_restorations import GUARD_REWRITE_REASONS


def resolve_source_rewrite(review: dict, rewrite: dict) -> dict | None:
    baseline = review["property_trials"]["baseline"]
    if baseline["verdict"] != "PASS" or not baseline["checks_present"]:
        return None
    component = rewrite["component"]
    if "definition" in rewrite or component in ("description", "scenarios"):
        if review["example_trials"]["status"] != "completed":
            return None
        if "definition" in rewrite:
            section = "resolved_name_extraction"
            reason = "Expanding the fresh name reproduces the previous module exactly."
        elif component == "description":
            section = "resolved_description_edit"
            reason = "Only the literal description changed, and all uses are declarative."
        else:
            section = "resolved_scenario_additions"
            reason = "Only checks were added. Removing them reproduces the previous source and model domain."
        resolution = {section: {**rewrite, "reason": reason}}
    else:
        if not _completed_trials(review):
            return None
        executions = [
            row for row in review["action_execution"] if row["action_id"] == rewrite["action_id"]
        ]
        if component == "action":
            resolution = _resolve_action_addition(review, rewrite, executions)
        elif not any(map(_accepted, executions)):
            return None
        elif component == "effect":
            resolution = _resolve_integer_effect_edit(review, rewrite)
        else:
            resolution = _resolve_guard_rewrite(review, rewrite)
    return {**review, **resolution, "open_reasons": {}} if resolution is not None else None


def _completed_trials(review: dict) -> bool:
    examples, properties = review["example_trials"], review["property_trials"]
    return _completed(examples) and (
        _completed(properties)
        or (properties["status"] == "skipped" and properties.get("skip_code") == "no_obligations")
    )


def _accepted(row: dict) -> bool:
    return bool(row["accepted_scenarios"] or row["accepted_flows"] or row["property_firings"])


def _recorded_status(row: dict) -> str:
    status = trial_status(row)
    return status if row.get("status") == status else "unresolved"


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
    return _recorded_status(row)


def _restoration_row(inventory: dict, rewrite: dict) -> dict | None:
    rows = inventory["rows"]
    if len(rows) == 1 and (
        rows[0]["action_id"],
        rows[0].get("target_index"),
        rows[0].get("target_path") or "",
    ) == (rewrite["action_id"], rewrite["index"], rewrite.get("path", "")):
        return rows[0]
    return None


def _completed(inventory: dict) -> bool:
    return inventory["status"] == "completed" and not inventory["pending"]


def _resolve_action_addition(review: dict, rewrite: dict, rows: list[dict]) -> dict | None:
    """Require accepted execution and detection of each expected deletion."""
    if len(rows) != 1:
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
        "action_execution": [
            resolved if item is row else item for item in review["action_execution"]
        ],
    }


def _resolve_integer_effect_edit(review: dict, rewrite: dict) -> dict | None:
    """Require independent detections of the current write's deletion and old value."""
    restorations = review["effect_restorations"]
    row = _restoration_row(restorations, rewrite)
    if row is None:
        return None
    deletion = _deletion_evidence(review, occurrence(rewrite))
    restoration_detected = _completed(restorations) and _recorded_status(row) == "detected"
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
        "effect_restorations": {**restorations, "rows": [resolved]},
    }


def _resolve_guard_rewrite(review: dict, rewrite: dict) -> dict | None:
    """Discharge only the reasons covered by the prepared identity proof and completed review."""
    deletions = review["rule_deletions"]
    if (
        deletions["status"] != "completed"
        or deletions["pending_comparisons"]
        or deletions["pending_groups"]
        or any(row["actionable"] for row in deletions["rows"] if row["status"] == "missed")
        or _deletion_evidence(review, occurrence(rewrite)) != "detected"
    ):
        return None
    restorations = review["guard_restorations"]
    row = _restoration_row(restorations, rewrite)
    if (
        not _completed(restorations)
        or row is None
        or _recorded_status(row) != "missed"
        or restorations["pending_comparisons"]
        or any(row["status"] == "missed" for row in review["effect_restorations"]["rows"])
    ):
        return None
    decision = row["comparison"]
    if review["open_reasons"].keys() != GUARD_REWRITE_REASONS or not (
        (decision["status"] == "same_transition" and decision.get("never_accepted") is False)
        or (decision["status"] == "unknown" and decision.get("reason") == SOLVER_UNAVAILABLE)
    ):
        return None
    return {
        "resolved_guard_rewrite": {
            **rewrite,
            "restoration_row_index": 0,
            "reason": "The isolated replacement produces the identical runtime predicate.",
        },
    }
