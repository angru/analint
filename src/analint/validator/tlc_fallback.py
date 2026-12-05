"""Decide checks analint left INCONCLUSIVE with TLC (``check --tlc``, research/36 R6).

Each undecided invariant or Reachable/Unreachable/AlwaysHolds query is exported
on the slice analint explored it on (``validator/slicing.py``) — the same
roots, actions, invariants and frozen fields — and TLC runs it to completion.
A TLC answer replaces the INCONCLUSIVE one and says so (``backend: "tlc"``).
NoDeadEnd (recoverability, a branching-time property) and DeadActions have no
TLC invariant form and stay as analint left them.
"""

from __future__ import annotations

from analint.backends.tla import ExportError, Target, TlaExport, _outside_refs, export_tla
from analint.backends.tlc import TlcResult, TlcUnavailable, find_tlc, run_tlc
from analint.models.invariant import Invariant
from analint.models.query import AlwaysHolds, Reachable, Unreachable
from analint.models.root import Spec
from analint.models.scope import InstanceField
from analint.reporter.base import (
    Code,
    Finding,
    InvariantResult,
    QueryResult,
    QueryStatus,
    Severity,
    ValidationResult,
)
from analint.validator.exploration_work import current_work
from analint.validator.explorer import (
    render_state,
    resolve_query_initials,
    state_key,
)
from analint.validator.kernel import Outcome, step
from analint.validator.slicing import Slice, SliceAnalysis
from analint.validator.state_checks import InvariantPlan


def _available(spec: Spec, result: ValidationResult) -> bool:
    try:
        find_tlc()
    except TlcUnavailable as exc:
        finding = Finding(
            Severity.WARNING, f"spec:{spec.id}", f"--tlc: {exc}", Code.TLC_UNAVAILABLE
        )
        if finding not in result.exploration_findings:
            result.exploration_findings.append(finding)
        return False
    return True


def decide_invariants_with_tlc(
    spec: Spec,
    result: ValidationResult,
    results: list[InvariantResult],
    analysis: SliceAnalysis | None,
    initials: list[dict],
    *,
    timeout: float | None = None,
    selected: bool = False,
) -> None:
    undecided = [r for r in results if r.status == QueryStatus.INCONCLUSIVE]
    if not undecided or not _available(spec, result):
        return
    invariants = {inv.id: inv for inv in spec.invariants}
    for res in undecided:
        inv = invariants[res.invariant_id]
        piece = analysis.invariant_slice(inv) if analysis is not None else None
        defect_actions = None
        if selected:
            planner = analysis if analysis is not None else SliceAnalysis(spec)
            defect_actions = {a.id for a in planner.invariant_slice(inv).actions}
        _decide_invariant(spec, res, inv, piece, analysis, initials, timeout, defect_actions)
        _record_exact_backend(res, timeout)


def decide_with_tlc(
    spec: Spec,
    result: ValidationResult,
    analysis: SliceAnalysis | None,
    *,
    timeout: float | None = None,
    defect_actions: dict[str, set[str]] | None = None,
) -> None:
    undecided_queries = [r for r in result.query_results if r.status == QueryStatus.INCONCLUSIVE]
    if not undecided_queries or not _available(spec, result):
        return
    queries = {q.id: q for q in spec.queries}
    for res in undecided_queries:
        query = queries.get(res.query_id)
        if not isinstance(query, (Reachable, Unreachable, AlwaysHolds)):
            res.findings.append(
                Finding(
                    Severity.INFO,
                    f"query:{res.query_id}",
                    f"--tlc: {type(query).__name__} has no TLC invariant form",
                    Code.TLC_NO_INVARIANT_FORM,
                )
            )
            continue
        initials, _ = resolve_query_initials(query, spec)
        if initials is None:
            continue
        piece = None
        if analysis is not None:
            piece = analysis.predicate_slice(query.predicate)
        _decide_query(
            spec,
            res,
            query,
            piece,
            analysis,
            initials,
            timeout,
            defect_actions.get(f"query:{query.id}") if defect_actions is not None else None,
        )
        _record_exact_backend(res, timeout)


