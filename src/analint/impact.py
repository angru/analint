"""Read-only Python source comparison. Never import either revision of the spec."""

from __future__ import annotations

import ast
import os
import subprocess
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from analint.loader.python_loader import LoadError, resolve_entry

IMPACT_SCHEMA = "analint.impact/v1"
SOURCE_LIMITATIONS = (
    "Top-level declarations, explicit local imports and their implicit package initializers"
    " at or below the entry directory only.",
    "Dynamic bindings, re-exports and runtime model membership are not evaluated.",
)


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
class _Comparison:
    node: ast.Compare
    right: str
    helpers: set[str]

    def evidence(self) -> dict:
        return {"line": self.node.lineno, "expression": ast.unparse(self.node)}


@dataclass
class _Definition:
    body: str
    reads: set[str]
    # Line numbers are evidence only. Moving a declaration does not change it.
    comparisons: dict[str, _Comparison] = field(compare=False)
    line: int = field(compare=False)
    uses: dict[str, set[int]] = field(compare=False)
    attributes: dict[str, set[str]] = field(compare=False)
    node: ast.stmt = field(compare=False)
    imports: dict[str, str] = field(compare=False)
    opaque_list: bool = False


def _conjuncts(node: ast.expr) -> Iterator[ast.expr]:
    match node:
        case (
            ast.List(elts=items)
            | ast.Tuple(elts=items)
            | ast.Call(func=ast.Name(id="And"), args=items)
        ):
            for item in items:
                yield from _conjuncts(item)
        case ast.Call(func=ast.Name(id="Implies"), args=[_, consequence]):
            yield from _conjuncts(consequence)
        case _:
            yield node


def _simple_read(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) or (
        isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    )


def _comparisons(node: ast.stmt) -> dict[str, _Comparison]:
    """Keep unambiguous comparisons in explicitly declared action preconditions."""
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return {}
    match node.value:
        case ast.Call(func=ast.Name(id="Action"), keywords=keywords):
            pre = next((kw.value for kw in keywords if kw.arg == "pre"), None)
        case _:
            return {}
    if pre is None:
        return {}

    helpers = defaultdict(set)
    by_left = defaultdict(list)
    for item in _conjuncts(pre):
        match item:
            case ast.Compare(left=lhs) if _simple_read(lhs):
                by_left[ast.unparse(lhs)].append(item)
            case ast.Starred(
                value=ast.Call(func=ast.Name(id=helper), args=[ast.Name(id=arg)], keywords=[])
            ):
                helpers[arg].add(helper)

    result = {}
    for left, items in by_left.items():
        if len(items) != 1 or len(items[0].ops) != 1:
            continue
        comparison = items[0]
        right = comparison.comparators[0]
        if _simple_read(right) or isinstance(right, ast.Constant):
            rhs = ast.unparse(right)
            result[left] = _Comparison(comparison, rhs, helpers[rhs])
    return result


def _assigned_names(target: ast.expr) -> Iterator[str]:
    # Each unpacked name conservatively depends on the entire right-hand side.
    match target:
        case ast.Name(id=name):
            yield name
        case ast.Tuple(elts=items) | ast.List(elts=items):
            for item in items:
                yield from (name for name in _assigned_names(item) if name != "_")
        case ast.Starred(value=item):
            yield from _assigned_names(item)


