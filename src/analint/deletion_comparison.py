"""Classify full-review misses using accepted transitions on legal inputs."""

from __future__ import annotations

from functools import cache
from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.example_trials import deletion_id, deletion_trial, occurrence
from analint.guard_restorations import RESTORATION_SECTIONS
from analint.models.action import Action
from analint.models.root import Spec
from analint.validator.explorer import build_canonical_initials
from analint.validator.run_budget import bounded_deadline, current_budget

if TYPE_CHECKING:
    from collections.abc import Callable

    from analint.example_trials import Trial
    from analint.mutation_smt import DeletionComparison

SOLVER_UNAVAILABLE = "Optional Z3 solver is unavailable"
type Solver = tuple[type[DeletionComparison], Callable[[Spec, list[dict], Trial, float], dict]]
type Preparation = tuple[Solver | None, list[dict] | None, dict | None]


def _load_solver() -> Solver | None:
    try:
        from analint.mutation_smt import DeletionComparison, compare_restoration
    except (ImportError, OSError):
        return None
    return DeletionComparison, compare_restoration


def _focus(stage: str, location: str) -> None:
    if (timer := current_budget.get()) is not None:
        timer.stage = stage
        timer.backend = "z3"
        timer.focus(location)


def _poll() -> None:
    if (timer := current_budget.get()) is not None:
        timer.poll()


def _unknown(error: Unsupported | TimeoutError) -> dict:
    return {
        "status": "unknown",
        "reason": "Action comparison time limit exceeded"
        if isinstance(error, TimeoutError)
        else str(error),
    }


def _check_time(deadline: float) -> None:
    _poll()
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


def compare_review(spec: Spec, review: dict, trials: dict[str, dict[int, Trial]]) -> None:
    """Compare misses after all replays, sharing preparation across both stages."""

    @cache
    def prepare() -> Preparation:
        solver = _load_solver()
        if solver is None:
            return None, None, _unknown(Unsupported(SOLVER_UNAVAILABLE))
        roots, error = build_canonical_initials(spec.model_copy(update={"explore_states": []}))
        unavailable = None if roots else _unknown(Unsupported(error or "No usable canonical roots"))
        return solver, roots, unavailable

    _compare_misses(spec, review, trials, prepare, restoring=False)
    finish_deletion_comparison(review)
    _compare_misses(spec, review, trials, prepare, restoring=True)
    finish_restoration_comparison(review)


def _compare_misses(
    spec: Spec,
    review: dict,
    trials: dict[str, dict[int, Trial]],
    prepare: Callable[[], Preparation],
    *,
    restoring: bool,
) -> None:
    stage = "restoration_comparison" if restoring else "deletion_comparison"
    sections = RESTORATION_SECTIONS if restoring else {"deletion": "rule_deletions"}
    candidates: dict[str, list[tuple[str, int, dict]]] = {}
    for component, section in sections.items():
        for index, row in enumerate(review[section]["rows"]):
            if row["status"] == "missed":
                if not candidates:
                    _focus(stage, stage.replace("_", " ") + " setup")
                candidates.setdefault(row["action_id"], []).append((component, index, row))
    if not candidates:
        return
    solver, roots, preparation_error = prepare()
    deletion_solver, restoration_solver = solver if solver is not None else (None, None)
    actions = {action.id: action for action in spec.actions}
    for action_id, rows in candidates.items():
        if not restoring:
            _focus(stage, f"action:{action_id}")
        deadline = bounded_deadline(monotonic() + 5)
        assert deadline is not None
        comparison = None
        unavailable = preparation_error
        if not restoring and deletion_solver is not None and roots:
            try:
                comparison = deletion_solver(spec, roots, actions[action_id], deadline)
            except (Unsupported, TimeoutError) as exc:
                unavailable = _unknown(exc)
        equal_guards = []
        for component, index, row in rows:
            if restoring:
                location = f"action:{action_id} {component} restoration row {index}"
            else:
                identity = occurrence(row)
                location = f"action:{deletion_id(*identity)}"
            _focus(stage, location)
            outcome = unavailable
            if outcome is None:
                try:
                    if restoring:
                        trial = trials.get(component, {}).get(index)
                        if trial is None:
                            raise Unsupported("Prepared restoration is unavailable")
                        _check_time(deadline)
                        assert restoration_solver is not None and roots
                        outcome = restoration_solver(spec, roots, trial, deadline)
                    else:
                        assert comparison is not None
                        if comparison.never_accepted:
                            outcome = {"status": "never_accepted"}
                        else:
                            _check_time(deadline)
                            trial = deletion_trial(actions[action_id], *identity[1:])
                            outcome = {"status": comparison.compare(trial.variant)}
                except (Unsupported, TimeoutError) as exc:
                    _poll()
                    outcome = _unknown(exc)
            # Retain completed restorations even if the global budget expired
            # during the solver call. Deletions commit only after their checkpoint.
            if not restoring:
                _focus(stage, location)
            row["comparison"] = outcome
            if restoring:
                _poll()
            elif row["component"] == "pre" and outcome["status"] == "same_transition":
                equal_guards.append(row)
        if comparison is not None and len(equal_guards) >= 2:
            location = f"action:{action_id} (joint guard deletions)"
            _focus(stage, location)
            try:
                variant = _joint_variant(actions[action_id], equal_guards, deadline)
                outcome = {"status": comparison.compare(variant)}
            except (Unsupported, TimeoutError) as exc:
                outcome = _unknown(exc)
            _focus(stage, location)
            review["rule_deletions"].setdefault("groups", []).append(
                _group(action_id, equal_guards, outcome)
            )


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
    rows = _finish_inventory(inventory)
    joint = inventory.setdefault("groups", [])
    groups = {group["action_id"]: group for group in joint}
    equal_guards: dict[str, list[dict]] = {}
    pending_guards = set()
    for row in rows:
        status = row["comparison"]["status"]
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
    inventory["pending_groups"] = sum(group["status"] == "pending" for group in joint)


def _finish_inventory(inventory: dict) -> list[dict]:
    rows = [row for row in inventory["rows"] if row["status"] == "missed"]
    inventory["pending_comparisons"] = sum(
        row.setdefault("comparison", {"status": "pending"})["status"] == "pending" for row in rows
    )
    return rows


def finish_restoration_comparison(review: dict) -> None:
    for section in RESTORATION_SECTIONS.values():
        _finish_inventory(review[section])


def finish_comparisons(review: dict) -> None:
    finish_deletion_comparison(review)
    finish_restoration_comparison(review)
