"""Plan and replay full-review restoration trials."""

from __future__ import annotations

import ast
import builtins
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from enum import Enum, EnumType, StrEnum
from itertools import pairwise
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import analint
from analint import (
    And,
    Enabled,
    If,
    Implies,
    In,
    IsNotNull,
    IsNull,
    Not,
    Or,
)
from analint.example_trials import (
    Trial,
    _trial_occurrences,
    example_outcome,
    example_skip_reason,
    relevant_examples,
)
from analint.impact import (
    _MEMBERSHIP_KINDS,
    _action_items,
    _composed_membership,
    _declared_names,
    _evidence,
    _named_call,
    _reads,
    _registration_target,
    _retained_occurrences,
    _Snapshot,
    _syntax,
)
from analint.models.action import Action
from analint.models.conditional import _If
from analint.models.effect import Add, Set, Subtract
from analint.models.enabled import _Enabled
from analint.models.entity import Entity, EntityMeta, FieldDescriptor
from analint.models.expr import _AddExpr, _FloorDivExpr, _MulExpr, _SubExpr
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
from analint.models.root import Spec
from analint.models.scenario import Scenario
from analint.property_trials import property_outcome, property_skip
from analint.reporter.base import ValidationResult
from analint.validator.model_memo import ModelMemo
from analint.validator.run_budget import current_budget

_COMPARISONS = {
    ast.Eq: (_Eq, _Eq),
    ast.NotEq: (_Ne, _Ne),
    ast.Gt: (_Gt, _Lt),
    ast.GtE: (_Gte, _Lte),
    ast.Lt: (_Lt, _Gt),
    ast.LtE: (_Lte, _Gte),
}
_ARITHMETIC = {
    ast.Add: _AddExpr,
    ast.Sub: _SubExpr,
    ast.Mult: _MulExpr,
    ast.FloorDiv: _FloorDivExpr,
}
_LOGICAL = {And: _And, Or: _Or, Not: _Not, Implies: _Implies}
_FACTORIES = (*_LOGICAL, In, IsNull, IsNotNull, Enabled)
_DSL_NODES = (
    _And,
    _Or,
    _Not,
    _Implies,
    _In,
    _IsNull,
    _IsNotNull,
    _Enabled,
    *(pair[0] for pair in _COMPARISONS.values()),
    *_ARITHMETIC.values(),
)
_MISSING = object()
RESTORATION_SECTIONS = {"pre": "guard_restorations", "effect": "effect_restorations"}
_EFFECTS = (Set, Add, Subtract)
GUARD_REWRITE_REASONS = frozenset({"changed_action_rules", "changed", "source_edits"})


class _Unavailable(ValueError):
    pass


def _direct_value(node: ast.stmt) -> ast.expr | None:
    match node:
        case ast.Assign(targets=[ast.Name()], value=value):
            return value
        case ast.AnnAssign(target=ast.Name(), value=value):
            return value
    return None


def _opaque_action_arguments(call: ast.Call) -> bool:
    return bool(call.args) or any(kw.arg is None for kw in call.keywords)


def _action_call(snapshot: _Snapshot, key: str, kind: str) -> ast.Call:
    constructor = _named_call(snapshot, key)
    if constructor is None or constructor.kind != "Action":
        raise _Unavailable("Both versions need a direct Action declaration.")
    call = constructor.call
    if _direct_value(snapshot.definitions[key].node) is not call or _opaque_action_arguments(call):
        raise _Unavailable("Action declarations must be direct and use explicit keywords.")
    for kw in call.keywords:
        if kw.arg in ("params", "family") and not (
            isinstance(kw.value, ast.List) and not kw.value.elts and kw.arg == "params"
        ):
            raise _Unavailable(f"Parameterized actions are outside {kind} restoration scope.")
    return call


def _guard_list(call: ast.Call) -> list[ast.expr]:
    pre = next((kw.value for kw in call.keywords if kw.arg == "pre"), None)
    if pre is None:
        return []
    if not isinstance(pre, ast.List) or any(isinstance(item, ast.Starred) for item in pre.elts):
        raise _Unavailable("Both versions need an explicit pre list without unpacking.")
    return pre.elts


def _effect_list(snapshot: _Snapshot, key: str, call: ast.Call) -> list[ast.expr]:
    value = next((kw.value for kw in call.keywords if kw.arg == "effect"), None)
    items = _action_items(snapshot, key, value, "effect")
    if items is None:
        raise _Unavailable("Both versions need explicit effects without unpacking.")
    return items


type _Alignment = tuple[dict[int, int], list[int], list[int]]


def _alignment(old: list[ast.expr], new: list[ast.expr]) -> _Alignment:
    """Reuse impact's matches and give each unambiguous change a current position."""
    previous = [ast.dump(node) for node in old]
    current = [ast.dump(node) for node in new]
    retained = _retained_occurrences(previous, current)
    old_anchors, new_anchors = list(retained), list(retained.values())
    if new_anchors != sorted(new_anchors):
        raise _Unavailable("Retained guards were reordered.")
    # A repeated guard can make the location of a removed occurrence uncertain.
    for keys, anchors in ((previous, old_anchors), (current, new_anchors)):
        start = len(keys)
        for anchor in reversed(anchors):
            latest = next(i for i in range(start - 1, -1, -1) if keys[i] == keys[anchor])
            if latest != anchor:
                raise _Unavailable("Repeated guards make occurrence alignment ambiguous.")
            start = latest
    return retained, old_anchors, new_anchors


def _position(
    index: int,
    target: int | None,
    old_anchors: list[int],
    new_anchors: list[int],
    old_size: int,
    new_size: int,
) -> int:
    gap = bisect_left(old_anchors, index)
    start_old = old_anchors[gap - 1] + 1 if gap else 0
    start_new = new_anchors[gap - 1] + 1 if gap else 0
    end_old = old_anchors[gap] if gap < len(old_anchors) else old_size
    end_new = new_anchors[gap] if gap < len(new_anchors) else new_size
    if start_new == end_new and target is None:
        return start_new
    if end_old - start_old == end_new - start_new and target == start_new + index - start_old:
        return target
    raise _Unavailable("Cannot align the edited guard within its retained neighbours.")


def _writes(tree: ast.Module) -> Counter[str]:
    """Count visible module bindings, including writes inside control flow."""
    names = Counter()
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        match node:
            case (
                ast.ClassDef(name=name)
                | ast.FunctionDef(name=name)
                | ast.AsyncFunctionDef(name=name)
            ):
                names[name] += 1
                continue
            case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
                names.update(a.asname or a.name.split(".")[0] for a in aliases)
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()):
                names[name] += 1
            case (
                ast.ExceptHandler(name=str() as name)
                | ast.MatchAs(name=str() as name)
                | ast.MatchStar(name=str() as name)
                | ast.MatchMapping(rest=str() as name)
            ):
                names[name] += 1
            case (
                ast.Attribute(ctx=ast.Store() | ast.Del())
                | ast.Subscript(ctx=ast.Store() | ast.Del())
            ):
                root = node
                while isinstance(root, (ast.Attribute, ast.Subscript)):
                    root = root.value
                if isinstance(root, ast.Name):
                    names[root.id] += 1
        pending.extend(ast.iter_child_nodes(node))
    return names


def _same_value(expected: Any, actual: Any, *, effect: bool = False) -> bool:
    """Compare known DSL shapes without calling overloaded predicate equality."""
    if expected is actual:
        return True
    if type(expected) is not type(actual):
        return False
    if type(expected) in (bool, int, float, str):
        return expected == actual
    if type(expected) is list:
        return len(expected) == len(actual) and all(
            _same_value(a, b, effect=effect) for a, b in zip(expected, actual, strict=True)
        )
    if type(expected) is dict:
        return (
            all(type(key) is str for key in actual)
            and expected.keys() == actual.keys()
            and all(
                _same_value(value, actual[key], effect=effect) for key, value in expected.items()
            )
        )
    if type(expected) in _DSL_NODES or (effect and type(expected) in (*_EFFECTS, _If)):
        return all(
            _same_value(vars(expected)[f.name], vars(actual)[f.name], effect=effect)
            for f in fields(expected)
        )
    return False


def _literal(node: ast.expr) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) is int
    ):
        return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    return _MISSING


def _normalize(value: Any) -> Any:
    return normalize_predicate(value) if type(value) is FieldDescriptor else value


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (prefix := _dotted_name(node.value)):
        return f"{prefix}.{node.attr}"
    return ""


def _local_key(snapshot: _Snapshot, key: str, spelling: str) -> str | None:
    imports = snapshot.definitions[key].imports
    prefix, _, name = spelling.rpartition(".")
    if not prefix:
        return imports.get(name, f"{key.rpartition(':')[0]}:{name}")
    if (module := imports.get(prefix)) and ":" not in module:
        return f"{module}:{name}"
    return None


