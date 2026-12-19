"""Navigate impact's source graph before editing a specification."""

from __future__ import annotations

from collections import deque
from pathlib import Path

from analint.impact import SOURCE_LIMITATIONS, _Definition, _snapshot
from analint.loader.python_loader import LoadError, _package_context, resolve_entry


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


def source_refs(path: Path, target: str, to: str | None = None) -> dict:
    """Resolve names only among declarations reachable from the entry's local imports."""
    report = {
        "schema": "analint.source_refs/v1",
        "scope": "python_source",
        "target": target,
        "limitations": [
            *SOURCE_LIMITATIONS,
            "Source references do not establish which checks execute a rule.",
        ],
    }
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
