from __future__ import annotations

import ast
import builtins
import sys
import types
import typing
from collections.abc import Iterable, Sequence
from enum import Enum
from typing import Any

from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import Entity, FieldDescriptor, all_fields
from analint.models.event import Event
from analint.models.expr import _AddExpr, _BinaryExpr, _FloorDivExpr, _MulExpr, _SubExpr, expr_op
from analint.models.flow import Assert, Emitted, step_action
from analint.models.key import Key
from analint.models.lookup import _Lookup
from analint.models.old import _Old
from analint.models.param import Param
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
    normalize_predicate,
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
from analint.models.root import Spec, model_nodes
from analint.models.scenario import Expect, Scenario
from analint.models.scope import (
    ContextKey,
    InstanceField,
    InstanceRef,
    context_key_label,
    field_context_key,
    instance_context_key,
    is_field_ref,
    is_present,
)
from analint.models.value import is_literal_operand
from analint.reporter.base import Code, Finding, Severity
from analint.validator.enabled import EnabledError, lower_enabled
from analint.validator.model_memo import memoized
from analint.validator.rule_checker import MissingInputError, compile_ensure, evaluate

_COPY_HOOKS = frozenset(
    {
        "__copy__",
        "__deepcopy__",
        "__reduce__",
        "__reduce_ex__",
        "__getstate__",
        "__setstate__",
        "__getnewargs__",
        "__getnewargs_ex__",
        "__new__",
        "__getattribute__",
        "__getattr__",
        "__setattr__",
        "__delattr__",
        "__class__",
        "__slots__",
    }
)


def check_entity_hooks(spec: Spec) -> list[Finding]:
    findings: list[Finding] = []
    for cls in spec.entities:
        hooks = _COPY_HOOKS.intersection(
            name for base in cls.__mro__ if base not in (Entity, object) for name in vars(base)
        )
        for hook in sorted(hooks):
            findings.append(
                Finding(
                    Severity.ERROR,
                    f"entity:{cls.__name__}",
                    f"entity '{cls.__name__}' declares or inherits unsupported state hook '{hook}'",
                    Code.ENTITY_STATE_HOOK,
                )
            )
    return findings


def check_enabled_references(spec: Spec, *extra: Predicate) -> list[Finding]:
    registered = {id(action) for action in (*spec.actions, *spec._declared_actions)}
    findings = []
    for node in model_nodes([*spec.reference_roots(), *extra]):
        if not isinstance(node, _Enabled):
            continue
        loc = f"action:{getattr(node.action, 'id', '') or '?'}"
        if isinstance(node.action, Action) and id(node.action) not in registered:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{_describe(node)} refers to an unregistered action",
                    Code.UNREGISTERED,
                )
            )
            continue
        try:
            lower_enabled(node)
        except EnabledError as exc:
            findings.append(Finding(Severity.ERROR, loc, str(exc), Code.INVALID_ENTRY))
    return findings