def _record_exact_backend(res: InvariantResult | QueryResult, timeout: float | None) -> None:
    if res.model is None:
        return
    attempt = {
        "relation": "exact",
        "backend": "tlc",
        "budget": None,
        "timeout_seconds": timeout,
        "complete": res.status != QueryStatus.INCONCLUSIVE,
        "status": res.status,
        "states_explored": res.states_explored if res.backend == "tlc" else None,
    }
    res.model["attempts"].append(attempt)
    res.model["recheck"] = attempt
    if res.status != QueryStatus.INCONCLUSIVE:
        res.model["relation"] = "exact"


def _exported(
    spec: Spec,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    target: Target,
    defect_actions: set[str] | None = None,
) -> TlaExport:
    if analysis is None or piece is None or piece.vars is None:
        return export_tla(spec, initials, target=target, defect_actions=defect_actions)
    roots, _ = analysis.project_roots(piece, initials)
    return export_tla(
        analysis.sliced_spec(piece),
        roots,
        target=target,
        defect_actions=defect_actions,
    )


def _run(
    spec: Spec,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    target: Target,
    timeout: float | None,
    loc: str,
    findings: list[Finding],
    defect_actions: set[str] | None = None,
) -> tuple[TlcResult | None, TlaExport | None]:
    try:
        export = _exported(spec, piece, analysis, initials, target, defect_actions)
    except ExportError as exc:
        findings.append(
            Finding(Severity.INFO, loc, f"--tlc: not exported — {exc}", Code.TLC_NOT_EXPORTED)
        )
        return None, None
    outcome = run_tlc(export, timeout=timeout)
    if (work := current_work.get()) is not None:
        work.tlc_runs.append(
            {
                "property": loc,
                "input_roots": len(initials),
                "timeout_seconds": timeout,
                "status": outcome.status,
                "distinct_states": outcome.distinct_states,
                "complete": outcome.status == "ok",
            }
        )
    if outcome.status == "error":
        detail = next(
            (line for line in outcome.output.splitlines() if "Error" in line), outcome.output[-300:]
        )
        findings.append(
            Finding(Severity.WARNING, loc, f"--tlc: TLC failed — {detail}", Code.TLC_FAILED)
        )
        return None, export
    if outcome.violated and outcome.violated.startswith("NoDefect_"):
        name = outcome.violated.removeprefix("NoDefect_")
        action = export.actions.get(name, name)
        attempted = [*(outcome.trace or ["(initial state)"]), action]
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"--tlc: a transition defect (hard Field bound, undeclared lifecycle "
                f"edge, false post or invalid emitted payload) is reachable in {action}: "
                f"{' → '.join(attempted)}",
                Code.TLC_TRANSITION_DEFECT,
            )
        )
        return None, export
    return outcome, export


def _note(outcome: TlcResult) -> Finding:
    return Finding(
        Severity.INFO,
        "backend:tlc",
        f"decided by TLC: {outcome.distinct_states} distinct states, {outcome.seconds:.1f}s",
        Code.TLC_DECIDED,
    )


def _invariant_origin(
    spec: Spec,
    inv: Invariant,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    trace: list[str],
) -> str:
    if len(initials) <= 1:
        return ""
    roots, numbers = (
        analysis.project_roots(piece, initials)
        if analysis is not None and piece is not None and piece.vars is not None
        else (initials, range(1, len(initials) + 1))
    )
    actions = {action.id: action for action in spec.actions}
    plan = InvariantPlan(inv)
    for root, number in zip(roots, numbers, strict=True):
        ctx = root
        for aid in trace:
            transition = step(spec, actions[aid], ctx, check_ensures=False)
            if transition.outcome is not Outcome.ACCEPTED:
                break
            assert transition.post_context is not None
            ctx = transition.post_context
        else:
            if plan.is_applicable(ctx) and not plan.holds(ctx):
                return f"init #{number} ⊢ "
    return ""


