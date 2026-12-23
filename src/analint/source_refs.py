"""Navigate impact's source graph before editing a specification."""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from pathlib import Path
from types import ModuleType
from typing import TypedDict

from analint.impact import (
    SOURCE_LIMITATIONS,
    _Definition,
    _loop_review,
    _snapshot,
    _source_pair,
    _statement_changes,
)
from analint.loader.python_loader import LoadError, _package_context, resolve_entry
from analint.models.flow import step_action
from analint.models.param import _binding_owners
from analint.models.root import Spec


def _chain(definitions: dict[str, _Definition], start: str, end: str) -> list[str]:
    """One deterministic shortest path, following reads from consumer to dependency."""
    pending = deque([start])
    via = {start: start}
    while pending:
        current = pending.popleft()
        if current == end:
            path = [end]
            while path[-1] != start:
                path.append(via[path[-1]])
            return path[::-1]
        for ref in sorted(definitions[current].reads):
            if ref not in via:
                via[ref] = current
                pending.append(ref)
    return []


class _ActionPath(TypedDict):
    id: str
    kind: str
    binding: str
    chain: list[dict]
    scenarios: list[str]
    flows: list[str]


def _action_paths(
    root: Path,
    definitions: dict[str, _Definition],
    keys: list[str],
    spec: Spec,
    modules: list[ModuleType],
) -> tuple[list[_ActionPath], dict[str, _ActionPath]]:
    """One path per declaration, also indexed by concrete registered action ID."""
    declared = {id(action): action for action in spec._declared_actions}
    bindings = {}
    groups = {}
    for module in modules:
        filename = vars(module).get("__file__")
        if not filename:
            continue
        path = Path(filename).resolve()
        if not path.is_relative_to(root):
            continue
        for name, value in vars(module).items():
            binding = f"{path.relative_to(root)}:{name}"
            if binding not in definitions:
                continue
            if id(value) in declared:
                bindings[binding] = [declared[id(value)]]
            elif type(value) in (dict, list, tuple):
                members = value.values() if type(value) is dict else value
                groups[binding] = [a for a in members if id(a) in declared]

    # A collection may assemble unrelated declarations. Use it as evidence
    # only for actions without their own binding, and label that weaker link.
    named = {id(items[0]) for items in bindings.values()}
    for name, items in groups.items():
        bindings[name] = [a for a in items if id(a) not in named]

    # Reverse the read graph once. An alias cannot register a second action.
    users = defaultdict(list)
    for name in sorted(definitions):
        for dependency in definitions[name].reads:
            users[dependency].append(name)
    pending = deque(keys)
    via = {key: key for key in keys}
    found: dict[int, _ActionPath] = {}
    while pending:
        name = pending.popleft()
        for action in bindings.get(name, ()):
            if id(action) in found:
                continue
            chain = [name]
            while chain[-1] != via[chain[-1]]:
                chain.append(via[chain[-1]])
            found[id(action)] = {
                "id": action.id,
                "kind": "action_family" if action.params else "action",
                "binding": "group" if name in groups else "direct",
                "chain": [{"id": n, "line": definitions[n].line} for n in reversed(chain)],
                "scenarios": [],
                "flows": [],
            }
        for user in users[name]:
            if user not in via:
                via[user] = name
                pending.append(user)

    # Join bound steps by object identity, exactly as model refs does.
    owners = _binding_owners(spec._declared_actions)
    by_action = {}
    for action in spec.actions:
        declaration = owners.get(id(action), action)
        if id(declaration) in found:
            by_action[id(action)] = found[id(declaration)]
    for scenario in spec.scenarios:
        if (row := by_action.get(id(scenario.action))) is not None:
            row["scenarios"].append(scenario.id)
    for flow in spec.flows:
        seen = set()
        for step in flow.steps:
            row = by_action.get(id(step_action(step)))
            if row is not None and id(row) not in seen:
                row["flows"].append(flow.id)
                seen.add(id(row))
    concrete = {a.id: by_action[id(a)] for a in spec.actions if id(a) in by_action}
    return sorted(found.values(), key=lambda row: row["id"]), concrete


def _registration(key: str, definition: _Definition) -> tuple[set[str], str] | None:
    """Separate an explicit action list from the rest of a Spec or Contract."""
    node = definition.node
    if not isinstance(node, ast.Assign | ast.AnnAssign) or not isinstance(node.value, ast.Call):
        return None
    call = node.value
    if not isinstance(call.func, ast.Name) or call.func.id not in {"Spec", "Contract"}:
        return None
    names = set()
    other = []
    for kw in call.keywords:
        if kw.arg != "actions":
            other.append(kw)
            continue
        if not isinstance(kw.value, ast.List | ast.Tuple):
            return None
        for item in kw.value.elts:
            if not isinstance(item, ast.Name):
                return None
            names.add(definition.imports.get(item.id, f"{key.rpartition(':')[0]}:{item.id}"))
    return names, ast.dump(ast.Call(func=call.func, args=call.args, keywords=other))


