"""Static rule selection for mutate. Git objects are data, never Python imports."""

from __future__ import annotations

import ast
import copy
from collections import Counter, defaultdict, deque
from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import Any

from analint.impact import _Definition, _reads
from analint.models.action import Action
from analint.models.effect import Add, Set, Subtract
from analint.validator.slicing import _action_vars, _entity_cls, _Unsliceable

Selection = set[tuple[str, int]]


def _added[T: Hashable](old: Iterable[T], new: Iterable[T]) -> set[int]:
    """Pair occurrences rather than positions, keeping newly duplicated rules."""
    counts = Counter(old)
    result = set()
    for i, key in enumerate(new):
        counts[key] -= 1
        if counts[key] < 0:
            result.add(i)
    return result


def _field_delta(old: ast.stmt, new: ast.stmt) -> set[str] | None:
    """Recognize edits confined to annotated fields of an existing entity."""

    def fields(node: ast.ClassDef) -> dict[str, str]:
        return {
            n.target.id: ast.dump(n)
            for n in node.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        }

    def other(node: ast.ClassDef) -> list[str]:
        return [
            ast.dump(n)
            for n in [*node.bases, *node.keywords, *node.decorator_list, *node.body]
            if not isinstance(n, ast.AnnAssign)
        ]

    if (
        not isinstance(old, ast.ClassDef)
        or not isinstance(new, ast.ClassDef)
        or other(old) != other(new)
    ):
        return None
    a, b = fields(old), fields(new)
    return {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)} or None


def _write_delta(
    before: _Definition, after: _Definition, module: str, entities: dict[str, type]
) -> set[tuple[type, str]] | None:
    """A shared list may be unpacked, copied or wrapped in conditional effects."""
    old, new = before.node, after.node
    if not (
        isinstance(old, ast.Assign)
        and isinstance(new, ast.Assign)
        and isinstance(old.value, ast.List)
        and isinstance(new.value, ast.List)
        and not before.opaque_list
        and not after.opaque_list
        and before.body == ast.dump(old)
        and after.body == ast.dump(new)
    ):
        return None
    targets = set()
    for i in _added(map(ast.dump, old.value.elts), map(ast.dump, new.value.elts)):
        match new.value.elts[i]:
            case ast.Call(
                func=ast.Name(id="Set" | "Add" | "Subtract"),
                args=[ast.Attribute(value=ast.Name(id=owner), attr=name), *_],
            ):
                cls = entities.get(f"{module}:{owner}")
                if cls is None:
                    return None
                targets.add((cls, name))
            case _:
                return None
    return targets or None


def _sequence(
    value: ast.expr, module: Path, imports: dict[str, str], definitions: dict[str, _Definition]
) -> tuple[str, ast.List | ast.Tuple] | None:
    match value:
        case ast.Name(id=name):
            key = imports.get(name, f"{module}:{name}")
        case ast.Attribute(value=base, attr=name) if source := imports.get(ast.unparse(base)):
            key = f"{source}:{name}"
        case _:
            return None
    definition = definitions.get(key)
    if definition is None or definition.opaque_list or definition.body != ast.dump(definition.node):
        return None  # A later statement may have changed the sequence.
    match definition.node:
        case ast.Assign(targets=[ast.Name()], value=ast.List() | ast.Tuple() as items):
            return key, items
        case ast.AnnAssign(value=ast.List() | ast.Tuple() as items):
            return key, items
    return None


def _rules(
    node: ast.expr | None, key: str, definitions: dict[str, _Definition]
) -> list[tuple[str, frozenset[str]]] | None:
    """Pair literal items in their defining scope. An opaque unpack loses all indices."""
    result: list[tuple[str, frozenset[str]]] = []
    remaining = 4096

    def unpack(value: ast.expr, owner: str, depth: int) -> bool:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 16:
            return False
        module = Path(owner.rpartition(":")[0])
        imports = definitions[owner].imports
        if sequence := _sequence(value, module, imports, definitions):
            target, literal = sequence
            return unpack(literal, target, depth + 1)
        if isinstance(value, ast.List | ast.Tuple):
            items = value.elts
        elif depth:
            return False
        else:
            items = [value]  # A single guard or effect.
        for item in items:
            if isinstance(item, ast.Starred):
                if not unpack(item.value, owner, depth + 1):
                    return False
            else:
                reads, _ = _reads(ast.Expr(item), module, imports)
                result.append((ast.dump(item), frozenset(reads.keys() & definitions.keys())))
        return True

    return result if node is None or unpack(node, key, 0) else None