class _SourceRestorations:
    def __init__(
        self, root: Path, before: _Snapshot, after: _Snapshot, spec: Spec, modules: list[ModuleType]
    ) -> None:
        self.before = before
        self.after = after
        self.spec = spec
        self.actions = {id(action) for action in spec.actions}
        self.entities = {id(entity) for entity in spec.entities}
        self.scoped = {id(scope.entity_cls) for scope in spec.scopes}
        self.modules = {}
        for module in modules:
            names = vars(module)
            if filename := names.get("__file__"):
                path = Path(filename).resolve()
                if path.is_relative_to(root):
                    self.modules[str(path.relative_to(root))] = names
        self.writes = [
            {file: _writes(tree) for file, tree in snapshot.module_nodes.items()}
            for snapshot in (before, after)
        ]

    def _single(self, key: str) -> bool:
        file, _, name = key.rpartition(":")
        return all(counts.get(file, {}).get(name, 0) == 1 for counts in self.writes)

    def _unchanged(self, key: str, seen: set[str] | None = None) -> None:
        if seen is None:
            seen = set()
        if key in seen:
            return
        seen.add(key)
        old = self.before.definitions.get(key)
        new = self.after.definitions.get(key)
        if old is None or old != new or not self._single(key):
            raise _Unavailable(f"Local declaration {key} changed or has ambiguous bindings.")
        file = key.rpartition(":")[0]
        old_refs, _ = _reads(old.node, Path(file), old.imports)
        new_refs, _ = _reads(new.node, Path(file), new.imports)
        old_imports = self.before.external_imports[file]
        new_imports = self.after.external_imports[file]
        if old_refs.keys() != new_refs.keys():
            raise _Unavailable(f"Dependencies of {key} changed.")
        for ref in old_refs:
            name = ref.rpartition(":")[2]
            if old_imports.get(name) != new_imports.get(name):
                raise _Unavailable(f"Imports used by {key} changed.")
        for ref in old.reads:
            self._unchanged(ref, seen)

    def _read(self, file: str, node: ast.expr) -> Any:
        if isinstance(node, ast.Name):
            return self.modules.get(file, {}).get(node.id, _MISSING)
        if isinstance(node, ast.Attribute):
            owner = self._read(file, node.value)
            if type(owner) in (ModuleType, EntityMeta):
                return vars(owner).get(node.attr, _MISSING)
            if type(owner) is EnumType:
                return vars(owner)["_member_map_"].get(node.attr, _MISSING)
        return _MISSING

    def _local(self, key: str, node: ast.expr, kind: str = "guard") -> tuple[str, Any]:
        file = key.rpartition(":")[0]
        spelling = _dotted_name(node)
        old = _local_key(self.before, key, spelling)
        new = _local_key(self.after, key, spelling)
        if old is None or old != new or not self._single(f"{file}:{spelling.split('.')[0]}"):
            raise _Unavailable(f"A {kind} binding changed between revisions.")
        self._unchanged(old)
        origin, _, name = old.rpartition(":")
        value = self.modules.get(origin, {}).get(name, _MISSING)
        if value is _MISSING or self._read(file, node) is not value:
            raise _Unavailable(f"A local {kind} binding does not match the loaded module.")
        return old, value

    def _field(self, key: str, node: ast.expr, kind: str = "guard") -> tuple[str, FieldDescriptor]:
        if not isinstance(node, ast.Attribute):
            raise _Unavailable("Expected a direct singleton entity field.")
        ref, entity = self._local(key, node.value, kind)
        declaration = self.after.definitions[ref].node
        if (
            not isinstance(declaration, ast.ClassDef)
            or type(entity) is not EntityMeta
            or not issubclass(entity, Entity)
            or id(entity) in self.scoped
        ):
            raise _Unavailable(
                f"{kind.capitalize()} field needs an unchanged local singleton entity."
            )
        desc = vars(entity).get(node.attr)
        if type(desc) is not FieldDescriptor or desc.entity_cls is not entity:
            raise _Unavailable(
                f"{kind.capitalize()} field must be declared directly on its entity."
            )
        return ref, desc

    def _enum_member(
        self, key: str, ref: str, desc: FieldDescriptor, node: ast.Attribute, kind: str
    ) -> Any:
        enum_ref, enum = self._local(key, node.value, kind)
        annotation = desc.entity_cls.__annotations__.get(desc.field_name)
        if isinstance(annotation, str):
            annotation = self.modules[ref.rpartition(":")[0]].get(annotation)
        if (
            type(enum) is EnumType
            and annotation is enum
            and isinstance(self.after.definitions[enum_ref].node, ast.ClassDef)
            and enum.__bases__ in ((Enum,), (StrEnum,))
        ):
            member = vars(enum)["_member_map_"].get(node.attr)
            if type(member) is enum:
                return member
        return _MISSING

    def simple(
        self, key: str, node: ast.expr | None, *, named: bool = True
    ) -> tuple[FieldDescriptor, Predicate]:
        if named and isinstance(node, ast.Name):
            ref, loaded = self._local(key, node)
            value = _direct_value(self.after.definitions[ref].node)
            desc, expected = self.simple(ref, value, named=False)
            if not _same_value(expected, _normalize(loaded)):
                raise _Unavailable("Named guard does not match its loaded value.")
            return desc, expected
        if isinstance(node, ast.Attribute):
            _, desc = self._field(key, node)
            expected = _normalize(desc)
            if type(expected) is _Eq:
                return desc, expected
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            operators = _COMPARISONS.get(type(node.ops[0]))
            left, right = node.left, node.comparators[0]
            if operators is not None:
                reverse = type(_literal(left)) in (bool, int)
                lhs, rhs = (right, left) if reverse else (left, right)
                ref, desc = self._field(key, lhs)
                value = _literal(rhs)
                if type(value) in (bool, int):
                    return desc, operators[reverse](desc, value)
                if isinstance(rhs, ast.Attribute) and operators[0] in (_Eq, _Ne):
                    member = self._enum_member(key, ref, desc, rhs, "guard")
                    if member is not _MISSING:
                        return desc, operators[0](desc, member)
        raise _Unavailable("Guard is outside the simple boolean, literal or enum whitelist.")

    def _current(self, file: str, node: ast.expr, *, effect: bool = False) -> Any:
        """Recognize retained expressions for order checking without running spec code."""
        if (value := _literal(node)) is not _MISSING:
            return value
        if isinstance(node, ast.List):
            return [self._current(file, item, effect=effect) for item in node.elts]
        if isinstance(node, ast.BinOp) and (op := _ARITHMETIC.get(type(node.op))) is not None:
            return op(
                self._current(file, node.left, effect=effect),
                self._current(file, node.right, effect=effect),
            )
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            operators = _COMPARISONS.get(type(node.ops[0]))
            if operators is not None:
                left = self._current(file, node.left, effect=effect)
                right = self._current(file, node.comparators[0], effect=effect)
                symbolic = (FieldDescriptor, *_ARITHMETIC.values())
                if type(left) in symbolic:
                    return operators[0](left, right)
                if type(right) in symbolic:
                    return operators[1](right, left)
        if isinstance(node, ast.Call) and all(kw.arg is not None for kw in node.keywords):
            factory = self._read(file, node.func)
            factories = (*_FACTORIES, If) if effect else _FACTORIES
            if any(factory is item for item in factories):
                args = [self._current(file, arg, effect=effect) for arg in node.args]
                kwargs = {
                    kw.arg: self._current(file, kw.value, effect=effect)
                    for kw in node.keywords
                    if kw.arg is not None
                }
                # Only normalise known fields and pass known predicates to the logical factories.
                if any(factory is item for item in (And, Or, Not, Implies)):
                    args = [_normalize(arg) for arg in args]
                    kwargs = {name: _normalize(arg) for name, arg in kwargs.items()}
                    if not all(
                        issubclass(type(arg), Predicate) or type(arg) is bool
                        for arg in (*args, *kwargs.values())
                    ):
                        return _MISSING
                try:
                    return factory(*args, **kwargs)
                except TypeError:
                    return _MISSING
        return self._read(file, node)

    def _action(self, key: str, old_call: ast.Call, new_call: ast.Call, kind: str) -> Action:
        file, _, name = key.rpartition(":")
        loaded = self.modules.get(file, {}).get(name)
        if not self._single(key) or self._read(file, new_call.func) is not Action:
            raise _Unavailable("No unambiguous registered non-parameterized Action binding.")
        stable = kind == "guard"
        previous = self._constructor_binding(self.before, file, old_call.func, stable=stable)
        current = self._constructor_binding(self.after, file, new_call.func, stable=stable)
        origins = {"analint.Action", "analint.models.action.Action"}
        matched = previous == current if stable else {previous, current} <= origins
        if not matched or type(loaded) is not Action or id(loaded) not in self.actions:
            raise _Unavailable("No unambiguous registered non-parameterized Action binding.")
        action = cast(Action, loaded)
        if action.params or action.family or action._bindings is not None:
            raise _Unavailable(f"Parameterized actions are outside {kind} restoration scope.")
        return action

    def guards(self, key: str) -> tuple[Action, list[ast.expr], list[ast.expr], _Alignment]:
        old_call = _action_call(self.before, key, "guard")
        new_call = _action_call(self.after, key, "guard")
        old, new = _guard_list(old_call), _guard_list(new_call)
        action = self._action(key, old_call, new_call, "guard")
        file = key.rpartition(":")[0]
        if (
            type(action.pre) is not list
            or len(new) != len(action.pre)
            or not all(
                _same_value(_normalize(self._current(file, node)), loaded)
                for node, loaded in zip(new, action.pre, strict=True)
            )
        ):
            raise _Unavailable(
                "Current pre list length or order could not be verified against runtime."
            )
        return action, old, new, _alignment(old, new)

    def named_edits(self, part: str) -> list[dict]:
        """Find edited definitions at retained, explicitly written rule uses."""
        kind = "guard" if part == "pre" else "effect"
        edits = []
        for key in sorted(self.before.definitions.keys() & self.after.definitions.keys()):
            file, _, name = key.rpartition(":")
            action = self.modules.get(file, {}).get(name)
            if (
                type(action) is not Action
                or id(action) not in self.actions
                or action.params
                or action.family
            ):
                continue
            try:
                old_call = _action_call(self.before, key, kind)
                new_call = _action_call(self.after, key, kind)
                if part == "pre":
                    old, new = _guard_list(old_call), _guard_list(new_call)
                else:
                    old = _effect_list(self.before, key, old_call)
                    new = _effect_list(self.after, key, new_call)
            except _Unavailable:
                continue
            # Keep candidate matches even when order or duplicate occurrences
            # will prevent verification of the alignment during planning.
            retained = _retained_occurrences(list(map(_syntax, old)), list(map(_syntax, new)))
            for i, j in retained.items():
                use = old[i]
                if part == "effect":
                    try:
                        _, _, use = self._effect_parts(self.before, key, use)
                    except _Unavailable:
                        continue
                spelling = _dotted_name(use)
                if not spelling:
                    continue
                previous = _local_key(self.before, key, spelling)
                current = _local_key(self.after, key, spelling)
                a = self.before.definitions.get(previous) if previous else None
                b = self.after.definitions.get(current) if current else None
                if a is None and b is None:
                    continue
                lhs = (_direct_value(a.node) or a.node) if a else old[i]
                rhs = (_direct_value(b.node) or b.node) if b else new[j]
                if previous == current and _syntax(lhs) == _syntax(rhs):
                    continue
                before, after = _evidence(lhs, i), _evidence(rhs, j)
                assert before is not None and after is not None
                if a:
                    before["line"] = a.line
                if b:
                    after["line"] = b.line
                edits.append(
                    {
                        "key": key,
                        "id": action.id,
                        "classification": "review",
                        "definition_key": current if b else previous,
                        "before": before,
                        "after": after,
                    }
                )
        return edits

    def named_binding(
        self, key: str, old: ast.expr, new: ast.expr, kind: str
    ) -> tuple[str, ast.expr, ast.expr, Any]:
        spelling = _dotted_name(new)
        file, _, _ = key.rpartition(":")
        previous = _local_key(self.before, key, spelling)
        ref = _local_key(self.after, key, spelling)
        name = spelling.split(".")[0]
        if (
            ref is None
            or ref != previous
            or not self._single(ref)
            or not self._single(f"{file}:{name}")
        ):
            raise _Unavailable(f"Named {kind} binding changed or is ambiguous.")
        a = self.before.definitions.get(ref)
        b = self.after.definitions.get(ref)
        if a is None or b is None:
            raise _Unavailable(f"Both versions need a direct named {kind} definition.")
        for snapshot, use, definition in ((self.before, old, a), (self.after, new, b)):
            binding: ast.stmt | None = definition.node
            imports = snapshot.definitions[key].imports
            if name in imports or spelling.rpartition(".")[0] in imports:
                binding = next(
                    (
                        stmt
                        for stmt in snapshot.module_nodes[file].body
                        if isinstance(stmt, (ast.Import, ast.ImportFrom))
                        and any(
                            (alias.asname or alias.name.split(".")[0]) == name
                            for alias in stmt.names
                        )
                    ),
                    None,
                )
            if binding is None or (binding.lineno, binding.col_offset) >= (
                use.lineno,
                use.col_offset,
            ):
                raise _Unavailable(f"Named {kind} must be bound before its use.")
        previous_value, current_value = _direct_value(a.node), _direct_value(b.node)
        if previous_value is None or current_value is None:
            raise _Unavailable(f"Both versions need a direct named {kind} definition.")
        origin, _, binding_name = ref.rpartition(":")
        loaded = self.modules.get(origin, {}).get(binding_name, _MISSING)
        if loaded is _MISSING or self._read(file, new) is not loaded:
            raise _Unavailable(f"Named {kind} does not match the loaded value at this occurrence.")
        return ref, previous_value, current_value, loaded

    def named_guard(
        self, key: str, action: Action, old: ast.expr, new: ast.expr, position: int
    ) -> tuple[str, ast.expr, ast.expr]:
        ref, previous_value, current_value, loaded = self.named_binding(key, old, new, "guard")
        actual = action.pre[position]
        expected = _normalize(self._current(ref.rpartition(":")[0], current_value))
        matches = (
            _same_value(expected, actual) if type(loaded) is FieldDescriptor else actual is loaded
        )
        if not _same_value(expected, _normalize(loaded)) or not matches:
            raise _Unavailable("Named guard does not match the loaded value at this occurrence.")
        return ref, previous_value, current_value

    def logical_binding(self, snapshot: _Snapshot, key: str, node: ast.expr) -> str:
        if (
            not isinstance(node, ast.Call)
            or node.keywords
            or any(isinstance(arg, ast.Starred) for arg in node.args)
        ):
            raise _Unavailable("Compound guards need explicit positional operands.")
        file = key.rpartition(":")[0]
        origin = self._constructor_binding(snapshot, file, node.func, "Guard factory", stable=False)
        for factory in _LOGICAL:
            if origin in (
                f"analint.{factory.__name__}",
                f"{factory.__module__}.{factory.__name__}",
            ) and (snapshot is self.before or self._read(file, node.func) is factory):
                return origin
        raise _Unavailable("Guard factory is outside the directly imported Analint whitelist.")

    def retained_leaf(self, key: str, node: ast.expr) -> None:
        # A retained spelling can hide an edited nested definition.
        if spelling := _dotted_name(node):
            for snapshot in (self.before, self.after):
                if _local_key(snapshot, key, spelling) in snapshot.definitions:
                    self._local(key, node)
                    return

    def _effect_parts(
        self, snapshot: _Snapshot, key: str, node: ast.expr
    ) -> tuple[type[Set] | type[Add] | type[Subtract], ast.expr, ast.expr]:
        if not isinstance(node, ast.Call):
            raise _Unavailable("Expected a direct Set, Add or Subtract effect.")
        file = key.rpartition(":")[0]
        origin = self._constructor_binding(snapshot, file, node.func, "Effect", stable=False)
        factory = next(
            (
                cls
                for cls in _EFFECTS
                if origin in (f"analint.{cls.__name__}", f"{cls.__module__}.{cls.__name__}")
            ),
            None,
        )
        if factory is None or (
            snapshot is self.after and self._read(file, node.func) is not factory
        ):
            raise _Unavailable(
                "Effect constructor does not match a directly imported Analint effect."
            )
        operand = "value" if factory is Set else "amount"
        names = ("field", operand)
        args = dict(zip(names, node.args, strict=False))
        if len(node.args) <= 2 and not any(isinstance(arg, ast.Starred) for arg in node.args):
            for kw in node.keywords:
                if kw.arg not in names or kw.arg in args:
                    break
                args[kw.arg] = kw.value
            else:
                if args.keys() == set(names):
                    return factory, args["field"], args[operand]
        raise _Unavailable("Effect needs explicit field and operand arguments without unpacking.")

    def _simple_effect(
        self, snapshot: _Snapshot, key: str, node: ast.expr, *, definition: ast.expr | None = None
    ) -> Set | Add | Subtract:
        factory, field, operand = self._effect_parts(snapshot, key, node)
        if definition is not None:
            operand = definition
        ref, desc = self._field(key, field, "effect")
        assert isinstance(field, ast.Attribute)
        if id(desc.entity_cls) not in self.entities or desc.field_name != field.attr:
            raise _Unavailable("Effect target must be a field of an entity in the current model.")
        value = _literal(operand)
        if factory is Set and isinstance(operand, ast.Attribute):
            value = self._enum_member(key, ref, desc, operand, "effect")
            if value is not _MISSING:
                return Set(desc, value)
        if type(value) is int or (factory is Set and type(value) is bool):
            return factory(desc, value)
        raise _Unavailable("Effect operand is outside the integer, boolean or enum whitelist.")

    def effects(
        self, key: str
    ) -> tuple[Action, list[ast.expr], list[ast.expr], list[int | None], list[int]]:
        old_call = _action_call(self.before, key, "effect")
        new_call = _action_call(self.after, key, "effect")
        action = self._action(key, old_call, new_call, "effect")
        file = key.rpartition(":")[0]
        old = _effect_list(self.before, key, old_call)
        new = _effect_list(self.after, key, new_call)
        if type(action.effect) is not list or len(new) != len(action.effect):
            raise _Unavailable("Current effect list length does not match the loaded action.")
        current_targets = []
        for node, loaded in zip(new, action.effect, strict=True):
            expression = ast.unparse(node)
            try:
                factory, field, operand = self._effect_parts(self.after, key, node)
            except _Unavailable as exc:
                raise _Unavailable(f"Cannot verify current effect {expression}: {exc}") from exc
            desc = self._read(file, field)
            value = self._current(file, operand, effect=True)
            if value is _MISSING:
                raise _Unavailable(f"Cannot verify the operand of current effect {expression}.")
            expected = factory(desc, value)
            if not _same_value(expected, loaded, effect=True):
                raise _Unavailable(
                    f"Current effect list order or values do not match the loaded action "
                    f"at {expression}."
                )
            current_targets.append(id(desc))
        previous_targets = []
        for node in old:
            try:
                _, field, _ = self._effect_parts(self.before, key, node)
                _, desc = self._field(key, field, "effect")
            except _Unavailable:
                previous_targets.append(None)
            else:
                previous_targets.append(id(desc))
        return action, old, new, previous_targets, current_targets

    def _constructor_binding(
        self,
        snapshot: _Snapshot,
        file: str,
        func: ast.expr,
        label: str = "Action",
        *,
        stable: bool = True,
    ) -> str:
        imports = snapshot.external_imports[file]
        match func:
            case ast.Name(id=name):
                suffix = ""
            case ast.Attribute(value=ast.Name(id=name), attr=attr):
                suffix = "." + attr
            case _:
                raise _Unavailable(f"{label} constructor must be directly imported.")
        origin = imports.get(name, "") + suffix
        counts = self.writes[int(snapshot is self.after)][file]
        if (
            not origin.startswith("analint.")
            or counts[name] != 1
            or (stable and not self._single(f"{file}:{name}"))
        ):
            raise _Unavailable(f"{label} constructor binding is opaque or changed.")
        if not stable and not any(
            isinstance(stmt, (ast.Import, ast.ImportFrom))
            and (stmt.lineno, stmt.col_offset) < (func.lineno, func.col_offset)
            and any((a.asname or a.name.split(".")[0]) == name for a in stmt.names)
            for stmt in snapshot.module_nodes[file].body
        ):
            raise _Unavailable(f"{label} constructor must be directly imported before use.")
        return origin