def _decide_invariant(
    spec: Spec,
    res: InvariantResult,
    inv: Invariant,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    timeout: float | None,
    defect_actions: set[str] | None = None,
) -> None:
    loc = f"invariant:{inv.id}"
    outcome, _ = _run(
        spec,
        piece,
        analysis,
        initials,
        Target("holds", inv.expression),
        timeout,
        loc,
        res.findings,
        defect_actions,
    )
    if outcome is None:
        return
    res.backend = "tlc"
    res.states_explored = outcome.distinct_states or 0
    if outcome.status == "violation":
        res.status = QueryStatus.FAIL
        res.trace = outcome.trace
        origin = _invariant_origin(spec, inv, piece, analysis, initials, outcome.trace)
        res.findings = [
            Finding(
                Severity.ERROR,
                loc,
                f"invariant '{res.label}' is violated (TLC): "
                f"{origin}{' → '.join(outcome.trace) or '(initial state)'}",
                Code.INVARIANT_VIOLATED,
            ),
            _note(outcome),
        ]
        return
    # no violation: it holds wherever applicable — is it applicable anywhere?
    scoped = any(isinstance(r, InstanceField) for r in _outside_refs(inv.expression))
    if scoped:
        witness, _ = _run(
            spec,
            piece,
            analysis,
            initials,
            Target("applicable", inv.expression),
            timeout,
            loc,
            res.findings,
            defect_actions,
        )
        if witness is None:
            return
        if witness.status == "ok":
            res.status = QueryStatus.NOT_CHECKED
            res.findings = [
                Finding(
                    Severity.WARNING,
                    loc,
                    "not checked: never evaluable (TLC)",
                    Code.INVARIANT_NOT_CHECKED,
                ),
                _note(outcome),
            ]
            return
    res.status = QueryStatus.PASS
    res.findings = [_note(outcome)]


def _decide_query(
    spec: Spec,
    res: QueryResult,
    query: Reachable | Unreachable | AlwaysHolds,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    timeout: float | None,
    defect_actions: set[str] | None = None,
) -> None:
    if isinstance(query, Reachable):
        _decide_reachable_roots(
            spec, res, query, piece, analysis, initials, timeout, defect_actions
        )
        return
    loc = f"query:{res.query_id}"
    kind = "always" if isinstance(query, AlwaysHolds) else "never"
    outcome, _ = _run(
        spec,
        piece,
        analysis,
        initials,
        Target(kind, query.predicate),
        timeout,
        loc,
        res.findings,
        defect_actions,
    )
    if outcome is None:
        return
    res.backend = "tlc"
    res.states_explored = outcome.distinct_states or 0
    found = outcome.status == "violation"
    text = query.label or res.query_id
    res.status = QueryStatus.FAIL if found else QueryStatus.PASS
    message = (
        f"'{text}' breaks (TLC): {' → '.join(outcome.trace) or '(initial state)'}"
        if found
        else f"'{text}' holds in every explored state (TLC)"
    )
    res.trace = outcome.trace if found else None
    severity = Severity.ERROR if res.status == QueryStatus.FAIL else Severity.INFO
    if not found:
        code = Code.HOLDS
    else:
        code = Code.PROPERTY_VIOLATED if isinstance(query, AlwaysHolds) else Code.REACHED_FORBIDDEN
    finding = Finding(severity, loc, message, code)
    res.findings = [finding, _note(outcome)]


def _error_scan_tlc(
    spec: Spec,
    query: Reachable,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    roots: list[dict],
    timeout: float | None,
    loc: str,
    findings: list[Finding],
    defect_actions: set[str] | None,
) -> tuple[TlcResult | None, bool]:
    start = len(findings)
    outcome, _ = _run(
        spec,
        piece,
        analysis,
        roots,
        Target("reach_error", query.predicate),
        timeout,
        loc,
        findings,
        defect_actions,
    )
    if outcome is None and any(f.code == Code.TLC_TRANSITION_DEFECT for f in findings[start:]):
        return None, True
    return outcome, False


