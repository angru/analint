"""Check current rule variants that survived the full review's example stage."""

from dataclasses import replace
from time import monotonic

from analint.example_trials import Trial, deletion_id, deletion_trial, trial_status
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

    if result.interruption is not None or _missing_checks(spec, result):
        return {"status": "inconclusive", "reason": "Variant checks did not complete."}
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


def property_skip(baseline: dict) -> tuple[str, str] | None:
    if baseline["verdict"] != Verdict.PASS:
        return "baseline_not_passed", f"Original validation was {baseline['verdict']}."
    if not baseline["checks_present"]:
        return "baseline_incomplete", "Original property checks did not complete."
    if not baseline["has_obligations"]:
        return "no_obligations", "No property obligations."
    return None


def property_outcome(
    spec: Spec, trial: Trial, *, max_states: int | None, sliced: bool, fast: bool
) -> dict:
    from analint.validator.engine import validate_spec

    model = property_model(spec, trial)
    if all(a is not trial.action for a in spec._declared_actions):
        # A concrete parameter binding can itself be the target of Enabled.
        model._declared_actions = [*spec._declared_actions, trial.action]
    with isolated_budget():
        variant = validate_spec(model, max_states=max_states, sliced=sliced, fast=fast)
    return _outcome(spec, variant)


def replay_property_trials(
    spec: Spec,
    result: ValidationResult,
    *,
    max_states: int | None,
    sliced: bool,
    fast: bool,
    check_seconds: float,
) -> None:
    assert result.change_review is not None
    section = result.change_review["property_trials"]
    examples = result.change_review["example_trials"]
    if examples["status"] != "completed":
        return
    survivors = [
        row
        for row in result.change_review["rule_deletions"]["rows"]
        if row["example_status"] in ("missed", "untested")
    ]
    section.update(total=len(survivors), pending=len(survivors))
    if skip := property_skip(section["baseline"]):
        section.update(status="skipped", skip_code=skip[0], reason=skip[1])
        return

    timer = current_budget.get()
    # Every trial checks the whole model again. Do not spend the rest of the
    # deadline on a series that cannot finish.
    if timer is not None and check_seconds * len(survivors) > timer.until - monotonic():
        section.update(
            status="skipped",
            skip_code="deadline_too_short",
            reason=f"{len(survivors)} property trials would each repeat a check of about "
            f"{check_seconds:.1f} s. Raise --deadline or run mutate --action ID.",
        )
        return
    if timer is not None:
        timer.stage = "property_trials"
        timer.backend = "auto" if fast else "stock"
        timer.focus("property trials")
    section["status"] = "running"
    actions = {a.id: a for a in spec.actions}
    for row in survivors:
        path = row.get("path", "")
        if timer is not None:
            timer.focus(
                f"action:{deletion_id(row['action_id'], row['component'], row['index'], path)}"
            )
        trial = deletion_trial(actions[row["action_id"]], row["component"], row["index"], path)
        outcome = property_outcome(spec, trial, max_states=max_states, sliced=sliced, fast=fast)
        status = outcome.pop("status")
        row.update(property_status=status, **outcome)
        row["status"] = trial_status(row)
        if timer is not None:
            timer.poll()
    section["pending"] = 0
    section["status"] = "completed"


def finish_deletion_trials(review: dict) -> None:
    """Finalize recorded outcomes and counts, including after an alarm."""
    examples, properties = review["example_trials"], review["property_trials"]
    inventory = review["rule_deletions"]
    rows = inventory["rows"]
    examples["pending"] = examples["total"] - len(rows)
    for section in (examples, properties):
        if section["status"] == "running":
            section["status"] = "interrupted"
    survivors = [row for row in rows if row["example_status"] in ("missed", "untested")]
    if properties["status"] == "not_run":
        if examples["status"] != "completed":
            properties.update(
                status="skipped",
                skip_code="examples_incomplete",
                reason="Example trials did not complete.",
            )
        else:
            properties["reason"] = "Property trials did not start."
    if examples["status"] == "completed":
        properties["total"] = len(survivors)
    baseline = properties.get("baseline")
    skip = property_skip(baseline) if baseline is not None else None
    no_obligations = skip is not None and skip[0] == "no_obligations"
    for row in survivors:
        if row.get("property_status") in (None, "pending"):
            if no_obligations:
                row["property_status"] = "no_obligations"
            elif properties["status"] == "interrupted":
                row["property_status"] = "interrupted"
            elif properties["status"] == "completed":
                row["property_status"] = "missing"
            elif properties["status"] == "skipped":
                row["property_status"] = "skipped"
            else:
                row["property_status"] = "pending"
    properties["pending"] = (
        0
        if no_obligations
        else properties["total"]
        - sum(
            row["property_status"] in ("passed", "detected", "invalid", "inconclusive")
            for row in survivors
        )
    )
    for row in rows:
        row["status"] = trial_status(row)
    inventory["status"] = (
        "completed"
        if (
            examples["status"] == "completed"
            and not examples["pending"]
            and (
                (properties["status"] == "completed" and not properties["pending"])
                or no_obligations
            )
            and all(row["status"] in ("detected", "missed", "untested") for row in rows)
        )
        else "incomplete"
    )
