"""Use symbolic certificates in the stock check and diagnostic pipeline."""

from __future__ import annotations

import ctypes
from collections import OrderedDict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from analint.models.action import Action
from analint.models.invariant import Invariant
from analint.models.query import AlwaysHolds, DeadActions, NoDeadEnd, Reachable, Unreachable
from analint.models.root import Query, Spec
from analint.reporter.base import Code, Finding, InvariantResult, QueryResult, QueryStatus, Severity
from analint.validator.explorer import (
    Exploration,
    _dead_actions_result,
    _invalid_root_finding,
    _trace_str,
    cover_actions,
    state_key,
)
from analint.validator.kernel import Outcome
from analint.validator.rule_checker import evaluate
from analint.validator.slicing import Slice, SliceAnalysis, _Unsliceable, _value
from analint.validator.structural import _collect_field_refs, _describe

from .circuits import field_var
from .graph import Graph, Witness
from .native import LimitReached, ReplayError, Unsupported

if TYPE_CHECKING:
    from analint.validator.safety import SafetyProof


class Summary(Exploration):
    def __init__(self, total: int) -> None:
        super().__init__(store_edges=False)
        self.total = total

    @property
    def state_count(self) -> int:
        return self.total


def _origin(graph: Graph, witness: Witness) -> str:
    return f"init #{witness.number} ⊢ " if len(graph.roots) > 1 or witness.number > 1 else ""


def _invariant_result(graph: Graph, inv: Invariant) -> InvariantResult:
    bdd = graph.bdd
    applies, yes, no = graph.invariant(inv)
    label = inv.label or _describe(inv.expression)
    result = InvariantResult(
        invariant_id=inv.id,
        label=label,
        status=QueryStatus.PASS,
        states_explored=_count(graph),
        backend="fast",
    )
    applicable = bdd.both(graph.reached, applies)
    bad = bdd.both(applicable, yes ^ 1)
    if bad:
        witness = graph.witness(bad)
        error = not bdd.both(graph.encode(witness.context), no)
        graph.verify_invariant(inv, witness, error=error)
        origin = f"{_origin(graph, witness)}{_trace_str(witness.trace)}"
        result.status = QueryStatus.FAIL
        result.trace = witness.trace
        result.witness_key = state_key(witness.context)
        result.findings.append(
            Finding(
                Severity.ERROR,
                f"invariant:{inv.id}",
                f"invariant '{label}' {'cannot be evaluated' if error else 'is violated'}: {origin}",
                Code.INVARIANT_EVALUATION_ERROR if error else Code.INVARIANT_VIOLATED,
            )
        )
    elif graph.excluded:
        raise Unsupported("excluded actions prevent a symbolic invariant proof")
    elif not applicable:
        result.status = QueryStatus.NOT_CHECKED
        result.findings.append(
            Finding(
                Severity.WARNING,
                f"invariant:{inv.id}",
                "not checked: never evaluable over the canonical model",
                Code.INVARIANT_NOT_CHECKED,
            )
        )
    bdd.ensure()
    return result


def _count(graph: Graph) -> int:
    if graph.state_count is None:
        graph.state_count = graph.bdd.cardinality(graph.reached)
    return graph.state_count


