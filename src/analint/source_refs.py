"""Navigate impact's source graph before editing a specification."""

from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, TypedDict

from analint.impact import (
    SOURCE_LIMITATIONS,
    _Definition,
    _impact_report,
    _loop_review,
    _Snapshot,
    _snapshot,
    _source_pair,
    _statement_changes,
)
from analint.loader.python_loader import LoadError, _package_context, resolve_entry
from analint.models.flow import step_action
from analint.models.param import _binding_owners
from analint.models.root import Spec

if TYPE_CHECKING:
    from analint.example_trials import Trial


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
    *,
    direct_only: bool = False,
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
            elif not direct_only and type(value) in (dict, list, tuple):
                members = value.values() if type(value) is dict else value
                groups[binding] = [a for a in members if id(a) in declared]

    # A collection may assemble unrelated declarations. Use it as evidence
    # only for actions without their own binding, and label that weaker link.
    named = {id(items[0]) for items in bindings.values()}
    for name, items in groups.items():
        bindings[name] = [a for a in items if id(a) not in named]

    # Reverse the read graph once. An alias cannot register a second action.
    users = defaultdict(list)
    if not direct_only:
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


def affected_actions(
    base: str, path: Path, spec: Spec, modules: list[ModuleType]
) -> tuple[str, list[str], bool]:
    """Resolve edited declarations to concrete action IDs and disclose source edits."""
    root, _, commit, before, after = _source_pair(base, path)
    concrete, edited = _affected_actions(root, before, after, spec, modules)
    return commit, sorted(concrete), edited


def _affected_actions(
    root: Path, before: _Snapshot, after: _Snapshot, spec: Spec, modules: list[ModuleType]
) -> tuple[dict[str, _ActionPath], bool]:
    keys = sorted(k for k, item in after.definitions.items() if item != before.definitions.get(k))
    _, concrete = _action_paths(root, after.definitions, keys, spec, modules)
    edited = bool(
        keys
        or before.definitions.keys() - after.definitions.keys()
        or _loop_review(before, after)
        or _statement_changes(before.statements, after.statements)
    )
    return concrete, edited


def review_changes(
    base: str, path: Path, spec: Spec, modules: list[ModuleType]
) -> tuple[str, dict[str, _ActionPath], bool, dict, dict[str, dict[int, Trial]], dict | None]:
    """Keep the source inventory and registered-action scope on the same revision pair."""
    from analint.guard_restorations import (
        _SourceRestorations,
        equivalent_guard_rewrite,
        exact_description_edit,
        exact_integer_effect_edit,
        exact_name_extraction,
        exact_scenario_additions,
        prepare_restorations,
    )

    loaded_files = [
        Path(filename).absolute()
        for module in modules
        if (filename := vars(module).get("__file__"))
    ]
    root, relative, commit, before, after = _source_pair(
        base, path, track_source=True, additional_entries=loaded_files
    )
    report = _impact_report(relative, commit, before, after)
    concrete, edited = _affected_actions(root, before, after, spec, modules)
    # A newly explicit registration has a named current member as evidence,
    # even if an opaque base registration prevents proving its absence there.
    registered = [
        row["key"]
        for row in report["action_membership_review"]
        if "key" in row and row["after"] is not None and "unresolved" not in row["after"]
    ]
    if registered:
        _, registrations = _action_paths(
            root, after.definitions, registered, spec, modules, direct_only=True
        )
        for action_id, path_info in registrations.items():
            concrete.setdefault(action_id, path_info)
    # Keep a syntax-level fallback for changes outside the inventories, including
    # imports and declaration order. Line numbers and comments are absent.
    report["source_edits"] = sorted(
        name
        for name in before.module_syntax.keys() | after.module_syntax.keys()
        if before.module_syntax.get(name) != after.module_syntax.get(name)
    )
    reasons = {
        "changed_action_rules": "Business rule changes need coverage review.",
        "changed_field_rules": "Field rule changes need coverage review.",
        "action_membership_review": "Action registration changes need review.",
        "changed_checks": "Changed checks or exploration inputs need review.",
        "check_dependency_review": "Changes to check dependencies need review.",
        "membership_review": "Check registration changes need review.",
        "unresolved_check_review": "Opaque check inputs need review.",
        "loop_review": "Changed module-level loops need review.",
        "statement_review": "Changed module-level statements need review.",
        "lost_references": "Dropped source references need review.",
        "review": "Shared reference changes need review.",
        "comparison_review": "Comparison changes relative to peers need review.",
        "added": "Added declarations need review.",
        "removed": "Removed declarations need review.",
        "changed": "Changed declarations need review. The inventory may cover only some edits.",
        "source_edits": "Source edits may affect behavior outside the static inventory.",
    }
    report["open_reasons"] = {key: reason for key, reason in reasons.items() if report[key]}
    source = _SourceRestorations(root, before, after, spec, modules)
    restorations, trials = prepare_restorations(source, report["changed_action_rules"])
    report.update(restorations)
    rewrite = None
    compared_files = {root / name for name in after.module_syntax}
    # Review extra loaded sources without widening the static rewrite proof.
    if not (before.supplemented or after.supplemented) and all(
        (filename := vars(module).get("__file__")) and Path(filename).resolve() in compared_files
        for module in modules
    ):
        action_ids = sorted(concrete)
        rewrite = exact_name_extraction(source, report, action_ids)
        if rewrite is None:
            rewrite = exact_description_edit(source, report, action_ids)
        if rewrite is None:
            rewrite = exact_scenario_additions(source, report)
        if rewrite is None and trials["effect"]:
            rewrite = exact_integer_effect_edit(source, report, action_ids, trials["effect"])
        if rewrite is None and trials["pre"]:
            rewrite = equivalent_guard_rewrite(before, after, report, action_ids, trials["pre"])
    return commit, concrete, edited or bool(report["open_reasons"]), report, trials, rewrite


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