class _Expand(ast.NodeTransformer):
    """Substitute simple local expression helpers for source comparison only.

    Never evaluate a call. Leave opaque Python intact so dependency changes
    still cause a conservative review. Bound expansion of nested helpers.
    """

    def __init__(self, definitions: dict[str, _Definition], module: Path) -> None:
        self.definitions = definitions
        self.module = module
        self.names: dict[str, ast.expr] = {}
        self.remaining = 4096
        self.depth = 0

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if node.id not in self.names:
            return node
        value = self.names[node.id]
        self.remaining -= sum(1 for _ in ast.walk(value))
        if self.remaining < 0:
            raise OverflowError
        return copy.deepcopy(value)

    def visit_Call(self, node: ast.Call) -> ast.expr:
        self.generic_visit(node)
        if not isinstance(node.func, ast.Name) or self.depth >= 6:
            return node
        definition = self.definitions.get(f"{self.module}:{node.func.id}")
        if definition is None or not isinstance(definition.node, ast.FunctionDef):
            return node
        fn = definition.node
        params = fn.args
        if fn.decorator_list or params.vararg or params.kwarg or params.posonlyargs:
            return node
        if len(node.args) != len(params.args) or any(not kw.arg for kw in node.keywords):
            return node
        names = {param.arg: arg for param, arg in zip(params.args, node.args, strict=True)}
        for param, default in zip(params.kwonlyargs, params.kw_defaults, strict=True):
            if default is not None:
                names[param.arg] = default
        names.update({kw.arg: kw.value for kw in node.keywords if kw.arg})
        outer, self.names = self.names, names
        self.depth += 1
        try:
            for stmt in fn.body:
                match stmt:
                    case ast.Expr(value=ast.Constant(value=str())):
                        continue
                    case ast.Assign(targets=[ast.Name(id=name)], value=value):
                        names[name] = self.visit(copy.deepcopy(value))
                    case ast.Return(value=ast.expr() as value):
                        return self.visit(copy.deepcopy(value))
                    case _:
                        break
            return node
        finally:
            self.names = outer
            self.depth -= 1

    def visit(self, node: ast.AST) -> Any:
        self.remaining -= 1
        if self.remaining < 0:
            raise OverflowError
        return super().visit(node)


def _action(key: str, definitions: dict[str, _Definition]) -> dict[str, ast.expr] | None:
    module, _, name = key.rpartition(":")
    node = definitions[key].node
    if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
        return None
    try:
        value = _Expand(definitions, Path(module)).visit(copy.deepcopy(node.value))
    except (OverflowError, RecursionError):
        return None
    if isinstance(value, ast.Tuple) and isinstance(node, ast.Assign):
        match node.targets:
            case [ast.Tuple(elts=targets)] if len(value.elts) == len(targets):
                value = next(
                    (
                        v
                        for t, v in zip(targets, value.elts, strict=True)
                        if isinstance(t, ast.Name) and t.id == name
                    ),
                    None,
                )
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "Action"
        and all(kw.arg for kw in value.keywords)
    ):
        return {kw.arg: kw.value for kw in value.keywords if kw.arg}
    return None


