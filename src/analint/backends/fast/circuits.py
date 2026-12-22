"""Compile the DSL directly to Boolean circuits over finite scalar encodings."""

from __future__ import annotations

import operator
from collections import OrderedDict
from collections.abc import Callable, Iterable
from enum import Enum, Flag
from itertools import chain, product
from math import gcd
from typing import Any

from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.enabled import _Enabled
from analint.models.expr import (
    _AddExpr,
    _BinaryExpr,
    _FloorDivExpr,
    _MulExpr,
    _SubExpr,
    floor_divide,
)
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.old import _Old
from analint.models.predicate import (
    Predicate,
    _And,
    _Eq,
    _Gt,
    _Gte,
    _Implies,
    _In,
    _IsNotNull,
    _IsNull,
    _Lt,
    _Lte,
    _Ne,
    _Not,
    _Or,
)
from analint.models.quantifier import (
    _Count,
    _Exists,
    _ForAll,
    _Max,
    _Min,
    _Present,
    _Sum,
    bind_operand,
    bind_predicate,
)
from analint.models.scope import InstanceRef, field_context_key, is_field_ref
from analint.validator.enabled import lower_enabled
from analint.validator.slicing import PRESENT, Var
from analint.validator.structural import _guarded_parts

from .native import BDD, Unsupported

Atom = tuple[type, Any]
Values = dict[Atom, int]
Test = tuple[int, int]  # true, false. Their complement is the evaluation error.


def _multiply(left: Any, right: Any) -> Any:
    if isinstance(left, str) or isinstance(right, str):
        raise Unsupported("string multiplication has no bounded circuit")
    return operator.mul(left, right)


ARITHMETIC = {
    _AddExpr: operator.add,
    _SubExpr: operator.sub,
    _MulExpr: _multiply,
    _FloorDivExpr: floor_divide,
}
COMPARE: dict[type, Callable[[Any, Any], Any]] = {
    _Eq: operator.eq,
    _Ne: operator.ne,
    _Gt: operator.gt,
    _Gte: operator.ge,
    _Lt: operator.lt,
    _Lte: operator.le,
}
DOMAIN_LIMIT = 1024
PAIR_LIMIT = 150_000
_COMPARISONS = ("__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__")
_OPERATORS = (
    "__add__",
    "__radd__",
    "__sub__",
    "__rsub__",
    "__mul__",
    "__rmul__",
    "__floordiv__",
    "__rfloordiv__",
)


def atom(value: Any) -> Atom:
    kind = type(value)
    if kind in (bool, str, int, type(None)):
        if kind is int and value.bit_length() > 1024:
            raise Unsupported("integer exceeds the symbolic encoding limit")
        if kind is str and len(value) > 4096:
            raise Unsupported("string exceeds the symbolic encoding limit")
        return kind, value
    if isinstance(value, Enum) and not isinstance(value, Flag):
        base = int if isinstance(value, int) else str if isinstance(value, str) else object
        standards = (*_COMPARISONS, *_OPERATORS)
        if all(getattr(kind, name, None) is getattr(base, name, None) for name in standards) and (
            kind.__hash__ in (Enum.__hash__, int.__hash__, str.__hash__)
        ):
            return kind, value
    raise Unsupported(f"unsupported symbolic scalar {kind.__name__}")


def field_var(value: Any) -> Var:
    return field_context_key(value), value.field_name


def literal(value: Any) -> Values:
    return {atom(value): 1}


class DomainTooWide(Unsupported):
    """A value set exceeded the finite-domain budget."""


class TooManyPairs(Unsupported):
    """Tabular arithmetic exceeded the operand-pair budget."""


def _bounded(values: Iterable[Atom]) -> set[Atom]:
    result: set[Atom] = set()
    for value in values:
        result.add(value)
        if len(result) > DOMAIN_LIMIT:
            raise DomainTooWide(f"{len(result):,} atoms exceeds the {DOMAIN_LIMIT:,}-atom limit")
    return result


