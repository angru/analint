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
(otherwise the frozen variables would multiply the space); a root that breaks
an invariant outside the slice stays a state but is not expanded, exactly as
the full exploration keeps but does not expand it.

Known, deliberate divergence: a full state that breaks an invariant *outside*
the slice is not expanded in the full model, so a full ``NoDeadEnd`` counts it
as a dead end; the slice does not see it. That violation fails the run on its
own (in its invariant's slice), so the run verdict is unchanged.

Unknown AST nodes never shrink a slice: the property falls back to the whole
model (research/14 §7 — an unsupported node is never silently ignored).
"""

from __future__ import annotations

from collections import deque
from copy import copy
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.entity import FieldDescriptor, all_fields
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
from analint.models.invariant import Invariant
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.predicate import (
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
from analint.models.root import Spec
from analint.models.scope import InstanceField, InstanceRef, context_key_label, is_present
from analint.models.value import is_literal_operand
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate
from analint.validator.state_checks import check_invariants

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
    if isinstance(pred, (_And, _Or)):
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
        if not all(isinstance(ref, InstanceRef) for ref in refs):
            raise _Unsliceable(pred)
        out.update((ref, PRESENT) for ref in refs)
    else:
        raise _Unsliceable(pred)


def _operand_vars(op: Any, out: set[Var]) -> None:
    if isinstance(op, BoolValue):
        _pred_vars(op.predicate, out)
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
    for pred in [*action.pre, *action.post]:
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


def _disable_only_flags(spec: Spec) -> dict[Var, Any]:
    """Fields that some writers only ever switch *off* — to a constant value
    that can only disable what reads it (a spent one-time code, a closed
    profile). Returns flag → its ``off`` value (see ``SliceAnalysis._close``).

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
    for action in spec.actions:
        for pred in action.post:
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

    flags: dict[Var, Any] = {}
    for var, values in writes.items():
        key, name = var
        if var in nonconstant or var in strict_reads:
            continue
        is_lifecycle = (_entity_cls(key), name) in lifecycle
        for off in sorted(set(values), key=repr):
            if is_lifecycle and set(values) != {off}:
                continue
            if _flag_reads_are_safe(spec, var, off):
                flags[var] = off
                break
    return flags


def _flag_reads_are_safe(spec: Spec, var: Var, off: Any) -> bool:
    for action in spec.actions:
        reads: set[Var] = set()
        for pred in action.pre:
            _pred_vars(pred, reads)
        if var not in reads:
            continue
        if all(_antitone(pred, var, off) for pred in action.pre):
            continue
        # a two-valued flag may be switched back on by an action doing only
        # that: from a state where the full model has it off, it is a stutter
        enabler = (
            isinstance(off, bool)
            and len(action.effect) == 1
            and isinstance(action.effect[0], Set)
            and (_target_key(action.effect[0]), action.effect[0].field.field_name) == var
            and action.effect[0].value is (not off)
        )
        if not enabler:
            return False
    return True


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
    """``vars is None`` means the whole model (an unsliceable property).

    ``constrained`` — built with every invariant that mentions a slice variable
    (the whole model treats invariants as pruning constraints). A slice built
    without that rule is exact only while those invariants are proven
    (``SliceAnalysis.is_exact``)."""

    vars: frozenset | None
    actions: tuple
    invariants: tuple
    constrained: bool = True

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
    read it) plus the per-run slicing state.

    Invariants as constraints. The whole model does not expand a state that
    breaks an invariant, so an invariant mentioning a slice variable can prune
    the slice's behaviour — the constrained closure pulls it in, and with it
    everything it reads. That often glues independent processes together. But
    a model in which no invariant is ever violated prunes nothing: an invariant
    proven (PASS) without pruning holds in the whole model too and never prunes
    there. So invariants are first verified on unconstrained slices; any slice
    whose mentioned invariants are all proven stays unconstrained and exact.
    This trust is about the canonical roots the invariants were proven from;
    other roots always use constrained slices."""

    def __init__(self, spec: Spec, *, explain_slice: bool = False) -> None:
        self.reasons: dict[int, SliceReasons] | None = {} if explain_slice else None
        self.spec = spec
        lock_fields: dict[type, list[str]] = {}
        for lc in spec.lifecycles:
            if lc.terminal:
                lock_fields.setdefault(lc.entity_cls, []).append(lc.field_name)
        self.whole = Slice(None, tuple(spec.actions), tuple(spec.invariants))
        self.trusted: set[int] = set()  # ids of invariants proven over the canonical roots
        # Keyed by id(); each value pins its object so the id cannot be reused by
        # another root set while this analysis lives (a reused id would hand one
        # query's roots another query's exploration).
        self._legal: dict[int, tuple[dict, bool]] = {}  # root ctx -> expanded by full model
        self._roots_keys: dict[int, tuple[list, tuple]] = {}
        self.symbolic: dict[tuple, list[tuple[Slice, Any]]] = {}
        # (roots, budget) -> [(slice, exploration)] explored in this run
        self.explored: dict[tuple, list] = {}
        self.retain_derived_graphs = True
        self.derived_attempts: dict[tuple, Attempt | None] = {}
        self.projected_coverage: dict[tuple, dict] = {}
        # Last observed projection cap per covered action (stage, limit and states).
        self.coverage_caps: dict[tuple, dict[int, tuple[str, int, int]]] = {}
        self.covered: dict[
            tuple, tuple[dict, list[dict]]
        ] = {}  # (roots, budget, canonical, action identities)
        self._action_slices: dict[tuple, Slice] = {}
        self.sliceable = True
        self.action_vars: dict[int, set[Var]] = {}
        self.lock_vars: dict[int, set[Var]] = {}
        self.writers: dict[Var, list[Action]] = {}
        self.inv_vars: dict[int, set[Var]] = {}
        self.readers: dict[Var, list[Invariant]] = {}
        self.flags: dict[Var, bool] = {}
        self.disablers: dict[Var, set[int]] = {}
        try:
            for action in spec.actions:
                self.action_vars[id(action)], self.lock_vars[id(action)] = _action_vars(
                    action, lock_fields
                )
                for var in _action_writes(action):
                    self.writers.setdefault(var, []).append(action)
            for inv in spec.invariants:
                found: set[Var] = set()
                _pred_vars(inv.expression, found)
                self.inv_vars[id(inv)] = found
                for var in found:
                    self.readers.setdefault(var, []).append(inv)
            self.flags = _disable_only_flags(spec)
            # flag → ids of the actions that only switch it off there
            self.disablers: dict[Var, set[int]] = {
                var: {
                    id(action)
                    for action in self.writers.get(var, ())
                    for e in action.effect
                    if isinstance(e, Set)
                    and (_target_key(e), e.field.field_name) == var
                    and e.value == off
                }
                for var, off in self.flags.items()
            }
        except _Unsliceable:
            self.sliceable = False

    # ── slices of the things a run checks ────────────────────────────────────

    def explain(self, prop: Any) -> SliceReasons | None:
        if self.reasons is None:
            return None
        reasons = self.reasons[id(prop)] = SliceReasons()
        return reasons

    def predicate_slice(
        self,
        *predicates: Any,
        locks: bool = False,
        canonical: bool,
        unconstrained: bool = False,
        reasons: SliceReasons | None = None,
    ) -> Slice:
        seed: set[Var] = set()
        try:
            for pred in predicates:
                _pred_vars(pred, seed)
        except _Unsliceable:
            return self.whole
        # a flag the property itself reads keeps every writer: switching it
        # off is then an observable change, not just a disabled guard
        keep = frozenset(seed & self.flags.keys())
        if unconstrained:
            if not self.sliceable:
                return self.whole
            return self._close(
                seed, (), (), locks=locks, constrained=False, keep=keep, reasons=reasons
            )
        return self._resolve(
            seed, (), (), locks=locks, canonical=canonical, keep=keep, reasons=reasons
        )

    def invariant_slice(
        self, inv: Invariant, *, unconstrained: bool = False, reasons: SliceReasons | None = None
    ) -> Slice:
        if not self.sliceable:
            return self.whole
        seed = set(self.inv_vars[id(inv)])
        keep = frozenset(seed & self.flags.keys())  # the invariant reads them
        if unconstrained:
            # no invariant inside, not even this one: the unconstrained model
            # prunes nothing, and invariants over the same variables then share
            # one exploration (the invariant is checked over its states)
            return self._close(seed, (), (), constrained=False, keep=keep, reasons=reasons)
        return self._resolve(seed, (), (inv,), canonical=True, keep=keep, reasons=reasons)

    def action_slice(self, action: Action, *, canonical: bool) -> Slice:
        """The cone of an action itself — for its fireability and defects."""
        if not self.sliceable:
            return self.whole
        key = (id(action), canonical)
        piece = self._action_slices.get(key)
        if piece is None:
            seed = set(self.action_vars[id(action)])
            # A flag's enabler can need the off state before it can fire.
            # Omitting its disablers is safe for an antitone property, not for
            # this action's fireability. Keep only non-antitone guard reads so
            # ordinary consumers retain the disable-only optimization.
            keep = frozenset(
                var
                for var, off in self.flags.items()
                if var in seed and any(not _antitone(pred, var, off) for pred in action.pre)
            )
            piece = self._resolve(seed, (action,), (), canonical=canonical, keep=keep)
            self._action_slices[key] = piece
        return piece

    def local_enabler_slice(
        self, action: Action, initials: list[dict], *, canonical: bool
    ) -> Slice | None:
        """A narrow candidate with a bounded defect-coverage argument.

        A local singleton enabler reads/writes only its boolean flag, has no
        postcondition, payload or flag-reading invariant, and
        starts off in every supplied root. A complete exploration that fires it
        has checked the off state and its constant on successor. An omitted
        disabler only restores that already checked off state; terminal locks
        can only reject an execution, never introduce a defect. Repeating the
        action cannot expose a new guard/effect defect. Other actions still
        receive their own ordinary coverage. Never use this argument for an
        enabler with state-dependent postconditions or other inputs/outputs.
        """
        write = self._local_flag_write(action)
        if write is None:
            return None
        var, value = write
        off = self.flags[var]
        if value is off or not all(_value(ctx, var) is off for ctx in initials):
            return None
        narrow = self._resolve({var}, (action,), (), canonical=canonical)
        wide = self.action_slice(action, canonical=canonical)
        return narrow if narrow.key != wide.key else None

    def _local_flag_write(self, action: Action) -> tuple[Var, bool] | None:
        if (
            not self.sliceable
            or len(action.effect) != 1
            or not isinstance(action.effect[0], Set)
            or action.post
            or action.emits
        ):
            return None
        effect = action.effect[0]
        var = (_target_key(effect), effect.field.field_name)
        if (
            isinstance(self.flags.get(var), bool)
            and isinstance(effect.value, bool)
            and self.action_vars[id(action)] == {var}
            and not self.readers.get(var)
        ):
            return var, effect.value
        return None

    def recoverability_slice(
        self,
        goal: Any,
        full: Slice,
        initials: list[dict],
        *,
        canonical: bool,
        free: Slice | None = None,
    ) -> tuple[Slice, int] | None:
        """Omit local disablers when every omitted flag can always be restored.

        The two slices must keep the same variables and pruning constraints.
        In particular, a terminal-lock dependency cannot disappear with a
        disabler. With the flags restored, ordinary guards are at least as
        permissive, and effects and the goal cannot observe the restoration.
        """
        if free is None:
            free = self.predicate_slice(goal, canonical=canonical)
        if free.vars is None or free.vars != full.vars or free.constrained != full.constrained:
            return None
        kept = {id(action) for action in free.actions}
        omitted = [action for action in full.actions if id(action) not in kept]
        flags: set[Var] = set()
        for action in omitted:
            write = self._local_flag_write(action)
            if write is None:
                return None
            var, value = write
            if value is not self.flags[var]:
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
        off = self.flags[var]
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
                transition = step(self.spec, action, ctx, explain=False)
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

    def supporting_invariants(self, piece: Slice) -> list[Invariant]:
        """Proofs/constraints this slice uses; identity-based and in model order."""
        if piece.vars is None:
            return self.spec.invariants
        needed = {id(inv) for inv in piece.invariants}
        if not piece.constrained:
            needed.update(id(inv) for var in piece.vars for inv in self.readers.get(var, ()))
        return [inv for inv in self.spec.invariants if id(inv) in needed]

    def is_exact(self, piece: Slice) -> bool:
        """Constrained slices always are; an unconstrained one is while every
        invariant that mentions its variables (and is not inside it) is proven."""
        if piece.vars is None or piece.constrained:
            return True
        inside = {id(inv) for inv in piece.invariants}
        return all(
            id(inv) in self.trusted or id(inv) in inside
            for var in piece.vars
            for inv in self.readers.get(var, ())
        )

    def _resolve(
        self,
        seed: set[Var],
        actions: tuple,
        invariants: tuple,
        *,
        locks: bool = False,
        canonical: bool,
        keep: frozenset = frozenset(),
        reasons: SliceReasons | None = None,
    ) -> Slice:
        if not self.sliceable:
            return self.whole
        if canonical:
            free = self._close(
                seed,
                actions,
                invariants,
                locks=locks,
                constrained=False,
                keep=keep,
                reasons=reasons,
            )
            if self.is_exact(free):
                return free
        return self._close(
            seed, actions, invariants, locks=locks, constrained=True, keep=keep, reasons=reasons
        )

    def _close(
        self,
        seed: set[Var],
        actions: tuple,
        invariants: tuple = (),
        *,
        locks: bool = False,
        constrained: bool,
        keep: frozenset = frozenset(),
        reasons: SliceReasons | None = None,
    ) -> Slice:
        """The least closed variable set containing ``seed``.

        Terminal-lock reads join only with ``locks``. A terminal state is
        absorbing, so a lock can only ever *disable* the actions it guards:
        leaving its field out (frozen at its root value) changes no reachable
        state, fireability or defect — every relevant firing in the full model
        happens while the lock is open. It does change ``NoDeadEnd``: the states
        after the lock closes are dead ends the slice would not see, so NoDeadEnd
        slices pass ``locks=True``.

        Invariants mentioning a slice variable join only when ``constrained``
        (see the class docstring).

        Disable-only writes join only with ``locks`` or for a flag in ``keep``.
        A writer that merely switches a flag (``self.flags``) off — a spent
        one-time code — joins through that flag no more: the flag is read only
        antitonically, so a slice state is at least as enabled as the full one
        (every guard that held still holds; an enabler re-setting it is a
        stutter there), and every slice trace is a real one. A writer still
        joins through any other variable it writes. Like a closed lock, a
        switched-off flag can create dead ends, hence ``locks``; and a property
        reading the flag would see the difference, hence ``keep``. An invariant
        reading it is either proven (an exact unconstrained slice requires
        that, and a proven invariant prunes nothing) or, in a constrained
        slice, keeps its writers."""
        in_actions = {id(a) for a in actions}
        in_invariants = {id(i) for i in invariants}
        variables: set[Var] = set()
        work = list(seed)
        if reasons is not None:
            # _resolve may discard its unconstrained trial and build a constrained closure.
            reasons.mode = "constrained" if constrained else "unconstrained"
            reasons.links.clear()
            reasons.fields(seed, "property", "property_reads")
            for inv in invariants:
                reasons.link("property", f"invariant:{inv.id}", "checked_invariant")
        while work:
            var = work.pop()
            if var in variables:
                continue
            variables.add(var)
            # in a constrained slice an invariant reading the flag may prune on
            # it, so its writers stay; an unconstrained slice is exact only
            # while those invariants are proven, and a proven one never prunes
            skip = (
                self.disablers.get(var, ())
                if var in self.flags
                and not locks
                and var not in keep
                and not (constrained and var in self.readers)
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
                    if locks:
                        work.extend(self.lock_vars[id(action)])
                    if reasons is not None:
                        member = f"action:{action.id}"
                        writes = _action_writes(action)
                        reasons.fields(writes, member, "action_writes")
                        reasons.fields(deps - writes, member, "action_reads")
                        if locks:
                            reasons.fields(self.lock_vars[id(action)], member, "terminal_lock")
            for inv in self.readers.get(var, ()) if constrained else ():
                if reasons is not None:
                    reasons.link(
                        f"field:{_field_label(var)}", f"invariant:{inv.id}", "pruning_invariant"
                    )
                if id(inv) not in in_invariants:
                    in_invariants.add(id(inv))
                    work.extend(self.inv_vars[id(inv)])
                    if reasons is not None:
                        reasons.fields(
                            self.inv_vars[id(inv)], f"invariant:{inv.id}", "invariant_reads"
                        )
        return Slice(
            frozenset(variables),
            tuple(a for a in self.spec.actions if id(a) in in_actions),
            tuple(i for i in self.spec.invariants if id(i) in in_invariants),
            constrained,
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
        """The explorations whose findings are true of the whole model: an
        unconstrained one whose invariants were not all proven may have run
        past a state the whole model would not expand."""
        return [
            exp
            for runs in (*self.explored.values(), *self.symbolic.values())
            for piece, exp in runs
            if self.is_exact(piece)
        ]

    def sliced_spec(self, piece: Slice) -> Spec:
        if piece.vars is None:
            return self.spec
        return self.spec.model_copy(
            update={"actions": list(piece.actions), "invariants": list(piece.invariants)}
        )

    def project_roots(
        self, piece: Slice, initials: list[dict]
    ) -> tuple[list[dict], list[int], frozenset[int]]:
        """One representative root per projection: a legal one when there is
        any (it is expanded); otherwise an illegal one, kept but not expanded.
        Returns (roots, their 1-based numbers in ``initials``, inert positions)."""
        if piece.vars is None:
            inert = frozenset(i for i, ctx in enumerate(initials) if not self.root_is_legal(ctx))
            return initials, list(range(1, len(initials) + 1)), inert
        order = sorted(piece.vars, key=lambda v: (context_key_label(v[0]), v[1]))
        chosen: dict[tuple, tuple[int, bool]] = {}
        for pos, ctx in enumerate(initials):
            projection = tuple(_value(ctx, var) for var in order)
            legal = self.root_is_legal(ctx)
            if projection not in chosen or (legal and not chosen[projection][1]):
                chosen[projection] = (pos, legal)
        picks = sorted(chosen.values())
        roots = [initials[pos] for pos, _ in picks]
        numbers = [pos + 1 for pos, _ in picks]
        inert = frozenset(i for i, (_, legal) in enumerate(picks) if not legal)
        return roots, numbers, inert

    def root_is_legal(self, ctx: dict) -> bool:
        """Cache the full-model decision, including for whole-model fallback."""
        cached = self._legal.get(id(ctx))
        if cached is None:
            cached = self._legal[id(ctx)] = (
                ctx,
                not check_invariants(self.spec, ctx, "initial"),
            )
        return cached[1]


def _value(ctx: dict, var: Var) -> Any:
    key, name = var
    if name == PRESENT:
        return is_present(ctx, key)
    inst = ctx.get(key)
    return None if inst is None else inst.__dict__.get(name)
