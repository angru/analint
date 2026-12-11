from __future__ import annotations

from typing import Any

from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.enabled import _Enabled
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr, floor_divide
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
    Bound,
    BoundField,
    _Count,
    _Exists,
    _ForAll,
    _Max,
    _Min,
    _Present,
    _Sum,
)
from analint.models.scope import (
    ContextKey,
    InstanceRef,
    context_key_label,
    field_context_key,
    is_field_ref,
    is_present,
    present_instances,
)
from analint.models.value import is_literal_operand
from analint.validator.enabled import lower_enabled
from analint.validator.model_memo import memoized

Context = dict[Any, Any]


class _ChangeContext(dict):
    def __init__(self, current: Context, previous: _ChangeContext | None = None) -> None:
        super().__init__(current)
        self.previous = self if previous is None else previous


def _before(context: Context) -> Context:
    if not isinstance(context, _ChangeContext):
        raise UnsupportedPredicateError("Old is only valid in Action.ensures")
    return context.previous


class UnsupportedPredicateError(TypeError):
    """An object that is not a known predicate node reached the evaluator.

    A verifier must never guess: an unknown node is a model error, not `True`.
    """


class MissingInputError(KeyError):
    """A field read reached an omitted entity or an absent scope slot."""

    def __init__(self, key: ContextKey, field: str, *, absent: bool = False) -> None:
        label = context_key_label(key)
        reason = "is absent" if absent else "was not supplied"
        self.message = f"missing input {label}.{field} (\u0027{label}\u0027 {reason})"
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message


def _if_condition(value: Any) -> bool:
    if type(value) is not bool:
        raise TypeError("If condition must evaluate to a boolean")
    return value


def resolve(
    operand: Any,
    context: Context,
    bindings: dict[Bound, Any] | None = None,
) -> Any:
    bindings = bindings or {}
    if isinstance(operand, _Old):
        return resolve(operand.operand, _before(context), bindings)
    if isinstance(operand, BoolValue):
        return evaluate(operand.predicate, context, bindings)
    if isinstance(operand, _If):
        condition = operand.condition
        test = evaluate if isinstance(condition, Predicate) else resolve
        arm = (
            operand.then_value
            if _if_condition(test(condition, context, bindings))
            else operand.else_value
        )
        return resolve(arm, context, bindings)
    if isinstance(operand, _Lookup):
        return operand.value(resolve(operand.selector, context, bindings))
    if isinstance(operand, Key):
        target = operand.target
        if isinstance(target, Bound):
            target = bindings.get(target)
            if target is None:
                raise KeyError(f"Bound variable '{operand.target.name}' has no quantifier binding")
        if not isinstance(target, InstanceRef):
            raise TypeError("Key target must resolve to an InstanceRef")
        return target.key
    if is_field_ref(operand):
        key = field_context_key(operand)
        entity = context.get(key)
        if entity is None:
            raise MissingInputError(key, operand.field_name)
        if not is_present(context, key):
            raise MissingInputError(key, operand.field_name, absent=True)
        return getattr(entity, operand.field_name)
    if isinstance(operand, BoundField):
        instance = bindings.get(operand.variable)
        if instance is None:
            raise KeyError(f"Bound variable '{operand.variable.name}' has no quantifier binding")
        entity = context.get(instance)
        if entity is None:
            raise MissingInputError(instance, operand.field_name)
        if not is_present(context, instance):
            raise MissingInputError(instance, operand.field_name, absent=True)
        return getattr(entity, operand.field_name)
    if isinstance(operand, _AddExpr):
        return resolve(operand.left, context, bindings) + resolve(operand.right, context, bindings)
    if isinstance(operand, _SubExpr):
        return resolve(operand.left, context, bindings) - resolve(operand.right, context, bindings)
    if isinstance(operand, _MulExpr):
        return resolve(operand.left, context, bindings) * resolve(operand.right, context, bindings)
    if isinstance(operand, _FloorDivExpr):
        return floor_divide(
            resolve(operand.left, context, bindings), resolve(operand.right, context, bindings)
        )
    if isinstance(operand, _Count):
        results = [
            evaluate(operand.predicate, context, {**bindings, operand.variable: instance})
            for instance in present_instances(operand.variable.scope, context)
        ]
        return sum(results)
    if isinstance(operand, (_Sum, _Min, _Max)):
        values = [
            resolve(operand.operand, context, {**bindings, operand.variable: instance})
            for instance in present_instances(operand.variable.scope, context)
        ]
        if isinstance(operand, _Sum):
            return sum(values)
        if not values:
            name = type(operand).__name__[1:]
            scope = operand.variable.scope
            raise ValueError(
                f"{name} over Scope '{scope.id or scope.entity_cls.__name__}' "
                f"has no present instances"
            )
        if isinstance(operand, _Min):
            return min(values)
        return max(values)
    if not is_literal_operand(operand):
        raise UnsupportedPredicateError(f"unsupported operand node: {type(operand).__name__}")
    return operand


