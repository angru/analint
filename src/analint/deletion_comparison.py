"""Classify full-review misses using accepted transitions on legal inputs."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.example_trials import deletion_id, deletion_trial, occurrence
from analint.models.action import Action
from analint.models.root import Spec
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
    """Record each completed comparison on its occurrence."""
    inventory = review["rule_deletions"]
    misses = [row for row in inventory["rows"] if row["status"] == "missed"]
    groups = inventory.setdefault("groups", [])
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
                _, part, index, path = occurrence(row)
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
                row["comparison"] = outcome
                if part == "pre" and outcome["status"] == "same_transition":
                    equal_guards.append(row)
            if comparison is not None and len(equal_guards) >= 2:
                location = f"action:{action_id} (joint guard deletions)"
                _focus(location)
                try:
                    variant = _joint_variant(action, equal_guards, deadline)
                    outcome = {"status": comparison.compare(variant)}
                except (Unsupported, TimeoutError) as exc:
                    outcome = _unknown(exc)
                _focus(location)
                groups.append(_group(action_id, equal_guards, outcome))
    finish_deletion_comparison(review)


def _group(action_id: str, members: list[dict], outcome: dict) -> dict:
    return {
        "action_id": action_id,
        **outcome,
        "members": [
            {key: member[key] for key in ("index", "path") if key in member} for member in members
        ],
    }


def finish_deletion_comparison(review: dict) -> None:
    """Derive pending work and guidance from the recorded outcomes."""
    inventory = review["rule_deletions"]
    rows = [row for row in inventory["rows"] if row["status"] == "missed"]
    joint = inventory.setdefault("groups", [])
    groups = {group["action_id"]: group for group in joint}
    equal_guards: dict[str, list[dict]] = {}
    pending_guards = set()
    for row in rows:
        status = row.setdefault("comparison", {"status": "pending"})["status"]
        if row["component"] == "pre":
            if status == "same_transition":
                equal_guards.setdefault(row["action_id"], []).append(row)
            elif status == "pending":
                pending_guards.add(row["action_id"])
    for action_id, members in equal_guards.items():
        if len(members) >= 2:
            if action_id not in groups:
                group = _group(action_id, members, {"status": "pending"})
                joint.append(group)
                groups[action_id] = group
            for member in members:
                member["group"] = action_id
    for row in rows:
        action_id = row["action_id"]
        row["actionable"] = row["comparison"]["status"] != "same_transition" or (
            row["component"] == "pre"
            and (
                action_id in pending_guards
                or ("group" in row and groups[action_id]["status"] != "same_transition")
            )
        )
    inventory["pending_comparisons"] = sum(row["comparison"]["status"] == "pending" for row in rows)
    inventory["pending_groups"] = sum(group["status"] == "pending" for group in joint)
