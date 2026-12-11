"""Export an analint model (or one property's slice) to TLA+ for TLC (research/36 R6).

The generated module is the analint transition system, not a paraphrase of it:

- one variable per context key (singleton entity or Scope slot); a slot is a
  record with ``present__`` and holds canonical values while absent, exactly as
  analint's state key ignores absent fields;
- ``Init`` lists analint's root states literally;
- one action per concrete (Param-expanded) action: ``pre`` guards, presence
  guards, the terminal lock, then simultaneous effects computed from the
  pre-state; saturating ``Field`` bounds clamp;
- a transition analint would report as a *defect* (a hard ``Field`` bound, an
  undeclared lifecycle edge, a false ``post`` or invalid emitted payload) is not a transition here either,
  and ``NoDefect_<action>`` invariants report it;
- invariants are pure checks, never ``CONSTRAINT``s: exploration continues
  through invariant violations;
- the property under check is the ``Target`` invariant. Action change rules
  are assessed by analint separately.

What TLA+ cannot mirror is refused (``ExportError``) rather than approximated:
reading a Scope slot that may be absent where analint would raise an evaluation
error, ``Min``/``Max`` (an error on an empty scope), event-payload guards, and
values other than bools, ints, strings, enums, references and ``None``. Custom
event constructors and strings colliding with the null sentinel are refused.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import _MISSING, FieldDescriptor, all_fields
from analint.models.event import Event
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.predicate import (
    And,
    Predicate,
    _And,
    _BinaryComparison,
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
    bind_operand,
    bind_predicate,
)
from analint.models.root import Spec
from analint.models.scope import InstanceField, InstanceRef, context_key_label
from analint.validator.enabled import lower_enabled
from analint.validator.exploration_limits import check_roots
from analint.validator.structural import (
    _asserted_present,
    _collect_field_refs,
    _implied_pre_present,
    _unguarded_scoped_reads,
    check_enabled_references,
    check_entity_hooks,
)

PRESENT = "present__"
NULL = '"__null__"'


class ExportError(Exception):
    """The model uses something TLA+ cannot mirror exactly."""


@dataclass
class Target:
    """The property TLC checks as ``Target``.

    ``kind``: ``holds`` (an invariant: where applicable, it holds), ``never``
    (the predicate never holds — Unreachable), ``always`` (AlwaysHolds),
    ``applicable`` (the invariant's referenced slots are never all present —
    its violation shows the invariant is evaluable somewhere),
    ``reach_witness`` (no reachable state cleanly satisfies the Reachable
    predicate — its violation is a witness), ``reach_error`` (the Reachable
    predicate never hits an absent-slot error — its violation is an evaluation
    error)."""

    kind: str
    predicate: Any


@dataclass
class TlaExport:
    module_name: str
    module: str
    config: str
    actions: dict[str, str] = field(default_factory=dict)  # TLA name → action id
    error_possible: bool = False


# ── values and names ─────────────────────────────────────────────────────────


def _literal(value: Any) -> str:
    if value is None:
        return NULL
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    # Scalar Enum subclasses compare as their underlying str/int in Python.
    # Keep that equality in TLC; only plain Enum members have symbolic identity.
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, str):
        if value == "__null__":
            raise ExportError("string '__null__' collides with the TLA null sentinel")
        return json.dumps(value)
    if isinstance(value, Enum):
        if isinstance(value, float):
            raise ExportError(f"value {value!r} has no TLA+ form")
        return json.dumps(f"{type(value).__name__}.{value.name}")
    if isinstance(value, InstanceRef):
        return json.dumps(f"ref:{context_key_label(value)}")
    if isinstance(value, type):
        return json.dumps(f"cls:{value.__name__}")
    raise ExportError(f"value {value!r} has no TLA+ form")


def _ident(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", text)


def _field(name: str) -> str:
    return f"f_{name}"


class _Model:
    """Layout, names and the presence facts the renderer needs."""

    def __init__(self, spec: Spec, roots: list[dict]) -> None:
        self.spec = spec
        self.roots = roots
        self.keys = sorted(roots[0], key=context_key_label)
        if any(sorted(ctx, key=context_key_label) != self.keys for ctx in roots):
            raise ExportError("roots with different context keys")
        self.var: dict[Any, str] = {}
        for key in self.keys:
            name = "v_" + _ident(context_key_label(key))
            while name in self.var.values():
                name += "_"
            self.var[key] = name
        self.fields = {
            key: sorted(all_fields(key.entity_cls if isinstance(key, InstanceRef) else key))
            for key in self.keys
        }
        # a slot may be absent if some root lacks it or some action creates/deletes it
        self.may_be_absent = {
            key
            for key in self.keys
            if isinstance(key, InstanceRef)
            and any(not ctx[key].__dict__.get("_analint_present", True) for ctx in roots)
        }
        for action in spec.actions:
            for effect in action.effect:
                if isinstance(effect, (Create, Delete)):
                    self.may_be_absent.add(effect.target)

    def record(self, key: Any, inst: Any) -> str:
        values = inst.__dict__
        parts = []
        if isinstance(key, InstanceRef):
            present = values.get("_analint_present", True)
            parts.append(f"{PRESENT} |-> {_literal(present)}")
            if not present:
                return self.absent(key)
        parts += [f"{_field(f)} |-> {_literal(values.get(f))}" for f in self.fields[key]]
        return "[" + ", ".join(parts) + "]"

    def absent(self, key: Any) -> str:
        parts = [f"{PRESENT} |-> FALSE"] + [f"{_field(f)} |-> {NULL}" for f in self.fields[key]]
        return "[" + ", ".join(parts) + "]"


def _require_enum_field(model: _Model, key: Any, name: str, enum: type) -> None:
    """TLC erases scalar-Enum identity: refuse fields that might hold lookalikes."""

    def require(value: Any) -> None:
        if type(value) is not enum:
            raise ExportError(
                "Lookup selector needs enum-valued roots and literal enum writes for TLC"
            )

    for root in model.roots:
        inst = root[key]
        if inst.__dict__.get("_analint_present", True):
            require(inst.__dict__.get(name))
    cls = key.entity_cls if isinstance(key, InstanceRef) else key
    for action in model.spec.actions:
        for effect in action.effect:
            if (
                isinstance(effect, (Set, Add, Subtract))
                and _target_key(effect) == key
                and effect.field.field_name == name
            ):
                if not isinstance(effect, Set):
                    raise ExportError("Lookup selector cannot have arithmetic writes in TLC")
                require(effect.value)
            elif isinstance(effect, Create) and effect.target == key:
                require(effect.fields.get(name, all_fields(cls)[name].default))


def _require_integer_operand(model: _Model, operand: Any, seen: set) -> None:
    """Only export division where TLC's integer arithmetic matches Python.

    Native bool/float arithmetic is valid, but TLC cannot mix those domains.
    Annotations alone do not constrain state values, so inspect roots and writes.
    """
    if isinstance(operand, int) and not isinstance(operand, bool):
        return
    if isinstance(operand, _If):
        for arm in operand.arms:
            _require_integer_operand(model, arm, seen)
        return
    if isinstance(operand, Key) and isinstance(operand.target, InstanceRef):
        return _require_integer_operand(model, operand.target.key, seen)
    if isinstance(operand, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        _require_integer_operand(model, operand.left, seen)
        _require_integer_operand(model, operand.right, seen)
        return
    if isinstance(operand, (FieldDescriptor, InstanceField)):
        key = operand.instance if isinstance(operand, InstanceField) else operand.entity_cls
        name = operand.field_name
        if (key, name) in seen:
            return
        seen.add((key, name))
        for root in model.roots:
            inst = root[key]
            if inst.__dict__.get("_analint_present", True):
                _require_integer_operand(model, inst.__dict__.get(name), seen)
        cls = key.entity_cls if isinstance(key, InstanceRef) else key
        for action in model.spec.actions:
            for effect in action.effect:
                if (
                    isinstance(effect, (Set, Add, Subtract))
                    and _target_key(effect) == key
                    and effect.field.field_name == name
                ):
                    value = effect.value if isinstance(effect, Set) else effect.amount
                    _require_integer_operand(model, value, seen)
                elif isinstance(effect, Create) and effect.target == key:
                    _require_integer_operand(
                        model, effect.fields.get(name, all_fields(cls)[name].default), seen
                    )
        return
    if isinstance(operand, _Count):
        return
    if isinstance(operand, _Sum):
        for ref in operand.variable.scope:
            _require_integer_operand(
                model, bind_operand(operand.operand, operand.variable, ref), seen
            )
        return
    raise ExportError("floor division needs provably integer operands for TLC")


def _require_boolean_constraints(spec: Any) -> None:
    if spec is not None and (
        any(getattr(spec, bound) is not None for bound in ("ge", "gt", "le", "lt"))
        or (spec.values is not None and any(type(v) is not bool for v in spec.values))
    ):
        raise ExportError("BoolValue requires boolean field constraints for TLC")


def _require_boolean_operand(model: _Model, operand: Any, seen: set) -> None:
    """Prove a boolean domain, including roots and all writes, not annotations."""
    if isinstance(operand, (bool, BoolValue)):
        return
    if isinstance(operand, _If):
        for arm in operand.arms:
            _require_boolean_operand(model, arm, seen)
        return
    if isinstance(operand, (FieldDescriptor, InstanceField)):
        key = operand.instance if isinstance(operand, InstanceField) else operand.entity_cls
        name = operand.field_name
        if (key, name) in seen:
            return
        seen.add((key, name))
        cls = key.entity_cls if isinstance(key, InstanceRef) else key
        field = all_fields(cls)[name]
        _require_boolean_constraints(field.spec)
        for root in model.roots:
            if key not in root:
                raise ExportError("BoolValue reads a field outside the TLC state")
            inst = root[key]
            if inst.__dict__.get("_analint_present", True):
                _require_boolean_operand(model, inst.__dict__.get(name), seen)
        for action in model.spec.actions:
            for effect in action.effect:
                if (
                    isinstance(effect, (Set, Add, Subtract))
                    and _target_key(effect) == key
                    and effect.field.field_name == name
                ):
                    if not isinstance(effect, Set):
                        raise ExportError("BoolValue cannot mix with numeric writes for TLC")
                    _require_boolean_operand(model, effect.value, seen)
                elif isinstance(effect, Create) and effect.target == key:
                    _require_boolean_operand(model, effect.fields.get(name, field.default), seen)
        return
    raise ExportError("BoolValue needs provably boolean operands for TLC")


def _has_boolean_value(model: _Model, operand: Any, seen: set | None = None) -> bool:
    """Track new boolean values through copies when choosing numeric export."""
    if isinstance(operand, BoolValue):
        return True
    if isinstance(operand, _If):
        from analint.validator.structural import _operand_types

        return any(
            bool in (_operand_types(arm) or ()) or _has_boolean_value(model, arm, seen)
            for arm in operand.arms
        )
    if isinstance(operand, (FieldDescriptor, InstanceField)):
        key = operand.instance if isinstance(operand, InstanceField) else operand.entity_cls
        name = operand.field_name
        seen = set() if seen is None else seen
        if (key, name) in seen:
            return False
        seen.add((key, name))
        for action in model.spec.actions:
            for effect in action.effect:
                if (
                    isinstance(effect, (Set, Add, Subtract))
                    and _target_key(effect) == key
                    and effect.field.field_name == name
                ):
                    value = effect.value if isinstance(effect, Set) else effect.amount
                    if _has_boolean_value(model, value, seen):
                        return True
                elif isinstance(effect, Create) and effect.target == key and name in effect.fields:
                    if _has_boolean_value(model, effect.fields[name], seen):
                        return True
    return False


# ── expressions ──────────────────────────────────────────────────────────────


class _Renderer:
    """Renders predicates/operands over records named in ``rec`` (key → TLA
    expression of that key's record in the evaluated state)."""

    def __init__(self, model: _Model, rec: dict[Any, str], safe: set) -> None:
        self.model = model
        self.rec = rec
        self.safe = safe  # slots known present here (reading them cannot fail)

    def operand(self, op: Any) -> str:
        return self._require_safe(*self.eval_operand(op))

    @staticmethod
    def _require_safe(safe: str, value: str) -> str:
        if safe != "TRUE":
            raise ExportError(
                "reads a slot that may be absent (analint raises an evaluation error there); "
                "guard it with Present first"
            )
        return value

    def present(self, ref: InstanceRef) -> str:
        if ref not in self.rec:
            raise ExportError(f"reads {context_key_label(ref)}, which is not in the state")
        return f"{self.rec[ref]}.{PRESENT}"

    def bound(self, ref: InstanceRef) -> _Renderer:
        """Inside a quantifier body the bound slot is present by construction."""
        return _Renderer(self.model, self.rec, self.safe | {ref})

    def pred(self, pred: Any) -> str:
        return self._require_safe(*self.eval_pred(pred))

    def eval_operand(self, op: Any) -> tuple[str, str]:
        """Return ``(safe_tla, value_tla)`` where ``safe_tla`` guards absent-slot reads."""
        if isinstance(op, BoolValue):
            return self.eval_pred(op.predicate)
        if isinstance(op, _If):
            condition = op.condition
            if isinstance(condition, (bool, Predicate)):
                cs, cv = self.eval_pred(condition)
            else:
                _require_boolean_operand(self.model, condition, set())
                cs, cv = self.eval_operand(condition)
            ts, tv = _Renderer(self.model, self.rec, self.safe | _asserted(condition)).eval_operand(
                op.then_value
            )
            es, ev = _Renderer(
                self.model, self.rec, self.safe | _asserted(condition, truth=False)
            ).eval_operand(op.else_value)
            branch_safe = (
                "TRUE" if ts == "TRUE" and es == "TRUE" else f"(IF {cv} THEN {ts} ELSE {es})"
            )
            return _tla_and([cs, branch_safe]), f"(IF {cv} THEN {tv} ELSE {ev})"
        if isinstance(op, _Lookup):
            enum = type(op.entries[0][0])
            if isinstance(op.selector, (FieldDescriptor, InstanceField)):
                field = op.selector
                key = field.instance if isinstance(field, InstanceField) else field.entity_cls
                _require_enum_field(self.model, key, field.field_name, enum)
            elif type(op.selector) is not enum:
                raise ExportError("Lookup selector is not provably in its enum domain")
            ss, selector = self.eval_operand(op.selector)
            arms = " [] ".join(
                f"{selector} = {_literal(key)} -> {_literal(value)}" for key, value in op.entries
            )
            return ss, f"(CASE {arms})"
        if isinstance(op, Key):
            if not isinstance(op.target, InstanceRef):
                raise ExportError(f"unbound Key target {op.target!r}")
            return "TRUE", _literal(op.target.key)
        if isinstance(op, FieldDescriptor):
            key = op.entity_cls
            if key not in self.rec:
                raise ExportError(f"reads {context_key_label(key)}, which is not in the state")
            return "TRUE", f"{self.rec[key]}.{_field(op.field_name)}"
        if isinstance(op, InstanceField):
            key = op.instance
            if key not in self.rec:
                raise ExportError(f"reads {context_key_label(key)}, which is not in the state")
            safe = (
                self.present(key)
                if isinstance(key, InstanceRef)
                and key in self.model.may_be_absent
                and key not in self.safe
                else "TRUE"
            )
            return safe, f"{self.rec[key]}.{_field(op.field_name)}"
        if isinstance(op, _FloorDivExpr):
            if type(op.right) is not int or op.right == 0:
                raise ExportError(
                    "floor division requires a nonzero constant integer divisor for TLC"
                )
            _require_integer_operand(self.model, op.left, set())
            ls, left = self.eval_operand(op.left)
            divisor = op.right
            if divisor < 0:
                left, divisor = f"(-({left}))", -divisor
            return ls, f"({left} \\div {divisor})"
        if isinstance(op, (_AddExpr, _SubExpr, _MulExpr)):
            if any(_has_boolean_value(self.model, child) for child in (op.left, op.right)):
                raise ExportError("BoolValue arithmetic is not exported to TLC")
            sign = {_AddExpr: "+", _SubExpr: "-", _MulExpr: "*"}[type(op)]
            ls, lv = self.eval_operand(op.left)
            rs, rv = self.eval_operand(op.right)
            return _tla_and([ls, rs]), f"({lv} {sign} {rv})"
        if isinstance(op, _Count):
            safe_terms, val_terms = [], []
            for ref in op.variable.scope:
                s, v = self.bound(ref).eval_pred(bind_predicate(op.predicate, op.variable, ref))
                safe_terms.append(_tla_implies(self.present(ref), s))
                val_terms.append(f"(IF {self.present(ref)} /\\ {v} THEN 1 ELSE 0)")
            return _tla_and(safe_terms), "(" + " + ".join(val_terms or ["0"]) + ")"
        if isinstance(op, _Sum):
            if any(
                _has_boolean_value(self.model, bind_operand(op.operand, op.variable, ref))
                for ref in op.variable.scope
            ):
                raise ExportError("BoolValue arithmetic is not exported to TLC")
            safe_terms, val_terms = [], []
            for ref in op.variable.scope:
                s, v = self.bound(ref).eval_operand(bind_operand(op.operand, op.variable, ref))
                safe_terms.append(_tla_implies(self.present(ref), s))
                val_terms.append(f"(IF {self.present(ref)} THEN {v} ELSE 0)")
            return _tla_and(safe_terms), "(" + " + ".join(val_terms or ["0"]) + ")"
        if isinstance(op, (_Min, _Max)):
            raise ExportError("Min/Max (an evaluation error on an empty scope) is not exported")
        if isinstance(op, (BoundField, Bound)):
            raise ExportError(f"unbound quantifier variable {op!r}")
        return "TRUE", _literal(op)

    def eval_pred(self, pred: Any) -> tuple[str, str]:
        """Return ``(safe_tla, truth_tla)`` tracking short-circuited slot safety."""
        if isinstance(pred, _Enabled):
            return self.eval_pred(lower_enabled(pred))
        if isinstance(pred, _And):
            items: list[tuple[str, str]] = []
            safe = set(self.safe)
            for e in pred.exprs:
                items.append(_Renderer(self.model, self.rec, set(safe)).eval_pred(e))
                safe |= _asserted_present(e)
            s_all, v_all = "TRUE", "TRUE"
            for s_i, v_i in reversed(items):
                s_all = _tla_and([s_i, _tla_implies(v_i, s_all)])
                v_all = v_i if v_all == "TRUE" else f"({v_i} /\\ {v_all})"
            return s_all, v_all
        if isinstance(pred, _Or):
            items = []
            safe = set(self.safe)
            for e in pred.exprs:
                items.append(_Renderer(self.model, self.rec, set(safe)).eval_pred(e))
                safe |= _asserted(e, truth=False)
            s_all, v_all = "TRUE", "FALSE"
            for s_i, v_i in reversed(items):
                s_all = _tla_and([s_i, _tla_implies(f"~({v_i})", s_all)])
                v_all = v_i if v_all == "FALSE" else f"({v_i} \\/ {v_all})"
            return s_all, v_all
        if isinstance(pred, _Not):
            s, v = self.eval_pred(pred.expr)
            return s, f"~({v})"
        if isinstance(pred, _Implies):
            ls, lv = self.eval_pred(pred.left)
            rs, rv = _Renderer(
                self.model, self.rec, self.safe | _asserted_present(pred.left)
            ).eval_pred(pred.right)
            return _tla_and([ls, _tla_implies(lv, rs)]), f"({lv} => {rv})"
        if isinstance(pred, _ForAll):
            safe_terms, val_terms = [], []
            for ref in pred.variable.scope:
                s, v = self.bound(ref).eval_pred(bind_predicate(pred.predicate, pred.variable, ref))
                safe_terms.append(_tla_implies(self.present(ref), s))
                val_terms.append(f"({self.present(ref)} => {v})")
            return _tla_and(safe_terms), "(" + " /\\ ".join(val_terms or ["TRUE"]) + ")"
        if isinstance(pred, _Exists):
            safe_terms, val_terms = [], []
            for ref in pred.variable.scope:
                s, v = self.bound(ref).eval_pred(bind_predicate(pred.predicate, pred.variable, ref))
                safe_terms.append(_tla_implies(self.present(ref), s))
                val_terms.append(f"({self.present(ref)} /\\ {v})")
            return _tla_and(safe_terms), "(" + " \\/ ".join(val_terms or ["FALSE"]) + ")"
        if isinstance(pred, _Present):
            if isinstance(pred.target, type):
                return "TRUE", "TRUE" if pred.target in self.rec else "FALSE"
            if not isinstance(pred.target, InstanceRef):
                raise ExportError(f"Present over {pred.target!r}")
            return "TRUE", self.present(pred.target)
        if isinstance(pred, _BinaryComparison):
            if any(_has_boolean_value(self.model, child) for child in (pred.left, pred.right)):
                if not isinstance(pred, (_Eq, _Ne)):
                    raise ExportError("BoolValue ordered comparisons are not exported to TLC")
                _require_boolean_operand(self.model, pred.left, set())
                _require_boolean_operand(self.model, pred.right, set())
            op = {_Eq: "=", _Ne: "#", _Gt: ">", _Gte: ">=", _Lt: "<", _Lte: "<="}.get(type(pred))
            if op is None:
                raise ExportError(f"comparison {type(pred).__name__}")
            ls, lv = self.eval_operand(pred.left)
            rs, rv = self.eval_operand(pred.right)
            return _tla_and([ls, rs]), f"({lv} {op} {rv})"
        if isinstance(pred, _In):
            operands = [pred.operand, *pred.values]
            if any(_has_boolean_value(self.model, child) for child in operands):
                for child in operands:
                    _require_boolean_operand(self.model, child, set())
            os, ov = self.eval_operand(pred.operand)
            pairs = [self.eval_operand(v) for v in pred.values]
            values = ", ".join(v for _, v in pairs)
            return _tla_and([os, *(s for s, _ in pairs)]), f"({ov} \\in {{{values}}})"
        if isinstance(pred, (_IsNull, _IsNotNull)):
            os, ov = self.eval_operand(pred.operand)
            op = "=" if isinstance(pred, _IsNull) else "#"
            # TLC rejects equality across scalar types. ToString preserves
            # the distinction from the reserved null sentinel.
            return os, f"(ToString({ov}) {op} ToString({NULL}))"
        if isinstance(pred, bool):
            return "TRUE", "TRUE" if pred else "FALSE"
        raise ExportError(f"predicate node {type(pred).__name__} is not exported")


def _tla_and(parts: list[str]) -> str:
    kept = [p for p in parts if p != "TRUE"]
    if not kept:
        return "TRUE"
    return kept[0] if len(kept) == 1 else "(" + " /\\ ".join(kept) + ")"


def _tla_implies(cond: str, body: str) -> str:
    if body == "TRUE":
        return "TRUE"
    if cond == "TRUE":
        return body
    return f"({cond} => {body})"


def _asserted(pred: Any, truth: bool = True) -> set:
    """Slots that the predicate's outcome proves present."""
    if isinstance(pred, _Not):
        return _asserted(pred.expr, not truth)
    if truth and isinstance(pred, _Present) and isinstance(pred.target, InstanceRef):
        return {pred.target}
    if (truth and isinstance(pred, _And)) or (not truth and isinstance(pred, _Or)):
        return set().union(*(_asserted(e, truth) for e in pred.exprs))
    return set()


def _outside_refs(pred: Any) -> list[Any]:
    """Field references outside quantifiers/aggregates — those an invariant
    needs present to be applicable (``state_checks.invariant_is_applicable``)."""
    out: list[Any] = []

    def operand(op: Any) -> None:
        if isinstance(op, BoolValue):
            walk(op.predicate)
        elif isinstance(op, _If):
            if isinstance(op.condition, Predicate):
                walk(op.condition)
            else:
                operand(op.condition)
        elif isinstance(op, (FieldDescriptor, InstanceField)):
            out.append(op)
        elif isinstance(op, _Lookup):
            operand(op.selector)
        elif isinstance(op, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
            operand(op.left)
            operand(op.right)

    def walk(p: Any) -> None:
        if isinstance(p, (_And, _Or)):
            for e in p.exprs:
                walk(e)
        elif isinstance(p, _Not):
            walk(p.expr)
        elif isinstance(p, _Implies):
            walk(p.left)
            walk(p.right)
        elif isinstance(p, _BinaryComparison):
            operand(p.left)
            operand(p.right)
        elif isinstance(p, _In):
            operand(p.operand)
            for v in p.values:
                operand(v)
        elif isinstance(p, (_IsNull, _IsNotNull)):
            operand(p.operand)

    walk(pred)
    return out


def _guarded(model: _Model, rec: dict[Any, str], pred: Any) -> str:
    """``applicable => pred``: what analint checks for an invariant. Under the
    implication the referenced slots are present, so reading them is safe."""
    safe = {r.instance for r in _outside_refs(pred) if isinstance(r, InstanceField)}
    return f"({_applicable(model, rec, pred)} => {_Renderer(model, rec, safe).pred(pred)})"


def _applicable(model: _Model, rec: dict[Any, str], pred: Any) -> str:
    terms = []
    for ref in _outside_refs(pred):
        key = ref.instance if isinstance(ref, InstanceField) else ref.entity_cls
        if key not in rec:
            return "FALSE"
        if isinstance(key, InstanceRef):
            terms.append(f"{rec[key]}.{PRESENT}")
    return "(" + " /\\ ".join(dict.fromkeys(terms)) + ")" if terms else "TRUE"


# ── actions ──────────────────────────────────────────────────────────────────


def _clamp(expr: str, spec: Any) -> str:
    if (spec.saturate is True or spec.saturate == "low") and spec.ge is not None:
        expr = f"(IF {expr} < {_literal(spec.ge)} THEN {_literal(spec.ge)} ELSE {expr})"
    if (spec.saturate is True or spec.saturate == "high") and spec.le is not None:
        expr = f"(IF {expr} > {_literal(spec.le)} THEN {_literal(spec.le)} ELSE {expr})"
    return expr


def _bounds(expr: str, spec: Any, *, nullable: bool = False) -> list[str]:
    if spec is None or not spec.has_constraints():
        return []
    out = []
    if spec.values is not None:
        # Payload nulls are accepted separately. Removing them here also avoids
        # TLC trying to sort/compare a mixed string-sentinel/integer value set.
        values = (v for v in spec.values if not nullable or v is not None)
        out.append(f"({expr} \\in {{{', '.join(_literal(v) for v in values)}}})")
    for attr, op in (("ge", ">="), ("gt", ">"), ("le", "<="), ("lt", "<")):
        bound = getattr(spec, attr, None)
        if bound is not None:
            out.append(f"({expr} {op} {_literal(bound)})")
    return out


def _target_key(effect: Any) -> Any:
    f = effect.field
    return f.instance if isinstance(f, InstanceField) else f.entity_cls


def _action_defs(model: _Model, action: Action, name: str) -> tuple[list[str], str]:
    """(definitions, defect invariant name) for one action."""
    spec = model.spec
    pre_rec = dict(model.var)
    if any(_foreign(pred, model) for pred in action.pre):
        raise ExportError(f"'{action.id}' reads an event payload (not part of the state)")

    # pre guards: positive Present(...) in pre and Set/Add/Subtract/Delete targets
    # guard reads of those slots across the entire pre list
    safe = _implied_pre_present(action)
    pre_render = _Renderer(model, pre_rec, safe)
    guards: list[str] = []
    guarded_slots: set[InstanceRef] = set()
    for pred in action.pre:
        needed = {ref.instance for ref in _unguarded_scoped_reads(pred) if ref.instance in safe}
        for slot in sorted(needed, key=context_key_label):
            if slot not in guarded_slots:
                guards.append(pre_render.present(slot))
                guarded_slots.add(slot)
        guards.append(pre_render.pred(pred))
        if isinstance(pred, _Present) and isinstance(pred.target, InstanceRef):
            guarded_slots.add(pred.target)

    touched: dict[Any, dict[str, str]] = {}
    created: dict[Any, Any] = {}
    deleted: set = set()
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)):
            touched.setdefault(_target_key(effect), {})
        elif isinstance(effect, Create):
            created[effect.target] = effect
        elif isinstance(effect, Delete):
            deleted.add(effect.target)
        else:
            raise ExportError(f"effect node {type(effect).__name__} is not exported")
    # presence guards (the kernel rejects before any effect)
    for key in touched:
        if isinstance(key, InstanceRef) and key not in guarded_slots:
            guards.append(f"{model.var[key]}.{PRESENT}")
    for key in created:
        guards.append(f"~{model.var[key]}.{PRESENT}")
    for key in deleted:
        if key not in guarded_slots:
            guards.append(f"{model.var[key]}.{PRESENT}")
    # terminal lock: a touched or deleted entity in a terminal state is frozen
    rhs_safe = safe
    for key in [*touched, *deleted]:
        cls = key.entity_cls if isinstance(key, InstanceRef) else key
        for lc in spec.lifecycles:
            if lc.terminal and lc.entity_cls is cls:
                terminal = ", ".join(_literal(t) for t in lc.terminal)
                guards.append(f"~({model.var[key]}.{_field(lc.field_name)} \\in {{{terminal}}})")

    # simultaneous effects: every right-hand side over the pre-state
    render = _Renderer(model, pre_rec, rhs_safe)
    for effect in action.effect:
        if isinstance(effect, Set):
            if _has_boolean_value(model, effect.value):
                _require_boolean_operand(model, effect.field, set())
            touched[_target_key(effect)][effect.field.field_name] = render.operand(effect.value)
        elif isinstance(effect, (Add, Subtract)):
            if any(_has_boolean_value(model, child) for child in (effect.field, effect.amount)):
                raise ExportError("BoolValue arithmetic is not exported to TLC")
            current = render.operand(effect.field)
            sign = "+" if isinstance(effect, Add) else "-"
            touched[_target_key(effect)][effect.field.field_name] = (
                f"({current} {sign} {render.operand(effect.amount)})"
            )

    defs: list[str] = []
    post_rec = dict(model.var)
    ok: list[str] = []
    new_values: dict[Any, dict[str, str]] = {}
    for key, updates in touched.items():
        cls = key.entity_cls if isinstance(key, InstanceRef) else key
        descs = all_fields(cls)
        fields_new: dict[str, str] = {}
        for fname, expr in updates.items():
            fspec = descs[fname].spec
            if fspec is not None and fspec.saturate:
                expr = _clamp(expr, fspec)
            ok += _bounds(expr, fspec)
            fields_new[fname] = expr
        new_values[key] = fields_new
        rec_name = f"{name}_post_{model.var[key]}"
        excepts = ", ".join(f"!.{_field(f)} = {e}" for f, e in fields_new.items())
        defs.append(f"{rec_name} == [{model.var[key]} EXCEPT {excepts}]")
        post_rec[key] = rec_name
    for key, effect in created.items():
        descs = all_fields(key.entity_cls)
        parts = [f"{PRESENT} |-> TRUE"]
        for fname in model.fields[key]:
            if fname in effect.fields:
                if _has_boolean_value(model, effect.fields[fname]):
                    _require_boolean_operand(model, getattr(key, fname), set())
                expr = render.operand(effect.fields[fname])
            elif descs[fname].default is not _MISSING:
                expr = _literal(descs[fname].default)
            else:
                raise ExportError(f"Create({context_key_label(key)}) leaves '{fname}' unset")
            fspec = descs[fname].spec
            if fspec is not None and fspec.saturate:
                expr = _clamp(expr, fspec)
            ok += _bounds(expr, fspec)
            parts.append(f"{_field(fname)} |-> {expr}")
        rec_name = f"{name}_post_{model.var[key]}"
        defs.append(f"{rec_name} == [{', '.join(parts)}]")
        post_rec[key] = rec_name
    for key in deleted:
        rec_name = f"{name}_post_{model.var[key]}"
        defs.append(f"{rec_name} == {model.absent(key)}")
        post_rec[key] = rec_name

    # declared lifecycle edges for every changed field of a present entity
    for key, fields_new in new_values.items():
        if key in created or key in deleted:
            continue
        cls = key.entity_cls if isinstance(key, InstanceRef) else key
        for lc in spec.lifecycles:
            if lc.entity_cls is cls and lc.field_name in fields_new:
                old = f"{model.var[key]}.{_field(lc.field_name)}"
                new = f"{post_rec[key]}.{_field(lc.field_name)}"
                edges = ", ".join(
                    f"<<{_literal(src)}, {_literal(dst)}>>"
                    for src, dsts in lc.transitions.items()
                    for dst in dsts
                )
                ok.append(f"({new} = {old} \\/ <<{old}, {new}>> \\in {{{edges}}})")

    post_safe = (rhs_safe - deleted) | set(created)
    ok += [_Renderer(model, post_rec, post_safe).pred(pred) for pred in action.post]
    for emitted in action.emits:
        if not isinstance(emitted, type):
            if (
                type(emitted).__init__ is not Event.__init__
                or type(emitted).__new__ is not Event.__new__
            ):
                raise ExportError(f"'{action.id}' has a custom event constructor")
            fields = all_fields(type(emitted))
            for fname, value in emitted.__dict__.items():
                expr = _Renderer(model, post_rec, post_safe).operand(value)
                desc = fields.get(fname)
                if desc is not None and _has_boolean_value(model, value):
                    _require_boolean_constraints(desc.spec)
                bounds = _bounds(expr, desc.spec, nullable=True) if desc is not None else []
                if bounds:
                    # Event construction accepts None before checking bounds,
                    # and never clamps payloads (even with saturate=True).
                    valid = " /\\ ".join(bounds)
                    # TLC equality between an integer/bool and a string errors;
                    # ToString makes the null test total on exported scalars.
                    ok.append(f"(IF ToString({expr}) = ToString({NULL}) THEN TRUE ELSE ({valid}))")

    enabled = " /\\ ".join(guards) or "TRUE"
    accepted = " /\\ ".join(ok) or "TRUE"
    defs.append(f"{name}_enabled == {enabled}")
    defs.append(f"{name}_ok == {accepted}")
    changed = [model.var[k] for k in model.keys if k in post_rec and post_rec[k] != model.var[k]]
    primes = [f"{model.var[k]}' = {post_rec[k]}" for k in model.keys if model.var[k] in changed]
    unchanged = [model.var[k] for k in model.keys if model.var[k] not in changed]
    limits = []
    if action.explore_pre:
        limits.append(_Renderer(model, pre_rec, rhs_safe).pred(And(*action.explore_pre)))
    if spec.explore_states:
        limits.append(_Renderer(model, post_rec, post_safe).pred(And(*spec.explore_states)))
    body = [f"{name}_enabled", f"{name}_ok", *limits, *primes]
    if unchanged:
        body.append(f"UNCHANGED <<{', '.join(unchanged)}>>")
    defs.append(f"{name} == " + " /\\ ".join(body))
    defect = f"NoDefect_{name}"
    defs.append(f"{defect} == {name}_enabled => {name}_ok")
    return defs, defect


