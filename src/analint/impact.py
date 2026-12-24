"""Read-only Python source comparison. Never import either revision of the spec."""

from __future__ import annotations

import ast
import os
import subprocess
from collections import defaultdict, deque
from collections.abc import Iterator, Sequence
from copy import copy
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest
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
    edits: list[ast.stmt] = field(default_factory=list, compare=False)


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
    definition.edits.append(stmt)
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
    external_imports: dict[str, dict[str, str]] = field(default_factory=dict)
    module_syntax: dict[str, str] = field(default_factory=dict)
    module_nodes: dict[str, ast.Module] = field(default_factory=dict)
    supplemented: bool = False


def _snapshot(
    root: Path,
    entry: Path,
    commit: str | None,
    *,
    track_source: bool = False,
    additional_entries: Sequence[Path] = (),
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
    supplemental = []
    for module in additional_entries:
        if exists(module):
            supplemental.append(module)
        elif commit is None:
            raise ValueError(f"Missing loaded source {module} in working tree")
    seen = set()
    snapshot = _Snapshot()
    definitions = snapshot.definitions
    # Resolve after following imports, including uses in a different module.
    escaped: set[str] = set()
    while pending or supplemental:
        if not pending:
            # Keep the ordinary traversal independent in each revision.
            pending, supplemental = supplemental, []
            snapshot.supplemented = any(module not in seen for module in pending)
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
        if track_source:
            snapshot.module_syntax[str(module)] = ast.dump(tree)
            snapshot.module_nodes[str(module)] = tree
        imports = {}
        external = snapshot.external_imports[str(module)] = {}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for item in node.names:
                    target = local_module(item.name, f"{module}:{node.lineno}")
                    if target:
                        pending.append(target)
                        imports[item.asname or item.name] = str(target)
                    else:
                        external[item.asname or item.name] = item.name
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
                    for item in node.names:
                        external[item.asname or item.name] = f"{node.module}.{item.name}"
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


def _dsl_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "analint"
    ):
        return node.attr
    return ""


_QUERY_POSITIONAL = ("given", "given_any", "id", "label", "max_states", "initial")
_CHECK_POSITIONAL = {
    "Action": (),
    "Spec": (),
    "Scenario": (),
    "Flow": ("given", "steps", "id", "description", "name"),
    "Invariant": ("expression", "label", "id", "description", "tags"),
    "Reachable": ("predicate", *_QUERY_POSITIONAL),
    "Unreachable": ("predicate", *_QUERY_POSITIONAL),
    "AlwaysHolds": ("predicate", *_QUERY_POSITIONAL),
    "NoDeadEnd": ("goal", *_QUERY_POSITIONAL),
    "DeadActions": _QUERY_POSITIONAL,
}

_MODEL_OTHER_FIELDS = {
    "Action": {
        "id",
        "name",
        "description",
        "tags",
        "pre",
        "effect",
        "emits",
        "params",
        "where",
        "family",
    },
    "Spec": {
        "id",
        "name",
        "description",
        "version",
        "imports",
        "entities",
        "scopes",
        "events",
        "invariants",
        "actions",
        "lifecycles",
        "flows",
        "scenarios",
        "queries",
    },
}
_MODEL_PREDICATES = ("post", "ensures", "explore_pre", "explore_states")
_LIMIT_PREDICATES = ("explore_pre", "explore_states")


@dataclass(frozen=True)
class _Constructor:
    kind: str
    call: ast.Call


def _constructor_kind(snapshot: _Snapshot, key: str, func: ast.expr) -> str:
    """Resolve directly imported constructors in their declaration's module."""
    if isinstance(func, ast.Name):
        name, suffix = func.id, ""
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        name, suffix = func.value.id, f".{func.attr}"
    else:
        return ""
    # Local imports and explicit unrelated external imports override the
    # conventional bare and analint-qualified spellings.
    imports = snapshot.definitions[key].imports
    if any(alias == name or alias.startswith(name + ".") for alias in imports):
        return ""
    external = snapshot.external_imports[key.rpartition(":")[0]]
    if name in external:
        qualified = external[name] + suffix
        if qualified.startswith("analint."):
            return qualified.rpartition(".")[2]
        return ""
    if name != "analint" and any(alias.startswith(name + ".") for alias in external):
        return ""
    return _dsl_name(func)


def _named_call(snapshot: _Snapshot, key: str) -> _Constructor | None:
    definition = snapshot.definitions.get(key)
    if definition is None:
        return None
    node = definition.node
    name = key.rpartition(":")[2]
    match node:
        case ast.Assign(targets=targets, value=ast.Call() as call):
            if not any(isinstance(target, ast.Name) and target.id == name for target in targets):
                return None
        case ast.AnnAssign(target=ast.Name(), value=ast.Call() as call):
            pass
        case _:
            return None
    kind = _constructor_kind(snapshot, key, call.func)
    return _Constructor(kind, call) if kind in (*_CHECK_POSITIONAL, "Contract") else None


def _check_call(snapshot: _Snapshot, key: str) -> _Constructor | None:
    constructor = _named_call(snapshot, key)
    return (
        constructor if constructor is not None and constructor.kind in _CHECK_POSITIONAL else None
    )


def _positional_prefix(
    call: ast.Call, positional: Sequence[str]
) -> tuple[dict[str, ast.expr], list[ast.expr]]:
    bound = {}
    for index, arg in enumerate(call.args):
        if index >= len(positional) or isinstance(arg, ast.Starred):
            return bound, call.args[index:]
        bound[positional[index]] = arg
    return bound, []


def _check_arguments(constructor: _Constructor) -> dict[str, ast.expr] | None:
    """Bind the directly written arguments, leaving dynamic unpacking opaque."""
    kind, call = constructor.kind, constructor.call
    result, remaining = _positional_prefix(call, _CHECK_POSITIONAL[kind])
    if remaining:
        return None
    for kw in call.keywords:
        if kw.arg is None or kw.arg in result:
            return None
        if kind in _MODEL_OTHER_FIELDS:
            if kw.arg not in _MODEL_OTHER_FIELDS[kind] and kw.arg not in _check_defaults(kind):
                return None
        elif kind not in ("Scenario", "Flow") and not (
            kw.arg in _CHECK_POSITIONAL[kind] or (kind == "NoDeadEnd" and kw.arg == "where")
        ):
            return None
        result[kw.arg] = kw.value
    return result


def _evidence(node: ast.AST | None, index: int | None = None) -> dict | None:
    if node is None:
        return None
    result: dict = {"expression": ast.unparse(node)}
    if hasattr(node, "lineno"):
        result["line"] = node.lineno
    if index is not None:
        result["index"] = index
    return result


def _syntax(node: ast.AST | None) -> str:
    return ast.dump(node) if node is not None else ""


def _opaque_signature(
    constructor: _Constructor, *, compared: Sequence[str] = ()
) -> tuple[list[str], list[str]]:
    kind, call = constructor.kind, constructor.call
    if kind in ("Scenario", "Flow"):
        return (
            [_syntax(arg) for arg in call.args],
            [
                _syntax(kw)
                for kw in call.keywords
                if kw.arg not in ("id", "name", "description", "tags")
            ],
        )
    # Compare known arguments by name, but keep the order of opaque unpackings.
    metadata = _MODEL_OTHER_FIELDS.get(kind, {"id", "label"}).union(compared)
    if kind == "Invariant":
        metadata.update(("description", "tags"))
    return _call_signature(call, _CHECK_POSITIONAL[kind], metadata)


def _call_signature(
    call: ast.Call, parameters: Sequence[str], metadata: set[str]
) -> tuple[list[str], list[str]]:
    bound, remaining = _positional_prefix(call, parameters)
    # Moving a positional argument across *args can change the unpacked binding.
    if remaining:
        positional = ["" if name in metadata else _syntax(value) for name, value in bound.items()]
        keywords = []
    else:
        positional = []
        keywords = [ast.keyword(arg=name, value=value) for name, value in bound.items()]
    keywords.extend(kw for kw in call.keywords if kw.arg is not None)
    return (
        positional + [_syntax(arg) for arg in remaining],
        sorted(_syntax(kw) for kw in keywords if kw.arg not in metadata)
        + [_syntax(kw) for kw in call.keywords if kw.arg is None],
    )


