from __future__ import annotations

import json
import sys
from dataclasses import asdict

from analint.reporter.base import Code, EngineAttempt, Finding, Severity, ValidationResult


def report_json(result: ValidationResult, strict: bool = False, *, compact: bool = False) -> None:
    json.dump(
        result_to_dict(result, strict, compact=compact), sys.stdout, ensure_ascii=False, indent=2
    )
    sys.stdout.write("\n")


def _findings(findings: list[Finding], compact: bool) -> list[dict]:
    if not compact:
        return [finding.to_dict() for finding in findings]

    groups: dict[tuple[Code, Severity, bool], dict] = {}
    for finding in findings:
        key = (finding.code, finding.severity, finding.expected)
        if key not in groups:
            groups[key] = {
                "code": finding.code.value,
                "severity": finding.severity.value,
                **({"expected": True} if finding.expected else {}),
                "count": 0,
                "examples": [],
            }
        group = groups[key]
        group["count"] += 1
        if len(group["examples"]) < 3:
            group["examples"].append({"location": finding.location, "message": finding.message})
    return list(groups.values())


def _compact_selection(selection: dict) -> dict:
    """Retain the request, limitations and exclusion reasons. Count large ID lists."""
    keys = ("not_selected", "model_actions", "covered_actions", "unassessed_actions")
    return {
        **{key: value for key, value in selection.items() if key not in keys},
        "counts": {key: len(selection[key]) for key in keys if key in selection},
    }


def result_to_dict(
    result: ValidationResult, strict: bool = False, *, compact: bool = False
) -> dict:
    verdict = result.effective_verdict(strict)
    review = result.change_review
    if compact and review is not None:
        from analint.full_review import compact_review

        review = compact_review(review)
    return {
        "schema": "analint.check.compact/v2" if compact else "analint.check/v1",
        "spec": {"id": result.spec_id, "name": result.spec_name},
        "verdict": verdict.value,
        "passed": verdict == "PASS",
        **(
            {"never_fired_scope": result.never_fired_scope}
            if result.never_fired_scope is not None
            else {}
        ),
        **(
            {"never_fired_scope_note": result.never_fired_scope_note}
            if result.never_fired_scope_note is not None
            else {}
        ),
        **({"induction": result.induction} if result.induction is not None else {}),
        **({"change_review": review} if review is not None else {}),
        **({"interruption": result.interruption} if result.interruption is not None else {}),
        **(
            {"selection": _compact_selection(result.selection) if compact else result.selection}
            if result.selection is not None
            else {}
        ),
        **(
            {"invariant_coverage": result.invariant_coverage}
            if result.invariant_coverage is not None
            else {}
        ),
        **(
            {
                "model_findings": _findings(result.model_findings, compact),
                "model_coverage": result.model_coverage,
            }
            if result.model_coverage is not None
            else {}
        ),
        **(
            {"exploration_work": result.exploration_work}
            if result.exploration_work is not None
            else {}
        ),
        "load_errors": result.load_errors,
        "structural": _findings(result.structural_findings, compact),
        "scenarios": [
            {
                "id": sr.scenario_id,
                "name": sr.scenario_name,
                "passed": sr.passed,
                "rules": sr.rules_count,
                "findings": _findings(sr.findings, compact),
            }
            for sr in result.scenario_results
        ],
        "exploration": _findings(result.exploration_findings, compact),
        "queries": [
            {
                "id": qr.query_id,
                "kind": qr.kind,
                "status": qr.status,
                "states_explored": qr.states_explored,
                **({"elapsed_ms": round(qr.elapsed_ms, 3)} if qr.elapsed_ms is not None else {}),
                "trace": qr.trace,
                "exploration_limited": qr.exploration_limited,
                **({"slice": qr.slice} if qr.slice is not None else {}),
                **({"never_fired": qr.never_fired} if qr.never_fired else {}),
                **(
                    {"never_fired_outside_scope": qr.never_fired_outside_scope}
                    if qr.never_fired_outside_scope
                    else {}
                ),
                **({"model": qr.model} if qr.model is not None else {}),
                **(
                    {"slice_dependencies": qr.slice_dependencies}
                    if qr.slice_dependencies is not None
                    else {}
                ),
                **({"backend": qr.backend} if qr.backend is not None else {}),
                **({"attempts": _attempts(qr.attempts)} if qr.attempts is not None else {}),
                "findings": _findings(qr.findings, compact),
            }
            for qr in result.query_results
        ],
        "invariants": [
            {
                "id": ir.invariant_id,
                "label": ir.label,
                "status": ir.status,
                "states_explored": ir.states_explored,
                **({"elapsed_ms": round(ir.elapsed_ms, 3)} if ir.elapsed_ms is not None else {}),
                "trace": ir.trace,
                "exploration_limited": ir.exploration_limited,
                **(
                    {"states_inapplicable": ir.states_explored}
                    if ir.status == "NOT_CHECKED" and ir.states_explored
                    else {}
                ),
                **({"slice": ir.slice} if ir.slice is not None else {}),
                **({"never_fired": ir.never_fired} if ir.never_fired else {}),
                **(
                    {"never_fired_outside_scope": ir.never_fired_outside_scope}
                    if ir.never_fired_outside_scope
                    else {}
                ),
                **({"model": ir.model} if ir.model is not None else {}),
                **(
                    {"slice_dependencies": ir.slice_dependencies}
                    if ir.slice_dependencies is not None
                    else {}
                ),
                **({"backend": ir.backend} if ir.backend is not None else {}),
                **({"attempts": _attempts(ir.attempts)} if ir.attempts is not None else {}),
                "findings": _findings(ir.findings, compact),
            }
            for ir in result.invariant_results
        ],
        "flows": [
            {
                "id": fr.flow_id,
                **({"name": fr.flow_name} if fr.flow_name else {}),
                "passed": fr.passed,
                "actions_run": fr.actions_run,
                "trace": fr.trace,
                "findings": _findings(fr.findings, compact),
            }
            for fr in result.flow_results
        ],
        "summary": {
            "limited_passes": result.limited_passes,
            "limited_actions": result.limited_actions,
            "state_limits": result.state_limits,
            "passed": result.passed_count,
            "failed": result.failed_count,
            "warnings": result.warning_count,
            "queries_passed": sum(1 for q in result.query_results if q.status == "PASS"),
            "queries_failed": sum(1 for q in result.query_results if q.status == "FAIL"),
            "queries_inconclusive": sum(
                1 for q in result.query_results if q.status == "INCONCLUSIVE"
            ),
            "invariants_passed": sum(1 for i in result.invariant_results if i.status == "PASS"),
            "invariants_failed": sum(1 for i in result.invariant_results if i.status == "FAIL"),
            # kept for v1 compatibility: inconclusive + not_checked
            "invariants_unchecked": sum(
                1 for i in result.invariant_results if i.status in ("INCONCLUSIVE", "NOT_CHECKED")
            ),
            "invariants_inconclusive": sum(
                1 for i in result.invariant_results if i.status == "INCONCLUSIVE"
            ),
            "invariants_not_checked": sum(
                1 for i in result.invariant_results if i.status == "NOT_CHECKED"
            ),
            "flows_passed": sum(1 for fr in result.flow_results if fr.passed),
            "flows_failed": sum(1 for fr in result.flow_results if not fr.passed),
        },
    }


def _attempts(attempts: list[EngineAttempt]) -> list[dict]:
    rows = [asdict(attempt) for attempt in attempts]
    for row in rows:
        if not row["fired"]:
            del row["fired"]
    return rows
