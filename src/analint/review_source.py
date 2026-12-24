"""Conservative source independence gate for loaded model identity."""

from __future__ import annotations

import ast
import builtins
import importlib.util
import sys
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from types import ModuleType

import analint
from analint.models.entity import Entity, FieldDescriptor, all_fields
from analint.models.event import Event
from analint.models.predicate import Predicate
from analint.models.symbolic import Symbolic
from analint.review_snapshot import DISPLAY

_CALLS = {getattr(analint, name) for name in analint.__all__ if name != "__version__"}
_METADATA = {analint.Field: {"description"}, **DISPLAY}
_BASES = {Entity, Event, Enum, IntEnum, StrEnum}
_EXPRESSIONS = (
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Store,
    ast.keyword,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.Compare,
    ast.cmpop,
    ast.BinOp,
    ast.operator,
    ast.UnaryOp,
    ast.unaryop,
    ast.Subscript,
    ast.Slice,
)


class SourceGate:
    def __init__(self, module: ModuleType, local: dict[str, ModuleType]) -> None:
        self.module = module
        self.local = local
        self.names = vars(module)
        self.bindings: set[str] = set()

    def binding(self, name: str) -> None:
        if name.startswith("__") or name in self.bindings or hasattr(builtins, name):
            raise ValueError(f"shadowed or private binding {name}")
        self.bindings.add(name)

    def lookup(self, name: str) -> object:
        if name in self.bindings:
            return self.names[name]
        if name in {"bool", "int", "float", "str", "bytes", "list", "tuple", "dict", "set"}:
            return getattr(builtins, name)
        raise ValueError(f"unverified name {name}")

    def expression(self, node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            self.lookup(node.id)
            return
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ValueError("indirect call")
            target = self.lookup(node.func.id)
            if not any(target is candidate for candidate in _CALLS) and not (
                isinstance(target, type)
                and target.__module__ in self.local
                and issubclass(target, (Entity, Event))
            ):
                raise ValueError(f"opaque call {node.func.id}")
            retained = []
            for kw in node.keywords:
                if kw.arg is None:
                    raise ValueError("unpacked call")
                if (
                    any(target is cls and kw.arg in fields for cls, fields in _METADATA.items())
                    and isinstance(kw.value, ast.Constant)
                    and type(kw.value.value) is str
                ):
                    continue
                retained.append(kw)
            node.keywords = retained
            for child in [*node.args, *node.keywords]:
                self.expression(child)
            return
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                target = self.lookup(node.value.id)
                if isinstance(target, type) and (
                    (issubclass(target, (Entity, Event)) and node.attr in all_fields(target))
                    or (issubclass(target, Enum) and node.attr in target.__members__)
                ):
                    return
            raise ValueError("unverified attribute read")
        if not isinstance(node, _EXPRESSIONS):
            raise ValueError(f"opaque expression {type(node).__name__}")
        if isinstance(node, (ast.Compare, ast.BinOp, ast.UnaryOp, ast.Subscript)):
            # Python record equality, indexing and arithmetic may observe
            # display metadata or invoke code outside the symbolic DSL.
            for operand in ast.walk(node):
                if isinstance(operand, ast.Call):
                    raise ValueError("call inside an operator")
                if isinstance(operand, ast.Name):
                    target = self.lookup(operand.id)
                    if not (
                        type(target) in (str, int, float, bool, bytes, type(None))
                        or isinstance(target, (Enum, Symbolic, type))
                    ):
                        raise ValueError(f"unverified operator input {operand.id}")
        for child in ast.iter_child_nodes(node):
            self.expression(child)

    def import_from(self, stmt: ast.ImportFrom) -> None:
        source = stmt.module or ""
        if stmt.level:
            source = importlib.util.resolve_name("." * stmt.level + source, self.module.__package__)
        if source == "__future__":
            if [alias.name for alias in stmt.names] != ["annotations"]:
                raise ValueError("unsupported future import")
            self.binding("annotations")
            return
        if source not in {"analint", "enum"} and source not in self.local:
            raise ValueError(f"external import {source}")
        source_module = sys.modules[source]
        for alias in stmt.names:
            if alias.name == "*":
                raise ValueError("wildcard import")
            name = alias.asname or alias.name
            self.binding(name)
            actual = vars(source_module).get(alias.name)
            if self.names.get(name) is not actual:
                raise ValueError(f"unverified import {name}")
            if source == "analint" and not any(actual is value for value in _CALLS):
                raise ValueError(f"unverified Analint import {name}")
            if source == "enum" and not any(actual is value for value in _BASES):
                raise ValueError(f"unverified enum import {name}")

    def class_definition(self, stmt: ast.ClassDef) -> None:
        if (
            stmt.decorator_list
            or stmt.keywords
            or getattr(stmt, "type_params", ())
            or len(stmt.bases) != 1
            or not isinstance(stmt.bases[0], ast.Name)
        ):
            raise ValueError("custom class definition")
        base = self.lookup(stmt.bases[0].id)
        if not any(base is candidate for candidate in _BASES):
            raise ValueError("custom or inherited class")
        fields = set()
        for item in stmt.body:
            if isinstance(item, ast.Pass) or (
                isinstance(item, ast.Expr)
                and isinstance(item.value, ast.Constant)
                and isinstance(item.value.value, str)
            ):
                continue
            if any(
                isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in fields
                for node in ast.walk(item)
            ):
                raise ValueError("class-local field read")
            if (
                base in (Entity, Event)
                and isinstance(item, ast.AnnAssign)
                and isinstance(item.target, ast.Name)
            ):
                name = item.target.id
                self.expression(item.annotation)
                if item.value is not None:
                    self.expression(item.value)
            elif (
                base in (Enum, IntEnum, StrEnum)
                and isinstance(item, ast.Assign)
                and len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name)
                and isinstance(item.value, ast.Constant)
            ):
                name = item.targets[0].id
            else:
                raise ValueError("custom class body")
            if name.startswith("_") or name in fields:
                raise ValueError("shadowed or private class field")
            fields.add(name)
        self.binding(stmt.name)
        actual = self.names[stmt.name]
        if (
            not isinstance(actual, type)
            or actual.__bases__ != (base,)
            or actual.__module__ != self.module.__name__
        ):
            raise ValueError("unverified class")

    def normalize(self, tree: ast.Module, other_names: set[str]) -> str:
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                self.import_from(stmt)
            elif isinstance(stmt, ast.ClassDef):
                self.class_definition(stmt)
            elif (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                self.expression(stmt.value)
                self.binding(stmt.targets[0].id)
            elif isinstance(stmt, ast.Pass) or (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            elif isinstance(stmt, ast.Import):
                raise ValueError(
                    "unverified import " + ", ".join(alias.name for alias in stmt.names)
                )
            else:
                raise ValueError(f"opaque statement {type(stmt).__name__}")
        # Only adjacent fresh single-use names in a direct Action.pre list.
        for definition, use in zip(tuple(tree.body), tree.body[1:], strict=False):
            if not isinstance(definition, ast.Assign):
                continue
            target = definition.targets[0]
            assert isinstance(target, ast.Name)
            name = target.id
            if not isinstance(self.names[name], (Predicate, FieldDescriptor, bool)):
                continue
            if (
                name in other_names
                or sum(isinstance(n, ast.Name) and n.id == name for n in ast.walk(tree)) != 2
            ):
                continue
            if (
                not isinstance(use, ast.Assign)
                or not isinstance(use.value, ast.Call)
                or not isinstance(use.value.func, ast.Name)
                or self.lookup(use.value.func.id) is not analint.Action
            ):
                continue
            for kw in use.value.keywords:
                if kw.arg == "pre" and isinstance(kw.value, ast.List):
                    for i, element in enumerate(kw.value.elts):
                        if isinstance(element, ast.Name) and element.id == name:
                            kw.value.elts[i] = definition.value
                            tree.body.remove(definition)
        return ast.dump(tree, include_attributes=False)


def sources(
    root: Path, modules: list[ModuleType], loaded: dict[Path, bytes]
) -> tuple[dict[str, str], list[str]]:
    local = {module.__name__: module for module in modules}
    trees = {}
    reasons = []
    result = {}
    for module in modules:
        source = Path(module.__file__ or "")
        if (
            source.suffix != ".py"
            or not source.is_relative_to(root)
            or source.resolve() != source
            or source not in loaded
            or getattr(getattr(module, "__spec__", None), "origin", None) != str(source)
        ):
            reasons.append(f"Unverified origin: {module.__name__}")
            continue
        try:
            if source.read_bytes() != loaded[source]:
                reasons.append(f"Source changed during loading: {source.relative_to(root)}")
            trees[module.__name__] = ast.parse(loaded[source])
        except (OSError, SyntaxError, UnicodeError) as exc:
            reasons.append(f"Cannot inspect {source.relative_to(root)}: {exc}")
    for name, tree in trees.items():
        module = local[name]
        path = str(Path(module.__file__ or "").relative_to(root))
        other_names = {
            node.name if isinstance(node, ast.alias) else node.id
            for other, other_tree in trees.items()
            if other != name
            for node in ast.walk(other_tree)
            if isinstance(node, (ast.alias, ast.Name))
        }
        original_syntax = ast.dump(tree, include_attributes=False)
        try:
            if path in result:
                reasons.append(f"Multiple module identities for {path}")
            result[path] = SourceGate(module, local).normalize(tree, other_names)
        except (ValueError, KeyError) as exc:
            reasons.append(f"{path}: {exc}")
            result[path] = original_syntax
    return result, sorted(reasons)