def validate_structural(spec: Spec) -> list[Finding]:
    findings = check_entity_hooks(spec)
    if enabled_findings := check_enabled_references(spec):
        return [*findings, *enabled_findings]

    def err(code: Code, loc: str, msg: str) -> Finding:
        return Finding(Severity.ERROR, loc, msg, code)

    def warn(code: Code, loc: str, msg: str) -> Finding:
        return Finding(Severity.WARNING, loc, msg, code)

    if not (spec.actions or spec.invariants or spec.scenarios or spec.flows or spec.queries):
        # nothing is collected from module globals any more (research/35 R5)
        findings.append(
            err(
                Code.EMPTY_MODEL,
                f"spec:{spec.id}",
                "empty model: list actions, invariants, scenarios, flows or queries "
                "in the Spec or an imported Contract",
            )
        )

    seen_contracts: set[str] = set()
    for contract in spec.imports:
        loc = f"contract:{contract.id or '?'}"
        if not contract.id:
            findings.append(err(Code.MISSING_ID, loc, "contract has no id"))
        elif contract.id in seen_contracts:
            findings.append(
                err(Code.DUPLICATE_ID, loc, f"duplicate imported contract id '{contract.id}'")
            )
        seen_contracts.add(contract.id)

    # Missing and duplicate ids
    for kind, objs in [
        ("invariant", spec.invariants),
        ("action", spec.actions),
        ("scenario", spec.scenarios),
        ("lifecycle", spec.lifecycles),
        ("flow", spec.flows),
        ("query", spec.queries),
    ]:
        seen: set[str] = set()
        for index, obj in enumerate(objs):
            if not obj.id:
                location = f"{kind}:?"
                message = (
                    f"{kind} has no id — assign it to a module-level variable or set id= explicitly"
                )
                if isinstance(obj, Scenario):
                    location = f"scenario:scenarios[{index}]"
                    label = (
                        f"scenario {obj.name!r}" if obj.name else f"scenario at scenarios[{index}]"
                    )
                    message = (
                        f"{label} has no id — assign it to a module-level variable "
                        "or pass id= explicitly for generated scenarios"
                    )
                findings.append(err(Code.MISSING_ID, location, message))
                continue
            if obj.id in seen:
                findings.append(
                    err(Code.DUPLICATE_ID, f"{kind}:{obj.id}", f"duplicate id '{obj.id}'")
                )
            seen.add(obj.id)

    # Duplicate entity class names with different identities — almost always
    # the same file imported under two module names (use relative imports)
    for kind, classes in [
        ("entity", spec.entities),
        ("event", spec.events),
    ]:
        by_name: dict[str, type] = {}
        for cls in classes:
            other = by_name.get(cls.__name__)
            if other is not None and other is not cls:
                findings.append(
                    err(
                        Code.DUPLICATE_CLASS,
                        f"{kind}:{cls.__name__}",
                        f"two different classes named '{cls.__name__}' are registered "
                        f"({other.__module__} and {cls.__module__}) — the same file is "
                        f"probably imported under two module names; use relative imports",
                    )
                )
            by_name[cls.__name__] = cls

    spec_entity_names = {e.__name__ for e in spec.entities}
    # Events are matched by class identity, not name: two classes can share a
    # __name__ (especially across composed contracts), and a checkpoint/emit
    # asserts the exact type.
    registered_events = set(spec.events)
    action_ids = {a.id for a in spec.actions}
    # Membership of an executable reference (scenario.action / flow step) is by
    # object identity: a foreign Action that merely shares a
    # registered id must not pass as registered (explicit-composition contract).
    registered_action_ids = {id(a) for a in spec.actions}

    scoped_entities: dict[type, Any] = {}
    for scope in spec.scopes:
        loc = f"scope:{scope.id or scope.entity_cls.__name__}"
        if scope.entity_cls not in spec.entities:
            findings.append(
                err(
                    Code.UNREGISTERED,
                    loc,
                    f"entity '{scope.entity_cls.__name__}' not in spec.entities",
                )
            )
        if scope.entity_cls in scoped_entities:
            findings.append(
                err(
                    Code.SCOPE_MISUSE,
                    loc,
                    f"entity '{scope.entity_cls.__name__}' has more than one Scope",
                )
            )
        scoped_entities[scope.entity_cls] = scope

    # Events: registered classes must subclass the right base
    for event_cls in spec.events:
        if not (isinstance(event_cls, type) and issubclass(event_cls, Event)):
            findings.append(
                err(
                    Code.INVALID_ENTRY,
                    f"event:{event_cls}",
                    f"'{event_cls}' does not subclass Event",
                )
            )

    # Invariants: expressions reference registered entities and existing fields
    for inv in spec.invariants:
        findings.extend(
            _check_pred_refs(
                inv.expression,
                spec.entities,
                spec.events,
                f"invariant:{inv.id}",
                spec.scopes,
            )
        )
        findings.extend(
            _check_scoped_refs(
                _collect_field_refs(inv.expression), scoped_entities, f"invariant:{inv.id}"
            )
        )

    loc = f"spec:{spec.id}.explore_states"
    for pred in spec.explore_states:
        findings.extend(_check_pred_refs(pred, spec.entities, (), loc, spec.scopes))
        findings.extend(_check_scoped_refs(_collect_field_refs(pred), scoped_entities, loc))

    for action in spec.actions:
        loc = f"action:{action.id}"

        if action.where and not action.params:
            findings.append(
                err(
                    Code.INVALID_ENTRY,
                    loc,
                    "where= only filters parameterized action bindings; "
                    "use pre= for state-dependent conditions",
                )
            )

        for pred in list(action.pre) + list(action.post):
            findings.extend(_check_pred_refs(pred, spec.entities, spec.events, loc, spec.scopes))
            findings.extend(_check_scoped_refs(_collect_field_refs(pred), scoped_entities, loc))

        for pred in action.explore_pre:
            limit_loc = f"{loc}.explore_pre"
            findings.extend(_check_pred_refs(pred, spec.entities, (), limit_loc, spec.scopes))
            findings.extend(
                _check_scoped_refs(_collect_field_refs(pred), scoped_entities, limit_loc)
            )

        for pred in action.ensures:
            findings.extend(
                _check_pred_refs(pred, spec.entities, spec.events, loc, spec.scopes, allow_old=True)
            )
            findings.extend(_check_scoped_refs(_collect_field_refs(pred), scoped_entities, loc))

        pre_safe = frozenset(_implied_pre_present(action))
        created = {
            e.target
            for e in action.effect
            if isinstance(e, Create) and isinstance(e.target, InstanceRef)
        }
        deleted = {
            e.target
            for e in action.effect
            if isinstance(e, Delete) and isinstance(e.target, InstanceRef)
        }
        post_safe = frozenset((pre_safe - deleted) | created)
        unguarded: list[InstanceField] = []
        for pred in action.pre:
            unguarded.extend(_unguarded_scoped_reads(pred, pre_safe))
        for effect in action.effect:
            if isinstance(effect, Set):
                unguarded.extend(_unguarded_operand_reads(effect.value, pre_safe))
            elif isinstance(effect, (Add, Subtract)):
                unguarded.extend(_unguarded_operand_reads(effect.amount, pre_safe))
            elif isinstance(effect, Create):
                for value in effect.fields.values():
                    unguarded.extend(_unguarded_operand_reads(value, pre_safe))
        for pred in action.post:
            unguarded.extend(_unguarded_scoped_reads(pred, post_safe))
        for emitted in action.emits:
            if not isinstance(emitted, type):
                for value in emitted.__dict__.values():
                    unguarded.extend(_unguarded_operand_reads(value, post_safe))
        seen_unguarded: set[tuple[InstanceRef, str]] = set()
        for ref in unguarded:
            if scoped_entities.get(ref.entity_cls) is not ref.instance.scope:
                continue
            marker = (ref.instance, ref.field_name)
            if marker in seen_unguarded:
                continue
            seen_unguarded.add(marker)
            findings.append(
                warn(
                    Code.SCOPE_MISUSE,
                    loc,
                    f"unguarded read of {ref!r} — require Present({ref.instance!r}) "
                    f"or target it with Set/Add/Subtract/Delete",
                )
            )

        # emits: classes or payload templates (Event instances)
        for emitted in action.emits:
            event_cls = emitted if isinstance(emitted, type) else type(emitted)
            if not issubclass(event_cls, Event):
                findings.append(
                    err(Code.INVALID_ENTRY, loc, f"emits entry '{emitted!r}' is not an Event")
                )
                continue
            if event_cls not in registered_events:
                findings.append(
                    err(
                        Code.UNREGISTERED,
                        loc,
                        f"emitted event '{event_cls.__name__}' not in spec.events",
                    )
                )
            if not isinstance(emitted, type):
                findings.extend(_check_event_template(emitted, spec.entities, loc))
                for value in emitted.__dict__.values():
                    findings.extend(_check_value_operand(value, spec.scopes, loc))
                findings.extend(
                    _check_scoped_refs(
                        [
                            ref
                            for value in emitted.__dict__.values()
                            for ref in _operand_refs(value)
                        ],
                        scoped_entities,
                        loc,
                    )
                )

        # effects: registered targets, no two facts about the same field or slot
        effect_targets: set[tuple[Any, str]] = set()
        presence_targets: set[Any] = set()  # slots a Create/Delete makes (dis)appear
        field_slots: set[Any] = set()  # slots whose fields a Set/Add/Subtract writes
        for effect in action.effect:
            if isinstance(effect, (Create, Delete)):
                target = effect.target
                if not isinstance(target, InstanceRef):
                    findings.append(
                        err(
                            Code.SCOPE_MISUSE,
                            loc,
                            f"{type(effect).__name__} target must be an InstanceRef from a "
                            f"Scope, got {target!r}",
                        )
                    )
                    continue
                if scoped_entities.get(target.entity_cls) is not target.scope:
                    findings.append(
                        err(
                            Code.UNREGISTERED,
                            loc,
                            f"{target!r} belongs to a Scope not registered in spec.scopes",
                        )
                    )
                if isinstance(effect, Create):
                    known = all_fields(target.entity_cls)
                    for value in effect.fields.values():
                        findings.extend(_check_value_operand(value, spec.scopes, loc))
                        findings.extend(
                            _check_scoped_refs(_operand_refs(value), scoped_entities, loc)
                        )
                    for name in effect.fields:
                        if name not in known:
                            findings.append(
                                err(
                                    Code.UNKNOWN_FIELD,
                                    loc,
                                    f"Create({target!r}) sets unknown field "
                                    f"'{name}' on {target.entity_cls.__name__}",
                                )
                            )
                        else:
                            findings.extend(
                                _check_value_against_field(
                                    effect.fields[name],
                                    target.entity_cls,
                                    name,
                                    loc,
                                    "Create field",
                                )
                            )
                if target in presence_targets:
                    findings.append(
                        err(
                            Code.EFFECT_CONFLICT,
                            loc,
                            f"two effects change the presence of {target!r} — effects are "
                            f"simultaneous, a slot can appear or disappear only once",
                        )
                    )
                presence_targets.add(target)
                continue
            if not isinstance(effect, (Set, Subtract, Add)):
                findings.append(
                    err(
                        Code.INVALID_ENTRY,
                        loc,
                        f"effect entry '{effect!r}' is not Set/Add/Subtract/Create/Delete",
                    )
                )
                continue
            if not is_field_ref(effect.field):
                findings.append(
                    err(Code.INVALID_ENTRY, loc, "effect field must be a field reference")
                )
                continue
            cls = effect.field.entity_cls
            if cls.__name__ not in spec_entity_names:
                findings.append(
                    err(
                        Code.UNREGISTERED,
                        loc,
                        f"effect targets entity '{cls.__name__}' not in spec.entities",
                    )
                )
            findings.extend(_check_scoped_refs([effect.field], scoped_entities, loc))
            rhs = effect.value if isinstance(effect, Set) else effect.amount
            findings.extend(_check_value_operand(rhs, spec.scopes, loc))
            findings.extend(_check_scoped_refs(_operand_refs(rhs), scoped_entities, loc))
            if isinstance(effect, Set):
                findings.extend(
                    _check_value_against_field(
                        effect.value, cls, effect.field.field_name, loc, "Set field"
                    )
                )
            elif isinstance(effect, (Add, Subtract)):
                findings.extend(_check_add_subtract_effect(effect, loc))
            field_slots.add(field_context_key(effect.field))
            target = (field_context_key(effect.field), effect.field.field_name)
            if target in effect_targets:
                findings.append(
                    err(
                        Code.EFFECT_CONFLICT,
                        loc,
                        f"two effects target '{cls.__name__}."
                        f"{effect.field.field_name}' — effects are "
                        f"simultaneous, a field can change only once",
                    )
                )
            effect_targets.add(target)

        for slot in sorted(presence_targets & field_slots, key=context_key_label):
            findings.append(
                err(
                    Code.EFFECT_CONFLICT,
                    loc,
                    f"{slot!r} is both created/deleted and modified by Set/Add/Subtract in the "
                    f"same action — these next-state facts conflict",
                )
            )

    # Scenario coverage is per family: one example for any binding of a
    # parameterized action covers the whole declaration.
    covered_families = {sc.action.family or sc.action.id for sc in spec.scenarios}
    warned_families: set[str] = set()
    for action in spec.actions:
        fam = action.family or action.id
        if fam in covered_families or fam in warned_families:
            continue
        warned_families.add(fam)
        findings.append(warn(Code.NO_SCENARIOS, f"action:{fam}", "has no scenarios"))

    # Lifecycles
    for lc in spec.lifecycles:
        loc = f"lifecycle:{lc.id or '?'}"
        if lc._entity_cls is None:
            findings.append(
                err(
                    Code.LIFECYCLE_UNATTACHED,
                    loc,
                    "lifecycle is not attached to an entity field — "
                    "declare it as the field's default value",
                )
            )
            continue
        if lc.entity_cls.__name__ not in spec_entity_names:
            findings.append(
                err(
                    Code.UNREGISTERED,
                    loc,
                    f"entity '{lc.entity_cls.__name__}' not in spec.entities",
                )
            )
        for source in lc.transitions:
            if source in lc.terminal:
                findings.append(
                    err(
                        Code.TERMINAL_TRANSITION,
                        loc,
                        f"transition out of terminal state {source!r}",
                    )
                )

    # Scenarios
    for sc in spec.scenarios:
        loc = f"scenario:{sc.id}"
        if id(sc.action) not in registered_action_ids:
            if sc.action.id in action_ids:
                findings.append(
                    err(
                        Code.STALE_REFERENCE,
                        loc,
                        f"action '{sc.action.id}' is a different object than the registered "
                        f"action with that id — reference the registered Action",
                    )
                )
            else:
                findings.append(
                    err(Code.UNREGISTERED, loc, f"action '{sc.action.id}' not in spec.actions")
                )
            continue

        snapshot_findings = _validate_given_snapshots(
            sc.given, spec, scoped_entities, loc, allow_events=True
        )
        findings.extend(snapshot_findings)
        given_keys = {
            instance_context_key(inst) for inst in sc.given if isinstance(inst, (Entity, Event))
        }
        needed = _needed_keys(sc.action)
        for key in needed:
            if key not in given_keys:
                label = repr(key) if isinstance(key, InstanceRef) else key.__name__
                findings.append(
                    warn(
                        Code.MISSING_GIVEN,
                        loc,
                        f"'{label}' referenced by the action but not in given",
                    )
                )

        # then entries: only Predicate/Emitted are checks — anything else would
        # be silently ignored at run time, which is a false-green path
        for assertion in sc.then:
            if isinstance(assertion, Predicate):
                findings.extend(
                    _check_pred_refs(
                        assertion,
                        spec.entities,
                        spec.events,
                        loc,
                        spec.scopes,
                    )
                )
                findings.extend(
                    _check_scoped_refs(_collect_field_refs(assertion), scoped_entities, loc)
                )
            elif isinstance(assertion, Emitted):
                findings.extend(_check_emitted(assertion, loc))
            else:
                findings.append(
                    err(
                        Code.INVALID_ENTRY,
                        loc,
                        f"then entry '{assertion!r}' must be a predicate or Emitted(...)",
                    )
                )
        if not snapshot_findings:
            findings.extend(scenario_input_findings(sc))

    # The canonical initial is validated even with no queries — it is part of
    # the model, so a foreign or malformed Spec.initial is never silently dead.
    if spec.initial is not None:
        findings.extend(_validate_initial(spec.initial, spec, scoped_entities, f"spec:{spec.id}"))

    # Queries: predicates reference registered entities
    for query in spec.queries:
        loc = f"query:{query.id}"
        initial_sources = bool(query.given) + bool(query.given_any) + (query.initial is not None)
        if initial_sources > 1:
            findings.append(
                err(
                    Code.CONFLICTING_ROOTS,
                    loc,
                    "use exactly one of given=, given_any=, or initial=, not both/multiple",
                )
            )

        if query.initial is not None:
            findings.extend(_validate_initial(query.initial, spec, scoped_entities, loc))

        preds = [
            p
            for p in (
                getattr(query, "predicate", None),
                getattr(query, "goal", None),
                getattr(query, "where", None),
            )
            if p is not None
        ]
        for pred in preds:
            findings.extend(
                _check_pred_refs(
                    pred,
                    spec.entities,
                    spec.events,
                    loc,
                    spec.scopes,
                )
            )
            findings.extend(_check_scoped_refs(_collect_field_refs(pred), scoped_entities, loc))

    # Validate actions, checkpoints and the supplied state. An Assert can
    # check that state directly, before any action runs.
    for flow in spec.flows:
        loc = f"flow:{flow.id}"
        action_steps = [action for s in flow.steps if (action := step_action(s)) is not None]
        for step in action_steps:
            # Identity, not just a matching id string: the runner executes this
            # very object, so a foreign Action sharing a registered id must fail.
            if id(step) not in registered_action_ids:
                if step.id in action_ids:
                    findings.append(
                        err(
                            Code.STALE_REFERENCE,
                            loc,
                            f"step '{step.id}' is a different object than the registered "
                            f"action with that id — reference the registered Action, not a copy",
                        )
                    )
                else:
                    findings.append(
                        err(Code.UNREGISTERED, loc, f"step '{step.id}' not in spec.actions")
                    )

        for step in flow.steps:
            if isinstance(step, Assert):
                findings.extend(
                    _check_pred_refs(step.predicate, spec.entities, spec.events, loc, spec.scopes)
                )
                findings.extend(
                    _check_scoped_refs(_collect_field_refs(step.predicate), scoped_entities, loc)
                )
            elif isinstance(step, Emitted):
                errors = _check_emitted(step, loc)
                findings.extend(errors)
                if not errors and step.event_cls not in spec.events:
                    # Identity, not name: a checkpoint asserts this exact Event type.
                    findings.append(
                        err(
                            Code.UNREGISTERED,
                            loc,
                            f"Emitted event '{step.event_cls.__name__}' not in spec.events",
                        )
                    )
            elif step_action(step) is None:
                findings.append(
                    err(
                        Code.INVALID_ENTRY,
                        loc,
                        "flow steps must be an Action, Refused(Action), Assert(...) or Emitted(...)",
                    )
                )

        findings.extend(
            _validate_given_snapshots(flow.given, spec, scoped_entities, loc, allow_events=True)
        )
        if not flow.steps:
            findings.append(warn(Code.EMPTY_FLOW, loc, "flow has no steps"))

    return findings


