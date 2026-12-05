"""Admission to the exploration graph after a business transition succeeds."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from analint.models.action import Action
from analint.models.predicate import Predicate
from analint.models.root import Spec
from analint.reporter.base import Code, Finding, Severity
from analint.validator.kernel import Outcome, TransitionResult, _Plan, step
from analint.validator.rule_checker import compile_predicate, evaluate
from analint.validator.slicing import Var, _action_writes, _pred_vars, _Unsliceable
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


_Checks = tuple[tuple[Predicate, Callable[[dict], bool]], ...]


def _holds(checks: _Checks, context: dict, label: str) -> bool:
    for predicate, holds in checks:
        try:
            if not holds(context):
                return False
        except Exception as exc:
            raise ValueError(f"{label} evaluation error: {exc} ({_describe(predicate)})") from exc
    return True


@dataclass(frozen=True)
class LimitPlan:
    source: _Checks
    changed_state: _Checks
    all_state: _Checks

    def allows(self, pre: dict, post: dict, custom_copy: bool) -> bool:
        return (not self.source or _holds(self.source, pre, "action exploration limits")) and (
            _holds(
                self.all_state if custom_copy else self.changed_state,
                post,
                "state exploration limits",
            )
        )


def build_limit_plans(spec: Spec) -> list[LimitPlan | None]:
    """Compile limits once and recheck only state predicates a candidate can change."""
    state = tuple((pred, compile_predicate(pred)) for pred in spec.explore_states)
    state_reads: list[set[Var] | None] = []
    for pred, _ in state:
        reads: set[Var] = set()
        try:
            _pred_vars(pred, reads)
        except _Unsliceable:
            state_reads.append(None)
        else:
            state_reads.append(reads)
    plans: list[LimitPlan | None] = []
    for action in spec.actions:
        source = tuple((pred, compile_predicate(pred)) for pred in action.explore_pre)
        if not (source or state):
            plans.append(None)
            continue
        try:
            writes = _action_writes(action)
        except _Unsliceable:
            changed = state
        else:
            changed = tuple(
                check
                for check, reads in zip(state, state_reads, strict=True)
                if reads is None or reads & writes
            )
        # A custom copy may change other fields of the affected object.
        plans.append(LimitPlan(source, changed, state))
    return plans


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
    return admit_transition(spec, action, context, result, trace=trace)


def admit_transition(
    spec: Spec,
    action: Action,
    context: dict,
    result: TransitionResult,
    *,
    trace: list[str] | None = None,
    limits: LimitPlan | None = None,
) -> TransitionResult:
    """Apply limits to a candidate that has passed every business check."""
    post = result.post_context
    assert post is not None
    try:
        allowed = (
            limits.allows(context, post, result.custom_copy)
            if limits is not None
            else not (
                rejected_by(action.explore_pre, context, "action exploration limits")
                or rejected_by(spec.explore_states, post, "state exploration limits")
            )
        )
        if allowed:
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