def _expectation(node: ast.expr | None) -> str | None:
    match node:
        case ast.Attribute(value=owner, attr=member) if _dsl_name(owner) == "Expect":
            if member in ("PASS", "FAIL"):
                return member.lower()
        case ast.Constant(value=str() as value) if value in ("pass", "fail"):
            return value
    return None


def _check_items(node: ast.expr | None, component: str) -> list[ast.expr] | None:
    if component in _MODEL_PREDICATES and isinstance(node, ast.Constant) and node.value is None:
        return []
    if isinstance(node, ast.List) or (component == "steps" and isinstance(node, ast.Tuple)):
        return None if any(isinstance(item, ast.Starred) for item in node.elts) else node.elts
    if component == "then" or component in _MODEL_PREDICATES:
        # A helper or reference may produce several assertions.
        match node:
            case ast.Compare() | ast.Constant(value=True | False):
                return [node]
            case ast.Call(func=func) if component == "ensures" and _dsl_name(func) == "Old":
                return [node]
            case ast.Call(func=func) if _dsl_name(func) in (
                "And",
                "Or",
                "Not",
                "Implies",
                "In",
                "IsNull",
                "IsNotNull",
                "Present",
                "Exists",
                "ForAll",
                "Enabled",
                "If",
                "Emitted",
            ):
                return [node]
    return None


def _refused_action(node: ast.expr) -> ast.expr | None:
    if isinstance(node, ast.Call) and _dsl_name(node.func) == "Refused":
        match node:
            case ast.Call(args=[arg], keywords=[]) if not isinstance(arg, ast.Starred):
                return arg
            case ast.Call(args=[], keywords=[ast.keyword(arg="action", value=arg)]):
                return arg
    return None


def _emitted_payload(node: ast.expr) -> tuple[str, set[str]] | None:
    if (
        isinstance(node, ast.Call)
        and _dsl_name(node.func) == "Emitted"
        and len(node.args) == 1
        and not isinstance(node.args[0], ast.Starred)
        and all(kw.arg is not None for kw in node.keywords)
    ):
        return _syntax(node.args[0]), {kw.arg for kw in node.keywords if kw.arg is not None}
    return None


def _item_change(old: ast.expr, new: ast.expr, component: str, *, same_fields: bool) -> str | None:
    """Identify direct reversals and edits of the same event requirement."""
    if component == "steps" and (
        _syntax(_refused_action(old)) == _syntax(new)
        or _syntax(_refused_action(new)) == _syntax(old)
    ):
        return "reversed"
    old_event, new_event = _emitted_payload(old), _emitted_payload(new)
    if old_event is not None and new_event is not None and old_event[0] == new_event[0]:
        if same_fields and old_event[1] != new_event[1]:
            return None
        if new_event[1] < old_event[1]:
            return "removed"
        return "review"
    return None