def _query_result(graph: Graph, query: Query) -> QueryResult:
    if not isinstance(query, (Reachable, Unreachable, AlwaysHolds, NoDeadEnd)):
        raise Unsupported("unsupported symbolic query")
    predicate = query.goal if isinstance(query, NoDeadEnd) else query.predicate
    label = query.label or _describe(predicate)
    location = f"query:{query.id}"
    bdd = graph.bdd
    result = QueryResult(
        query_id=query.id,
        kind=type(query).__name__,
        status=QueryStatus.PASS,
        states_explored=_count(graph),
        backend="fast",
    )

    def fail(code: Code, message: str, witness: Witness | None = None) -> QueryResult:
        result.status = QueryStatus.FAIL
        if witness is not None:
            result.trace = witness.trace
            result.witness_key = state_key(witness.context)
        result.findings.append(Finding(Severity.ERROR, location, message, code))
        bdd.ensure()
        return result

    def witness(states: int, expected: bool | None, allowed_roots: int | None = None) -> Witness:
        found = graph.witness(states, allowed_roots=allowed_roots)
        try:
            actual = evaluate(predicate, found.context)
        except Exception as exc:
            if expected is not None:
                raise ReplayError("symbolic query witness failed evaluation") from exc
        else:
            if actual is not expected:
                raise ReplayError("symbolic query witness evaluated differently on replay")
        return found

    def origin(found: Witness) -> str:
        return f"{_origin(graph, found)}{_trace_str(found.trace)}"

    if any(field_var(ref)[0] not in graph.present_keys for ref in _collect_field_refs(predicate)):
        return fail(Code.QUERY_VACUOUS, f"'{label}' was never evaluable")
    yes, no = graph.circuits.predicate(predicate)
    matches = bdd.both(graph.reached, yes)
    rejects = bdd.both(graph.reached, no)
    errors = bdd.both(graph.reached, bdd.either(yes, no) ^ 1)
    bdd.ensure()

    if isinstance(query, AlwaysHolds) and rejects:
        found = witness(rejects, False)
        return fail(Code.PROPERTY_VIOLATED, f"'{label}' breaks: {origin(found)}", found)
    if errors:
        found = witness(errors, None)
        return fail(Code.QUERY_EVALUATION_ERROR, f"evaluation error [at: {origin(found)}]")
    if isinstance(query, Unreachable) and matches:
        found = witness(matches, True)
        return fail(
            Code.REACHED_FORBIDDEN, f"'{label}' must be unreachable, but: {origin(found)}", found
        )
    if isinstance(query, (AlwaysHolds, Unreachable)):
        if graph.excluded:
            raise Unsupported("excluded actions prevent a symbolic safety proof")
        return result
    if isinstance(query, NoDeadEnd):
        if graph.excluded:
            raise Unsupported("excluded actions prevent a symbolic recovery check")
        if not matches:
            if not graph.good_roots:
                found = graph.witness(graph.root_codes[0], allowed_roots=graph.root_codes[0])
                finding = _invalid_root_finding(query.id, found.number)
                return fail(finding.code, finding.message, found)
            return fail(Code.GOAL_UNREACHABLE, f"goal '{label}' is not reachable at all")
        reached, recovering = graph.back(matches, (yes, no), project=True)
        if reached == recovering:
            return result
        if reached != graph.reached:
            reached, recovering = graph.back(matches, (yes, no), project=False)
        bad = bdd.both(reached, recovering ^ 1)
        if not bad:
            raise ReplayError("symbolic recovery certificate disagreed with its full graph")
        found = witness(bdd.both(bad, graph.sources) or bad, False)
        return fail(Code.DEAD_END, f"cannot recover to '{label}' from {origin(found)}", found)

    assert isinstance(query, Reachable)
    bad_roots = bdd.both(graph.root_set, graph.good_roots ^ 1)
    missing = 0
    if not matches:
        missing = graph.root_set
    elif len(graph.roots) > 1 and graph.good_roots:
        _, recovering = graph.back(matches, (yes, no), project=False)
        missing = bdd.both(graph.good_roots, recovering ^ 1)
    if missing or bad_roots:
        if graph.excluded:
            raise Unsupported("excluded actions prevent ruling out reachability")
        if len(graph.roots) > 1 or not graph.good_roots:
            choice = bdd.both(missing, graph.good_roots) or bad_roots
            found = graph.witness(choice, allowed_roots=choice)
            if bdd.both(graph.encode(found.context), bad_roots):
                finding = _invalid_root_finding(query.id, found.number)
                return fail(finding.code, finding.message, found)
            return fail(
                Code.NOT_REACHABLE, f"'{label}' is not reachable from init #{found.number}", found
            )
        return fail(Code.NOT_REACHABLE, f"'{label}' is not reachable")
    found = witness(matches, True, graph.good_roots)
    result.trace = found.trace
    result.witness_key = state_key(found.context)
    result.findings.append(
        Finding(Severity.INFO, location, f"'{label}' reachable: {origin(found)}", Code.WITNESS)
    )
    return result