def _declared_names(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [name for target in node.targets for name in _assigned_names(target)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _reads(
    node: ast.AST, module: Path, imports: dict[str, str]
) -> tuple[dict[str, set[int]], dict[str, set[str]]]:
    # Avoid attributing a parameter or comprehension binding to a module constant.
    local = {n.arg for n in ast.walk(node) if isinstance(n, ast.arg)}
    local.update(
        n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    )
    refs: dict[str, set[int]] = defaultdict(set)
    attributes: dict[str, set[str]] = defaultdict(set)
    member = {n.value: n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in local:
            target = imports.get(n.id, f"{module}:{n.id}")
            refs[target].add(n.lineno)
            if n in member:
                attributes[target].add(member[n])
        if isinstance(n, ast.Attribute):
            # An unaliased import can be used as package.module.declaration.
            parts = []
            base = n.value
            while isinstance(base, ast.Attribute):
                parts.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name) and base.id not in local:
                alias = ".".join([base.id, *reversed(parts)])
                if alias in imports:
                    target = f"{imports[alias]}:{n.attr}"
                    refs[target].add(n.end_lineno or n.lineno)
                    if n in member:
                        attributes[target].add(member[n])
    return refs, attributes


def _list_escapes(stmt: ast.stmt, module: Path, imports: dict[str, str]) -> Iterator[str]:
    """Track references that may expose the list itself to in-place edits."""
    safe: set[ast.expr] = set()
    for node in ast.walk(stmt):
        if isinstance(node, ast.List | ast.Tuple):
            safe.update(item.value for item in node.elts if isinstance(item, ast.Starred))
        elif isinstance(node, ast.For | ast.comprehension):
            safe.add(node.iter)
        elif isinstance(node, ast.Call):
            safe.update(item.value for item in node.args if isinstance(item, ast.Starred))
            if isinstance(node.func, ast.Name) and node.func.id == "Action":
                safe.update(kw.value for kw in node.keywords if kw.arg in ("pre", "effect"))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node not in safe:
            yield imports.get(node.id, f"{module}:{node.id}")
        elif (
            imports
            and isinstance(node, ast.Attribute)
            and node not in safe
            and isinstance(node.value, ast.Name | ast.Attribute)
            and (source := imports.get(ast.unparse(node.value)))
        ):
            yield f"{source}:{node.attr}"


def _extend_definition(
    stmt: ast.stmt, module: Path, imports: dict[str, str], definitions: dict[str, _Definition]
) -> None:
    """Track a simple accumulator loop or a possible in-place edit to a literal."""
    match stmt:
        case ast.For(target=target, body=[ast.Assign(targets=[ast.Name(id=name)])], orelse=[]):
            if name in _assigned_names(target):
                return
        case (
            ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id=name))))
            | ast.Assign(targets=[ast.Subscript(value=ast.Name(id=name))])
            | ast.Delete(targets=[ast.Subscript(value=ast.Name(id=name))])
            | ast.AugAssign(target=ast.Name(id=name) | ast.Subscript(value=ast.Name(id=name)))
        ):
            pass
        case _:
            return
    key = f"{module}:{name}"
    definition = definitions.get(key)
    if definition is None:
        return
    if not isinstance(stmt, ast.For) and not (
        isinstance(definition.node, ast.Assign | ast.AnnAssign)
        and isinstance(definition.node.value, ast.List | ast.Tuple)
    ):
        return
    # Keep the new dependencies, but do not add a self-reference.
    uses, attributes = _reads(stmt, module, imports)
    uses.pop(key, None)
    attributes.pop(key, None)
    definition.body += ast.dump(stmt)
    definition.reads.update(uses)
    for target, lines in uses.items():
        definition.uses[target].update(lines)
    for target, fields in attributes.items():
        definition.attributes[target].update(fields)


@dataclass
class _Snapshot:
    definitions: dict[str, _Definition] = field(default_factory=dict)
    loops: dict[str, list[ast.stmt]] = field(default_factory=dict)
    statements: dict[str, list[ast.stmt]] = field(default_factory=dict)