class Changes:
    def __init__(
        self,
        before: dict[str, _Definition],
        after: dict[str, _Definition],
        entities: dict[str, type],
    ) -> None:
        self.before, self.after = before, after
        self.fields: set[tuple[type, str]] = set()
        self.writes: dict[str, set[tuple[type, str]]] = defaultdict(set)
        self.changed: set[str] = set()
        users = defaultdict(set)
        for key, definition in after.items():
            dependencies = definition.reads
            prev = before.get(key)
            if prev is None:
                self.changed.add(key)
            elif prev != definition:
                if key in entities and (delta := _field_delta(prev.node, definition.node)):
                    self.fields.update((entities[key], field) for field in delta)
                    # New dependencies confined to edited fields (e.g. their type)
                    # already reach consumers through the field check below.
                    assert isinstance(definition.node, ast.ClassDef)
                    retained = copy.copy(definition.node)
                    retained.body = [
                        n
                        for n in retained.body
                        if not (
                            isinstance(n, ast.AnnAssign)
                            and isinstance(n.target, ast.Name)
                            and n.target.id in delta
                        )
                    ]
                    reads, _ = _reads(retained, Path(key.rpartition(":")[0]), definition.imports)
                    dependencies = dependencies & (prev.reads | reads.keys())
                elif targets := _write_delta(prev, definition, key.rpartition(":")[0], entities):
                    self.writes[key].update(targets)
                else:
                    self.changed.add(key)
            for dependency in dependencies:
                users[dependency].add(key)
        # Propagate changed write targets only to consumers of that list.
        pending = deque(self.writes)
        while pending:
            source = pending.popleft()
            for user in users[source]:
                if not self.writes[source] <= self.writes[user]:
                    self.writes[user].update(self.writes[source])
                    pending.append(user)
        pending = deque(self.changed)
        while pending:
            for user in users[pending.popleft()] - self.changed:
                self.changed.add(user)
                pending.append(user)

    def select(self, key: str, action: Action) -> Selection:
        """Narrow only where a source expression can be paired with a runtime item."""
        all_items = {
            (part, i) for part in ("pre", "effect") for i in range(len(getattr(action, part)))
        }
        if key not in self.before:
            return all_items
        selected = set()
        if self.fields or key in self.writes:
            for part, i in all_items:
                item = getattr(action, part)[i]
                if isinstance(item, Set | Add | Subtract) and (
                    item.field.entity_cls,
                    item.field.field_name,
                ) in self.writes.get(key, set()):
                    selected.add((part, i))
                if self.fields:
                    try:
                        variables, _ = _action_vars(
                            Action(pre=[item]) if part == "pre" else Action(effect=[item]), {}
                        )
                    except _Unsliceable:
                        selected.add((part, i))
                    else:
                        if any((_entity_cls(cls), name) in self.fields for cls, name in variables):
                            selected.add((part, i))
        if key not in self.changed:
            return selected
        prev, current = self.before[key], self.after[key]
        old, new = _action(key, self.before), _action(key, self.after)
        if old is None or new is None:
            return all_items
        module = Path(key.rpartition(":")[0])

        def affected(node: ast.expr) -> bool:
            reads, _ = _reads(ast.Expr(node), module, current.imports)
            old_reads, _ = _reads(ast.Expr(node), module, prev.imports)
            return bool(reads.keys() & self.changed) or reads.keys() != old_reads.keys()

        for attr in ("id", "params", "where"):
            if attr in new and (
                affected(new[attr]) or attr not in old or ast.dump(new[attr]) != ast.dump(old[attr])
            ):
                return all_items
            if attr in old and attr not in new:
                return all_items
        for part in ("pre", "effect"):
            if part not in new:
                continue
            if (
                part in old
                and ast.dump(old[part]) == ast.dump(new[part])
                and not affected(new[part])
            ):
                continue
            previous = _rules(old.get(part), key, self.before)
            current_rules = _rules(new[part], key, self.after)
            if (
                previous is None
                or current_rules is None
                or len(current_rules) != len(getattr(action, part))
            ):
                selected.update(pair for pair in all_items if pair[0] == part)
                continue
            changed = _added(previous, current_rules)
            changed.update(i for i, (_, refs) in enumerate(current_rules) if refs & self.changed)
            selected.update((part, i) for i in changed)
        return selected