def _assertion(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _dsl_name(node.func) in ("Assert", "Emitted")


def _subsequence(shorter: list[str], longer: list[str]) -> list[int] | None:
    """Match pure insertions/deletions even with repeated equal items."""
    positions = []
    remaining = iter(enumerate(longer))
    for key in shorter:
        for index, value in remaining:
            if key == value:
                positions.append(index)
                break
        else:
            return None
    return positions


def _sequence_changes(
    old: Sequence[ast.expr], new: Sequence[ast.expr], component: str
) -> Iterator[tuple[str, dict | None, dict | None]]:
    old_keys, new_keys = [_syntax(n) for n in old], [_syntax(n) for n in new]
    # Pure insertions/deletions have an unambiguous kind of edit, even when
    # identical occurrences make the choice of alignment ambiguous.
    if (positions := _subsequence(old_keys, new_keys)) is not None:
        retained = set(positions)
        for j, node in enumerate(new):
            if j not in retained and component == "steps" and not _assertion(node):
                yield "review", None, _evidence(node, j)
        return
    if (positions := _subsequence(new_keys, old_keys)) is not None:
        retained = set(positions)
        for i, node in enumerate(old):
            if i not in retained:
                yield "removed", _evidence(node, i), None
        return

    edits = [
        (range(i, end), range(j, stop))
        for tag, i, end, j, stop in SequenceMatcher(
            None, old_keys, new_keys, autojunk=False
        ).get_opcodes()
        if tag != "equal"
    ]
    left = {i: old[i] for indices, _ in edits for i in indices}
    right = {j: new[j] for _, indices in edits for j in indices}
    # Account for moves before treating an unmatched occurrence as removed.
    # Pair exact syntax first, then recognizable changes to the same obligation.
    # For repeated Emitted checks, prefer matches with the same payload fields.
    for match in ("exact", "same_fields", "changed_fields"):
        for i, node in list(left.items()):
            for j, replacement in right.items():
                classification = (
                    ("review" if old_keys[i] == new_keys[j] else None)
                    if match == "exact"
                    else _item_change(
                        node, replacement, component, same_fields=match == "same_fields"
                    )
                )
                if classification is not None:
                    if match != "exact" or component == "steps":
                        yield classification, _evidence(node, i), _evidence(replacement, j)
                    del left[i]
                    del right[j]
                    break

    # Only pair remaining replacements within the same edit region. In
    # particular, a new assertion before an existing action is an insertion.
    for old_indices, new_indices in edits:
        for i, j in zip_longest(
            (i for i in old_indices if i in left),
            (j for j in new_indices if j in right),
        ):
            if i is None and (component == "then" or (j is not None and _assertion(new[j]))):
                continue
            yield (
                "removed" if j is None else "review",
                _evidence(old[i], i) if i is not None else None,
                _evidence(new[j], j) if j is not None else None,
            )


def _component_changes(
    old: ast.expr | None, new: ast.expr | None, component: str
) -> Iterator[tuple[str, dict | None, dict | None]]:
    if _syntax(old) == _syntax(new):
        return
    if component == "expected":
        previous, current = _expectation(old), _expectation(new)
        if previous is not None and current is not None:
            if previous != current:
                yield "reversed", _evidence(old), _evidence(new)
            return
    if component in ("then", "steps") or component in _MODEL_PREDICATES:
        old_items, new_items = _check_items(old, component), _check_items(new, component)
        if component != "steps":
            # A name, attribute or subscript may refer to an entire list. An
            # occurrence inside the other version's literal list is evidence
            # of its use as a single assertion.
            if (
                isinstance(old, (ast.Name, ast.Attribute, ast.Subscript))
                and new_items is not None
                and any(_syntax(old) == _syntax(item) for item in new_items)
            ):
                old_items = [old]
            if (
                isinstance(new, (ast.Name, ast.Attribute, ast.Subscript))
                and old_items is not None
                and any(_syntax(new) == _syntax(item) for item in old_items)
            ):
                new_items = [new]
        if old_items is not None and new_items is not None:
            if component in _MODEL_PREDICATES:
                yield from _predicate_changes(old_items, new_items, component)
            else:
                yield from _sequence_changes(old_items, new_items, component)
            return
    yield "review", _evidence(old), _evidence(new)


def _predicate_changes(
    old: Sequence[ast.expr], new: Sequence[ast.expr], component: str
) -> Iterator[tuple[str, dict | None, dict | None]]:
    # Match identical occurrences first, regardless of order. Remaining items
    # are paired in source order as review candidates for replacements.
    by_syntax = defaultdict(deque)
    for j, node in enumerate(new):
        by_syntax[_syntax(node)].append(j)
    removed = []
    retained = set()
    for i, node in enumerate(old):
        matches = by_syntax[_syntax(node)]
        if matches:
            retained.add(matches.popleft())
        else:
            removed.append(i)
    added = (j for j in range(len(new)) if j not in retained)
    for i, j in zip_longest(removed, added):
        if i is None and component not in _LIMIT_PREDICATES:
            continue
        yield (
            "removed" if j is None else "review",
            _evidence(old[i], i) if i is not None else None,
            _evidence(new[j], j) if j is not None else None,
        )


def _check_defaults(kind: str) -> dict[str, ast.expr | None]:
    empty = ast.List(elts=[], ctx=ast.Load())
    if kind == "Action":
        return dict(post=empty, ensures=empty, explore_pre=empty)
    if kind == "Spec":
        return dict(
            explore_states=empty,
            initial=ast.Constant(value=None),
            max_states=ast.Constant(value=10_000),
        )
    if kind == "Scenario":
        return {
            "expected": ast.Attribute(
                value=ast.Name(id="Expect", ctx=ast.Load()), attr="PASS", ctx=ast.Load()
            ),
            "then": empty,
            "action": None,
            "given": empty,
        }
    if kind == "Flow":
        return {"given": None, "steps": empty}
    if kind == "Invariant":
        return {"expression": None}
    defaults: dict[str, ast.expr | None] = {}
    if kind == "NoDeadEnd":
        defaults.update(goal=None, where=ast.Constant(value=None))
    elif kind != "DeadActions":
        defaults["predicate"] = None
    defaults.update(
        given=empty,
        given_any=empty,
        initial=ast.Constant(value=None),
        max_states=ast.Constant(value=None),
    )
    return defaults


def _has_model_checks(kind: str, arguments: dict[str, ast.expr] | None) -> bool:
    if arguments is None:
        return True  # Opaque unpacking may supply checks.
    for component, default in _check_defaults(kind).items():
        value = arguments.get(component, default)
        if component in _MODEL_PREDICATES:
            if _check_items(value, component) != []:
                return True
        elif _syntax(value) != _syntax(default):
            return True
    return False


def _check_identity(
    key: str, constructor: _Constructor, arguments: dict[str, ast.expr] | None
) -> dict:
    kind, call = constructor.kind, constructor.call
    # A leading positional ID is still known when a later argument is opaque.
    id_arguments = arguments or {}
    if arguments is None and kind not in ("Scenario", "Flow"):
        id_arguments, _ = _positional_prefix(call, _CHECK_POSITIONAL[kind])
    literal_id = next(
        (kw.value for kw in call.keywords if kw.arg == "id"),
        id_arguments.get("id"),
    )
    check_id = (
        literal_id.value
        if isinstance(literal_id, ast.Constant)
        and isinstance(literal_id.value, str)
        and literal_id.value
        else key.rpartition(":")[2]
    )
    return {"kind": kind.lower(), "key": key, "id": check_id}


def _check_component_rows(
    identity: dict,
    defaults: dict[str, ast.expr | None],
    previous: dict[str, ast.expr],
    current: dict[str, ast.expr],
) -> Iterator[dict]:
    for component, default in defaults.items():
        for classification, old_evidence, new_evidence in _component_changes(
            previous.get(component, default), current.get(component, default), component
        ):
            yield {
                **identity,
                "component": component,
                "classification": classification,
                "before": old_evidence,
                "after": new_evidence,
            }


def changed_checks(before: _Snapshot, after: _Snapshot) -> list[dict]:
    """Inventory edits to declared checks and new exploration restrictions."""
    rows = []
    for key in sorted(before.definitions.keys() | after.definitions.keys()):
        definition = before.definitions.get(key)
        replacement = after.definitions.get(key)
        old = _check_call(before, key)
        new = _check_call(after, key)
        new_kind = new.kind if new is not None else ""
        if (
            new is not None
            and new_kind in _MODEL_OTHER_FIELDS
            and (old is None or old.kind != new_kind)
        ):
            # Report explicitly supplied exploration inputs on new declarations.
            defaults = {
                name: default
                for name, default in _check_defaults(new_kind).items()
                if name not in ("post", "ensures")
            }
            explicit = {kw.arg: kw.value for kw in new.call.keywords if kw.arg in defaults}
            rows.extend(
                _check_component_rows(_check_identity(key, new, {}), defaults, {}, explicit)
            )
        if old is None:
            continue
        kind = old.kind
        previous = _check_arguments(old)
        identity = _check_identity(key, old, previous)
        current = _check_arguments(new) if new is not None else None
        defaults = _check_defaults(kind)
        if replacement is None or new is None or new_kind != kind:
            if kind in _MODEL_OTHER_FIELDS and not _has_model_checks(kind, previous):
                continue
            classification = "removed" if replacement is None else "review"
            if (
                new is not None
                and {kind, new_kind} == {"Reachable", "Unreachable"}
                and previous is not None
                and current is not None
                and "predicate" in previous
                and all(
                    _syntax(previous.get(component, default))
                    == _syntax(current.get(component, default))
                    for component, default in defaults.items()
                )
            ):
                classification = "reversed"
            old_evidence = _evidence(definition.node if definition else None)
            new_evidence = _evidence(replacement.node if replacement else None)
            # The declaration spelling alone may hide an import-only switch.
            if new is not None and (
                _dsl_name(old.call.func) != kind or _dsl_name(new.call.func) != new_kind
            ):
                assert old_evidence is not None and new_evidence is not None
                old_evidence["constructor"] = kind
                new_evidence["constructor"] = new_kind
            elif (
                new is None
                and replacement is not None
                and definition is not None
                and (_syntax(definition.node) == _syntax(replacement.node))
            ):
                assert old_evidence is not None and new_evidence is not None
                old_evidence["constructor"] = kind
                resolved = _named_call(after, key)
                new_evidence["constructor"] = resolved.kind if resolved is not None else None
            rows.append(
                {
                    **identity,
                    "component": "declaration",
                    "classification": classification,
                    "before": old_evidence,
                    "after": new_evidence,
                }
            )
            continue
        elif previous is None or current is None:
            # Unknown argument expansion may supply any checked component.
            # Ignore edits confined to fields outside the inventory.
            compared = []
            if kind in _MODEL_OTHER_FIELDS:
                # When unpacking is unchanged, explicitly supplied components
                # on both sides can still be compared independently.
                previous = {kw.arg: kw.value for kw in old.call.keywords if kw.arg in defaults}
                current = {kw.arg: kw.value for kw in new.call.keywords if kw.arg in defaults}
                compared = [name for name in defaults if name in previous and name in current]
            if _opaque_signature(old, compared=compared) != _opaque_signature(
                new, compared=compared
            ):
                rows.append(
                    {
                        **identity,
                        "component": "declaration",
                        "classification": "review",
                        "before": _evidence(old.call),
                        "after": _evidence(new.call),
                    }
                )
                continue
            if previous is None or current is None:
                continue
            defaults = {name: defaults[name] for name in compared}
        rows.extend(_check_component_rows(identity, defaults, previous, current))
    return rows


_ACTION_COMPONENTS = ("pre", "effect", "emits", "params", "where")
_GUARD_CALLS = {
    "And",
    "Or",
    "Not",
    "Implies",
    "In",
    "IsNull",
    "IsNotNull",
    "Present",
    "Exists",
    "ForAll",
    "Enabled",
    "If",
    "Param",
}


def _action_items(
    snapshot: _Snapshot, key: str, node: ast.expr | None, component: str
) -> list[ast.expr] | None:
    """Listify only where the number of occurrences is visible in source."""
    match node:
        case None | ast.Constant(value=None):
            return []
        case ast.List(elts=items):
            return None if any(isinstance(item, ast.Starred) for item in items) else items
        case ast.Compare() | ast.Constant(value=True | False) if component in ("pre", "where"):
            return [node]
        case ast.Call(func=func):
            kind = _constructor_kind(snapshot, key, func)
            if (
                (component in ("pre", "where") and kind in _GUARD_CALLS)
                or (
                    component == "effect" and kind in ("Set", "Add", "Subtract", "Create", "Delete")
                )
                or (component == "params" and kind == "Param")
            ):
                return [node]
    if component == "emits":
        target = _registration_target(
            snapshot, key, node.func if isinstance(node, ast.Call) else node
        )
        if (
            target is not None
            and target in snapshot.definitions
            and isinstance(snapshot.definitions[target].node, ast.ClassDef)
        ):
            return [node]
    return None


def _retained_occurrences(old_keys: list[str], new_keys: list[str]) -> dict[int, int]:
    # Prefer order-preserving matches for pure insertions or deletions, even
    # with duplicates. Otherwise match identical occurrences globally.
    if (positions := _subsequence(old_keys, new_keys)) is not None:
        retained = dict(enumerate(positions))
    elif (positions := _subsequence(new_keys, old_keys)) is not None:
        retained = {i: j for j, i in enumerate(positions)}
    else:
        by_syntax = defaultdict(deque)
        for j, syntax in enumerate(new_keys):
            by_syntax[syntax].append(j)
        retained = {}
        for i, syntax in enumerate(old_keys):
            if by_syntax[syntax]:
                retained[i] = by_syntax[syntax].popleft()
    return retained


def _action_occurrence_changes(
    old: list[ast.expr], new: list[ast.expr], component: str
) -> Iterator[tuple[str, dict | None, dict | None]]:
    retained = _retained_occurrences(
        [_syntax(node) for node in old], [_syntax(node) for node in new]
    )
    if component == "pre":
        # Insertions and deletions alone preserve the order of retained guards.
        for (i, j), expected in zip(retained.items(), sorted(retained.values()), strict=True):
            if j != expected:
                yield "review", _evidence(old[i], i), _evidence(new[j], j)
    matched = set(retained.values())
    removed = (i for i in range(len(old)) if i not in retained)
    added = (j for j in range(len(new)) if j not in matched)
    for i, j in zip_longest(removed, added):
        yield (
            "added" if i is None else "removed" if j is None else "review",
            _evidence(old[i], i) if i is not None else None,
            _evidence(new[j], j) if j is not None else None,
        )


def _opaque_action_arguments(call: ast.Call) -> bool:
    return bool(call.args) or any(kw.arg is None for kw in call.keywords)


def _action_component_changes(
    before: _Snapshot,
    after: _Snapshot,
    key: str,
    old: _Constructor,
    new: _Constructor,
    component: str,
) -> Iterator[tuple[str, dict | None, dict | None]]:
    previous = next((kw.value for kw in old.call.keywords if kw.arg == component), None)
    current = next((kw.value for kw in new.call.keywords if kw.arg == component), None)
    if _syntax(previous) == _syntax(current):
        return

    def items(
        snapshot: _Snapshot, constructor: _Constructor, value: ast.expr | None
    ) -> list[ast.expr] | None:
        if value is None and _opaque_action_arguments(constructor.call):
            return None  # The omitted field may be supplied by unpacking.
        return _action_items(snapshot, key, value, component)

    a, b = items(before, old, previous), items(after, new, current)
    if a is not None and b is not None:
        if component in ("pre", "effect"):
            yield from _action_occurrence_changes(a, b, component)
            return
        if [_syntax(item) for item in a] == [_syntax(item) for item in b]:
            return
    # An explicit singleton is evidence of a reference's use as a scalar.
    # Unknown helper calls may change the number of items they generate.
    if (
        isinstance(previous, ast.Name | ast.Attribute | ast.Subscript)
        and b is not None
        and len(b) == 1
        and _syntax(previous) == _syntax(b[0])
    ) or (
        isinstance(current, ast.Name | ast.Attribute | ast.Subscript)
        and a is not None
        and len(a) == 1
        and _syntax(current) == _syntax(a[0])
    ):
        return
    yield "review", _evidence(previous), _evidence(current)


def changed_action_rules(before: _Snapshot, after: _Snapshot) -> list[dict]:
    """Inventory directly written business rules, independently of check loss."""
    rows = []
    for key in sorted(before.definitions.keys() | after.definitions.keys()):
        old, new = _named_call(before, key), _named_call(after, key)
        old_action = old is not None and old.kind == "Action"
        new_action = new is not None and new.kind == "Action"
        if not (old_action or new_action):
            continue
        action = old if old_action else new
        assert action is not None
        identity = _check_identity(key, action, _check_arguments(action))
        if not (old_action and new_action):
            previous, current = before.definitions.get(key), after.definitions.get(key)
            a = _evidence(previous.node if previous else None)
            b = _evidence(current.node if current else None)
            if (
                previous is not None
                and current is not None
                and _syntax(previous.node) == _syntax(current.node)
            ):
                # Import-only changes can leave the rendered declaration identical.
                assert a is not None and b is not None
                a["constructor"] = old.kind if old else None
                b["constructor"] = new.kind if new else None
            rows.append(
                {
                    **identity,
                    "component": "declaration",
                    "classification": "added"
                    if previous is None
                    else "removed"
                    if current is None
                    else "review",
                    "before": a,
                    "after": b,
                }
            )
            continue
        assert old is not None and new is not None
        if _opaque_signature(old, compared=_MODEL_PREDICATES) != _opaque_signature(
            new, compared=_MODEL_PREDICATES
        ):
            rows.append(
                {
                    **identity,
                    "component": "declaration",
                    "classification": "review",
                    "before": _evidence(old.call),
                    "after": _evidence(new.call),
                }
            )
        for component in _ACTION_COMPONENTS:
            for classification, a, b in _action_component_changes(
                before, after, key, old, new, component
            ):
                rows.append(
                    {
                        **identity,
                        "component": component,
                        "classification": classification,
                        "before": a,
                        "after": b,
                    }
                )
    return rows


_MEMBERSHIP_KINDS = {
    "scenarios": {"Scenario"},
    "flows": {"Flow"},
    "invariants": {"Invariant"},
    "queries": {"Reachable", "Unreachable", "AlwaysHolds", "NoDeadEnd", "DeadActions"},
    "imports": {"Contract"},
}


@dataclass
class _Registration:
    evidence: dict | None = None
    targets: dict[str, dict] = field(default_factory=dict)
    opaque: dict[tuple, dict] = field(default_factory=dict)


def _registration_target(snapshot: _Snapshot, owner: str, node: ast.AST) -> str | None:
    """Resolve just an explicitly written name or module attribute."""
    module = owner.rpartition(":")[0]
    imports = snapshot.definitions[owner].imports
    if isinstance(node, ast.Name):
        return imports.get(node.id, f"{module}:{node.id}")
    if isinstance(node, ast.Attribute):
        source = imports.get(ast.unparse(node.value))
        if source is not None and ":" not in source:
            return f"{source}:{node.attr}"
    return None


_VALUE_CALLS = {
    "Absent",
    "And",
    "Assert",
    "BoolValue",
    "Count",
    "Emitted",
    "Enabled",
    "Exists",
    "ForAll",
    "If",
    "Implies",
    "In",
    "Initial",
    "IsNotNull",
    "IsNull",
    "Key",
    "Lookup",
    "Max",
    "Min",
    "Not",
    "Old",
    "Or",
    "Present",
    "Refused",
    "Sum",
}
_DYNAMIC_EXPRESSIONS = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _imported_dsl_name(
    snapshot: _Snapshot, owner: str, func: ast.expr, *, explicit: bool = False
) -> str:
    spelling = ast.unparse(func)
    external = snapshot.external_imports[owner.rpartition(":")[0]]
    for alias, source in external.items():
        if spelling == alias or spelling.startswith(alias + "."):
            qualified = source + spelling[len(alias) :]
            return qualified.rpartition(".")[2] if qualified.startswith("analint.") else ""
    return "" if explicit else _dsl_name(func)


def _value_call(snapshot: _Snapshot, owner: str, func: ast.expr) -> bool:
    """Recognize value constructors, including explicitly imported DSL aliases."""
    target = _registration_target(snapshot, owner, func)
    if target is not None and target in snapshot.definitions:
        # A snapshot of a named Python class is also a directly written value.
        return isinstance(snapshot.definitions[target].node, ast.ClassDef)
    return _imported_dsl_name(snapshot, owner, func) in _VALUE_CALLS


def _dependency_value(snapshot: _Snapshot, key: str) -> ast.expr | None:
    node = snapshot.definitions[key].node
    match node:
        case ast.Assign(targets=targets, value=value) if all(
            isinstance(target, ast.Name) for target in targets
        ):
            pass
        case ast.AnnAssign(target=ast.Name(), value=ast.expr() as value):
            pass
        case _:
            return None
    # Keep model declarations and generated values out of the expectation
    # inventory. The ordinary source graph already reports their edits.
    if isinstance(value, ast.Call) and not _value_call(snapshot, key, value.func):
        return None
    if any(isinstance(child, _DYNAMIC_EXPRESSIONS) for child in ast.walk(value)):
        return None
    return value


_FIELD_PARAMETERS = {
    "Field": ("default",),
    "Lifecycle": (
        "initial",
        "transitions",
        "terminal",
        "id",
        "description",
        "_entity_cls",
        "_field_name",
    ),
}
_FIELD_COMPONENTS = {
    "Field": {"default", "ge", "gt", "le", "lt", "values", "saturate"},
    "Lifecycle": {"initial", "transitions", "terminal"},
}


def _declared_fields(snapshot: _Snapshot, key: str) -> dict[str, ast.AnnAssign]:
    definition = snapshot.definitions.get(key)
    if definition is None or not isinstance(definition.node, ast.ClassDef):
        return {}
    cls = definition.node
    if not any(
        _imported_dsl_name(snapshot, key, base, explicit=True) in {"Entity", "Event"}
        for base in cls.bases
    ):
        return {}
    return {
        stmt.target.id: stmt
        for stmt in cls.body
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.simple
    }


def _field_components(
    snapshot: _Snapshot, key: str, value: ast.expr | None
) -> tuple[dict[str, ast.expr], tuple | None]:
    if value is None:
        return {}, None
    if isinstance(value, ast.Call):
        kind = _imported_dsl_name(snapshot, key, value.func, explicit=True)
        if kind in _FIELD_PARAMETERS:
            positional = _FIELD_PARAMETERS[kind]
            components = _FIELD_COMPONENTS[kind]
            bound, remaining = _positional_prefix(value, positional)
            allowed = components | set(positional) | {"description"}
            opaque = bool(remaining)
            for kw in value.keywords:
                if kw.arg is None or kw.arg in bound or kw.arg not in allowed:
                    opaque = True
                else:
                    bound[kw.arg] = kw.value
            known = {name: expr for name, expr in bound.items() if name in components}
            # Unpacking can supply any component. Keep the whole call as evidence.
            signature = _call_signature(value, positional, allowed - components) if opaque else None
            return known, (kind, signature) if signature is not None else None
    return {"default": value}, None


def _field_literal(node: ast.expr, *, symbols: bool = False) -> bool:
    match node:
        case ast.Constant():
            return True
        case ast.UnaryOp(op=ast.UAdd() | ast.USub(), operand=ast.Constant(value=value)):
            return type(value) in (int, float, complex)
        case ast.List(elts=items) | ast.Tuple(elts=items) | ast.Set(elts=items):
            return all(_field_literal(item, symbols=symbols) for item in items)
        case ast.Dict(keys=keys, values=values):
            return all(
                key is not None and _field_literal(key, symbols=symbols) for key in keys
            ) and all(_field_literal(value, symbols=symbols) for value in values)
        case _:
            return symbols and _simple_read(node)


def _field_definition(
    snapshot: _Snapshot, owner: str, node: ast.expr
) -> tuple[str, ast.expr] | None:
    target = _registration_target(snapshot, owner, node)
    if target is None or target not in snapshot.definitions:
        return None
    if (value := _dependency_value(snapshot, target)) is not None and _field_literal(
        value, symbols=isinstance(value, (ast.List, ast.Tuple, ast.Set, ast.Dict))
    ):
        return target, value
    return None


def _lifecycle_members(node: ast.expr | None, component: str) -> dict[str, dict] | None:
    if node is None:
        return {}
    groups: list[tuple[ast.expr | None, ast.expr]]
    if component == "terminal":
        groups = [(None, node)]
    elif isinstance(node, ast.Dict):
        groups = list(zip(node.keys, node.values, strict=True))
    else:
        return None
    members = {}
    sources = set()
    for source, targets in groups:
        prefix = ""
        if component == "transitions":
            if source is None or (key := _lifecycle_atom_key(source)) is None:
                return None
            # Duplicate mapping keys make an edge comparison ambiguous.
            if key in sources:
                return None
            sources.add(key)
            prefix = f"{ast.unparse(source)} -> "
        if not isinstance(targets, (ast.List, ast.Tuple, ast.Set)):
            return None
        for target in targets.elts:
            if _lifecycle_atom_key(target) is None:
                return None
            expression = prefix + ast.unparse(target)
            members.setdefault(expression, {"expression": expression, "line": target.lineno})
    return members


def _lifecycle_atom_key(node: ast.expr) -> tuple | None:
    if _simple_read(node):
        return "symbol", ast.unparse(node)
    if isinstance(node, ast.Tuple):
        items = tuple(_lifecycle_atom_key(item) for item in node.elts)
        return ("tuple", items) if None not in items else None
    if isinstance(node, (ast.Constant, ast.UnaryOp)) and _field_literal(node):
        return "literal", ast.literal_eval(node)
    return None


def _field_unpackings(node: ast.expr | None) -> list[ast.Starred | ast.keyword]:
    if not isinstance(node, ast.Call):
        return []
    return [
        *(arg for arg in node.args if isinstance(arg, ast.Starred)),
        *(kw for kw in node.keywords if kw.arg is None),
    ]


def _field_value_changes(
    before: _Snapshot,
    after: _Snapshot,
    owner: str,
    component: str,
    old: ast.expr | None,
    new: ast.expr | None,
) -> Iterator[dict]:
    definitions = {}
    previous, current = old, new
    if _syntax(old) == _syntax(new):
        if old is None or new is None:
            return
        old_def = _field_definition(before, owner, old)
        new_def = _field_definition(after, owner, new)
        if old_def is None or new_def is None:
            return
        old_key, previous = old_def
        new_key, current = new_def
        if _syntax(previous) == _syntax(current):
            return
        definitions = {
            "before_definition": {"key": old_key, **(_evidence(previous) or {})},
            "after_definition": {"key": new_key, **(_evidence(current) or {})},
        }

    if component in {"transitions", "terminal"}:
        old_members = _lifecycle_members(previous, component)
        new_members = _lifecycle_members(current, component)
        if old_members is not None and new_members is not None:
            for item in sorted(old_members.keys() ^ new_members.keys()):
                yield {
                    "classification": "added" if item in new_members else "removed",
                    "before": old_members.get(item),
                    "after": new_members.get(item),
                    **definitions,
                }
            return
        classification = "review"
    elif component != "unpacking" and all(
        node is None or _field_literal(node) for node in (previous, current)
    ):
        classification = "added" if old is None else "removed" if new is None else "changed"
    else:
        classification = "review"
    yield {
        "classification": classification,
        "before": _evidence(old),
        "after": _evidence(new),
        **definitions,
    }


def _changed_field_rules(before: _Snapshot, after: _Snapshot) -> list[dict]:
    rows = []
    for key in sorted(before.definitions.keys() | after.definitions.keys()):
        previous, current = _declared_fields(before, key), _declared_fields(after, key)
        for name in sorted(previous.keys() | current.keys()):
            old, new = previous.get(name), current.get(name)
            identity = {"key": key, "field": name}
            if old is None or new is None:
                rows.append(
                    {
                        **identity,
                        "component": "field",
                        "classification": "added" if old is None else "removed",
                        "before": _evidence(old),
                        "after": _evidence(new),
                    }
                )
                continue
            if _syntax(old.annotation) != _syntax(new.annotation):
                rows.append(
                    {
                        **identity,
                        "component": "annotation",
                        "classification": "changed",
                        "before": _evidence(old.annotation),
                        "after": _evidence(new.annotation),
                    }
                )
            old_args, old_opaque = _field_components(before, key, old.value)
            new_args, new_opaque = _field_components(after, key, new.value)
            components = old_args.keys() | new_args.keys()
            if old_opaque is not None or new_opaque is not None:
                if old_opaque != new_opaque:
                    rows.append(
                        {
                            **identity,
                            "component": "default",
                            "classification": "review",
                            "before": _evidence(old.value),
                            "after": _evidence(new.value),
                        }
                    )
                # The whole-call row accounts for written edits. Retained
                # argument references can also acquire new definitions.
                components = {
                    component
                    for component in old_args.keys() & new_args.keys()
                    if _syntax(old_args[component]) == _syntax(new_args[component])
                }
                if old_opaque is not None and new_opaque is not None:
                    for a, b in zip(
                        _field_unpackings(old.value), _field_unpackings(new.value), strict=False
                    ):
                        if _syntax(a) == _syntax(b):
                            rows.extend(
                                {**identity, "component": "unpacking", **change}
                                for change in _field_value_changes(
                                    before, after, key, "unpacking", a.value, b.value
                                )
                            )
            for component in sorted(components):
                rows.extend(
                    {**identity, "component": component, **change}
                    for change in _field_value_changes(
                        before,
                        after,
                        key,
                        component,
                        old_args.get(component),
                        new_args.get(component),
                    )
                )
    return rows


def _direct_check_reads(
    snapshot: _Snapshot, owner: str, node: ast.AST
) -> Iterator[tuple[str, str]]:
    if isinstance(node, (*_DYNAMIC_EXPRESSIONS, ast.Starred)):
        return
    if isinstance(node, ast.Name | ast.Attribute):
        target = _registration_target(snapshot, owner, node)
        if target is not None and target in snapshot.definitions:
            if _dependency_value(snapshot, target) is not None:
                yield ast.unparse(node), target
            return
    # A callable is not a predicate or value read. Inspect its written
    # arguments only; never visit the body of a referenced declaration.
    children = (
        [*node.args, *(kw.value for kw in node.keywords if kw.arg is not None)]
        if isinstance(node, ast.Call)
        else ast.iter_child_nodes(node)
    )
    for child in children:
        yield from _direct_check_reads(snapshot, owner, child)


def _retained_value_pairs(
    before: _Snapshot,
    after: _Snapshot,
    old_owner: str,
    new_owner: str,
    previous: ast.expr,
    current: ast.expr,
    whole: bool,
) -> Iterator[tuple[str, str, bool]]:
    old_reads = dict(_direct_check_reads(before, old_owner, previous))
    new_reads = dict(_direct_check_reads(after, new_owner, current))
    shared = old_reads.keys() & new_reads.keys()
    pairs = {(old_reads[name], new_reads[name]) for name in shared}
    # An alias may be renamed while retaining the same source declaration.
    retained = {old_reads[name] for name in old_reads.keys() - shared} & {
        new_reads[name] for name in new_reads.keys() - shared
    }
    pairs.update((key, key) for key in retained)
    whole_pair = (
        _registration_target(before, old_owner, previous),
        _registration_target(after, new_owner, current),
    )
    for old_key, new_key in sorted(pairs):
        yield old_key, new_key, whole and (old_key, new_key) == whole_pair


def _dependency_changes(
    before: _Snapshot,
    after: _Snapshot,
    owner: str,
    previous: ast.expr,
    current: ast.expr,
    component: str,
) -> Iterator[dict]:
    # Breadth-first traversal preserves direct evidence and selects one shortest
    # chain in declaration-key order, even when aliases form diamonds or cycles.
    pending: deque[tuple[str, str, bool, list[tuple[str, str]]]] = deque(
        (old_key, new_key, whole, [])
        for old_key, new_key, whole in _retained_value_pairs(
            before, after, owner, owner, previous, current, True
        )
    )
    visited: set[tuple[str, str]] = set()
    while pending:
        old_key, new_key, whole, chain = pending.popleft()
        pair = (old_key, new_key)
        if pair in visited:
            continue
        visited.add(pair)
        old, new = before.definitions[old_key], after.definitions[new_key]
        old_value = _dependency_value(before, old_key)
        new_value = _dependency_value(after, new_key)
        assert old_value is not None and new_value is not None
        tracked = old.body != _syntax(old.node) or new.body != _syntax(new.node)
        next_chain = [*chain, pair]
        pending.extend(
            (left, right, forwarded, next_chain)
            for left, right, forwarded in _retained_value_pairs(
                before, after, old_key, new_key, old_value, new_value, whole and not tracked
            )
            if (left, right) not in visited
        )
        if (
            old_key == new_key
            and _syntax(old_value) == _syntax(new_value)
            and [_syntax(edit) for edit in old.edits] == [_syntax(edit) for edit in new.edits]
        ):
            continue
        old_evidence = {"key": old_key, **(_evidence(old_value) or {})}
        new_evidence = {"key": new_key, **(_evidence(new_value) or {})}
        for definition, evidence in ((old, old_evidence), (new, new_evidence)):
            if definition.edits:
                evidence["edits"] = [_evidence(edit) for edit in definition.edits]
        if old_key == new_key and whole and not tracked:
            changes = _component_changes(old_value, new_value, component)
        else:
            changes = iter([("review", None, None)])
        for classification, old_item, new_item in changes:
            yield {
                "classification": classification,
                **({"reason": "tracked_edits"} if tracked else {}),
                **(
                    {"chain": [{"before": left, "after": right} for left, right in chain]}
                    if chain
                    else {}
                ),
                "before": {
                    **old_evidence,
                    **({"item": old_item} if old_item and "index" in old_item else {}),
                },
                "after": {
                    **new_evidence,
                    **({"item": new_item} if new_item and "index" in new_item else {}),
                },
            }


def _check_dependency_review(before: _Snapshot, after: _Snapshot) -> list[dict]:
    rows = []
    for key in sorted(before.definitions.keys() & after.definitions.keys()):
        old = _check_call(before, key)
        new = _check_call(after, key)
        if old is None or new is None or old.kind != new.kind:
            continue
        previous, current = _check_arguments(old), _check_arguments(new)
        if previous is None or current is None:
            continue
        identity = _check_identity(key, old, previous)
        for component in _check_defaults(old.kind):
            if component in previous and component in current:
                rows.extend(
                    {**identity, "component": component, **change}
                    for change in _dependency_changes(
                        before, after, key, previous[component], current[component], component
                    )
                )
    return rows


def _registration_evidence(owner: str, node: ast.AST) -> dict:
    return {"owner": owner, "path": owner.rpartition(":")[0], **(_evidence(node) or {})}


def _membership_key(key: str, definition: _Definition) -> str:
    # A chained assignment binds several names to the same constructed object.
    if isinstance(definition.node, ast.Assign):
        for target in definition.node.targets:
            if isinstance(target, ast.Name):
                return f"{key.rpartition(':')[0]}:{target.id}"
    return key


def _registration_signature(snapshot: _Snapshot, key: str, definition: _Definition) -> str:
    constructor = _named_call(snapshot, key)
    if constructor is None:
        return _syntax(definition.node)
    # Opaque registrations may still refer to a named constructor. Compare its
    # resolved spelling, keeping the original tree for source evidence.
    node = copy(definition.node)
    assert isinstance(node, ast.Assign | ast.AnnAssign)
    func = ast.Name(id=constructor.kind, ctx=ast.Load())
    node.value = ast.Call(func=func, args=constructor.call.args, keywords=constructor.call.keywords)
    if isinstance(node, ast.AnnAssign) and (
        _constructor_kind(snapshot, key, node.annotation) == constructor.kind
    ):
        node.annotation = func
    return _syntax(node)


def _opaque_registration(snapshot: _Snapshot, owner: str, node: ast.AST) -> tuple[tuple, dict]:
    # Include the bindings of opaque inputs, so changing an import or a directly
    # named list is visible even when the registration expression has not changed.
    module = owner.rpartition(":")[0]
    external = snapshot.external_imports[module]
    references: dict[str, dict] = {}
    signature = {}
    for ref in ast.walk(node):
        if not isinstance(ref, ast.Name | ast.Attribute):
            continue
        spelling = ast.unparse(ref)
        target = _registration_target(snapshot, owner, ref)
        if spelling in external:
            target = f"external:{external[spelling]}"
        elif isinstance(ref, ast.Attribute) and ast.unparse(ref.value) in external:
            target = f"external:{external[ast.unparse(ref.value)]}.{ref.attr}"
        if target is None:
            continue
        definition = snapshot.definitions.get(target)
        signature[spelling] = (
            target,
            _registration_signature(snapshot, target, definition) if definition else "",
        )
        references[spelling] = {"target": target}
        if definition is not None:
            references[spelling]["declaration"] = _registration_evidence(target, definition.node)
    evidence = _registration_evidence(owner, node)
    if references:
        evidence["references"] = dict(sorted(references.items()))
    return (_syntax(node), tuple(sorted(signature.items()))), evidence


def _registration(
    snapshot: _Snapshot, owner: str, call: ast.Call, category: str, kinds: set[str]
) -> _Registration:
    registration = _Registration()
    value = next((kw.value for kw in call.keywords if kw.arg == category), None)
    if value is None:
        # An unpacking can supply omitted fields. Explicit keywords have known
        # values independently of other arguments in a successful constructor.
        items = [*call.args, *(kw for kw in call.keywords if kw.arg is None)]
        if items:
            registration.evidence = _registration_evidence(owner, call)
        literal = False
    else:
        registration.evidence = _registration_evidence(owner, value)
        literal = isinstance(value, ast.List | ast.Tuple)
        items = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
    for item in items:
        target = _registration_target(snapshot, owner, item) if literal else None
        if target is not None:
            declaration = _named_call(snapshot, target)
            if declaration is not None and declaration.kind in kinds:
                target = _membership_key(target, snapshot.definitions[target])
                registration.targets.setdefault(target, _registration_evidence(owner, item))
                continue
        signature, evidence = _opaque_registration(snapshot, owner, item)
        registration.opaque[signature] = evidence
    if registration.opaque and registration.evidence is not None:
        registration.evidence["unresolved"] = list(registration.opaque.values())
    return registration


def _composed_membership(
    snapshot: _Snapshot, categories: dict[str, set[str]] = _MEMBERSHIP_KINDS
) -> dict[tuple[str, str], _Registration] | None:
    roots = [
        (key, call)
        for key, definition in snapshot.definitions.items()
        if (call := _named_call(snapshot, key)) is not None
        and call.kind == "Spec"
        and _membership_key(key, definition) == key
    ]
    if len(roots) != 1:
        return None
    owner, root = roots[0]
    imports = _registration(snapshot, owner, root.call, "imports", {"Contract"})
    # Match the single root by its role even when its variable is renamed.
    registrations = {("Spec", "imports"): imports}
    for key in [owner, *sorted(imports.targets)]:
        call = root if key == owner else _named_call(snapshot, key)
        assert call is not None
        for category, kinds in categories.items():
            if category != "imports":
                slot = "Spec" if key == owner else key
                registrations[slot, category] = _registration(
                    snapshot, key, call.call, category, kinds
                )
    return registrations


def _registered_members(registrations: dict[tuple[str, str], _Registration]) -> dict:
    members = {}
    for (_, category), registration in sorted(registrations.items()):
        if category != "imports":
            for key, evidence in registration.targets.items():
                members.setdefault((category, key), evidence)
    return members


def _membership_id(key: str, constructor: _Constructor) -> str | None:
    call = constructor.call
    arguments, remaining = _positional_prefix(call, _CHECK_POSITIONAL[constructor.kind])
    value = next((kw.value for kw in call.keywords if kw.arg == "id"), arguments.get("id"))
    if value is None and (remaining or any(kw.arg is None for kw in call.keywords)):
        return None
    if value is None or (isinstance(value, ast.Constant) and value.value == ""):
        return key.rpartition(":")[2]
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _membership_deltas(
    snapshot: _Snapshot,
    registrations: dict[tuple[str, str], _Registration],
    opposite: dict[tuple[str, str], _Registration],
    classification: str,
) -> Iterator[dict]:
    members, other_members = _registered_members(registrations), _registered_members(opposite)
    for category, key in sorted(members.keys() - other_members.keys()):
        # An unknown contract can supply any member. Unknown lists only
        # affect their own category, even if they belong to another contract.
        uncertain = next(
            (
                reg.evidence
                for (_, component), reg in sorted(opposite.items())
                if component in (category, "imports") and reg.opaque
            ),
            None,
        )
        call = _named_call(snapshot, key)
        assert call is not None
        evidence = members[category, key]
        yield {
            "category": category,
            "key": key,
            "id": _membership_id(key, call),
            "classification": "review" if uncertain is not None else classification,
            "before": evidence if classification == "removed" else uncertain,
            "after": uncertain if classification == "removed" else evidence,
        }


def _membership_review(before: _Snapshot, after: _Snapshot, *, actions: bool = False) -> list[dict]:
    categories = {"actions": {"Action"}} if actions else _MEMBERSHIP_KINDS
    previous = _composed_membership(before, categories)
    current = _composed_membership(after, categories)
    if previous is None or current is None:
        return []
    rows = list(_membership_deltas(before, previous, current, "removed"))
    if actions:
        rows.extend(_membership_deltas(after, current, previous, "added"))
    for slot in sorted(previous.keys() | current.keys()):
        old = previous.get(slot, _Registration())
        new = current.get(slot, _Registration())
        if old.opaque.keys() != new.opaque.keys():
            rows.append(
                {
                    "category": slot[1],
                    "classification": "review",
                    "before": old.evidence,
                    "after": new.evidence,
                }
            )
    return rows


def _review_components(call: ast.Call, kind: str, fields: set[str]) -> dict[str, list[ast.expr]]:
    """Keep written inputs separate even when another argument is unpacked."""
    positional = _CHECK_POSITIONAL.get(kind, ())
    components: dict[str, list[ast.expr]] = {}
    for index, value in enumerate(call.args):
        if index >= len(positional) or isinstance(value, ast.Starred):
            components["declaration"] = call.args[index:]
            break
        if positional[index] in fields:
            components[positional[index]] = [value]
    for kw in call.keywords:
        if kw.arg is None:
            components.setdefault("declaration", []).append(kw.value)
        elif kw.arg in fields:
            components[kw.arg] = [kw.value]
    return components


def _review_source(snapshot: _Snapshot, key: str) -> tuple[list[ast.AST], bool]:
    """Return local value/helper source, stopping at named model declarations."""
    declaration = snapshot.definitions.get(key)
    if declaration is None:
        return [], False
    node = declaration.node
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return [node], True
    if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
        value = node.value
        if isinstance(value, ast.Call) and (
            _constructor_kind(snapshot, key, value.func) in (*_CHECK_POSITIONAL, "Contract")
            or _imported_dsl_name(snapshot, key, value.func)
            in ("Scope", "Lifecycle", "Param", "Bound")
        ):
            return [], False
        return [value], isinstance(node, ast.Assign) and not all(
            isinstance(target, ast.Name) for target in node.targets
        )
    return [], False


def _opaque_reads(
    snapshot: _Snapshot, owner: str, nodes: Sequence[ast.AST], opaque: bool
) -> tuple[dict[str, tuple[str, bool]], list[str]]:
    """Find source reads and the syntax at which static value comparison stops."""
    if not nodes:
        return {}, []
    module = Path(owner.rpartition(":")[0])
    imports = snapshot.definitions[owner].imports
    references: dict[str, tuple[str, bool]] = {}
    opaque_parts = []

    def visit(node: ast.AST, uncertain: bool, allowed: set[str]) -> None:
        kind = _imported_dsl_name(snapshot, owner, node.func) if isinstance(node, ast.Call) else ""
        model = kind in (*_CHECK_POSITIONAL, "Contract")
        generated = (
            isinstance(node, (*_DYNAMIC_EXPRESSIONS, ast.Starred))
            or (isinstance(node, ast.keyword) and node.arg is None)
            or (isinstance(node, ast.Dict) and None in node.keys)
            or (
                isinstance(node, ast.Call)
                and not model
                and not _value_call(snapshot, owner, node.func)
            )
        )
        if generated and not uncertain:
            opaque_parts.append(_syntax(node))
        uncertain = uncertain or generated
        if isinstance(node, ast.Name | ast.Attribute):
            target = _registration_target(snapshot, owner, node)
            if target is not None and target in allowed:
                spelling = ast.unparse(node)
                previous = references.get(spelling)
                references[spelling] = (target, uncertain or bool(previous and previous[1]))
                return
        children: Iterator[ast.AST] | list[ast.AST]
        if isinstance(node, ast.Call):
            if model:
                fields = set(_check_defaults(kind)) if kind in _CHECK_POSITIONAL else set()
                if kind in ("Spec", "Contract"):
                    fields.update(_MEMBERSHIP_KINDS)
                for component, values in _review_components(node, kind, fields).items():
                    for value in values:
                        visit(value, uncertain or component == "declaration", allowed)
                return
            children = [*node.args, *node.keywords]
            if generated:
                children = [node.func, *children]
        else:
            children = ast.iter_child_nodes(node)
        for child in children:
            visit(child, uncertain, allowed)

    for node in nodes:
        reads, _ = _reads(node, module, imports)
        visit(node, opaque, set(reads))
    return references, sorted(opaque_parts)


def _opaque_pairs(
    old: dict[str, tuple[str, bool]], new: dict[str, tuple[str, bool]]
) -> Iterator[tuple[str, str, bool]]:
    shared = old.keys() & new.keys()
    pairs: dict[tuple[str, str], bool] = {}
    for name in shared:
        left, old_opaque = old[name]
        right, new_opaque = new[name]
        pairs[left, right] = pairs.get((left, right), False) or old_opaque or new_opaque
    # Also retain a dependency whose spelling changed, as in an import alias rename.
    old_targets = {key for key, _ in old.values()} - {old[n][0] for n in shared}
    new_targets = {key for key, _ in new.values()} - {new[n][0] for n in shared}
    opaque_targets = {key for key, opaque in (*old.values(), *new.values()) if opaque}
    for key in old_targets & new_targets:
        pairs[key, key] = key in opaque_targets
    for (left, right), opaque in sorted(pairs.items()):
        yield left, right, opaque


def _opaque_dependency_changes(
    before: _Snapshot,
    after: _Snapshot,
    old_owner: str,
    new_owner: str,
    previous: Sequence[ast.AST],
    current: Sequence[ast.AST],
    opaque: bool,
) -> Iterator[dict]:
    old_reads, _ = _opaque_reads(before, old_owner, previous, opaque)
    new_reads, _ = _opaque_reads(after, new_owner, current, opaque)
    pending = deque(
        (left, right, uncertain, [])
        for left, right, uncertain in _opaque_pairs(old_reads, new_reads)
    )
    visited: set[tuple[str, str, bool]] = set()
    reported: set[tuple[str, str]] = set()
    while pending:
        left, right, uncertain, chain = pending.popleft()
        if (left, right, uncertain) in visited:
            continue
        visited.add((left, right, uncertain))
        old_nodes, old_opaque = _review_source(before, left)
        new_nodes, new_opaque = _review_source(after, right)
        if not old_nodes and not new_nodes:
            continue
        uncertain = uncertain or old_opaque or new_opaque
        old, new = before.definitions.get(left), after.definitions.get(right)
        # Include already tracked literal edits on opaque paths. Module-level
        # loops have their own review and remain outside this traversal.
        old_edits = [edit for edit in old.edits if not isinstance(edit, ast.For)] if old else []
        new_edits = [edit for edit in new.edits if not isinstance(edit, ast.For)] if new else []
        if uncertain:
            old_nodes.extend(old_edits)
            new_nodes.extend(new_edits)
        old_reads, old_parts = _opaque_reads(before, left, old_nodes, uncertain)
        new_reads, new_parts = _opaque_reads(after, right, new_nodes, uncertain)
        next_chain = [*chain, {"before": left, "after": right}]
        pending.extend(
            (a, b, dynamic, next_chain) for a, b, dynamic in _opaque_pairs(old_reads, new_reads)
        )
        # A mixed literal may contain an unchanged opaque input alongside
        # edited static assertions. Compare only the opaque regions there.
        changed = (
            left != right
            or _syntax(old.node if old else None) != _syntax(new.node if new else None)
            or [_syntax(edit) for edit in old_edits] != [_syntax(edit) for edit in new_edits]
            if uncertain
            else old_parts != new_parts or (left != right and bool(old_parts or new_parts))
        )
        if changed and (left, right) not in reported:
            reported.add((left, right))
            yield {
                "classification": "review",
                "reason": "opaque_dependency",
                "before": _opaque_evidence(left, old, old_edits),
                "after": _opaque_evidence(right, new, new_edits),
                "chain": chain,
            }


def _opaque_evidence(
    key: str, definition: _Definition | None, edits: list[ast.stmt]
) -> dict | None:
    if definition is None:
        return None
    return {
        "key": key,
        **(_evidence(definition.node) or {}),
        **({"edits": [_evidence(edit) for edit in edits]} if edits else {}),
    }


def _unresolved_check_review(before: _Snapshot, after: _Snapshot) -> list[dict]:
    rows = []

    def compare(
        old_owner: str,
        new_owner: str,
        old: _Constructor,
        new: _Constructor,
        fields: set[str],
        *,
        registration: bool = False,
        unpacking: bool = True,
    ) -> None:
        kind = old.kind
        previous = _review_components(old.call, kind, fields)
        current = _review_components(new.call, new.kind, fields)
        arguments = _check_arguments(old) if kind in _CHECK_POSITIONAL else {}
        identity = _check_identity(old_owner, old, arguments)
        for component in sorted(previous.keys() & current.keys()):
            if component == "declaration" and not unpacking:
                continue
            rows.extend(
                {**identity, "component": component, **change}
                for change in _opaque_dependency_changes(
                    before,
                    after,
                    old_owner,
                    new_owner,
                    previous[component],
                    current[component],
                    registration or component == "declaration",
                )
            )

    for key in sorted(before.definitions.keys() & after.definitions.keys()):
        old = _check_call(before, key)
        new = _check_call(after, key)
        if old is not None and new is not None and old.kind == new.kind:
            compare(key, key, old, new, set(_check_defaults(old.kind)))

    previous, current = _composed_membership(before), _composed_membership(after)
    if previous is not None and current is not None:
        owners = set()
        for slot in sorted(previous.keys() & current.keys()):
            old_reg, new_reg = previous[slot], current[slot]
            if not old_reg.evidence or not new_reg.evidence:
                continue
            owners.add((old_reg.evidence["owner"], new_reg.evidence["owner"]))
        for old_owner, new_owner in sorted(owners):
            old = _named_call(before, old_owner)
            new = _named_call(after, new_owner)
            assert old is not None and new is not None
            fields = set(_MEMBERSHIP_KINDS)
            if old.kind == "Contract":
                fields.remove("imports")
            compare(
                old_owner,
                new_owner,
                old,
                new,
                fields,
                registration=True,
                unpacking=old.kind == "Contract" or old_owner != new_owner,
            )
    return rows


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
    *,
    track_source: bool = False,
    additional_entries: Sequence[Path] = (),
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
    local_entries = set()
    environment_dirs = {".venv", "site-packages", "dist-packages"}
    for file in additional_entries:
        resolved = file.resolve()
        if not (file.is_relative_to(entry.parent) or resolved.is_relative_to(entry.parent)):
            continue
        # A project-local environment can appear in the loader's module list.
        if resolved.is_relative_to(root) and environment_dirs.intersection(
            resolved.relative_to(root).parts
        ):
            continue
        if file != resolved:
            raise ValueError(f"Cannot inspect symbolic link {file}")
        local = file.relative_to(root)
        if local.suffix != ".py":
            raise ValueError(f"Cannot compare loaded source {local}: expected a .py file")
        local_entries.add(local)
    supplemental = sorted(local_entries)
    before = _snapshot(
        root, relative, commit, track_source=track_source, additional_entries=supplemental
    )
    after = _snapshot(
        root, relative, None, track_source=track_source, additional_entries=supplemental
    )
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
            "Action rule changes are source evidence for directly written named Action declarations,"
            " including unregistered declarations. Shared-definition-only and registration changes"
            " are outside this inventory, as are actions generated by unpacking, loops or factories"
            " in both revisions. The evidence cannot prove registration, reachability or weakening.",
            "Field rule changes cover direct fields of top-level Entity and Event subclasses."
            " They follow retained references to literal definitions for one hop only.",
            "Membership review covers one explicit Spec and its directly imported Contracts.",
            "Check dependency review follows retained chains of simple module-level values."
            " Generated expressions, model declarations and opaque unpackings remain outside its scope.",
            "Unresolved check review follows local source dependencies behind opaque inputs."
            " It does not evaluate helpers or generated membership.",
            "Review candidates do not prove a behavior change.",
        ],
        "loop_review": _loop_review(before, after),
        "statement_review": _statement_changes(before.statements, after.statements),
        "changed_checks": changed_checks(before, after),
        "changed_action_rules": changed_action_rules(before, after),
        "changed_field_rules": _changed_field_rules(before, after),
        "check_dependency_review": _check_dependency_review(before, after),
        "membership_review": _membership_review(before, after),
        "action_membership_review": _membership_review(before, after, actions=True),
        "unresolved_check_review": _unresolved_check_review(before, after),
        **_changes(before.definitions, after.definitions),
    }
