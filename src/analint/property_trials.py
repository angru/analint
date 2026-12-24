"""Check current rule deletions that survived the full review's example stage."""

from dataclasses import replace

from analint.example_trials import Trial, deletion_id, deletion_trial
from analint.models.root import Spec
from analint.reporter.base import Code, QueryStatus, Severity, ValidationResult, Verdict
from analint.validator.run_budget import current_budget, isolated_budget


def property_model(spec: Spec, trial: Trial | None) -> Spec:
    # Keep the original declarations (including Enabled references). Substitute
    # just the executable transition, even for one binding of a parameter family.
    actions = (
        spec.actions
        if trial is None
        else [trial.variant if a is trial.action else a for a in spec.actions]
    )
    return spec.model_copy(update={"actions": actions, "flows": [], "scenarios": []})


def _missing_checks(spec: Spec, result: ValidationResult) -> bool:
    return {inv.id for inv in spec.invariants} != {
        r.invariant_id for r in result.invariant_results
    } or {q.id for q in spec.queries} != {r.query_id for r in result.query_results}


_VIOLATIONS = {
    Code.INVARIANT_VIOLATED,
    Code.NOT_REACHABLE,
    Code.REACHED_FORBIDDEN,
    Code.PROPERTY_VIOLATED,
    Code.DEAD_END,
    Code.GOAL_UNREACHABLE,
    Code.DEAD_ACTIONS,
    Code.FIELD_CONSTRAINT,
    Code.UNDECLARED_LIFECYCLE_EDGE,
    Code.POSTCONDITION_VIOLATED,
    Code.ENSURE_VIOLATED,
    Code.EVALUATION_ERROR,
    Code.ENSURE_EVALUATION_ERROR,
}


def _outcome(spec: Spec, result: ValidationResult) -> dict:
    if result.load_errors:
        return {"status": "invalid", "reason": result.load_errors[0]}
    for finding in result.structural_findings:
        if finding.severity == Severity.ERROR:
            return {"status": "invalid", "reason": f"{finding.code}: {finding.message}"}
    if result.interruption is not None or _missing_checks(spec, result):
        return {"status": "inconclusive", "reason": "Variant checks did not complete."}

    # A concrete failure is evidence even if some other obligation is open.
    # In particular, a capped graph can contain a valid counterexample.
    checks = [*result.invariant_results, *result.query_results]
    for check in checks:
        if check.status != QueryStatus.FAIL:
            continue
        for finding in check.findings:
            if finding.severity != Severity.ERROR or finding.code not in _VIOLATIONS:
                continue
            if finding.code == Code.NOT_REACHABLE and any(
                f.code == Code.QUERY_EVALUATION_ERROR for f in check.findings
            ):
                continue
            return {"status": "detected", "first_failure": finding.to_dict()}
    for finding in result.exploration_findings:
        if finding.severity == Severity.ERROR and finding.code in _VIOLATIONS:
            return {"status": "detected", "first_failure": finding.to_dict()}

    if result.verdict == Verdict.PASS:
        return {"status": "passed"}
    findings = [f for check in checks for f in check.findings] + result.exploration_findings
    if result.verdict == Verdict.INCONCLUSIVE:
        for finding in findings:
            if finding.code in (
                Code.BUDGET_EXHAUSTED,
                Code.INVARIANT_NOT_CHECKED,
                Code.ENSURE_NOT_CHECKED,
                Code.EXCLUDED_ACTIONS,
                Code.UNDECIDED,
                Code.ENGINE_INCONCLUSIVE,
            ):
                return {"status": "inconclusive", "reason": f"{finding.code}: {finding.message}"}
        return {"status": "inconclusive", "reason": "Variant property coverage is incomplete."}
    for finding in findings:
        if finding.severity == Severity.ERROR and finding.code not in _VIOLATIONS:
            return {"status": "invalid", "reason": f"{finding.code}: {finding.message}"}
    return {"status": "invalid", "reason": "Variant failed without a definite property violation."}


def record_property_baseline(spec: Spec, result: ValidationResult) -> None:
    """Record baseline eligibility before example replay can be interrupted."""
    assert result.change_review is not None
    result.change_review["property_trials"]["baseline"] = {
        "verdict": replace(result, change_review=None).verdict.value,
        "checks_present": not _missing_checks(spec, result),
        "has_obligations": bool(
            spec.invariants or spec.queries or any(a.ensures for a in spec.actions)
        ),
    }


def replay_property_trials(
    spec: Spec, result: ValidationResult, *, max_states: int | None, sliced: bool, fast: bool
) -> None:
    from analint.validator.engine import validate_spec

    assert result.change_review is not None
    section = result.change_review["property_trials"]
    examples = result.change_review["example_trials"]
    if examples["status"] != "completed":
        section.update(
            status="skipped",
            skip_code="examples_incomplete",
            reason="Example trials did not complete.",
        )
        return
    survivors = [row for row in examples["rows"] if row["status"] in ("missed", "untested")]
    section.update(total=len(survivors), pending=len(survivors))
    baseline = section["baseline"]
    if baseline["verdict"] != Verdict.PASS:
        section.update(
            status="skipped",
            skip_code="baseline_not_passed",
            reason=f"Original validation was {baseline['verdict']}.",
        )
        return
    if not baseline["checks_present"]:
        section.update(
            status="skipped",
            skip_code="baseline_incomplete",
            reason="Original property checks did not complete.",
        )
        return
    if not baseline["has_obligations"]:
        section.update(
            status="skipped", skip_code="no_obligations", reason="No property obligations."
        )
        return

    timer = current_budget.get()
    if timer is not None:
        timer.stage = "property_trials"
        timer.backend = "auto" if fast else "stock"
        timer.focus("property trials")
        timer.poll()
    section["status"] = "running"
    actions = {a.id: a for a in spec.actions}
    for row in survivors:
        path = row.get("path", "")
        if timer is not None:
            timer.focus(
                f"action:{deletion_id(row['action_id'], row['component'], row['index'], path)}"
            )
            timer.poll()
        trial = deletion_trial(actions[row["action_id"]], row["component"], row["index"], path)
        model = property_model(spec, trial)
        if all(a is not trial.action for a in spec._declared_actions):
            # A concrete parameter binding can itself be the target of Enabled.
            # Retain its identity for reference validation as well as the family.
            model._declared_actions = [*spec._declared_actions, trial.action]
        with isolated_budget():
            variant = validate_spec(model, max_states=max_states, sliced=sliced, fast=fast)
        if timer is not None:
            timer.poll()
        section["rows"].append({**row, **_outcome(spec, variant)})
        section["pending"] -= 1
    section["status"] = "completed"