def _snapshot(
    root: Path,
    entry: Path,
    commit: str | None,
) -> _Snapshot:
    """Follow local source imports and package initializers from each entry."""
    directory = entry.parent
    blobs = {}
    if commit:
        # Ancestor markers determine the package name in this revision.
        markers = [str(parent / "__init__.py") for parent in directory.parents]
        listing = _git(root, "ls-tree", "-rz", commit, "--", str(directory), *markers)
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
    package = []
    for parent in (directory, *directory.parents):
        if not exists(parent / "__init__.py"):
            break
        package.insert(0, (root / parent).name)

    def local_module(name: str, location: str) -> Path | None:
        # Never search sys.path or execute an initializer. Standalone entries
        # put their own directory on the import path.
        parts = name.split(".")
        if parts[: len(package)] != package:
            return None
        if parts == package:
            return directory / "__init__.py"
        target = find_module(directory.joinpath(*parts[len(package) :]))
        if package and target is None:
            raise ValueError(f"Missing local import {name} in {location}")
        return target

    pending = [entry]
    seen = set()
    snapshot = _Snapshot()
    definitions = snapshot.definitions
    # Resolve after following imports, including uses in a different module.
    escaped: set[str] = set()
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        # Importing a module executes its enclosing packages first, even if
        # no import names the initializers. Use this snapshot's file set and
        # keep the traversal within the loader's collected source directory.
        for parent in module.parents:
            if not parent.is_relative_to(directory):
                break
            initializer = parent / "__init__.py"
            if initializer not in seen and exists(initializer):
                pending.append(initializer)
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
            if isinstance(node, ast.Import):
                for item in node.names:
                    target = local_module(item.name, f"{module}:{node.lineno}")
                    if target:
                        pending.append(target)
                        imports[item.asname or item.name] = str(target)
                continue
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                if node.level > len(module.relative_to(directory).parts):
                    raise ValueError(f"Import outside the spec directory in {module}:{node.lineno}")
                parent = module.parents[node.level - 1]
                target = (
                    find_module(parent.joinpath(*node.module.split("."))) if node.module else None
                )
                if node.module and not target:
                    raise ValueError(f"Missing relative import in {module}:{node.lineno}")
            else:
                assert node.module is not None
                target = local_module(node.module, f"{module}:{node.lineno}")
                if not target:
                    continue
                parent = target.parent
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
            _extend_definition(node, module, imports, definitions)
            escaped.update(_list_escapes(node, module, imports))
            if isinstance(node, (ast.For, ast.While)):
                snapshot.loops.setdefault(str(module), []).append(node)
                continue
            names = _declared_names(node)
            if (
                not names
                and not isinstance(node, (ast.Import, ast.ImportFrom))
                and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
            ):
                snapshot.statements.setdefault(str(module), []).append(node)
            for name in names:
                key = f"{module}:{name}"
                if key in definitions:
                    raise ValueError(f"Ambiguous repeated declaration {key}")
                uses, attributes = _reads(node, module, imports)
                definitions[key] = _Definition(
                    ast.dump(node),
                    set(uses),
                    _comparisons(node),
                    node.lineno,
                    uses,
                    attributes,
                    node,
                    imports,
                )

    for key, declaration in definitions.items():
        # A list that escapes through an alias, function or nested statement
        # can be reordered without changing its length or its literal syntax.
        declaration.opaque_list = (
            key in escaped
            and isinstance(declaration.node, ast.Assign | ast.AnnAssign)
            and isinstance(declaration.node.value, ast.List)
        )
        declaration.reads.intersection_update(definitions)
    return snapshot


def _loop_review(before: _Snapshot, after: _Snapshot) -> list[dict]:
    return _statement_changes(before.loops, after.loops)


def _statement_changes(
    before: dict[str, list[ast.stmt]], after: dict[str, list[ast.stmt]]
) -> list[dict]:
    """Locate edits outside the declaration graph."""
    review = []
    for path in sorted(before.keys() | after.keys()):
        old = before.get(path, [])
        new = after.get(path, [])
        # Match syntax, not positions. Inserting a statement must not flag later ones.
        matcher = SequenceMatcher(
            None, [ast.dump(n) for n in old], [ast.dump(n) for n in new], autojunk=False
        )
        for tag, i, j, k, end in matcher.get_opcodes():
            if tag != "equal":
                review.append(
                    {
                        "path": path,
                        "before": [n.lineno for n in old[i:j]],
                        "after": [n.lineno for n in new[k:end]],
                    }
                )
    return review