def evaluate(
    pred: Predicate,
    context: Context,
    bindings: dict[Bound, Any] | None = None,
) -> bool:
    bindings = bindings or {}
    if isinstance(pred, _Enabled):
        return evaluate(lower_enabled(pred), context, bindings)
    if isinstance(pred, _Eq):
        return resolve(pred.left, context, bindings) == resolve(pred.right, context, bindings)
    if isinstance(pred, _Ne):
        return resolve(pred.left, context, bindings) != resolve(pred.right, context, bindings)
    if isinstance(pred, _Gt):
        return resolve(pred.left, context, bindings) > resolve(pred.right, context, bindings)
    if isinstance(pred, _Gte):
        return resolve(pred.left, context, bindings) >= resolve(pred.right, context, bindings)
    if isinstance(pred, _Lt):
        return resolve(pred.left, context, bindings) < resolve(pred.right, context, bindings)
    if isinstance(pred, _Lte):
        return resolve(pred.left, context, bindings) <= resolve(pred.right, context, bindings)
    if isinstance(pred, _And):
        return all(evaluate(e, context, bindings) for e in pred.exprs)
    if isinstance(pred, _Or):
        return any(evaluate(e, context, bindings) for e in pred.exprs)
    if isinstance(pred, _Not):
        return not evaluate(pred.expr, context, bindings)
    if isinstance(pred, _Implies):
        return (not evaluate(pred.left, context, bindings)) or evaluate(
            pred.right, context, bindings
        )
    if isinstance(pred, _In):
        return resolve(pred.operand, context, bindings) in [
            resolve(value, context, bindings) for value in pred.values
        ]
    if isinstance(pred, _IsNull):
        return resolve(pred.operand, context, bindings) is None
    if isinstance(pred, _IsNotNull):
        return resolve(pred.operand, context, bindings) is not None
    if isinstance(pred, _Present):
        target = bindings.get(pred.target) if isinstance(pred.target, Bound) else pred.target
        if target is None:
            raise KeyError(f"Bound variable '{pred.target.name}' has no quantifier binding")
        return is_present(context, target)
    if isinstance(pred, _ForAll):
        results = [
            evaluate(pred.predicate, context, {**bindings, pred.variable: instance})
            for instance in present_instances(pred.variable.scope, context)
        ]
        return all(results)
    if isinstance(pred, _Exists):
        results = [
            evaluate(pred.predicate, context, {**bindings, pred.variable: instance})
            for instance in present_instances(pred.variable.scope, context)
        ]
        return any(results)
    raise UnsupportedPredicateError(
        f"unsupported predicate node: {pred!r} ({type(pred).__name__}) — "
        f"predicates must be built from analint field comparisons and combinators"
    )


# ── compiled evaluation ──────────────────────────────────────────────────────
# The explorer evaluates the same guards and invariants millions of times; the
# isinstance dispatch above dominated exploration (research/34 §8 E). These
# closures mirror evaluate()/resolve() node by node — same evaluation order,
# same exceptions and messages; an unknown node defers to evaluate(), which
# raises UnsupportedPredicateError exactly as before. Every compiled function
# takes (context, bindings).


@memoized
def compile_predicate(pred: Predicate) -> Any:
    """``f(context) -> bool``, equivalent to ``evaluate(pred, context)``."""
    compiled = _compile_pred(pred)
    return lambda ctx: compiled(ctx, {})


@memoized
def compile_ensure(pred: Predicate) -> Any:
    """Compile f(pre, post), keeping the ordinary evaluator's lazy semantics."""
    compiled = _compile_pred(pred)
    return lambda pre, post: compiled(_ChangeContext(post, _ChangeContext(pre)), {})


@memoized
def compile_operand(operand: Any) -> Any:
    """Compile a value expression, preserving resolve's fallback and errors."""
    compiled = _compile_operand(operand)
    return lambda ctx: compiled(ctx, {})


