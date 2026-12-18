"""Bounded positive witnesses, replayed against the exploration kernel."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any

from analint.models.action import Action
from analint.models.conditional import _If
from analint.models.effect import Add, Subtract
from analint.models.entity import all_fields
from analint.models.predicate import _And, _Eq, _Gt, _Gte, _Lt, _Lte
from analint.models.query import DeadActions, Reachable
from analint.models.root import Query
from analint.models.scope import field_context_key, is_field_ref
from analint.reporter.base import Code, Finding, QueryResult, Severity
from analint.validator.engine_routes import Route
from analint.validator.exploration_limits import step_explored
from analint.validator.exploration_work import measure_stage
from analint.validator.explorer import Exploration, _trace_str, action_exclusion, state_key
from analint.validator.kernel import Outcome
from analint.validator.rule_checker import evaluate
from analint.validator.run_budget import bounded_deadline
from analint.validator.slicing import Slice, SliceAnalysis, Var, _entity_cls
from analint.validator.structural import _describe

from .native import ReplayError, Unsupported

if TYPE_CHECKING:
    from .smt_relation import Relation

DEFAULT_DEPTH = 24
DEFAULT_SECONDS = 2.0
SMT_PREFERRED_SPAN = 512


def _increment_values(value: Any) -> Iterator[int]:
    if type(value) is int and value:
        yield abs(value)
    elif isinstance(value, _If):
        yield from _increment_values(value.then_value)
        yield from _increment_values(value.else_value)


def _bounds(predicates: list) -> Iterator[tuple[Var, bool, int]]:
    for pred in predicates:
        if isinstance(pred, _And):
            yield from _bounds(list(pred.exprs))
        if not isinstance(pred, (_Eq, _Gte, _Gt, _Lte, _Lt)):
            continue
        left, right = pred.left, pred.right
        lower = isinstance(pred, (_Gte, _Gt))
        if is_field_ref(right):
            left, right, lower = right, left, not lower
        if is_field_ref(left) and type(right) is int:
            var = field_context_key(left), left.field_name
            yield var, lower, right
            if isinstance(pred, _Eq):
                yield var, not lower, right


def prefer_first(analysis: SliceAnalysis, piece: Slice) -> bool:
    """Rank fine additive steps spanning an expensive BDD encoding."""
    state_bounds = list(_bounds(analysis.spec.explore_states))
    for action in piece.actions:
        additive = [effect for effect in action.effect if isinstance(effect, (Add, Subtract))]
        if not additive:
            continue
        bounds = [*state_bounds, *_bounds([*action.pre, *action.explore_pre])]
        for effect in additive:
            if not is_field_ref(effect.field):
                continue
            key = field_context_key(effect.field)
            var = key, effect.field.field_name
            spec = all_fields(_entity_cls(key))[var[1]].spec
            lower = [value for target, is_lower, value in bounds if target == var and is_lower]
            upper = [value for target, is_lower, value in bounds if target == var and not is_lower]
            if spec is not None:
                lower.extend(value for value in (spec.ge, spec.gt) if type(value) is int)
                upper.extend(value for value in (spec.le, spec.lt) if type(value) is int)
            lo, hi = max(lower, default=None), min(upper, default=None)
            if (
                type(lo) is int
                and type(hi) is int
                # This cost heuristic is independent of the hard inference limit.
                and any(
                    hi - lo >= step * SMT_PREFERRED_SPAN
                    for step in _increment_values(effect.amount)
                )
            ):
                return True
    return False


@dataclass
class Witness:
    trace: list[str]
    context: dict
    visited: set[bytes]


class Unroll:
    def __init__(self, relation: Relation) -> None:
        from .smt_relation import z3

        self.z3 = z3
        self.relation = relation
        self.solver = z3.Solver()
        self.frames = [relation.frame("state_0")]
        self.choices: list = []
        self.solver.add(relation.frame_domain(self.frames[0]))

    def extend(self) -> None:
        time = len(self.frames)
        frame = self.relation.frame(f"state_{time}")
        choice = self.z3.Int(f"action_{time}")
        self.solver.add(self.relation.instantiate(self.frames[-1], frame, choice))
        self.frames.append(frame)
        self.choices.append(choice)

    def root(self, context: dict) -> Any:
        return self.z3.And(*self.relation.snapshot(self.frames[0], context))

    @measure_stage("solve", "smt-bmc")
    def solve(self, *facts: Any) -> Any:
        self.relation.limit(self.solver)
        answer = self.solver.check(*facts)
        if answer == self.z3.unsat:
            return None
        if answer == self.z3.sat:
            return self.solver.model()
        raise TimeoutError(f"Z3 stopped: {self.solver.reason_unknown()}")

    @measure_stage("witness_replay", "smt-bmc")
    def replay(self, model: Any, root: dict) -> Witness:
        context = root
        trace: list[str] = []
        visited = {state_key(root)}

        def matches(frame: Any) -> None:
            try:
                facts = self.relation.snapshot(frame, context)
            except Unsupported as exc:
                raise ReplayError(str(exc)) from exc
            if any(not self.z3.is_true(model.eval(fact, model_completion=True)) for fact in facts):
                raise ReplayError("encoded state differs from kernel state")

        matches(self.frames[0])
        for frame, tag in zip(self.frames[1:], self.choices, strict=True):
            self.relation.check()
            index = model.eval(tag, model_completion=True).as_long()
            action = self.relation.actions[index]
            edge = step_explored(
                self.relation.spec, action, context, plan=self.relation.plans[index]
            )
            if edge.outcome is not Outcome.ACCEPTED or edge.post_context is None or edge.findings:
                raise ReplayError(f"kernel did not admit {action.id}")
            context = edge.post_context
            matches(frame)
            trace.append(action.id)
            visited.add(state_key(context))
        return Witness(trace, context, visited)


def _reachable(
    query: Reachable,
    analysis: SliceAnalysis,
    piece: Slice,
    initials: list[dict],
    depth: int,
    deadline: float,
) -> QueryResult | None:
    from .smt_relation import Relation, z3

    roots, numbers = analysis.project_roots(piece, initials)
    relation = Relation(analysis, piece, roots, deadline)
    if not relation.pre.applicable(query.predicate):
        raise Unsupported("SMT goal references missing state")
    goal = relation.pre.term(query.predicate)
    proof = z3.Solver()
    admitted = [relation.pre.term(pred).holds() for pred in relation.spec.explore_states]
    relation.limit(proof)
    totality = proof.check(relation.domain, *admitted, z3.Not(goal.defined))
    if totality == z3.unknown:
        raise TimeoutError(f"Z3 stopped proving goal totality: {proof.reason_unknown()}")
    if totality != z3.unsat:
        raise Unsupported("could not prove the Reachable goal is total over admitted states")

    unroll = Unroll(relation)
    pending = {
        number: (root, unroll.root(root)) for number, root in zip(numbers, roots, strict=True)
    }
    witnesses = {}
    visited: set[bytes] = set()
    for level in range(depth + 1):
        target = unroll.frames[-1].term(query.predicate).holds()
        for number, (root, assumption) in list(pending.items()):
            model = unroll.solve(assumption, target)
            if model is None:
                continue
            witness = unroll.replay(model, root)
            try:
                reached = evaluate(query.predicate, witness.context)
            except Exception as exc:
                raise ReplayError(f"replayed goal raised {exc}") from exc
            if not reached:
                raise ReplayError("replayed path did not reach the goal")
            witnesses[number] = witness
            visited.update(witness.visited)
            del pending[number]
        if not pending or level == depth or not relation.actions:
            break
        unroll.extend()
    if pending:
        return None

    first = witnesses[numbers[0]]
    label = query.label or _describe(query.predicate)
    return QueryResult(
        query.id,
        "Reachable",
        findings=[
            Finding(
                Severity.INFO,
                f"query:{query.id}",
                f"'{label}' reachable (replayed): "
                f"{f'init #{number} ⊢ ' if len(initials) > 1 else ''}{_trace_str(witness.trace)}",
                Code.WITNESS,
            )
            for number, witness in sorted(witnesses.items())
        ],
        states_explored=len(visited),
        trace=first.trace,
        witness_key=state_key(first.context),
        slice=piece.summary(),
    )


def _firing_batch(
    analysis: SliceAnalysis,
    piece: Slice,
    initials: list[dict],
    targets: list[Action],
    fired: dict[str, int],
    depth: int,
    deadline: float,
) -> None:
    from .smt_relation import Relation, z3

    roots, _ = analysis.project_roots(piece, initials)
    relation = Relation(analysis, piece, roots, deadline)
    unroll = Unroll(relation)
    rooted = [unroll.root(root) for root in roots]
    by_id = {id(action): index for index, action in enumerate(relation.actions)}
    pending = {by_id[id(a)]: a.id for a in targets if id(a) in by_id}
    if not pending:
        return
    unroll.solver.add(z3.Or(*rooted))
    for _ in range(depth):
        unroll.extend()
        tag = unroll.choices[-1]
        while pending:
            model = unroll.solve(z3.Or(*(tag == index for index in pending)))
            if model is None:
                break
            root = next(
                root
                for root, term in zip(roots, rooted, strict=True)
                if z3.is_true(model.eval(term, model_completion=True))
            )
            witness = unroll.replay(model, root)
            action_id = pending.pop(model.eval(tag).as_long())
            if witness.trace[-1] != action_id:
                raise ReplayError(f"replayed path did not fire {action_id}")
            fired[action_id] = len(witness.trace)
        if not pending:
            return


def _live(
    query: DeadActions,
    analysis: SliceAnalysis,
    initials: list[dict],
    coverage: dict[int, Exploration],
    fired: dict[str, int],
    depth: int,
    deadline: float,
) -> QueryResult | None:
    from analint.validator.explorer import _dead_actions_result

    groups: dict[tuple, tuple[Slice, list[Action]]] = {}
    state_types = set(analysis.spec.entities)
    for action in analysis.spec.actions:
        exp = coverage.get(id(action))
        if exp is not None and (not exp.capped or action.id in exp.fired | exp.excluded.keys()):
            continue
        if reason := action_exclusion(action, state_types):
            exclusion = Exploration(store_edges=False)
            exclusion.excluded[action.id] = reason
            coverage[id(action)] = exclusion
            continue
        piece = analysis.action_slice(action, initials)
        groups.setdefault(piece.key, (piece, []))[1].append(action)

    unsupported = None
    limited = False
    for remaining, (piece, actions) in zip(range(len(groups), 0, -1), groups.values(), strict=True):
        now = monotonic()
        try:
            _firing_batch(
                analysis, piece, initials, actions, fired, depth, now + (deadline - now) / remaining
            )
        except Unsupported as exc:
            unsupported = str(exc)
        except TimeoutError:
            limited = True

    if all(
        action.id in fired
        or (
            (exp := coverage.get(id(action))) is not None
            and (action.id in exp.fired or action.id in exp.excluded)
        )
        for action in analysis.spec.actions
    ):
        return _dead_actions_result(
            query, analysis.spec, coverage, [], initials, replayed_firings=fired.keys()
        )
    if limited:
        raise TimeoutError("SMT-BMC firing search timed out")
    if unsupported is not None:
        raise Unsupported(unsupported)
    return None


def attempt(
    route: Route,
    query: Query | None,
    analysis: SliceAnalysis | None,
    initials: list[dict] | None,
    *,
    piece: Slice | None = None,
    coverage: dict[int, Exploration] | None = None,
    fired: dict[str, int] | None = None,
) -> QueryResult | None:
    started = perf_counter()
    timeout = (
        route.preference.timeout_seconds if route.preference.engine in ("smt-bmc", "auto") else None
    ) or DEFAULT_SECONDS
    depth = route.preference.max_depth or DEFAULT_DEPTH
    deadline = bounded_deadline(monotonic() + timeout)
    assert deadline is not None
    result = None
    reason = "no witness within the SMT-BMC depth limit"
    outcome = "limit_reached"
    try:
        if analysis is None or not initials or not isinstance(query, (Reachable, DeadActions)):
            raise Unsupported("SMT-BMC supports Reachable and DeadActions firing witnesses")
        if monotonic() >= deadline:
            raise TimeoutError
        with measure_stage("property_decision", "smt-bmc", f"query:{query.id}"):
            if isinstance(query, Reachable):
                assert piece is not None
                result = _reachable(query, analysis, piece, initials, depth, deadline)
            else:
                assert coverage is not None and fired is not None
                result = _live(query, analysis, initials, coverage, fired, depth, deadline)
        if result is not None:
            outcome, reason = "decided", None
    except TimeoutError as exc:
        reason = str(exc) or "SMT-BMC search timed out"
    except ImportError as exc:
        outcome, reason = "unavailable", f"install analint[smt] to use Z3 ({exc})"
    except ReplayError as exc:
        outcome, reason = "replay_failed", str(exc)
    except Unsupported as exc:
        outcome, reason = "unsupported", str(exc)
    route.record(
        "smt-bmc",
        "partial" if fired and outcome in ("unsupported", "limit_reached") else outcome,
        reason,
        (perf_counter() - started) * 1000,
        {"timeout_seconds": timeout, "max_depth": depth},
    )
    if fired:
        route.attempts[-1].fired = dict(sorted(fired.items()))
    if result is not None:
        route.finish(result)
    return result
