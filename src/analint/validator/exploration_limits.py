"""Admission to the exploration graph after a business transition succeeds."""

from collections.abc import Sequence

from analint.models.action import Action
from analint.models.predicate import Predicate
from analint.models.root import Spec
from analint.reporter.base import Code, Finding, Severity
from analint.validator.kernel import Outcome, TransitionResult, _Plan, step
from analint.validator.rule_checker import evaluate
from analint.validator.structural import _describe


def rejected_by(predicates: Sequence[Predicate], context: dict, label: str) -> str | None:
    for predicate in predicates:
        try:
            if evaluate(predicate, context):
                continue
        except Exception as exc:
            raise ValueError(f"{label} evaluation error: {exc} ({_describe(predicate)})") from exc
        return f"outside {label}: {_describe(predicate)}"
    return None


def check_roots(
    spec: Spec, roots: list[dict] | None, error: str | None = None
) -> tuple[list[dict] | None, str | None]:
    if roots is not None and spec.explore_states:
        for index, context in enumerate(roots, 1):
            try:
                reason = rejected_by(spec.explore_states, context, "state exploration limits")
            except ValueError as exc:
                reason = str(exc)
            if reason is not None:
                return None, f"root #{index} {reason}"
    return roots, error


def step_explored(
    spec: Spec,
    action: Action,
    context: dict,
    *,
    trace: list[str] | None = None,
    plan: _Plan | None = None,
) -> TransitionResult:
    result = step(spec, action, context, trace=trace, explain=False, plan=plan, check_ensures=False)
    if result.outcome is not Outcome.ACCEPTED or not (action.explore_pre or spec.explore_states):
        return result
    assert result.post_context is not None
    try:
        if not (
            rejected_by(action.explore_pre, context, "action exploration limits")
            or rejected_by(spec.explore_states, result.post_context, "state exploration limits")
        ):
            return result
    except ValueError as exc:
        suffix = f" [after: {' → '.join(trace)}]" if trace else ""
        return TransitionResult(
            Outcome.DEFECT,
            findings=[
                Finding(
                    Severity.ERROR,
                    f"action:{action.id}",
                    f"{exc}{suffix}",
                    Code.EXPLORATION_LIMIT_ERROR,
                )
            ],
        )
    return TransitionResult(Outcome.CUT)