@memoized
def _compile_pred(pred: Any) -> Any:
    if isinstance(pred, _Enabled):
        return _compile_pred(lower_enabled(pred))
    if isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        left, right = _compile_operand(pred.left), _compile_operand(pred.right)
        if isinstance(pred, _Eq):
            return lambda ctx, b: left(ctx, b) == right(ctx, b)
        if isinstance(pred, _Ne):
            return lambda ctx, b: left(ctx, b) != right(ctx, b)
        if isinstance(pred, _Gt):
            return lambda ctx, b: left(ctx, b) > right(ctx, b)
        if isinstance(pred, _Gte):
            return lambda ctx, b: left(ctx, b) >= right(ctx, b)
        if isinstance(pred, _Lt):
            return lambda ctx, b: left(ctx, b) < right(ctx, b)
        return lambda ctx, b: left(ctx, b) <= right(ctx, b)
    if isinstance(pred, (_And, _Or)):
        parts = tuple(_compile_pred(e) for e in pred.exprs)
        if isinstance(pred, _And):
            return lambda ctx, b: all(part(ctx, b) for part in parts)
        return lambda ctx, b: any(part(ctx, b) for part in parts)
    if isinstance(pred, _Not):
        inner = _compile_pred(pred.expr)
        return lambda ctx, b: not inner(ctx, b)
    if isinstance(pred, _Implies):
        antecedent, consequent = _compile_pred(pred.left), _compile_pred(pred.right)
        return lambda ctx, b: (not antecedent(ctx, b)) or consequent(ctx, b)
    if isinstance(pred, _In):
        operand = _compile_operand(pred.operand)
        values = tuple(_compile_operand(v) for v in pred.values)
        return lambda ctx, b: operand(ctx, b) in [value(ctx, b) for value in values]
    if isinstance(pred, (_IsNull, _IsNotNull)):
        operand = _compile_operand(pred.operand)
        if isinstance(pred, _IsNull):
            return lambda ctx, b: operand(ctx, b) is None
        return lambda ctx, b: operand(ctx, b) is not None
    if isinstance(pred, _Present):
        target = pred.target
        if not isinstance(target, Bound):
            return lambda ctx, b: is_present(ctx, target)

        def present(ctx: Context, b: dict) -> bool:
            instance = b.get(target)
            if instance is None:
                raise KeyError(f"Bound variable '{target.name}' has no quantifier binding")
            return is_present(ctx, instance)

        return present
    if isinstance(pred, (_ForAll, _Exists)):
        variable, scope, body = pred.variable, pred.variable.scope, _compile_pred(pred.predicate)
        # the list is built in full, as in evaluate(): a later member's error
        # is raised even when an earlier one already decides the result
        if isinstance(pred, _ForAll):
            return lambda ctx, b: all(
                [body(ctx, {**b, variable: inst}) for inst in present_instances(scope, ctx)]
            )
        return lambda ctx, b: any(
            [body(ctx, {**b, variable: inst}) for inst in present_instances(scope, ctx)]
        )
    return lambda ctx, b: evaluate(pred, ctx, b)


@memoized
def _compile_operand(operand: Any) -> Any:
    if isinstance(operand, _Old):
        inner = _compile_operand(operand.operand)
        return lambda ctx, b: inner(_before(ctx), b)
    if isinstance(operand, BoolValue):
        return _compile_pred(operand.predicate)
    if isinstance(operand, _If):
        condition = operand.condition
        test = (
            _compile_pred(condition)
            if isinstance(condition, Predicate)
            else _compile_operand(condition)
        )
        yes, no = map(_compile_operand, operand.arms)
        return lambda ctx, b: (yes if _if_condition(test(ctx, b)) else no)(ctx, b)
    if isinstance(operand, _Lookup):
        selector = _compile_operand(operand.selector)
        return lambda ctx, b: operand.value(selector(ctx, b))
    if isinstance(operand, Key):
        if isinstance(operand.target, InstanceRef):
            value = operand.target.key
            return lambda ctx, b: value
        return lambda ctx, b: resolve(operand, ctx, b)
    if is_field_ref(operand):
        key = field_context_key(operand)
        name = operand.field_name
        scoped = isinstance(key, InstanceRef)

        def field(ctx: Context, b: dict) -> Any:
            entity = ctx.get(key)
            if entity is None:
                raise MissingInputError(key, name)
            # is_present(ctx, key), inlined: the entity is already looked up
            if scoped and not entity.__dict__.get("_analint_present", True):
                raise MissingInputError(key, name, absent=True)
            return getattr(entity, name)

        return field
    if isinstance(operand, BoundField):
        variable, name = operand.variable, operand.field_name

        def bound_field(ctx: Context, b: dict) -> Any:
            instance = b.get(variable)
            if instance is None:
                raise KeyError(f"Bound variable '{variable.name}' has no quantifier binding")
            entity = ctx.get(instance)
            if entity is None:
                raise MissingInputError(instance, name)
            if not is_present(ctx, instance):
                raise MissingInputError(instance, name, absent=True)
            return getattr(entity, name)

        return bound_field
    if isinstance(operand, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        left, right = _compile_operand(operand.left), _compile_operand(operand.right)
        if isinstance(operand, _AddExpr):
            return lambda ctx, b: left(ctx, b) + right(ctx, b)
        if isinstance(operand, _SubExpr):
            return lambda ctx, b: left(ctx, b) - right(ctx, b)
        if isinstance(operand, _FloorDivExpr):
            return lambda ctx, b: floor_divide(left(ctx, b), right(ctx, b))
        return lambda ctx, b: left(ctx, b) * right(ctx, b)
    if isinstance(operand, _Count):
        variable, scope = operand.variable, operand.variable.scope
        body = _compile_pred(operand.predicate)
        return lambda ctx, b: sum(
            [body(ctx, {**b, variable: inst}) for inst in present_instances(scope, ctx)]
        )
    if isinstance(operand, (_Sum, _Min, _Max)):
        # empty Min/Max raises exactly as resolve() does
        return lambda ctx, b: resolve(operand, ctx, b)
    # Unknown nodes and opaque objects must not become truthy literal values.
    if not is_literal_operand(operand):
        return lambda ctx, b: resolve(operand, ctx, b)
    return lambda ctx, b: operand