def _summarize(graph: Graph) -> Summary:
    bdd = graph.bdd
    summary = Summary(_count(graph))
    for action, reason in graph.excluded.items():
        summary.excluded[action] = reason
        summary.report_once(
            Severity.WARNING,
            f"action:{action}",
            f"excluded from exploration: {reason}",
            Code.ACTION_EXCLUDED,
        )

    for transition in graph.transitions:
        action = transition.action
        if bdd.both(graph.sources, transition.entered):
            summary.fired.add(action.id)
        for code, states in transition.defects.items():
            broken = bdd.both(graph.sources, states)
            if not broken:
                continue
            witness = graph.witness(broken)
            result = graph.replay_step(action, witness.context, witness.trace)
            if result.outcome is not Outcome.DEFECT or not any(
                f.code == code for f in result.findings
            ):
                raise ReplayError(f"kernel did not reproduce defect {code} in {action.id}")
            for finding in result.findings:
                summary.report_once(
                    finding.severity, finding.location, finding.message, finding.code
                )

    for inv in graph.spec.invariants:
        applies, yes, no = graph.invariant(inv)
        applicable = bdd.both(graph.reached, applies)
        for error, states in ((False, no), (True, bdd.either(yes, no) ^ 1)):
            broken = bdd.both(applicable, states)
            if not broken:
                continue
            witness = graph.witness(broken)
            graph.verify_invariant(inv, witness, error=error)
            code = Code.INVARIANT_EVALUATION_ERROR if error else Code.INVARIANT_VIOLATED
            message = (
                f"invariant '{inv.label or _describe(inv.expression)}' "
                f"{'cannot be evaluated' if error else 'breaks'} "
                f"[after: {_origin(graph, witness)}{_trace_str(witness.trace)}]"
            )
            loc = f"invariant:{inv.id}"
            if bdd.both(broken, graph.root_set ^ 1):
                summary.report_once(Severity.ERROR, loc, message, code)
            else:
                for context, root in zip(graph.roots, graph.root_codes, strict=True):
                    if bdd.both(broken, root):
                        idx = summary.add_state(state_key(context), -1, -1)
                        summary.report_once(Severity.ERROR, loc, message, code, state=idx)
    bdd.ensure()
    return summary


