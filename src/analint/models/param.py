"""Parameterized actions: one declaration, many concrete instances.

A `Param` ranges over a finite domain — entity classes or plain values:

    src    = Param("src", AliceCoins, BobCoins, EveCoins)
    dst    = Param("dst", AliceCoins, BobCoins, EveCoins)
    amount = Param("amount", ge=1, le=3)

    send = Action(
        params=[src, dst, amount],
        where=[src != dst],
        pre=[src.coins >= amount, dst.coins <= MAX_BALANCE - amount],
        effect=[
            Set(src.coins, src.coins - amount),
            Set(dst.coins, dst.coins + amount),
        ],
    )

Expansion happens when the Spec is built: every binding that satisfies the
`where` clauses becomes an ordinary concrete Action (`send(src=AliceCoins,
dst=BobCoins, amount=1)`), so the scenario runner and the reachability engine
never see parameters. Scenarios pick a binding with `send.bind(src=…, …)` —
bindings are memoized, so the scenario's action is identical to the expanded
one. Everything stays declarative and serializable: a parameter is an AST
node, not a host-language loop (research/15 — the factory-function smell).
"""

from __future__ import annotations

from collections.abc import Iterator
from itertools import product
from typing import TYPE_CHECKING, Any
from weakref import ref

from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Delete, Effect, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import FieldDescriptor
from analint.models.expr import Expr, _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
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
from analint.models.quantifier import _Count, _Exists, _ForAll, _Max, _Min, _Present, _Sum
from analint.models.scope import InstanceRef, Scope
from analint.models.symbolic import Symbolic

if TYPE_CHECKING:
    from analint.models.action import Action

Binding = dict[str, Any]


class Param(Symbolic):
    """A named finite domain.

    Three ways to declare the domain, by intent:

        Param("src", Alice, Bob, Eve)   # explicit enumeration (classes/values)
        Param("amount", ge=1, le=3)     # integer range — same vocabulary as Field
        Param("room", Room)             # an Enum class → all its members
        Param("flag", bool)             # → False, True
    """

    def __init__(
        self, name: str, *domain: Any, ge: int | None = None, le: int | None = None
    ) -> None:
        if not name:
            raise TypeError("Param needs a name: Param('src', …)")
        if domain and (ge is not None or le is not None):
            raise TypeError(
                f"Param '{name}': use either an explicit domain or ge=/le= bounds, not both"
            )
        if ge is not None or le is not None:
            if ge is None or le is None:
                raise TypeError(f"Param '{name}': a range needs both ge= and le=")
            if not isinstance(ge, int) or not isinstance(le, int):
                raise TypeError(f"Param '{name}': ge=/le= bounds must be integers")
            if ge > le:
                raise TypeError(f"Param '{name}': ge={ge} is greater than le={le}")
            self.name = name
            self.domain: list[Any] = list(range(ge, le + 1))
            return

        from enum import Enum

        expanded: list[Any] = []
        for entry in domain:
            if isinstance(entry, Scope):
                expanded.extend(entry)
            elif entry is bool:
                expanded.extend([False, True])
            elif entry in (int, float, str):
                raise TypeError(
                    f"Param '{name}': bare {entry.__name__} is an infinite domain — "
                    f"use ge=/le= bounds or enumerate the values"
                )
            elif isinstance(entry, type) and issubclass(entry, Enum):
                expanded.extend(entry)
            else:
                expanded.append(entry)
        if not expanded:
            raise TypeError(f"Param '{name}' needs a non-empty domain")
        self.name = name
        self.domain = expanded

    # attribute access builds field references for entity-class params
    def __getattr__(self, item: str) -> ParamField:
        if item.startswith("_"):
            raise AttributeError(item)
        return ParamField(self, item)

    # comparisons (for where= clauses and value-domain predicates)
    def __eq__(self, other: Any) -> Predicate:  # type: ignore
        return _Eq(left=self, right=other)

    def __ne__(self, other: Any) -> Predicate:  # type: ignore
        return _Ne(left=self, right=other)

    def __gt__(self, other: Any) -> Predicate:
        return _Gt(left=self, right=other)

    def __ge__(self, other: Any) -> Predicate:
        return _Gte(left=self, right=other)

    def __lt__(self, other: Any) -> Predicate:
        return _Lt(left=self, right=other)

    def __le__(self, other: Any) -> Predicate:
        return _Lte(left=self, right=other)

    def __hash__(self) -> int:
        return id(self)

    # arithmetic builds shared expression nodes; param leaves are substituted
    # with concrete values at expansion time
    def __add__(self, other: Any) -> Expr:
        return _AddExpr(self, other)

    def __radd__(self, other: Any) -> Expr:
        return _AddExpr(other, self)

    def __sub__(self, other: Any) -> Expr:
        return _SubExpr(self, other)

    def __rsub__(self, other: Any) -> Expr:
        return _SubExpr(other, self)

    def __mul__(self, other: Any) -> Expr:
        return _MulExpr(self, other)

    def __rmul__(self, other: Any) -> Expr:
        return _MulExpr(other, self)

    def __floordiv__(self, other: Any) -> Expr:
        from analint.models.expr import _FloorDivExpr

        return _FloorDivExpr(self, other)

    def __rfloordiv__(self, other: Any) -> Expr:
        from analint.models.expr import _FloorDivExpr

        return _FloorDivExpr(other, self)

    def __repr__(self) -> str:
        return f"Param({self.name})"


