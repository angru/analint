"""Optional comparison of accepted transitions on complete, legal input states."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING, Any

import z3

from analint.backends.fast.native import Unsupported
from analint.backends.fast.smt_relation import Frame, Relation, Term
from analint.models.action import Action
from analint.models.expr import _FloorDivExpr, _MulExpr
from analint.models.root import Spec
from analint.validator.explorer import build_canonical_initials
from analint.validator.kernel import build_plan
from analint.validator.slicing import Slice, SliceAnalysis

if TYPE_CHECKING:
    from analint.example_trials import Trial


class _ComparisonFrame(Frame):
    def _term(self, node: Any, bindings: tuple) -> Term:
        # A single bounded solver call can try nonlinear terms without changing
        # the fast backend's finite-case policy for repeated reachability calls.
        if not isinstance(node, _MulExpr | _FloorDivExpr):
            return super()._term(node, bindings)
        left, right = self.term(node.left, bindings), self.term(node.right, bindings)
        a, b = left.integer(), right.integer()
        defined = z3.And(left.defined, right.defined)
        if isinstance(node, _MulExpr):
            return Term(a * b, int, defined)
        # Z3 uses Euclidean division. Python floors even for a negative divisor.
        return Term(z3.If(b > 0, a / b, (-a) / (-b)), int, z3.And(defined, b != 0))


class _Comparison(Relation):
    def frame(self, name: str) -> Frame:
        return _ComparisonFrame(super().frame(name).fields, self.keys, self.check)

    def solve(self, solver: z3.Solver, phase: str, *assumptions: z3.BoolRef) -> z3.CheckSatResult:
        self.limit(solver)
        verdict = solver.check(*assumptions)
        self.check()
        if verdict == z3.unknown:
            raise Unsupported(f"{phase}: solver returned unknown ({solver.reason_unknown()})")
        return verdict


def _setup(
    spec: Spec,
    roots: list[dict],
    action: Action,
    deadline: float | None = None,
    *,
    restored: Action | None = None,
) -> tuple[Action, _Comparison, z3.Solver]:
    # Search filters are not part of an action's behaviour in a Flow.
    original = action.model_copy(update={"explore_pre": []})
    actions = [original]
    if restored is not None:
        actions.append(restored.model_copy(update={"explore_pre": []}))
    local = spec.model_copy(update={"actions": actions, "explore_states": []})
    analysis = SliceAnalysis(local)
    if spec.scopes:
        raise Unsupported("SMT comparison does not support scopes")
    if not analysis.sliceable:
        raise Unsupported("SMT comparison cannot determine the model's field dependencies")
    # Both edges frame the same variables. Relation adds terminal-lock reads
    # from both plans, including for fields touched only by the restoration.
    variables = frozenset().union(*analysis.action_vars.values(), *analysis.inv_vars.values())
    piece = Slice(variables, tuple(actions), tuple(spec.invariants))
    relation = _Comparison(
        analysis, piece, roots, monotonic() + 5 if deadline is None else deadline
    )
    if len(relation.actions) != len(actions):
        raise Unsupported("SMT comparison requires action inputs in the state layout")
    solver = z3.Solver()
    solver.add(
        relation.domain, *(relation.pre.term(inv.expression).holds() for inv in spec.invariants)
    )
    return original, relation, solver


def _variant_edge(relation: _Comparison, variant: Action) -> z3.BoolRef:
    variant = variant.model_copy(update={"explore_pre": []})
    return relation.edge(variant, build_plan(variant, relation.spec.lifecycles))


def _compare(spec: Spec, roots: list[dict], trials: list[Trial], results: dict) -> None:
    original, relation, solver = _setup(spec, roots, trials[0].action)
    relation.limit(solver)
    if solver.check() != z3.sat:
        return
    base = relation.edge(original, relation.plans[0])
    for trial in trials:
        edge = _variant_edge(relation, trial.variant)
        relation.limit(solver)
        verdict = solver.check(z3.Xor(base, edge))
        if verdict != z3.unknown:
            results[trial.id] = "different" if verdict == z3.sat else "same"


class DeletionComparison:
    """Share one solver and one local deadline across a bound action's comparisons."""

    def __init__(self, spec: Spec, roots: list[dict], action: Action, deadline: float) -> None:
        original, self.relation, self.solver = _setup(spec, roots, action, deadline)
        if self.relation.solve(self.solver, "Legal inputs") == z3.unsat:
            raise Unsupported("Field constraints and pre-state invariants are inconsistent")
        self.base = self.relation.edge(original, self.relation.plans[0])
        self.never_accepted = (
            self.relation.solve(self.solver, "Original acceptance", self.base) == z3.unsat
        )

    def compare(self, variant: Action) -> str:
        edge = _variant_edge(self.relation, variant)
        verdict = self.relation.solve(self.solver, "Transition comparison", z3.Xor(self.base, edge))
        return "different" if verdict == z3.sat else "same_transition"


def compare_restoration(spec: Spec, roots: list[dict], trial: Trial, deadline: float) -> dict:
    _, relation, solver = _setup(spec, roots, trial.action, deadline, restored=trial.variant)
    if relation.solve(solver, "Legal inputs") == z3.unsat:
        raise Unsupported("Field constraints and pre-state invariants are inconsistent")
    current, restored = (
        relation.edge(action, plan)
        for action, plan in zip(relation.actions, relation.plans, strict=True)
    )
    current_only = relation.solve(solver, "Current-only transition", current, z3.Not(restored))
    restored_only = relation.solve(solver, "Restored-only transition", restored, z3.Not(current))
    status = {
        (True, False): "current_only",
        (False, True): "restored_only",
        (True, True): "both_directions",
        (False, False): "same_transition",
    }[current_only == z3.sat, restored_only == z3.sat]
    never_accepted = (
        current_only == z3.unsat
        and relation.solve(solver, "Current acceptance", current) == z3.unsat
    )
    return {"status": status, "never_accepted": never_accepted}


def compare(spec: Spec, trials: list[Trial]) -> dict[str, str]:
    results = {}
    roots, _ = build_canonical_initials(spec)
    if roots:
        groups: dict[str, list[Trial]] = {}
        for trial in trials:
            groups.setdefault(trial.action.id, []).append(trial)
        for group in groups.values():
            try:
                _compare(spec, roots, group, results)
            except (TimeoutError, Unsupported):
                continue  # Keep undecided trials visible.
    return results
