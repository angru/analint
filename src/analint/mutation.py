"""Experimental, per-action example coverage. Never edit the loaded declarations."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from analint.impact import _loop_review, _snapshot, _source_pair, _statement_changes
from analint.loader.python_loader import _package_context, resolve_entry
from analint.models.action import Action
from analint.models.effect import Add, Create, Delete, Set, Subtract
from analint.models.entity import EntityMeta
from analint.models.flow import Assert, Flow, Refused, step_action
from analint.models.predicate import Not, _Eq
from analint.models.quantifier import Present
from analint.models.root import Spec
from analint.models.scenario import Scenario
from analint.models.scope import field_context_key
from analint.mutation_selection import Changes, Selection
from analint.query import _effect_str
from analint.reporter.base import Verdict
from analint.source_refs import _action_paths
from analint.validator.engine import PreparedModel, validate_spec
from analint.validator.explorer import state_key
from analint.validator.flow_runner import run_flow
from analint.validator.kernel import Outcome, build_plan, step
from analint.validator.run_budget import run_bounded
from analint.validator.scenario_runner import run_scenario
from analint.validator.state_checks import build_snapshot_context, check_invariants
from analint.validator.structural import _describe


@dataclass
class Trial:
    action: Action
    variant: Action
    part: str
    index: int
    rule: str

    @property
    def id(self) -> str:
        return f"{self.action.id}.{self.part}.{self.index}"

    def substitute(self, flow: Flow) -> Flow:
        steps = list(flow.steps)
        for i, entry in enumerate(steps):
            if step_action(entry) is self.action:
                steps[i] = Refused(self.variant) if isinstance(entry, Refused) else self.variant
        return replace(flow, steps=steps)


def _detected(spec: Spec, examples: list[Scenario | Flow], trial: Trial | None) -> str | None:
    for example in examples:
        if isinstance(example, Flow):
            result = run_flow(trial.substitute(example) if trial else example, spec)
        else:
            case = example.model_copy(update={"action": trial.variant}) if trial else example
            result = run_scenario(case, spec)
        if not result.passed:
            return example.id
    return None


def _checkpoint(trial: Trial, post: dict) -> Assert:
    effect = trial.action.effect[trial.index]
    if isinstance(effect, Create):
        return Assert(Present(effect.target))
    if isinstance(effect, Delete):
        return Assert(Not(Present(effect.target)))
    assert isinstance(effect, Set | Add | Subtract)
    field = effect.field
    return Assert(field == getattr(post[field_context_key(field)], field.field_name))


def _snippet(spec: Spec, bindings: dict, start: Flow | Scenario, flow: Flow) -> str | None:
    """Render a standalone hypothesis only for steps with importable names."""
    imports = {"Flow": "analint"}

    def ref(obj: Any) -> str:
        # A generated example/action may be registered only in a collection.
        # Look it up by stable ID on the imported root, never by list position.
        if id(obj) not in bindings and isinstance(obj, Flow | Scenario | Action):
            collection = {Flow: "flows", Scenario: "scenarios", Action: "actions"}[type(obj)]
            return f"next(x for x in {ref(spec)}.{collection} if x.id == {obj.id!r})"
        module, name = bindings[id(obj)]
        if name in {"Assert", "Flow", "Refused"} or imports.setdefault(name, module) != module:
            raise KeyError(name)
        return name

    def literal(value: Any) -> str:
        if isinstance(value, Enum):
            return f"{ref(type(value))}.{value.name}"
        if value is None or type(value) in (str, bool, int):
            return repr(value)
        return ref(value)

    def call(action: Action) -> str:
        if not action.family or any(a is action for a in spec._declared_actions):
            return ref(action)
        family = next(
            (a for a in spec._declared_actions if a.params and a.id == action.family), None
        )
        if family is None or id(family) not in bindings:
            return ref(action)
        args = ", ".join(f"{k}={literal(v)}" for k, v in (action._bindings or {}).items())
        return f"{ref(family)}.bind({args})"

    try:
        given = ref(start)
        steps = []
        for entry in flow.steps:
            if isinstance(entry, Refused):
                imports["Refused"] = "analint"
                steps.append(f"Refused({call(entry.action)})")
            elif isinstance(entry, Assert):
                pred = entry.predicate
                if not isinstance(pred, _Eq):
                    return None
                imports["Assert"] = "analint"
                owner = ref(field_context_key(pred.left))
                steps.append(f"Assert({owner}.{pred.left.field_name} == {literal(pred.right)})")
            elif isinstance(entry, Action):
                steps.append(call(entry))
    except KeyError:
        return None
    lines = sorted(f"from {module} import {name}" for name, module in imports.items())
    lines.extend(["", f"probe = Flow(given={given}.given, steps=["])
    lines.extend(f"    {step}," for step in steps)
    return "\n".join([*lines, "])", ""])


def _witness(
    spec: Spec,
    trial: Trial,
    start: Flow | Scenario,
    path: tuple[Action, ...],
    ctx: dict,
    post: dict | None,
    bindings: dict,
) -> dict | None:
    """Replay the entire candidate both ways, including earlier uses of the same action."""
    result = step(spec, trial.variant, ctx, explain=False)
    flow = Flow(given=start.given, steps=[*path])
    if trial.part == "pre":
        if result.outcome is not Outcome.ACCEPTED:
            return None
        flow.steps.append(Refused(trial.action))
        expected = "refused"
    else:
        assert post is not None
        if result.post_context is not None and state_key(post) == state_key(result.post_context):
            return None
        checkpoint = _checkpoint(trial, post)
        flow.steps.extend([trial.action, checkpoint])
        expected = _describe(checkpoint.predicate)
    if not run_flow(flow, spec).passed or run_flow(trial.substitute(flow), spec).passed:
        return None
    witness = {
        "given_from": start.id,
        "given_kind": "scenario" if isinstance(start, Scenario) else "flow",
        "actions": [a.id for a in (*path, trial.action)],
        "expected": expected,
    }
    if bindings and (snippet := _snippet(spec, bindings, start, flow)):
        witness["python"] = snippet
    return witness


def _search(
    spec: Spec,
    trials: list[Trial],
    starts: Sequence[Flow | Scenario],
    depth: int,
    max_states: int,
    bindings: dict,
) -> tuple[dict, int]:
    """Bounded multi-source BFS. Only real, invariant-preserving steps can extend a path."""
    if not trials or not starts:
        return {}, 0
    pending = deque()
    seen = set()

    def enqueue(start: Flow | Scenario, path: tuple[Action, ...], ctx: dict) -> None:
        if len(seen) >= max_states:
            return
        key = state_key(ctx)
        if key not in seen and not check_invariants(spec, ctx, "INVARIANT"):
            seen.add(key)
            pending.append((start, path, ctx))

    for flow in starts:
        enqueue(flow, (), build_snapshot_context(spec, flow.given))
    plans = {a.id: build_plan(a, spec.lifecycles) for a in spec.actions}
    targets: dict[str, list[Trial]] = {}
    for trial in trials:
        targets.setdefault(trial.action.id, []).append(trial)
    found = {}
    while pending and len(found) < len(trials):
        start, path, ctx = pending.popleft()
        for group in targets.values():
            action = group[0].action
            plan = plans[action.id]
            base = step(spec, action, ctx, plan=plan, explain=False)
            for trial in group:
                if trial.id in found:
                    continue
                if trial.part == "pre":
                    if base.outcome is not Outcome.REJECTED:
                        continue
                    # A true guard cannot account for this refusal. With scoped
                    # presence prerequisites the kernel must make that decision.
                    _, keys, prereqs, holds = plan.guards[trial.index]
                    if not prereqs and keys <= ctx.keys():
                        try:
                            if holds(ctx):
                                continue
                        except Exception:
                            continue
                elif base.outcome is not Outcome.ACCEPTED:
                    continue
                witness = _witness(spec, trial, start, path, ctx, base.post_context, bindings)
                if witness:
                    found[trial.id] = witness
        if len(path) >= depth or len(seen) >= max_states:
            continue
        for action in spec.actions:
            plan = plans[action.id]
            if not plan.changed <= ctx.keys() or any(
                not keys <= ctx.keys() for _, keys, _, _ in plan.guards
            ):
                continue
            result = step(spec, action, ctx, plan=plan, explain=False)
            if result.outcome is Outcome.ACCEPTED and not result.findings:
                assert result.post_context is not None
                enqueue(start, (*path, action), result.post_context)
    return found, len(seen)


def _properties(spec: Spec, trial: Trial | None, seconds: float) -> tuple[Verdict, bool]:
    # Examples have already run. Keep the original declarations for predicates
    # such as Enabled, and substitute just the executable transition.
    actions = (
        spec.actions
        if trial is None
        else [trial.variant if a is trial.action else a for a in spec.actions]
    )
    model = spec.model_copy(update={"actions": actions, "flows": [], "scenarios": []})
    result = run_bounded(lambda: validate_spec(model, fast=True), seconds, None)
    if result.interruption is not None:
        return Verdict.INCONCLUSIVE, True
    return result.verdict, False


def experiment(
    spec: Spec,
    actions: list[Action],
    depth: int,
    max_states: int,
    properties: bool = False,
    bindings: dict | None = None,
    selection: dict[str, Selection] | None = None,
    property_timeout: float = 60.0,
) -> dict:
    missed = []
    detected = {}
    selected = {id(a) for a in actions}
    starts = [f for f in spec.flows if any(id(step_action(e)) in selected for e in f.steps)]
    for action in actions:
        examples: list[Scenario | Flow] = [s for s in spec.scenarios if s.action is action]
        examples.extend(f for f in starts if any(step_action(e) is action for e in f.steps))
        if (failed := _detected(spec, examples, None)) is not None:
            return {"error": f"Original example failed: {failed}"}
        for part in ("pre", "effect"):
            items = getattr(action, part)
            for i, item in enumerate(items):
                if selection is not None and (part, i) not in selection[action.id]:
                    continue
                variant = action.model_copy(update={part: items[:i] + items[i + 1 :]})
                rule = _describe(item) if part == "pre" else _effect_str(item)
                trial = Trial(action, variant, part, i, rule)
                failed = _detected(spec, examples, trial)
                if failed is None:
                    missed.append(trial)
                else:
                    detected[trial.id] = failed

    found, states = _search(spec, missed, starts, depth, max_states, bindings or {})
    remaining = [t for t in missed if t.id not in found]
    # A wider first layer can crowd out deeper paths from relevant flows.
    # Preserve those results, then give only unresolved trials a second pass.
    other_states = 0
    if remaining:
        unresolved = {id(t.action) for t in remaining}
        direct = {id(f) for f in starts}
        extra: list[Flow | Scenario] = [s for s in spec.scenarios if id(s.action) in unresolved]
        extra.extend(f for f in spec.flows if id(f) not in direct)
        more, other_states = _search(spec, remaining, extra, depth, max_states, bindings or {})
        found.update(more)
        remaining = [t for t in remaining if t.id not in more]
    comparisons = {}
    smt = find_spec("z3") is not None
    if remaining and smt:
        from analint.mutation_smt import compare

        comparisons = compare(spec, remaining)
    rows = []
    same = [key for key, verdict in comparisons.items() if verdict == "same"]
    if properties and len(missed) > len(same):
        baseline, interrupted = _properties(spec, None, property_timeout)
        if interrupted:
            return {"error": "Original property check timed out. Increase --property-timeout."}
        if baseline != Verdict.PASS:
            return {"error": "Original property checks did not pass"}
    for trial in missed:
        status = comparisons.get(trial.id, "unknown")
        if status == "same":
            continue
        if properties:
            verdict, interrupted = _properties(spec, trial, property_timeout)
            if verdict == Verdict.FAIL:
                detected[trial.id] = "property check"
                continue
        row = {
            "id": trial.id,
            "action": trial.action.id,
            "rule": trial.rule,
            "status": "witness" if trial.id in found else status,
        }
        if trial.id in found:
            row["flow"] = found[trial.id]
        if properties:
            row["properties"] = verdict.value
            if interrupted:
                row["property_timeout"] = property_timeout
        rows.append(row)
    return {
        "schema": "analint.mutate/experimental",
        "actions": [a.id for a in actions],
        "total": len(rows) + len(same) + len(detected),
        "detected": detected,
        "same_transition": len(same),
        "same_transition_ids": same,
        "properties": properties,
        "smt_available": smt,
        "search": {
            "states": states,
            "additional_states": other_states,
            "max_states": max_states,
            "depth": depth,
        },
        "review": rows,
    }


def mutate(
    prepared: PreparedModel,
    path: Path,
    base: str | None,
    names: list[str],
    depth: int,
    max_states: int,
    properties: bool,
    full: bool = False,
    property_timeout: float = 60.0,
) -> dict:
    spec = prepared.spec
    assert spec is not None
    entry = resolve_entry(path)
    try:
        if base is not None:
            root, _, commit, before, after = _source_pair(base, path)
            definitions = after.definitions
            keys = sorted(k for k in definitions if definitions[k] != before.definitions.get(k))
        else:
            root, _ = _package_context(entry)
            definitions = _snapshot(root, entry.relative_to(root), None).definitions
            keys = sorted(definitions)
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        if base is not None:
            return {"error": str(exc)}
        definitions, keys = {}, []
    _, paths = _action_paths(root, definitions, keys, spec, prepared.modules)
    locations = {key: p["chain"][-1] for key, p in paths.items()}
    if base is not None:
        actions = [a for a in spec.actions if a.id in locations]
    else:
        wanted = set(names)
        actions = [a for a in spec.actions if a.id in wanted or (a.family and a.family in wanted)]
        unknown = wanted - {a.id for a in actions} - {a.family for a in actions}
        if unknown:
            return {"error": f"Unknown action(s): {', '.join(sorted(unknown))}"}
    entities: dict[str, type] = {}
    bindings = {}
    for module in prepared.modules:
        filename = vars(module).get("__file__")
        if not filename or not Path(filename).resolve().is_relative_to(root):
            continue
        file = Path(filename).resolve()
        name = "analint_spec" if file == entry else module.__name__
        if name.startswith("_analint_entry_"):
            continue
        local = file.relative_to(root)
        for key, value in vars(module).items():
            if isinstance(value, EntityMeta):
                entities[f"{local}:{key}"] = value
            if key.isidentifier() and not key.startswith("_"):
                # Prefer the defining module over any incidental re-export.
                if f"{local}:{key}" in definitions or (
                    isinstance(value, type) and value.__module__ == module.__name__
                ):
                    bindings[id(value)] = (name, key)
                else:
                    bindings.setdefault(id(value), (name, key))
    selection = None
    if base is not None and not full:
        changes = Changes(before.definitions, definitions, entities)
        selection = {a.id: changes.select(locations[a.id]["id"], a) for a in actions}
        actions = [a for a in actions if selection[a.id]]
    with prepared.memo.activate():
        report = experiment(
            spec, actions, depth, max_states, properties, bindings, selection, property_timeout
        )
    if "error" in report:
        return report
    if base is not None:
        report.update(
            base=commit,
            full=full,
            loop_review=_loop_review(before, after),
            statement_review=_statement_changes(before.statements, after.statements),
        )
    for row in report["review"]:
        row["source"] = locations.get(row["action"])
    return report
