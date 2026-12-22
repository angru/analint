"""Property slicing (cone of influence) — research/34 §5.

A *variable* is a ``(context key, field)`` pair, or ``(key, "@present")`` for a
Scope slot's presence. The slice of a property is the least closed set of
variables containing what the property reads:

- an action that writes a slice variable joins the slice, and everything it
  reads or writes (guards, effect right-hand sides, post, emitted payloads,
  presence guards, the terminal lock of what it touches) joins the variables;
- an invariant that mentions a slice variable joins, with all its variables.

Exploring only the slice's actions and invariants is exact for the property:

- *slice → full*: a slice state IS a full state (variables outside the slice
  stay in the context at their root values), so every slice trace replays in
  the full model unchanged;
- *full → slice*: an action outside the slice never writes a slice variable,
  and every action inside reads only slice variables, so projected onto the
  slice a full path is a slice path with stutters.

Roots are the full canonical/query roots, deduplicated by their projection
(otherwise the frozen variables would multiply the space).

Unknown AST nodes never shrink a slice: the property falls back to the whole
model (research/14 §7 — an unsupported node is never silently ignored).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from copy import copy
from copyreg import dispatch_table
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import EntityMeta, FieldDescriptor, all_fields
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
from analint.models.invariant import Invariant
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.old import _Old
from analint.models.predicate import (
    Predicate,
    _And,
    _BinaryComparison,
    _Eq,
    _Implies,
    _In,
    _IsNotNull,
    _IsNull,
    _Ne,
    _Not,
    _Or,
)
from analint.models.quantifier import (
    Bound,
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
from analint.models.query import AlwaysHolds, DeadActions, NoDeadEnd, Unreachable
from analint.models.root import Query, Spec
from analint.models.scope import InstanceField, InstanceRef, context_key_label, is_present
from analint.models.value import is_literal_operand
from analint.validator.enabled import lower_enabled
from analint.validator.kernel import Outcome, _has_plain_copy, step
from analint.validator.rule_checker import evaluate

if TYPE_CHECKING:
    from analint.validator.derived_proof import Attempt

PRESENT = "@present"
Var = tuple[Any, str]


class _Unsliceable(Exception):
    """An AST node the walker does not know: slicing must not guess."""


# ── variable extraction ──────────────────────────────────────────────────────


def _slots(variable: Bound) -> list[InstanceRef]:
    return list(variable.scope)


def _pred_vars(pred: Any, out: set[Var]) -> None:
    if isinstance(pred, _Enabled):
        _pred_vars(lower_enabled(pred), out)
    elif isinstance(pred, (_And, _Or)):
        for expr in pred.exprs:
            _pred_vars(expr, out)
    elif isinstance(pred, _Not):
        _pred_vars(pred.expr, out)
    elif isinstance(pred, _Implies):
        _pred_vars(pred.left, out)
        _pred_vars(pred.right, out)
    elif isinstance(pred, (_ForAll, _Exists)):
        # a quantifier ranges over present slots: it reads every slot's presence
        for ref in _slots(pred.variable):
            out.add((ref, PRESENT))
            _pred_vars(bind_predicate(pred.predicate, pred.variable, ref), out)
    elif isinstance(pred, _BinaryComparison):
        _operand_vars(pred.left, out)
        _operand_vars(pred.right, out)
    elif isinstance(pred, _In):
        _operand_vars(pred.operand, out)
        for value in pred.values:
            _operand_vars(value, out)
    elif isinstance(pred, (_IsNull, _IsNotNull)):
        _operand_vars(pred.operand, out)
    elif isinstance(pred, _Present):
        target = pred.target
        refs = _slots(target) if isinstance(target, Bound) else [target]
        if not all(isinstance(ref, (InstanceRef, EntityMeta)) for ref in refs):
            raise _Unsliceable(pred)
        out.update((ref, PRESENT) for ref in refs)
    else:
        raise _Unsliceable(pred)


def _operand_vars(op: Any, out: set[Var]) -> None:
    if isinstance(op, _Old):
        _operand_vars(op.operand, out)
    elif isinstance(op, BoolValue):
        _pred_vars(op.predicate, out)
    elif isinstance(op, _If):
        walk = _pred_vars if isinstance(op.condition, Predicate) else _operand_vars
        walk(op.condition, out)
        for arm in op.arms:
            _operand_vars(arm, out)
    elif isinstance(op, _Lookup):
        _operand_vars(op.selector, out)
    elif isinstance(op, Key):
        if not isinstance(op.target, InstanceRef):
            raise _Unsliceable(op)
        # A declared identity reads neither fields nor presence.
    elif isinstance(op, FieldDescriptor):
        out.add((op.entity_cls, op.field_name))
    elif isinstance(op, InstanceField):
        # reading an absent slot is an error, so presence is read too
        out.add((op.instance, op.field_name))
        out.add((op.instance, PRESENT))
    elif isinstance(op, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        _operand_vars(op.left, out)
        _operand_vars(op.right, out)
    elif isinstance(op, _Count):
        for ref in _slots(op.variable):
            out.add((ref, PRESENT))
            _pred_vars(bind_predicate(op.predicate, op.variable, ref), out)
    elif isinstance(op, (_Sum, _Min, _Max)):
        for ref in _slots(op.variable):
            out.add((ref, PRESENT))
            _operand_vars(bind_operand(op.operand, op.variable, ref), out)
    elif not is_literal_operand(op):
        raise _Unsliceable(op)  # unknown node, opaque object or unbound variable


def _entity_cls(key: Any) -> type:
    return key.entity_cls if isinstance(key, InstanceRef) else key


def _target_key(effect: Any) -> Any:
    field = effect.field
    if isinstance(field, InstanceField):
        return field.instance
    if isinstance(field, FieldDescriptor):
        return field.entity_cls
    raise _Unsliceable(effect)


def _whole_slot(ref: InstanceRef) -> set[Var]:
    return {(ref, name) for name in all_fields(ref.entity_cls)} | {(ref, PRESENT)}


def _action_writes(action: Action) -> set[Var]:
    writes: set[Var] = set()
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)):
            writes.add((_target_key(effect), effect.field.field_name))
        elif isinstance(effect, (Create, Delete)):
            writes |= _whole_slot(effect.target)
        else:
            raise _Unsliceable(effect)
    return writes


def _action_vars(action: Action, lock_fields: dict[type, list[str]]) -> tuple[set[Var], set[Var]]:
    """Everything the action's outcome depends on or changes, and — apart —
    the lifecycle fields its terminal lock reads (see ``SliceAnalysis._close``)."""
    out = _action_writes(action)
    locks: set[Var] = set()
    for pred in [*action.pre, *action.explore_pre, *action.post]:
        _pred_vars(pred, out)
    touched = set()
    for effect in action.effect:
        if isinstance(effect, Set):
            _operand_vars(effect.value, out)
            touched.add(_target_key(effect))
        elif isinstance(effect, (Add, Subtract)):
            _operand_vars(effect.amount, out)
            touched.add(_target_key(effect))
        elif isinstance(effect, Create):
            for value in effect.fields.values():
                _operand_vars(value, out)
        elif isinstance(effect, Delete):
            touched.add(effect.target)
    for key in touched:
        if isinstance(key, InstanceRef):
            out.add((key, PRESENT))  # presence guard
        for name in lock_fields.get(_entity_cls(key), ()):
            locks.add((key, name))  # terminal lock
    for emitted in action.emits:
        if not isinstance(emitted, type):
            for value in emitted.__dict__.values():
                _operand_vars(value, out)
    return out, locks


# ── disable-only flags ───────────────────────────────────────────────────────


def _ref_var(op: Any) -> Var | None:
    if isinstance(op, FieldDescriptor):
        return (op.entity_cls, op.field_name)
    if isinstance(op, InstanceField):
        return (op.instance, op.field_name)
    return None


def _is_literal(value: Any) -> bool:
    return isinstance(value, (bool, int, str, Enum)) and _ref_var(value) is None


def _antitone(pred: Any, var: Var, off: Any, positive: bool = True) -> bool:
    """Every read of the flag ``var`` in ``pred`` can only make it false as the
    flag becomes ``off``: reads are positive comparisons with literals that
    ``off`` falsifies (``flag``, ``status == ACTIVE``, ``flag != off``, an
    ``In`` without ``off``)."""
    if isinstance(pred, (_And, _Or)):
        return all(_antitone(e, var, off, positive) for e in pred.exprs)
    if isinstance(pred, _Not):
        return _antitone(pred.expr, var, off, not positive)
    if isinstance(pred, _Implies):
        return _antitone(pred.left, var, off, not positive) and _antitone(
            pred.right, var, off, positive
        )
    if isinstance(pred, (_ForAll, _Exists)):
        return all(
            _antitone(bind_predicate(pred.predicate, pred.variable, ref), var, off, positive)
            for ref in _slots(pred.variable)
        )
    reads: set[Var] = set()
    _pred_vars(pred, reads)
    if var not in reads:
        return True
    true_when_off = None
    if isinstance(pred, (_Eq, _Ne)):
        for ref, other in ((pred.left, pred.right), (pred.right, pred.left)):
            if _ref_var(ref) == var and _is_literal(other):
                true_when_off = (other == off) if isinstance(pred, _Eq) else (other != off)
    elif (
        isinstance(pred, _In)
        and _ref_var(pred.operand) == var
        and all(_is_literal(value) for value in pred.values)
    ):
        true_when_off = off in pred.values
    if true_when_off is None:
        return False  # any other read (an order, an aggregate, a field-to-field test…)
    return not true_when_off if positive else true_when_off


@dataclass(frozen=True)
class _NeutralMode:
    members: tuple[Enum, ...]
    guard_reads: set[Var]


def _plain_scalar(value: Any) -> bool:
    cls = type(value)
    return cls in (bool, int, str, type(None)) or (
        isinstance(value, Enum)
        and cls.__eq__ in (object.__eq__, int.__eq__, str.__eq__)
        and cls.__ne__ in (object.__ne__, int.__ne__, str.__ne__)
    )


def _scalar_guard(pred: Predicate) -> bool:
    """Total on plain singleton scalar inputs, including short-circuited terms."""
    if isinstance(pred, (_And, _Or)):
        return all(_scalar_guard(term) for term in pred.exprs)
    if isinstance(pred, _Not):
        return _scalar_guard(pred.expr)
    if isinstance(pred, _Implies):
        return _scalar_guard(pred.left) and _scalar_guard(pred.right)
    if isinstance(pred, (_Eq, _Ne)):
        operands = (pred.left, pred.right)
    elif isinstance(pred, _In):
        operands = (pred.operand, *pred.values)
    else:
        return False
    return all(
        _plain_scalar(op)
        or (isinstance(op, FieldDescriptor) and (op.spec is None or not op.spec.saturate))
        for op in operands
    )


def _guard_reads(pred: Predicate, var: Var, reads: set[Var]) -> bool:
    # A positive conjunction can stop earlier when restricted. Only its
    # mode-dependent terms need to be total to preserve an accepted transition.
    if isinstance(pred, _And):
        return all(_guard_reads(term, var, reads) for term in pred.exprs)
    term_reads: set[Var] = set()
    _pred_vars(pred, term_reads)
    if var not in term_reads:
        return True
    reads.update(term_reads)
    return _scalar_guard(pred)


def _neutral_mode(
    var: Var,
    values: list[Any],
    writers: list[Action],
    readers: Iterable[Action],
    unsafe_inputs: set[Var],
) -> _NeutralMode | None:
    key, name = var
    enum_type = type(values[0])
    if (
        isinstance(key, InstanceRef)
        or not issubclass(enum_type, Enum)
        or all_fields(key)[name].spec is not None
        or not all(type(value) is enum_type and _plain_scalar(value) for value in values)
        or any(
            len(action.effect) != 1
            or action.post
            or action.emits
            or action.explore_pre
            or action.ensures
            for action in writers
        )
    ):
        return None
    switch_ids = {id(action) for action in writers}
    guards = [pred for action in readers if id(action) not in switch_ids for pred in action.pre]
    reads: set[Var] = set()
    if not all(_guard_reads(pred, var, reads) for pred in guards) or reads & unsafe_inputs:
        return None
    # Reverse the disable-only polarity: every mode comparison is at its
    # most permissive at the neutral member, under its surrounding connectives.
    members = tuple(
        member
        for member in enum_type
        if all(_antitone(pred, var, member, positive=False) for pred in guards)
    )
    return _NeutralMode(members, reads) if members else None


@dataclass(frozen=True)
class _Flag:
    off: Any
    guard_reads: set[Var]
    needs_binary: bool

    def safe_at(self, var: Var, root: dict) -> bool:
        if self.needs_binary and not isinstance(_value(root, var), bool):
            return False
        return all(
            read[0] in root and _plain_scalar(_value(root, read)) for read in self.guard_reads
        )


def _restriction_fields(
    spec: Spec, writers: dict[Var, list[Action]]
) -> tuple[dict[Var, _Flag], dict[Var, _NeutralMode]]:
    """Fields that some writers only ever switch *off* — to a constant value
    that can only disable what reads it (a spent one-time code, a closed
    profile), plus enum modes that can stay at the neutral value of a root.

    A field qualifies when every write is a constant ``Set``; no
    postcondition, effect right-hand side or emitted payload reads it (an
    invariant may: see ``_close``); every action whose ``pre`` reads it reads it
    only antitonically (``_antitone``) — or, for a boolean flag, is an
    *enabler* whose only effect switches it back on. A lifecycle field qualifies
    only when every write is ``off``: its declared-transition check reads the
    old value, so no writer that stays in a slice may write it."""
    writes: dict[Var, list[Any]] = {}
    nonconstant: set[Var] = set()
    strict_reads: set[Var] = set()  # reads outside pre
    for pred in spec.explore_states:
        _pred_vars(pred, strict_reads)
    for action in spec.actions:
        for pred in [*action.post, *action.explore_pre]:
            _pred_vars(pred, strict_reads)
        for effect in action.effect:
            if isinstance(effect, Set):
                var = (_target_key(effect), effect.field.field_name)
                if _is_literal(effect.value):
                    writes.setdefault(var, []).append(effect.value)
                else:
                    nonconstant.add(var)
                _operand_vars(effect.value, strict_reads)
            elif isinstance(effect, (Add, Subtract)):
                nonconstant.add((_target_key(effect), effect.field.field_name))
                _operand_vars(effect.amount, strict_reads)
            elif isinstance(effect, (Create, Delete)):  # they rewrite the whole slot
                nonconstant |= _whole_slot(effect.target)
                if isinstance(effect, Create):
                    for value in effect.fields.values():
                        _operand_vars(value, strict_reads)
        for emitted in action.emits:
            if not isinstance(emitted, type):
                for value in emitted.__dict__.values():
                    _operand_vars(value, strict_reads)
    lifecycle = {(lc.entity_cls, lc.field_name) for lc in spec.lifecycles}
    readers: dict[Var, list[Action]] = {}
    candidates = writes.keys() - nonconstant - strict_reads
    for action in spec.actions:
        reads: set[Var] = set()
        for pred in action.pre:
            _pred_vars(pred, reads)
        for var in reads & candidates:
            readers.setdefault(var, []).append(action)

    flags: dict[Var, _Flag] = {}
    modes: dict[Var, _NeutralMode] = {}
    unsafe_inputs = nonconstant | {
        var for var, values in writes.items() if not all(map(_plain_scalar, values))
    }
    for var, values in writes.items():
        key, name = var
        if var in nonconstant or var in strict_reads:
            continue
        is_lifecycle = (_entity_cls(key), name) in lifecycle
        if not is_lifecycle and var in readers:
            mode = _neutral_mode(var, values, writers[var], readers[var], unsafe_inputs)
            if mode is not None:
                modes[var] = mode
        for off in sorted(set(values), key=repr):
            if is_lifecycle and set(values) != {off}:
                continue
            flag = _restriction_flag(readers.get(var, ()), var, off, values)
            if flag is not None and not flag.guard_reads & unsafe_inputs:
                flags[var] = flag
                break
    return flags, modes


def _restriction_flag(
    actions: Iterable[Action], var: Var, off: Any, values: list[Any]
) -> _Flag | None:
    reads: set[Var] = set()
    needs_binary = False
    for action in actions:
        # Preserving truth alone is insufficient: disabling a flag may expose
        # an error in a short-circuited branch of an otherwise monotone guard.
        if not all(_guard_reads(pred, var, reads) for pred in action.pre):
            return None
        if all(_antitone(pred, var, off) for pred in action.pre):
            continue
        # Re-enabling is a stutter only for a genuinely binary flag. Check
        # every write here and each concrete initial value at slice selection.
        if not (
            all(isinstance(value, bool) for value in values)
            and len(action.effect) == 1
            and isinstance(action.effect[0], Set)
            and (_target_key(action.effect[0]), action.effect[0].field.field_name) == var
            and action.effect[0].value is (not off)
        ):
            return None
        needs_binary = True
    return _Flag(off, reads, needs_binary)


def _flag_guard_is_safe(pred: Any, var: Var, contexts: list[dict]) -> bool:
    # In a positive conjunction, restricting an antitone flag can only stop
    # evaluation earlier. Check flag-dependent terms on both boolean inputs.
    if isinstance(pred, _And):
        return all(_flag_guard_is_safe(term, var, contexts) for term in pred.exprs)
    reads: set[Var] = set()
    _pred_vars(pred, reads)
    if var not in reads:
        return True
    if reads != {var}:
        return False
    try:
        for ctx in contexts:
            evaluate(pred, ctx)
    except Exception:
        return False
    return True


# ── slices ───────────────────────────────────────────────────────────────────


def _field_label(var: Var) -> str:
    return f"{context_key_label(var[0])}.{var[1]}"


class SliceReasons:
    """One inclusion path per member of the ordinary property closure."""

    def __init__(self) -> None:
        self.mode = "whole_model"
        self.links: dict[str, list[tuple[str, str]]] = {}

    def link(self, source: str, target: str, reason: str) -> None:
        self.links.setdefault(source, []).append((target, reason))

    def fields(self, variables: set[Var], source: str, reason: str) -> None:
        for var in variables:
            self.link(source, f"field:{_field_label(var)}", reason)

    def report(self) -> dict:
        # Choose a shortest explanation with stable tie-breaking. Closure traversal,
        # graph construction and cache keys keep their ordinary order.
        parents: dict[str, tuple[str, str]] = {}
        pending = deque(["property"])
        while pending:
            source = pending.popleft()
            for target, reason in sorted(self.links.get(source, ())):
                if target not in parents:
                    parents[target] = (source, reason)
                    pending.append(target)
        return {
            "scope": "property_closure",
            "mode": self.mode,
            "inclusions": [
                {"member": member, "from": source, "reason": reason}
                for member, (source, reason) in sorted(parents.items())
            ],
        }


@dataclass(frozen=True)
class Slice:
    """``vars is None`` means the whole model (an unsliceable property)."""

    vars: frozenset | None
    actions: tuple
    invariants: tuple

    @property
    def key(self) -> tuple:
        """Identity of what an exploration of this slice sees (by object id —
        DSL objects must never be compared with ==). The actions are part of
        it: one variable set can carry different actions (a disable-only
        writer joins its own slice but not an unrelated property's)."""
        return (
            self.vars,
            tuple(id(a) for a in self.actions),
            tuple(id(i) for i in self.invariants),
        )

    def summary(self) -> dict:
        fields = ["*"] if self.vars is None else sorted(_field_label(var) for var in self.vars)
        return {"actions": len(self.actions), "invariants": len(self.invariants), "fields": fields}


class SliceAnalysis:
    """Per-spec dependency index (who writes each variable, which invariants
    read it) plus the per-run slicing state."""

    def __init__(self, spec: Spec, *, explain_slice: bool = False) -> None:
        self.reasons: dict[int, SliceReasons] | None = {} if explain_slice else None
        self.spec = spec
        self.state_limit_reads: list[tuple[Predicate, set[Var]]] = []
        lock_fields: dict[type, list[str]] = {}
        for lc in spec.lifecycles:
            if lc.terminal:
                lock_fields.setdefault(lc.entity_cls, []).append(lc.field_name)
        self.whole = Slice(None, tuple(spec.actions), tuple(spec.invariants))
        # Keyed by id(); each value pins its object so the id cannot be reused by
        # another root set while this analysis lives (a reused id would hand one
        # query's roots another query's exploration).
        self._roots_keys: dict[int, tuple[list, tuple]] = {}
        self.symbolic: dict[tuple, list[tuple[Slice, Any]]] = {}
        # Reused diagnostics belong to the receiving scope too. They cannot
        # serve as a search graph for a different root set.
        self.reused_diagnostics: dict[tuple, list[tuple[Slice, Any]]] = {}
        # (roots, budget) -> [(slice, exploration)] explored in this run
        self.explored: dict[tuple, list] = {}
        self.retain_derived_graphs = True
        self.derived_attempts: dict[tuple, Attempt | None] = {}
        self.projected_coverage: dict[tuple, dict] = {}
        # Last observed projection cap per covered action (stage, limit and states).
        self.coverage_caps: dict[tuple, dict[int, tuple[str, int, int]]] = {}
        self.covered: dict[
            tuple, tuple[dict, list[dict]]
        ] = {}  # (roots, budget, action identities)
        self._action_slices: dict[tuple[int, frozenset[Var]], Slice] = {}
        self.sliceable = True
        self.action_vars: dict[int, set[Var]] = {}
        self.lock_vars: dict[int, set[Var]] = {}
        self.writers: dict[Var, list[Action]] = {}
        self.inv_vars: dict[int, set[Var]] = {}
        self.flags: dict[Var, _Flag] = {}
        self.disablers: dict[Var, set[int]] = {}
        self.neutral_modes: dict[Var, _NeutralMode] = {}
        try:
            limit_vars: set[Var] = set()
            for pred in spec.explore_states:
                reads: set[Var] = set()
                _pred_vars(pred, reads)
                self.state_limit_reads.append((pred, reads))
                limit_vars.update(reads)
            self.global_limit_vars = (
                limit_vars
                if limit_vars
                and any(not _has_plain_copy(cls) or cls in dispatch_table for cls in spec.entities)
                else set()
            )
            self.action_limit_vars: dict[int, set[Var]] = {}
            for action in spec.actions:
                self.action_vars[id(action)], self.lock_vars[id(action)] = _action_vars(
                    action, lock_fields
                )
                writes = _action_writes(action)
                self.action_limit_vars[id(action)] = set().union(
                    *(reads for _, reads in self.state_limit_reads if reads & writes)
                )
                for var in writes:
                    self.writers.setdefault(var, []).append(action)
            for inv in spec.invariants:
                found: set[Var] = set()
                _pred_vars(inv.expression, found)
                self.inv_vars[id(inv)] = found
            self.flags, self.neutral_modes = _restriction_fields(spec, self.writers)
            # flag → ids of the actions that only switch it off there
            self.disablers: dict[Var, set[int]] = {
                var: {
                    id(action)
                    for action in self.writers.get(var, ())
                    for e in action.effect
                    if isinstance(e, Set)
                    and (_target_key(e), e.field.field_name) == var
                    and e.value == flag.off
                }
                for var, flag in self.flags.items()
            }
        except _Unsliceable:
            self.sliceable = False

    # ── slices of the things a run checks ────────────────────────────────────

    def explain(self, prop: Any) -> SliceReasons | None:
        if self.reasons is None:
            return None
        reasons = self.reasons[id(prop)] = SliceReasons()
        return reasons

    def _required_flags(self, initials: list[dict] | None) -> frozenset[Var]:
        """Retain writers unless the reduction holds for every actual root."""
        return frozenset(
            var
            for var, flag in self.flags.items()
            if not initials or not all(flag.safe_at(var, root) for root in initials)
        )

    def predicate_slice(
        self,
        *predicates: Any,
        locks: bool = False,
        reasons: SliceReasons | None = None,
        initials: list[dict] | None = None,
        reduce_modes: bool = False,
    ) -> Slice:
        if not self.sliceable:
            return self.whole
        seed: set[Var] = set()
        try:
            for pred in predicates:
                _pred_vars(pred, seed)
        except _Unsliceable:
            return self.whole
        # a flag the property itself reads keeps every writer: switching it
        # off is then an observable change, not just a disabled guard
        keep = self._required_flags(initials) | (seed & self.flags.keys())
        return self._close(
            seed,
            (),
            locks=locks,
            keep=keep,
            reasons=reasons,
            safety_roots=initials if reduce_modes else None,
        )

    def query_slice(
        self,
        query: Query,
        initials: list[dict] | None,
        *,
        reasons: SliceReasons | None = None,
        reduce_modes: bool = True,
    ) -> Slice:
        if isinstance(query, DeadActions):
            return self.whole
        if isinstance(query, NoDeadEnd):
            preds = (query.goal,) if query.where is None else (query.goal, query.where)
            return self.predicate_slice(*preds, locks=True, reasons=reasons)
        piece = self.predicate_slice(
            query.predicate,
            reasons=reasons,
            initials=initials,
            reduce_modes=reduce_modes and isinstance(query, (Unreachable, AlwaysHolds)),
        )
        if self._varying_omitted_locks(piece, initials):
            return self.predicate_slice(query.predicate, locks=True, reasons=reasons)
        return piece

    def _varying_omitted_locks(self, piece: Slice, initials: list[dict] | None) -> bool:
        # A lock omitted from a projection is frozen at the representative root.
        if piece.vars is None or (initials is not None and len(initials) <= 1):
            return False
        omitted = {
            var for action in piece.actions for var in self.lock_vars[id(action)]
        } - piece.vars
        return bool(omitted) and (
            initials is None
            or any(
                _value(root, var) != _value(initials[0], var)
                for var in omitted
                for root in initials[1:]
            )
        )

    def invariant_slice(
        self,
        inv: Invariant,
        initials: list[dict] | None = None,
        *,
        reasons: SliceReasons | None = None,
    ) -> Slice:
        if not self.sliceable:
            return self.whole
        seed = set(self.inv_vars[id(inv)])
        keep = self._required_flags(initials) | (seed & self.flags.keys())
        # no invariant inside: invariants over the same variables share one
        # exploration, and each invariant is checked over its states
        piece = self._close(seed, (), keep=keep, reasons=reasons, safety_roots=initials)
        if initials is not None and self._varying_omitted_locks(piece, initials):
            return self._close(seed, (), locks=True, reasons=reasons)
        return piece

    def domain_slice(self, var: Var) -> Slice:
        """Retain every writer and dependency of a field for domain inference."""
        return self._close({var}, (), locks=True) if self.sliceable else self.whole

    def action_slice(self, action: Action, initials: list[dict] | None = None) -> Slice:
        """The cone of an action itself — for its fireability and defects."""
        if not self.sliceable:
            return self.whole
        key = id(action)
        required = self._required_flags(initials)
        piece = self._action_slices.get((key, required))
        if piece is None:
            seed = set(self.action_vars[key])
            # A flag's enabler can need the off state before it can fire.
            # Omitting its disablers is safe for an antitone property, not for
            # this action's fireability. Keep only non-antitone guard reads so
            # ordinary consumers retain the disable-only optimization.
            keep = frozenset(
                var
                for var, flag in self.flags.items()
                if var in seed and any(not _antitone(pred, var, flag.off) for pred in action.pre)
            )
            piece = self._close(seed, (action,), keep=keep | required)
            self._action_slices[key, required] = piece
        if initials is not None and self._varying_omitted_locks(piece, initials):
            return self._close(self.action_vars[key] | self.lock_vars[key], (action,), locks=True)
        return piece

    def ensure_slice(self, action: Action, rule: Predicate) -> Slice:
        """Close the action and both sides of the rule over their writers."""
        if not self.sliceable:
            return self.whole
        key = id(action)
        seed = self.action_vars[key] | self.lock_vars[key]
        try:
            _pred_vars(rule, seed)
        except _Unsliceable:
            return self.whole
        return self._close(seed, (action,), locks=True)

    def local_enabler_slice(self, action: Action, initials: list[dict]) -> Slice | None:
        """A narrow candidate with a bounded defect-coverage argument.

        A local singleton enabler reads/writes only its boolean flag, has no
        postcondition or payload, and starts off in every supplied root. A
        complete exploration that fires it has checked the off state and its
        constant on successor. An omitted disabler only restores that already
        checked off state; terminal locks can only reject an execution, never
        introduce a defect. Repeating the action cannot expose a new
        guard/effect defect. Other actions still receive their own ordinary
        coverage. Never use this argument for an enabler with state-dependent
        postconditions or other inputs/outputs.
        """
        write = self._local_flag_write(action)
        if write is None:
            return None
        var, value = write
        off = self.flags[var].off
        if value is off or not all(_value(ctx, var) is off for ctx in initials):
            return None
        narrow = self._close({var}, (action,))
        wide = self.action_slice(action, initials)
        return (
            narrow
            if narrow.key != wide.key and not self._varying_omitted_locks(narrow, initials)
            else None
        )

    def _local_flag_write(self, action: Action) -> tuple[Var, bool] | None:
        if (
            not self.sliceable
            or len(action.effect) != 1
            or not isinstance(action.effect[0], Set)
            or action.post
            or action.explore_pre
            or action.emits
        ):
            return None
        effect = action.effect[0]
        var = (_target_key(effect), effect.field.field_name)
        if (
            var in self.flags
            and isinstance(self.flags[var].off, bool)
            and isinstance(effect.value, bool)
            and self.action_vars[id(action)] == {var}
        ):
            return var, effect.value
        return None

    def recoverability_slice(
        self,
        goal: Any,
        full: Slice,
        initials: list[dict],
        *,
        free: Slice | None = None,
    ) -> tuple[Slice, int] | None:
        """Omit local disablers when every omitted flag can always be restored.

        The two slices must keep the same variables. In particular, a
        terminal-lock dependency cannot disappear with a disabler. With the
        flags restored, ordinary guards are at least as permissive, and effects
        and the goal cannot observe the restoration.
        """
        if free is None:
            free = self.predicate_slice(goal, initials=initials)
        if free.vars is None or free.vars != full.vars:
            return None
        kept = {id(action) for action in free.actions}
        omitted = [action for action in full.actions if id(action) not in kept]
        flags: set[Var] = set()
        for action in omitted:
            write = self._local_flag_write(action)
            if write is None:
                return None
            var, value = write
            if value is not self.flags[var].off:
                return None
            flags.add(var)
        if not flags or not all(self._can_restore(var, free, initials) for var in flags):
            return None
        return free, len(flags)

    def _can_restore(self, var: Var, free: Slice, initials: list[dict]) -> bool:
        key, name = var
        if (
            not initials
            or key not in self.spec.entities
            or not all(isinstance(_value(ctx, var), bool) for ctx in initials)
        ):
            return False
        off = self.flags[var].off
        contexts = []
        for value in (off, not off):
            entity = copy(initials[0][key])
            entity.__dict__[name] = value
            contexts.append({key: entity})

        restored = False
        for action in self.writers[var]:
            write = self._local_flag_write(action)
            if write is None or write[0] != var or self.lock_vars[id(action)]:
                return False
            _, value = write
            for ctx in contexts:
                transition = step(self.spec, action, ctx, explain=False, check_ensures=False)
                if transition.outcome == Outcome.DEFECT:
                    return False
                if transition.outcome == Outcome.ACCEPTED:
                    assert transition.post_context is not None
                    if _value(transition.post_context, var) is not value:
                        return False
                    if _value(ctx, var) is off and value is not off:
                        restored = True  # on-writers are always retained
        return restored and all(
            _flag_guard_is_safe(pred, var, contexts)
            for action in free.actions
            for pred in action.pre
        )

    def _close(
        self,
        seed: set[Var],
        actions: tuple,
        *,
        locks: bool = False,
        keep: frozenset = frozenset(),
        reasons: SliceReasons | None = None,
        safety_roots: list[dict] | None = None,
    ) -> Slice:
        """The least closed variable set containing ``seed``.

        Terminal-lock reads join only with ``locks``. A terminal state is
        absorbing, so a lock can only ever *disable* the actions it guards:
        leaving its field out (frozen at its root value) changes no reachable
        state, fireability or defect — every relevant firing in the full model
        happens while the lock is open. It does change ``NoDeadEnd``: the states
        after the lock closes are dead ends the slice would not see, so NoDeadEnd
        slices pass ``locks=True``. So do Reachable and action slices whose
        roots can disagree on an omitted lock.

        Disable-only writes join only with ``locks`` or for a flag in ``keep``.
        A writer that merely switches a flag (``self.flags``) off — a spent
        one-time code — joins through that flag no more: the flag is read only
        antitonically, so a slice state is at least as enabled as the full one
        (every guard that held still holds; an enabler re-setting it is a
        stutter there), and every slice trace is a real one. A writer still
        joins through any other variable it writes. Like a closed lock, a
        switched-off flag can create dead ends, hence ``locks``; and a property
        reading the flag would see the difference, hence ``keep``.

        For safety checks, a mode-only switch is a stutter when every root
        already has a neutral member and the property cannot observe the mode.
        No root is changed, so the resulting paths are still executable."""
        neutral = {
            var
            for var, mode in self.neutral_modes.items()
            if var not in seed
            and safety_roots
            and all(
                any(_value(root, var) is member for member in mode.members)
                and all(
                    _plain_scalar(_value(root, read)) and read[0] in root
                    for read in mode.guard_reads
                )
                for root in safety_roots
            )
        }
        in_actions = {id(a) for a in actions}
        variables: set[Var] = set()
        # A root already satisfies every state limit. Only an action writing
        # one of a limit's inputs can change its outcome on a candidate edge.
        limit_vars = self.global_limit_vars.union(
            *(self.action_limit_vars[id(action)] for action in actions)
        )
        work = list(seed | limit_vars)
        if reasons is not None:
            reasons.mode = "slice"
            reasons.links.clear()
            reasons.fields(seed, "property", "property_reads")
            reasons.fields(limit_vars, "spec:explore_states", "exploration_limit")
        while work:
            var = work.pop()
            if var in variables:
                continue
            variables.add(var)
            if var in neutral:
                continue  # retain the guard input, frozen at its actual root value
            skip = (
                self.disablers.get(var, ())
                if var in self.flags and not locks and var not in keep
                else ()
            )
            for action in self.writers.get(var, ()):
                if id(action) in skip:
                    continue  # it only switches the flag off (see above)
                if reasons is not None:
                    reasons.link(
                        f"field:{_field_label(var)}", f"action:{action.id}", "writer_of_field"
                    )
                if id(action) not in in_actions:
                    in_actions.add(id(action))
                    deps = self.action_vars[id(action)]
                    work.extend(deps)
                    limits = self.action_limit_vars[id(action)]
                    work.extend(limits)
                    if locks:
                        work.extend(self.lock_vars[id(action)])
                    if reasons is not None:
                        member = f"action:{action.id}"
                        writes = _action_writes(action)
                        reasons.fields(writes, member, "action_writes")
                        reasons.fields(deps - writes, member, "action_reads")
                        reasons.fields(limits, "spec:explore_states", "exploration_limit")
                        if locks:
                            reasons.fields(self.lock_vars[id(action)], member, "terminal_lock")
        return Slice(
            frozenset(variables),
            tuple(a for a in self.spec.actions if id(a) in in_actions),
            (),
        )

    # ── exploration bookkeeping ──────────────────────────────────────────────

    def roots_key(self, initials: list[dict]) -> tuple:
        from analint.validator.explorer import state_key

        cached = self._roots_keys.get(id(initials))
        if cached is None:
            cached = (initials, tuple(state_key(ctx) for ctx in initials))
            self._roots_keys[id(initials)] = cached
        return cached[1]

    def explorations(self) -> list:
        """All slice explorations built or recorded during this run."""
        return [
            exp for runs in (*self.explored.values(), *self.symbolic.values()) for _, exp in runs
        ]

    def sliced_spec(self, piece: Slice) -> Spec:
        if piece.vars is None:
            return self.spec
        return self.spec.model_copy(
            update={"actions": list(piece.actions), "invariants": list(piece.invariants)}
        )

    def project_roots(self, piece: Slice, initials: list[dict]) -> tuple[list[dict], list[int]]:
        """One representative root per projection, keeping its 1-based number in ``initials``."""
        if piece.vars is None:
            return initials, list(range(1, len(initials) + 1))
        order = sorted(piece.vars, key=lambda v: (context_key_label(v[0]), v[1]))
        seen: set[tuple] = set()
        roots: list[dict] = []
        numbers: list[int] = []
        for pos, ctx in enumerate(initials):
            projection = tuple(_value(ctx, var) for var in order)
            if projection not in seen:
                seen.add(projection)
                roots.append(ctx)
                numbers.append(pos + 1)
        return roots, numbers


def _value(ctx: dict, var: Var) -> Any:
    key, name = var
    if name == PRESENT:
        return is_present(ctx, key)
    inst = ctx.get(key)
    return None if inst is None else inst.__dict__.get(name)