class FastRun:
    def __init__(self, library: ctypes.CDLL, *, selected: bool) -> None:
        self.library = library
        self.selected = selected
        self.cache: OrderedDict[tuple, Graph | None] = OrderedDict()
        self.warnings: list[Finding] = []

    def _warn(self, location: str, exc: ReplayError) -> None:
        finding = Finding(
            Severity.WARNING,
            location,
            f"fast replay failed, using stock: {exc}",
            Code.FAST_REPLAY_FAILED,
        )
        if finding not in self.warnings:
            self.warnings.append(finding)

    def _graph(self, analysis: SliceAnalysis, piece: Slice, initials: list[dict]) -> Graph | None:
        key = (piece.key, analysis.roots_key(initials))
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        try:
            roots, numbers, inert = analysis.project_roots(piece, initials)
            graph = Graph(
                self.library, analysis.sliced_spec(piece), roots, numbers, inert, piece.vars
            )
        except (Unsupported, _Unsliceable, RecursionError):
            graph = None
        self.cache[key] = graph
        # Keep recent arenas for checks on the same slice. Failed attempts are
        # cheap to remember and aren't counted against the arena allowance.
        active = [k for k, item in self.cache.items() if item is not None]
        if len(active) > 4:
            self.cache.pop(active[0])
        return graph

    def _clean_whole(self, analysis: SliceAnalysis, initials: list[dict]) -> Graph | None:
        # A stock slice can omit a terminal-lock read and collapse roots that
        # differ only in that lock. The retained root then decides firing.
        if len(initials) > 1 and any(
            _value(root, var) is not _value(initials[0], var)
            for var in set().union(*analysis.lock_vars.values())
            for root in initials[1:]
        ):
            return None
        graph = self._graph(analysis, analysis.whole, initials)
        if graph is not None and not graph.excluded and graph.reached == graph.sources:
            return graph
        return None

    def _run(
        self,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        location: str,
        decide: Callable,
        *,
        whole: bool = True,
    ) -> tuple[Any, Graph, Slice] | None:
        extra = self._clean_whole(analysis, initials) if whole and not self.selected else None
        graph = extra or self._graph(analysis, piece, initials)
        if graph is None:
            return None
        used = analysis.whole if extra is not None else piece
        reused, graph.used = graph.used, True
        try:
            graph.bdd.activate()
            result = decide(graph)
            graph.bdd.ensure()
            return result, graph, used
        except ReplayError as exc:
            self._warn(location, exc)
            return None
        except (Unsupported, RecursionError) as exc:
            if isinstance(exc, LimitReached):
                # Interrupted native operations can leave partial tables.
                self.cache.pop((used.key, analysis.roots_key(initials)), None)
                if reused:
                    # Earlier checks used up the limit. Retry on a new arena, so
                    # that an answer doesn't depend on the order of the checks.
                    return self._run(analysis, piece, initials, location, decide, whole=whole)
            same_graph = (
                len(initials) == 1
                and piece.vars == graph.fields.keys()
                and piece.key[1:] == used.key[1:]
            )
            if extra is not None and piece.key != used.key and not same_graph:
                return self._run(analysis, piece, initials, location, decide, whole=False)
        return None

    def _record(
        self,
        analysis: SliceAnalysis,
        used: Slice,
        initials: list[dict],
        budget: int,
        summary: Summary,
    ) -> None:
        key = analysis.roots_key(initials), budget
        entries = analysis.symbolic.setdefault(key, [])
        if all(previous is not summary for _, previous in entries):
            entries.append((used, summary))

    def _diagnostics(self, graph: Graph) -> Summary:
        if graph.summary is None:
            graph.summary = _summarize(graph)
        return graph.summary

    def invariant(
        self,
        inv: Invariant,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
    ) -> tuple[InvariantResult, bool] | None:
        def decide(graph: Graph) -> tuple[InvariantResult, Summary | None]:
            result = _invariant_result(graph, inv)
            summary = None
            if result.status is QueryStatus.FAIL:
                summary = self._diagnostics(graph)
            return result, summary

        attempt = self._run(analysis, piece, initials, f"invariant:{inv.id}", decide)
        if attempt is None:
            return None
        (result, summary), _, used = attempt
        proved_without_pruning = result.status is QueryStatus.PASS
        if result.status is QueryStatus.FAIL and not analysis.is_exact(used):
            piece = analysis.invariant_slice(inv)
            exact = self._run(analysis, piece, initials, f"invariant:{inv.id}", decide, whole=False)
            if exact is None:
                return None
            (result, summary), _, used = exact
        if summary is not None:
            self._record(analysis, used, initials, budget, summary)
        result.slice = used.summary()
        return result, proved_without_pruning

    def query(
        self,
        query: Query,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
        *,
        speculative: bool = False,
    ) -> tuple[QueryResult, Summary] | None:
        def decide(graph: Graph) -> tuple[QueryResult, Summary]:
            result = _query_result(graph, query)
            return result, self._diagnostics(graph)

        # Witness extraction visits each transition at each breadth-first layer.
        # Keep unrelated transitions out of that search even with a clean whole graph.
        attempt = self._run(
            analysis,
            piece,
            initials,
            f"query:{query.id}",
            decide,
            whole=not (speculative or isinstance(query, Reachable)),
        )
        if attempt is None:
            return None
        (result, summary), _, used = attempt
        if not speculative:
            self._record(analysis, used, initials, budget, summary)
        result.slice = used.summary()
        return result, summary

    def cover(
        self,
        analysis: SliceAnalysis,
        initials: list[dict],
        budget: int,
        cache: dict,
        *,
        canonical: bool,
        actions: tuple[Action, ...] | None = None,
        firing_proofs: list[dict] | None = None,
        limit_projection_work: bool = False,
    ) -> dict[int, Exploration]:
        if actions is None:
            if self._clean_whole(analysis, initials) is not None:
                attempt = self._run(
                    analysis,
                    analysis.whole,
                    initials,
                    f"spec:{analysis.spec.id}",
                    self._diagnostics,
                    whole=False,
                )
                if attempt is not None:
                    summary, _, _ = attempt
                    self._record(analysis, analysis.whole, initials, budget, summary)
                    return dict.fromkeys(map(id, analysis.spec.actions), summary)
            actions = tuple(analysis.spec.actions)

        covered = {}
        missing = []
        for action in actions:
            piece = analysis.action_slice(action, canonical=canonical)
            attempt = self._run(
                analysis,
                piece,
                initials,
                f"action:{action.id}",
                self._diagnostics,
                whole=False,
            )
            if attempt is None:
                missing.append(action)
            else:
                summary, _, used = attempt
                self._record(analysis, used, initials, budget, summary)
                covered[id(action)] = summary
        if missing:
            # Firing proofs can share projections and depend on coverage of
            # other actions. Fall back on the full DeadActions check.
            if firing_proofs is not None:
                return cover_actions(
                    analysis,
                    initials,
                    budget,
                    cache,
                    canonical=canonical,
                    actions=actions,
                    firing_proofs=firing_proofs,
                    limit_projection_work=limit_projection_work,
                )
            covered.update(
                cover_actions(
                    analysis,
                    initials,
                    budget,
                    cache,
                    canonical=canonical,
                    actions=tuple(missing),
                    limit_projection_work=limit_projection_work,
                    assessed=frozenset(covered),
                )
            )
        return covered

    def dead_actions(
        self,
        query: DeadActions,
        analysis: SliceAnalysis,
        initials: list[dict],
        budget: int,
        cache: dict,
        *,
        canonical: bool,
    ) -> QueryResult:
        firing_proofs: list[dict] = []
        coverage = self.cover(
            analysis,
            initials,
            budget,
            cache,
            canonical=canonical,
            firing_proofs=firing_proofs,
            limit_projection_work=not canonical,
        )
        result = _dead_actions_result(query, analysis.spec, coverage, firing_proofs, initials)
        if all(isinstance(graph, Summary) for graph in coverage.values()):
            result.backend = "fast"
        return result