def _check_emitted(assertion: Emitted, loc: str) -> list[Finding]:
    event_cls = assertion.event_cls
    if not (isinstance(event_cls, type) and issubclass(event_cls, Event)):
        return [
            Finding(
                Severity.ERROR,
                loc,
                f"Emitted(...) needs an Event class, got {event_cls!r}",
                Code.INVALID_ENTRY,
            )
        ]
    findings: list[Finding] = []
    fields = all_fields(event_cls)
    for field, value in assertion.payload.items():
        if field not in fields:
            message = f"Emitted({event_cls.__name__}) has no payload field '{field}'"
        elif not is_literal_operand(value):
            message = f"Emitted({event_cls.__name__}) requires a concrete value for '{field}'"
        else:
            findings.extend(
                _check_value_against_field(
                    value, event_cls, field, loc, "Emitted payload field", exact_type=True
                )
            )
            continue
        findings.append(Finding(Severity.ERROR, loc, message, Code.INVALID_ENTRY))
    return findings


@memoized
def _needed_keys(action: Action) -> set[Any]:
    """Entity/Event context keys an action's predicates and effects reference."""
    keys: set[Any] = set()
    for pred in action.pre:
        for ref in _required_field_refs(pred):
            keys.add(field_context_key(ref))
    for effect in action.effect:
        if isinstance(effect, (Set, Subtract, Add)):
            if is_field_ref(effect.field):
                keys.add(field_context_key(effect.field))
            rhs = effect.value if isinstance(effect, Set) else effect.amount
            keys.update(field_context_key(ref) for ref in _required_operand_refs(rhs))
        elif isinstance(effect, (Create, Delete)) and isinstance(effect.target, InstanceRef):
            keys.add(effect.target)
    return keys


def scenario_input_findings(scenario: Scenario) -> list[Finding]:
    """Probe lazy reads only when the given is sufficient to determine their path."""
    if scenario.expected is Expect.FAIL or not all(
        isinstance(inst, (Entity, Event)) for inst in scenario.given
    ):
        return []
    loc = f"scenario:{scenario.id}"
    action = scenario.action
    written = set()
    for effect in action.effect:
        # A presence change can alter both explicit Present tests and the
        # membership of a quantifier. Leave those post-state paths to execution.
        if not isinstance(effect, (Set, Add, Subtract)) or not is_field_ref(effect.field):
            return []
        written.add((field_context_key(effect.field), effect.field.field_name))

    context = {instance_context_key(inst): inst for inst in scenario.given}
    findings: list[Finding] = []
    for label, checks in (
        ("post", action.post),
        ("ensures", action.ensures),
        ("then", scenario.then),
    ):
        for index, pred in enumerate(checks, 1):
            if not isinstance(pred, Predicate):
                continue
            if written and any(
                (field_context_key(ref), ref.field_name) in written
                for ref in _collect_field_refs(pred)
            ):
                continue
            try:
                if label == "ensures":
                    compile_ensure(pred)(context, context)
                else:
                    evaluate(pred, context)
            except MissingInputError as exc:
                findings.append(
                    Finding(
                        Severity.WARNING,
                        loc,
                        f"{label} #{index} ({_describe(pred)}): {exc}",
                        Code.MISSING_GIVEN,
                    )
                )
            except Exception:
                # Structural validation only reports missing inputs here.
                # The runner handles other evaluation errors and false checks.
                continue
    return findings


def _required_field_refs(
    pred: Predicate,
    bound: frozenset[Bound] = frozenset(),
) -> list[FieldDescriptor | InstanceField]:
    refs: list[FieldDescriptor | InstanceField] = []
    if isinstance(pred, (_And, _Or)):
        for expr in pred.exprs:
            refs.extend(_required_field_refs(expr, bound))
    elif isinstance(pred, _Not):
        refs.extend(_required_field_refs(pred.expr, bound))
    elif isinstance(pred, _Implies):
        refs.extend(_required_field_refs(pred.left, bound))
        refs.extend(_required_field_refs(pred.right, bound))
    elif isinstance(pred, (_ForAll, _Exists)):
        refs.extend(_required_field_refs(pred.predicate, bound | {pred.variable}))
    elif isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        refs.extend(_required_operand_refs(pred.left, bound))
        refs.extend(_required_operand_refs(pred.right, bound))
    elif isinstance(pred, _In):
        refs.extend(_required_operand_refs(pred.operand, bound))
        for value in pred.values:
            refs.extend(_required_operand_refs(value, bound))
    elif isinstance(pred, (_IsNull, _IsNotNull)):
        refs.extend(_required_operand_refs(pred.operand, bound))
    return refs


