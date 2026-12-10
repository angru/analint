"""Finite field encodings, transition circuits and saturated state sets."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from copyreg import dispatch_table
from dataclasses import dataclass, field
from enum import Enum
from functools import cache, cached_property
from time import monotonic
from typing import Any
from weakref import ReferenceType, ref

from analint.models.action import Action
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.entity import _MISSING, FieldSpec, all_fields
from analint.models.event import Event as ModelEvent
from analint.models.expr import _AddExpr, _SubExpr
from analint.models.invariant import Invariant
from analint.models.predicate import Predicate, _And, _BinaryComparison, _Implies, _In
from analint.models.root import Spec
from analint.models.scope import InstanceRef, is_field_ref, is_present
from analint.reporter.base import Code
from analint.validator.engine_routes import StockTimeout, stock_deadline
from analint.validator.exploration_limits import check_roots, step_explored
from analint.validator.exploration_work import measure_stage
from analint.validator.explorer import action_exclusion, decode_state, explore
from analint.validator.kernel import Outcome, TransitionResult, _has_plain_copy, _Plan, build_plan
from analint.validator.rule_checker import evaluate
from analint.validator.slicing import (
    PRESENT,
    SliceAnalysis,
    Var,
    _action_vars,
    _action_writes,
    _entity_cls,
    _operand_vars,
    _pred_vars,
    _Unsliceable,
)
from analint.validator.state_checks import invariant_is_applicable
from analint.validator.structural import _collect_field_refs

from .circuits import (
    COMPARE,
    DOMAIN_LIMIT,
    Atom,
    Circuits,
    DomainTooWide,
    TooManyPairs,
    Values,
    _pairs,
    abstract,
    atom,
    field_var,
)
from .native import BDD, LimitReached, ReplayError, RouteDeadline, Unsupported

INFERENCE_SECONDS = 1.5


class DomainInferenceTimeout(Unsupported):
    """Finite-domain inference ran out of time."""


def _domain_width(var: Var, count: int) -> DomainTooWide:
    return DomainTooWide(
        f"could not infer a small finite domain for {var[1]} on {_entity_cls(var[0]).__name__}: "
        f"{count:,} atoms exceeds the {DOMAIN_LIMIT:,}-atom limit"
    )


@dataclass
class Update:
    variable: Var
    expression: Any
    constraint: FieldSpec | None = None
    absent: bool = False
    reads: frozenset[Var] = frozenset()
    domains: dict[tuple, set[Atom]] = field(default_factory=dict)


@dataclass
class Rule:
    action: Action
    updates: list[Update]
    reads: set[Var]
    plan: _Plan
    state_limits: tuple[Predicate, ...]
    circuit_reads: tuple[Var, ...]
    circuits: dict[tuple, ReferenceType[Graph]] = field(default_factory=dict)


class GraphRules:
    """Lower each action once for the graph builds in a check run."""

    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        self.states = set(spec.entities)
        self.locks: dict[type, list[str]] = defaultdict(list)
        for lc in spec.lifecycles:
            if lc.terminal:
                self.locks[lc.entity_cls].append(lc.field_name)
        self.state_reads: list[tuple[Predicate, set[Var] | None]] = []
        for pred in spec.explore_states:
            reads: set[Var] = set()
            try:
                _pred_vars(pred, reads)
            except _Unsliceable:
                self.state_reads.append((pred, None))
            else:
                self.state_reads.append((pred, reads))
        self.rules: dict[int, Rule | str] = {}
        self.domains: dict[tuple, dict[Var, set[Atom]]] = {}
        self.closures: dict[tuple, ReferenceType[Graph]] = {}

    @cached_property
    def writes(self) -> set[Var] | None:
        try:
            return set().union(*(_action_writes(action) for action in self.spec.actions))
        except _Unsliceable:
            return None

    def rule(self, action: Action) -> Rule | str:
        key = id(action)
        if key not in self.rules:
            if reason := action_exclusion(action, self.states):
                self.rules[key] = reason
            else:
                reads, lock_reads = _action_vars(action, self.locks)
                plan = build_plan(action, self.spec.lifecycles)
                if any(not plain for _, plain in plan.copy_types.values()):
                    raise Unsupported("custom entity copy behaviour")
                updates = _updates(action)
                for update in updates:
                    _validate_constraint(update.constraint)
                    deps: set[Var] = set()
                    if update.expression is not _MISSING:
                        _operand_vars(update.expression, deps)
                    update.reads = frozenset(deps)
                writes = _action_writes(action)
                changed = tuple(
                    pred for pred, uses in self.state_reads if uses is None or uses & writes
                )
                reads |= lock_reads
                circuit_reads = reads.union(
                    *(uses for pred, uses in self.state_reads if uses is not None and uses & writes)
                )
                circuit_reads.update(
                    (slot, PRESENT)
                    for slot, _ in tuple(circuit_reads)
                    if isinstance(slot, InstanceRef)
                )
                self.rules[key] = Rule(action, updates, reads, plan, changed, tuple(circuit_reads))
        return self.rules[key]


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
    """Lower simultaneous field and presence writes for the symbolic backends."""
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
        elif not isinstance(effect, (Create, Delete)):
            raise Unsupported(f"unsupported effect {type(effect).__name__}")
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
    for pred in guards:
        check()
        if type(pred) not in COMPARE:
            continue
        left, right = pred.left, pred.right
        left_field, right_field = is_field_ref(left), is_field_ref(right)
        if left_field == right_field:
            continue
        field, value = (left, right) if left_field else (right, left)
        var = field_var(field)
        if var not in fields:
            continue
        try:
            constant = atom(value)[1]
        except Unsupported:
            continue
        keep = set()
        for candidate in fields[var]:
            try:
                a, b = (candidate[1], constant) if left_field else (constant, candidate[1])
                if COMPARE[type(pred)](a, b):
                    keep.add(candidate)
            except (TypeError, ValueError, ArithmeticError):
                continue
        fields[var] = keep
    return fields


def _limit_terms(
    limits: list[Predicate], check: Callable[[], None]
) -> Iterator[_BinaryComparison | _In]:
    for pred in limits:
        check()
        if isinstance(pred, _And):
            yield from _limit_terms(pred.exprs, check)
        elif isinstance(pred, _Implies) and isinstance(pred.left, _BinaryComparison):
            # Parameter binding can make the antecedent a constant comparison.
            condition = pred.left
            compare = COMPARE.get(type(condition))
            reads: set[Var] = set()
            _pred_vars(condition, reads)
            if compare is None or reads:
                continue
            try:
                left = abstract(condition.left, {}, check)
                right = abstract(condition.right, {}, check)
                outcomes = set(_pairs(left, right, compare, check))
            except DomainInferenceTimeout:
                raise
            except Unsupported:
                continue
            if outcomes == {atom(True)}:
                yield from _limit_terms([pred.right], check)
        elif isinstance(pred, _In) or (
            isinstance(pred, _BinaryComparison) and type(pred) in COMPARE
        ):
            yield pred


LocalLimits = dict[Var, list[Callable[[Atom], bool]]]


def _limit_test(
    var: Var, pred: _BinaryComparison | _In, operands: list[Any], check: Callable[[], None]
) -> Callable[[Atom], bool]:
    @cache
    def test(candidate: Atom) -> bool:
        if isinstance(var[0], InstanceRef) and candidate == atom(None):
            # The encoding also uses None for an absent slot.
            return True
        try:
            values = [abstract(operand, {var: {candidate}}, check) for operand in operands]
            if isinstance(pred, _In):
                members = {value for items in values[1:] for _, value in items}
                return any(value in members for _, value in values[0])
            left, right = values
            return atom(True) in _pairs(left, right, COMPARE[type(pred)], check)
        except (TypeError, ValueError, ArithmeticError):
            return False

    return test


def _local_limits(limits: list[Predicate], check: Callable[[], None]) -> LocalLimits:
    """Extract necessary tests that constrain a single field."""
    local: LocalLimits = defaultdict(list)
    for pred in _limit_terms(limits, check):
        if isinstance(pred, _In):
            operands = [pred.operand, *pred.values]
        else:
            operands = [pred.left, pred.right]
        reads: set[Var] = set()
        for operand in operands:
            _operand_vars(operand, reads)
        value_reads = {var for var in reads if var[1] != PRESENT}
        if len(value_reads) == 1:
            var = next(iter(value_reads))
            if reads <= {var, (var[0], PRESENT)}:
                local[var].append(_limit_test(var, pred, operands, check))
    return local


def _limit_values(
    var: Var, candidates: set[Atom], limits: LocalLimits, check: Callable[[], None]
) -> set[Atom]:
    for test in limits.get(var, ()):
        check()
        try:
            candidates = {candidate for candidate in candidates if test(candidate)}
        except DomainInferenceTimeout:
            raise
        except Unsupported:
            # The exact circuit can still decide a limit unsupported by this hint.
            continue
    return candidates


def _root_atom(ctx: dict, var: Var) -> Atom:
    key, name = var
    if name == PRESENT:
        return atom(is_present(ctx, key))
    value = ctx[key].__dict__.get(name) if key in ctx else None
    return atom(value)


def _update_domain(
    update: Update,
    operands: dict[Var, set[Atom]],
    state_bounds: LocalLimits,
    check: Callable[[], None],
    fixed: dict[Var, Atom],
    select_arm: Callable[[_If], int | None],
) -> set[Atom]:
    # Small operand domains commonly recur across slices. Limit each update's
    # memo so wide or gradually growing domains stay local to their build.
    bounded = update.variable in state_bounds
    key = None
    if sum(map(len, operands.values())) <= 32:
        # Guard narrowing can make a writable input look like a fixed fact.
        key = (
            bounded,
            frozenset((var, frozenset(values)) for var, values in operands.items()),
            frozenset((var, fixed[var]) for var in operands.keys() & fixed.keys()),
        )
        if key in update.domains:
            return update.domains[key]
    # Size state variables from admitted values. The transition circuit
    # computes the wider set of temporary post-state values independently.
    values = abstract(
        update.expression, operands, check, allow_wide_result=bounded, select_arm=select_arm
    )
    candidates = set()
    for _, value in values:
        try:
            value, valid = _constraint(update.constraint, value)
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise Unsupported("unsupported field constraint") from exc
        if valid:
            candidates.add(atom(value))
    candidates = _limit_values(update.variable, candidates, state_bounds, check)
    if key is not None and len(candidates) <= 64 and len(update.domains) < 32:
        update.domains[key] = candidates
    return candidates


def _is_translation(update: Update, fixed: dict[Var, Atom]) -> bool:
    expression = update.expression
    if not isinstance(expression, (_AddExpr, _SubExpr)):
        return False
    left, right = expression.left, expression.right
    if not is_field_ref(left) or field_var(left) != update.variable:
        return False
    if is_field_ref(right):
        return fixed.get(field_var(right), (type(None), None))[0] is int
    return type(right) is int


def _domains(
    library: Any,
    variables: list[Var],
    roots: list[dict],
    rules: list[Rule],
    spec: Spec,
    writes: set[Var] | None,
    memo: dict[tuple, dict[Var, set[Atom]]],
    *,
    check_deadline: float | None = None,
) -> dict[Var, set[Atom]]:
    deadline = monotonic() + INFERENCE_SECONDS
    subject = "root domains"

    def check() -> None:
        now = monotonic()
        if check_deadline is not None and check_deadline < deadline and now >= check_deadline:
            raise RouteDeadline(f"BDD check deadline reached during inference for {subject}")
        if now >= deadline:
            raise DomainInferenceTimeout(
                f"finite domain inference timed out for {subject} ({INFERENCE_SECONDS:g} s limit)"
            )

    fields: dict[Var, set[Atom]] = {}
    for var in variables:
        subject = f"{_entity_cls(var[0]).__name__}.{var[1]}"
        check()
        fields[var] = {_root_atom(root, var) for root in roots}
        if len(fields[var]) > DOMAIN_LIMIT:
            raise _domain_width(var, len(fields[var]))
    writers = [rule for rule in rules if rule.updates]
    outputs = {update.variable for rule in writers for update in rule.updates}
    dependencies = outputs.union(*(rule.circuit_reads for rule in writers))
    key = (
        tuple(id(rule.action) for rule in writers),
        frozenset(roots[0]),
        frozenset((var, frozenset(fields[var])) for var in dependencies if var in fields),
    )
    fixed = {
        var: next(iter(values))
        for var, values in fields.items()
        if writes is not None and var not in writes and len(values) == 1
    }
    constants: Circuits | None = None

    @cache
    def select_arm(node: _If) -> int | None:
        nonlocal constants
        if writes is None:
            return None
        condition = node.condition
        reads: set[Var] = set()
        walk = _pred_vars if isinstance(condition, Predicate) else _operand_vars
        walk(condition, reads)
        if not reads <= fixed.keys():
            return None
        try:
            if constants is None:
                # Constant masks let inference use the exact transition condition compiler.
                bdd = BDD(library, 0, deadline=min(deadline, check_deadline or deadline))
                constants = Circuits(
                    bdd, {var: {value: 1} for var, value in fixed.items()}, frozenset(roots[0])
                )
            masks = constants.condition(condition)
            constants.bdd.ensure()
        except Unsupported:
            check()
            return None
        if masks == (1, 0):
            return 0
        if masks == (0, 1):
            return 1
        return None

    subject = "exploration state limits"
    state_bounds = _local_limits(spec.explore_states, check)
    jobs = []
    related = set()
    for rule in writers:
        subject = rule.action.id
        source_bounds = _local_limits(rule.action.explore_pre, check)
        jobs.extend(
            (rule, update, source_bounds, _is_translation(update, fixed)) for update in rule.updates
        )
        related.update(
            update.variable
            for update in rule.updates
            if len(rule.updates) > 1 or update.reads - {update.variable}
        )
    watchers: dict[Var, list[int]] = defaultdict(list)
    for i, (_, update, _, _) in enumerate(jobs):
        check()
        if update.variable not in fields:
            raise Unsupported("an effect changes the state layout")
        for var in update.reads & fields.keys():
            watchers[var].append(i)
        # A guard can grow the allowed subset only when an operand grows.

    def propagate(seeds: dict[Var, set[Atom]]) -> tuple[Var, DomainTooWide] | None:
        nonlocal subject
        pending = set(range(len(jobs)))
        queue = deque(range(len(jobs)))
        while queue:
            check()
            i = queue.popleft()
            pending.remove(i)
            rule, update, source_bounds, translation = jobs[i]
            var = update.variable
            if var in seeds or update.expression is _MISSING:
                continue
            previous = fields[var]
            subject = f"{_entity_cls(var[0]).__name__}.{var[1]} in action {rule.action.id}"
            # A translation distributes over union. Close it over each frontier
            # once, keeping the exact atoms of every lattice and any holes.
            close = translation and all(kind is int for kind, _ in previous)
            inputs = {dep: fields[dep] for dep in update.reads if dep in fields}
            new = previous.copy()
            try:
                while True:
                    operands = _narrow(inputs.copy(), rule.action.pre, check)
                    for dep in source_bounds.keys() & operands.keys():
                        operands[dep] = _limit_values(dep, operands[dep], source_bounds, check)
                    candidates = _update_domain(
                        update, operands, state_bounds, check, fixed, select_arm
                    )
                    frontier = candidates - new
                    new.update(frontier)
                    if len(new) > DOMAIN_LIMIT:
                        return var, _domain_width(var, len(new))
                    if not close or not frontier or any(kind is not int for kind, _ in frontier):
                        break
                    inputs[var] = frontier
            except DomainTooWide as exc:
                return var, DomainTooWide(f"{subject}: {exc}")
            except TooManyPairs as exc:
                raise TooManyPairs(f"{subject}, {update.expression!r}: {exc}") from exc
            if new == previous:
                continue
            fields[var] = new
            for dependent in watchers[var]:
                if dependent == i and close and not frontier:
                    continue
                if dependent not in pending:
                    pending.add(dependent)
                    queue.append(dependent)
        return None

    initial_fields = fields.copy()
    seeds: dict[Var, set[Atom]] = {}
    analysis = None
    while key not in memo and (failure := propagate(seeds)):
        var, error = failure
        if var not in related or not all(kind is int for kind, _ in initial_fields[var]):
            raise error
        if analysis is None:
            analysis = SliceAnalysis(spec)
        subject = f"correlated search for {_entity_cls(var[0]).__name__}.{var[1]}"
        piece = analysis.domain_slice(var)
        if piece.vars is None:
            raise error
        projected_roots, numbers = analysis.project_roots(piece, roots)
        # A complete projected search preserves correlations lost by independent
        # value sets. The full BDD still certifies that no reachable edge overflows.
        token = stock_deadline.set(min(deadline, check_deadline or deadline))
        try:
            probe = explore(
                analysis.sliced_spec(piece),
                projected_roots,
                DOMAIN_LIMIT + 1,
                root_numbers=numbers,
                store_edges=False,
                projection=piece.vars,
            )
        except StockTimeout:
            check()
            raise error from None
        finally:
            stock_deadline.reset(token)
        if probe.capped:
            raise error
        seeds[var] = {_root_atom(decode_state(key), var) for key in probe.keys} | initial_fields[
            var
        ]
        if len(seeds[var]) > DOMAIN_LIMIT:
            raise error
        fields = initial_fields | seeds
    if key in memo:
        fields.update(memo[key])
    for var, values in fields.items():
        if len(values) != len({value for _, value in values}):
            raise Unsupported(f"ambiguous scalar types for {var[1]}")
    if not seeds and key not in memo:
        # With the same writers and input domains, extra read-only fields
        # cannot change inference. A correlated stock probe depends on more.
        if len(memo) >= 32:
            del memo[next(iter(memo))]
        memo[key] = {var: fields[var] for var in outputs}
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
    post: Circuits | None = None


@dataclass
class Witness:
    number: int
    trace: list[str]
    context: dict


class ClosureImportLimit(LimitReached):
    """A fresh arena can still try saturation after a closure import stalls."""


class Graph:
    def __init__(
        self,
        library: Any,
        spec: Spec,
        roots: list[dict],
        numbers: list[int],
        variables: frozenset[Var] | None = None,
        *,
        deadline: float | None = None,
        prepared: GraphRules | None = None,
        reuse_closure: bool = True,
    ) -> None:
        started = monotonic()
        _, root_error = check_roots(spec, roots)
        if root_error is not None:
            raise Unsupported(root_error)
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
        prepared = prepared if prepared is not None else GraphRules(spec)
        selected = set(variables or ())
        rules = []
        self.plans: dict[int, _Plan] = {}
        for action in spec.actions:
            rule = prepared.rule(action)
            if isinstance(rule, str):
                self.excluded[action.id] = rule
                continue
            selected.update(rule.reads)
            rules.append(rule)
            self.plans[id(action)] = rule.plan
        inv_reads = []
        for inv in spec.invariants:
            reads = set()
            _pred_vars(inv.expression, reads)
            inv_reads.append(reads)
            selected.update(reads)
        for pred in spec.explore_states:
            _pred_vars(pred, selected)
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
        for lc in spec.lifecycles:
            for value in (
                *lc.terminal,
                *lc.transitions,
                *(v for values in lc.transitions.values() for v in values),
            ):
                atom(value)
        with measure_stage("domain_inference", "bdd"):
            fields = _domains(
                library,
                variables_ordered,
                roots,
                rules,
                spec,
                prepared.writes,
                prepared.domains,
                check_deadline=deadline,
            )
        order = list(fields) if len(spec.scopes) >= 3 else _order(fields, rules, inv_reads)
        self.atoms = {var: tuple(sorted(fields[var], key=_atom_order)) for var in order}
        widths = {var: (len(values) - 1).bit_length() for var, values in self.atoms.items()}
        wide = [var for var in order if widths[var] >= 5 and all(k is int for k, _ in fields[var])]
        wide_set = set(wide)
        # Interleave equal-significance bits of wide integer fields so joint
        # arithmetic relations need fewer distinct BDD subgraphs.
        bits = []
        for var in order:
            if wide and var == wide[0]:
                bits.extend(
                    (field, bit)
                    for bit in range(max(widths[field] for field in wide))
                    for field in wide
                    if bit < widths[field]
                )
            elif var not in wide_set:
                bits.extend((var, bit) for bit in range(widths[var]))
        positions = {item: i for i, item in enumerate(bits)}
        self.levels = {
            var: tuple(positions[var, bit] for bit in range(widths[var])) for var in order
        }
        position = len(bits)
        logical_levels = tuple(level for levels in self.levels.values() for level in levels)
        self.witness_levels = logical_levels if logical_levels != tuple(range(position)) else ()
        large_domains = sum(width >= 7 for width in widths.values()) >= 2
        self.bdd = bdd = BDD(
            library, position, deadline=deadline, started=started, wide=large_domains
        )
        self.future: dict[Var, tuple[int, ...]] = {}
        self.current: dict[Var, tuple[int, ...]] = {}
        self.fields: dict[Var, Values] = {}
        for var, values in self.atoms.items():
            levels = self.levels[var]
            self.current[var] = current = tuple(bdd.var(2 * bit) for bit in levels)
            self.future[var] = tuple(bdd.var(2 * bit + 1) for bit in levels)
            self.fields[var] = {value: bdd.cube(current, i) for i, value in enumerate(values)}
        self.circuits = Circuits(bdd, self.fields, self.present_keys)
        self.transitions = []
        self.by_action: dict[int, Transition] = {}
        imports: dict[Graph, tuple[int, Any]] = {}
        signatures = []
        for rule in rules:
            signature = tuple(self.atoms.get(var) for var in rule.circuit_reads)
            source_ref = rule.circuits.get(signature)
            source = source_ref() if source_ref is not None else None
            transition = (
                self._compile(rule) if source is None else self._import(rule, source, imports)
            )
            self.transitions.append(transition)
            self.by_action[id(rule.action)] = transition
            signatures.append(signature)
        self.events = self._events()
        self.trace_events = None
        self.root_codes = [self.encode(root) for root in roots]
        self.root_set = bdd.any(self.root_codes)
        # Rules without a forward event can change diagnostics or coverage,
        # but cannot change the forward closure. Keep their local circuits.
        active = {var: self.atoms[var] for var, levels in self.levels.items() if levels}
        closure_key = (
            self.present_keys,
            frozenset(active.items()),
            frozenset(frozenset((var, _root_atom(root, var)) for var in active) for root in roots),
            tuple(
                (id(rule.action), signature)
                for rule, signature, transition in zip(
                    rules, signatures, self.transitions, strict=True
                )
                if transition.gate and transition.parts
            ),
        )
        source_ref = prepared.closures.get(closure_key)
        source = source_ref() if reuse_closure and source_ref is not None else None
        if source is not None:
            with measure_stage("closure_cache_hit", "bdd"):
                try:
                    self.reached = self._import_refs(source, imports, [source.reached])[0]
                except RouteDeadline:
                    raise
                except LimitReached as exc:
                    raise ClosureImportLimit(str(exc)) from exc
        else:
            with measure_stage("solve", "bdd"):
                self.reached = bdd.close(self.root_set, 1, self.events)
        overflow = any(bdd.both(self.reached, rule.overflow) for rule in self.transitions)
        bdd.ensure()
        if overflow:
            raise Unsupported("reachable value lies outside the inferred encoding")
        # Keep ownership with the arena cache. A dead weak reference must
        # never keep the encoding or the native arena alive.
        if len(prepared.closures) >= 32 and closure_key not in prepared.closures:
            del prepared.closures[next(iter(prepared.closures))]
        prepared.closures[closure_key] = ref(self)
        for rule, signature in zip(rules, signatures, strict=True):
            if len(rule.circuits) >= 8 and signature not in rule.circuits:
                del rule.circuits[next(iter(rule.circuits))]
            rule.circuits[signature] = ref(self)

    def _import(
        self, rule: Rule, source: Graph, imports: dict[Graph, tuple[int, Any]]
    ) -> Transition:
        transition = source.by_action[id(rule.action)]
        changed = {}
        if transition.post is not None:
            changed = {
                update.variable: transition.post.fields[update.variable]
                for update in rule.updates
                if update.variable[0] in source.present_keys
            }
        refs = self._import_refs(
            source,
            imports,
            [
                transition.entered,
                transition.overflow,
                transition.gate,
                *transition.defects.values(),
                *(part for part, _ in transition.parts.values()),
                *(guard for values in changed.values() for guard in values.values()),
            ],
        )
        masks = iter(refs)
        entered, overflow, gate = next(masks), next(masks), next(masks)
        defects = {code: next(masks) for code in transition.defects}
        parts = {var: (next(masks), set(self.levels[var])) for var in transition.parts}
        post = None
        if transition.post is not None:
            fields = self.fields | {
                var: {value: next(masks) for value in values} for var, values in changed.items()
            }
            post = Circuits(self.bdd, fields, self.present_keys, previous=self.circuits)
        return Transition(rule.action, entered, defects, overflow, gate, parts, post)

    def _import_refs(
        self, source: Graph, imports: dict[Graph, tuple[int, Any]], refs: list[int]
    ) -> list[int]:
        if source not in imports:
            levels = {
                old: new
                for var, old_bits in source.levels.items()
                if source.atoms[var] == self.atoms.get(var)
                for old, new in zip(old_bits, self.levels[var], strict=True)
            }
            imports[source] = len(imports), source.bdd.level_map(levels)
        importer, levels = imports[source]
        return self.bdd.import_refs(source.bdd, levels, importer, refs)

    def invariant(self, invariant: Invariant) -> tuple[int, int, int]:
        bdd = self.bdd
        if id(invariant) not in self.invariants:
            predicate = invariant.expression
            applies = self.circuits.applicable(predicate)
            yes, no = self.circuits.predicate(predicate)
            self.invariants[id(invariant)] = applies, yes, no
            bdd.ensure()
        return self.invariants[id(invariant)]

    def proves_with_event_effects(self, invariant: Invariant, deadline: float | None) -> bool:
        actions = []
        event_writes: set[Var] = set()
        for action in self.spec.actions:
            if action.id in self.excluded:
                event_writes.update(_action_writes(action))
                for update in _updates(action):
                    reads: set[Var] = set()
                    if update.expression is not _MISSING:
                        _operand_vars(update.expression, reads)
                    if any(issubclass(_entity_cls(key), ModelEvent) for key, _ in reads):
                        return False
                # Every admitted concrete edge is covered by the same effects
                # with the explicit guards and post-transition checks removed.
                action = action.model_copy(
                    update={"pre": [], "explore_pre": [], "post": [], "emits": [], "ensures": []}
                )
            actions.append(action)

        # Limits unaffected by event effects still hold after each such
        # edge. Drop the others so admission cannot hide an unsafe update.
        limits = []
        for predicate in self.spec.explore_states:
            reads = set()
            _pred_vars(predicate, reads)
            if reads.isdisjoint(event_writes):
                limits.append(predicate)
        proof_spec = self.spec.model_copy(
            update={"actions": actions, "invariants": [invariant], "explore_states": limits}
        )
        try:
            proof = Graph(
                self.bdd.lib,
                proof_spec,
                self.roots,
                self.numbers,
                frozenset(self.fields),
                deadline=deadline,
            )
            bdd = proof.bdd
            applies, yes, _ = proof.invariant(invariant)
            # The abstract graph can certify safety. It never supplies
            # counterexamples or transition diagnostics to the concrete check.
            bad = bdd.both(applies, yes ^ 1)
            safe = not bdd.both(proof.reached, bad)
            bdd.ensure()
            return safe
        finally:
            self.bdd.activate(deadline)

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

        for predicate, keys, prereqs, _ in plan.guards:
            if not keys <= self.present_keys:
                require(0, Code.EVALUATION_ERROR)
                break
            for slot, _ in prereqs:
                gate = bdd.both(gate, c.present(slot))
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
        post = Circuits(bdd, post_fields, self.present_keys, previous=c)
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
            if all(field_var(ref)[0] in self.present_keys for ref in _collect_field_refs(pred, {})):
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

        # Business defects above are checked even on candidates that will be cut.
        business_gate = gate
        # All roots are admitted, and symbolic transitions preserve admission.
        # As in stock, an unchanged state limit already holds at the source.
        for predicates, circuit in ((action.explore_pre, c), (rule.state_limits, post)):
            for predicate in predicates:
                yes, no = circuit.predicate(predicate)
                require(bdd.either(yes, no), Code.EXPLORATION_LIMIT_ERROR)
                gate = bdd.both(gate, yes)
        entered = bdd.both(entered, bdd.either(business_gate ^ 1, gate))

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
        return Transition(
            action, entered, defects, overflow, gate, parts, post if action.ensures else None
        )

    def _events(self, keep: set[Var] | None = None, *, witness: bool = False) -> Any:
        bdd = self.bdd
        relations = []
        names = {}
        for rule in bdd.checked(self.transitions):
            parts = [part for var, part in rule.parts.items() if keep is None or var in keep]
            if parts:
                relation = bdd.all((rule.gate, *(part for part, _ in parts)))
                if witness:
                    # Restrict the source before taking preimages so states
                    # outside the forward closure contribute no intermediate sets.
                    relation = bdd.both(relation, self.reached)
                writes = set().union(*(bits for _, bits in parts))
                if relation:
                    names[(relation, frozenset(writes))] = rule.action
                    relations.append((relation, writes))
        events = bdd.events(relations)
        if not witness and keep is None:
            self.forward_actions = names
        if witness:
            self.event_actions = []
            ranks = []
            logical_rank = {level: i for i, level in enumerate(self.witness_levels)}
            action_rank = {id(rule.action): i for i, rule in enumerate(self.transitions)}
            for event in events:
                writes = frozenset(i for i in range(bdd.bits) if event.writes[i])
                action = names[event.relation, writes]
                self.event_actions.append(action)
                if logical_rank:
                    first = min(logical_rank[bit] for bit in bdd.support(event.relation) | writes)
                    ranks.append((first, action_rank[id(action)]))
            self.witness_events = (
                sorted(range(len(events)), key=ranks.__getitem__) if ranks else range(len(events))
            )
        return events

    def encode(self, ctx: dict) -> int:
        return self.bdd.all(
            self.fields[var].get(_root_atom(ctx, var), 0) for var in reversed(self.fields)
        )

    @measure_stage("solve", "bdd")
    def back(self, goal: int, support: tuple[int, ...], *, project: bool) -> tuple[int, int]:
        bdd = self.bdd
        if project:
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

    @measure_stage("witness_extraction", "bdd")
    def witness(self, target: int, *, allowed_roots: int | None = None) -> Witness:
        bdd = self.bdd
        roots = self.root_set if allowed_roots is None else allowed_roots
        forward = [roots]
        if self.trace_events is None:
            # Images of reachable roots already obey the source restriction.
            # Avoid intersecting every event relation with the full reached set
            # when a root or a single unambiguous edge supplies the witness.
            if initial := bdd.both(roots, target):
                point = self._witness_point(initial)
                return self._replay_from(point, [], point)
            adjacent = bdd.both(bdd.image(roots, self.events), roots ^ 1)
            if meeting := bdd.both(adjacent, target):
                destination = self._witness_point(meeting)
                if found := self._one_edge_witness(roots, destination):
                    return found
            if adjacent:
                forward.append(adjacent)
            self.trace_events = self._events(witness=True)
        events = self.trace_events
        seen = bdd.any(forward)
        # A few forward layers save the broadest preimages near the roots.
        # Keep this prefix bounded so unrelated branches cannot dominate it.
        for _ in range(len(forward) - 1, 4):
            if bdd.both(forward[-1], target):
                break
            next_layer = bdd.both(bdd.image(forward[-1], events), seen ^ 1)
            bdd.ensure("witness layer expansion")
            if not next_layer:
                raise ReplayError("could not extract a symbolic path")
            forward.append(next_layer)
            seen = bdd.either(seen, next_layer)

        reverse = [target]
        seen = target
        while not (meeting := bdd.both(forward[-1], reverse[-1])):
            next_layer = bdd.both(bdd.image(reverse[-1], events, backward=True), seen ^ 1)
            bdd.ensure("witness layer expansion")
            if not next_layer:
                raise ReplayError("could not extract a symbolic path")
            reverse.append(next_layer)
            seen = bdd.either(seen, next_layer)

        middle = self._witness_point(meeting)
        source, prefix = self._walk_layers(middle, forward, backward=True)
        destination, suffix = self._walk_layers(middle, reverse, backward=False)
        return self._replay_from(source, prefix[::-1] + suffix, destination)

    def _one_edge_witness(self, roots: int, destination: int) -> Witness | None:
        bdd = self.bdd
        match = None
        for index, event in enumerate(self.events):
            sources = bdd.both(
                roots, bdd.image(destination, self.events, backward=True, index=index)
            )
            if sources:
                if match is not None:
                    # Preserve the restricted events' ordering for ties.
                    return None
                writes = frozenset(i for i in range(bdd.bits) if event.writes[i])
                match = sources, self.forward_actions[event.relation, writes]
        if match is None:
            return None
        sources, action = match
        return self._replay_from(self._witness_point(sources), [action], destination)

    def _replay_from(self, source: int, path: list[Action], target: int) -> Witness:
        for i, code in enumerate(self.root_codes):
            if self.bdd.intersects(source, code):
                return self._replay(i, path, target)
        raise ReplayError("symbolic path has no initial root")

    def _walk_layers(
        self, point: int, layers: list[int], *, backward: bool
    ) -> tuple[int, list[Action]]:
        bdd = self.bdd
        path = []
        for layer in reversed(layers[:-1]):
            for i in self.witness_events:
                adjacent = bdd.image(point, self.trace_events, index=i, backward=backward)
                if selected := bdd.both(layer, adjacent):
                    point = self._witness_point(selected)
                    path.append(self.event_actions[i])
                    break
            else:
                bdd.ensure("witness path reconstruction")
                raise ReplayError("missing edge in a symbolic witness")
        return point, path

    def _witness_point(self, states: int) -> int:
        bdd = self.bdd
        # Preserve field-order tie breaking even with interleaved BDD bits.
        for level in self.witness_levels:
            bit = bdd.var(2 * level)
            states = bdd.both(states, bit ^ 1) or bdd.both(states, bit)
        return self._cube(bdd.pick(states))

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
            return step_explored(
                self.spec, action, context, trace=trace, plan=self.plans[id(action)]
            )
        except Exception as exc:
            raise ReplayError(f"kernel could not replay {action.id}: {exc}") from exc

    @measure_stage("witness_replay", "bdd")
    def _replay(self, root: int, path: list[Action], target: int) -> Witness:
        ctx = self.roots[root]
        trace = []
        for action in path:
            self.bdd.ensure()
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
