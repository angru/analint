"""Optional comparison of accepted transitions on complete, legal input states."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING, Any

import z3

from analint.backends.fast.native import Unsupported
from analint.backends.fast.smt_relation import Frame, Relation, Term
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


def _compare(spec: Spec, roots: list[dict], trials: list[Trial], results: dict) -> None:
    # Search filters are not part of an action's behaviour in a Flow.
    original = trials[0].action.model_copy(update={"explore_pre": []})
    local = spec.model_copy(update={"actions": [original], "explore_states": []})
    analysis = SliceAnalysis(local)
    if not analysis.sliceable or spec.scopes:
        return
    variables = frozenset(analysis.action_vars[id(original)]).union(*analysis.inv_vars.values())
    piece = Slice(variables, (original,), tuple(spec.invariants))
    relation = _Comparison(analysis, piece, roots, monotonic() + 5)
    if not relation.actions:
        return
    solver = z3.Solver()
    solver.add(
        relation.domain, *(relation.pre.term(inv.expression).holds() for inv in spec.invariants)
    )
    relation.limit(solver)
    if solver.check() != z3.sat:
        return
    base = relation.edge(original, relation.plans[0])
    for trial in trials:
        variant = trial.variant.model_copy(update={"explore_pre": []})
        edge = relation.edge(variant, build_plan(variant, spec.lifecycles))
        relation.limit(solver)
        verdict = solver.check(z3.Xor(base, edge))
        if verdict != z3.unknown:
            results[trial.id] = "different" if verdict == z3.sat else "same"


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
