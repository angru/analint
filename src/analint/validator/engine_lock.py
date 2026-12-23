"""Portable, per-obligation engine choices. Every hit still runs verification."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import tomllib
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from analint.models.action import Action
from analint.models.entity import all_fields
from analint.models.invariant import Invariant
from analint.models.query import DeadActions, NoDeadEnd
from analint.models.scope import InstanceRef, is_present
from analint.validator.engine_routes import Route
from analint.validator.exploration_cache import (
    _canon,
    _class_canon,
    _field_canon,
    _hash_canon,
    _PortableClasses,
    _Uncacheable,
)
from analint.validator.selection import SelectionError
from analint.validator.slicing import PRESENT, Slice, _entity_cls
from analint.validator.structural import _field_types

if TYPE_CHECKING:
    from analint.validator.explorer import Query
    from analint.validator.slicing import SliceAnalysis

try:
    import fcntl
except ImportError:
    _lock_directory = None
else:

    def _lock_directory(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)


VERSION = 1
# Bump when routing, compatibility or default engine budgets change.
POLICY = 3
FILENAME = "analint.lock"
ROUTES = {"bdd", "smt-bmc", "stock", "portfolio"}
_KEY = re.compile(r"(?:invariant|query):.+\|sha256:[0-9a-f]{64}", re.DOTALL)


def _action_canon(
    action: Action, classes: _PortableClasses, cache: dict[int, tuple[Any, _PortableClasses]]
) -> Any:
    key = id(action)
    if key not in cache:
        names = _PortableClasses()
        cache[key] = _canon(action, names), names
    body, names = cache[key]
    for name, cls in names.items():
        if classes.setdefault(name, cls) is not cls:
            raise _Uncacheable(f"ambiguous class name {name}")
    return body


def _key(
    check: Invariant | Query,
    route: Route,
    analysis: SliceAnalysis,
    piece: Slice,
    initials: list[dict],
    budget: int,
    action_cache: dict[int, tuple[Any, _PortableClasses]] | None = None,
) -> str:
    spec = analysis.spec
    classes = _PortableClasses()
    if isinstance(check, Invariant):
        kind, expression = "invariant", check.expression
    else:
        kind = "query"
        expression = (
            None
            if isinstance(check, DeadActions)
            else (check.goal, check.where)
            if isinstance(check, NoDeadEnd)
            else check.predicate
        )
    if isinstance(check, DeadActions) and not check.given_any and analysis.sliceable:
        # Fireability concerns each assessed action's closure. A shared
        # whole-model BDD can provide evidence without widening this key.
        assessed = [analysis.action_slice(action, initials) for action in piece.actions]
        piece = Slice(frozenset().union(*(p.vars or () for p in assessed)), piece.actions, ())
    # Supplementary coverage starts with the whole canonical model. Its key
    # includes both sets of roots without planning independent action slices.
    roots, numbers = analysis.project_roots(piece, initials)
    if piece.vars is None:
        variables = {
            (slot, name)
            for root in roots
            for slot in root
            for name in all_fields(_entity_cls(slot))
        }
        variables.update((slot, PRESENT) for root in roots for slot in root)
    else:
        # Terminal locks and limits may inspect inputs frozen at the root.
        variables = set(piece.vars).union(
            *(analysis.lock_vars[id(action)] for action in piece.actions),
            *(reads for _, reads in analysis.state_limit_reads),
        )
    layout: dict[type, set[str]] = {}
    ordered = sorted(
        ((_canon(slot, classes), name, slot) for slot, name in variables),
        key=lambda item: json.dumps(item[:2], sort_keys=True),
    )
    for _, name, slot in ordered:
        if name != PRESENT:
            layout.setdefault(_entity_cls(slot), set()).add(name)
    scoped_slots = {slot for slot, _ in variables if isinstance(slot, InstanceRef)}
    if action_cache is None:
        action_cache = {}
    body = [
        POLICY,
        type(check).__name__,
        _canon(expression, classes),
        asdict(route.preference),
        budget,
        piece.vars is None,
        numbers,
        [_action_canon(a, classes, action_cache) for a in piece.actions],
        [[inv.id, _canon(inv.expression, classes)] for inv in piece.invariants],
        [_canon(p, classes) for p in spec.explore_states],
        [_canon(s, classes) for s in spec.scopes if not scoped_slots.isdisjoint(s)],
        [
            _canon(lc, classes)
            for lc in spec.lifecycles
            if lc.field_name in layout.get(lc.entity_cls, ())
        ],
        [
            [slot_id, name, piece.vars is None or (slot, name) in piece.vars]
            for slot_id, name, slot in ordered
        ],
        [
            [
                [_canon(root[slot].__dict__.get(name), classes)]
                if is_present(root, slot) and name != PRESENT
                else is_present(root, slot)
                for _, name, slot in ordered
            ]
            for root in roots
        ],
    ]
    schemas = {}
    while schemas.keys() != classes.keys():
        for name in sorted(classes.keys() - schemas.keys()):
            cls = classes[name]
            if issubclass(cls, Enum):
                schemas[name] = _class_canon(cls, classes)
            else:
                fields = layout.get(cls, ()) if cls in spec.entities else all_fields(cls)
                schemas[name] = [_field_schema(cls, field, classes) for field in sorted(fields)]
    return f"{kind}:{check.id}|sha256:{_hash_canon([body, schemas])}"


def _field_schema(cls: type, field: str, classes: _PortableClasses) -> list:
    types = _field_types(cls, field)
    return [
        field,
        *_field_canon(all_fields(cls)[field], classes),
        None if types is None else [_canon(t, classes) for t in sorted(types, key=classes.name)],
    ]


def _read(path: Path) -> tuple[dict[str, dict[str, str]], dict[str, list[str]]]:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return {}, {}
    if (
        set(data) - {"version", "policy", "entries", "proofs"}
        or type(data.get("version")) is not int
        or data["version"] != VERSION
        or type(data.get("policy")) is not int
        or not isinstance(data.get("entries"), dict)
    ):
        raise ValueError("invalid format or unsupported version")
    for entries in data["entries"].values():
        if not isinstance(entries, dict) or any(
            not _KEY.fullmatch(key) or not isinstance(engine, str) or engine not in ROUTES
            for key, engine in entries.items()
        ):
            raise ValueError("invalid route entry")
    proofs = data.get("proofs", {})
    if not isinstance(proofs, dict) or any(
        not isinstance(ids, list) or not all(isinstance(key, str) for key in ids)
        for ids in proofs.values()
    ):
        raise ValueError("invalid proof inventory")
    return (data["entries"] if data["policy"] == POLICY else {}), proofs


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


class EngineLock:
    def __init__(self, entry: Path, *, locked: bool, write: bool, selected: bool) -> None:
        self.path = entry.with_name(FILENAME)
        self.entry = entry.name
        self.locked = locked
        self.write = write
        self.selected = selected
        self.seen: set[str] = set()
        self.learned: dict[str, str] = {}
        self._canonical_actions: dict[int, tuple[Any, _PortableClasses]] = {}
        self.proved: set[str] = set()
        self.previous_proofs: set[str] = set()
        try:
            entries, proofs = _read(self.path)
            self.original = entries.get(self.entry, {})
            self.previous_proofs.update(proofs.get(self.entry, []))
        except (OSError, ValueError) as exc:
            if locked:
                raise SelectionError(f"{FILENAME}: {exc}") from exc
            self.original = {}
            self.write = False
            self._notice(exc)
        if locked and not self.path.is_file():
            raise SelectionError(f"{FILENAME} is missing")

    @staticmethod
    def _notice(exc: Exception) -> None:
        print(f"analint: {FILENAME}: {exc}", file=sys.stderr)

    def match(
        self,
        route: Route,
        check: Invariant | Query,
        analysis: SliceAnalysis,
        piece: Slice,
        initials: list[dict],
        budget: int,
    ) -> None:
        if route.source == "cli":
            return
        try:
            key = _key(check, route, analysis, piece, initials, budget, self._canonical_actions)
        except _Uncacheable:
            self.require(check)
            return
        self.seen.add(key)
        route.lock_key = key
        engine = self.original.get(key)
        if engine == "portfolio":
            return
        if engine is None or (
            (route.preference.engine == "stock" or route.strict)
            and engine != route.preference.engine
        ):
            self.require(check)
        else:
            route.lock_engine = engine
            route.source = "lock"
            route.lock_strict = self.locked

    def require(self, check: Invariant | Query) -> None:
        if self.locked:
            kind = "invariant" if isinstance(check, Invariant) else "query"
            raise SelectionError(f"{FILENAME}: missing or stale route for {kind}:{check.id}")

    def record(self, route: Route, *, mixed: bool = False) -> None:
        key = route.lock_key
        if not self.write or key is None or not route.attempts:
            return
        last = route.attempts[-1]
        if any(attempt.outcome == "replay_failed" for attempt in route.attempts):
            return
        # Keep a bounded stock fallback after an unsuccessful SMT search.
        # Stock still rechecks the obligation and can report INCONCLUSIVE.
        stock_fallback = last.engine == "stock" and (
            route.lock_engine == "stock"
            or any(
                attempt.engine == "smt-bmc" and attempt.outcome in ("limit_reached", "unsupported")
                for attempt in route.attempts
            )
        )
        if not mixed and (last.outcome == "decided" or stock_fallback):
            self.learned[key] = last.engine
        else:
            self.learned[key] = "portfolio"

    def compare_proofs(self, report: dict) -> None:
        # IDs are regression expectations only. Never reuse a previous proof.
        properties = report["properties"]
        proved = {key for key, row in properties.items() if row["status"] == "proved"}
        expected = self.previous_proofs
        if self.selected:
            expected = expected.intersection(properties)
        else:
            self.proved = proved
        report["lost"] = sorted(expected - proved)

    def save(self) -> None:
        if not self.write:
            return
        obsolete = set() if self.selected else self.original.keys() - self.seen
        if (
            self.path.is_file()
            and self.proved <= self.previous_proofs
            and not obsolete
            and all(self.original.get(k) == v for k, v in self.learned.items())
        ):
            return
        try:
            if _lock_directory is None:
                self._merge(obsolete)
                return
            # Lock the directory so atomic replacement never changes the inode
            # writers synchronize on, and no sidecar needs cleanup.
            fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                _lock_directory(fd)
                self._merge(obsolete)
            finally:
                os.close(fd)
        except (OSError, ValueError) as exc:
            self._notice(exc)

    def _merge(self, obsolete: set[str]) -> None:
        entries, proofs = _read(self.path)
        current = entries.setdefault(self.entry, {})
        merged = {
            k: v for k, v in current.items() if k not in obsolete or v != self.original.get(k)
        }
        merged.update(self.learned)
        previous = set(proofs.get(self.entry, []))
        if merged == current and self.path.is_file() and self.proved <= previous:
            return
        entries[self.entry] = merged
        lines = [f"version = {VERSION}", f"policy = {POLICY}", "", "[entries]"]
        for name, rows in sorted(entries.items()):
            lines.extend(("", f"[entries.{_quote(name)}]"))
            lines.extend(
                f"{_quote(key)} = {_quote(engine)}" for key, engine in sorted(rows.items())
            )
        if self.proved:
            proofs[self.entry] = sorted(previous | self.proved)
        if proofs:
            lines.extend(("", "[proofs]"))
            for entry, ids in sorted(proofs.items()):
                lines.append(f"{_quote(entry)} = [" + ", ".join(map(_quote, ids)) + "]")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, prefix=".analint-lock-", delete=False
        ) as stream:
            temp = Path(stream.name)
            try:
                stream.write("\n".join(lines) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