def prepare_restorations(
    source: _SourceRestorations,
    changes: list[dict],
) -> tuple[dict[str, dict], dict[str, dict[int, Trial]]]:
    """Return evidence by section and executable trials by component and row index."""
    edits = {part: [] for part in RESTORATION_SECTIONS}
    for row in changes:
        part = row["component"]
        if part not in edits or row["classification"] == "added":
            continue
        if part == "effect" and row["before"] is None:
            previous = _named_call(source.before, row["key"])
            if previous is not None and not _opaque_action_arguments(previous.call):
                continue  # The old action truly omitted its effects.
        edits[part].append(row)
    for part in edits:
        named_edits = source.named_edits(part)
        # Impact also reports reordered guards. A named restoration already
        # accounts for that pair, with the alignment failure as its reason.
        named_pairs = {
            (row["key"], row["before"]["index"], row["after"]["index"]) for row in named_edits
        }
        edits[part] = [
            row
            for row in edits[part]
            if (row["key"], (row["before"] or {}).get("index"), (row["after"] or {}).get("index"))
            not in named_pairs
        ] + named_edits
    reports, plans = {}, {}
    for part, section in RESTORATION_SECTIONS.items():
        reports[section], plans[part] = _prepare_trials(source, edits[part], part)
    return reports, plans


