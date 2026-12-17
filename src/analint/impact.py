"""Read-only Python source comparison. Never import either revision of the spec."""

from __future__ import annotations

import ast
import os
import subprocess
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from analint.loader.python_loader import LoadError, resolve_entry

IMPACT_SCHEMA = "analint.impact/v1"


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "--literal-pathspecs", *args],
        cwd=root,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "Git command failed")
    return result.stdout


@dataclass
class _Definition:
    body: str
    reads: set[str]


def _declared_names(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _reads(node: ast.stmt, module: Path, imports: dict[str, str]) -> set[str]:
    # Avoid attributing a parameter or comprehension binding to a module constant.
    local = {n.arg for n in ast.walk(node) if isinstance(n, ast.arg)}
    local.update(
        n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    )
    refs = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in local:
            refs.add(imports.get(n.id, f"{module}:{n.id}"))
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            alias = n.value.id
            if alias in imports and alias not in local:
                refs.add(f"{imports[alias]}:{n.attr}")
    return refs


def _snapshot(root: Path, entry: Path, commit: str | None) -> dict[str, _Definition]:
    """Follow explicit package-relative source imports below the spec entry."""
    directory = entry.parent
    blobs = {}
    if commit:
        listing = _git(root, "ls-tree", "-rz", commit, "--", str(directory))
        for record in listing.split(b"\0"):
            if record.endswith(b".py"):
                info, name = record.split(b"\t", 1)
                mode, _, oid = info.split()
                if mode in (b"100644", b"100755"):
                    blobs[Path(os.fsdecode(name))] = oid.decode()

    def exists(path: Path) -> bool:
        if commit:
            return path in blobs
        file = root / path
        if file.resolve() != file:
            raise ValueError(f"Cannot inspect symbolic link {path}")
        return file.is_file()

    def find_module(path: Path) -> Path | None:
        for candidate in (path / "__init__.py", path.with_suffix(".py")):
            if exists(candidate):
                return candidate
        return None

    if not exists(entry):
        raise ValueError(f"Missing entry {entry} in {commit or 'working tree'}")
    pending = [entry]
    seen = set()
    definitions = {}
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        source = (
            _git(root, "cat-file", "blob", blobs[module])
            if commit
            else (root / module).read_bytes()
        )
        filename = f"{commit or 'working tree'}:{module}"
        tree = ast.parse(source, filename=filename)
        # Parsing alone accepts invalid constructs such as a module-level return.
        compile(tree, filename, "exec", dont_inherit=True)
        imports = {}
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            if node.level > len(module.relative_to(directory).parts):
                raise ValueError(f"Import outside the spec directory in {module}:{node.lineno}")
            parent = module.parents[node.level - 1]
            target = find_module(parent.joinpath(*node.module.split("."))) if node.module else None
            if node.module and not target:
                raise ValueError(f"Missing relative import in {module}:{node.lineno}")
            if target:
                pending.append(target)
            for item in node.names:
                if item.name == "*":
                    raise ValueError(f"Unsupported wildcard import in {module}:{node.lineno}")
                alias = item.asname or item.name
                child = None
                if target is None or target.name == "__init__.py":
                    child = find_module((target.parent if target else parent) / item.name)
                if child:
                    pending.append(child)
                    imports[alias] = str(child)
                elif target:
                    imports[alias] = f"{target}:{item.name}"
                else:
                    raise ValueError(f"Missing module {item.name} in {module}:{node.lineno}")
        for node in tree.body:
            for name in _declared_names(node):
                key = f"{module}:{name}"
                if key in definitions:
                    raise ValueError(f"Ambiguous repeated declaration {key}")
                definitions[key] = _Definition(ast.dump(node), _reads(node, module, imports))

    for declaration in definitions.values():
        declaration.reads.intersection_update(definitions)
    return definitions


def _changes(before: dict[str, _Definition], after: dict[str, _Definition]) -> dict:
    changed = {key for key in before.keys() & after.keys() if before[key] != after[key]}
    added = after.keys() - before.keys()
    unchanged = after.keys() - changed - added
    users = defaultdict(set)
    for name in unchanged:
        for dependency in after[name].reads:
            users[dependency].add(name)

    lost = []
    review = []
    for name in sorted(changed):
        dropped = before[name].reads - after[name].reads
        if not dropped:
            continue
        # Extracting a shared expression can replace direct reads with one
        # new dependency that still carries the original references.
        retained = set()
        stack = list(after[name].reads - before[name].reads)
        while stack:
            current = stack.pop()
            if current != name and current not in retained:
                retained.add(current)
                stack.extend(after[current].reads)
        for dependency in sorted(dropped):
            edge = {"consumer": name, "target": dependency}
            lost.append(edge)
            if dependency not in retained and (peers := users.get(dependency)):
                review.append({**edge, "unchanged_peers": sorted(peers)})

    # Keep one shortest explanation per untouched consumer, even through cycles.
    pending = deque(sorted(changed | added))
    causes = {}
    while pending:
        target = pending.popleft()
        for user in sorted(users.get(target, ())):
            if user not in causes:
                causes[user] = target
                pending.append(user)
    return {
        "added": sorted(added),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(changed),
        "lost_references": lost,
        "review": review,
        "affected": [{"consumer": name, "via": via} for name, via in causes.items()],
    }


def impact(base: str, path: Path) -> dict:
    """Compare local source declarations at the working tree and a Git commit."""
    try:
        entry = resolve_entry(path)
        root = Path(os.fsdecode(_git(entry.parent, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        relative = entry.relative_to(root)
        if entry.suffix != ".py" or ".venv" in relative.parts:
            raise ValueError(f"Expected a Python spec entry, got {relative}")
        commit = (
            _git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
            .decode()
            .strip()
        )
        before = _snapshot(root, relative, commit)
        after = _snapshot(root, relative, None)
    except (LoadError, OSError, ValueError, SyntaxError, RecursionError) as exc:
        return {"schema": IMPACT_SCHEMA, "error": str(exc)}
    return {
        "schema": IMPACT_SCHEMA,
        "scope": "python_source",
        "base": commit,
        "entry": str(relative),
        "limitations": [
            "Top-level declarations and explicit relative imports only.",
            "Dynamic bindings, re-exports and runtime model membership are not evaluated.",
            "Independent copies of a rule may have no shared reference.",
            "Review candidates do not prove a behavior change.",
        ],
        **_changes(before, after),
    }