def _required_operand_refs(
    operand: Any,
    bound: frozenset[Bound] = frozenset(),
) -> list[FieldDescriptor | InstanceField]:
    if isinstance(operand, BoolValue):
        return _required_field_refs(operand.predicate, bound)
    if isinstance(operand, _If):
        walk = (
            _required_field_refs
            if isinstance(operand.condition, Predicate)
            else _required_operand_refs
        )
        return walk(operand.condition, bound)
    if is_field_ref(operand):
        return [operand]
    if isinstance(operand, BoundField):
        return []
    if isinstance(operand, _Count):
        return _required_field_refs(operand.predicate, bound | {operand.variable})
    if isinstance(operand, (_Sum, _Min, _Max)):
        return _required_operand_refs(operand.operand, bound | {operand.variable})
    if isinstance(operand, _Lookup):
        return _required_operand_refs(operand.selector, bound)
    if isinstance(operand, _BinaryExpr):
        return _required_operand_refs(operand.left, bound) + _required_operand_refs(
            operand.right,
            bound,
        )
    return []


def scenario_lifecycle_findings(spec: Spec, roots: list[dict]) -> list[Finding]:
    """Compare scenario snapshots with the declared lifecycle graph per root slot."""
    reachable: dict[tuple[ContextKey, str], set] = {}
    findings: list[Finding] = []
    for scenario in spec.scenarios:
        context = {instance_context_key(inst): inst for inst in scenario.given}
        for key, snapshot in context.items():
            if not isinstance(snapshot, Entity) or not is_present(context, key):
                continue
            for field in all_fields(type(snapshot)).values():
                lifecycle = field.lifecycle
                if lifecycle is None:
                    continue
                name = field.field_name
                slot_field = (key, name)
                if slot_field not in reachable:
                    seeds = {getattr(root[key], name) for root in roots if is_present(root, key)}
                    reachable[slot_field] = lifecycle.reachable_states(seeds)
                states = reachable[slot_field]
                state = getattr(snapshot, name)
                if states and state not in states:
                    findings.append(
                        Finding(
                            Severity.WARNING,
                            f"scenario:{scenario.id}",
                            f"{context_key_label(key)}.{name}={state!r} is not reachable "
                            "from canonical initial states through declared lifecycle transitions",
                            Code.UNREACHABLE_LIFECYCLE_STATE,
                        )
                    )
    return findings


def _validate_initial(
    initial: Any, spec: Spec, scoped_entities: dict[type, Any], loc: str
) -> list[Finding]:
    """Validate one ``Initial`` relation — shared by ``Spec.initial`` and every
    ``query.initial`` so a canonical initial is checked even with no queries."""
    findings: list[Finding] = []
    initial_refs: list[FieldDescriptor | InstanceField] = []
    initial_markers: set[tuple[Any, str]] = set()
    for item in initial.vary:
        if isinstance(item, BoundField):
            if item.variable.scope not in spec.scopes:
                findings.append(_unregistered_bound_scope(item.variable, loc))
                continue
            initial_refs.extend(getattr(ref, item.field_name) for ref in item.variable.scope)
        elif is_field_ref(item):
            initial_refs.append(item)
        else:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Initial vary entry '{item!r}' is not a field reference or Bound field",
                    Code.INVALID_INITIAL,
                )
            )
    for ref in initial_refs:
        marker = (field_context_key(ref), ref.field_name)
        if marker in initial_markers:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Initial varies {context_key_label(marker[0])}.{marker[1]} twice",
                    Code.INVALID_INITIAL,
                )
            )
        initial_markers.add(marker)
        if ref.entity_cls not in spec.entities:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Initial varies entity '{ref.entity_cls.__name__}' not in spec.entities",
                    Code.UNREGISTERED,
                )
            )
    findings.extend(_check_scoped_refs(initial_refs, scoped_entities, loc))
    for pred in initial.where:
        findings.extend(_check_pred_refs(pred, spec.entities, spec.events, loc, spec.scopes))
        findings.extend(_check_scoped_refs(_collect_field_refs(pred), scoped_entities, loc))

    # given= snapshots seed the canonical roots, so validate them as strictly as
    # scenario givens: registered type, registered InstanceRef/Scope, no dup keys.
    findings.extend(
        _validate_given_snapshots(initial.given, spec, scoped_entities, loc, "Initial.given")
    )
    return findings


def _validate_given_snapshots(
    given: list,
    spec: Spec,
    scoped_entities: dict[type, Any],
    loc: str,
    label: str = "given",
    *,
    allow_events: bool = False,
) -> list[Finding]:
    """Validate unique snapshots of registered types and scope slots."""
    findings: list[Finding] = []
    given_keys: set[Any] = set()
    for inst in given:
        if not isinstance(inst, (Entity, Event)):
            expected = "Entity or Event" if allow_events else "Entity"
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{label} entries must be {expected} snapshots, got {inst!r}",
                    Code.INVALID_ENTRY,
                )
            )
            continue
        key = instance_context_key(inst)
        if key in given_keys:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{label} lists {context_key_label(key)} twice",
                    Code.DUPLICATE_GIVEN,
                )
            )
        given_keys.add(key)
        scope = scoped_entities.get(type(inst))
        if scope is not None:
            if not isinstance(key, InstanceRef):
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"{type(inst).__name__} has Scope '{scope.id}' — create the "
                        f"snapshot through a registered InstanceRef",
                        Code.SCOPE_MISUSE,
                    )
                )
            elif scope is not key.scope:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"{key!r} belongs to a Scope not registered in spec.scopes",
                        Code.UNREGISTERED,
                    )
                )
        elif isinstance(key, InstanceRef):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{key!r} belongs to a Scope not registered in spec.scopes",
                    Code.UNREGISTERED,
                )
            )
        elif isinstance(inst, Event) and allow_events:
            if type(inst) not in spec.events:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"{label} includes '{type(inst).__name__}', not in spec.events",
                        Code.UNREGISTERED,
                    )
                )
        elif isinstance(inst, Event) or type(inst) not in spec.entities:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{label} includes '{type(inst).__name__}', not in spec.entities",
                    Code.UNREGISTERED,
                )
            )
    return findings


def _check_scoped_refs(
    refs: Sequence[FieldDescriptor | InstanceField],
    scoped_entities: dict[type, Any],
    loc: str,
) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[type, str]] = set()
    for ref in refs:
        if isinstance(ref, InstanceField):
            if scoped_entities.get(ref.entity_cls) is not ref.instance.scope:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"{ref!r} belongs to a Scope not registered in spec.scopes",
                        Code.UNREGISTERED,
                    )
                )
            continue
        if ref.entity_cls not in scoped_entities:
            continue
        marker = (ref.entity_cls, ref.field_name)
        if marker in seen:
            continue
        seen.add(marker)
        scope = scoped_entities[ref.entity_cls]
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"'{ref.entity_cls.__name__}.{ref.field_name}' is ambiguous because "
                f"{ref.entity_cls.__name__} has Scope '{scope.id or scope.entity_cls.__name__}' — "
                f"address an instance through the Scope or an instance Param",
                Code.SCOPE_MISUSE,
            )
        )
    return findings


def _annotation_name(node: ast.expr, owner: type) -> Any:
    if isinstance(node, ast.Name):
        module = sys.modules.get(owner.__module__)
        names = vars(module) if module is not None else {}
        return vars(owner).get(node.id, names.get(node.id, vars(builtins).get(node.id)))
    if isinstance(node, ast.Attribute) and _annotation_name(node.value, owner) is typing:
        return vars(typing).get(node.attr)
    return None


def _merge_types(parts: Sequence[frozenset[type] | None]) -> frozenset[type] | None:
    types_found: set[type] = set()
    for part in parts:
        if part is None:
            return None
        types_found.update(part)
    return frozenset(types_found)


def _annotation_expression(node: ast.expr, owner: type) -> frozenset[type] | None:
    if isinstance(node, ast.Constant):
        if node.value is None:
            return frozenset({type(None)})
        if isinstance(node.value, str):
            return _annotation_types(node.value, owner)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _merge_types(
            [_annotation_expression(node.left, owner), _annotation_expression(node.right, owner)]
        )
    if isinstance(node, ast.Subscript):
        outer = _annotation_name(node.value, owner)
        if outer is typing.Optional:
            return _merge_types(
                [_annotation_expression(node.slice, owner), frozenset({type(None)})]
            )
        if outer is typing.Union and isinstance(node.slice, ast.Tuple):
            return _merge_types([_annotation_expression(arg, owner) for arg in node.slice.elts])
    if isinstance(node, (ast.Name, ast.Attribute)):
        value = _annotation_name(node, owner)
        if value is not None and not isinstance(value, str):
            return _annotation_types(value, owner)
    return None


def _annotation_types(annotation: Any, owner: type) -> frozenset[type] | None:
    """Resolve supported type declarations without evaluating annotation expressions."""
    if isinstance(annotation, str):
        try:
            node = ast.parse(annotation, mode="eval").body
        except SyntaxError:
            return None
        return _annotation_expression(node, owner)
    if annotation is None:
        return frozenset({type(None)})
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        return _merge_types([_annotation_types(arg, owner) for arg in typing.get_args(annotation)])
    if isinstance(annotation, type) and (
        annotation in (bool, int, float, str, type(None)) or issubclass(annotation, Enum)
    ):
        return frozenset({annotation})
    return None