def _literal_guard(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute):
        return True  # Restoration has verified a bare boolean singleton field.
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        lhs, rhs = node.left, node.comparators[0]
        if type(_literal(lhs)) in (bool, int):
            lhs, rhs = rhs, lhs
        return isinstance(lhs, ast.Attribute) and type(_literal(rhs)) in (bool, int)
    return False


def _registered_once(snapshot: _Snapshot, key: str, *, all_members: bool = False) -> bool:
    categories = {"actions": {"Action"}}
    if all_members:
        categories.update(_MEMBERSHIP_KINDS)
    registrations = _composed_membership(snapshot, categories)
    return (
        registrations is not None
        and not any(reg.opaque for reg in registrations.values())
        and sum(key in reg.targets for reg in registrations.values()) == 1
    )


def _identical_substitution(
    before: _Snapshot,
    after: _Snapshot,
    module: str,
    use: ast.expr,
    expression: ast.expr,
    *,
    assignment: ast.stmt | None = None,
) -> bool:
    # Substitute by node identity and compare the entire module, including imports.
    copies: dict = {id(use): expression}
    restored = deepcopy(after.module_nodes[module], copies)
    if assignment is not None:
        restored.body.remove(copies[id(assignment)])
    return ast.dump(restored) == before.module_syntax[module]


def _identity_action(
    source: _SourceRestorations, key: str, action_ids: list[str], kind: str
) -> tuple[Action, ast.Call, ast.Call]:
    if not all(
        _registered_once(snapshot, key, all_members=True)
        for snapshot in (source.before, source.after)
    ):
        raise _Unavailable("Registration must be explicit and unambiguous.")
    old = _action_call(source.before, key, kind)
    new = _action_call(source.after, key, kind)
    action = source._action(key, old, new, kind)
    if action_ids != [action.id]:
        raise _Unavailable("Expected a single affected registered action.")
    return action, old, new


def _literal_description(call: ast.Call) -> ast.Constant:
    values = [kw.value for kw in call.keywords if kw.arg == "description"]
    if (
        len(values) != 1
        or not isinstance(values[0], ast.Constant)
        or type(values[0].value) is not str
    ):
        raise _Unavailable("Both descriptions must be explicit string literals.")
    return values[0]


def _declarative_registration_uses(source: _SourceRestorations) -> bool:
    """Admit a small declarative subset with no way to inspect registered objects."""
    # Checking only direct reads of an edited object would miss reads through
    # registrations, aliases and reflective access to module globals.
    snapshot = source.after
    factories = {factory.__name__ for factory in (*_FACTORIES, *_EFFECTS)} | {
        "Action",
        "Scenario",
        "Spec",
        "Contract",
        "Field",
        "Lifecycle",
        "Emitted",
        "Reachable",
        "Unreachable",
        "AlwaysHolds",
        "NoDeadEnd",
        "DeadActions",
        "Invariant",
        "Initial",
    }
    registrations = {
        "analint.Action",
        "analint.models.action.Action",
        "analint.Scenario",
        "analint.Spec",
        "analint.Contract",
    }
    bases = {"analint.Entity", "analint.Event", "enum.Enum", "enum.StrEnum"}
    membership = {
        "actions": "Action",
        "scenarios": "Scenario",
        "imports": "Contract",
    }
    for file, tree in snapshot.module_nodes.items():
        imports = snapshot.external_imports[file]

        def origin(node: ast.expr, imports: dict[str, str] = imports) -> str:
            spelling = _dotted_name(node)
            name, dot, suffix = spelling.partition(".")
            return imports[name] + dot + suffix if name in imports else name if not dot else ""

        classes = {
            stmt.name
            for stmt in tree.body
            if isinstance(stmt, ast.ClassDef)
            and len(stmt.bases) == 1
            and origin(stmt.bases[0]) in bases
            and not stmt.decorator_list
            and not stmt.keywords
        }
        calls = {f"analint.{name}" for name in factories} | classes | registrations
        scalar_types = {"bool", "int", "float", "str"}
        if scalar_types & source.writes[1][file].keys():
            return False
        annotations = scalar_types | classes | registrations
        protected = {}
        allowed = set()
        for stmt in tree.body:
            value = _direct_value(stmt)
            if not isinstance(value, ast.Call):
                continue
            constructor = origin(value.func)
            kind = constructor.rpartition(".")[2]
            if constructor not in registrations:
                continue
            if _opaque_action_arguments(value):
                return False
            if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                return False
            target = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
            assert isinstance(target, ast.Name)
            protected[target.id] = kind
            for kw in value.keywords:
                if kind == "Scenario" and kw.arg == "action" and isinstance(kw.value, ast.Name):
                    allowed.add((kw.value, "Action"))
                if (
                    kind in ("Spec", "Contract")
                    and kw.arg in membership
                    and isinstance(kw.value, (ast.List, ast.Tuple))
                ):
                    allowed.update((item, membership[kw.arg]) for item in kw.value.elts)

        if any(count != 1 for count in source.writes[1][file].values()):
            return False
        for node in ast.walk(tree):
            match node:
                case ast.ImportFrom(module=str() as module, level=0, names=aliases) if module in (
                    "analint",
                    "analint.models.action",
                    "enum",
                    "__future__",
                ) and all(a.name != "*" for a in aliases):
                    pass
                case ast.Import(names=aliases) if all(
                    a.name in ("analint", "enum") for a in aliases
                ):
                    pass
                case ast.ClassDef(name=name) if name in classes:
                    if not all(
                        isinstance(s, (ast.Assign, ast.AnnAssign, ast.Pass)) for s in node.body
                    ):
                        return False
                    if any(
                        isinstance(n, ast.Name)
                        and isinstance(n.ctx, ast.Store)
                        and n.id in (annotations | imports.keys())
                        for n in ast.walk(node)
                    ):
                        return False
                case ast.Assign(targets=[ast.Name()]):
                    pass
                case ast.AnnAssign(target=ast.Name(), annotation=annotation) if (
                    origin(annotation) in annotations
                ):
                    pass
                case ast.Call(func=func) if origin(func) in calls:
                    pass
                case ast.Name(id=name):
                    if name.startswith("__") or (
                        isinstance(node.ctx, ast.Load)
                        and name in protected
                        and (node, protected[name]) not in allowed
                    ):
                        return False
                case ast.Attribute(value=ast.Name(id=owner), attr=attr) if not attr.startswith(
                    "_"
                ) and (
                    owner in classes or imports.get(owner) in {"analint", "enum", "analint.Expect"}
                ):
                    pass
                case ast.Expr(value=ast.Constant()):
                    pass
                case (
                    ast.Module()
                    | ast.Constant()
                    | ast.List()
                    | ast.Tuple()
                    | ast.Dict()
                    | ast.Set()
                    | ast.Compare()
                    | ast.BinOp()
                    | ast.UnaryOp()
                    | ast.IfExp()
                    | ast.cmpop()
                    | ast.operator()
                    | ast.unaryop()
                    | ast.expr_context()
                    | ast.keyword()
                    | ast.alias()
                    | ast.Pass()
                ):
                    pass
                case _:
                    return False
    return True


