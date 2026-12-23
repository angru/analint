"""Finite-state DSL terms over Z3 Booleans and mathematical integers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import partial
from operator import eq, ge, gt, le, lt, ne
from time import monotonic
from typing import Any

import z3

from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.enabled import _Enabled
from analint.models.entity import _MISSING, FieldSpec, all_fields
from analint.models.event import Event
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.predicate import (
    Predicate,
    _And,
    _Implies,
    _In,
    _IsNotNull,
    _IsNull,
    _Not,
    _Or,
)
from analint.models.quantifier import Bound, BoundField, _Count, _Exists, _ForAll, _Present, _Sum
from analint.models.scope import InstanceRef, field_context_key, is_field_ref, is_present
from analint.validator.enabled import lower_enabled
from analint.validator.explorer import _field_annotation, action_exclusion
from analint.validator.kernel import _Plan, build_plan
from analint.validator.slicing import PRESENT, Slice, SliceAnalysis, Var, _entity_cls
from analint.validator.structural import _collect_field_refs

from .circuits import COMPARE
from .graph import _updates
from .native import Unsupported

_CASE_LIMIT = 32


def _integer_cases(spec: FieldSpec) -> frozenset[int] | None:
    if spec.values is not None:
        if len(spec.values) <= _CASE_LIMIT and all(type(value) is int for value in spec.values):
            return frozenset(spec.values)
        return None
    lower = [value + offset for value, offset in ((spec.ge, 0), (spec.gt, 1)) if type(value) is int]
    upper = [value - offset for value, offset in ((spec.le, 0), (spec.lt, 1)) if type(value) is int]
    if lower and upper and 0 <= min(upper) - max(lower) < _CASE_LIMIT:
        return frozenset(range(max(lower), min(upper) + 1))
    return None


@dataclass(frozen=True)
class Term:
    value: Any
    kind: type
    defined: Any = True
    choices: frozenset[int] | None = None

    def integer(self) -> Any:
        if self.kind is bool:
            return z3.If(self.value, 1, 0)
        if self.kind is not int:
            raise Unsupported("SMT arithmetic requires integer or boolean operands")
        return self.value

    def truth(self) -> Any:
        if self.kind is not bool:
            raise Unsupported("SMT conditions require a boolean value")
        return self.value

    def holds(self) -> Any:
        return z3.And(self.defined, self.truth())

    def integer_choices(self) -> frozenset[int] | None:
        return frozenset({0, 1}) if self.kind is bool and self.choices is None else self.choices


def literal(value: Any) -> Term:
    kind = type(value)
    if kind is bool:
        return Term(z3.BoolVal(value), bool, choices=frozenset({int(value)}))
    if kind is int:
        return Term(z3.IntVal(value), int, choices=frozenset({value}))
    if value is None:
        return Term(None, type(None))
    if (
        isinstance(value, Enum)
        and kind.__eq__ in (object.__eq__, int.__eq__, str.__eq__)
        and kind.__ne__ in (object.__ne__, int.__ne__, str.__ne__)
    ):
        return Term(z3.IntVal(list(kind).index(value)), kind)
    raise Unsupported(f"SMT does not support values of type {kind.__name__}")


def compare(op: Any, left: Term, right: Term) -> Any:
    if left.kind in (int, bool) and right.kind in (int, bool):
        return op(left.integer(), right.integer())
    if op in (eq, ne):
        if left.kind is right.kind:
            return op(left.value, right.value)
        if type(None) in (left.kind, right.kind):
            return op(0, 1)
    raise Unsupported("SMT comparison mixes incompatible types or orders enum values")


def arithmetic(node: Any, left: Term, right: Term, *, nonlinear: bool = False) -> Term:
    a, b = left.integer(), right.integer()
    defined = z3.And(left.defined, right.defined)
    left_cases, right_cases = left.integer_choices(), right.integer_choices()
    choices = None
    if left_cases and right_cases and len(left_cases) * len(right_cases) <= _CASE_LIMIT:
        operation = {
            _AddExpr: lambda x, y: x + y,
            _SubExpr: lambda x, y: x - y,
            _MulExpr: lambda x, y: x * y,
            _FloorDivExpr: lambda x, y: x // y,
        }[node]
        choices = frozenset(
            operation(x, y)
            for x in left_cases
            for y in right_cases
            if node is not _FloorDivExpr or y
        )
    if node is _AddExpr:
        return Term(a + b, int, defined, choices)
    if node is _SubExpr:
        return Term(a - b, int, defined, choices)
    if node is _MulExpr and left_cases and (not right_cases or len(left_cases) < len(right_cases)):
        a, b, right_cases = b, a, left_cases
    cases = right_cases
    if not cases or len(cases) > _CASE_LIMIT:
        if nonlinear:
            if node is _MulExpr:
                return Term(a * b, int, defined)
            return Term(z3.If(b > 0, a / b, -a / -b), int, z3.And(defined, b != 0))
        raise Unsupported("SMT multiplication and division require a small finite operand")
    # Z3 uses Euclidean division. For a negative divisor, negate both operands
    # to obtain Python's floor of the rational quotient.
    is_division = node is _FloorDivExpr
    if is_division:
        cases = cases - {0}
        defined = z3.And(defined, b != 0)
    value = z3.IntVal(0)
    for k in sorted(cases, reverse=True):
        branch = (a / k if k > 0 else -a / -k) if is_division else a * k
        value = z3.If(b == k, branch, value) if len(cases) > 1 else branch
    return Term(value, int, defined, choices)


def conjunction(terms: list[Term], *, stop_on: bool = False) -> Term:
    """Track definedness only along Python's evaluated branches."""
    prefix = z3.BoolVal(not stop_on)
    checks = []
    for term in terms:
        checks.append(z3.Implies(z3.Not(prefix) if stop_on else prefix, term.defined))
        prefix = (z3.Or if stop_on else z3.And)(prefix, term.truth())
    return Term(prefix, bool, z3.And(*checks))


