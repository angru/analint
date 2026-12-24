"""Use symbolic certificates in the stock check and diagnostic pipeline."""

from __future__ import annotations

import logging
import sys
from collections import OrderedDict
from collections.abc import Callable
from ctypes import CDLL
from dataclasses import dataclass
from functools import cached_property
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any, TypeVar

from analint.models.action import Action
from analint.models.entity import all_fields
from analint.models.invariant import Invariant
from analint.models.query import AlwaysHolds, DeadActions, NoDeadEnd, Reachable, Unreachable
from analint.models.root import Query
from analint.models.scope import InstanceRef
from analint.reporter.base import Code, Finding, InvariantResult, QueryResult, QueryStatus, Severity
from analint.validator.action_execution import report_exact_firings
from analint.validator.engine_routes import Preference, Route
from analint.validator.exploration_work import current_work, measure_stage
from analint.validator.explorer import (
    Exploration,
    _dead_actions_result,
    _trace_str,
    cover_actions,
    initial_state_finding,
    state_key,
)
from analint.validator.kernel import EnsurePlan, Outcome, ensure_witness
from analint.validator.rule_checker import evaluate
from analint.validator.run_budget import current_budget
from analint.validator.slicing import (
    PRESENT,
    Slice,
    SliceAnalysis,
    Var,
    _entity_cls,
    _Unsliceable,
    _value,
)
from analint.validator.structural import _collect_field_refs, _describe

from . import native, smt_bmc
from .circuits import DOMAIN_LIMIT, DomainTooWide, field_var
from .graph import (
    ClosureImportLimit,
    DomainInferenceTimeout,
    Graph,
    GraphRules,
    Transition,
    Witness,
    _domain_width,
    _root_atom,
)
from .native import LimitReached, NativeUnavailable, ReplayError, RouteDeadline, Unsupported

if TYPE_CHECKING:
    from analint.validator.engine_lock import EngineLock

logger = logging.getLogger(__name__)
ARENA_CACHE_BYTES = 512 * 1024**2
CHANGE_RULE_BDD_SECONDS = 20.0
_Result = TypeVar("_Result", QueryResult, InvariantResult)
_GraphInputs = tuple[tuple, list[dict], list[int]]


def _check_root_domains(piece: Slice, roots: list[dict]) -> None:
    if len(roots) <= DOMAIN_LIMIT:
        return
    variables = piece.vars
    if variables is None:
        variables = frozenset(
            (key, name) for key in roots[0] for name in all_fields(_entity_cls(key))
        )
    # Each projected root must be representable, regardless of the declared
    # field range or how subsequent actions change the domain.
    for var in variables:
        values = set()
        for root in roots:
            try:
                values.add(_root_atom(root, var))
            except Unsupported:
                break
            if len(values) > DOMAIN_LIMIT:
                raise _domain_width(var, len(values))


def _immutable_partitions(
    analysis: SliceAnalysis, piece: Slice, inputs: _GraphInputs
) -> list[_GraphInputs]:
    key, roots, numbers = inputs
    if not analysis.sliceable or piece.vars is None or len(roots) < 2:
        return []
    # The writer index covers all expanded model actions, including scoped
    # creation and deletion. Partition every projected root exactly once.
    variables = tuple(piece.vars - analysis.writers.keys())
    groups: dict[tuple, list[int]] = {}
    try:
        for i, root in enumerate(roots):
            signature = tuple(_root_atom(root, var) for var in variables)
            groups.setdefault(signature, []).append(i)
    except Unsupported:
        return []
    if len(groups) < 2:
        return []
    return [
        (
            (key, tuple(indices)),
            [roots[i] for i in indices],
            [numbers[i] for i in indices],
        )
        for indices in groups.values()
    ]


class Summary(Exploration):
    def __init__(self, total: int) -> None:
        super().__init__(store_edges=False)
        self.total = total

    @property
    def state_count(self) -> int:
        return self.total


def _origin(graph: Graph, witness: Witness, *, multi_root: bool = False) -> str:
    if multi_root or len(graph.roots) > 1 or witness.number > 1:
        return f"init #{witness.number} ⊢ "
    return ""


def _invariant_result(graph: Graph, inv: Invariant, deadline: float | None) -> InvariantResult:
    bdd = graph.bdd
    applies, yes, no = graph.invariant(inv)
    label = inv.label or _describe(inv.expression)
    result = InvariantResult(
        invariant_id=inv.id,
        label=label,
        status=QueryStatus.PASS,
        states_explored=_count(graph),
    )
    applicable = bdd.both(graph.reached, applies)
    violations = bdd.both(applicable, no)
    errors = bdd.both(applicable, bdd.either(yes, no) ^ 1)
    if violations or errors:
        candidates: list[tuple[Witness, bool]] = []
        if violations:
            v_witness = graph.witness(violations)
            graph.verify_invariant(inv, v_witness, error=False)
            candidates.append((v_witness, False))
        if errors:
            e_witness = graph.witness(errors)
            graph.verify_invariant(inv, e_witness, error=True)
            candidates.append((e_witness, True))
        candidates.sort(key=lambda item: len(item[0].trace))
        primary, _ = candidates[0]
        result.status = QueryStatus.FAIL
        result.trace = primary.trace
        result.witness_key = state_key(primary.context)
        for witness, error in candidates:
            origin = f"{_origin(graph, witness)}{_trace_str(witness.trace)}"
            result.findings.append(
                Finding(
                    Severity.ERROR,
                    f"invariant:{inv.id}",
                    f"invariant '{label}' {'cannot be evaluated' if error else 'is violated'}: {origin}",
                    Code.INVARIANT_EVALUATION_ERROR if error else Code.INVARIANT_VIOLATED,
                )
            )
    elif graph.excluded and (not applicable or not graph.proves_with_event_effects(inv, deadline)):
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