def exact_description_edit(
    source: _SourceRestorations, review: dict, action_ids: list[str]
) -> dict | None:
    """Prove an isolated literal description change with declarative uses only."""
    before, after = source.before, source.after
    if (
        review["open_reasons"].keys() != {"changed", "source_edits"}
        or len(review["changed"]) != 1
        or len(review["source_edits"]) != 1
    ):
        return None
    (key,), (module,) = review["changed"], review["source_edits"]
    if key.rpartition(":")[0] != module:
        return None
    try:
        action, old_call, new_call = _identity_action(source, key, action_ids, "description")
        old, new = _literal_description(old_call), _literal_description(new_call)
    except _Unavailable:
        return None
    if (
        not _same_value(new.value, action.description)
        or not _identical_substitution(before, after, module, new, old)
        or not _declarative_registration_uses(source)
    ):
        return None
    return {
        "action_id": action.id,
        "component": "description",
        "source": {"id": key, "line": after.definitions[key].line},
        "before": _evidence(old),
        "after": _evidence(new),
    }


def _single_use(
    source: _SourceRestorations,
    module: str,
    assignment: ast.Assign | ast.AnnAssign,
    *,
    allow_literals: bool = False,
    existing: bool = False,
) -> ast.Name | None:
    target = assignment.targets[0] if isinstance(assignment, ast.Assign) else assignment.target
    assert isinstance(target, ast.Name)
    name = target.id
    if (
        name.startswith("__")
        or name in vars(builtins)
        or source.writes[0][module][name] != int(existing)
        or source.writes[1][module][name] != 1
    ):
        return None
    uses = []
    for tree in source.after.module_nodes.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.alias) and node.name == "*":
                return None
            if (
                node is target
                or isinstance(node, ast.keyword)
                or (allow_literals and isinstance(node, ast.Constant))
            ):
                continue
            # Include import aliases, attribute reads, nested bindings and literal
            # references to the name (e.g. globals()["name"]).
            if any(
                value == name if isinstance(value, str) else name in value
                for _, value in ast.iter_fields(node)
                if isinstance(value, (str, list))
            ):
                if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
                    return None
                uses.append(node)
    return uses[0] if len(uses) == 1 else None


def _namespace_independent(source: _SourceRestorations) -> bool:
    """Admit a closed subset without dynamic namespace access in any compared file."""
    # Exact substitution establishes the same syntax in the base, apart from
    # the fresh binding. Only admit capabilities from inspected local sources
    # or the declarative API, and never arbitrary attribute/call expressions.
    snapshot = source.after
    external = {f"analint.{name}" for name in analint.__all__ if not name.startswith("_")}
    external.update({"analint.models.action.Action", "enum.Enum", "enum.StrEnum"})
    bases = {"analint.Entity", "analint.Event", "enum.Enum", "enum.StrEnum"}
    scalars = {"bool", "int", "float", "str"}
    modules = {"analint", "enum", *snapshot.module_nodes}
    local = snapshot.definitions
    imports_allowed = external | modules | local.keys() | {"__future__.annotations"}
    calls = (
        external
        | scalars
        | {
            key
            for key, decl in local.items()
            if isinstance(decl.node, (ast.ClassDef, ast.FunctionDef))
        }
    )
    fields = {
        key: {name for stmt in decl.node.body for name in _declared_names(stmt)}
        for key, decl in local.items()
        if isinstance(decl.node, ast.ClassDef)
    }
    fields["analint.Expect"] = {"PASS", "FAIL"}
    imports_by_file = {key.rpartition(":")[0]: decl.imports for key, decl in local.items()}
    for file, tree in snapshot.module_nodes.items():
        imports = snapshot.external_imports[file] | imports_by_file.get(file, {})
        counts = source.writes[1][file]
        names = set(counts) | scalars
        # A read before a local definition could otherwise fall through to a builtin.
        if any(count != 1 for count in counts.values()) or counts.keys() & vars(builtins).keys():
            return False

        def origin(node: ast.expr, file: str = file, imports: dict[str, str] = imports) -> str:
            name, dot, member = _dotted_name(node).partition(".")
            target = imports.get(name, name if name in scalars else f"{file}:{name}")
            if not dot:
                return target
            if target in modules:
                return (
                    f"{target}:{member}"
                    if target in snapshot.module_nodes
                    else f"{target}.{member}"
                )
            return ""

        for stmt in tree.body:
            locals_ = set()
            match stmt:
                case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
                    if any(
                        a.name.startswith("__")
                        or (a.asname or a.name).startswith("__")
                        or imports.get(a.asname or a.name) not in imports_allowed
                        for a in aliases
                    ):
                        return False
                    continue
                case ast.ClassDef(name=name, bases=[base]) if (
                    origin(base) in bases
                    and not stmt.decorator_list
                    and not stmt.keywords
                    and not stmt.type_params
                    and not name.startswith("__")
                ):
                    locals_ = fields[f"{file}:{name}"]
                    if not all(
                        isinstance(s, (ast.Assign, ast.AnnAssign, ast.Pass)) for s in stmt.body
                    ):
                        return False
                    if any(n.startswith("_") for n in locals_):
                        return False
                case ast.FunctionDef(name=name, body=[ast.Return()]) if (
                    not stmt.decorator_list and not stmt.type_params and not name.startswith("__")
                ):
                    locals_ = {n.arg for n in ast.walk(stmt.args) if isinstance(n, ast.arg)}
                    # Defaults and annotations are evaluated outside the helper's parameters.
                    if any(
                        isinstance(n, ast.Name) and n.id not in names
                        for expr in (stmt.args, stmt.returns)
                        if expr is not None
                        for n in ast.walk(expr)
                    ):
                        return False
                case ast.Assign() | ast.AnnAssign() | ast.Expr(value=ast.Constant()) | ast.Pass():
                    pass
                case _:
                    return False
            if locals_ & names or any(n.startswith("__") for n in locals_):
                return False
            visible = names | locals_ if isinstance(stmt, ast.FunctionDef) else names
            for node in ast.walk(stmt):
                match node:
                    case ast.Name(id=name, ctx=ctx) if not name.startswith("__") and (
                        name in visible or (isinstance(ctx, ast.Store) and name in locals_)
                    ):
                        pass
                    case ast.Attribute(value=value, attr=attr) if not attr.startswith("_") and (
                        origin(node) in external | local.keys()
                        or attr in fields.get(origin(value), ())
                    ):
                        pass
                    case ast.Call(func=func) if origin(func) in calls:
                        pass
                    case (
                        ast.Assign(targets=[ast.Name()])
                        | ast.AnnAssign(target=ast.Name(), annotation=ast.Name() | ast.Attribute())
                    ):
                        pass
                    case (
                        ast.ClassDef()
                        | ast.FunctionDef()
                        | ast.Return()
                        | ast.arguments()
                        | ast.arg()
                        | ast.Expr()
                        | ast.Pass()
                        | ast.Constant()
                        | ast.List()
                        | ast.Tuple()
                        | ast.Dict()
                        | ast.Set()
                        | ast.Compare()
                        | ast.BinOp()
                        | ast.UnaryOp()
                        | ast.IfExp()
                        | ast.BoolOp()
                        | ast.JoinedStr()
                        | ast.FormattedValue()
                        | ast.operator()
                        | ast.cmpop()
                        | ast.unaryop()
                        | ast.boolop()
                        | ast.expr_context()
                        | ast.keyword()
                    ):
                        pass
                    case _:
                        return False
    return True


def _explicit_members(call: ast.Call, field: str) -> list[ast.Name]:
    value = next((kw.value for kw in call.keywords if kw.arg == field), None)
    if value is None:
        return []
    if not isinstance(value, (ast.List, ast.Tuple)) or not all(
        isinstance(item, ast.Name) for item in value.elts
    ):
        raise _Unavailable(f"Expected explicit named {field} registrations.")
    return cast(list[ast.Name], value.elts)


def _loaded_declaration(source: _SourceRestorations, key: str, kind: type) -> tuple[ast.Call, Any]:
    file, _, name = key.rpartition(":")
    node = source.after.definitions[key].node
    call = _direct_value(node)
    loaded = source.modules.get(file, {}).get(name)
    if (
        not isinstance(call, ast.Call)
        or _opaque_action_arguments(call)
        or source._constructor_binding(source.after, file, call.func, kind.__name__)
        != f"analint.{kind.__name__}"
        or source._read(file, call.func) is not kind
        or type(loaded) is not kind
    ):
        raise _Unavailable(f"Expected a direct loaded {kind.__name__} declaration.")
    return call, loaded