def firing_scope(base: str, path: Path, spec: Spec, modules: list[ModuleType]) -> dict:
    """Scope notes by source links and expose edits outside those links."""
    root, _, commit, before, after = _source_pair(base, path)
    old, new = before.definitions, after.definitions
    changed = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    pending = changed.copy()
    seeds = changed & new.keys()
    for key in changed & old.keys() & new.keys():
        prev, current = _registration(key, old[key]), _registration(key, new[key])
        if prev is None or current is None:
            continue
        added = current[0] - prev[0]
        seeds.update(added)
        if added and prev[0] <= current[0] and prev[1] == current[1]:
            pending.remove(key)
            pending.update(added)

    paths, concrete = _action_paths(root, new, sorted(seeds), spec, modules)
    # A shortest path can hide a second edited dependency of the same action.
    seen = set()
    stack = [row["chain"][-1]["id"] for row in paths]
    while stack:
        key = stack.pop()
        if key not in seen:
            seen.add(key)
            stack.extend(new[key].reads)

    reasons = []
    if pending - seen:
        reasons.append("declarations outside the action graph")
    if _loop_review(before, after):
        reasons.append("top-level loops")
    if _statement_changes(before.statements, after.statements):
        reasons.append("top-level statements")
    scope = {"base": commit, "actions": sorted(concrete)}
    if reasons:
        scope["warning"] = (
            f"Coverage filter may miss changes to {', '.join(reasons)}. "
            "Rerun without --base to review all firing gaps."
        )
    return scope


def source_refs(
    path: Path,
    target: str,
    to: str | None = None,
    *,
    model: tuple[Spec, list[ModuleType]] | None = None,
) -> dict:
    """Resolve names only among declarations reachable from the entry's local imports."""
    report = {
        "schema": "analint.source_refs/v1",
        "scope": "python_source",
        "target": target,
        "limitations": [
            *SOURCE_LIMITATIONS,
            "Source references do not establish which checks execute a rule. "
            "Use refs --actions on a trusted spec to find actions and examples.",
        ],
    }
    if model is not None:
        report.update(schema="analint.action_refs/v1", scope="registered_actions")
        report["limitations"] = [
            "Only statically linked top-level declarations bound to registered actions or families.",
            "Group paths reach a collection, not necessarily every member.",
            "Dynamic bindings and re-exports may be missing.",
            "Listed scenarios and flows invoke the action or expect refusal. They do not prove rule coverage.",
        ]
    try:
        entry = resolve_entry(path)
        if entry.suffix != ".py" or ".venv" in entry.parts:
            raise ValueError(f"Expected a Python spec entry, got {entry}")
        root, _ = _package_context(entry)
        relative = entry.relative_to(root)
        definitions = _snapshot(root, relative, None).definitions
    except (LoadError, OSError, ValueError, SyntaxError, RecursionError) as exc:
        return {**report, "error": str(exc)}

    def location(key: str) -> dict:
        return {"id": key, "line": definitions[key].line}

    report["entry"] = str(relative)
    resolved = []
    for name in [target] if to is None else [target, to]:
        matches = sorted(k for k in definitions if k == name or k.rpartition(":")[2] == name)
        if not matches:
            return {**report, "error": f"Unknown source declaration '{name}'"}
        if len(matches) > 1:
            return {
                **report,
                "error": f"Ambiguous source declaration '{name}'. Use an id from candidates.",
                "candidates": [location(k) for k in matches],
            }
        resolved.append(matches[0])

    key = resolved[0]
    if to is not None:
        chain = _chain(definitions, key, resolved[1])
        return {**report, "to": to, "chain": [location(k) for k in chain]}

    if model is not None:
        paths, _ = _action_paths(root, definitions, [key], *model)
        return {
            **report,
            "definition": location(key),
            "actions": paths,
        }

    definition = definitions[key]
    return {
        **report,
        "definition": location(key),
        "reads": [
            {**location(dep), "at": sorted(definition.uses[dep])}
            for dep in sorted(definition.reads)
        ],
        "used_by": [
            {**location(user), "at": sorted(definitions[user].uses[key])}
            for user in sorted(definitions)
            if key in definitions[user].reads
        ],
    }