def _field_types(cls: type, name: str) -> frozenset[type] | None:
    for owner in cls.__mro__:
        annotations = getattr(owner, "__annotations__", {})
        if name in annotations:
            # A default or bound is not a type declaration, and an unknown
            # override must not inherit a stronger type from the base class.
            return _annotation_types(annotations[name], owner)
    return None


def _operand_types(value: Any) -> frozenset[type] | None:
    if is_field_ref(value) or isinstance(value, BoundField):
        return _field_types(value.entity_cls, value.field_name)
    if isinstance(value, _If):
        return _merge_types([_operand_types(arm) for arm in value.arms])
    if isinstance(value, _Old):
        return _operand_types(value.operand)
    if isinstance(value, BoolValue):
        return frozenset({bool})
    if isinstance(value, (_Count, _Lookup)):
        return frozenset({int})
    if isinstance(value, Key):
        target = value.target
        keys = (
            [target.key] if isinstance(target, InstanceRef) else [ref.key for ref in target.scope]
        )
        return frozenset(map(type, keys))
    if isinstance(value, (_BinaryExpr, _Sum, _Min, _Max)):
        parts = (value.left, value.right) if isinstance(value, _BinaryExpr) else (value.operand,)
        kinds = _merge_types([_operand_types(part) for part in parts])
        if kinds and kinds <= {int, float}:
            return kinds
    if isinstance(value, (bool, int, float, str, Enum)) or value is None:
        return frozenset({type(value)})
    return None


def _accepts_type(target: type, source: type) -> bool:
    if source is bool:
        return target is bool
    return issubclass(source, target) or (target is float and issubclass(source, int))


def _conditional_assignment_conflict(value: Any, target: frozenset[type]) -> bool:
    if isinstance(value, _If):
        return any(_conditional_assignment_conflict(arm, target) for arm in value.arms)
    source = _operand_types(value)
    return bool(source) and not any(
        _accepts_type(expected, actual) for expected in target for actual in source or ()
    )


def _known_bool_or_int(value: Any) -> tuple[type | None, str]:
    if type(value) is bool or type(value) is int:
        return type(value), f"{type(value).__name__} {value!r}"
    if isinstance(value, BoolValue):
        return bool, "BoolValue"
    if isinstance(value, _Lookup):
        return int, "Lookup (which returns int)"
    if isinstance(value, _Count):
        return int, "Count (which returns int)"
    if is_field_ref(value):
        source = _field_types(value.entity_cls, value.field_name)
        # A union reference can resolve to another declared type. Only use
        # a field read as evidence for a conflict when its type is definite.
        if source is not None and source in (frozenset({bool}), frozenset({int})):
            (kind,) = source
            return kind, f"{kind.__name__} field '{value.entity_cls.__name__}.{value.field_name}'"
    return None, ""


def _contains_bool_value(op: Any, *, in_arithmetic: bool = True) -> bool:
    if isinstance(op, BoolValue):
        return in_arithmetic
    if isinstance(op, _If):
        return any(_contains_bool_value(arm, in_arithmetic=in_arithmetic) for arm in op.arms)
    if isinstance(op, _BinaryExpr):
        return _contains_bool_value(op.left) or _contains_bool_value(op.right)
    if isinstance(op, (_Sum, _Min, _Max)):
        return _contains_bool_value(op.operand)
    return False


def _check_value_against_field(
    val: Any,
    target_cls: type,
    field_name: str,
    loc: str,
    context_desc: str,
    *,
    exact_type: bool = False,
) -> list[Finding]:
    if _contains_bool_value(val, in_arithmetic=False):
        return [
            Finding(
                Severity.ERROR,
                loc,
                f"BoolValue cannot be used in effect expression '{_describe_operand(val)}'",
                Code.TYPE_CONFLICT,
            )
        ]

    target = _field_types(target_cls, field_name)
    if target is None:
        return []
    if exact_type:
        # bool is never an int here; an int may sit in a float field (no coercion on Set/emit).
        number = isinstance(val, int) and not isinstance(val, bool)
        compatible = type(val) in target or (number and (int in target or float in target))
        description = f"{type(val).__name__} {val!r}"
    elif isinstance(val, _If):
        compatible = not _conditional_assignment_conflict(val, target)
        description = _describe_operand(val)
    else:
        kind, description = _known_bool_or_int(val)
        if kind is bool:
            compatible = bool in target
        elif kind is int:
            # Retain int promotion and the existing IntEnum/int scalar semantics.
            compatible = any(t is float or (t is not bool and issubclass(t, int)) for t in target)
            if is_field_ref(val) and bool not in target:
                return []  # Other field-to-field annotations keep their previous treatment.
        else:
            return []
    if compatible:
        return []
    expected = " | ".join(sorted("None" if t is type(None) else t.__name__ for t in target))
    return [
        Finding(
            Severity.ERROR,
            loc,
            f"type conflict: cannot assign {description} to {context_desc} "
            f"'{target_cls.__name__}.{field_name}' which expects {expected}",
            Code.TYPE_CONFLICT,
        )
    ]


def _check_add_subtract_effect(effect: Add | Subtract, loc: str) -> list[Finding]:
    findings: list[Finding] = []
    field = effect.field
    if not is_field_ref(field):
        return findings
    target = _field_types(field.entity_cls, field.field_name)
    name = type(effect).__name__
    if target is not None and bool in target and target <= {bool, type(None)}:
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"type conflict: {name} cannot update boolean field "
                f"'{field.entity_cls.__name__}.{field.field_name}'",
                Code.TYPE_CONFLICT,
            )
        )
    amount = effect.amount
    kind, description = _known_bool_or_int(amount)
    if (
        kind is bool
        or _contains_bool_value(amount)
        or (
            isinstance(amount, _If)
            and _conditional_assignment_conflict(amount, frozenset({int, float}))
        )
    ):
        description = description if kind is bool else _describe_operand(amount)
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"type conflict: {name} amount cannot use {description}",
                Code.TYPE_CONFLICT,
            )
        )
    return findings


def _check_event_template(
    template: Event, spec_entities: Sequence[type], loc: str
) -> list[Finding]:
    """Validate a payload template: bound FieldDescriptors must point to
    registered entities; annotations are compared when both sides have them."""
    findings: list[Finding] = []
    spec_entity_names = {e.__name__ for e in spec_entities}
    event_cls = type(template)
    event_ann = getattr(event_cls, "__annotations__", {})
    for field_name in all_fields(event_cls):
        if field_name not in template.__dict__:
            continue
        value = template.__dict__[field_name]
        if is_field_ref(value):
            src_cls = value.entity_cls
            if src_cls.__name__ not in spec_entity_names:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"payload {event_cls.__name__}.{field_name} is bound to "
                        f"'{src_cls.__name__}.{value.field_name}' but '{src_cls.__name__}' "
                        f"is not in spec.entities",
                        Code.PAYLOAD_BINDING,
                    )
                )
                continue
            conflicts = _check_value_against_field(
                value, event_cls, field_name, loc, "payload field"
            )
            if conflicts:
                findings.extend(conflicts)
                continue
            src_ann = getattr(src_cls, "__annotations__", {}).get(value.field_name)
            dst_ann = event_ann.get(field_name)
            if src_ann is not None and dst_ann is not None and str(src_ann) != str(dst_ann):
                findings.append(
                    Finding(
                        Severity.WARNING,
                        loc,
                        f"payload {event_cls.__name__}.{field_name}: {dst_ann} is bound to "
                        f"{src_cls.__name__}.{value.field_name}: {src_ann} — types differ",
                        Code.PAYLOAD_TYPE_MISMATCH,
                    )
                )
        else:
            findings.extend(
                _check_value_against_field(value, event_cls, field_name, loc, "payload field")
            )
    return findings


