from __future__ import annotations

from analint.models.event import Event
from analint.models.flow import Emitted
from analint.models.predicate import Predicate
from analint.models.root import Spec
from analint.models.scenario import Expect, Scenario
from analint.reporter.base import Code, Finding, ScenarioResult, Severity
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate
from analint.validator.state_checks import (
    InvariantCoverage,
    applicable_invariants,
    build_snapshot_context,
    check_invariants,
    emitted_mismatch,
)
from analint.validator.structural import _describe


def run_scenario(
    scenario: Scenario, spec: Spec, *, coverage: InvariantCoverage | None = None
) -> ScenarioResult:
    """Run one scenario through the shared transition kernel.

    The kernel decides the transition; this wrapper layers the scenario's own
    concerns on top: the *pre-state* must be a legal world (invariants hold),
    the *post-state* must keep holding them, and any ``then`` assertions must be
    satisfied. ``Expect.FAIL`` is honoured only for a genuine pre-execution
    block — never for a model defect.
    """
    findings: list[Finding] = []
    context = build_snapshot_context(spec, scenario.given)
    action = scenario.action

    checks_count = (
        len(applicable_invariants(spec, context))
        + len(action.pre)
        + len(action.post)
        + len(action.ensures)
    )

    # The pre-state must itself be a legal world. A scenario that starts from a
    # state violating an invariant is a model defect, not a rejection — the world
    # it describes is already illegal, so Expect.FAIL cannot legitimise it.
    pre_inv_findings = check_invariants(
        spec, context, "INVARIANT", coverage=coverage, fixture=f"scenario:{scenario.id}"
    )
    findings.extend(pre_inv_findings)
    pre_invariant_violated = bool(pre_inv_findings)

    # The transition itself: pre/presence/terminal guards, effects, Field,
    # lifecycle and postconditions all live in the kernel now.
    result = step(spec, action, context)
    findings.extend(result.findings)

    post_defect = result.outcome is Outcome.ACCEPTED and bool(result.findings)
    if result.outcome is Outcome.ACCEPTED and not pre_invariant_violated:
        post = result.post_context
        assert post is not None
        # Applicability is recomputed against the post-state: Create/Delete may
        # have changed which invariants apply.
        post_inv_findings = check_invariants(
            spec,
            post,
            "INVARIANT (post)",
            coverage=coverage,
            fixture=f"scenario:{scenario.id}",
            step=1,
        )
        findings.extend(post_inv_findings)
        then_failed = _check_then(findings, scenario, post, result.emitted)
        post_defect = post_defect or bool(post_inv_findings) or then_failed

    # Only a genuine pre-execution rejection (a guard) legitimises Expect.FAIL;
    # a model defect — including an illegal initial state — never does, even when
    # a precondition also happens to reject the action.
    if scenario.expected == Expect.FAIL:
        passed = not pre_invariant_violated and result.mark_expected_rejection()
        if passed:
            findings.append(
                Finding(
                    Severity.INFO,
                    f"scenario:{scenario.id}",
                    "correctly blocked — rules rejected this data as expected",
                    Code.EXPECTED_REJECTION,
                )
            )
        else:
            if result.outcome is Outcome.DEFECT or pre_invariant_violated or post_defect:
                message = "expected the action to be blocked, but a model defect was found"
            else:
                message = "expected the action to be blocked, but every precondition passed"
            findings.append(
                Finding(Severity.ERROR, f"scenario:{scenario.id}", message, Code.NOT_REJECTED)
            )
    else:
        passed = (
            result.outcome is Outcome.ACCEPTED and not pre_invariant_violated and not post_defect
        )

    return ScenarioResult(
        scenario_id=scenario.id,
        scenario_name=scenario.name,
        passed=passed,
        findings=findings,
        rules_count=checks_count,
    )


def _check_then(
    findings: list[Finding], scenario: Scenario, post: dict, emitted: list[Event | type[Event]]
) -> bool:
    """Evaluate the scenario's ``then`` assertions over the next state and emissions."""
    failed = False
    for assertion in scenario.then:
        if isinstance(assertion, Predicate):
            try:
                if not evaluate(assertion, post):
                    findings.append(
                        Finding(
                            Severity.ERROR,
                            f"scenario:{scenario.id}",
                            f"then: {_describe(assertion)} — not satisfied",
                            Code.THEN_FAILED,
                        )
                    )
                    failed = True
            except Exception as exc:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        f"scenario:{scenario.id}",
                        f"then evaluation error: {exc} (predicate: {_describe(assertion)})",
                        Code.THEN_EVALUATION_ERROR,
                    )
                )
                failed = True
        elif isinstance(assertion, Emitted):
            if (mismatch := emitted_mismatch(assertion, emitted)) is not None:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        f"scenario:{scenario.id}",
                        f"then: {mismatch}",
                        Code.EVENT_NOT_EMITTED,
                    )
                )
                failed = True
        else:
            findings.append(
                Finding(
                    Severity.ERROR,
                    f"scenario:{scenario.id}",
                    f"then entry '{assertion!r}' is not a predicate or Emitted(...)",
                    Code.INVALID_ENTRY,
                )
            )
            failed = True
    return failed