def _reach_error_finding(loc: str, error_outcome: TlcResult, *, found: bool) -> Finding:
    return Finding(
        Severity.WARNING if found else Severity.ERROR,
        loc,
        f"evaluation error (TLC): {' → '.join(error_outcome.trace) or '(initial state)'}",
        Code.QUERY_EVALUATION_ERROR,
    )


def _decide_reachable_roots(
    spec: Spec,
    res: QueryResult,
    query: Reachable,
    piece: Slice | None,
    analysis: SliceAnalysis | None,
    initials: list[dict],
    timeout: float | None,
    defect_actions: set[str] | None,
) -> None:
    """An existential TLC witness must be obtained for each projected root.

    One union-of-roots invariant run only establishes existence from *some*
    root. Retain the existing representative action trace without claiming it
    proves the other roots. An undecided run leaves the query inconclusive unless
    an earlier root already refuted it.
    """
    roots, numbers = (
        analysis.project_roots(piece or analysis.whole, initials)
        if analysis is not None
        else (initials, list(range(1, len(initials) + 1)))
    )
    seen = set()
    unique_roots: list[tuple[int, dict]] = []
    for root, number in zip(roots, numbers, strict=True):
        key = state_key(root)
        if key not in seen:
            seen.add(key)
            unique_roots.append((number, root))

    outcomes = []
    failure = None
    error_possible = False
    added_findings_start = len(res.findings)
    loc = f"query:{res.query_id}"
    text = query.label or res.query_id
    for number, root in unique_roots:
        outcome, export = _run(
            spec,
            piece,
            analysis,
            [root],
            Target("reach_witness", query.predicate),
            timeout,
            loc,
            res.findings,
            defect_actions,
        )
        if outcome is None:
            return
        outcomes.append((number, root, outcome))
        error_possible = error_possible or (export is not None and export.error_possible)
        if outcome.status == "ok":
            failure = outcomes[-1]
            break

    number, root, last = failure or outcomes[-1]
    found = last.status == "violation"
    representative_number, _, representative = outcomes[0]
    if found:
        number = representative_number

    error_outcome = None
    if error_possible:
        error_outcome, stopped_by_defect = _error_scan_tlc(
            spec,
            query,
            piece,
            analysis,
            [r for _, r in unique_roots],
            timeout,
            loc,
            res.findings,
            defect_actions,
        )
        if stopped_by_defect:
            return

    res.backend = "tlc"
    res.status = QueryStatus.PASS if found else QueryStatus.FAIL
    res.states_explored = sum(outcome.distinct_states or 0 for _, _, outcome in outcomes)
    res.trace = representative.trace if found else None
    trace = " → ".join(representative.trace) or "(initial state)"
    origins = []
    if len(initials) > 1:
        message = (
            f"'{text}' reachable from all {len(outcomes)} initial states (TLC); "
            f"representative witness from init #{number}: {trace}"
            if found
            else f"'{text}' is not reachable from init #{number} (TLC)"
        )
        rendered = ", ".join(f"{k}={v}" for k, v in render_state(root).items())
        origins.append(
            Finding(Severity.INFO, loc, f"init #{number}: {rendered}", Code.INITIAL_STATE)
        )
    else:
        message = (
            f"'{text}' reachable (TLC): {trace}"
            if found
            else f"'{text}' is not reachable in any explored state (TLC)"
        )
    errors = (
        [_reach_error_finding(loc, error_outcome, found=found)]
        if error_outcome is not None and error_outcome.status == "violation"
        else []
    )
    verdict = Finding(
        Severity.INFO if found else Severity.ERROR,
        loc,
        message,
        Code.WITNESS if found else Code.NOT_REACHABLE,
    )
    findings = (
        [*errors, verdict] if len(initials) == 1 and not found else [verdict, *origins, *errors]
    )
    notes = [_note(outcome) for _, _, outcome in outcomes]
    if error_outcome is not None:
        notes.append(_note(error_outcome))
    res.findings = [
        *findings,
        *res.findings[added_findings_start:],
        *notes,
    ]
