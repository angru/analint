"""Read-only queries over a built Spec — the agent-facing introspection surface.

Every function returns plain JSON-able dicts. Used by `analint show`,
`analint refs`, and the MCP server.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Any

from analint.models.action import Action
from analint.models.effect import Add, Create, Delete, Effect, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import _MISSING, all_fields
from analint.models.event import Event
from analint.models.flow import Assert, Emitted, Refused, step_action
from analint.models.initial import Initial
from analint.models.query import (
    AlwaysHolds,
    DeadActions,
    NoDeadEnd,
    Reachable,
    Unreachable,
    query_budget,
)
from analint.models.root import Query, Spec, model_nodes
from analint.models.scenario import Expect
from analint.models.scope import (
    FieldRef,
    InstanceRef,
    field_context_key,
    instance_context_key,
    is_field_ref,
)
from analint.models.value import is_literal_operand
from analint.source_refs import source_refs
from analint.validator.enabled import EnabledError, check_bindings
from analint.validator.slicing import (
    PRESENT,
    SliceAnalysis,
    Var,
    _operand_vars,
    _pred_vars,
    _Unsliceable,
)
from analint.validator.structural import (
    ExpressionRenderer,
    _describe,
    _describe_operand,
    check_entity_hooks,
    scenario_input_findings,
)

# ── Rendering helpers ──────────────────────────────────────────────────────────


_DEFAULT = ExpressionRenderer()


def _effect_str(effect: Any, renderer: ExpressionRenderer = _DEFAULT) -> str:
    if isinstance(effect, Set):
        return f"{renderer.operand(effect.field)} = {renderer.operand(effect.value)}"
    if isinstance(effect, Subtract):
        return f"{renderer.operand(effect.field)} -= {renderer.operand(effect.amount)}"
    if isinstance(effect, Add):
        return f"{renderer.operand(effect.field)} += {renderer.operand(effect.amount)}"
    if isinstance(effect, Create):
        fields = ", ".join(f"{name}={renderer.operand(v)}" for name, v in effect.fields.items())
        return f"Create({effect.target!r}{', ' + fields if fields else ''})"
    return repr(effect)


def _emit_str(emitted: type[Event] | Event, renderer: ExpressionRenderer = _DEFAULT) -> str:
    if isinstance(emitted, type):
        return emitted.__name__
    bound = ", ".join(f"{f}={renderer.operand(v)}" for f, v in emitted.__dict__.items())
    return f"{type(emitted).__name__}({bound})"


def _fields_of(cls: type) -> list[dict]:
    own_fields: dict = {}
    for klass in reversed(cls.__mro__):
        own_fields.update(getattr(klass, "_own_fields", {}))
    annotations: dict = {}
    for klass in reversed(cls.__mro__):
        annotations.update(getattr(klass, "__annotations__", {}))
    out = []
    for name, desc in own_fields.items():
        ann = annotations.get(name)
        entry: dict = {
            "name": name,
            "type": getattr(ann, "__name__", str(ann)) if ann is not None else None,
        }
        if desc.default is not _MISSING:
            entry["default"] = _value_str(desc.default)
        if desc.spec is not None:
            constraints: dict[str, Any] = {
                key: _value_str(value)
                for key, value in {
                    "ge": desc.spec.ge,
                    "gt": desc.spec.gt,
                    "le": desc.spec.le,
                    "lt": desc.spec.lt,
                }.items()
                if value is not None
            }
            if desc.spec.values is not None:
                constraints["values"] = [_value_str(value) for value in desc.spec.values]
            entry["constraints"] = constraints
            if desc.spec.saturate:
                entry["saturate"] = desc.spec.saturate
        if desc.lifecycle is not None:
            entry["lifecycle"] = desc.lifecycle.id
        out.append(entry)
    return out


def _value_str(value: Any) -> str:
    if isinstance(value, Enum):
        return f"{type(value).__name__}.{value.name}"
    return repr(value)


def _predicate_reads(predicate: Any) -> set[Var]:
    reads: set[Var] = set()
    _pred_vars(predicate, reads)
    return reads


def _action_read_groups(spec: Spec, action: Action) -> dict[str, set[Var]]:
    """Static reads, including payloads and the kernel's implicit guards.

    Reuse the slice walkers for expression/quantifier membership dependencies;
    do not use its whole-slot writes, which conservatively include deleted fields.
    """
    groups: dict[str, set[Var]] = {}
    for role in ("pre", "explore_pre", "post", "ensures"):
        groups[role] = set()
        for pred in getattr(action, role):
            _pred_vars(pred, groups[role])
    reads = groups["effect"] = set()
    guards = groups["implicit_guard"] = set()
    frozen: set[Any] = set()
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)) and is_field_ref(effect.field):
            target = field_context_key(effect.field)
            frozen.add(target)
            if isinstance(target, InstanceRef):
                guards.add((target, PRESENT))
            if effect.field.lifecycle is not None:
                _operand_vars(effect.field, guards)  # old state selects the allowed lifecycle edge
            if isinstance(effect, Set):
                _operand_vars(effect.value, reads)
            else:
                _operand_vars(effect.field, reads)  # old target value
                _operand_vars(effect.amount, reads)
        elif isinstance(effect, (Create, Delete)):
            guards.add((effect.target, PRESENT))
            if isinstance(effect, Create):
                for value in effect.fields.values():
                    _operand_vars(value, reads)
            else:
                frozen.add(effect.target)
        else:
            raise _Unsliceable(effect)
    for lifecycle in spec.lifecycles:
        if lifecycle.terminal:
            for target in frozen:
                if _entity_cls(target) is lifecycle.entity_cls:
                    guards.add((target, lifecycle.field_name))
    groups["emits"] = set()
    for emitted in action.emits:
        if not isinstance(emitted, type):
            for value in emitted.__dict__.values():
                _operand_vars(value, groups["emits"])
    return groups


def _action_reads(spec: Spec, action: Action) -> set[Var]:
    return set().union(*_action_read_groups(spec, action).values())


def _entity_cls(key: Any) -> type:
    return key.entity_cls if isinstance(key, InstanceRef) else key


def _field_refs(variables: set[Var]) -> list[FieldRef]:
    return [getattr(key, name) for key, name in variables if name != PRESENT]


def _action_writes(action: Action) -> list[tuple[FieldRef, Effect]]:
    """Field assignments, including every field initialized by Create."""
    writes: list[tuple[FieldRef, Effect]] = []
    for effect in action.effect:
        if isinstance(effect, (Set, Add, Subtract)) and is_field_ref(effect.field):
            writes.append((effect.field, effect))
        elif isinstance(effect, Create):
            writes.extend(
                (getattr(effect.target, name), effect)
                for name in all_fields(effect.target.entity_cls)
            )
        elif not isinstance(effect, Delete):
            raise _Unsliceable(effect)
    return writes


def _scenarios_for(spec: Spec, ids: set[str]) -> list[str]:
    return [sc.id for sc in spec.scenarios if sc.action.id in ids]


def _flows_for(spec: Spec, ids: set[str]) -> list[str]:
    return [
        f.id
        for f in spec.flows
        if any((a := step_action(step)) is not None and a.id in ids for step in f.steps)
    ]


# ── Overview ───────────────────────────────────────────────────────────────────


OVERVIEW_SCHEMA = "analint.overview/v1"
SHOW_SCHEMA = "analint.show/v1"
REFS_SCHEMA = "analint.refs/v1"


def spec_overview(spec: Spec) -> dict:
    return {
        "schema": OVERVIEW_SCHEMA,
        "spec": {
            "id": spec.id,
            "name": spec.name,
            "version": spec.version,
            "description": spec.description,
        },
        "explore_states": [_describe(p) for p in spec.explore_states],
        "contracts": [
            {
                "id": contract.id,
                "name": contract.name,
                "version": contract.version,
            }
            for contract in spec.imports
        ],
        "entities": [e.__name__ for e in spec.entities],
        "scopes": [
            {
                "id": scope.id,
                "entity": scope.entity_cls.__name__,
                "initially_present": scope.initially_present,
                "instances": [repr(ref) for ref in scope],
            }
            for scope in spec.scopes
        ],
        "events": [e.__name__ for e in spec.events],
        "invariants": [i.id for i in spec.invariants],
        "actions": [a.id for a in spec.actions],
        "lifecycles": [lc.id for lc in spec.lifecycles],
        "flows": [f.id for f in spec.flows],
        "scenarios": [sc.id for sc in spec.scenarios],
        "queries": [q.id for q in spec.queries],
    }


# ── show <kind> <name> ─────────────────────────────────────────────────────────


def show(spec: Spec, kind: str | None = None, name: str | None = None) -> dict:
    """Unified `show`: overview (no kind), a kind's ids (kind, no name), or one
    object (kind + name). Shared by the CLI and MCP so they never diverge."""
    if findings := check_entity_hooks(spec):
        return {
            "schema": SHOW_SCHEMA,
            "error": "the spec has unsupported entity state hooks",
            "findings": [finding.to_dict() for finding in findings],
        }
    if kind is None:
        return spec_overview(spec)
    if name is None:
        overview = spec_overview(spec)
        key = {"entity": "entities", "query": "queries"}.get(kind, kind)
        key = key if key in overview else key + "s"
        if key in overview:
            return {"schema": SHOW_SCHEMA, "kind": kind, "items": overview[key]}
        kinds = [k for k in overview if k not in ("schema", "spec", "contracts")]
        return {"schema": SHOW_SCHEMA, "error": f"unknown kind '{kind}'", "kinds": kinds}
    return describe(spec, kind, name)


def describe(spec: Spec, kind: str, name: str) -> dict:
    dispatch = {
        "entity": _describe_entity,
        "event": _describe_event,
        "invariant": _describe_invariant,
        "action": _describe_action,
        "lifecycle": _describe_lifecycle,
        "flow": _describe_flow,
        "scenario": _describe_scenario,
        "contract": _describe_contract,
        "query": _describe_query,
    }
    fn = dispatch.get(kind)
    if fn is None:
        return {"schema": SHOW_SCHEMA, "error": f"unknown kind '{kind}'", "kinds": sorted(dispatch)}
    try:
        payload = fn(spec, name)
    except _Unsliceable as exc:
        payload = _unsupported_dependency(exc)
    return {"schema": SHOW_SCHEMA, **payload}


def _describe_contract(spec: Spec, name: str) -> dict:
    contract = next((item for item in spec.imports if item.id == name), None)
    if contract is None:
        return _not_found("contract", name, [item.id for item in spec.imports])
    return {
        "kind": "contract",
        "id": contract.id,
        "name": contract.name,
        "version": contract.version,
        "description": contract.description,
        "entities": [entity.__name__ for entity in contract.entities],
        "scopes": [scope.id for scope in contract.scopes],
        "events": [event.__name__ for event in contract.events],
        "invariants": [invariant.id for invariant in contract.invariants],
        "actions": [action.id for action in contract.actions],
        "lifecycles": [lifecycle.id for lifecycle in contract.lifecycles],
        "flows": [flow.id for flow in contract.flows],
        "scenarios": [scenario.id for scenario in contract.scenarios],
        "queries": [query.id for query in contract.queries],
    }


def _not_found(kind: str, name: str, known: list[str]) -> dict:
    return {"error": f"{kind} '{name}' not found", "known": known}


def _describe_entity(spec: Spec, name: str) -> dict:
    cls = next((e for e in spec.entities if e.__name__ == name), None)
    if cls is None:
        return _not_found("entity", name, [e.__name__ for e in spec.entities])
    read_by = sorted(
        {
            a.id
            for a in spec.actions
            if any(_entity_cls(key) is cls for key, _ in _action_reads(spec, a))
        }
    )
    written_by = sorted(
        {
            a.id
            for a in spec.actions
            if any(field.entity_cls is cls for field, _ in _action_writes(a))
            or any(isinstance(e, (Create, Delete)) and e.target.entity_cls is cls for e in a.effect)
        }
    )
    return {
        "kind": "entity",
        "name": name,
        "fields": _fields_of(cls),
        "scopes": [
            {
                "id": scope.id,
                "instances": [repr(ref) for ref in scope],
                "initially_present": scope.initially_present,
            }
            for scope in spec.scopes
            if scope.entity_cls is cls
        ],
        "lifecycles": [lc.id for lc in spec.lifecycles if lc.entity_cls is cls],
        "read_by": read_by,
        "written_by": written_by,
        "presence_read_by": sorted(
            a.id
            for a in spec.actions
            if any(
                _entity_cls(key) is cls for key, name in _action_reads(spec, a) if name == PRESENT
            )
        ),
        "presence_written_by": sorted(
            a.id
            for a in spec.actions
            if any(isinstance(e, (Create, Delete)) and e.target.entity_cls is cls for e in a.effect)
        ),
        "invariants": [
            i.id
            for i in spec.invariants
            if any(_entity_cls(key) is cls for key, _ in _predicate_reads(i.expression))
        ],
    }


def _describe_event(spec: Spec, name: str) -> dict:
    cls = next((e for e in spec.events if e.__name__ == name), None)
    if cls is None:
        return _not_found("event", name, [e.__name__ for e in spec.events])
    emitted_by = []
    for a in spec.actions:
        for emitted in a.emits:
            if (emitted if isinstance(emitted, type) else type(emitted)) is cls:
                emitted_by.append({"action": a.id, "payload": _emit_str(emitted)})
    return {
        "kind": "event",
        "name": name,
        "fields": _fields_of(cls),
        "emitted_by": emitted_by,
    }


def _describe_invariant(spec: Spec, name: str) -> dict:
    inv = next((i for i in spec.invariants if i.id == name), None)
    if inv is None:
        return _not_found("invariant", name, [i.id for i in spec.invariants])
    from analint.validator.explorer import build_canonical_initials

    analysis = SliceAnalysis(spec)
    initials, _ = build_canonical_initials(spec) if analysis.neutral_modes else (None, None)
    return {
        "kind": "invariant",
        "id": inv.id,
        "label": inv.label,
        "expression": _describe(inv.expression),
        "entities": sorted(
            {_entity_cls(key).__name__ for key, _ in _predicate_reads(inv.expression)}
        ),
        "slice": analysis.invariant_slice(inv, initials).summary(),
    }


def _describe_action(spec: Spec, name: str) -> dict:
    action = next((a for a in spec.actions if a.id == name), None)
    if action is None:
        declaration = next((a for a in spec._declared_actions if a.id == name and a.params), None)
        if declaration is not None:
            return _describe_action_family(spec, declaration)
        families = [a.id for a in spec._declared_actions if a.params]
        return _not_found("action", name, [a.id for a in spec.actions] + families)
    return {
        "kind": "action",
        **_action_contract(action),
        "flows": _flows_for(spec, {action.id}),
        "scenarios": _scenarios_for(spec, {action.id}),
    }


def _action_contract(action: Action, renderer: ExpressionRenderer = _DEFAULT) -> dict:
    return {
        "id": action.id,
        "name": action.name,
        "description": action.description,
        "pre": [renderer.predicate(p) for p in action.pre],
        "explore_pre": [renderer.predicate(p) for p in action.explore_pre],
        "effect": [_effect_str(e, renderer) for e in action.effect],
        "post": [renderer.predicate(p) for p in action.post],
        "ensures": [renderer.predicate(p) for p in action.ensures],
        "emits": [_emit_str(e, renderer) for e in action.emits],
        "tags": list(action.tags),
    }


def _describe_action_family(spec: Spec, declaration: Action) -> dict:
    variants = [a.id for a in spec.actions if a.family == declaration.id]
    variant_ids = set(variants)
    return {
        "kind": "action_family",
        **_action_contract(declaration),
        "params": [
            {
                "name": param.name,
                "domain": [
                    value.__name__ if isinstance(value, type) else _describe_operand(value)
                    for value in param.domain
                ],
            }
            for param in declaration.params
        ],
        "where": [_describe(p) for p in declaration.where],
        "variant_count": len(variants),
        "variants": variants,
        "flows": _flows_for(spec, variant_ids),
        "scenarios": _scenarios_for(spec, variant_ids),
    }


def _snapshot_str(snapshot: Any) -> str:
    if snapshot.__dict__.get("_analint_present", True) is False:
        return f"Absent({instance_context_key(snapshot)!r})"
    return repr(snapshot)


def _initial_description(initial: Initial | None) -> dict | None:
    if initial is None:
        return None
    return {
        "vary": [_describe_operand(field) for field in initial.vary],
        "where": [_describe(p) for p in initial.where],
        "given": [_snapshot_str(snapshot) for snapshot in initial.given],
        "max_candidates": initial.max_candidates,
    }


def _describe_query(spec: Spec, name: str) -> dict:
    query = next((query for query in spec.queries if query.id == name), None)
    if query is None:
        return _not_found("query", name, [query.id for query in spec.queries])
    roots = _query_roots(spec, query)
    payload = {
        "kind": "query",
        "id": query.id,
        "type": type(query).__name__,
        "label": query.label,
        "predicate": (
            _describe(query.predicate)
            if isinstance(query, (Reachable, Unreachable, AlwaysHolds))
            else None
        ),
        "goal": _describe(query.goal) if isinstance(query, NoDeadEnd) else None,
        "where": (
            _describe(query.where)
            if isinstance(query, NoDeadEnd) and query.where is not None
            else None
        ),
        "max_states": query_budget(query, spec.max_states),
        "roots": roots,
    }
    if isinstance(query, Reachable):
        initial = roots["initial"]
        multiple = len(query.given_any) > 1 or (initial is not None and bool(initial["vary"]))
        # Inspection leaves roots unexpanded. A potentially multi-root start
        # uses the same conservative plan as any unresolved root set.
        payload["slice"] = (
            SliceAnalysis(spec).query_slice(query, None if multiple else []).summary()
        )
    elif isinstance(query, (Unreachable, AlwaysHolds)):
        from analint.validator.explorer import resolve_query_initials

        analysis = SliceAnalysis(spec)
        initials, _ = (
            resolve_query_initials(query, spec, intern=False)
            if analysis.neutral_modes
            else (None, None)
        )
        payload["slice"] = analysis.query_slice(query, initials).summary()
    return payload


def _query_roots(spec: Spec, query: Query) -> dict:
    own_roots = bool(query.given or query.given_any or query.initial is not None)
    supplementary = isinstance(query, DeadActions) and bool(query.given_any)
    return {
        "source": "canonical+given_any" if supplementary else "query" if own_roots else "canonical",
        "given": [_snapshot_str(snapshot) for snapshot in query.given],
        "given_any": [[_snapshot_str(snapshot) for snapshot in given] for given in query.given_any],
        "initial": _initial_description(
            query.initial if own_roots and not supplementary else spec.initial
        ),
    }


def _describe_lifecycle(spec: Spec, name: str) -> dict:
    lc = next((x for x in spec.lifecycles if x.id == name), None)
    if lc is None:
        return _not_found("lifecycle", name, [x.id for x in spec.lifecycles])
    reachable = lc.reachable_states()
    out = {
        "kind": "lifecycle",
        "id": lc.id,
        "field": _describe_operand(lc.field),
        "initial": _value_str(lc.initial),
        "transitions": [
            {"from": _value_str(source), "to": [_value_str(state) for state in targets]}
            for source, targets in lc.transitions.items()
        ],
        "terminal": [_value_str(s) for s in lc.terminal],
        "reachability_source": "declaration_default",
        "reachable": [_value_str(s) for s in reachable],
    }
    state_type = type(lc.initial)
    if issubclass(state_type, Enum):
        out["unreachable"] = [_value_str(s) for s in state_type if s not in reachable]
    return out


def _describe_flow(spec: Spec, name: str) -> dict:
    flow = next((f for f in spec.flows if f.id == name), None)
    if flow is None:
        return _not_found("flow", name, [f.id for f in spec.flows])
    return {
        "kind": "flow",
        "id": flow.id,
        **({"name": flow.name} if flow.name else {}),
        "description": flow.description,
        "given": [_snapshot_str(snapshot) for snapshot in flow.given],
        "steps": [_flow_step_str(s) for s in flow.steps],
    }


def _flow_step_str(step: Any) -> str:
    if isinstance(step, Action):
        return step.id
    if isinstance(step, Refused) and isinstance(step.action, Action):
        return f"refused: {step.action.id}"
    if isinstance(step, Assert):
        return f"assert: {_describe(step.predicate)}"
    if isinstance(step, Emitted):
        return f"emitted: {step.event_label()}"
    return repr(step)


def _describe_scenario(spec: Spec, name: str) -> dict:
    sc = next((s for s in spec.scenarios if s.id == name), None)
    if sc is None:
        return _not_found("scenario", name, [s.id for s in spec.scenarios])
    findings = scenario_input_findings(sc)
    return {
        "kind": "scenario",
        "id": sc.id,
        "name": sc.name,
        "action": sc.action.id,
        "given": [repr(inst) for inst in sc.given],
        "then": [_flow_step_str(t) if isinstance(t, Emitted) else repr(t) for t in sc.then],
        "expected": sc.expected.value,
        "tags": list(sc.tags),
        **({"findings": [finding.to_dict() for finding in findings]} if findings else {}),
    }


# ── refs <target> ───────────────────────────────────────────────────────────


def refs(spec: Spec, target: str, *, source_path: Path | None = None) -> dict:
    """Look up model elements first, then named declarations if source is available."""
    try:
        payload = _refs(spec, target, source_path)
    except _Unsliceable as exc:
        payload = _unsupported_dependency(exc)
    except EnabledError as exc:
        payload = {"error": f"Cannot analyze model dependencies: {exc}"}
    return {"schema": REFS_SCHEMA, **payload}


def _unsupported_dependency(exc: _Unsliceable) -> dict:
    return {
        "error": f"Cannot analyze model dependencies: unsupported {type(exc.args[0]).__name__}. "
        "Run 'analint check' on this spec and fix its structural errors."
    }


def _refs(spec: Spec, target: str, source_path: Path | None) -> dict:
    # Dots also occur in exact action ids, e.g. enum-valued bindings.
    owner, _, field = target.partition(".")
    fields = [
        cls
        for cls in [*spec.entities, *spec.events]
        if cls.__name__ == owner and field in all_fields(cls)
    ]
    entities = [e for e in spec.entities if e.__name__ == target]
    events = [e for e in spec.events if e.__name__ == target]
    actions = [a for a in spec.actions if a.id == target]
    families = [a for a in spec._declared_actions if a.id == target and a.params]
    if sum(map(len, (fields, entities, events, actions, families))) > 1:
        return {"error": f"Ambiguous target '{target}' matches multiple model elements"}
    if fields:
        return _refs_field(spec, fields[0], field)
    if entities:
        return {"target": target, **_describe_entity(spec, target)}
    if events:
        return {"target": target, **_describe_event(spec, target)}
    if actions:
        return _refs_actions(spec, target, actions)
    if families:
        variants = [a for a in spec.actions if a.family == target]
        return _refs_actions(spec, target, variants, family=families[0])
    for cls in [*spec.entities, *spec.events]:
        if cls.__name__ == owner:
            return _not_found("field", target, [f"{owner}.{key}" for key in all_fields(cls)])
    if source_path is not None and (target.isidentifier() or ".py:" in target):
        return source_refs(source_path, target)
    return {"error": f"Unknown field, entity, event, action or family '{target}'"}


def _query_predicates(query: Query) -> dict:
    if isinstance(query, DeadActions):
        return {}
    if isinstance(query, NoDeadEnd):
        return {"goal": query.goal, "where": query.where}
    return {"predicate": query.predicate}


def _refs_field(spec: Spec, cls: type, field_name: str) -> dict:
    def matches(ref: FieldRef) -> bool:
        return ref.entity_cls is cls and ref.field_name == field_name

    def reads_field(variables: set[Var]) -> bool:
        return any(name == field_name and _entity_cls(key) is cls for key, name in variables)

    def asserts_field(check: Any) -> bool:
        if isinstance(check, Emitted):
            return check.event_cls is cls and field_name in check.payload
        if isinstance(check, Assert):
            check = check.predicate
        return reads_field(_predicate_reads(check))

    written_by = []
    read_roles = {}
    event_bindings = []
    for a in spec.actions:
        for field, effect in _action_writes(a):
            if matches(field):
                entry = {"action": a.id, "effect": _effect_str(effect)}
                if isinstance(effect, Create):
                    entry["initialization"] = (
                        "explicit" if field_name in effect.fields else "default"
                    )
                written_by.append(entry)
        roles = [role for role, reads in _action_read_groups(spec, a).items() if reads_field(reads)]
        if roles:
            read_roles[a.id] = roles
        if "emits" not in roles:
            continue
        for emitted in a.emits:
            if isinstance(emitted, type):
                continue
            for f, v in emitted.__dict__.items():
                reads: set[Var] = set()
                _operand_vars(v, reads)
                if reads_field(reads):
                    event_bindings.append(
                        {"action": a.id, "event": type(emitted).__name__, "payload_field": f}
                    )

    queries = []
    for query in spec.queries:
        roles = [
            role
            for role, pred in _query_predicates(query).items()
            if pred is not None and reads_field(_predicate_reads(pred))
        ]
        if roles:
            queries.append({"id": query.id, "roles": roles})

    related = {w["action"] for w in written_by} | set(read_roles)
    emitted_by = []
    if issubclass(cls, Event):
        emitted_by = _describe_event(spec, cls.__name__)["emitted_by"]
        related.update(e["action"] for e in emitted_by)
    return {
        "kind": "field",
        "target": f"{cls.__name__}.{field_name}",
        "field": next(f for f in _fields_of(cls) if f["name"] == field_name),
        "written_by": written_by,
        "read_by": sorted(read_roles),
        "read_roles": read_roles,
        "invariants": [
            i.id for i in spec.invariants if reads_field(_predicate_reads(i.expression))
        ],
        "lifecycles": [lc.id for lc in spec.lifecycles if matches(lc.field)],
        "event_bindings": event_bindings,
        "emitted_by": emitted_by,
        "queries": queries,
        "related_scenarios": sorted(_scenarios_for(spec, related)),
        "related_flows": sorted(_flows_for(spec, related)),
        "scenario_assertions": [
            s.id for s in spec.scenarios if any(asserts_field(check) for check in s.then)
        ],
        "flow_assertions": [
            f.id
            for f in spec.flows
            if any(asserts_field(s) for s in f.steps if isinstance(s, (Assert, Emitted)))
        ],
    }


def _action_uses(spec: Spec, actions: list[Action], family: Action | None) -> dict:
    """Visit direct use sites. A step does not inherit probes in the action's body."""
    selected = {id(a) for a in actions}
    declaration = family
    if family is None and actions[0].family:
        declaration = next(
            (a for a in spec._declared_actions if a.params and a.id == actions[0].family), None
        )

    invocations = []
    refusals = []
    probes = []
    scenarios = []
    flows = []

    def match_probe(node: _Enabled) -> str | None:
        if id(node.action) in selected:
            check_bindings(node)
            return "exact"
        if declaration is None or node.action is not declaration:
            return None
        check_bindings(node)
        # Match lower_enabled's literal filter against the already admitted
        # variants. This respects where= without constructing new actions.
        literals = {k: v for k, v in node.bindings.items() if is_literal_operand(v)}
        for variant in actions:
            binding = variant._bindings
            if binding is not None and all(binding[k] == v for k, v in literals.items()):
                return "exact" if len(literals) == len(declaration.params) else "possible"
        return "filtered" if family is not None else None

    def inspect(root: Any, kind: str, owner: str, role: str, **location: int) -> None:
        # model_nodes follows binding expressions but stops at the referenced action.
        seen = set()
        for node in model_nodes([root]):
            if not isinstance(node, _Enabled):
                continue
            match = match_probe(node)
            if match is None:
                continue
            expression = _describe(node)
            if expression in seen:
                continue
            seen.add(expression)
            probes.append(
                {
                    "kind": kind,
                    "id": owner,
                    "role": role,
                    **location,
                    "expression": expression,
                    "match": match,
                }
            )

    for action in spec.actions:
        for role in ("pre", "explore_pre", "effect", "post", "ensures", "emits"):
            inspect(getattr(action, role), "action", action.id, role)
    for scenario in spec.scenarios:
        if id(scenario.action) in selected:
            scenarios.append(scenario.id)
            uses = refusals if scenario.expected is Expect.FAIL else invocations
            uses.append({"kind": "scenario", "id": scenario.id, "action": scenario.action.id})
        inspect(scenario.then, "scenario", scenario.id, "then")
    for flow in spec.flows:
        used = False
        for index, step in enumerate(flow.steps, start=1):
            if isinstance(step, Assert):
                inspect(step.predicate, "flow", flow.id, "assert", step=index)
            elif (action := step_action(step)) is not None and id(action) in selected:
                used = True
                uses = refusals if isinstance(step, Refused) else invocations
                uses.append({"kind": "flow", "id": flow.id, "step": index, "action": action.id})
        if used:
            flows.append(flow.id)
    for invariant in spec.invariants:
        inspect(invariant.expression, "invariant", invariant.id, "expression")
    for query in spec.queries:
        for role, predicate in _query_predicates(query).items():
            inspect(predicate, "query", query.id, role)
    return {
        "scenarios": scenarios,
        "flows": flows,
        "invocations": invocations,
        "expected_refusals": refusals,
        "enabled_checks": probes,
    }


def _refs_actions(
    spec: Spec, target: str, actions: list[Action], *, family: Action | None = None
) -> dict:
    reads: set[Var] = set()
    for action in actions:
        reads.update(_action_reads(spec, action))
    effects = [e for a in actions for e in a.effect]
    result = {
        "kind": "action_family" if family else "action",
        "target": target,
        "reads": sorted({_describe_operand(r) for r in _field_refs(reads)}),
        "writes": [_effect_str(e) for e in effects],
        "presence_reads": sorted(
            repr(key) if isinstance(key, InstanceRef) else key.__name__
            for key, name in reads
            if name == PRESENT
        ),
        "presence_writes": [
            {"instance": repr(e.target), "present": isinstance(e, Create)}
            for e in effects
            if isinstance(e, (Create, Delete))
        ],
        "emits": [_emit_str(e) for a in actions for e in a.emits],
        **_action_uses(spec, actions, family),
    }
    if family:
        result.update(variant_count=len(actions), variants=[a.id for a in actions])
    return result