def constraint(term: Term, spec: FieldSpec | None, *, clamp: bool = False) -> Term:
    if spec is None or term.kind is type(None):
        return term
    value = term.value
    if clamp:
        if spec.saturate in (True, "low") and spec.ge is not None:
            lower = literal(spec.ge)
            if lower.kind is not term.kind:
                raise Unsupported("SMT saturation must preserve the field type")
            value = z3.If(compare(lt, term, lower), lower.value, value)
        if spec.saturate in (True, "high") and spec.le is not None:
            upper = literal(spec.le)
            if upper.kind is not term.kind:
                raise Unsupported("SMT saturation must preserve the field type")
            value = z3.If(compare(gt, term, upper), upper.value, value)
    result = Term(value, term.kind)
    checks = [
        compare(op, result, literal(bound))
        for op, bound in ((ge, spec.ge), (gt, spec.gt), (le, spec.le), (lt, spec.lt))
        if bound is not None
    ]
    if spec.values is not None:
        checks.append(z3.Or(*(compare(eq, result, literal(v)) for v in spec.values)))
    return Term(value, term.kind, z3.And(term.defined, *checks))


class Frame:
    def __init__(
        self, fields: dict[Var, Term], keys: set, check: Any, *, nonlinear: bool = False
    ) -> None:
        self.nonlinear = nonlinear
        self.fields = fields
        self.keys = keys
        self.check = check
        self.expressions: dict[tuple[int, tuple], tuple[Any, Term]] = {}

    def present(self, key: Any) -> Any:
        if isinstance(key, InstanceRef):
            return self.fields[key, PRESENT].value
        return key in self.keys

    def term(self, node: Any, bindings: tuple[tuple[Bound, InstanceRef], ...] = ()) -> Term:
        self.check()
        key = id(node), bindings
        cached = self.expressions.get(key)
        if cached is None:
            cached = node, self._term(node, bindings)
            self.expressions[key] = cached
        return cached[1]

    def _term(self, node: Any, bindings: tuple[tuple[Bound, InstanceRef], ...]) -> Term:
        term = partial(self.term, bindings=bindings)
        if isinstance(node, BoundField) or is_field_ref(node):
            key = (
                dict(bindings)[node.variable]
                if isinstance(node, BoundField)
                else field_context_key(node)
            )
            base = self.fields.get((key, node.field_name))
            if base is None:
                raise Unsupported(f"SMT cannot read {key!r}.{node.field_name}")
            return Term(base.value, base.kind, self.present(key), base.choices)
        if isinstance(node, (_Present, Key)):
            target = dict(bindings)[node.target] if isinstance(node.target, Bound) else node.target
            if isinstance(node, Key):
                return literal(target.key)
            return Term(self.present(target), bool)
        if isinstance(node, BoolValue):
            return term(node.predicate)
        if isinstance(node, _If):
            condition, yes, no = map(term, (node.condition, node.then_value, node.else_value))
            if yes.kind is not no.kind or yes.kind is type(None):
                raise Unsupported("SMT If arms must share a supported sort")
            return Term(
                z3.If(condition.truth(), yes.value, no.value),
                yes.kind,
                z3.And(condition.defined, z3.If(condition.truth(), yes.defined, no.defined)),
                yes.choices | no.choices
                if yes.choices is not None and no.choices is not None
                else None,
            )
        if isinstance(node, _Lookup):
            selector = term(node.selector)
            value = z3.IntVal(0)
            matches = []
            for key, amount in reversed(node.entries):
                match = compare(eq, selector, literal(key))
                matches.append(match)
                value = z3.If(match, amount, value)
            return Term(
                value,
                int,
                z3.And(selector.defined, z3.Or(*matches)),
                frozenset(amount for _, amount in node.entries),
            )
        if isinstance(node, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
            return arithmetic(
                type(node), term(node.left), term(node.right), nonlinear=self.nonlinear
            )
        if type(node) in COMPARE:
            left, right = term(node.left), term(node.right)
            return Term(
                compare(COMPARE[type(node)], left, right),
                bool,
                z3.And(left.defined, right.defined),
            )
        if isinstance(node, _Enabled):
            return term(lower_enabled(node))
        if isinstance(node, (_And, _Or)):
            return conjunction(list(map(term, node.exprs)), stop_on=isinstance(node, _Or))
        if isinstance(node, (_Not, _Implies)):
            child = term(node.expr if isinstance(node, _Not) else node.left)
            negated = Term(z3.Not(child.truth()), bool, child.defined)
            if isinstance(node, _Implies):
                return conjunction([negated, term(node.right)], stop_on=True)
            return negated
        if isinstance(node, _In):
            left = term(node.operand)
            right = list(map(term, node.values))
            return Term(
                z3.Or(*(compare(eq, left, item) for item in right)),
                bool,
                z3.And(left.defined, *(item.defined for item in right)),
            )
        if isinstance(node, (_IsNull, _IsNotNull)):
            is_null = term(node.operand)
            return Term(
                (is_null.kind is type(None)) == isinstance(node, _IsNull), bool, is_null.defined
            )
        if isinstance(node, (_ForAll, _Exists, _Count, _Sum)):
            body = node.operand if isinstance(node, _Sum) else node.predicate
            children = [
                (self.present(slot), self.term(body, (*bindings, (node.variable, slot))))
                for slot in node.variable.scope
            ]
            defined = z3.And(*(z3.Implies(p, child.defined) for p, child in children))
            if isinstance(node, _ForAll):
                return Term(z3.And(*(z3.Implies(p, c.truth()) for p, c in children)), bool, defined)
            if isinstance(node, _Exists):
                return Term(z3.Or(*(z3.And(p, c.truth()) for p, c in children)), bool, defined)
            return Term(z3.Sum(*(z3.If(p, c.integer(), 0) for p, c in children)), int, defined)
        return literal(node)

    def applicable(self, predicate: Predicate) -> bool:
        return all(
            field_context_key(ref) in self.keys for ref in _collect_field_refs(predicate, {})
        )


class Relation:
    """Compile the accepted relation once, then substitute each pair of frames."""

    def __init__(
        self,
        analysis: SliceAnalysis,
        piece: Slice,
        roots: list[dict],
        deadline: float,
        *,
        nonlinear: bool = False,
    ) -> None:
        self.nonlinear = nonlinear
        self.deadline = deadline
        self.spec = analysis.sliced_spec(piece)
        self.keys = set(roots[0])
        if any(root.keys() != self.keys for root in roots):
            raise Unsupported("SMT requires roots with the same state layout")
        slots = {key for scope in self.spec.scopes for key in scope}
        if not slots <= self.keys:
            raise Unsupported("SMT requires bounded slots in the root layout")
        state_types = set(self.spec.entities)
        self.actions = [a for a in self.spec.actions if not action_exclusion(a, state_types)]
        self.plans = [build_plan(a, self.spec.lifecycles) for a in self.actions]
        variables = piece.vars
        if variables is None:
            variables = frozenset(
                [(key, name) for key in self.keys for name in all_fields(_entity_cls(key))]
                + [(key, PRESENT) for key in slots]
            )
        # A writer can remain in a slice with a frozen terminal-lock input.
        # Encode that input from the full root and frame it along the path.
        lock_reads = {
            (key, lc.field_name)
            for plan in self.plans
            for key in plan.frozen
            for lc in self.spec.lifecycles
            if lc.terminal and _entity_cls(key) is lc.entity_cls
        }
        self.variables = sorted(variables | lock_reads, key=lambda v: (repr(v[0]), v[1]))
        self.types: dict[Var, type] = {}
        self.constraints: dict[Var, FieldSpec | None] = {}
        self.choices: dict[Var, frozenset[int]] = {}
        for var in self.variables:
            self.check()
            key, name = var
            if key not in self.keys:
                raise Unsupported(f"SMT cannot model missing state {key!r}")
            if name == PRESENT:
                self.types[var] = bool
                continue
            desc = all_fields(_entity_cls(key))[name]
            kind = _field_annotation(desc.entity_cls, name)
            if isinstance(kind, str):
                default_kind = type(desc.default)
                if kind in (default_kind.__name__, default_kind.__qualname__):
                    kind = default_kind
            if kind not in (int, bool) and not (isinstance(kind, type) and issubclass(kind, Enum)):
                raise Unsupported(f"SMT cannot model the declared type of {key!r}.{name}")
            self.types[var] = kind
            self.constraints[var] = desc.spec
            if kind is bool:
                self.choices[var] = frozenset({0, 1})
            elif kind is int and desc.spec is not None:
                cases = _integer_cases(desc.spec)
                if cases is not None:
                    self.choices[var] = cases
        self.pre = self.frame("pre")
        self.post = self.frame("post")
        self.domain = self.frame_domain(self.pre)
        self.choice = z3.Int("choice")
        self.edges = [
            z3.And(self.choice == index, self.edge(action, plan))
            for index, (action, plan) in enumerate(zip(self.actions, self.plans, strict=True))
        ]
        self.transition = z3.simplify(z3.Or(*self.edges))

    def check(self) -> None:
        if monotonic() >= self.deadline:
            raise TimeoutError

    def limit(self, solver: Any) -> None:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        # Z3 takes an unsigned 32-bit timeout in milliseconds.
        solver.set(timeout=max(1, int(min(remaining, 4_294_967) * 1000)))

    def frame(self, name: str) -> Frame:
        return Frame(
            {
                var: Term(
                    (z3.Bool if kind is bool else z3.Int)(f"{name}_{index}"),
                    kind,
                    choices=self.choices.get(var),
                )
                for index, (var, kind) in enumerate(self.types.items())
            },
            self.keys,
            self.check,
            nonlinear=self.nonlinear,
        )

    def frame_domain(self, frame: Frame) -> Any:
        terms = []
        for var, fspec in self.constraints.items():
            term = frame.fields[var]
            domain = constraint(term, fspec).defined
            if issubclass(term.kind, Enum):
                domain = z3.And(domain, term.value >= 0, term.value < len(term.kind))
            terms.append(z3.Implies(frame.present(var[0]), domain))
        return z3.And(*terms)

    def snapshot(self, frame: Frame, context: dict) -> list:
        facts = []
        if context.keys() != self.keys:
            raise Unsupported("SMT state layout changed during replay")
        for (key, name), term in frame.fields.items():
            self.check()
            present = is_present(context, key)
            if name == PRESENT:
                actual = present
            elif present:
                actual = getattr(context[key], name)
            else:
                continue
            value = literal(actual)
            if value.kind is not term.kind:
                raise Unsupported(f"SMT state has a mixed type for {key!r}.{name}")
            facts.append(term.value == value.value)
        return facts

    def edge(self, action: Action, plan: _Plan) -> Any:
        self.check()
        pre, post = self.pre, self.post
        if any(not plain for _, plain in plan.copy_types.values()):
            raise Unsupported("SMT cannot model custom entity copying")
        enabled = []
        for pred, keys, prereqs, _ in plan.guards:
            if not keys <= pre.keys:
                raise Unsupported(f"SMT guard on {action.id} reads missing state")
            enabled.extend(pre.present(slot) for slot, _ in prereqs)
            enabled.append(pre.term(pred).holds())
        enabled.extend(pre.present(key) for key in plan.frozen)
        enabled.extend(z3.Not(pre.present(key)) for key, _ in plan.creates)
        for lifecycle in self.spec.lifecycles:
            for key in plan.frozen:
                if lifecycle.terminal and _entity_cls(key) is lifecycle.entity_cls:
                    term = pre.fields[key, lifecycle.field_name]
                    enabled.extend(
                        compare(ne, term, literal(value)) for value in lifecycle.terminal
                    )

        updates: dict[Var, Term] = {}
        absent = set()
        valid = []
        for update in _updates(action):
            var = update.variable
            if update.absent:
                absent.add(var)
                continue
            if update.expression is _MISSING:
                raise Unsupported(f"SMT Create on {action.id} has a missing field")
            term = pre.term(update.expression)
            if self.types.get(var) is not term.kind:
                raise Unsupported(f"SMT effect on {action.id} changes the type or layout")
            updates[var] = constraint(term, update.constraint, clamp=True)
            valid.append(updates[var].defined)
        for lc in plan.lifecycle_checks:
            for key in plan.touched:
                var = key, lc.field_name
                if _entity_cls(key) is lc.entity_cls and var in updates:
                    old, new = pre.fields[var], updates[var]
                    valid.append(
                        z3.Or(
                            compare(eq, old, new),
                            *(
                                z3.And(
                                    compare(eq, old, literal(src)), compare(eq, new, literal(dst))
                                )
                                for src, destinations in lc.transitions.items()
                                for dst in destinations
                            ),
                        )
                    )

        valid.extend(post.term(pred).holds() for pred in action.post)
        for event in action.emits:
            if isinstance(event, type):
                continue
            cls = type(event)
            if cls.__init__ is not Event.__init__ or cls.__new__ is not Event.__new__:
                raise Unsupported(f"SMT cannot model custom event constructor on {action.id}")
            for name, desc in all_fields(cls).items():
                term = post.term(event.__dict__.get(name))
                valid.append(constraint(term, desc.spec).defined)
        limits = [
            *(pre.term(pred).holds() for pred in action.explore_pre),
            *(post.term(pred).holds() for pred in self.spec.explore_states),
        ]
        framing = [
            term.value == updates.get(var, pre.fields[var]).value
            for var, term in post.fields.items()
            if var not in absent
        ]
        return z3.And(*enabled, *valid, *limits, *framing)

    def instantiate(self, pre: Frame, post: Frame, choice: Any) -> Any:
        self.check()
        return z3.substitute(
            self.transition,
            (self.choice, choice),
            *((self.pre.fields[var].value, pre.fields[var].value) for var in self.variables),
            *((self.post.fields[var].value, post.fields[var].value) for var in self.variables),
        )