class ParamField(Symbolic):
    """`src.coins` — a field of a not-yet-bound entity parameter."""

    def __init__(self, param: Param, field_name: str) -> None:
        self.param = param
        self.field_name = field_name

    def __eq__(self, other: Any) -> Predicate:  # type: ignore
        return _Eq(left=self, right=other)

    def __ne__(self, other: Any) -> Predicate:  # type: ignore
        return _Ne(left=self, right=other)

    def __gt__(self, other: Any) -> Predicate:
        return _Gt(left=self, right=other)

    def __ge__(self, other: Any) -> Predicate:
        return _Gte(left=self, right=other)

    def __lt__(self, other: Any) -> Predicate:
        return _Lt(left=self, right=other)

    def __le__(self, other: Any) -> Predicate:
        return _Lte(left=self, right=other)

    def __add__(self, other: Any) -> Expr:
        return _AddExpr(self, other)

    def __radd__(self, other: Any) -> Expr:
        return _AddExpr(other, self)

    def __sub__(self, other: Any) -> Expr:
        return _SubExpr(self, other)

    def __rsub__(self, other: Any) -> Expr:
        return _SubExpr(other, self)

    def __mul__(self, other: Any) -> Expr:
        return _MulExpr(self, other)

    def __rmul__(self, other: Any) -> Expr:
        return _MulExpr(other, self)

    def __floordiv__(self, other: Any) -> Expr:
        from analint.models.expr import _FloorDivExpr

        return _FloorDivExpr(self, other)

    def __rfloordiv__(self, other: Any) -> Expr:
        from analint.models.expr import _FloorDivExpr

        return _FloorDivExpr(other, self)

    def __hash__(self) -> int:
        return hash((id(self.param), self.field_name))

    def __repr__(self) -> str:
        return f"{self.param.name}.{self.field_name}"