def run_query_fast(
    run: FastRun,
    query: Query,
    analysis: SliceAnalysis,
    initials: list[dict],
    budget: int,
    cache: dict,
    actions: tuple[Action, ...] | None,
) -> QueryResult | None:
    canonical = not (query.given or query.given_any or query.initial is not None)
    if isinstance(query, DeadActions):
        return run.dead_actions(query, analysis, initials, budget, cache, canonical=canonical)
    predicate = query.goal if isinstance(query, NoDeadEnd) else query.predicate
    piece = analysis.predicate_slice(
        predicate, locks=isinstance(query, NoDeadEnd), canonical=canonical
    )
    found = run.query(query, analysis, piece, initials, budget)
    if found is None:
        return None
    result, _ = found
    run.cover(
        analysis,
        initials,
        budget,
        cache,
        canonical=canonical,
        actions=actions,
        limit_projection_work=not canonical and actions is None,
    )
    return result


def prove_safety(
    run: FastRun,
    query: Query,
    spec: Spec,
    analysis: SliceAnalysis,
    max_states: int | None,
) -> SafetyProof | None:
    from analint.models.query import query_budget
    from analint.validator.explorer import resolve_query_initials
    from analint.validator.safety import SafetyProof, prove_query

    if not isinstance(query, (AlwaysHolds, Unreachable)):
        return None
    piece = analysis.predicate_slice(query.predicate, canonical=False, unconstrained=True)
    initials, _ = resolve_query_initials(query, spec)
    if initials is None or any(not analysis.root_is_legal(ctx) for ctx in initials):
        return None
    if piece.vars is not None:
        found = run.query(
            query,
            analysis,
            piece,
            initials,
            query_budget(query, spec.max_states, max_states),
            speculative=True,
        )
        if found is not None:
            result, summary = found
            if result.status is QueryStatus.PASS and not summary.findings:
                return SafetyProof(result, summary, piece, initials)
    return prove_query(query, spec, analysis, max_states=max_states)