def _query_result(graph: Graph, query: Query, *, multi_root: bool) -> QueryResult:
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
    )

    def fail(code: Code, message: str, witness: Witness | None = None) -> QueryResult:
        result.status = QueryStatus.FAIL
        if witness is not None:
            result.trace = witness.trace
            result.witness_key = state_key(witness.context)
        result.findings.append(Finding(Severity.ERROR, location, message, code))
        bdd.ensure()
        return result

    def witness(
        states: int,
        expected: bool | None,
        target_pred: Any = predicate,
        *,
        scope_pred: Any = None,
    ) -> Witness:
        found = graph.witness(states)
        try:
            actual = evaluate(target_pred, found.context)
        except Exception as exc:
            if expected is not None:
                raise ReplayError("symbolic query witness failed evaluation") from exc
        else:
            if actual is not expected:
                raise ReplayError("symbolic query witness evaluated differently on replay")
        if scope_pred is not None:
            try:
                in_scope = evaluate(scope_pred, found.context)
            except Exception as exc:
                raise ReplayError("symbolic query scope failed evaluation on replay") from exc
            if in_scope is not True:
                raise ReplayError("symbolic query witness evaluated outside scope on replay")
        return found

    def origin(found: Witness) -> str:
        return f"{_origin(graph, found)}{_trace_str(found.trace)}"

    if any(
        field_var(ref)[0] not in graph.present_keys for ref in _collect_field_refs(predicate, {})
    ):
        return fail(Code.QUERY_VACUOUS, f"'{label}' was never evaluable")
    yes, no = graph.circuits.predicate(predicate)
    matches = bdd.both(graph.reached, yes)
    rejects = bdd.both(graph.reached, no)
    errors = bdd.both(graph.reached, bdd.either(yes, no) ^ 1)
    bdd.ensure()

    if isinstance(query, AlwaysHolds) and rejects:
        found = witness(rejects, False)
        return fail(Code.PROPERTY_VIOLATED, f"'{label}' breaks: {origin(found)}", found)
    if not isinstance(query, Reachable) and errors:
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
        where_yes = where_no = where_matches = 0
        if query.where is not None:
            scope_label = _describe(query.where)
            if any(
                field_var(ref)[0] not in graph.present_keys
                for ref in _collect_field_refs(query.where, {})
            ):
                return fail(Code.QUERY_VACUOUS, f"'scope where {scope_label}' was never evaluable")
            where_yes, where_no = graph.circuits.predicate(query.where)
            where_matches = bdd.both(graph.reached, where_yes)
            where_errors = bdd.both(graph.reached, bdd.either(where_yes, where_no) ^ 1)
            bdd.ensure()
            if where_errors:
                found = witness(where_errors, None, query.where)
                return fail(Code.QUERY_EVALUATION_ERROR, f"evaluation error [at: {origin(found)}]")
        if graph.excluded:
            raise Unsupported("excluded actions prevent a symbolic recovery check")
        if query.where is not None and not where_matches:
            return fail(
                Code.QUERY_VACUOUS,
                f"scope where '{_describe(query.where)}' selected no reachable states",
            )
        if not matches:
            return fail(Code.GOAL_UNREACHABLE, f"goal '{label}' is not reachable at all")
        support = (yes, no, where_yes, where_no) if query.where is not None else (yes, no)
        target = where_matches if query.where is not None else graph.reached
        reached, recovering = graph.back(matches, support, project=True)
        projected_target = bdd.both(reached, where_yes) if query.where is not None else reached
        if not bdd.both(projected_target, recovering ^ 1):
            return result
        if reached != graph.reached:
            reached, recovering = graph.back(matches, support, project=False)
        bad = bdd.both(target, recovering ^ 1)
        if not bad:
            raise ReplayError("symbolic recovery certificate disagreed with its full graph")
        found = witness(bad, False, scope_pred=query.where)
        return fail(Code.DEAD_END, f"cannot recover to '{label}' from {origin(found)}", found)

    assert isinstance(query, Reachable)
    missing = 0
    if not matches:
        missing = graph.root_set
    elif len(graph.roots) > 1:
        _, recovering = graph.back(matches, (yes, no), project=False)
        missing = bdd.both(graph.root_set, recovering ^ 1)
    if missing:
        if graph.excluded:
            raise Unsupported("excluded actions prevent ruling out reachability")
        error_finding = None
        if errors:
            found_err = witness(errors, None)
            error_finding = Finding(
                Severity.ERROR,
                location,
                f"evaluation error [at: {origin(found_err)}]",
                Code.QUERY_EVALUATION_ERROR,
            )
        if multi_root:
            found = graph.witness(missing, allowed_roots=missing)
            res = fail(
                Code.NOT_REACHABLE, f"'{label}' is not reachable from init #{found.number}", found
            )
            res.findings.append(initial_state_finding(query.id, found.number, found.context))
            if error_finding is not None:
                res.findings.append(error_finding)
            return res
        if error_finding is not None:
            result.status = QueryStatus.FAIL
            result.findings.append(error_finding)
            bdd.ensure()
            return result
        return fail(Code.NOT_REACHABLE, f"'{label}' is not reachable")
    found = witness(matches, True)
    result.trace = found.trace
    result.witness_key = state_key(found.context)
    result.findings.append(
        Finding(Severity.INFO, location, f"'{label}' reachable: {origin(found)}", Code.WITNESS)
    )
    if errors:
        found_err = witness(errors, None)
        result.findings.append(
            Finding(
                Severity.WARNING,
                location,
                f"evaluation error [at: {origin(found_err)}]",
                Code.QUERY_EVALUATION_ERROR,
            )
        )
    return result


