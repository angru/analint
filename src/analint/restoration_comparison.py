"""Compare the accepted transitions for each missed single-rule restoration."""

from __future__ import annotations

from collections.abc import Iterator
from time import monotonic
from typing import TYPE_CHECKING

from analint.backends.fast.native import Unsupported
from analint.deletion_comparison import _check_time, _unknown
from analint.guard_restorations import RESTORATION_SECTIONS
from analint.validator.explorer import build_canonical_initials
from analint.validator.run_budget import bounded_deadline, current_budget

if TYPE_CHECKING:
    from collections.abc import Callable

    from analint.example_trials import Trial
    from analint.models.root import Spec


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
        roots, error = None, "Optional Z3 solver is unavailable"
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