def _comparison_review(
    before: dict[str, _Definition],
    after: dict[str, _Definition],
    changed: set[str],
    unchanged: set[str],
) -> list[dict]:
    """Look for a one-sided operator or operand edit, even when all reads survive."""
    peers = defaultdict(list)
    for name in sorted(unchanged):
        for left, comparison in after[name].comparisons.items():
            peers[name.rpartition(":")[0], left].append((name, comparison))
    review = []
    for name in sorted(changed):
        for left, old in before[name].comparisons.items():
            new = after[name].comparisons.get(left)
            if not new:
                continue
            same_op = type(old.node.ops[0]) is type(new.node.ops[0])
            same_rhs = old.right == new.right
            if same_op == same_rhs:
                continue  # Both parts changed, or neither did.
            matches = []
            for other, peer in peers[name.rpartition(":")[0], left]:
                if type(peer.node.ops[0]) is not type(old.node.ops[0]) or (
                    same_op and new.right == peer.right
                ):
                    continue
                shared = sorted(old.helpers & peer.helpers)
                if old.right == peer.right or shared:
                    matches.append({"consumer": other, **peer.evidence(), "shared_helpers": shared})
            if matches:
                review.append(
                    {
                        "consumer": name,
                        "before": old.evidence(),
                        "after": new.evidence(),
                        "unchanged_peers": matches,
                    }
                )
    return review


def _retained_reads(
    name: str, before: dict[str, _Definition], after: dict[str, _Definition]
) -> set[str]:
    """Track extractions without accepting an unchanged indirect read as evidence."""
    moved: dict[str, set[str]] = defaultdict(set)
    seen = {name}
    shared = after[name].reads & before[name].reads
    # A new direct dependency can carry the original reads through its closure.
    # For an existing chain of helpers only count newly attached references.
    # Visit new paths first if a helper is reachable both ways.
    pending = [(ref, False) for ref in shared]
    pending.extend((ref, True) for ref in after[name].reads - shared)
    while pending:
        helper, new_path = pending.pop()
        if helper in seen:
            continue
        seen.add(helper)
        reads = after[helper].reads
        if new_path:
            evidence = reads
            pending.extend((ref, True) for ref in reads)
        else:
            previous = before[helper].reads if helper in before else set()
            evidence = reads - previous
            pending.extend((ref, False) for ref in reads if ref in previous or ref not in before)
        for target in evidence:
            moved[target].update(after[helper].attributes.get(target, ()))
    # A check may split across helpers. Preserve the hint if any previously
    # read attribute of the entity is missing from those new references.
    return {
        target
        for target, fields in moved.items()
        if before[name].attributes.get(target, set()) <= fields
    }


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
        retained = _retained_reads(name, before, after)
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
        "comparison_review": _comparison_review(before, after, changed, unchanged),
        "affected": [{"consumer": name, "via": via} for name, via in causes.items()],
    }


def _source_pair(
    base: str,
    path: Path,
) -> tuple[Path, Path, str, _Snapshot, _Snapshot]:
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
    return root, relative, commit, before, after


def impact(base: str, path: Path) -> dict:
    """Compare local source declarations at the working tree and a Git commit."""
    try:
        _, relative, commit, before, after = _source_pair(base, path)
        return _impact_report(relative, commit, before, after)
    except (LoadError, OSError, ValueError, SyntaxError, RecursionError) as exc:
        return {"schema": IMPACT_SCHEMA, "error": str(exc)}


def _impact_report(relative: Path, commit: str, before: _Snapshot, after: _Snapshot) -> dict:
    return {
        "schema": IMPACT_SCHEMA,
        "scope": "python_source",
        "base": commit,
        "entry": str(relative),
        "limitations": [
            *SOURCE_LIMITATIONS,
            "Changed top-level loops require review. Compare loaded checks and examples.",
            "Independent copies of a rule may have no shared reference.",
            "Comparison hints cover simple same-module Action.pre comparisons only.",
            "Review candidates do not prove a behavior change.",
        ],
        "loop_review": _loop_review(before, after),
        "statement_review": _statement_changes(before.statements, after.statements),
        **_changes(before.definitions, after.definitions),
    }