def _foreign(pred: Any, model: _Model) -> bool:
    state = {k if isinstance(k, type) else k.entity_cls for k in model.keys}
    return any(ref.entity_cls not in state for ref in _collect_field_refs(pred))


# ── module ───────────────────────────────────────────────────────────────────


def export_tla(
    spec: Spec,
    roots: list[dict],
    *,
    target: Target,
    module_name: str = "analint_export",
    defect_actions: set[str] | None = None,
) -> TlaExport:
    """The TLA+ module and TLC configuration of ``spec`` explored from ``roots``
    (analint contexts), checking ``target``. Raises ``ExportError`` for what
    cannot be mirrored exactly. ``defect_actions`` restricts defect assertions,
    never Next; all actions retain the kernel's acceptance guard.
    None checks every action (the full-check default)."""
    if findings := check_entity_hooks(spec) + check_enabled_references(spec, target.predicate):
        raise ExportError(", ".join(finding.message for finding in findings))
    if not roots:
        raise ExportError("no initial state")
    _, root_error = check_roots(spec, roots)
    if root_error is not None:
        raise ExportError(root_error)
    model = _Model(spec, roots)
    rec = dict(model.var)
    lines = [f"---- MODULE {module_name} ----", "EXTENDS Integers, TLC"]
    lines.append(f"VARIABLES {', '.join(model.var[k] for k in model.keys)}")
    lines.append(f"vars == <<{', '.join(model.var[k] for k in model.keys)}>>")

    def state(ctx: dict) -> str:
        return "<<" + ", ".join(model.record(k, ctx[k]) for k in model.keys) + ">>"

    root_states = [state(ctx) for ctx in roots]
    lines.append(f"Roots == {{{', '.join(dict.fromkeys(root_states))}}}")
    assign = " /\\ ".join(f"{model.var[k]} = r[{i}]" for i, k in enumerate(model.keys, start=1))
    lines.append(f"Init == \\E r \\in Roots: {assign}")

    names: dict[str, str] = {}
    defects: list[str] = []
    for i, action in enumerate(spec.actions):
        name = f"A{i}_{_ident(action.id)}"[:120]
        defs, defect = _action_defs(model, action, name)
        lines += defs
        names[name] = action.id
        if defect_actions is None or action.id in defect_actions:
            defects.append(defect)
    lines.append(f"Next == {' \\/ '.join(names) or 'UNCHANGED vars'}")

    pred = target.predicate
    error_possible = False
    if target.kind == "holds":
        body = _guarded(model, rec, pred)
    elif target.kind == "applicable":
        body = f"~{_applicable(model, rec, pred)}"
    elif target.kind == "never":
        body = f"~{_Renderer(model, rec, set()).pred(pred)}"
    elif target.kind == "always":
        body = _Renderer(model, rec, set()).pred(pred)
    elif target.kind in ("reach_witness", "reach_error"):
        safe_expr, val_expr = _Renderer(model, rec, set()).eval_pred(pred)
        error_possible = safe_expr != "TRUE"
        if target.kind == "reach_witness":
            body = f"~({val_expr})" if not error_possible else f"~(({safe_expr}) /\\ ({val_expr}))"
        else:
            body = safe_expr
    else:
        raise ExportError(f"unknown target kind {target.kind}")
    lines.append(f"Target == {body}")
    config = ["INIT Init", "NEXT Next"]
    lines.append("====")
    config.append("INVARIANT Target")
    config += [f"INVARIANT {d}" for d in defects]
    config.append("CHECK_DEADLOCK FALSE")
    return TlaExport(
        module_name,
        "\n".join(lines) + "\n",
        "\n".join(config) + "\n",
        names,
        error_possible=error_possible,
    )