def _pairs(
    left: Iterable[Atom], right: Iterable[Atom], fn: Callable, check: Callable[[], None]
) -> Iterable[Atom]:
    for i, ((_, a), (_, b)) in enumerate(product(left, right)):
        if i % 256 == 0:
            check()
        try:
            value = fn(a, b)
        except (TypeError, ValueError, ArithmeticError):
            continue
        yield atom(value)


def _arithmetic_values(
    left: set[Atom], right: set[Atom], fn: Callable, check: Callable[[], None]
) -> Iterable[Atom]:
    if (
        fn in (operator.add, operator.sub)
        and len(left) * len(right) >= 256
        and all(kind is int for kind, _ in left | right)
    ):
        a = [value for _, value in left]
        b = [value if fn is operator.add else -value for _, value in right]
        lo_a, lo_b = min(a), min(b)
        # Work in units of the common stride. Shifting a bitset for each
        # left-hand value produces the exact sumset, even with holes.
        da, db = [value - lo_a for value in a], [value - lo_b for value in b]
        step = gcd(*da, *db)
        width = (max(da) + max(db)) // step
        if width <= 4096:
            mask = sum(1 << (value // step) for value in db)
            result = 0
            for value in da:
                result |= mask << (value // step)
            return (atom(lo_a + lo_b + i * step) for i in range(width + 1) if result >> i & 1)
    if (pairs := len(left) * len(right)) > PAIR_LIMIT:
        raise TooManyPairs(
            f"arithmetic inference needs {pairs:,} operand pairs (limit {PAIR_LIMIT:,})"
        )
    return _pairs(left, right, fn, check)


def abstract(
    node: Any,
    fields: dict[Var, set[Atom]],
    check: Callable[[], None],
    *,
    allow_wide_result: bool = False,
    select_arm: Callable[[_If], int | None] | None = None,
) -> set[Atom]:
    """Over-approximate successful values, allowing assignment results to be wider."""
    check()
    if is_field_ref(node):
        return fields.get(field_var(node), set())
    if isinstance(node, Key) and isinstance(node.target, InstanceRef):
        return {atom(node.target.key)}
    if isinstance(node, BoolValue):
        return {atom(False), atom(True)}
    collect = set if allow_wide_result else _bounded
    if isinstance(node, _If):
        selected = select_arm(node) if select_arm is not None else None
        arms = node.arms if selected is None else (node.arms[selected],)
        # Each arm is itself a possible assignment result.
        return collect(
            value
            for arm in arms
            for value in abstract(
                arm, fields, check, allow_wide_result=allow_wide_result, select_arm=select_arm
            )
        )
    if isinstance(node, _Lookup):
        return {atom(value) for _, value in node.entries}
    if isinstance(node, _BinaryExpr) and type(node) in ARITHMETIC:
        left = abstract(node.left, fields, check, select_arm=select_arm)
        right = abstract(node.right, fields, check, select_arm=select_arm)
        return collect(_arithmetic_values(left, right, ARITHMETIC[type(node)], check))
    if isinstance(node, _Count):
        return {atom(i) for i in range(len(list(node.variable.scope)) + 1)}
    if isinstance(node, (_Sum, _Min, _Max)):
        result = {atom(0)} if isinstance(node, _Sum) else set()
        for ref in node.variable.scope:
            values = abstract(
                bind_operand(node.operand, node.variable, ref), fields, check, select_arm=select_arm
            )
            if isinstance(node, _Sum):
                result |= _bounded(_arithmetic_values(result, values, operator.add, check))
            else:
                result |= values
            if len(result) > DOMAIN_LIMIT:
                raise DomainTooWide(
                    f"{type(node).__name__[1:]} has {len(result):,} atoms (limit {DOMAIN_LIMIT:,})"
                )
        return result
    return {atom(node)}


class Circuits:
    def __init__(
        self,
        bdd: BDD,
        fields: dict[Var, Values],
        present_keys: frozenset,
        *,
        previous: Circuits | None = None,
    ) -> None:
        self.bdd = bdd
        self.fields = fields
        self.present_keys = present_keys
        self.previous = previous
        self.arithmetic_cache: OrderedDict[tuple, Values] = (
            previous.arithmetic_cache if previous is not None else OrderedDict()
        )

    def safe(self, values: Values | Test) -> int:
        return self.bdd.any(values.values() if isinstance(values, dict) else values)

    def put(self, values: Values, item: Atom, guard: int) -> None:
        if guard:
            existing = values.get(item, 0)
            values[item] = self.bdd.either(existing, guard) if existing else guard

    def transform(self, values: Values, fn: Callable[[Any], Any]) -> Values:
        result: Values = {}
        for (_, value), guard in self.bdd.checked(values.items()):
            try:
                output = fn(value)
            except (TypeError, ValueError, ArithmeticError):
                continue
            self.put(result, atom(output), guard)
        return result

    def _binary_pairs(
        self, left: Values, right: Values
    ) -> Iterable[tuple[tuple[Atom, int], tuple[Atom, int]]]:
        pairs = len(left) * len(right)
        if pairs <= PAIR_LIMIT:
            return product(left.items(), right.items())

        # Each operand has at most one value in a state. If seeing a value
        # on one side implies the same value on the other, only its diagonal
        # pair is possible. This is common for a conditional that returns an
        # input unchanged on one branch. Keep all other pairs, including
        # undefined arithmetic, on the ordinary evaluation path.
        for rows, columns in ((right, left), (left, right)):
            forced = {
                value
                for value, guard in self.bdd.checked(rows.items())
                if value in columns and not self.bdd.intersects(guard, columns[value] ^ 1)
            }
            if len(forced) + (len(rows) - len(forced)) * len(columns) <= PAIR_LIMIT:
                diagonal = (((v, left[v]), (v, right[v])) for v in forced)
                rest = (item for item in rows.items() if item[0] not in forced)
                other = (
                    product(left.items(), rest) if rows is right else product(rest, right.items())
                )
                return chain(diagonal, other)
        raise TooManyPairs(f"tabular circuit needs {pairs:,} operand pairs (limit {PAIR_LIMIT:,})")

    def binary(self, left: Values, right: Values, fn: Callable[[Any, Any], Any]) -> Values:
        pairs = len(left) * len(right)
        key = None
        if fn in ARITHMETIC.values() and pairs >= 64:
            key = fn, tuple(left.items()), tuple(right.items())
            if key in self.arithmetic_cache:
                self.arithmetic_cache.move_to_end(key)
                return self.arithmetic_cache[key]
        result: Values = {}
        for ((_, a), x), ((_, b), y) in self.bdd.checked(self._binary_pairs(left, right)):
            guard = self.bdd.both(x, y)
            if guard:
                try:
                    output = fn(a, b)
                except (TypeError, ValueError, ArithmeticError):
                    continue
                self.put(result, atom(output), guard)
        if key is not None:
            self.arithmetic_cache[key] = result
            if len(self.arithmetic_cache) > 32:
                self.arithmetic_cache.popitem(last=False)
        return result

    def compare(self, left: Values, right: Values, fn: Callable[[Any, Any], bool]) -> Test:
        if len(left) * len(right) < 64 or any(
            kind is not int for kind, _ in left.keys() | right.keys()
        ):
            values = self.binary(left, right, fn)
            return values.get(atom(True), 0), values.get(atom(False), 0)
        bdd = self.bdd
        safe = bdd.both(self.safe(left), self.safe(right))
        if fn in (operator.eq, operator.ne):
            equal = bdd.any(bdd.both(left[key], right[key]) for key in left.keys() & right.keys())
            different = bdd.both(safe, equal ^ 1)
            return (equal, different) if fn is operator.eq else (different, equal)
        if fn in (operator.gt, operator.ge):
            left, right = right, left
            fn = operator.lt if fn is operator.gt else operator.le
        # Sweep thresholds in descending order, reusing the right-hand mask.
        remaining = iter(sorted(right, key=lambda key: key[1], reverse=True))
        bound = next(remaining, None)
        allowed = yes = 0
        for key in bdd.checked(sorted(left, key=lambda key: key[1], reverse=True)):
            while bound is not None and fn(key[1], bound[1]):
                allowed = bdd.either(allowed, right[bound])
                bound = next(remaining, None)
            yes = bdd.either(yes, bdd.both(left[key], allowed))
        return yes, bdd.both(safe, yes ^ 1)

    def choose(self, test: int, yes: Values, no: Values) -> Values:
        if test < 2:
            return yes if test else no
        return {
            value: guard
            for value in self.bdd.checked(yes.keys() | no.keys())
            if (guard := self.bdd.ite(test, yes.get(value, 0), no.get(value, 0)))
        }

    def present(self, key: Any) -> int:
        if not isinstance(key, InstanceRef):
            return int(key in self.present_keys)
        return self.fields.get((key, PRESENT), {}).get(atom(True), 0)

    def condition(self, node: Any) -> Test:
        if isinstance(node, Predicate):
            return self.predicate(node)
        values = self.operand(node)
        return values.get(atom(True), 0), values.get(atom(False), 0)

    def operand(self, node: Any) -> Values:
        if isinstance(node, _Old):
            return (self.previous or self).operand(node.operand)
        if is_field_ref(node):
            key, name = field_var(node)
            values = self.fields.get((key, name), {})
            return self.choose(self.present(key), values, {})
        if isinstance(node, Key) and isinstance(node.target, InstanceRef):
            return literal(node.target.key)
        if isinstance(node, BoolValue):
            yes, no = self.predicate(node.predicate)
            return {atom(True): yes, atom(False): no}
        if isinstance(node, _If):
            masks = self.condition(node.condition)
            result: Values = {}
            for mask, arm in zip(masks, node.arms, strict=True):
                if mask:
                    for value, guard in self.operand(arm).items():
                        self.put(result, value, self.bdd.both(mask, guard))
            return result
        if isinstance(node, _Lookup):
            return self.transform(self.operand(node.selector), node.value)
        if isinstance(node, _BinaryExpr) and type(node) in ARITHMETIC:
            left, right = self.operand(node.left), self.operand(node.right)
            try:
                return self.binary(left, right, ARITHMETIC[type(node)])
            except TooManyPairs as exc:
                raise TooManyPairs(f"{node!r}: {exc}") from exc
        if isinstance(node, (_Count, _Sum, _Min, _Max)):
            return self.aggregate(node)
        return literal(node)

    def aggregate(self, node: _Count | _Sum | _Min | _Max) -> Values:
        summing = isinstance(node, (_Sum, _Count))
        result = literal(0 if summing else None)
        for ref in node.variable.scope:
            if isinstance(node, _Count):
                yes, no = self.predicate(bind_predicate(node.predicate, node.variable, ref))
                values = {atom(1): yes, atom(0): no}
            else:
                values = self.operand(bind_operand(node.operand, node.variable, ref))
            if summing:
                combine = operator.add
            else:
                # None is the empty accumulator. An actual None operand needs a
                # distinct marker, so use stock for those Min/Max expressions.
                if atom(None) in values:
                    raise Unsupported("nullable Min/Max operand")
                compare = min if isinstance(node, _Min) else max

                def combine(a: Any, b: Any, compare: Callable = compare) -> Any:
                    return b if a is None else compare(a, b)

            result = self.choose(self.present(ref), self.binary(result, values, combine), result)
        if not summing:
            result.pop(atom(None), None)
        return result

    def predicate(self, node: Any) -> Test:
        bdd = self.bdd
        bdd.ensure()
        if isinstance(node, _Enabled):
            return self.predicate(lower_enabled(node))
        if type(node) in COMPARE:
            return self.compare(
                self.operand(node.left), self.operand(node.right), COMPARE[type(node)]
            )
        if isinstance(node, (_IsNull, _IsNotNull)):
            values = self.operand(node.operand)
            pair = (
                values.get(atom(None), 0),
                bdd.any(guard for (_, value), guard in values.items() if value is not None),
            )
            return pair if isinstance(node, _IsNull) else pair[::-1]
        if isinstance(node, _Present):
            yes = self.present(node.target)
            return yes, yes ^ 1
        if isinstance(node, _Not):
            return self.predicate(node.expr)[::-1]
        if isinstance(node, _Implies):
            yes, no = self.predicate(node.left)
            other_yes, other_no = self.predicate(node.right)
            return bdd.either(no, bdd.both(yes, other_yes)), bdd.both(yes, other_no)
        if isinstance(node, (_And, _Or)):
            test: Test = (1, 0)
            disjunction = isinstance(node, _Or)
            for part in node.exprs:
                yes, no = self.predicate(part)
                if disjunction:
                    yes, no = no, yes
                test = bdd.both(test[0], yes), bdd.either(test[1], bdd.both(test[0], no))
            return test[::-1] if disjunction else test
        if isinstance(node, (_ForAll, _Exists)):
            all_members = isinstance(node, _ForAll)
            accepted, safe = 1, 1
            for ref in node.variable.scope:
                yes, no = self.predicate(bind_predicate(node.predicate, node.variable, ref))
                present = self.present(ref)
                accepted = bdd.both(accepted, bdd.either(present ^ 1, yes if all_members else no))
                safe = bdd.both(safe, bdd.either(present ^ 1, bdd.either(yes, no)))
            test = bdd.both(safe, accepted), bdd.both(safe, accepted ^ 1)
            return test if all_members else test[::-1]
        if isinstance(node, _In):
            operand = self.operand(node.operand)
            safe, member = self.safe(operand), 0
            for element in node.values:
                values = self.operand(element)
                safe = bdd.both(safe, self.safe(values))
                equal, _ = self.compare(operand, values, operator.eq)
                member = bdd.either(member, equal)
            return bdd.both(safe, member), bdd.both(safe, member ^ 1)
        raise Unsupported(f"unsupported symbolic predicate {type(node).__name__}")

    def applicable(
        self, node: Any, *, all_arms: bool = False, guarded: frozenset[InstanceRef] = frozenset()
    ) -> int:
        """Mirror the invariant walk, including presence-dependent quantified bodies."""
        bdd = self.bdd
        if isinstance(node, _Enabled):
            return self.applicable(lower_enabled(node), all_arms=True, guarded=guarded)
        if is_field_ref(node):
            key = field_context_key(node)
            return 1 if key in guarded else self.present(key)
        if isinstance(node, (_ForAll, _Exists, _Count, _Sum, _Min, _Max)):
            operand = isinstance(node, (_Sum, _Min, _Max))
            body = node.operand if operand else node.predicate
            bind = bind_operand if operand else bind_predicate
            return bdd.all(
                bdd.either(
                    self.present(ref) ^ 1,
                    self.applicable(
                        bind(body, node.variable, ref), all_arms=all_arms, guarded=guarded
                    ),
                )
                for ref in node.variable.scope
            )
        if not all_arms and isinstance(node, (_And, _Or, _Implies)):
            return bdd.all(
                self.applicable(part, guarded=guarded | safe) for part, safe in _guarded_parts(node)
            )
        if isinstance(node, (_And, _Or)):
            parts = node.exprs
        elif type(node) in COMPARE or isinstance(node, (_Implies, _BinaryExpr)):
            parts = (node.left, node.right)
        elif isinstance(node, _In):
            parts = (node.operand, *node.values)
        elif isinstance(node, (_IsNull, _IsNotNull)):
            parts = (node.operand,)
        elif isinstance(node, _Lookup):
            parts = (node.selector,)
        elif isinstance(node, _Not):
            parts = (node.expr,)
        elif isinstance(node, _If):
            parts = (node.condition, *node.arms) if all_arms else (node.condition,)
        elif isinstance(node, BoolValue):
            parts = (node.predicate,)
        else:
            parts = ()
        return bdd.all(self.applicable(part, all_arms=all_arms, guarded=guarded) for part in parts)
