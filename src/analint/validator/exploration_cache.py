"""On-disk memo of explorations (``check --cache``).

``explore()`` is a pure function of the (sliced) spec it runs, its roots, root
numbers and budget. The store keys an exploration by a canonical
digest of exactly those inputs plus the engine's own source, and keeps the
graph in a portable form: slot value tuples, not this process's interned
codes. A hit therefore returns the graph, findings and fired actions a fresh
run would build, and every check on top of it decides exactly as on a fresh
run. Anything the canonicaliser does not know makes the exploration
uncacheable; it is then explored as usual. A file that cannot be read is a
miss, never an error.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import sys
import zlib
from array import array
from collections.abc import Callable, Generator
from enum import Enum
from functools import cache
from pathlib import Path
from typing import Any

import analint
from analint.models import effect, expr, predicate, quantifier
from analint.models.action import Action
from analint.models.boolean import BoolValue
from analint.models.conditional import _If
from analint.models.effect import Create, Delete
from analint.models.enabled import _Enabled
from analint.models.entity import _MISSING, FieldDescriptor, FieldSpec, all_fields
from analint.models.invariant import Invariant
from analint.models.key import Key
from analint.models.lifecycle import Lifecycle
from analint.models.lookup import _Lookup
from analint.models.old import _Old
from analint.models.quantifier import Bound, BoundField
from analint.models.root import Spec
from analint.models.scope import InstanceField, InstanceRef, Scope, context_key_label
from analint.reporter.base import Code, Finding, Severity
from analint.validator import explorer
from analint.validator.enabled import lower_enabled
from analint.validator.exploration_work import current_work
from analint.validator.explorer import Exploration

FORMAT = 6
# Only these dataclass schemas have been audited for semantic cache inputs.
# A future node (including a dataclass) must opt in, never inherit acceptance.
_CANON_DATACLASSES = {
    BoolValue,
    effect.Set,
    effect.Add,
    effect.Subtract,
    expr._AddExpr,
    expr._SubExpr,
    expr._MulExpr,
    expr._FloorDivExpr,
    Key,
    _If,
    _Lookup,
    _Old,
    predicate._Eq,
    predicate._Ne,
    predicate._Gt,
    predicate._Gte,
    predicate._Lt,
    predicate._Lte,
    predicate._And,
    predicate._Or,
    predicate._Not,
    predicate._Implies,
    predicate._In,
    predicate._IsNull,
    predicate._IsNotNull,
    quantifier._ForAll,
    quantifier._Exists,
    quantifier._Present,
    quantifier._Count,
    quantifier._Sum,
    quantifier._Min,
    quantifier._Max,
    Invariant,
    FieldSpec,
}
MAX_BYTES = 512 * 1024 * 1024  # pruned oldest-first beyond this


class _Uncacheable(Exception):
    """A value or node the canonical form does not cover."""


def default_dir() -> Path:
    explicit = os.environ.get("ANALINT_CACHE_DIR")
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "analint" / "explorations"


@contextlib.contextmanager
def use_store(directory: Path | None) -> Generator[None]:
    """Memoise every ``explore()`` in this block through ``directory``."""
    previous = explorer._STORE
    explorer._STORE = _Store(directory or default_dir())
    try:
        yield
    finally:
        explorer._STORE = previous


# ── canonical form ───────────────────────────────────────────────────────────


def _name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


class _PortableClasses(dict[str, type]):
    def name(self, cls: type) -> str:
        # The standalone loader appends a hash of the absolute entry path.
        module = re.sub(r"^(_analint_entry_.+)_[0-9a-f]{8}$", r"\1", cls.__module__)
        return f"{module}.{cls.__qualname__}"


def _register(cls: type, classes: dict[str, type] | None) -> str:
    name = classes.name(cls) if isinstance(classes, _PortableClasses) else _name(cls)
    if classes is not None:
        if isinstance(classes, _PortableClasses) and classes.setdefault(name, cls) is not cls:
            raise _Uncacheable(f"ambiguous class name {name}")
        classes[name] = cls
    return name


def _value(value: Any, classes: dict[str, type] | None = None) -> Any:
    """A state value as JSON-safe data; the inverse is ``_Registry.value``.
    ``classes`` collects the enum and entity classes the values name."""
    if isinstance(value, Enum):
        return {"e": _register(type(value), classes), "n": value.name}
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return {"f": repr(value)}
    if isinstance(value, InstanceRef):
        return {"r": _register(value.entity_cls, classes), "k": _value(value.key, classes)}
    raise _Uncacheable(f"state value {value!r}")


def _canon(obj: Any, classes: dict[str, type]) -> Any:
    if obj is _MISSING:
        return "<missing>"
    if obj is None or isinstance(obj, (bool, int, str, float, Enum, InstanceRef)):
        return _value(obj, classes)
    if isinstance(obj, type):
        return {"c": _register(obj, classes)}
    if isinstance(obj, FieldDescriptor):
        return ["field", _canon(obj.entity_cls, classes), obj.field_name]
    if isinstance(obj, InstanceField):
        return ["ifield", _value(obj.instance, classes), obj.descriptor.field_name]
    if isinstance(obj, Bound):
        return ["bound", obj.name, _canon(obj.scope, classes)]
    if isinstance(obj, BoundField):
        return ["bfield", _canon(obj.variable, classes), obj.field_name]
    if isinstance(obj, Scope):
        keys = [_value(k, classes) for k in obj.keys]
        return ["scope", _canon(obj.entity_cls, classes), keys, obj.id, obj.initially_present]
    if isinstance(obj, Create):
        fields = sorted((k, _canon(v, classes)) for k, v in obj.fields.items())
        return ["create", _value(obj.target, classes), fields]
    if isinstance(obj, Delete):
        return ["delete", _value(obj.target, classes)]
    if isinstance(obj, Action):
        return [
            "action",
            obj.id,
            None if isinstance(classes, _PortableClasses) else obj.name,
            *(
                [_canon(item, classes) for item in items]
                # Rule checks observe accepted edges separately from cached graphs.
                for items in (obj.pre, obj.explore_pre, obj.effect, obj.post, obj.emits)
            ),
        ]
    if isinstance(obj, Lifecycle):
        return [
            "lifecycle",
            obj.id,
            _canon(obj.entity_cls, classes),
            obj.field_name,
            _value(obj.initial, classes),
            sorted(
                (
                    [_value(src, classes), [_value(d, classes) for d in dsts]]
                    for src, dsts in obj.transitions.items()
                ),
                key=json.dumps,
            ),
            [_value(t, classes) for t in obj.terminal],
        ]
    if isinstance(obj, _Enabled):
        return ["enabled", _canon(lower_enabled(obj), classes)]
    if type(obj) in _CANON_DATACLASSES:
        # predicate/expression/effect nodes, Invariant, FieldSpec
        return [
            _name(type(obj)),
            *(
                _canon(getattr(obj, f.name), classes)
                for f in dataclasses.fields(obj)
                if not f.name.startswith("_")
            ),
        ]
    if isinstance(obj, (list, tuple)):
        return [_canon(item, classes) for item in obj]
    if hasattr(obj, "__dict__") and hasattr(type(obj), "_own_fields"):
        # an Entity/Event instance (an emitted payload template)
        return [
            "instance",
            _register(type(obj), classes),
            [[k, _canon(obj.__dict__.get(k), classes)] for k in all_fields(type(obj))],
        ]
    raise _Uncacheable(f"{type(obj).__name__}")


def _class_canon(cls: type, classes: dict[str, type]) -> Any:
    if issubclass(cls, Enum):
        return ["enum", [[m.name, _value(m.value, classes)] for m in cls]]
    fields = []
    for name, desc in all_fields(cls).items():
        fields.append([name, *_field_canon(desc, classes)])
    return ["entity", fields]


def _field_canon(desc: FieldDescriptor, classes: dict[str, type]) -> list:
    spec = desc.spec if isinstance(desc.spec, FieldSpec) else None
    return [_canon(desc.default, classes), _canon(spec, classes)]


def _hash_canon(body: Any) -> str:
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _slot_values(ctx: dict, classes: dict[str, type]) -> list:
    out = []
    for key in sorted(ctx, key=context_key_label):
        inst = ctx[key]
        classes[_name(type(inst))] = type(inst)
        present = inst.__dict__.get("_analint_present", True)
        fields = sorted(all_fields(type(inst)))
        values = [_value(inst.__dict__.get(f), classes) for f in fields] if present else []
        out.append([context_key_label(key), present, values])
    return out


def digest(
    spec: Spec,
    initials: list[dict],
    max_states: int,
    root_numbers: list[int] | None,
    *,
    projection: frozenset | None = None,
) -> tuple[str, dict[str, type]]:
    """The identity of one exploration's inputs, and the classes they name;
    raises ``_Uncacheable``. Every value a state can hold comes from a root,
    an effect literal or a field default, so these classes resolve it."""
    classes: dict[str, type] = {}
    body = [
        FORMAT,
        _engine(),
        sys.byteorder,
        max_states,
        root_numbers,
        sorted(_name(e) for e in spec.entities),
        [_canon(a, classes) for a in spec.actions],
        [_canon(i, classes) for i in spec.invariants],
        [_canon(p, classes) for p in spec.explore_states],
        [_canon(lc, classes) for lc in spec.lifecycles],
        [_canon(s, classes) for s in spec.scopes],
        [_slot_values(ctx, classes) for ctx in initials],
    ]
    if projection is not None:
        body.append(
            ["over-approx/v2", sorted((context_key_label(key), name) for key, name in projection)]
        )
    done: dict[str, Any] = {}
    while len(done) < len(classes):  # class definitions may name more classes
        for name in sorted(set(classes) - set(done)):
            done[name] = _class_canon(classes[name], classes)
    body.append(sorted(done.items()))
    return _hash_canon(body), classes


@cache
def _engine() -> str:
    """The installed engine's identity: its version and every source file."""
    root = Path(analint.__file__).parent
    h = hashlib.sha256(analint.__version__.encode())
    for path in sorted(root.rglob("*.py")):
        h.update(str(path.relative_to(root)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


# ── portable graph ───────────────────────────────────────────────────────────


def _b64(values: array) -> str:
    return base64.b64encode(values.tobytes()).decode()


def _unb64(code: str, text: str) -> array:
    out = array(code)
    out.frombytes(base64.b64decode(text))
    return out


def _describe(layout: tuple) -> list:
    return [[context_key_label(key), scoped, list(fields)] for key, scoped, fields in layout]


def encode(exp: Exploration) -> dict:
    layouts: dict[int, int] = {}  # layout id → local index
    described: list = []
    tables: list[list[dict]] = []  # local layout → slot → interned code → local code
    states = array("I")
    for key in exp.keys:
        codes = explorer._codes(key)
        layout_id = codes[0]
        local = layouts.get(layout_id)
        if local is None:
            local = layouts[layout_id] = len(described)
            described.append(_describe(explorer._LAYOUTS[layout_id]))
            tables.append([{} for _ in explorer._LAYOUTS[layout_id]])
        states.append(local)
        for slot, code in enumerate(codes[1:]):
            table = tables[local][slot]
            states.append(table.setdefault(code, len(table)))
    return {
        "layouts": described,
        "values": [
            [
                [
                    [_value(v) for v in explorer._SLOT_VALUES[layout_id][slot][code]]
                    for code in table
                ]
                for slot, table in enumerate(slots)
            ]
            for layout_id, slots in zip(layouts, tables, strict=True)
        ],
        "states": _b64(states),
        "parent": _b64(exp.parent),
        "via": _b64(exp.via),
        "edges": [_b64(exp.edge_src), _b64(exp.edge_action), _b64(exp.edge_dst)],
        "actions": exp.action_ids,
        "roots": [[exp.index[key], number] for key, number in exp.roots.items()],
        "fired": sorted(exp.fired),
        "findings": [[f.severity.value, f.location, f.message, f.code.value] for f in exp.findings],
        "finding_states": [[index, sorted(states)] for index, states in exp.finding_states.items()],
        "excluded": exp.excluded,
        "capped": exp.capped,
        "growing": exp.growing,
    }


class _Registry:
    """Resolves stored values to this process's enum members and refs."""

    def __init__(self, spec: Spec, initials: list[dict], classes: dict[str, type]) -> None:
        self.enums = {name: cls for name, cls in classes.items() if issubclass(cls, Enum)}
        self.refs: dict[tuple, InstanceRef] = {}
        refs = [key for ctx in initials for key in ctx if isinstance(key, InstanceRef)]
        for scope in spec.scopes:
            refs += list(scope)
        for ref in refs:
            self.refs[(_name(ref.entity_cls), json.dumps(_value(ref.key)))] = ref

    def value(self, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "f" in data:
            return float(data["f"])
        if "e" in data:
            return self.enums[data["e"]][data["n"]]
        return self.refs[(data["r"], json.dumps(data["k"]))]


def decode(
    data: dict,
    spec: Spec,
    initials: list[dict],
    classes: dict[str, type],
    *,
    projection: frozenset | None = None,
) -> Exploration:
    """Rebuild an exploration; raises on anything that does not match."""
    current = {}
    for ctx in initials:
        layout_id, layout = explorer._state_layout(tuple(ctx), projection)
        current[json.dumps(_describe(layout))] = layout_id
    layout_ids = [current[json.dumps(described)] for described in data["layouts"]]
    registry = _Registry(spec, initials, classes)
    codes = [
        [
            [
                explorer._intern(layout_ids[local], slot, tuple(registry.value(v) for v in value))
                for value in table
            ]
            for slot, table in enumerate(slots)
        ]
        for local, slots in enumerate(data["values"])
    ]
    exp = Exploration()
    states = _unb64("I", data["states"])
    i = 0
    while i < len(states):
        local = states[i]
        width = len(codes[local])
        key = explorer._pack(
            [
                layout_ids[local],
                *(codes[local][slot][states[i + 1 + slot]] for slot in range(width)),
            ]
        )
        exp.index[key] = len(exp.keys)
        exp.keys.append(key)
        i += 1 + width
    exp.parent = _unb64("i", data["parent"])
    exp.via = _unb64("i", data["via"])
    exp.edge_src, exp.edge_action, exp.edge_dst = (_unb64("i", e) for e in data["edges"])
    for action_id in data["actions"]:
        exp.action_code(action_id)
    roots_data = data["roots"]
    if any(
        not isinstance(index, int)
        or not 0 <= index < len(exp.keys)
        or not isinstance(number, int)
        or number < 1
        for index, number in roots_data
    ):
        raise ValueError("inconsistent stored exploration roots")
    exp.roots = {exp.keys[index]: number for index, number in roots_data}
    exp.fired = set(data["fired"])
    exp.findings = [
        Finding(Severity(s), loc, msg, Code(code)) for s, loc, msg, code in data["findings"]
    ]
    exp._seen = {(f.location, f.message): index for index, f in enumerate(exp.findings)}
    exp.finding_states = {index: set(states) for index, states in data["finding_states"]}
    if any(
        not 0 <= index < len(exp.findings)
        or not states
        or any(not 0 <= state < len(exp.keys) for state in states)
        for index, states in exp.finding_states.items()
    ):
        raise ValueError("inconsistent stored finding provenance")
    exp.excluded = dict(data["excluded"])
    exp.capped = data["capped"]
    exp.growing = list(data["growing"])
    if len(exp.index) != len(exp.keys) or len(exp.parent) != len(exp.keys):
        raise ValueError("inconsistent stored exploration")
    return exp


# ── store ────────────────────────────────────────────────────────────────────


class _Store:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.hits = 0
        self.misses = 0

    def explore(
        self,
        run: Callable[..., Exploration],
        spec: Spec,
        initials: list[dict],
        max_states: int,
        root_numbers: list[int] | None,
        **options: Any,
    ) -> Exploration:
        try:
            key, classes = digest(spec, initials, max_states, root_numbers, **options)
        except _Uncacheable:
            return run(spec, initials, max_states, root_numbers, **options)
        path = self.directory / f"{key}.json.z"
        try:
            data = json.loads(zlib.decompress(path.read_bytes()))
            exp = decode(data, spec, initials, classes, **options)
        except Exception:  # absent, unreadable or stale: explore instead
            exp = None
        else:
            if (work := current_work.get()) is not None:
                work.native(
                    exp,
                    max_states,
                    projected=options.get("projection") is not None,
                    origin="disk_cache",
                )
            self.hits += 1
            with contextlib.suppress(OSError):
                os.utime(path)  # recently used: pruned last
            return exp
        self.misses += 1
        exp = run(spec, initials, max_states, root_numbers, **options)
        try:
            blob = zlib.compress(json.dumps(encode(exp), separators=(",", ":")).encode(), 6)
        except _Uncacheable:
            return exp
        with contextlib.suppress(OSError):
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_bytes(blob)
            os.replace(tmp, path)
            self._prune()
        return exp

    def _prune(self) -> None:
        files = sorted(self.directory.glob("*.json.z"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for path in files:
            if total <= MAX_BYTES:
                break
            total -= path.stat().st_size
            path.unlink(missing_ok=True)
