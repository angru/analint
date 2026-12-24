"""Classify full-review misses using accepted transitions on legal inputs."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.example_trials import deletion_id, deletion_trial
from analint.models.action import Action
from analint.models.root import Spec
from analint.reporter.rule_deletions import _occurrence
from analint.validator.explorer import build_canonical_initials
from analint.validator.run_budget import bounded_deadline, current_budget

if TYPE_CHECKING:
    from analint.mutation_smt import DeletionComparison


def _load_solver() -> type[DeletionComparison] | None:
    try:
        from analint.mutation_smt import DeletionComparison
    except ImportError:
        return None
    return DeletionComparison


def _focus(location: str) -> None:
    if (timer := current_budget.get()) is not None:
        timer.stage = "deletion_comparison"
        timer.backend = "z3"
        timer.focus(location)
        timer.poll()


def _unknown(error: Unsupported | TimeoutError) -> dict:
    return {
        "status": "unknown",
        "reason": "Action comparison time limit exceeded"
        if isinstance(error, TimeoutError)
        else str(error),
    }


def _check_time(deadline: float) -> None:
    if (timer := current_budget.get()) is not None:
        timer.poll()
    if monotonic() >= deadline:
        raise TimeoutError


def _joint_variant(action: Action, rows: list[dict], deadline: float) -> Action:
    _check_time(deadline)
    positions = {
        (row["index"], tuple(row["path"].split(".")) if "path" in row else ()) for row in rows
    }
    if len(positions) != len(rows):
        raise Unsupported("Ambiguous joint guard occurrences")

    def order(position: tuple[int, tuple[str, ...]]) -> tuple[int, tuple[tuple[int, str], ...]]:
        index, path = position
        return index, tuple((int(part), "") if part.isdecimal() else (-1, part) for part in path)

    # Reverse index order keeps each path valid in the copy. A removed
    # ancestor already removes every selected occurrence below it.
    for index, path in sorted(positions, key=order, reverse=True):
        _check_time(deadline)
        if any((index, path[:i]) in positions for i in range(len(path))):
            continue
        action = deletion_trial(action, "pre", index, ".".join(path)).variant
    return action


def compare_deletions(spec: Spec, review: dict) -> None:
    """Stream finished decisions before publishing the ordered report."""
    section: dict = {"rows": [], "groups": []}
    review["deletion_comparison"] = section
    misses = review["rule_deletions"]["missed"]
    if misses:
        _focus("deletion comparison setup")
        solver = _load_solver()
        roots, error = None, "Optional Z3 solver is unavailable"
        if solver is not None:
            roots, error = build_canonical_initials(spec.model_copy(update={"explore_states": []}))

        candidates: dict[str, list[dict]] = {}
        for row in misses:
            candidates.setdefault(row["action_id"], []).append(row)
        actions = {action.id: action for action in spec.actions}
        for action_id, rows in candidates.items():
            action = actions[action_id]
            comparison = None
            unavailable = {}
            _focus(f"action:{action_id}")
            deadline = bounded_deadline(monotonic() + 5)
            assert deadline is not None
            try:
                if solver is None:
                    raise Unsupported(error)
                if not roots:
                    raise Unsupported(error or "No usable canonical roots")
                comparison = solver(spec, roots, action, deadline)
            except (Unsupported, TimeoutError) as exc:
                unavailable = _unknown(exc)
            equal_guards = []
            for row in rows:
                _, part, index, path = _occurrence(row)
                location = f"action:{deletion_id(action_id, part, index, path)}"
                _focus(location)
                outcome = unavailable
                if comparison is not None:
                    try:
                        if comparison.never_accepted:
                            outcome = {"status": "never_accepted"}
                        else:
                            _check_time(deadline)
                            trial = deletion_trial(action, part, index, path)
                            outcome = {"status": comparison.compare(trial.variant)}
                    except (Unsupported, TimeoutError) as exc:
                        outcome = _unknown(exc)
                _focus(location)
                decided = {**row, **outcome}
                section["rows"].append(decided)
                if part == "pre" and outcome["status"] == "same_transition":
                    equal_guards.append(decided)
            if comparison is not None and len(equal_guards) >= 2:
                location = f"action:{action_id} (joint guard deletions)"
                _focus(location)
                try:
                    variant = _joint_variant(action, equal_guards, deadline)
                    outcome = {"status": comparison.compare(variant)}
                except (Unsupported, TimeoutError) as exc:
                    outcome = _unknown(exc)
                _focus(location)
                section["groups"].append({"action_id": action_id, **outcome})
    finish_deletion_comparison(review)


def finish_deletion_comparison(review: dict) -> None:
    """Rebuild the public view from finished comparisons, including on interruption."""
    section = review.get("deletion_comparison", {})
    decided = {
        _occurrence(row): row for row in section.get("rows", []) if row["status"] != "pending"
    }
    rows = [
        {**decided.get(_occurrence(row), {**row, "status": "pending"})}
        for row in review["rule_deletions"]["missed"]
    ]
    groups = {g["action_id"]: g for g in section.get("groups", []) if g["status"] != "pending"}
    equal_guards: dict[str, list[dict]] = {}
    pending_guards = set()
    for row in rows:
        if row["component"] == "pre":
            if row["status"] == "same_transition":
                equal_guards.setdefault(row["action_id"], []).append(row)
            elif row["status"] == "pending":
                pending_guards.add(row["action_id"])
    joint = []
    for action_id, members in equal_guards.items():
        if len(members) >= 2:
            group = groups.get(action_id, {"action_id": action_id, "status": "pending"})
            joint.append(
                {
                    **group,
                    "members": [
                        {key: member[key] for key in ("index", "path") if key in member}
                        for member in members
                    ],
                }
            )
            for member in members:
                member["group"] = action_id
    for row in rows:
        action_id = row["action_id"]
        row["actionable"] = row["status"] != "same_transition" or (
            row["component"] == "pre"
            and (
                action_id in pending_guards
                or ("group" in row and groups.get(action_id, {}).get("status") != "same_transition")
            )
        )
    pending = sum(row["status"] == "pending" for row in rows)
    pending_groups = sum(group["status"] == "pending" for group in joint)
    review["deletion_comparison"] = {
        "status": "interrupted" if pending or pending_groups else "completed",
        "rows": rows,
        "groups": joint,
        "pending": pending,
        "pending_groups": pending_groups,
    }