def _report_firings(graph: Graph, piece: Slice, result: InvariantResult | QueryResult) -> None:
    if result.status == QueryStatus.PASS and not graph.excluded and piece.actions:
        # A shared whole graph can also contain unrelated transitions.
        report_exact_firings(result, (a.id for a in piece.actions), graph.fired)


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

    summary.fired.update(graph.fired)
    for transition in graph.transitions:
        action = transition.action
        for code, states in transition.defects.items():
            broken = bdd.both(graph.reached, states)
            if not broken:
                continue
            witness = graph.witness(broken)
            with measure_stage("witness_replay", "bdd", f"action:{action.id}"):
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
            summary.report_once(Severity.ERROR, loc, message, code)
    bdd.ensure()
    return summary


@dataclass
class BDDAttempt:
    deadline: float | None
    strict: bool
    failure: tuple[str, str] | None = None
    failure_type: type[Exception] | None = None


class FastRun:
    def __init__(
        self,
        spec_id: str,
        *,
        selected: bool,
        routes: dict[int, tuple[Preference, str]],
        lock: EngineLock | None = None,
    ) -> None:
        self.selected = selected
        self.routes = routes
        self.smt_preflight: dict[tuple, bool] = {}
        self.lock = lock
        self.spec_id = spec_id
        # A learned route may skip the attempt that produced a resource notice.
        self.limit_severity = Severity.INFO if lock is not None else Severity.WARNING
        self.cache: OrderedDict[tuple, Graph | Exception] = OrderedDict()
        self.coverage_summaries: dict[tuple, Summary] = {}
        self.stock_evidence: dict[tuple, Exploration] = {}
        self.graph_inputs: dict[tuple, _GraphInputs] = {}
        self.graph_variables: dict[tuple, tuple[Var, ...]] = {}
        self.graph_rules: dict[int, GraphRules] = {}
        self.warnings: list[Finding] = []
        self.stock_noticed = False
        if lock is None:
            # Preserve the runtime diagnostic for explicit, invocation-only routing.
            _ = self.library

    @cached_property
    @measure_stage("backend_load", "bdd")
    def library(self) -> CDLL | NativeUnavailable:
        try:
            return native.load()
        except NativeUnavailable as exc:
            reason = " ".join(str(exc).splitlines())
            message = (
                f"analint: fast backend unavailable ({reason}); running the stock checker. "
                "Set ANALINT_FAST_CACHE_DIR to a writable directory or install a C compiler."
            )
            print(message, file=sys.stderr, flush=True)
            self.warnings.append(
                Finding(Severity.WARNING, f"spec:{self.spec_id}", message, Code.FAST_UNAVAILABLE)
            )
            return exc.with_traceback(None)

    def route(self, check: Query | Invariant) -> Route:
        return Route(*self.routes.get(id(check), (Preference(), "auto")))

    def obligation(
        self,
        check: Query | Invariant,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
    ) -> Route:
        route = self.route(check)
        if self.lock is not None:
            self.lock.match(route, check, analysis, piece, initials, budget)
        return route

    def prefers_smt(self, analysis: SliceAnalysis, piece: Slice) -> bool:
        key = id(analysis), piece.key
        if key not in self.smt_preflight:
            self.smt_preflight[key] = smt_bmc.prefer_first(analysis, piece)
        return self.smt_preflight[key]

    def record_route(self, route: Route, *, mixed: bool = False) -> None:
        if self.lock is not None:
            self.lock.record(route, mixed=mixed)

    def decide(
        self, route: Route, attempt: Callable[[BDDAttempt], _Result | None], *, location: str
    ) -> _Result | None:
        if route.engine == "smt-bmc" and not route.attempts:
            smt_bmc.attempt(route, None, None, None)
        if not route.wants_bdd():
            return None
        started = perf_counter()
        probe = BDDAttempt(monotonic() + route.bdd_seconds, route.strict)
        if isinstance(self.library, NativeUnavailable):
            probe.failure = "unavailable", " ".join(str(self.library).splitlines())
            result = None
        else:
            route.bdd_ran = True
            with measure_stage("property_decision", "bdd", location):
                result = attempt(probe)
        decided = result is not None and result.status in (
            QueryStatus.PASS,
            QueryStatus.FAIL,
            QueryStatus.NOT_CHECKED,
        )
        outcome, reason = (
            ("decided", None)
            if decided
            else probe.failure or ("inconclusive", "BDD did not decide the check")
        )
        route.record(
            "bdd",
            outcome,
            reason,
            (perf_counter() - started) * 1000,
            {"timeout_seconds": route.bdd_seconds},
        )
        if result is not None:
            route.finish(result)
            if route.lock_engine == "bdd" and not route.strict and not decided:
                return None
        return result

    def notice_stock(self, route: Route, location: str) -> None:
        if self.stock_noticed or not route.attempts:
            return
        decline = next((a for a in route.attempts if a.engine == "bdd"), route.attempts[-1])
        if decline.outcome == "unavailable":
            return
        self._notice(location, decline.engine, decline.reason or decline.outcome)

    def _notice(self, location: str, engine: str, reason: str) -> None:
        if not self.stock_noticed and not any(
            w.code in (Code.FAST_UNAVAILABLE, Code.FAST_INFERENCE_TIMEOUT, Code.FAST_LIMIT_REACHED)
            for w in self.warnings
        ):
            self.stock_noticed = True
            brief = " ".join(reason.split())
            if len(brief) > 180:
                brief = "..." + brief[-177:]
            print(
                f"analint: {location}: {engine} declined, using stock: {brief}",
                file=sys.stderr,
                flush=True,
            )

    def _warn(self, location: str, exc: ReplayError, *, strict: bool) -> None:
        finding = Finding(
            Severity.WARNING,
            location,
            f"fast replay failed{'' if strict else ', using stock'}: {exc}",
            Code.FAST_REPLAY_FAILED,
        )
        if finding not in self.warnings:
            self.warnings.append(finding)

    def _warn_limit(self, location: str, reason: str, *, strict: bool) -> None:
        if (timer := current_budget.get()) is not None:
            timer.poll()
        fallback = "" if strict else ", using stock"
        message = f"fast limit reached for {location}{fallback}: {reason}"
        finding = Finding(self.limit_severity, location, message, Code.FAST_LIMIT_REACHED)
        if not any(warning.code == finding.code for warning in self.warnings):
            print(
                f"analint: {message}. See the report for affected checks.",
                file=sys.stderr,
                flush=True,
            )
        if finding not in self.warnings:
            self.warnings.append(finding)

    def _graph(
        self,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        deadline: float | None = None,
        *,
        inputs: _GraphInputs | None = None,
        speculative: bool = False,
        location: str | None = None,
    ) -> Graph | Exception:
        if isinstance(self.library, NativeUnavailable):
            return self.library
        if deadline is not None and monotonic() >= deadline:
            return RouteDeadline("BDD check deadline reached")
        key, roots, numbers = inputs or self._graph_inputs(analysis, piece, initials)
        if key in self.cache:
            with measure_stage("graph_cache_hit", "bdd", location):
                self.cache.move_to_end(key)
                graph = self.cache[key]
                if isinstance(graph, Graph):
                    graph.roots = roots
                return graph
        graph: Graph | Exception
        try:
            with measure_stage("graph_build", "bdd", location):
                _check_root_domains(piece, roots)
                if id(analysis) not in self.graph_rules:
                    self.graph_rules[id(analysis)] = GraphRules(analysis.spec)
                spec = analysis.sliced_spec(piece)
                prepared = self.graph_rules[id(analysis)]
                try:
                    graph = Graph(
                        self.library,
                        spec,
                        roots,
                        numbers,
                        piece.vars,
                        deadline=deadline,
                        prepared=prepared,
                    )
                except ClosureImportLimit:
                    graph = Graph(
                        self.library,
                        spec,
                        roots,
                        numbers,
                        piece.vars,
                        deadline=deadline,
                        prepared=prepared,
                        reuse_closure=False,
                    )
        except (Unsupported, _Unsliceable, RecursionError) as exc:
            if speculative:
                return exc.with_traceback(None)
            # Keep the error type for fallback reporting, without retaining its arena.
            graph = exc.with_traceback(None)
            if isinstance(exc, DomainInferenceTimeout) and not any(
                finding.code == Code.FAST_INFERENCE_TIMEOUT for finding in self.warnings
            ):
                message = f"analint: {exc}. Trying symbolic slices or the stock checker."
                print(message, file=sys.stderr, flush=True)
                self.warnings.append(
                    Finding(
                        self.limit_severity,
                        f"spec:{analysis.spec.id}",
                        message,
                        Code.FAST_INFERENCE_TIMEOUT,
                    )
                )
        # A route-specific deadline must not poison the shared graph cache.
        if isinstance(graph, RouteDeadline):
            return graph
        self.cache[key] = graph
        self._trim_cache()
        return graph

    @measure_stage("graph_inputs", "bdd")
    def _graph_inputs(
        self, analysis: SliceAnalysis, piece: Slice, initials: list[dict]
    ) -> _GraphInputs:
        shape = id(analysis), piece.key
        full_key = shape, analysis.roots_key(initials)
        if full_key in self.graph_inputs:
            return self.graph_inputs[full_key]
        roots, numbers = analysis.project_roots(piece, initials)
        key = full_key
        if piece.vars is not None and analysis.sliceable:
            if shape not in self.graph_variables:
                reads = piece.vars.union(
                    *(analysis.action_vars[id(action)] for action in piece.actions),
                    *(analysis.lock_vars[id(action)] for action in piece.actions),
                    *(analysis.inv_vars[id(inv)] for inv in piece.invariants),
                    *(reads for _, reads in analysis.state_limit_reads),
                )
                reads = reads.union(
                    (slot, PRESENT) for slot, _ in reads if isinstance(slot, InstanceRef)
                )
                self.graph_variables[shape] = tuple(reads)
            # Slot order determines the bit order. Retain the representative
            # root numbers and all values seen by the graph or kernel replay.
            try:
                projected = tuple(
                    (
                        tuple((slot, type(snapshot)) for slot, snapshot in root.items()),
                        tuple(_root_atom(root, var) for var in self.graph_variables[shape]),
                    )
                    for root in roots
                )
            except Unsupported:
                pass  # let the graph apply its existing unsupported-input checks
            else:
                key = shape, tuple(numbers), projected
        entry = key, roots, numbers
        self.graph_inputs[full_key] = entry
        return entry

    def _trim_cache(self) -> None:
        active = [
            (key, graph.bdd.memory())
            for key, graph in self.cache.items()
            if isinstance(graph, Graph)
        ]
        retained = sum(size for _, size in active)
        for key, size in active[:-1]:
            if retained <= ARENA_CACHE_BYTES:
                break
            del self.cache[key]
            retained -= size

    def _whole_graph(
        self, analysis: SliceAnalysis, initials: list[dict], deadline: float | None = None
    ) -> Graph | None:
        # Invariant and coverage slices can still omit differing lock reads.
        if len(initials) > 1 and any(
            _value(root, var) is not _value(initials[0], var)
            for var in set().union(*analysis.lock_vars.values())
            for root in initials[1:]
        ):
            return None
        graph = self._graph(analysis, analysis.whole, initials, deadline)
        if isinstance(graph, Graph) and not graph.excluded:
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
        probe: BDDAttempt | None = None,
        inputs: _GraphInputs | None = None,
        speculative: bool = False,
        retry_after_build: bool = False,
    ) -> tuple[Any, Graph, Slice] | None:
        deadline = probe.deadline if probe is not None else None
        strict = probe is not None and probe.strict
        extra = (
            self._whole_graph(analysis, initials, deadline) if whole and not self.selected else None
        )
        graph = extra or self._graph(
            analysis,
            piece,
            initials,
            deadline,
            inputs=inputs,
            speculative=speculative,
            location=location,
        )
        if isinstance(graph, Exception):
            if not speculative and isinstance(graph, LimitReached):
                self._warn_limit(location, f"graph construction: {graph}", strict=strict)
            self._failed(probe, graph)
            logger.debug("%s: fast graph unavailable: %s", location, graph)
            return None
        used = analysis.whole if extra is not None else piece
        reused, graph.used = graph.used, True
        try:
            graph.bdd.activate(deadline)
            result = decide(graph)
            # Check for interrupted operations without expiring a completed decision.
            graph.bdd.ensure(poll_deadline=False)
            self._trim_cache()
            return result, graph, used
        except ReplayError as exc:
            self._failed(probe, exc)
            if not speculative:
                self._warn(location, exc, strict=strict)
            return None
        except (Unsupported, RecursionError) as exc:
            if isinstance(exc, LimitReached):
                # Interrupted native operations can leave partial tables.
                self.cache.pop((inputs or self._graph_inputs(analysis, used, initials))[0], None)
                if (
                    (reused or retry_after_build)
                    and not speculative
                    and not isinstance(exc, RouteDeadline)
                    and (deadline is None or monotonic() < deadline)
                ):
                    # Earlier checks or saturation itself can fill the arena.
                    # Keep the completed closure alive for import into a fresh
                    # arena. Retry the decision once under the original deadline.
                    return self._run(
                        analysis,
                        piece,
                        initials,
                        location,
                        decide,
                        whole=whole,
                        probe=probe,
                        inputs=inputs,
                    )
            same_graph = (
                len(initials) == 1
                and piece.vars == graph.fields.keys()
                and piece.key[1:] == used.key[1:]
            )
            if extra is not None and piece.key != used.key and not same_graph:
                # A switch to a smaller graph can still use an unspent retry.
                return self._run(
                    analysis,
                    piece,
                    initials,
                    location,
                    decide,
                    whole=False,
                    probe=probe,
                    retry_after_build=retry_after_build,
                )
            if not speculative and isinstance(exc, LimitReached):
                self._warn_limit(location, str(exc), strict=strict)
            self._failed(probe, exc)
            logger.debug("%s: fast check could not decide: %s", location, exc)
        return None

    @staticmethod
    def _failed(probe: BDDAttempt | None, exc: Exception) -> None:
        if probe is None:
            return
        if isinstance(exc, NativeUnavailable):
            outcome = "unavailable"
        elif isinstance(exc, (LimitReached, DomainInferenceTimeout)):
            outcome = "limit_reached"
        elif isinstance(exc, ReplayError):
            outcome = "replay_failed"
        else:
            outcome = "unsupported"
        probe.failure = outcome, str(exc) or type(exc).__name__
        probe.failure_type = type(exc)

    def _record(
        self,
        analysis: SliceAnalysis,
        used: Slice,
        initials: list[dict],
        budget: int,
        summary: Summary,
    ) -> None:
        key = analysis.roots_key(initials), budget
        # A summary contains diagnostics and firing evidence, independent of
        # the large native arena. Match exactly the same projected inputs as
        # the graph cache, including slot order and root numbers.
        if not summary.excluded:
            projected = self._graph_inputs(analysis, used, initials)[0]
            self.coverage_summaries[projected, budget] = summary
        entries = analysis.symbolic.setdefault(key, [])
        if all(previous is not summary for _, previous in entries):
            entries.append((used, summary))

    def _diagnostics(self, graph: Graph) -> Summary:
        if graph.summary is None:
            with measure_stage("graph_summary", "bdd"):
                graph.summary = _summarize(graph)
        return graph.summary

    def ensure_rules(
        self,
        entries: list[tuple[EnsurePlan, Slice]],
        analysis: SliceAnalysis,
        initials: list[dict],
        source: str,
        *,
        trimmed: bool,
    ) -> dict[int, tuple[list[Finding], bool]]:
        deadline = monotonic() + CHANGE_RULE_BDD_SECONDS
        location = f"action:{entries[0][0].action.id}"
        with measure_stage("change_rule", "bdd", location):
            passed = self._ensure_shared(entries, analysis, initials, deadline)
            results: dict[int, tuple[list[Finding], bool]] = {index: ([], True) for index in passed}
            groups: dict[tuple, tuple[Slice, list[EnsurePlan]]] = {}
            for plan, piece in entries:
                if plan.index not in passed:
                    groups.setdefault(piece.key, (piece, []))[1].append(plan)
            for piece, plans in groups.values():
                results.update(
                    self._ensure_group(
                        plans,
                        analysis,
                        piece,
                        initials,
                        source,
                        deadline=deadline,
                        trimmed=trimmed,
                    )
                )
        return results

    def _ensure_shared(
        self,
        entries: list[tuple[EnsurePlan, Slice]],
        analysis: SliceAnalysis,
        initials: list[dict],
        deadline: float,
    ) -> set[int]:
        """Prove compatible rules on one graph, leaving witnesses to their own slices."""
        fields = {piece.vars for _, piece in entries if piece.vars is not None}
        if len(fields) < 2 or not initials:
            return set()  # identical slices already share their graph
        extra = frozenset().union(*fields) - frozenset.intersection(*fields)
        fixed = set()
        for var in extra - analysis.writers.keys():
            if isinstance(var[0], InstanceRef):
                continue
            try:
                first = _root_atom(initials[0], var)
                if all(_root_atom(root, var) == first for root in initials):
                    fixed.add(var)
            except Unsupported:
                continue
        if not fixed:
            return set()

        # With the same actions and only fixed extra fields, each narrow
        # graph has the same root projection and transitions as the union.
        groups: dict[tuple, list[tuple[EnsurePlan, Slice]]] = {}
        for plan, piece in entries:
            if piece.vars is not None:
                key = piece.vars - fixed, *piece.key[1:]
                groups.setdefault(key, []).append((plan, piece))

        passed = set()
        for group in groups.values():
            merged_fields = {piece.vars for _, piece in group if piece.vars is not None}
            if len(merged_fields) < 2:
                continue
            sample = group[0][1]
            merged = Slice(frozenset().union(*merged_fields), sample.actions, sample.invariants)
            proved = self._prove_shared_ensures(group, analysis, merged, initials, deadline)
            if (work := current_work.get()) is not None:
                work.shared_rules("bdd", f"action:{group[0][0].action.id}", sorted(proved))
            passed.update(proved)
        return passed

    def _prove_shared_ensures(
        self,
        group: list[tuple[EnsurePlan, Slice]],
        analysis: SliceAnalysis,
        merged: Slice,
        initials: list[dict],
        deadline: float,
    ) -> set[int]:
        action = group[0][0].action

        def decide(graph: Graph) -> set[int]:
            transition = self._ensure_transition(graph, action)
            if not transition.gate:
                return {plan.index for plan, _ in group}
            enabled = graph.bdd.both(graph.reached, transition.gate)
            return {
                plan.index
                for plan, _ in group
                if not any(
                    target for _, target in self._ensure_targets(graph, transition, enabled, plan)
                )
            }

        attempt = self._run(
            analysis,
            merged,
            initials,
            f"action:{action.id}",
            decide,
            whole=False,
            probe=BDDAttempt(deadline, False),
            speculative=True,
        )
        return attempt[0] if attempt is not None else set()

    @staticmethod
    def _ensure_transition(graph: Graph, action: Action) -> Transition:
        if graph.excluded:
            raise Unsupported("change rule depends on excluded actions")
        return graph.by_action[id(action)]

    @staticmethod
    def _ensure_targets(
        graph: Graph, transition: Transition, enabled: int, plan: EnsurePlan
    ) -> tuple[tuple[Code, int], tuple[Code, int]]:
        assert transition.post is not None
        bdd = graph.bdd
        yes, no = transition.post.predicate(plan.predicate)
        return (
            (Code.ENSURE_VIOLATED, bdd.both(enabled, no)),
            (Code.ENSURE_EVALUATION_ERROR, bdd.both(enabled, bdd.either(yes, no) ^ 1)),
        )

    def _ensure_group(
        self,
        plans: list[EnsurePlan],
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        source: str,
        *,
        trimmed: bool,
        deadline: float,
    ) -> dict[int, tuple[list[Finding], bool]]:
        action = plans[0].action
        location = f"action:{action.id}"
        inputs = self._graph_inputs(analysis, piece, initials)
        multi_root = trimmed or len(inputs[1]) > 1
        work = current_work.get()

        def witnesses(
            graph: Graph, transition: Transition, enabled: int, plan: EnsurePlan
        ) -> list[tuple[Witness, Finding]]:
            findings = []
            for code, target in self._ensure_targets(graph, transition, enabled, plan):
                if not target:
                    continue
                witness = graph.witness(target)
                with measure_stage("witness_replay", "bdd"):
                    replay = graph.replay_step(action, witness.context)
                if replay.outcome is not Outcome.ACCEPTED or replay.post_context is None:
                    raise ReplayError(f"kernel rejected change-rule edge {action.id}")
                finding = plan.check(witness.context, replay.post_context)
                if finding is None or finding.code != code:
                    raise ReplayError(f"change rule #{plan.index + 1} evaluated differently")
                origin = _origin(graph, witness, multi_root=multi_root)
                findings.append(
                    (witness, ensure_witness(finding, action, witness.trace, origin=origin))
                )
            return findings

        def attempt(
            group: list[EnsurePlan], graph_inputs: _GraphInputs
        ) -> tuple[dict[int, list[tuple[Witness, Finding]]], dict[int, BDDAttempt]]:
            checked: dict[int, list[tuple[Witness, Finding]]] = {}
            failures: dict[int, BDDAttempt] = {}
            probe = BDDAttempt(deadline, False)

            def decide(graph: Graph) -> None:
                transition = self._ensure_transition(graph, action)
                enabled = graph.bdd.both(graph.reached, transition.gate)
                for plan in group:
                    if plan.index in checked or plan.index in failures:
                        continue
                    try:
                        found = witnesses(graph, transition, enabled, plan) if enabled else []
                        graph.bdd.ensure()
                    except LimitReached:
                        raise
                    except (ReplayError, Unsupported, RecursionError) as exc:
                        if isinstance(exc, ReplayError):
                            self._warn(location, exc, strict=False)
                        rule_probe = BDDAttempt(deadline, False)
                        self._failed(rule_probe, exc)
                        failures[plan.index] = rule_probe
                    else:
                        checked[plan.index] = found

            if work is not None:
                work.shared_rules("bdd", location, [plan.index for plan in group])
            self._run(
                analysis,
                piece,
                initials,
                location,
                decide,
                whole=False,
                probe=probe,
                inputs=graph_inputs,
            )
            for plan in group:
                if plan.index not in checked and plan.index not in failures:
                    assert probe.failure is not None
                    failures[plan.index] = probe
            return checked, failures

        candidates, failures = attempt(plans, inputs)
        wide = [
            plan
            for plan in plans
            if plan.index in failures and failures[plan.index].failure_type is DomainTooWide
        ]
        partitions = _immutable_partitions(analysis, piece, inputs) if wide else []
        if partitions:
            for plan in wide:
                failures.pop(plan.index)
            for partition in partitions:
                checked, incomplete = attempt(wide, partition)
                for index, found in checked.items():
                    candidates.setdefault(index, []).extend(found)
                for index, reason in incomplete.items():
                    failures.setdefault(index, reason)

        results = {}
        for plan in plans:
            found_by_code: dict[Code, Finding] = {}
            for _, finding in sorted(
                candidates.get(plan.index, ()),
                key=lambda pair: (len(pair[0].trace), pair[0].number),
            ):
                found_by_code.setdefault(finding.code, finding)
            failed = failures.get(plan.index)
            if failed is not None:
                assert failed.failure is not None
                outcome, reason = failed.failure
                if failed.failure_type is RouteDeadline:
                    reason = f"{reason} ({CHANGE_RULE_BDD_SECONDS:g}s shared change-rule budget)"
                self._report_ensure_fallback(location, source, plan.index, (outcome, reason))
            results[plan.index] = (list(found_by_code.values()), failed is None)
        return results

    def _report_ensure_fallback(
        self, location: str, source: str, index: int, failure: tuple[str, str]
    ) -> None:
        message = f"{source}: ensures #{index + 1} using stock: {failure[1]}"
        self.warnings.append(Finding(Severity.INFO, location, message, Code.FAST_ENSURE_FALLBACK))
        if (work := current_work.get()) is not None:
            work.change_rule_fallbacks.append(
                {
                    "location": location,
                    "root_source": work.root_source,
                    "rule": index + 1,
                    "outcome": failure[0],
                    "reason": failure[1],
                }
            )
            print(f"analint: {location}: {message}", file=sys.stderr, flush=True)
        else:
            self._notice(f"{location} ({source}, ensures #{index + 1})", "bdd", failure[1])

    def invariant(
        self,
        inv: Invariant,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
        probe: BDDAttempt,
        *,
        whole: bool = True,
    ) -> InvariantResult | None:
        def decide(graph: Graph) -> tuple[InvariantResult, Summary | None]:
            result = _invariant_result(graph, inv, probe.deadline)
            _report_firings(graph, piece, result)
            summary = None
            if result.status is QueryStatus.FAIL:
                summary = self._diagnostics(graph)
            return result, summary

        attempt = self._run(
            analysis, piece, initials, f"invariant:{inv.id}", decide, whole=whole, probe=probe
        )
        if attempt is None:
            return None
        (result, summary), _, used = attempt
        if summary is not None:
            self._record(analysis, used, initials, budget, summary)
        result.slice = used.summary()
        return result

    def query(
        self,
        query: Query,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
        *,
        canonical: bool,
        probe: BDDAttempt,
    ) -> tuple[QueryResult, Summary] | None:
        def decide(graph: Graph) -> tuple[QueryResult, Summary]:
            result = _query_result(graph, query, multi_root=len(initials) > 1)
            _report_firings(graph, piece, result)
            return result, self._diagnostics(graph)

        # Use the exact slice for Reachable to keep unrelated transitions
        # out of its witness search.
        # Own-root queries must not share the canonical-invariant whole graph.
        attempt = self._run(
            analysis,
            piece,
            initials,
            f"query:{query.id}",
            decide,
            whole=canonical and not isinstance(query, Reachable),
            retry_after_build=True,
            probe=probe,
        )
        if attempt is None:
            return None
        (result, summary), _, used = attempt
        self._record(analysis, used, initials, budget, summary)
        result.slice = used.summary()
        return result, summary

    def _whole_coverage(
        self,
        analysis: SliceAnalysis,
        initials: list[dict],
        budget: int,
        *,
        build: bool,
        probe: BDDAttempt | None,
    ) -> Summary | None:
        # A completed summary survives eviction of the BDD arena.
        key = analysis.roots_key(initials), budget
        for piece, summary in analysis.symbolic.get(key, ()):
            if piece.key == analysis.whole.key and not summary.excluded:
                with measure_stage("coverage_cache_hit", "bdd"):
                    return summary
        deadline = probe.deadline if probe is not None else None
        if not build or self._whole_graph(analysis, initials, deadline) is None:
            return None
        attempt = self._run(
            analysis,
            analysis.whole,
            initials,
            f"spec:{analysis.spec.id}",
            self._diagnostics,
            whole=False,
            probe=probe,
        )
        if attempt is None:
            return None
        summary, _, _ = attempt
        self._record(analysis, analysis.whole, initials, budget, summary)
        return summary

    @measure_stage("action_coverage", "bdd")
    def cover(
        self,
        analysis: SliceAnalysis,
        initials: list[dict],
        budget: int,
        cache: dict,
        *,
        canonical: bool = True,
        actions: tuple[Action, ...] | None = None,
        limit_projection_work: bool = False,
        probe: BDDAttempt | None = None,
        firing_proofs: list[dict] | None = None,
        reuse_only: bool = False,
    ) -> dict[int, Exploration]:
        timer = current_budget.get()
        if timer is not None:
            timer.pending_actions = [
                f"action:{a.id}" for a in (analysis.spec.actions if actions is None else actions)
            ]
        if actions is None and canonical:
            summary = self._whole_coverage(
                analysis,
                initials,
                budget,
                build=firing_proofs is None and not reuse_only,
                probe=probe,
            )
            if summary is not None:
                return dict.fromkeys(map(id, analysis.spec.actions), summary)

        key = analysis.roots_key(initials), budget
        summaries = {piece.key: summary for piece, summary in analysis.symbolic.get(key, ())}
        covered = {}
        missing = []
        decline = None
        for action in analysis.spec.actions if actions is None else actions:
            if timer is not None:
                timer.location = f"action:{action.id}"
            piece = analysis.action_slice(action, initials)
            summary = summaries.get(piece.key)
            if summary is None and self.coverage_summaries:
                projected = self._graph_inputs(analysis, piece, initials)[0]
                summary = self.coverage_summaries.get((projected, budget))
                if summary is not None:
                    # Make defects visible in this root set and selection too.
                    self._record(analysis, piece, initials, budget, summary)
                    summaries[piece.key] = summary
            if summary is not None and not (reuse_only and summary.excluded):
                with measure_stage("coverage_cache_hit", "bdd", f"action:{action.id}"):
                    covered[id(action)] = summary
                if timer is not None:
                    timer.pending_actions.remove(timer.location)
                continue
            if probe is None and self.stock_evidence:
                projected = self._graph_inputs(analysis, piece, initials)[0]
                if (evidence := self.stock_evidence.get((projected, budget))) is not None:
                    with measure_stage("coverage_cache_hit", "stock", f"action:{action.id}"):
                        covered[id(action)] = evidence
                        uses = analysis.reused_diagnostics.setdefault(key, [])
                        if all(exp is not evidence for _, exp in uses):
                            uses.append((piece, evidence))
                    if timer is not None:
                        timer.pending_actions.remove(timer.location)
                    continue
            # A stock firing check can reuse completed symbolic summaries.
            diagnostic = probe or BDDAttempt(None, False)
            attempt = (
                self._run(
                    analysis,
                    piece,
                    initials,
                    f"action:{action.id}",
                    self._diagnostics,
                    whole=False,
                    probe=diagnostic,
                )
                if firing_proofs is None and not reuse_only
                else None
            )
            if attempt is None:
                missing.append(action)
                if decline is None and diagnostic.failure is not None:
                    decline = f"action:{action.id}", diagnostic.failure[1]
            else:
                summary, _, used = attempt
                self._record(analysis, used, initials, budget, summary)
                summaries[used.key] = summary
                covered[id(action)] = summary
                if timer is not None:
                    timer.pending_actions.remove(timer.location)
        if missing and probe is None:
            if decline is not None:
                self._notice(decline[0], "bdd", decline[1])
            covered.update(
                cover_actions(
                    analysis,
                    initials,
                    budget,
                    cache,
                    actions=tuple(missing),
                    firing_proofs=firing_proofs,
                    limit_projection_work=limit_projection_work,
                    assessed=frozenset(covered),
                )
            )
            # Only exact, exhaustive slices can transfer both diagnostics and
            # firing status. A derived proof or a prefix may prove only one.
            exact = {id(exp): piece for piece, exp in analysis.explored.get(key, ())}
            for action in missing:
                exp = covered[id(action)]
                used = exact.get(id(exp))
                if used is not None and not exp.capped and not exp.excluded:
                    projected = self._graph_inputs(analysis, used, initials)[0]
                    self.stock_evidence[projected, budget] = exp
        return covered

    def dead_actions(
        self,
        query: DeadActions,
        analysis: SliceAnalysis,
        initials: list[dict],
        budget: int,
        cache: dict,
        *,
        probe: BDDAttempt | None = None,
        assessed: dict[int, Exploration] | None = None,
        fired: dict[str, int] | None = None,
        canonical_initials: list[dict] | None = None,
    ) -> QueryResult:
        canonical = not (query.given or query.given_any or query.initial is not None)
        summary = None
        roots = initials
        if query.given_any and canonical_initials is not None:
            summary = self._whole_coverage(
                analysis, canonical_initials, budget, build=probe is not None, probe=probe
            )
            if summary is not None and not summary.findings:
                roots = initials[: len(query.given_any)]
            else:
                # Preserve full diagnostic coverage when canonical verification found defects.
                summary = None
        firing_proofs: list[dict] = []
        # A canonical firing proves liveness, but the same action can violate
        # a postcondition on a path from a supplementary start. Check all
        # actions there before crediting their canonical firing witnesses.
        coverage = self.cover(
            analysis,
            roots,
            budget,
            cache,
            canonical=canonical,
            probe=probe,
            firing_proofs=firing_proofs if probe is None else None,
            limit_projection_work=not canonical,
        )
        if summary is not None:
            for action in analysis.spec.actions:
                # Keep incomplete coverage visible to the fallback and report.
                extra = coverage.get(id(action))
                if extra is None or extra.capped or action.id in extra.excluded:
                    continue
                if action.id in summary.fired:
                    coverage[id(action)] = summary
        if assessed is not None:
            assessed.update(coverage)
        return _dead_actions_result(
            query,
            analysis.spec,
            coverage,
            firing_proofs,
            roots,
            replayed_firings=(fired or {}).keys(),
            canonical_coverage=summary,
        )


def run_query_fast(
    run: FastRun,
    query: Query,
    analysis: SliceAnalysis,
    piece: Slice,
    initials: list[dict],
    budget: int,
    cache: dict,
    probe: BDDAttempt,
    *,
    assessed: dict[int, Exploration] | None = None,
    fired: dict[str, int] | None = None,
    canonical_initials: list[dict] | None = None,
) -> QueryResult | None:
    canonical = not (query.given or query.given_any or query.initial is not None)
    if isinstance(query, DeadActions):
        return run.dead_actions(
            query,
            analysis,
            initials,
            budget,
            cache,
            probe=probe,
            assessed=assessed,
            fired=fired,
            canonical_initials=canonical_initials,
        )
    found = run.query(query, analysis, piece, initials, budget, canonical=canonical, probe=probe)
    return found[0] if found is not None else None