def _scenario_members(
    source: _SourceRestorations, module: str, call: ast.Call
) -> tuple[list[Scenario], dict[str, list[Any]]]:
    """Verify explicit membership and recover the domain before reference closure."""
    spec = source.spec
    domains = ("entities", "events", "scopes", "lifecycles")
    fields = (*domains, "actions", "scenarios", "flows", "invariants", "queries")

    def values(owner: ast.Call, field: str) -> list[Any]:
        loaded = [source._read(module, node) for node in _explicit_members(owner, field)]
        if any(item is _MISSING for item in loaded) or len({id(item) for item in loaded}) != len(
            loaded
        ):
            raise _Unavailable("Registration is ambiguous.")
        return loaded

    imported = values(call, "imports")
    if list(map(id, imported)) != list(map(id, spec.imports)):
        raise _Unavailable("Contract registration does not match the loaded model.")
    composed: dict[str, list[Any]] = {field: [] for field in fields}
    for node in _explicit_members(call, "imports"):
        contract_call, contract = _loaded_declaration(
            source, f"{module}:{node.id}", analint.Contract
        )
        for field in fields:
            explicit = values(contract_call, field)
            actual = getattr(contract, field)
            # Contracts derive inline lifecycles when none are listed.
            if (field != "lifecycles" or explicit) and list(map(id, explicit)) != list(
                map(id, actual)
            ):
                raise _Unavailable("Contract members do not match the loaded model.")
            composed[field].extend(actual)
    for field in fields:
        composed[field].extend(values(call, field))
        members = list(map(id, composed[field]))
        if len(set(members)) != len(members) or (
            field not in domains and members != list(map(id, getattr(spec, field)))
        ):
            raise _Unavailable("Registration is ambiguous or differs from the loaded model.")
    return composed["scenarios"], {field: composed[field] for field in domains}


def _scenario_addition_proof(
    source: _SourceRestorations,
    review: dict,
    substitution: tuple[str, ast.expr, ast.expr] | None = None,
) -> tuple[list[str], Action | None] | None:
    """Remove fresh declarations and registrations, optionally restoring one verified operand."""
    before, after = source.before, source.after
    if len(review["source_edits"]) != 1 or (not review["added"] and substitution is None):
        return None
    (module,) = review["source_edits"]
    changed = set(review["changed"])
    copies: dict = {}
    if substitution is not None:
        key, current, previous = substitution
        if key not in changed or key.rpartition(":")[0] != module:
            return None
        changed.remove(key)
        copies[id(current)] = previous
    if any(k.rpartition(":")[0] != module for k in (*review["added"], *changed)):
        return None
    if not _declarative_registration_uses(source) or not _namespace_independent(source):
        return None
    for snapshot in (before, after):
        registrations = _composed_membership(snapshot, {**_MEMBERSHIP_KINDS, "actions": {"Action"}})
        if registrations is None or any(reg.opaque for reg in registrations.values()):
            return None
    roots = [
        key
        for key in after.definitions
        if (call := _named_call(after, key)) is not None and call.kind == "Spec"
    ]
    if len(roots) != 1:
        return None
    (key,) = roots
    if key not in before.definitions or changed != ({key} if review["added"] else set()):
        return None
    root_module = key.rpartition(":")[0]
    restored = deepcopy(after.module_nodes[module], copies)
    try:
        call, loaded = _loaded_declaration(source, key, Spec)
        old = _direct_value(before.definitions[key].node)
        if loaded is not source.spec or not isinstance(old, ast.Call):
            return None
        scenarios, domains = _scenario_members(source, root_module, call)
        if not review["added"]:
            return ([], None) if ast.dump(restored) == before.module_syntax[module] else None
        if root_module != module:
            return None
        definitions = list(review["added"])
        action_keys = [
            definition
            for definition in definitions
            if (decl := _named_call(after, definition)) is not None and decl.kind == "Action"
        ]
        new_action = None
        assignments, uses, added = [], [], []
        if action_keys:
            if substitution is not None or len(action_keys) != 1:
                return None
            (action_key,) = action_keys
            definitions.remove(action_key)
            action_call, new_action = _loaded_declaration(source, action_key, Action)
            name = action_key.rpartition(":")[2]
            if (
                source.writes[0][module][name]
                or source.writes[1][module][name] != 1
                or not any(new_action is item for item in source.spec.actions)
                or not (new_action.pre or new_action.effect)
                or new_action._bindings is not None
                or any(
                    kw.arg not in ("id", "name", "description", "tags", "pre", "effect")
                    or (kw.arg in ("pre", "effect") and not isinstance(kw.value, ast.List))
                    for kw in action_call.keywords
                )
            ):
                return None
            action_uses = [node for node in _explicit_members(call, "actions") if node.id == name]
            if len(action_uses) != 1 or source._read(module, action_uses[0]) is not new_action:
                return None
            assignments.append(after.definitions[action_key].node)
            uses.append(("actions", action_uses[0]))
        if not definitions:
            return None
        registrations = _explicit_members(call, "scenarios")
        for definition in definitions:
            assignment = after.definitions[definition].node
            if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
                return None
            scenario_call, scenario = _loaded_declaration(source, definition, Scenario)
            use = _single_use(source, module, assignment, allow_literals=True)
            if (
                use is None
                or use not in registrations
                or not any(scenario is item for item in scenarios)
            ):
                return None
            action_ref = next(
                (kw.value for kw in scenario_call.keywords if kw.arg == "action"), None
            )
            if not isinstance(action_ref, ast.Name):
                return None
            action_key = _registration_target(after, definition, action_ref)
            if new_action is not None and scenario.action is new_action:
                if action_ref.id != name:
                    return None
                action = new_action
                action_uses.append(action_ref)
            else:
                if action_key is None or action_key not in before.definitions:
                    return None
                action = source._action(
                    action_key,
                    _action_call(before, action_key, "scenario"),
                    _action_call(after, action_key, "scenario"),
                    "scenario",
                )
            if scenario.action is not action or source._read(module, action_ref) is not action:
                return None
            assignments.append(assignment)
            uses.append(("scenarios", use))
            added.append(scenario)
        if new_action is not None and (
            len(action_uses) < 2
            or set(action_uses)
            != {
                node
                for node in ast.walk(after.module_nodes[module])
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == name
            }
        ):
            return None
    except _Unavailable:
        return None

    for assignment in assignments:
        restored.body.remove(copies[id(assignment)])
    for field in ("actions", "scenarios"):
        removals = [use for member, use in uses if member == field]
        if not removals:
            continue
        keyword = next(kw for kw in call.keywords if kw.arg == field)
        if not isinstance(keyword.value, ast.List):
            return None
        for use in removals:
            copies[id(keyword.value)].elts.remove(copies[id(use)])
        if not any(kw.arg == field for kw in old.keywords) and not copies[id(keyword.value)].elts:
            copies[id(call)].keywords.remove(copies[id(keyword)])
    if ast.dump(restored) != before.module_syntax[module]:
        return None

    # Reclose the unchanged model using its original explicit domain lists.
    # Copying the already closed domain would conceal a fixture-only entity or event.
    retained = [item for item in scenarios if all(item is not new for new in added)]
    previous = source.spec.model_copy(update={**domains, "scenarios": retained})
    if new_action is not None:
        previous.actions = [action for action in previous.actions if action is not new_action]
        previous._declared_actions = [
            action for action in previous._declared_actions if action is not new_action
        ]
    previous.close_references()
    if any(
        list(map(id, getattr(previous, field))) != list(map(id, getattr(source.spec, field)))
        for field in domains
    ):
        return None
    return [item.id for item in added], new_action


def exact_scenario_additions(source: _SourceRestorations, review: dict) -> dict | None:
    proof = _scenario_addition_proof(source, review)
    if proof is None:
        return None
    scenario_ids, action = proof
    if action is not None:
        return {
            "component": "action",
            "action_id": action.id,
            "occurrences": [(action.id, *occurrence) for occurrence in _trial_occurrences(action)],
            "scenario_ids": scenario_ids,
        }
    return {"component": "scenarios", "scenario_ids": scenario_ids}


def exact_integer_effect_edit(
    source: _SourceRestorations, review: dict, action_ids: list[str], plans: dict[int, Trial]
) -> dict | None:
    """Use the verified restoration to identify the sole edited integer operand."""
    rows = review["effect_restorations"]["rows"]
    if len(rows) != 1 or not (trial := plans.get(0)) or trial.path:
        return None
    (row,) = rows
    key = row["source"]["id"]
    module = key.rpartition(":")[0]
    index = row["target_index"]
    if row["after"] is None or index != trial.index:
        return None
    try:
        action, old_call, new_call = _identity_action(source, key, action_ids, "effect")
        if action is not trial.action:
            return None
        old = _effect_list(source.before, key, old_call)[index]
        new = _effect_list(source.after, key, new_call)[index]
        old_factory, _, previous = source._effect_parts(source.before, key, old)
        new_factory, _, current = source._effect_parts(source.after, key, new)
        if old_factory is not new_factory:
            return None
        if definition := row.get("definition_key"):
            if definition.rpartition(":")[0] != module:
                return None
            assignment = source.after.definitions[definition].node
            if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
                return None
            if (
                not isinstance(current, ast.Name)
                or _single_use(source, module, assignment, existing=True) is not current
            ):
                return None
            previous = _direct_value(source.before.definitions[definition].node)
            current = _direct_value(assignment)
            key = definition
        if previous is None or current is None:
            return None
        if type(_literal(previous)) is not int or type(_literal(current)) is not int:
            return None
        if _literal(previous) == _literal(current):
            return None
    except _Unavailable:
        return None
    proof = _scenario_addition_proof(source, review, (key, current, previous))
    if proof is None:
        return None
    scenario_ids, _ = proof
    return {
        "component": "effect",
        "action_id": action.id,
        "index": index,
        "scenario_ids": scenario_ids,
    }


