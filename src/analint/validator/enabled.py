"""Lower Enabled to the predicate language shared by all verification engines."""

from __future__ import annotations

from dataclasses import fields, is_dataclass, replace
from typing import Any

from analint.models.action import Action
from analint.models.conditional import _If
from analint.models.effect import Add, Set, Subtract, effect_operand
from analint.models.enabled import _Enabled
from analint.models.entity import FieldDescriptor, FieldSpec, all_fields
from analint.models.event import Event
from analint.models.expr import Expr
from analint.models.param import admitted_bindings, instantiate_action
from analint.models.predicate import (
    And,
    Implies,
    In,
    IsNull,
    Not,
    Or,
    Predicate,
    _Eq,
    _Gt,
    _Gte,
    _Lt,
    _Lte,
)
from analint.models.quantifier import _Present
from analint.models.value import is_literal_operand
from analint.validator.model_memo import memoized


class EnabledError(ValueError):
    """An Enabled declaration cannot be lowered."""


def check_bindings(node: _Enabled) -> None:
    if not isinstance(node.action, Action):
        raise EnabledError("Enabled needs an Action")
    params = {param.name: param for param in node.action.params}
    for name, value in node.bindings.items():
        if name not in params:
            raise EnabledError(f"Enabled({node.action.id}): unknown parameter {name!r}")
        if is_literal_operand(value) and value not in params[name].domain:
            raise EnabledError(
                f"Enabled({node.action.id}): {value!r} is outside the domain of parameter {name!r}"
            )


@memoized
def lower_enabled(node: _Enabled) -> Predicate:
    return _lower(node, ())


def _lower(node: _Enabled, active: tuple[int, ...]) -> Predicate:
    check_bindings(node)
    action = node.action
    if id(action) in active:
        raise EnabledError(f"cyclic Enabled reference to action {action.id!r}")
    args = {name: _rewrite(value, {}, active) for name, value in node.bindings.items()}
    active = (*active, id(action))
    if not action.params:
        return _accepts(action, active)

    literals = {name: value for name, value in args.items() if is_literal_operand(value)}
    candidates = []
    for binding in admitted_bindings(action):
        if any(binding[name] != value for name, value in literals.items()):
            continue
        tests = [_Eq(value, binding[name]) for name, value in args.items() if name not in literals]
        candidates.append(And(*tests, _accepts(instantiate_action(action, binding), active)))
    return Or(*candidates)


def _rewrite(value: Any, writes: dict[tuple[type, str], Any], active: tuple[int, ...]) -> Any:
    """Substitute post-state fields once, leaving the replacement RHS in the pre-state."""
    if isinstance(value, FieldDescriptor):
        return writes.get((value.entity_cls, value.field_name), value)
    if isinstance(value, _Enabled):
        return _rewrite(_lower(value, active), writes, active)
    if isinstance(value, list):
        return [_rewrite(item, writes, active) for item in value]
    if isinstance(value, (Predicate, Expr)) and is_dataclass(value):
        return replace(
            value,
            **{f.name: _rewrite(getattr(value, f.name), writes, active) for f in fields(value)},
        )
    return value


def _checks(value: Any, spec: FieldSpec | None) -> list[Predicate]:
    if spec is None or not spec.has_constraints():
        return []
    constraints = []
    if spec.values is not None:
        constraints.append(In(value, [item for item in spec.values if item is not None]))
    for compare, bound in ((_Gte, spec.ge), (_Gt, spec.gt), (_Lte, spec.le), (_Lt, spec.lt)):
        if bound is not None:
            constraints.append(compare(value, bound))
    return [Or(IsNull(value), And(*constraints))]


def _clamp(value: Any, spec: FieldSpec | None) -> Any:
    if spec is None or not spec.saturate:
        return value
    if spec.saturate in (True, "low") and spec.ge is not None:
        value = _If(_Lt(value, spec.ge), spec.ge, value)
    if spec.saturate in (True, "high") and spec.le is not None:
        value = _If(_Gt(value, spec.le), spec.le, value)
    return value


def _accepts(action: Action, active: tuple[int, ...]) -> Predicate:
    from analint.validator.kernel import pre_presence_requirements
    from analint.validator.structural import _collect_field_refs

    targets = {}
    for effect in action.effect:
        if not isinstance(effect, (Set, Add, Subtract)) or not isinstance(
            effect.field, FieldDescriptor
        ):
            raise EnabledError(f"Enabled({action.id}): scoped effect targets are unsupported")
        field = effect.field
        targets[field.entity_cls, field.field_name] = _rewrite(effect_operand(effect), {}, active)

    guards = []
    for pred, prereqs in pre_presence_requirements(action):
        # The kernel checks that singleton inputs exist before inspecting the
        # guard, including reads an ordinary boolean short-circuit could skip.
        inputs = {
            ref.entity_cls: ref
            for ref in _collect_field_refs(pred, {})
            if isinstance(ref, FieldDescriptor)
        }
        guards.extend(Or(_Present(cls), _defined(ref)) for cls, ref in inputs.items())
        guards.extend(_Present(ref) for ref, _ in prereqs)
        guards.append(_rewrite(pred, {}, active))

    effects = [Implies(_Present(cls), _defined(raw)) for (cls, _), raw in targets.items()]
    writes = {}
    checks = []
    lc_checks = []
    for cls in dict.fromkeys(cls for cls, _ in targets):
        present = _Present(cls)
        for name, desc in all_fields(cls).items():
            lc = desc.lifecycle
            if lc is not None and lc._entity_cls is cls and lc.terminal:
                guards.append(Implies(present, Not(In(desc, lc.terminal))))
            if (cls, name) not in targets:
                continue
            raw = targets[cls, name]
            value = _clamp(raw, desc.spec)
            if value is not raw:
                value = _If(IsNull(raw), raw, value)
            checks.extend(Implies(present, check) for check in _checks(value, desc.spec))
            writes[cls, name] = _If(present, value, desc)
            if lc is not None and lc._entity_cls is cls:
                lc_checks.append(
                    Implies(
                        present,
                        Or(
                            _Eq(desc, value),
                            *(
                                And(_Eq(desc, before), In(value, list(after)))
                                for before, after in lc.transitions.items()
                            ),
                        ),
                    )
                )
    post = [_rewrite(pred, writes, active) for pred in action.post]
    payload = []
    for emission in action.emits:
        if isinstance(emission, type):
            continue
        cls = type(emission)
        if cls.__init__ is not Event.__init__ or cls.__new__ is not object.__new__:
            raise EnabledError(f"Enabled({action.id}): custom event construction is unsupported")
        values = [
            (_rewrite(emission.__dict__.get(name), writes, active), desc.spec)
            for name, desc in all_fields(cls).items()
        ]
        payload.extend(_defined(value) for value, _ in values)
        for value, spec in values:
            payload.extend(_checks(value, spec))
    return And(*guards, *effects, *checks, *lc_checks, *post, *payload)


def _defined(value: Any) -> Predicate:
    # Empty membership forces a value read and preserves evaluation errors.
    return Not(In(value, []))