def _check_pred_nodes(
    pred: Any,
    loc: str,
    bound: frozenset[Bound] = frozenset(),
    *,
    allow_old: bool = False,
) -> list[Finding]:
    """Every node of a predicate tree must be a known analint node.

    A foreign object would otherwise reach the evaluator and raise (or, worse,
    be silently skipped by walkers) — a verifier rejects it up front.
    """
    findings: list[Finding] = []
    if not isinstance(pred, Predicate):
        return [
            Finding(
                Severity.ERROR,
                loc,
                f"'{pred!r}' is not a predicate — build conditions from entity "
                f"field comparisons and And/Or/Not/Implies/In combinators",
                Code.INVALID_ENTRY,
            )
        ]
    if isinstance(pred, _Enabled):
        for value in pred.bindings.values():
            findings.extend(_check_operand_nodes(value, bound, loc, allow_old=allow_old))
    elif isinstance(pred, (_And, _Or)):
        for e in pred.exprs:
            findings.extend(_check_pred_nodes(e, loc, bound, allow_old=allow_old))
    elif isinstance(pred, _Not):
        findings.extend(_check_pred_nodes(pred.expr, loc, bound, allow_old=allow_old))
    elif isinstance(pred, _Implies):
        findings.extend(_check_pred_nodes(pred.left, loc, bound, allow_old=allow_old))
        findings.extend(_check_pred_nodes(pred.right, loc, bound, allow_old=allow_old))
    elif isinstance(pred, (_ForAll, _Exists)):
        if not isinstance(pred.variable, Bound):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{type(pred).__name__} variable must be Bound(...), got {pred.variable!r}",
                    Code.INVALID_ENTRY,
                )
            )
        else:
            findings.extend(
                _check_pred_nodes(pred.predicate, loc, bound | {pred.variable}, allow_old=allow_old)
            )
    elif isinstance(pred, _Present):
        if isinstance(pred.target, Bound):
            if pred.target not in bound:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"Present({pred.target.name}) uses Bound '{pred.target.name}' "
                        f"outside a quantifier",
                        Code.UNBOUND_VARIABLE,
                    )
                )
        elif not isinstance(pred.target, InstanceRef):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Present target must resolve to an InstanceRef, got {pred.target!r}",
                    Code.INVALID_ENTRY,
                )
            )
    elif isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        findings.extend(_check_operand_nodes(pred.left, bound, loc, allow_old=allow_old))
        findings.extend(_check_operand_nodes(pred.right, bound, loc, allow_old=allow_old))
    elif isinstance(pred, _In):
        findings.extend(_check_operand_nodes(pred.operand, bound, loc, allow_old=allow_old))
        for value in pred.values:
            findings.extend(_check_operand_nodes(value, bound, loc, allow_old=allow_old))
    elif isinstance(pred, (_IsNull, _IsNotNull)):
        findings.extend(_check_operand_nodes(pred.operand, bound, loc, allow_old=allow_old))
    else:
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"unsupported predicate node: {type(pred).__name__}",
                Code.INVALID_ENTRY,
            )
        )
    return findings


def _check_pred_refs(
    pred: Predicate,
    spec_entities: Sequence[type],
    spec_events: Sequence[type],
    loc: str,
    spec_scopes: Sequence[Any] = (),
    *,
    allow_old: bool = False,
) -> list[Finding]:
    findings = _check_pred_nodes(pred, loc, allow_old=allow_old)
    if findings:
        return findings
    findings.extend(_check_quantifier_scopes(pred, spec_scopes, loc))
    known_names = {e.__name__ for e in spec_entities} | {e.__name__ for e in spec_events}
    for ref in _collect_field_refs(pred):
        cls = ref.entity_cls
        if not hasattr(cls, "_own_fields"):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"FieldDescriptor references non-Entity class '{cls.__name__}'",
                    Code.INVALID_ENTRY,
                )
            )
            continue
        if cls.__name__ not in known_names:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"entity '{cls.__name__}' not in spec.entities",
                    Code.UNREGISTERED,
                )
            )
            continue
        all_fields: dict = {}
        for klass in reversed(cls.__mro__):
            all_fields.update(getattr(klass, "_own_fields", {}))
        if ref.field_name not in all_fields:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"field '{cls.__name__}.{ref.field_name}' does not exist",
                    Code.UNKNOWN_FIELD,
                )
            )
    return findings


def _check_operand_nodes(
    operand: Any,
    bound: frozenset[Bound],
    loc: str,
    *,
    allow_old: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    if isinstance(operand, _Old):
        if not allow_old:
            return [
                Finding(
                    Severity.ERROR, loc, "Old is only valid in Action.ensures", Code.INVALID_ENTRY
                )
            ]
        return _check_operand_nodes(operand.operand, bound, loc, allow_old=True)
    if isinstance(operand, BoolValue):
        return _check_pred_nodes(operand.predicate, loc, bound, allow_old=allow_old)
    if isinstance(operand, _If):
        condition = operand.condition
        if isinstance(condition, Predicate):
            findings.extend(_check_pred_nodes(condition, loc, bound, allow_old=allow_old))
        elif type(condition) is not bool:
            findings.extend(_check_operand_nodes(condition, bound, loc, allow_old=allow_old))
            if not isinstance(normalize_predicate(condition), Predicate):
                findings.append(
                    Finding(Severity.ERROR, loc, "If condition must be boolean", Code.TYPE_CONFLICT)
                )
        for arm in operand.arms:
            findings.extend(_check_operand_nodes(arm, bound, loc, allow_old=allow_old))
        left, right = (_operand_types(arm) for arm in operand.arms)
        if (
            left
            and right
            and not any(
                a is type(None) or b is type(None) or _accepts_type(a, b) or _accepts_type(b, a)
                for a in left
                for b in right
            )
        ):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"type conflict between arms of {_describe_operand(operand)}",
                    Code.TYPE_CONFLICT,
                )
            )
        return findings
    if isinstance(operand, Key):
        if isinstance(operand.target, Bound):
            if operand.target not in bound:
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"{operand!r} uses Bound '{operand.target.name}' outside a quantifier or aggregate",
                        Code.UNBOUND_VARIABLE,
                    )
                )
        elif not isinstance(operand.target, InstanceRef):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    "Key target must resolve to an InstanceRef",
                    Code.INVALID_ENTRY,
                )
            )
    elif isinstance(operand, BoundField):
        if operand.variable not in bound:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"'{operand!r}' uses Bound '{operand.variable.name}' "
                    f"outside a quantifier or aggregate",
                    Code.UNBOUND_VARIABLE,
                )
            )
    elif isinstance(operand, _Count):
        if not isinstance(operand.variable, Bound):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"_Count variable must be Bound(...), got {operand.variable!r}",
                    Code.INVALID_ENTRY,
                )
            )
        else:
            findings.extend(
                _check_pred_nodes(
                    operand.predicate, loc, bound | {operand.variable}, allow_old=allow_old
                )
            )
    elif isinstance(operand, (_Sum, _Min, _Max)):
        if not isinstance(operand.variable, Bound):
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{type(operand).__name__} variable must be Bound(...), "
                    f"got {operand.variable!r}",
                    Code.INVALID_ENTRY,
                )
            )
        else:
            findings.extend(
                _check_operand_nodes(
                    operand.operand, bound | {operand.variable}, loc, allow_old=allow_old
                )
            )
    elif isinstance(operand, _Lookup):
        findings.extend(_check_operand_nodes(operand.selector, bound, loc, allow_old=allow_old))
    elif isinstance(operand, (_AddExpr, _SubExpr, _MulExpr, _FloorDivExpr)):
        findings.extend(_check_operand_nodes(operand.left, bound, loc, allow_old=allow_old))
        findings.extend(_check_operand_nodes(operand.right, bound, loc, allow_old=allow_old))
        for child in (operand.left, operand.right):
            if isinstance(child, _If) and _conditional_assignment_conflict(
                child, frozenset({int, float, str})
            ):
                findings.append(
                    Finding(
                        Severity.ERROR,
                        loc,
                        f"type conflict in arithmetic operand {_describe_operand(child)}",
                        Code.TYPE_CONFLICT,
                    )
                )
        if isinstance(operand, _FloorDivExpr) and type(operand.right) is int and operand.right == 0:
            findings.append(
                Finding(Severity.ERROR, loc, "integer floor division by zero", Code.INVALID_ENTRY)
            )
    elif not is_field_ref(operand) and not is_literal_operand(operand):
        findings.append(
            Finding(
                Severity.ERROR,
                loc,
                f"unsupported operand node: {type(operand).__name__}",
                Code.INVALID_ENTRY,
            )
        )
    return findings


def _check_quantifier_scopes(
    pred: Predicate,
    spec_scopes: Sequence[Any],
    loc: str,
) -> list[Finding]:
    findings: list[Finding] = []
    if isinstance(pred, _Enabled):
        for value in pred.bindings.values():
            findings.extend(_check_operand_scopes(value, spec_scopes, loc))
    elif isinstance(pred, (_And, _Or)):
        for expr in pred.exprs:
            findings.extend(_check_quantifier_scopes(expr, spec_scopes, loc))
    elif isinstance(pred, _Not):
        findings.extend(_check_quantifier_scopes(pred.expr, spec_scopes, loc))
    elif isinstance(pred, _Implies):
        findings.extend(_check_quantifier_scopes(pred.left, spec_scopes, loc))
        findings.extend(_check_quantifier_scopes(pred.right, spec_scopes, loc))
    elif isinstance(pred, (_ForAll, _Exists)):
        if pred.variable.scope not in spec_scopes:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Bound '{pred.variable.name}' uses Scope "
                    f"'{pred.variable.scope.id or pred.variable.scope.entity_cls.__name__}' "
                    f"not registered in spec.scopes",
                    Code.UNREGISTERED,
                )
            )
        findings.extend(_check_quantifier_scopes(pred.predicate, spec_scopes, loc))
    elif isinstance(pred, _Present):
        target_scope = pred.target.scope
        if target_scope not in spec_scopes:
            name = pred.target.name if isinstance(pred.target, Bound) else repr(pred.target)
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"Present target '{name}' uses Scope "
                    f"'{target_scope.id or target_scope.entity_cls.__name__}' "
                    f"not registered in spec.scopes",
                    Code.UNREGISTERED,
                )
            )
    elif isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        findings.extend(_check_operand_scopes(pred.left, spec_scopes, loc))
        findings.extend(_check_operand_scopes(pred.right, spec_scopes, loc))
    elif isinstance(pred, _In):
        findings.extend(_check_operand_scopes(pred.operand, spec_scopes, loc))
        for value in pred.values:
            findings.extend(_check_operand_scopes(value, spec_scopes, loc))
    elif isinstance(pred, (_IsNull, _IsNotNull)):
        findings.extend(_check_operand_scopes(pred.operand, spec_scopes, loc))
    return findings


