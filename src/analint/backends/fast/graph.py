"""Finite field encodings, transition circuits and saturated state sets."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from copyreg import dispatch_table
from dataclasses import dataclass
from enum import Enum
from time import monotonic
from typing import Any

from analint.models.action import Action
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.entity import _MISSING, FieldSpec, all_fields
from analint.models.event import Event as ModelEvent
from analint.models.expr import _AddExpr, _SubExpr
from analint.models.invariant import Invariant
from analint.models.root import Spec
from analint.models.scope import InstanceRef, is_field_ref, is_present
from analint.reporter.base import Code
from analint.validator.kernel import Outcome, TransitionResult, _has_plain_copy, build_plan, step
from analint.validator.rule_checker import evaluate
from analint.validator.slicing import (
    PRESENT,
    Var,
    _action_vars,
    _entity_cls,
    _operand_vars,
    _pred_vars,
)
from analint.validator.state_checks import check_invariants, invariant_is_applicable
from analint.validator.structural import _collect_field_refs

from .circuits import (
    COMPARE,
    DOMAIN_LIMIT,
    Atom,
    Circuits,
    Values,
    abstract,
    atom,
    field_var,
)
from .native import BDD, TIME_LIMIT, ReplayError, Unsupported


@dataclass
class Update:
    variable: Var
    expression: Any
    constraint: FieldSpec | None = None
    absent: bool = False


@dataclass
class Rule:
    action: Action
    updates: list[Update]
    reads: set[Var]
    plan: Any


def _validate_constraint(spec: FieldSpec | None) -> None:
    if spec is not None:
        for value in (spec.ge, spec.le, spec.gt, spec.lt, *(spec.values or ())):
            atom(value)


def _constraint(spec: FieldSpec | None, value: Any) -> tuple[Any, bool]:
    if spec is None:
        return value, True
    if spec.violation(value) is None:
        return value, True
    if spec.saturate:
        value = spec.clamp(value)
    return value, spec.violation(value) is None


def _updates(action: Action) -> list[Update]:
    writes = []
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)):
            var = field_var(effect.field)
            desc = all_fields(_entity_cls(var[0]))[var[1]]
            if isinstance(effect, Set):
                expression = effect.value
            else:
                op = _AddExpr if isinstance(effect, Add) else _SubExpr
                expression = op(effect.field, effect.amount)
            writes.append(Update(var, expression, desc.spec))
    for effect in action.effect:
        if isinstance(effect, Create):
            writes.append(Update((effect.target, PRESENT), True))
            for name, desc in all_fields(effect.target.entity_cls).items():
                expression = effect.fields.get(name, desc.default)
                writes.append(Update((effect.target, name), expression, desc.spec))
        elif isinstance(effect, Delete):
            writes.append(Update((effect.target, PRESENT), False))
            for name in all_fields(effect.target.entity_cls):
                writes.append(Update((effect.target, name), None, absent=True))
    return writes


def _narrow(
    fields: dict[Var, set[Atom]], guards: list, check: Callable[[], None]
) -> dict[Var, set[Atom]]:
    """Use simple necessary guards to bound updates to unbounded counters."""
    result = fields.copy()
    for pred in guards:
        check()
        if type(pred) not in COMPARE:
            continue
        left, right = pred.left, pred.right
        left_field, right_field = is_field_ref(left), is_field_ref(right)
        if left_field == right_field:
            continue
        field, value = (left, right) if left_field else (right, left)
        try:
            constant = atom(value)[1]
        except Unsupported:
            continue
        var = field_var(field)
        keep = set()
        for candidate in result.get(var, ()):
            try:
                a, b = (candidate[1], constant) if left_field else (constant, candidate[1])
                if COMPARE[type(pred)](a, b):
                    keep.add(candidate)
            except (TypeError, ValueError, ArithmeticError):
                continue
        if var in result:
            result[var] = keep
    return result


def _root_atom(ctx: dict, var: Var) -> Atom:
    key, name = var
    if name == PRESENT:
        return atom(is_present(ctx, key))
    value = ctx[key].__dict__.get(name) if key in ctx else None
    return atom(value)


def _domains(variables: list[Var], roots: list[dict], rules: list[Rule]) -> dict[Var, set[Atom]]:
    deadline = monotonic() + 1.5

    def check() -> None:
        if monotonic() >= deadline:
            raise Unsupported("finite domain inference timed out")

    fields = {}
    for var in variables:
        check()
        fields[var] = {_root_atom(root, var) for root in roots}
    jobs = [(rule, update) for rule in rules for update in rule.updates]
    watchers: dict[Var, list[int]] = defaultdict(list)
    for i, (_, update) in enumerate(jobs):
        check()
        deps: set[Var] = set()
        if update.variable not in fields:
            raise Unsupported("an effect changes the state layout")
        if update.expression is not _MISSING:
            _operand_vars(update.expression, deps)
        for var in deps & fields.keys():
            watchers[var].append(i)
        # A guard can grow the allowed subset only when an operand grows.
    pending = set(range(len(jobs)))
    queue = deque(range(len(jobs)))
    while queue:
        check()
        i = queue.popleft()
        pending.remove(i)
        rule, update = jobs[i]
        if update.expression is _MISSING:
            continue
        operands = _narrow(fields, rule.action.pre, check)
        previous = fields[update.variable]
        values = abstract(update.expression, operands, check)
        new = set(previous)
        for _, value in values:
            try:
                value, valid = _constraint(update.constraint, value)
            except (ValueError, TypeError, ArithmeticError) as exc:
                raise Unsupported("unsupported field constraint") from exc
            if valid:
                new.add(atom(value))
        if new == previous:
            continue
        if len(new) > DOMAIN_LIMIT:
            raise Unsupported("could not infer a small finite field domain")
        fields[update.variable] = new
        for dependent in watchers[update.variable]:
            if dependent not in pending:
                pending.add(dependent)
                queue.append(dependent)
    for var, values in fields.items():
        if len(values) != len({value for _, value in values}):
            raise Unsupported(f"ambiguous scalar types for {var[1]}")
    return fields


def _order(fields: dict[Var, set[Atom]], rules: list[Rule], inv_reads: list[set[Var]]) -> list[Var]:
    order = list(fields)
    active = {field for field in order if len(fields[field]) > 1}
    if len(active) >= 128:
        return order
    index = {field: i for i, field in enumerate(order)}
    pairs: dict[Var, dict[Var, float]] = defaultdict(lambda: defaultdict(float))
    for fields_read, weight in [
        *((rule.reads, 1.0) for rule in rules),
        *((reads, 0.1) for reads in inv_reads),
    ]:
        touched = sorted(active & fields_read, key=index.__getitem__)
        for a in touched:
            for b in touched:
                if a != b:
                    pairs[a][b] += weight / max(1, len(touched) - 1)
    result = []
    weight_by_field = {field: sum(pairs[field].values()) for field in active}
    while active:
        recent = list(reversed(result[-8:]))
        pick = max(
            active,
            key=lambda a: (
                sum(pairs[a].get(b, 0) / (i + 1) for i, b in enumerate(recent)),
                weight_by_field[a],
                -index[a],
            ),
        )
        active.remove(pick)
        result.append(pick)
    return result + [field for field in order if field not in weight_by_field]


def _atom_order(item: Atom) -> tuple:
    kind, value = item
    if isinstance(value, Enum):
        return kind.__qualname__, value.name
    return kind.__qualname__, value


@dataclass
class Transition:
    action: Action
    entered: int
    defects: dict[Code, int]
    overflow: int
    gate: int
    parts: dict[Var, tuple[int, set[int]]]


@dataclass
class Witness:
    number: int
    trace: list[str]
    context: dict


class Graph:
    def __init__(
        self,
        library: Any,
        spec: Spec,
        roots: list[dict],
        numbers: list[int],
        inert: frozenset[int],
        variables: frozenset[Var] | None = None,
    ) -> None:
        deadline = monotonic() + TIME_LIMIT
        self.spec, self.roots, self.numbers = spec, roots, numbers
        self.state_count: int | None = None
        self.summary: Any = None
        self.used = False  # an earlier check has filled part of the arena
        self.excluded: dict[str, str] = {}
        self.invariants: dict[int, tuple[int, int, int]] = {}
        slots = tuple(dict.fromkeys(key for root in roots for key in root))
        if any(root.keys() != roots[0].keys() for root in roots):
            raise Unsupported("variable singleton presence")
        self.present_keys = frozenset(slots)
        states = set(spec.entities)
        locks: dict[type, list[str]] = defaultdict(list)
        for lc in spec.lifecycles:
            if lc.terminal:
                locks[lc.entity_cls].append(lc.field_name)
        selected = set(variables or ())
        rules = []
        for action in spec.actions:
            foreign = {
                ref.entity_cls.__name__
                for pred in action.pre
                for ref in _collect_field_refs(pred)
                if ref.entity_cls not in states
            }
            if foreign:
                self.excluded[action.id] = (
                    f"preconditions reference {', '.join(sorted(foreign))}, which is "
                    "not part of the explored state (event payloads are outside the engine's "
                    "state model)"
                )
                continue
            reads, lock_reads = _action_vars(action, locks)
            reads |= lock_reads
            selected.update(reads)
            plan = build_plan(action, spec.lifecycles)
            if any(not plain for _, plain in plan.copy_types.values()):
                raise Unsupported("custom entity copy behaviour")
            rules.append(Rule(action, _updates(action), reads, plan))
        inv_reads = []
        for inv in spec.invariants:
            reads = set()
            _pred_vars(inv.expression, reads)
            inv_reads.append(reads)
            selected.update(reads)
        selected.update(
            (key, PRESENT) for key, _ in tuple(selected) if isinstance(key, InstanceRef)
        )
        declared = [
            (key, name)
            for key in slots
            for name in (
                *((PRESENT,) if isinstance(key, InstanceRef) else ()),
                *all_fields(_entity_cls(key)),
            )
        ]
        variables_ordered = [var for var in declared if variables is None or var in selected]
        for key in {key for key, _ in variables_ordered}:
            cls = _entity_cls(key)
            if not _has_plain_copy(cls) or cls in dispatch_table:
                raise Unsupported("custom entity snapshot behaviour")
        for rule in rules:
            for update in rule.updates:
                _validate_constraint(update.constraint)
        for lc in spec.lifecycles:
            for value in (
                *lc.terminal,
                *lc.transitions,
                *(v for values in lc.transitions.values() for v in values),
            ):
                atom(value)
        fields = _domains(variables_ordered, roots, rules)
        order = list(fields) if len(spec.scopes) >= 3 else _order(fields, rules, inv_reads)
        self.atoms = {var: tuple(sorted(fields[var], key=_atom_order)) for var in order}
        self.levels = {}
        position = 0
        for var, values in self.atoms.items():
            width = (len(values) - 1).bit_length()
            self.levels[var] = tuple(range(position, position + width))
            position += width
        self.bdd = bdd = BDD(library, position, deadline=deadline)
        self.future: dict[Var, tuple[int, ...]] = {}
        self.current: dict[Var, tuple[int, ...]] = {}
        self.fields: dict[Var, Values] = {}
        for var, values in self.atoms.items():
            levels = self.levels[var]
            self.current[var] = current = tuple(bdd.var(2 * bit) for bit in levels)
            self.future[var] = tuple(bdd.var(2 * bit + 1) for bit in levels)
            self.fields[var] = {value: bdd.cube(current, i) for i, value in enumerate(values)}
        self.circuits = Circuits(bdd, self.fields, self.present_keys)
        self.legal = bdd.all(
            bdd.any((applies ^ 1, yes))
            for applies, yes, _ in (self.invariant(inv) for inv in spec.invariants)
        )
        self.transitions = [self._compile(rule) for rule in rules]
        self.raw_events = self._events()
        self.root_codes = [self.encode(root) for root in roots]
        self.root_set = bdd.any(self.root_codes)
        self.good_roots = bdd.both(
            self.legal, bdd.any(code for i, code in enumerate(self.root_codes) if i not in inert)
        )
        self.events = self.raw_events
        self.reached = self._reach(bool(inert), constrained=len(spec.scopes) >= 3)
        self.sources = bdd.both(self.reached, self.legal)
        # Slice-external illegal roots are retained and cannot emit edges. If
        # independently reached from a legal root, stock still treats them as inert.
        self.inert = bdd.any(self.root_codes[i] for i in inert)
        if self.inert:
            self.sources = bdd.both(self.sources, self.inert ^ 1)
        if any(bdd.both(self.sources, rule.overflow) for rule in self.transitions):
            raise Unsupported("reachable value lies outside the inferred encoding")
        bdd.ensure()

    def invariant(self, invariant: Invariant) -> tuple[int, int, int]:
        bdd = self.bdd
        if id(invariant) not in self.invariants:
            predicate = invariant.expression
            applies = self.circuits.applicable(predicate)
            yes, no = self.circuits.predicate(predicate)
            self.invariants[id(invariant)] = applies, yes, no
            bdd.ensure()
        return self.invariants[id(invariant)]

    def _compile(self, rule: Rule) -> Transition:
        c, bdd = self.circuits, self.bdd
        action, plan = rule.action, rule.plan
        gate = 1
        defects: dict[Code, int] = {}

        def require(test: int, code: Code) -> None:
            nonlocal gate
            bad = bdd.both(gate, test ^ 1)
            if bad:
                defects[code] = bdd.either(defects.get(code, 0), bad)
            gate = bdd.both(gate, test)

        for predicate, keys, _ in plan.guards:
            if not keys <= self.present_keys:
                gate = 0
                break
            yes, no = c.predicate(predicate)
            require(bdd.either(yes, no), Code.EVALUATION_ERROR)
            gate = bdd.both(gate, yes)
        gate = bdd.all(
            (
                gate,
                *(c.present(target) for target in (*plan.touched, *plan.deletes)),
                *(c.present(target) ^ 1 for target, _ in plan.creates),
            )
        )
        for lc in self.spec.lifecycles:
            if lc.terminal:
                for target in plan.frozen:
                    if _entity_cls(target) is lc.entity_cls:
                        field = c.fields.get((target, lc.field_name), {})
                        locked = bdd.any(
                            g for (_, value), g in field.items() if value in lc.terminal
                        )
                        gate = bdd.both(gate, locked ^ 1)
        entered = gate
        if not gate:
            return Transition(action, entered, defects, 0, 0, {})

        updates = {}
        for update in rule.updates:
            key, name = update.variable
            if key not in self.present_keys:
                continue  # stock skips a singleton write when no instance exists
            raw = {} if update.expression is _MISSING else c.operand(update.expression)
            require(c.safe(raw), Code.EVALUATION_ERROR)
            updates[key, name] = (update, raw)
        post_fields = self.fields.copy()
        for var, (update, raw) in updates.items():
            values: Values = {}
            accepted = 0
            for (_, value), guard in bdd.checked(raw.items()):
                try:
                    value, valid = _constraint(update.constraint, value)
                except (ValueError, TypeError, ArithmeticError) as exc:
                    raise Unsupported("unsupported field constraint") from exc
                if valid:
                    c.put(values, atom(value), guard)
                    accepted = bdd.either(accepted, guard)
            require(accepted, Code.FIELD_CONSTRAINT)
            post_fields[var] = values
        post = Circuits(bdd, post_fields, self.present_keys)
        for lc in self.spec.lifecycles:
            for target in plan.touched:
                var = target, lc.field_name
                if _entity_cls(target) is not lc.entity_cls or var not in updates:
                    continue
                legal = 0
                for (_, old), before in bdd.checked(c.fields[var].items()):
                    for (_, new), after in post.fields[var].items():
                        if old == new or new in lc.transitions.get(old, ()):
                            legal = bdd.either(legal, bdd.both(before, after))
                require(legal, Code.UNDECLARED_LIFECYCLE_EDGE)
        for pred in action.post:
            if all(field_var(ref)[0] in self.present_keys for ref in _collect_field_refs(pred)):
                yes, no = post.predicate(pred)
                require(bdd.either(yes, no), Code.EVALUATION_ERROR)
                require(yes, Code.POSTCONDITION_VIOLATED)
        for event in action.emits:
            if isinstance(event, type):
                continue
            cls = type(event)
            if cls.__init__ is not ModelEvent.__init__ or cls.__new__ is not object.__new__:
                raise Unsupported("custom event construction")
            fields = [
                (desc, post.operand(event.__dict__.get(name)))
                for name, desc in all_fields(cls).items()
            ]
            require(bdd.all(post.safe(values) for _, values in fields), Code.EVALUATION_ERROR)
            for desc, values in fields:
                if desc.spec is not None:
                    _validate_constraint(desc.spec)
                    valid, safe = 0, 0
                    for (_, value), guard in bdd.checked(values.items()):
                        try:
                            violation = desc.spec.violation(value)
                        except (TypeError, ValueError, ArithmeticError):
                            continue
                        safe = bdd.either(safe, guard)
                        if violation is None:
                            valid = bdd.either(valid, guard)
                    require(safe, Code.EVALUATION_ERROR)
                    require(valid, Code.FIELD_CONSTRAINT)

        parts = {}
        overflow = 0
        for var in updates:
            values = post.fields[var]
            known = self.atoms[var]
            missing = bdd.any(ref for value, ref in values.items() if value not in self.fields[var])
            overflow = bdd.either(overflow, bdd.both(gate, missing))
            gate = bdd.both(gate, missing ^ 1)
            future = self.future[var]
            if not future or values == self.fields[var]:
                continue
            part = 1
            for bit, next_bit in enumerate(future):
                ones = bdd.any(
                    values.get(value, 0) for i, value in enumerate(known) if i >> bit & 1
                )
                part = bdd.both(part, bdd.ite(next_bit, ones, ones ^ 1))
            parts[var] = part, set(self.levels[var])
        bdd.ensure()
        return Transition(action, entered, defects, overflow, gate, parts)

    def _events(self, source: int = 1, keep: set[Var] | None = None) -> Any:
        bdd = self.bdd
        relations = []
        names = {}
        for rule in bdd.checked(self.transitions):
            parts = [part for var, part in rule.parts.items() if keep is None or var in keep]
            if parts:
                relation = bdd.all((source, rule.gate, *(part for part, _ in parts)))
                writes = set().union(*(bits for _, bits in parts))
                if relation:
                    names[(relation, frozenset(writes))] = rule.action
                    relations.append((relation, writes))
        events = bdd.events(relations)
        if keep is None:
            self.event_actions = [
                names[event.relation, frozenset(i for i in range(bdd.bits) if event.writes[i])]
                for event in events
            ]
        return events

    def _reach(self, has_inert: bool, *, constrained: bool) -> int:
        bdd = self.bdd
        if not has_inert and (self.legal == 1 or not constrained):
            reached = bdd.close(self.root_set, 1, self.raw_events)
            if not bdd.both(reached, self.legal ^ 1):
                return reached
        inert = bdd.both(self.root_set, self.good_roots ^ 1)
        allowed = bdd.both(self.legal, inert ^ 1)
        closed = bdd.close(self.good_roots, allowed, self.raw_events)
        outside = bdd.both(bdd.image(closed, self.raw_events), allowed ^ 1)
        reached = bdd.any((self.root_set, closed, outside))
        if bdd.both(reached, allowed ^ 1):
            self.events = self._events(allowed)
        return reached

    def encode(self, ctx: dict) -> int:
        return self.bdd.all(
            self.fields[var].get(_root_atom(ctx, var), 0) for var in reversed(self.fields)
        )

    def back(self, goal: int, support: tuple[int, ...], *, project: bool) -> tuple[int, int]:
        bdd = self.bdd
        if project and self.events is self.raw_events:
            owners = {bit: var for var, bits in self.levels.items() for bit in bits}
            keep = {owners[bit] for bit in bdd.support(*support)}
            dependencies = [
                (
                    {owners[bit] for bit in bdd.support(rule.gate)},
                    {
                        var: {owners[bit] for bit in bdd.support(part)}
                        for var, (part, _) in rule.parts.items()
                    },
                )
                for rule in self.transitions
                if rule.gate and rule.parts
            ]
            while True:
                previous = len(keep)
                for guard, updates in bdd.checked(dependencies):
                    outputs = keep & updates.keys()
                    if outputs:
                        keep.update(guard)
                        for var in outputs:
                            keep.update(updates[var])
                if previous == len(keep):
                    break
            bits = {bit for var in keep for bit in self.levels[var]}
            if len(bits) < bdd.bits:
                reached = bdd.project(self.reached, bits)
                projected_goal = bdd.project(goal, bits)
                events = self._events(keep=keep)
                return reached, bdd.close(projected_goal, reached, events, backward=True)
        return self.reached, bdd.close(goal, self.reached, self.events, backward=True)

    def witness(self, target: int, *, allowed_roots: int | None = None) -> Witness:
        bdd = self.bdd
        roots = self.root_set if allowed_roots is None else allowed_roots
        layers = [roots]
        seen = roots
        while not (end := bdd.both(layers[-1], target)):
            next_layer = bdd.both(bdd.image(layers[-1], self.events), seen ^ 1)
            if not next_layer:
                raise ReplayError("could not extract a symbolic path")
            if len(layers) >= 512:
                raise Unsupported("symbolic witness exceeds the replay limit")
            layers.append(next_layer)
            seen = bdd.either(seen, next_layer)
        point = self._cube(bdd.pick(end))
        destination = point
        # Build the same action ordering as the event array, including its
        # source legality mask when the graph is constrained.
        actions = self.event_actions
        path = []
        for layer in reversed(layers[:-1]):
            for i, action in enumerate(actions):
                pre = bdd.both(layer, bdd.image(point, self.events, backward=True, index=i))
                if pre:
                    point = self._cube(bdd.pick(pre))
                    path.append(action)
                    break
            else:
                raise ReplayError("no predecessor for a symbolic witness")
        for i, code in enumerate(self.root_codes):
            if bdd.both(point, code):
                return self._replay(i, path[::-1], destination)
        raise ReplayError("symbolic path has no initial root")

    def _cube(self, bits: tuple[int, ...]) -> int:
        return self.bdd.all(
            ref ^ (1 - bits[level])
            for var in reversed(self.current)
            for level, ref in reversed(list(zip(self.levels[var], self.current[var], strict=True)))
        )

    def replay_step(
        self,
        action: Action,
        context: dict,
        trace: list[str] | None = None,
    ) -> TransitionResult:
        try:
            return step(self.spec, action, context, trace=trace, explain=False)
        except Exception as exc:
            raise ReplayError(f"kernel could not replay {action.id}: {exc}") from exc

    def _replay(self, root: int, path: list[Action], target: int) -> Witness:
        ctx = self.roots[root]
        trace = []
        for action in path:
            self.bdd.ensure()
            if check_invariants(self.spec, ctx, "witness"):
                raise ReplayError("symbolic path expands an invariant violation")
            transition = self.replay_step(action, ctx)
            if transition.outcome is not Outcome.ACCEPTED or transition.post_context is None:
                raise ReplayError(f"kernel rejected symbolic action {action.id}")
            ctx = transition.post_context
            trace.append(action.id)
        try:
            point = self.encode(ctx)
        except Unsupported as exc:
            raise ReplayError(f"kernel replay produced an unsupported state: {exc}") from exc
        if not point or self.bdd.both(point, target) != point:
            raise ReplayError("kernel replay reached a different symbolic state")
        self.bdd.ensure()
        return Witness(self.numbers[root], trace, ctx)

    def verify_invariant(self, invariant: Invariant, witness: Witness, *, error: bool) -> None:
        if not invariant_is_applicable(invariant, witness.context):
            raise ReplayError("symbolic invariant violation was inapplicable on replay")
        try:
            holds = evaluate(invariant.expression, witness.context)
        except Exception as exc:
            if error:
                return
            raise ReplayError("symbolic invariant violation evaluated differently") from exc
        if error or holds:
            raise ReplayError("symbolic invariant violation did not replay")
