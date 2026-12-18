"""Run a Flow: an initial state, then a sequence of actions and checkpoints.

Each action goes through the shared transition kernel. Plain actions must be
accepted and advance the state. ``Refused`` steps must be rejected and preserve
the state. Applicable invariants are checked initially and after each accepted
action. Checkpoints use the state and events accumulated so far.
"""

from __future__ import annotations

from analint.models.event import Event
from analint.models.flow import Assert, Emitted, Flow, Refused, step_action
from analint.models.root import Spec
from analint.reporter.base import Code, Finding, FlowResult, Severity
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate
from analint.validator.state_checks import (
    InvariantCoverage,
    build_snapshot_context,
    check_invariants,
    emitted_mismatch,
)
from analint.validator.structural import _describe


def run_flow(flow: Flow, spec: Spec, *, coverage: InvariantCoverage | None = None) -> FlowResult:
    loc = f"flow:{flow.id}"
    context = build_snapshot_context(spec, flow.given)

    findings: list[Finding] = []
    emitted_so_far: list[Event | type[Event]] = []
    trace: list[str] = []

    def fail(code: Code, message: str) -> FlowResult:
        findings.append(Finding(Severity.ERROR, loc, message, code))
        return FlowResult(
            flow_id=flow.id,
            flow_name=flow.name,
            passed=False,
            findings=findings,
            actions_run=len(trace),
            trace=list(trace),
        )

    # The journey must start from a legal world and stay in one after every step
    # (applicability is presence-aware and recomputed against each state).
    inv_findings = check_invariants(spec, context, "INVARIANT", coverage=coverage, fixture=loc)
    if inv_findings:
        findings.extend(inv_findings)
        return fail(
            Code.FLOW_INVARIANT_VIOLATED, "the flow starts from a state that violates an invariant"
        )

    for index, entry in enumerate(flow.steps, start=1):
        if (action := step_action(entry)) is not None:
            result = step(spec, action, context, trace=trace)
            findings.extend(result.findings)
            if isinstance(entry, Refused):
                if result.mark_expected_rejection():
                    continue
                return fail(
                    Code.FLOW_NOT_REJECTED,
                    f"step {index} expected '{action.id}' to be refused, got "
                    f"{result.outcome.value} [after: {_trace_str(trace)}]",
                )
            if result.outcome is not Outcome.ACCEPTED:
                return fail(
                    Code.STEP_NOT_RUN,
                    f"step {index} '{action.id}' did not run ({result.outcome.value}) — the "
                    f"journey cannot continue [after: {_trace_str(trace)}]",
                )
            assert result.post_context is not None  # ACCEPTED always materialises it
            context = result.post_context
            emitted_so_far.extend(result.emitted)
            trace.append(action.id)
            post_inv = check_invariants(
                spec, context, "INVARIANT (post)", coverage=coverage, fixture=loc, step=index
            )
            if post_inv:
                findings.extend(post_inv)
                return fail(
                    Code.FLOW_INVARIANT_VIOLATED,
                    f"step {index} '{action.id}' reaches a state that violates an invariant "
                    f"[after: {_trace_str(trace)}]",
                )
        elif isinstance(entry, Assert):
            try:
                ok = evaluate(entry.predicate, context)
            except Exception as exc:
                return fail(
                    Code.CHECKPOINT_EVALUATION_ERROR,
                    f"checkpoint {index} evaluation error: {exc} "
                    f"({_describe(entry.predicate)}) [after: {_trace_str(trace)}]",
                )
            if not ok:
                return fail(
                    Code.CHECKPOINT_FAILED,
                    f"checkpoint {index} failed: {_describe(entry.predicate)} "
                    f"[after: {_trace_str(trace)}]",
                )
        elif isinstance(entry, Emitted):
            if (mismatch := emitted_mismatch(entry, emitted_so_far)) is not None:
                return fail(
                    Code.CHECKPOINT_EVENT_NOT_EMITTED,
                    f"checkpoint {index}: {mismatch} [after: {_trace_str(trace)}]",
                )
        else:
            return fail(
                Code.INVALID_ENTRY,
                f"step {index} must be an Action, Refused(Action), Assert(...) or Emitted(...)",
            )

    return FlowResult(
        flow_id=flow.id,
        flow_name=flow.name,
        passed=all(finding.expected for finding in findings),
        findings=findings,
        actions_run=len(trace),
        trace=list(trace),
    )


def _trace_str(steps: list[str]) -> str:
    return " → ".join(steps) if steps else "(initial state)"