def _resolve(operand: Any, binding: Binding) -> Any:
    """Substitute a binding into an operand; non-param operands pass through."""
    if isinstance(operand, _Old):
        return _Old(_resolve(operand.operand, binding))
    if isinstance(operand, BoolValue):
        return BoolValue(_subst_pred(operand.predicate, binding))
    if isinstance(operand, _If):
        condition = operand.condition
        return _If(
            _subst_pred(condition, binding)
            if isinstance(condition, Predicate)
            else _resolve(condition, binding),
            *(_resolve(arm, binding) for arm in operand.arms),
        )
    if isinstance(operand, _Lookup):
        return _Lookup(_resolve(operand.selector, binding), operand.entries)
    if isinstance(operand, Key):
        return Key(_resolve(operand.target, binding))
    if isinstance(operand, ParamField):
        bound = binding[operand.param.name]
        if isinstance(bound, InstanceRef):
            return getattr(bound, operand.field_name)
        if not isinstance(bound, type):
            raise TypeError(
                f"param '{operand.param.name}' is bound to {bound!r}, but "
                f"'{operand.param.name}.{operand.field_name}' needs an entity class "
                f"or InstanceRef"
            )
        descriptor = getattr(bound, operand.field_name, None)
        if not isinstance(descriptor, FieldDescriptor):
            raise TypeError(
                f"'{bound.__name__}' has no field '{operand.field_name}' "
                f"(required by param '{operand.param.name}')"
            )
        return descriptor
    if isinstance(operand, Param):
        return binding[operand.name]
    if isinstance(operand, _Count):
        return _Count(
            variable=operand.variable,
            predicate=_subst_pred(operand.predicate, binding),
        )
    if isinstance(operand, (_Sum, _Min, _Max)):
        return type(operand)(
            variable=operand.variable,
            operand=_resolve(operand.operand, binding),
        )
    if isinstance(operand, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        # substitute param leaves; the expression itself is resolved against
        # the state at evaluation time (rule_checker.resolve)
        return type(operand)(_resolve(operand.left, binding), _resolve(operand.right, binding))
    return operand


def _subst_pred(pred: Predicate, binding: Binding) -> Predicate:
    if isinstance(pred, _Enabled):
        return _Enabled(
            pred.action, {name: _resolve(v, binding) for name, v in pred.bindings.items()}
        )
    if isinstance(pred, (_And, _Or)):
        return type(pred)(exprs=[_subst_pred(e, binding) for e in pred.exprs])
    if isinstance(pred, _Not):
        return _Not(expr=_subst_pred(pred.expr, binding))
    if isinstance(pred, _Implies):
        return _Implies(
            left=_subst_pred(pred.left, binding), right=_subst_pred(pred.right, binding)
        )
    if isinstance(pred, (_ForAll, _Exists)):
        return type(pred)(variable=pred.variable, predicate=_subst_pred(pred.predicate, binding))
    if isinstance(pred, _Present):
        return _Present(target=_resolve(pred.target, binding))
    if isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        return type(pred)(left=_resolve(pred.left, binding), right=_resolve(pred.right, binding))
    if isinstance(pred, _In):
        return _In(
            operand=_resolve(pred.operand, binding),
            values=[_resolve(v, binding) for v in pred.values],
        )
    if isinstance(pred, (_IsNull, _IsNotNull)):
        return type(pred)(operand=_resolve(pred.operand, binding))
    return pred


def _subst_effect(effect: Effect, binding: Binding) -> Effect:
    if isinstance(effect, Set):
        return Set(field=_resolve(effect.field, binding), value=_resolve(effect.value, binding))
    if isinstance(effect, Subtract):
        return Subtract(
            field=_resolve(effect.field, binding), amount=_resolve(effect.amount, binding)
        )
    if isinstance(effect, Add):
        return Add(field=_resolve(effect.field, binding), amount=_resolve(effect.amount, binding))
    if isinstance(effect, Create):
        return Create(
            _resolve(effect.target, binding),
            **{name: _resolve(value, binding) for name, value in effect.fields.items()},
        )
    if isinstance(effect, Delete):
        return Delete(_resolve(effect.target, binding))
    return effect


def _subst_emit(emitted: Any, binding: Binding) -> Any:
    if isinstance(emitted, type):
        return emitted
    cls = type(emitted)
    return cls(**{f: _resolve(v, binding) for f, v in emitted.__dict__.items()})


def _label(value: Any) -> str:
    if isinstance(value, InstanceRef):
        return repr(value)
    if isinstance(value, type):
        return value.__name__
    return repr(value)


def _binding_key(action: Action, binding: Binding) -> tuple:
    return (id(action), tuple((p.name, binding[p.name]) for p in action.params))


def _bound_actions(action: Action) -> dict[tuple, Action]:
    memo = action._bound_memo
    if memo is None or memo[0]() is not action:
        # Pydantic copies private attributes too. A copy gets its own bindings,
        # even when it inherited the original's memo via model_copy/deepcopy.
        memo = (ref(action), {})
        action._bound_memo = memo
    return memo[1]


def _binding_owners(declarations: list[Action]) -> dict[int, Action]:
    """Resolve existing instances by identity, even when families share a name."""
    return {
        id(bound): family
        for family in declarations
        if family.params
        for bound in _bound_actions(family).values()
    }


def _where_holds(action: Action, binding: Binding) -> bool:
    if not action.where:
        return True

    from analint.validator.rule_checker import evaluate
    from analint.validator.structural import _check_pred_nodes, _collect_field_refs

    predicates = [_subst_pred(where, binding) for where in action.where]
    if any(_contains_present(predicate) for predicate in predicates):
        raise TypeError(
            f"action '{action.id or action.name}': Present(...) is state-dependent, as is Enabled(...) "
            f"and cannot be used in where=; put it in pre="
        )
    for predicate in predicates:
        findings = _check_pred_nodes(predicate, f"action:{action.id or action.name}")
        if findings:
            raise TypeError(findings[0].message)
        if _collect_field_refs(predicate):
            raise TypeError(
                f"action '{action.id or action.name}': field reads are state-dependent "
                f"and cannot be used in where=; put them in pre="
            )
    return all(evaluate(predicate, {}) for predicate in predicates)


def _contains_present(pred: Predicate) -> bool:
    if isinstance(pred, (_Present, _Enabled)):
        return True
    if isinstance(pred, (_And, _Or)):
        return any(_contains_present(expr) for expr in pred.exprs)
    if isinstance(pred, _Not):
        return _contains_present(pred.expr)
    if isinstance(pred, _Implies):
        return _contains_present(pred.left) or _contains_present(pred.right)
    if isinstance(pred, (_ForAll, _Exists)):
        return _contains_present(pred.predicate)
    if isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        return _operand_contains_present(pred.left) or _operand_contains_present(pred.right)
    if isinstance(pred, _In):
        return _operand_contains_present(pred.operand) or any(
            _operand_contains_present(value) for value in pred.values
        )
    if isinstance(pred, (_IsNull, _IsNotNull)):
        return _operand_contains_present(pred.operand)
    return False


def _operand_contains_present(operand: Any) -> bool:
    if isinstance(operand, BoolValue):
        return _contains_present(operand.predicate)
    if isinstance(operand, _If):
        condition = operand.condition
        return (isinstance(condition, Predicate) and _contains_present(condition)) or any(
            _operand_contains_present(arm) for arm in operand.arms
        )
    if isinstance(operand, _Lookup):
        return _operand_contains_present(operand.selector)
    if isinstance(operand, _Count):
        return _contains_present(operand.predicate)
    if isinstance(operand, (_Sum, _Min, _Max)):
        return _operand_contains_present(operand.operand)
    if isinstance(operand, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        return _operand_contains_present(operand.left) or _operand_contains_present(operand.right)
    return False


def bind_action(action: Action, binding: Binding) -> Action:
    """One concrete instance of a parameterized action for an explicit binding."""
    declared = {p.name: p for p in action.params}
    if set(binding) != set(declared):
        raise TypeError(
            f"bind() for '{action.id or action.name}' needs exactly "
            f"{sorted(declared)}, got {sorted(binding)}"
        )
    for name, value in binding.items():
        if value not in declared[name].domain:
            raise ValueError(
                f"'{_label(value)}' is not in the domain of param '{name}' "
                f"of action '{action.id or action.name}'"
            )
    if not _where_holds(action, binding):
        raise ValueError(
            f"binding {{{', '.join(f'{p.name}={_label(binding[p.name])}' for p in action.params)}}} "
            f"violates a where= clause of '{action.id or action.name}'"
        )

    key = _binding_key(action, binding)
    # Re-substitute every time: declarations and nested AST/list values are
    # editable. A fingerprint would need to track every such semantic input.
    # Build completely before refreshing an existing object, so errors cannot
    # leave a partially updated action in a scenario or a Spec.
    concrete = instantiate_action(action, binding)
    memo = _bound_actions(action)
    cached = memo.get(key)
    if cached is not None:
        # Preserve established binding IDs and family labels. Refresh the
        # derived semantics and metadata from the declaration.
        for name in (
            "pre",
            "explore_pre",
            "post",
            "ensures",
            "effect",
            "emits",
            "name",
            "description",
            "tags",
        ):
            setattr(cached, name, getattr(concrete, name))
        cached._bindings = concrete._bindings
        _refresh_bound_id(action, key, cached)
        return cached
    memo[key] = concrete
    return concrete


def instantiate_action(action: Action, binding: Binding) -> Action:
    from analint.models.action import Action

    concrete = Action(
        id=f"{action.id}({_suffix(_binding_key(action, binding))})" if action.id else "",
        name=action.name,
        description=action.description,
        family=action.id,
        pre=[_subst_pred(p, binding) for p in action.pre],
        explore_pre=[_subst_pred(p, binding) for p in action.explore_pre],
        post=[_subst_pred(p, binding) for p in action.post],
        ensures=[_subst_pred(p, binding) for p in action.ensures],
        effect=[_subst_effect(e, binding) for e in action.effect],
        emits=[_subst_emit(e, binding) for e in action.emits],
        tags=list(action.tags),
    )
    concrete._bindings = dict(binding)
    return concrete


def _suffix(key: tuple) -> str:
    return ", ".join(f"{name}={_label(value)}" for name, value in key[1])


def _refresh_bound_id(action: Action, key: tuple, bound: Action) -> None:
    # binding may run before the loader fills the base id from the variable
    # name (a Spec/Contract is built at import time) — derive it once named
    if not bound.id and action.id:
        bound.id = f"{action.id}({_suffix(key)})"
        bound.family = action.id


def refresh_bound_ids(action: Action) -> None:
    """Re-derive the ids of ``action``'s already-bound instances after the loader
    named it. Touches only existing bindings — no where-clause re-evaluation."""
    for key, bound in _bound_actions(action).items():
        _refresh_bound_id(action, key, bound)


def admitted_bindings(action: Action) -> Iterator[Binding]:
    names = [p.name for p in action.params]
    for combo in product(*(p.domain for p in action.params)):
        binding = dict(zip(names, combo, strict=True))
        if _where_holds(action, binding):
            yield binding


def expand_action(action: Action) -> list[Action]:
    """All concrete instances of a parameterized action (where-filtered)."""
    if not action.params:
        return [action]
    return [bind_action(action, binding) for binding in admitted_bindings(action)]