def _check_operand_scopes(
    operand: Any,
    spec_scopes: Sequence[Any],
    loc: str,
) -> list[Finding]:
    findings: list[Finding] = []
    if isinstance(operand, _Old):
        return _check_operand_scopes(operand.operand, spec_scopes, loc)
    if isinstance(operand, BoolValue):
        return _check_quantifier_scopes(operand.predicate, spec_scopes, loc)
    if isinstance(operand, _If):
        walk = (
            _check_quantifier_scopes
            if isinstance(operand.condition, Predicate)
            else _check_operand_scopes
        )
        findings.extend(walk(operand.condition, spec_scopes, loc))
        for arm in operand.arms:
            findings.extend(_check_operand_scopes(arm, spec_scopes, loc))
        return findings
    if isinstance(operand, Key):
        if operand.target.scope not in spec_scopes:
            findings.append(
                Finding(
                    Severity.ERROR,
                    loc,
                    f"{operand!r} uses a Scope not registered in spec.scopes",
                    Code.UNREGISTERED,
                )
            )
    elif isinstance(operand, _Count):
        if operand.variable.scope not in spec_scopes:
            findings.append(_unregistered_bound_scope(operand.variable, loc))
        findings.extend(_check_quantifier_scopes(operand.predicate, spec_scopes, loc))
    elif isinstance(operand, (_Sum, _Min, _Max)):
        if operand.variable.scope not in spec_scopes:
            findings.append(_unregistered_bound_scope(operand.variable, loc))
        findings.extend(_check_operand_scopes(operand.operand, spec_scopes, loc))
    elif isinstance(operand, _Lookup):
        findings.extend(_check_operand_scopes(operand.selector, spec_scopes, loc))
    elif isinstance(operand, _BinaryExpr):
        findings.extend(_check_operand_scopes(operand.left, spec_scopes, loc))
        findings.extend(_check_operand_scopes(operand.right, spec_scopes, loc))
    return findings


def _check_value_operand(operand: Any, scopes: Sequence[Any], loc: str) -> list[Finding]:
    findings = _check_operand_nodes(operand, frozenset(), loc)
    return findings or _check_operand_scopes(operand, scopes, loc)


def _unregistered_bound_scope(variable: Bound, loc: str) -> Finding:
    return Finding(
        Severity.ERROR,
        loc,
        f"Bound '{variable.name}' uses Scope "
        f"'{variable.scope.id or variable.scope.entity_cls.__name__}' "
        f"not registered in spec.scopes",
        Code.UNREGISTERED,
    )


def _known_absent(context: dict, instance: InstanceRef) -> bool:
    # A member missing from the context (a scenario given that omits it) is
    # unknown, not absent: it stays required, so a partial given cannot make a
    # quantifier or aggregate applicable over incomplete data.
    return instance in context and not is_present(context, instance)


type FieldRefs = tuple[FieldDescriptor | InstanceField, ...]


@memoized
def _operand_refs(operand: Any) -> FieldRefs:
    return tuple(_FieldRefWalk().operand(operand))


@memoized
def _static_field_refs(pred: Predicate) -> FieldRefs:
    return tuple(_FieldRefWalk().predicate(pred))


@memoized
def _all_present_field_refs(pred: Predicate) -> FieldRefs:
    return tuple(_FieldRefWalk({}).predicate(pred))


@memoized
def _guard_field_refs(pred: Predicate) -> FieldRefs:
    """Inputs checked before a business guard evaluates its lazy expressions."""
    return tuple(_FieldRefWalk({}, expand_enabled=False).predicate(pred))


def _collect_field_refs(pred: Predicate, context: dict | None = None) -> FieldRefs:
    """Collect static references, or applicability references in a context.

    Applicability excludes absent quantified members and leaves ordinary
    conditional arms to evaluation. An Enabled probe requires the inputs of
    its lowered action, including conditional arms.
    """
    if context is None:
        return _static_field_refs(pred)
    if not context:
        return _all_present_field_refs(pred)
    return tuple(_FieldRefWalk(context).predicate(pred))


def _asserted(pred: Any, truth: bool = True) -> set:
    """Slots that the predicate's outcome proves present."""
    if isinstance(pred, _Not):
        return _asserted(pred.expr, not truth)
    if truth and isinstance(pred, _Present) and isinstance(pred.target, InstanceRef):
        return {pred.target}
    if (truth and isinstance(pred, _And)) or (not truth and isinstance(pred, _Or)):
        return set().union(*(_asserted(e, truth) for e in pred.exprs))
    return set()


def _guarded_parts(pred: _And | _Or | _Implies) -> Iterable[tuple[Predicate, set[InstanceRef]]]:
    """Each operand with slots known present if evaluation reaches it."""
    if isinstance(pred, _Implies):
        yield pred.left, set()
        yield pred.right, _asserted(pred.left)
        return
    safe: set[InstanceRef] = set()
    for expr in pred.exprs:
        yield expr, safe
        safe = safe | _asserted(expr, truth=isinstance(pred, _And))


def _invariant_refs(pred: Predicate, context: dict) -> FieldRefs:
    """Only unguarded reads require presence before evaluating the invariant."""
    return tuple(_FieldRefWalk(context, invariant=True).predicate(pred))


@memoized
def _outside_refs(pred: Predicate) -> FieldRefs:
    """Applicability references outside quantifiers and aggregates."""
    return tuple(_FieldRefWalk({}, expand_quantifiers=False, invariant=True).predicate(pred))


class _FieldRefWalk:
    def __init__(
        self,
        context: dict | None = None,
        *,
        all_arms: bool = False,
        expand_enabled: bool = True,
        expand_quantifiers: bool = True,
        invariant: bool = False,
    ) -> None:
        self.invariant = invariant
        self.context = context
        self.all_arms = all_arms or context is None
        self.expand_enabled = expand_enabled
        self.expand_quantifiers = expand_quantifiers

    def _members(self, variable: Bound) -> Iterable[InstanceRef]:
        if self.expand_quantifiers:
            for instance in variable.scope:
                if self.context is None or not _known_absent(self.context, instance):
                    yield instance

    def operand(self, operand: Any) -> list[FieldDescriptor | InstanceField]:
        if isinstance(operand, _Old):
            return self.operand(operand.operand)
        if isinstance(operand, BoolValue):
            return self.predicate(operand.predicate)
        if isinstance(operand, _If):
            walk = self.predicate if isinstance(operand.condition, Predicate) else self.operand
            refs = walk(operand.condition)
            if self.all_arms:
                for arm in operand.arms:
                    refs.extend(self.operand(arm))
            return refs
        if is_field_ref(operand):
            return [operand]
        if isinstance(operand, _Count):
            return [
                ref
                for instance in self._members(operand.variable)
                for ref in self.predicate(
                    bind_predicate(operand.predicate, operand.variable, instance)
                )
            ]
        if isinstance(operand, (_Sum, _Min, _Max)):
            return [
                ref
                for instance in self._members(operand.variable)
                for ref in self.operand(bind_operand(operand.operand, operand.variable, instance))
            ]
        if isinstance(operand, _Lookup):
            return self.operand(operand.selector)
        if isinstance(operand, _BinaryExpr):
            return self.operand(operand.left) + self.operand(operand.right)
        return []

    def predicate(self, pred: Predicate) -> list[FieldDescriptor | InstanceField]:
        if isinstance(pred, _Enabled):
            if not self.expand_enabled:
                return []
            if self.all_arms:
                return self.predicate(lower_enabled(pred))
            return _FieldRefWalk(
                self.context, all_arms=True, expand_quantifiers=self.expand_quantifiers
            ).predicate(lower_enabled(pred))
        if self.invariant and isinstance(pred, (_And, _Or, _Implies)):
            return [
                ref
                for expr, safe in _guarded_parts(pred)
                for ref in self.predicate(expr)
                if not safe or field_context_key(ref) not in safe
            ]
        if isinstance(pred, (_And, _Or)):
            return [ref for expr in pred.exprs for ref in self.predicate(expr)]
        if isinstance(pred, _Not):
            return self.predicate(pred.expr)
        if isinstance(pred, _Implies):
            return self.predicate(pred.left) + self.predicate(pred.right)
        if isinstance(pred, (_ForAll, _Exists)):
            return [
                ref
                for instance in self._members(pred.variable)
                for ref in self.predicate(bind_predicate(pred.predicate, pred.variable, instance))
            ]
        if isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
            return self.operand(pred.left) + self.operand(pred.right)
        if isinstance(pred, _In):
            return self.operand(pred.operand) + [
                ref for value in pred.values for ref in self.operand(value)
            ]
        if isinstance(pred, (_IsNull, _IsNotNull)):
            return self.operand(pred.operand)
        return []