def exact_name_extraction(
    source: _SourceRestorations, review: dict, action_ids: list[str]
) -> dict | None:
    """Prove one fresh assignment and direct guard or integer operand substitution."""
    before, after = source.before, source.after
    if len(review["source_edits"]) != 1 or len(review["added"]) != 1 or len(review["changed"]) != 1:
        return None
    (module,), (definition,), (key,) = review["source_edits"], review["added"], review["changed"]
    if any(k.rpartition(":")[0] != module for k in (definition, key)):
        return None
    assignment = after.definitions[definition].node
    if (
        not isinstance(assignment, ast.Assign)
        or len(assignment.targets) != 1
        or not isinstance(assignment.targets[0], ast.Name)
    ):
        return None
    body = after.module_nodes[module].body
    position = body.index(assignment) + 1
    if position == len(body) or body[position] is not after.definitions[key].node:
        return None
    use = _single_use(source, module, assignment)
    if (
        use is None
        or not _identical_substitution(
            before, after, module, use, assignment.value, assignment=assignment
        )
        or not _namespace_independent(source)
    ):
        return None
    try:
        action, old_call, new_call = _identity_action(source, key, action_ids, "extraction")
        keyword = next(
            (kw for kw in new_call.keywords if any(child is use for child in ast.walk(kw.value))),
            None,
        )
        if keyword is None or keyword.arg not in ("pre", "effect"):
            return None
        part = keyword.arg
        if part == "pre" and not isinstance(keyword.value, ast.List):
            return None
        old_arg = next(kw.value for kw in old_call.keywords if kw.arg == part)
        old = _action_items(before, key, old_arg, part)
        new = _action_items(after, key, keyword.value, part)
        actual = getattr(action, part)
        if (
            old is None
            or new is None
            or type(actual) is not list
            or len(old) != len(new)
            or len(new) != len(actual)
        ):
            return None
        index = next(
            i for i, node in enumerate(new) if any(child is use for child in ast.walk(node))
        )
        node, loaded = new[index], source._read(module, use)
        if part == "pre":
            if node is not use:
                return None
            _, expected = source.simple(key, old[index], named=False)
            matches = _same_value(expected, _normalize(loaded))
        else:
            factory, field, operand = source._effect_parts(after, key, node)
            if operand is not use or type(_literal(assignment.value)) is not int:
                return None
            expected = source._simple_effect(before, key, old[index])
            _, desc = source._field(key, field, "effect")
            matches = _same_value(_literal(assignment.value), loaded) and _same_value(
                expected, factory(desc, loaded), effect=True
            )
        if not matches or not _same_value(expected, actual[index], effect=part == "effect"):
            return None
    except _Unavailable:
        return None
    definition_evidence = _evidence(assignment)
    assert definition_evidence is not None
    return {
        "action_id": action.id,
        "component": part,
        "index": index,
        "source": {"id": key, "line": after.definitions[key].line},
        "definition": {"id": definition, **definition_evidence},
        "before": _evidence(old[index], index),
        "after": _evidence(node, index),
    }


def equivalent_guard_rewrite(
    before: _Snapshot,
    after: _Snapshot,
    review: dict,
    action_ids: list[str],
    plans: dict[int, Trial],
) -> dict | None:
    """Prove that the only source edit replaces a guard with the identical predicate."""
    changes = review["changed_action_rules"]
    restorations = review["guard_restorations"]["rows"]
    if (
        review["open_reasons"].keys() != GUARD_REWRITE_REASONS
        or len(changes) != 1
        or len(restorations) != 1
        or not (trial := plans.get(0))
    ):
        return None
    change, row = changes[0], restorations[0]
    key, index, action_id = change["key"], trial.index, trial.action.id
    module = key.rpartition(":")[0]
    if (
        change["component"] != "pre"
        or change["classification"] != "review"
        or review["changed"] != [key]
        or review["source_edits"] != [module]
        or action_ids != [action_id]
        or change["id"] != action_id
        or row["source"]["id"] != key
        or "definition_key" in row
        or trial.path
        or row["target_index"] != index
        or not _same_value(trial.variant.pre[index], trial.action.pre[index])
    ):
        return None
    if not all(_registered_once(snapshot, key) for snapshot in (before, after)):
        return None

    old = _guard_list(_action_call(before, key, "guard"))
    new = _guard_list(_action_call(after, key, "guard"))
    if (
        row["before"] != _evidence(old[index], index)
        or row["after"] != _evidence(new[index], index)
        or not all(_literal_guard(node) for node in (old[index], new[index]))
    ):
        return None
    # source_edits already compared every other module, including added/removed ones.
    if not _identical_substitution(before, after, module, new[index], old[index]):
        return None
    return {"action_id": action_id, "component": "pre", "index": index, "source": row["source"]}


def _prepare_trials(
    source: _SourceRestorations, edits: list[dict], part: str
) -> tuple[dict, dict[int, Trial]]:
    rows, plans, actions = [], {}, {}
    for change in edits:
        key = change["key"]
        row: dict = {
            "action_id": change["id"],
            "source": {"id": key, "line": source.after.definitions[key].line},
            "classification": change["classification"],
            "before": change["before"],
            "after": change["after"],
        }
        if "definition_key" in change:
            row["definition_key"] = change["definition_key"]
        index = (row["before"] or {}).get("index")
        if part == "effect" and index is not None and "definition_key" not in row:
            # Impact pairs unmatched occurrences by order. Show only target-based pairs here.
            row["after"] = None
        try:
            if key not in actions:
                try:
                    actions[key] = source.guards(key) if part == "pre" else source.effects(key)
                except _Unavailable as exc:
                    actions[key] = str(exc)
            prepared = actions[key]
            if isinstance(prepared, str):
                raise _Unavailable(prepared)
            action = prepared[0]
            row["action_id"] = action.id
            if index is None:
                raise _Unavailable("No unambiguous removed or replaced occurrence.")
            if part == "pre":
                restorations = list(_restore_guards(source, key, prepared, row, index))
            else:
                position, variant = _restore_effect(source, key, prepared, row, index)
                restorations = [(row, position, variant)]
        except _Unavailable as exc:
            row.update(status="unavailable", reason=str(exc))
            rows.append(row)
            continue
        for evidence, position, variant in restorations:
            if variant is not None:
                before = evidence["before"]
                plans[len(rows)] = Trial(
                    action, variant, part, index, before["expression"], before.get("path", "")
                )
                evidence.update(
                    target_index=position,
                    status="unresolved",
                    example_status="pending",
                    property_status="pending",
                    reason="Example trials have not completed.",
                )
            rows.append(evidence)
    report = {"rows": rows}
    finish_restorations(report)
    return report, plans


@dataclass
class _GuardChange:
    old: ast.expr
    new: ast.expr | None
    path: str
    target_path: str
    restored: Predicate | None = None
    reason: str | None = None


def _guard_pairs(
    old: list[ast.expr], new: list[ast.expr], *, variadic: bool
) -> list[tuple[int, int, bool]]:
    """Pair children in each retained gap, using insertion indices for deletions."""
    retained, _, _ = _alignment(old, new)
    if not variadic:
        if len(old) != len(new) or any(i != j for i, j in retained.items()):
            raise _Unavailable("Fixed guard operands were reordered or changed arity.")
        return [(i, i, False) for i in range(len(old))]
    pairs = []
    unmatched_old = len(retained) != len(old)
    gaps = pairwise([(-1, -1), *retained.items(), (len(old), len(new))])
    for (prev_old, prev_new), (next_old, next_new) in gaps:
        old_count, new_count = next_old - prev_old - 1, next_new - prev_new - 1
        if new_count and old_count != new_count and unmatched_old:
            raise _Unavailable("Cannot align edited guard operands within retained neighbours.")
        for offset in range(old_count):
            pairs.append(
                (prev_old + 1 + offset, prev_new + 1 + (offset if new_count else 0), not new_count)
            )
        if next_old < len(old):
            pairs.append((next_old, next_new, False))
    return pairs


