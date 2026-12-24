"""Typed, structural comparison of prepared models, independent of exploration."""

from __future__ import annotations

import json
import math
import sys
import types
import typing
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from analint.models.action import Action
from analint.models.contract import Contract
from analint.models.entity import _MISSING, Entity, FieldDescriptor, FieldSpec
from analint.models.event import Event
from analint.models.flow import Flow
from analint.models.invariant import Invariant
from analint.models.lifecycle import Lifecycle
from analint.models.param import Param
from analint.models.quantifier import Bound
from analint.models.query import QUERY_TYPES
from analint.models.root import Spec
from analint.models.scenario import Scenario
from analint.models.scope import InstanceRef, Scope

DISPLAY = {
    Action: {"name", "description"},
    Scenario: {"name", "description"},
    Flow: {"name", "description"},
    Spec: {"name", "description"},
    Contract: {"name", "description"},
    Invariant: {"label", "description"},
    Lifecycle: {"description"},
    FieldSpec: {"description"},
    **{cls: {"label"} for cls in QUERY_TYPES},
}


def encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


class Snapshot:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.unknown: list[str] = []
        self.records: dict[str, Any] = {}
        self.identities: dict[str, object] = {}
        self.active: set[int] = set()
        self.named: dict[int, list[str]] = {}
        self.refs: dict[int, list[str]] = {}

    def unsupported(self, path: str, reason: str) -> list[str]:
        self.unknown.append(f"{path}: {reason}")
        return ["unsupported", reason]

    def qualified(self, cls: type) -> str:
        module = cls.__module__
        if module.startswith("_analint_entry_"):
            source = getattr(sys.modules.get(module), "__file__", None)
            if source and Path(source).is_relative_to(self.root):
                module = str(Path(source).relative_to(self.root))
        return f"{module}:{cls.__qualname__}"

    def reference(self, kind: str, key: str, obj: Any) -> list[str]:
        if id(obj) in self.refs:
            return self.refs[id(obj)]
        if type(key) is not str:
            self.unsupported(kind, "non-string declaration identity")
            key = self.qualified(type(key))
        label = f"{kind}:{key}"
        if label in self.identities:
            if kind not in ("Param", "Bound"):
                self.unsupported(label, "distinct objects with the same identity")
            index = 2
            while f"{label}#{index}" in self.identities:
                index += 1
            label = f"{label}#{index}"
        self.identities[label] = obj
        self.refs[id(obj)] = ["ref", label]
        return self.refs[id(obj)]

    def cls(self, cls: type) -> Any:
        name = self.qualified(cls)
        if cls in (bool, int, float, str, bytes, type(None), object, Entity, Event):
            return ["type", name]
        if not issubclass(cls, (Enum, Entity, Event)):
            return self.unsupported(name, "unsupported class")
        ref = self.reference("class", name, cls)
        label = ref[1]
        if label in self.records:
            return ref
        self.records[label] = None
        bases = [self.qualified(base) for base in cls.__bases__]
        custom = {}
        if issubclass(cls, Enum):
            if any(base.__module__ not in ("builtins", "enum") for base in cls.__bases__):
                self.unsupported(label, "custom enum base")
            for attribute, value in vars(cls).items():
                if attribute in cls.__members__:
                    continue
                function = (
                    value.__func__
                    if isinstance(value, (staticmethod, classmethod))
                    else value.fget
                    if isinstance(value, property)
                    else value
                )
                if getattr(
                    function, "__module__", None
                ) == cls.__module__ or not attribute.startswith("_"):
                    self.unsupported(f"{label}.{attribute}", "custom enum member or hook")
                    custom[attribute] = self.value(value, f"{label}.{attribute}")
            fields = [
                [name, self.value(member.value, label)] for name, member in cls.__members__.items()
            ]
        else:
            if cls.__bases__ not in ((Entity,), (Event,)):
                self.unsupported(label, "custom or inherited entity behaviour")
            from analint.validator.structural import _annotation_types

            for base in cls.__bases__:
                if issubclass(base, (Entity, Event)) and base not in (Entity, Event):
                    self.cls(base)
            # EntityMeta creates descriptors from the annotations. Other class
            # members can carry behaviour or state that the field records miss.
            bookkeeping = {
                "__module__",
                "__qualname__",
                "__doc__",
                "__annotations__",
                "__annotate__",
                "__annotate_func__",
                "__annotations_cache__",
                "__firstlineno__",
                "__static_attributes__",
                "__dict__",
                "__weakref__",
                "_own_fields",
            }
            for attribute in sorted(vars(cls).keys() - cls.__annotations__.keys() - bookkeeping):
                self.unsupported(f"{label}.{attribute}", "custom class member or hook")
                custom[attribute] = self.value(vars(cls)[attribute], f"{label}.{attribute}")
            fields = []
            for field, annotation in cls.__annotations__.items():
                desc = getattr(cls, "_own_fields", {}).get(field)
                if desc is None:
                    self.unsupported(f"{label}.{field}", "missing field descriptor")
                    continue
                resolved = _annotation_types(annotation, cls)
                if resolved is None:
                    self.unsupported(f"{label}.{field}", "unresolved annotation")
                fields.append(
                    [
                        field,
                        self.value(annotation, label),
                        self.value(resolved, label),
                        self.record(desc, label),
                    ]
                )
        self.records[label] = {"bases": bases, "fields": fields}
        if custom:
            self.records[label]["custom_members"] = custom
        return ref

    def record(self, obj: Any, path: str) -> Any:
        cls = type(obj)
        fields = dict(vars(obj))
        if is_dataclass(obj):
            fields.update({field.name: getattr(obj, field.name) for field in dataclass_fields(obj)})
        if isinstance(obj, BaseModel):
            fields.update(obj.__pydantic_private__ or {})
            fields.update(obj.__pydantic_extra__ or {})
        if cls is Action:
            fields.pop("_bound_memo", None)  # weak-reference memo of derived bindings
        return {
            key: self.value(value, f"{path}.{key}")
            for key, value in fields.items()
            if key not in DISPLAY.get(cls, ())
        }

    def value(self, obj: Any, path: str) -> Any:
        try:
            return self._value(obj, path)
        except Exception as exc:
            return self.unsupported(path, f"unreadable record ({type(exc).__name__})")

    def _value(self, obj: Any, path: str) -> Any:
        cls = type(obj)
        if obj is _MISSING:
            return ["missing"]
        if obj is None or cls in (bool, int, str):
            return [cls.__name__, obj]
        if cls is float:
            if not math.isfinite(obj):
                self.unsupported(path, "nonfinite float")
            return ["float", obj.hex()]
        if cls is bytes:
            return ["bytes", obj.hex()]
        if isinstance(obj, Enum):
            return ["enum", self.cls(cls), obj.name]
        if isinstance(obj, type):
            return self.cls(obj)
        if (
            isinstance(obj, (types.GenericAlias, types.UnionType))
            or typing.get_origin(obj) is not None
        ):
            origin = typing.get_origin(obj)
            name = (
                self.qualified(origin)
                if isinstance(origin, type)
                else getattr(origin, "_name", None)
            )
            if name is None:
                return self.unsupported(path, "unsupported annotation")
            return ["annotation", name, [self.value(arg, path) for arg in typing.get_args(obj)]]
        if id(obj) in self.named:
            return self.named[id(obj)]
        if cls is FieldDescriptor:
            return ["field", self.cls(obj.entity_cls), obj.field_name]
        if cls is InstanceRef:
            if not any(ref is obj for ref in obj.scope._refs.values()):
                self.unsupported(path, "unregistered instance reference")
            return ["slot", self.value(obj.scope, path), self.value(obj.key, path)]
        if cls in (Action, Scope, Param, Bound):
            ref = self.reference(cls.__name__, obj.id if cls in (Action, Scope) else obj.name, obj)
            if ref[1] not in self.records:
                self.records[ref[1]] = None
                self.records[ref[1]] = self.record(obj, ref[1])
            return ref
        if id(obj) in self.active:
            return self.unsupported(path, "cyclic record")
        self.active.add(id(obj))
        try:
            if cls in (list, tuple, set, frozenset):
                items = [self.value(item, path) for item in obj]
                if cls in (set, frozenset):
                    items.sort(key=encoded)
                return [cls.__name__, items]
            if cls is dict:
                return [
                    "dict",
                    [[self.value(k, path), self.value(v, path)] for k, v in obj.items()],
                ]
            if isinstance(obj, (Entity, Event)):
                return ["snapshot", self.cls(cls), self.record(obj, path)]
            if (
                cls.__module__.startswith("analint.models.")
                and getattr(sys.modules.get(cls.__module__), cls.__name__, None) is cls
                and hasattr(obj, "__dict__")
            ):
                return ["record", self.qualified(cls), self.record(obj, path)]
            return self.unsupported(path, f"unsupported value of type {self.qualified(cls)}")
        finally:
            self.active.remove(id(obj))

    def model(self, spec: Spec) -> dict:
        if type(spec) is not Spec:
            self.unsupported("spec", "custom Spec class")
        groups = {
            "scenarios": (Scenario,),
            "flows": (Flow,),
            "queries": QUERY_TYPES,
            "invariants": (Invariant,),
            "lifecycles": (Lifecycle,),
            "imports": (Contract,),
        }
        for group, allowed in groups.items():
            for item in getattr(spec, group):
                if type(item) not in allowed:
                    self.unsupported(group, f"custom record {self.qualified(type(item))}")
                ref = self.reference(group, item.id, item)
                self.named[id(item)] = ref
        for ref in self.named.values():
            item = self.identities[ref[1]]
            self.records[ref[1]] = {"type": self.qualified(type(item)), **self.record(item, ref[1])}
        self.records["spec"] = self.record(spec, "spec")
        for key, value in self.records.items():
            if value is None:
                self.records[key] = {"error": self.unsupported(key, "unfinished record")}
        return {"records": self.records, "unsupported": sorted(set(self.unknown))}


def snapshot(spec: Spec, root: Path) -> dict:
    return Snapshot(root).model(spec)