def _asserted_present(pred: Any) -> set[InstanceRef]:
    """Slots positively asserted by Present(slot) in a top-level conjunction."""
    if isinstance(pred, _Present) and isinstance(pred.target, InstanceRef):
        return {pred.target}
    if isinstance(pred, _And):
        out: set[InstanceRef] = set()
        for expr in pred.exprs:
            out.update(_asserted_present(expr))
        return out
    return set()


def _implied_effect_present(action: Action) -> set[InstanceRef]:
    """Scoped slots targeted by Set/Add/Subtract/Delete (all require pre-state presence)."""
    out: set[InstanceRef] = set()
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)) and isinstance(effect.field, InstanceField):
            out.add(effect.field.instance)
        elif isinstance(effect, Delete) and isinstance(effect.target, InstanceRef):
            out.add(effect.target)
    return out


def _implied_pre_present(action: Action) -> set[InstanceRef]:
    """Slots guaranteed present across Action.pre by positive Present(...) or effect targets."""
    present = _implied_effect_present(action)
    for pred in action.pre:
        present.update(_asserted_present(pred))
    return present


def _unguarded_scoped_reads(
    pred: Any, safe: frozenset[InstanceRef] = frozenset()
) -> list[InstanceField]:
    """Scoped InstanceField reads not locally guarded by Present(...) or Implies(...)."""
    reads: list[InstanceField] = []
    if isinstance(pred, _And):
        local_safe = set(safe)
        for expr in pred.exprs:
            reads.extend(_unguarded_scoped_reads(expr, frozenset(local_safe)))
            local_safe.update(_asserted_present(expr))
    elif isinstance(pred, _Or):
        for expr in pred.exprs:
            reads.extend(_unguarded_scoped_reads(expr, safe))
    elif isinstance(pred, _Not):
        reads.extend(_unguarded_scoped_reads(pred.expr, safe))
    elif isinstance(pred, _Implies):
        reads.extend(_unguarded_scoped_reads(pred.left, safe))
        reads.extend(_unguarded_scoped_reads(pred.right, safe | _asserted_present(pred.left)))
    elif isinstance(pred, (_ForAll, _Exists)):
        reads.extend(_unguarded_scoped_reads(pred.predicate, safe))
    elif isinstance(pred, (_Eq, _Ne, _Gt, _Gte, _Lt, _Lte)):
        reads.extend(_unguarded_operand_reads(pred.left, safe))
        reads.extend(_unguarded_operand_reads(pred.right, safe))
    elif isinstance(pred, _In):
        reads.extend(_unguarded_operand_reads(pred.operand, safe))
        for value in pred.values:
            reads.extend(_unguarded_operand_reads(value, safe))
    elif isinstance(pred, (_IsNull, _IsNotNull)):
        reads.extend(_unguarded_operand_reads(pred.operand, safe))
    return reads


def _unguarded_operand_reads(
    operand: Any, safe: frozenset[InstanceRef] = frozenset()
) -> list[InstanceField]:
    if isinstance(operand, BoolValue):
        return _unguarded_scoped_reads(operand.predicate, safe)
    if isinstance(operand, InstanceField):
        return [] if operand.instance in safe else [operand]
    if isinstance(operand, _Count):
        return _unguarded_scoped_reads(operand.predicate, safe)
    if isinstance(operand, (_Sum, _Min, _Max)):
        return _unguarded_operand_reads(operand.operand, safe)
    if isinstance(operand, _Lookup):
        return _unguarded_operand_reads(operand.selector, safe)
    if isinstance(operand, _BinaryExpr):
        return _unguarded_operand_reads(operand.left, safe) + _unguarded_operand_reads(
            operand.right, safe
        )
    return []


class ExpressionRenderer:
    """Format the same expression tree for diagnostics and model inspection."""

    def operand(self, op: Any) -> str:
        if isinstance(op, _Old):
            inner = op.operand
            value = (
                self.predicate(inner.predicate)
                if isinstance(inner, BoolValue)
                else self.operand(inner)
            )
            return f"Old({value})"
        if isinstance(op, BoolValue):
            return f"BoolValue({self.predicate(op.predicate)})"
        if isinstance(op, _If):
            show = self.predicate if isinstance(op.condition, Predicate) else self.operand
            return f"If({show(op.condition)}, {self.operand(op.then_value)}, {self.operand(op.else_value)})"
        if isinstance(op, Param):
            return op.name
        if isinstance(op, Key):
            return repr(op)
        if isinstance(op, BoundField):
            return repr(op)
        if is_field_ref(op):
            return repr(op)
        if isinstance(op, _Count):
            scope = op.variable.scope.id or op.variable.scope.entity_cls.__name__
            return f"COUNT {op.variable.name} IN {scope}: {self.predicate(op.predicate)}"
        if isinstance(op, (_Sum, _Min, _Max)):
            scope = op.variable.scope.id or op.variable.scope.entity_cls.__name__
            name = type(op).__name__[1:].upper()
            return f"{name} {op.variable.name} IN {scope}: {self.operand(op.operand)}"
        if isinstance(op, _Lookup):
            table = ", ".join(
                f"{type(key).__name__}.{key.name}: {value}" for key, value in op.entries
            )
            return f"Lookup({self.operand(op.selector)}, {{{table}}})"
        if isinstance(op, _BinaryExpr):
            return f"({self.operand(op.left)} {expr_op(op)} {self.operand(op.right)})"
        if hasattr(op, "name") and hasattr(op, "value"):
            return f"{type(op).__name__}.{op.name}"
        return repr(op)

    def predicate(self, pred: Predicate) -> str:
        if isinstance(pred, _Enabled):
            args = [getattr(pred.action, "id", None) or getattr(pred.action, "name", None) or "?"]
            args.extend(f"{name}={self.operand(value)}" for name, value in pred.bindings.items())
            return f"Enabled({', '.join(args)})"
        if isinstance(pred, _Eq):
            if pred.right is True:
                left = pred.left
                if type(left) is bool:
                    return repr(left)
                if (
                    isinstance(left, _If)
                    and isinstance(left.then_value, BoolValue)
                    and isinstance(left.else_value, BoolValue)
                ):
                    show = self.predicate if isinstance(left.condition, Predicate) else self.operand
                    condition = show(left.condition)
                    then = self.predicate(left.then_value.predicate)
                    otherwise = self.predicate(left.else_value.predicate)
                    return f"If({condition}, {then}, {otherwise})"
            return f"{self.operand(pred.left)} == {self.operand(pred.right)}"
        if isinstance(pred, _Ne):
            return f"{self.operand(pred.left)} != {self.operand(pred.right)}"
        if isinstance(pred, _Gt):
            return f"{self.operand(pred.left)} > {self.operand(pred.right)}"
        if isinstance(pred, _Gte):
            return f"{self.operand(pred.left)} >= {self.operand(pred.right)}"
        if isinstance(pred, _Lt):
            return f"{self.operand(pred.left)} < {self.operand(pred.right)}"
        if isinstance(pred, _Lte):
            return f"{self.operand(pred.left)} <= {self.operand(pred.right)}"
        if isinstance(pred, _And):
            inner = ", ".join(self.predicate(e) for e in pred.exprs)
            return f"AND({inner})"
        if isinstance(pred, _Or):
            inner = ", ".join(self.predicate(e) for e in pred.exprs)
            return f"OR({inner})"
        if isinstance(pred, _Not):
            return f"NOT({self.predicate(pred.expr)})"
        if isinstance(pred, _Implies):
            return f"IF {self.predicate(pred.left)} THEN {self.predicate(pred.right)}"
        if isinstance(pred, _ForAll):
            scope = pred.variable.scope.id or pred.variable.scope.entity_cls.__name__
            return f"FORALL {pred.variable.name} IN {scope}: {self.predicate(pred.predicate)}"
        if isinstance(pred, _Exists):
            scope = pred.variable.scope.id or pred.variable.scope.entity_cls.__name__
            return f"EXISTS {pred.variable.name} IN {scope}: {self.predicate(pred.predicate)}"
        if isinstance(pred, _Present):
            return f"PRESENT({pred.target!r})"
        if isinstance(pred, _In):
            values = ", ".join(self.operand(value) for value in pred.values)
            return f"{self.operand(pred.operand)} in [{values}]"
        if isinstance(pred, _IsNull):
            return f"{self.operand(pred.operand)} is None"
        if isinstance(pred, _IsNotNull):
            return f"{self.operand(pred.operand)} is not None"
        return repr(pred)


_DEFAULT_RENDERER = ExpressionRenderer()


def _describe_operand(op: Any) -> str:
    return _DEFAULT_RENDERER.operand(op)


def _describe(pred: Predicate) -> str:
    return _DEFAULT_RENDERER.predicate(pred)