def _guard_changes(
    source: _SourceRestorations,
    key: str,
    old: ast.expr,
    new: ast.expr | None,
    actual: Predicate | None,
    path: str = "",
    target_path: str = "",
    *,
    named: bool = True,
) -> Iterator[_GuardChange]:
    same = _syntax(old) == _syntax(new)
    compound = isinstance(new, ast.Call) and type(actual) in _LOGICAL.values()
    try:
        if compound:
            assert isinstance(new, ast.Call)
            previous = source.logical_binding(source.before, key, old)
            current = source.logical_binding(source.after, key, new)
            if previous != current:
                raise _Unavailable("Compound guard operator or factory binding changed.")
            assert isinstance(old, ast.Call)
            match actual:
                case _And(exprs=children) | _Or(exprs=children):
                    labels = [f"exprs.{i}" for i in range(max(len(old.args), len(new.args)))]
                    variadic = True
                case _Not(expr=child):
                    children, labels, variadic = [child], ["expr"], False
                case _Implies(left=left, right=right):
                    children, labels, variadic = [left, right], ["left", "right"], False
                case _:
                    raise AssertionError("Expected a verified logical predicate.")
            pairs = _guard_pairs(old.args, new.args, variadic=variadic)
            for i, j, deleted in pairs:
                yield from _guard_changes(
                    source,
                    key,
                    old.args[i],
                    None if deleted else new.args[j],
                    None if deleted else children[j],
                    f"{path}.{labels[i]}" if path else labels[i],
                    f"{target_path}.{labels[j]}" if target_path else labels[j],
                )
        elif same:
            source.retained_leaf(key, old)
        else:
            desc, restored = source.simple(key, old, named=named)
            if new is not None:
                current_desc, expected = source.simple(key, new, named=named)
                if current_desc is not desc or not _same_value(expected, actual):
                    raise _Unavailable("Replacement must match the loaded guard on the same field.")
            yield _GuardChange(old, new, path, target_path, restored)
    except _Unavailable as exc:
        yield _GuardChange(old, new, path, target_path, reason=str(exc))


def _splice_guard(
    actual: Predicate, path: list[str], restored: Predicate, *, insert: bool
) -> Predicate:
    field, *remaining = path
    if field == "exprs":
        assert isinstance(actual, (_And, _Or))
        index, *remaining = remaining
        i = int(index)
        children = list(actual.exprs)
        if remaining:
            children[i] = _splice_guard(children[i], remaining, restored, insert=insert)
        elif insert:
            children.insert(i, restored)
        else:
            children[i] = restored
        return replace(actual, exprs=children)
    assert isinstance(actual, (_Not, _Implies))
    child = (
        _splice_guard(getattr(actual, field), remaining, restored, insert=insert)
        if remaining
        else restored
    )
    return replace(actual, **{field: child})


def _restore_guards(
    source: _SourceRestorations,
    key: str,
    prepared: tuple[Action, list[ast.expr], list[ast.expr], _Alignment],
    row: dict,
    index: int,
) -> Iterator[tuple[dict, int, Action | None]]:
    action, old, new, (retained, old_anchors, new_anchors) = prepared
    target = (row["after"] or {}).get("index")
    named_edit = "definition_key" in row
    if named_edit:
        if target is None or retained.get(index) != target:
            raise _Unavailable("No unambiguous retained guard occurrence.")
        position = target
        key, previous, current = source.named_guard(key, action, old[index], new[target], target)
    else:
        if (row["after"] is not None and target is None) or index in retained:
            raise _Unavailable("No unambiguous removed or replaced occurrence.")
        position = _position(index, target, old_anchors, new_anchors, len(old), len(new))
        previous, current = old[index], new[target] if target is not None else None
    actual = action.pre[position] if target is not None else None
    for edit in _guard_changes(source, key, previous, current, actual, named=not named_edit):
        evidence = dict(row)
        if edit.path:
            before, after = _evidence(edit.old, index), _evidence(edit.new, target)
            assert before is not None
            before["path"] = edit.path
            if after is not None:
                after["path"] = edit.target_path
            evidence.update(
                before=before, after=after, classification="removed" if after is None else "review"
            )
        if edit.restored is None:
            yield dict(evidence, status="unavailable", reason=edit.reason), position, None
            continue
        pre = list(action.pre)
        if edit.path:
            assert actual is not None
            evidence["target_path"] = edit.target_path
            pre[position] = _splice_guard(
                actual, edit.target_path.split("."), edit.restored, insert=edit.new is None
            )
        elif target is None:
            pre.insert(position, edit.restored)
        else:
            pre[position] = edit.restored
        yield evidence, position, action.model_copy(update={"pre": pre})


def _restore_effect(
    source: _SourceRestorations,
    key: str,
    prepared: tuple[Action, list[ast.expr], list[ast.expr], list[int | None], list[int]],
    row: dict,
    index: int,
) -> tuple[int, Action]:
    action, old, new, previous_targets, current_targets = prepared
    target = previous_targets[index]
    if target is not None and (
        previous_targets.count(target) != 1 or current_targets.count(target) > 1
    ):
        raise _Unavailable("Multiple writes make effect target correspondence ambiguous.")
    position = (
        current_targets.index(target) if target is not None and target in current_targets else None
    )
    previous_value = current_value = None
    if "definition_key" in row:
        if (
            position is None
            or position != row["after"]["index"]
            or _syntax(old[index]) != _syntax(new[position])
        ):
            raise _Unavailable("No unambiguous retained effect on the same field.")
        previous_factory, _, previous_use = source._effect_parts(source.before, key, old[index])
        current_factory, _, current_use = source._effect_parts(source.after, key, new[position])
        if previous_factory is not current_factory:
            raise _Unavailable("Named effect constructor binding changed.")
        _, previous_value, current_value, loaded = source.named_binding(
            key, previous_use, current_use, "effect"
        )
        if any(type(_literal(value)) is not int for value in (previous_value, current_value)):
            raise _Unavailable("Named effect definitions must be direct integer literals.")
        if not _same_value(_literal(current_value), loaded):
            raise _Unavailable("Named effect does not match its loaded integer value.")
    elif position is not None:
        row.update(classification="review", after=_evidence(new[position], position))
    restored = source._simple_effect(source.before, key, old[index], definition=previous_value)
    effects = list(action.effect)
    if position is not None:
        expected = source._simple_effect(source.after, key, new[position], definition=current_value)
        if not _same_value(expected, effects[position], effect=True):
            raise _Unavailable("Replacement must match the loaded effect on the same field.")
        effects[position] = restored
    else:
        retained = set(
            _retained_occurrences(
                [ast.dump(node) for node in old], [ast.dump(node) for node in new]
            ).values()
        )
        if any(
            t not in previous_targets and i not in retained for i, t in enumerate(current_targets)
        ):
            raise _Unavailable(
                "A removed target and newly written targets make the edit ambiguous."
            )
        row.update(classification="removed", after=None)
        position = len(effects)
        effects.append(restored)
    return position, action.model_copy(update={"effect": effects})


def finish_restorations(report: dict) -> None:
    rows = report["rows"]
    report["pending"] = sum(
        row.get("example_status") == "pending" or row.get("property_status") == "pending"
        for row in rows
    )
    report["status"] = (
        "incomplete"
        if any(r["status"] in ("unresolved", "unavailable") for r in rows)
        else "completed"
    )


def _focus(stage: str, backend: str, trial: Trial) -> None:
    if (timer := current_budget.get()) is not None:
        timer.stage = stage
        timer.backend = backend
        timer.focus(f"action:{trial.id}")
        timer.poll()


def replay_restoration_examples(
    spec: Spec, result: ValidationResult, part: str, plans: dict[int, Trial], *, valid: bool
) -> None:
    review = result.change_review
    assert review is not None
    section = RESTORATION_SECTIONS[part]
    rows = review[section]["rows"]
    reason = example_skip_reason(spec, result, valid=valid)
    skip = property_skip(review["property_trials"]["baseline"])
    for index, trial in plans.items():
        row = rows[index]
        if reason:
            rows[index] = {
                **row,
                "example_status": "skipped",
                "property_status": "skipped",
                "reason": reason,
            }
            continue
        _focus(f"{section.removesuffix('s')}_examples", "stock", trial)
        with ModelMemo().activate():
            outcome = example_outcome(spec, relevant_examples(spec, trial.action), trial)
        row = {**row, "example_status": outcome["status"]}
        if outcome["status"] == "detected":
            row.update(outcome, property_status="not_needed", reason=None)
        elif skip:
            code, detail = skip
            row.update(
                status="missed" if code == "no_obligations" else "unresolved",
                property_status=code,
                reason=detail,
            )
        else:
            row["reason"] = "Property trials have not completed."
        rows[index] = row


def replay_restoration_properties(
    spec: Spec,
    result: ValidationResult,
    part: str,
    plans: dict[int, Trial],
    *,
    max_states: int | None,
    sliced: bool,
    fast: bool,
) -> None:
    assert result.change_review is not None
    section = RESTORATION_SECTIONS[part]
    report = result.change_review[section]
    rows = report["rows"]
    for index, trial in plans.items():
        row = rows[index]
        if (
            row["example_status"] not in ("missed", "untested")
            or row["property_status"] != "pending"
        ):
            continue
        _focus(f"{section.removesuffix('s')}_properties", "auto" if fast else "stock", trial)
        outcome = property_outcome(spec, trial, max_states=max_states, sliced=sliced, fast=fast)
        status = outcome["status"]
        rows[index] = {
            **row,
            **outcome,
            "property_status": status,
            "reason": outcome.get("reason"),
            "status": {"detected": "detected", "passed": "missed"}.get(status, "unresolved"),
        }
    finish_restorations(report)
