"""Plan full-review guard trials from source evidence and the loaded model."""

from __future__ import annotations

import ast
from bisect import bisect_left
from collections import Counter
from dataclasses import fields
from enum import Enum, EnumType, StrEnum
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from analint import (
    And,
    Enabled,
    Implies,
    In,
    IsNotNull,
    IsNull,
    Not,
    Or,
)
from analint.example_trials import Trial, example_outcome, example_skip_reason, relevant_examples
from analint.impact import (
    _named_call,
    _reads,
    _retained_occurrences,
    _Snapshot,
)
from analint.models.action import Action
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
_FACTORIES = (And, Or, Not, Implies, In, IsNull, IsNotNull, Enabled)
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


class _Unavailable(ValueError):
    pass


def _direct_value(node: ast.stmt) -> ast.expr | None:
    match node:
        case ast.Assign(targets=[ast.Name()], value=value):
            return value
        case ast.AnnAssign(target=ast.Name(), value=value):
            return value
    return None


def _guard_list(snapshot: _Snapshot, key: str) -> tuple[ast.Call, list[ast.expr]]:
    constructor = _named_call(snapshot, key)
    if constructor is None or constructor.kind != "Action":
        raise _Unavailable("Both versions need a direct Action declaration.")
    call = constructor.call
    if (
        _direct_value(snapshot.definitions[key].node) is not call
        or call.args
        or any(kw.arg is None for kw in call.keywords)
    ):
        raise _Unavailable("Action declarations must be direct and use explicit keywords.")
    for kw in call.keywords:
        if kw.arg in ("params", "family") and not (
            isinstance(kw.value, ast.List) and not kw.value.elts and kw.arg == "params"
        ):
            raise _Unavailable("Parameterized actions are outside guard restoration scope.")
    pre = next((kw.value for kw in call.keywords if kw.arg == "pre"), None)
    if pre is None:
        return call, []
    if not isinstance(pre, ast.List) or any(isinstance(item, ast.Starred) for item in pre.elts):
        raise _Unavailable("Both versions need an explicit pre list without unpacking.")
    return call, pre.elts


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


def _same_value(expected: Any, actual: Any) -> bool:
    """Compare known DSL shapes without calling overloaded predicate equality."""
    if expected is actual:
        return True
    if type(expected) is not type(actual):
        return False
    if type(expected) in (bool, int, float, str):
        return expected == actual
    if type(expected) is list:
        return len(expected) == len(actual) and all(
            _same_value(a, b) for a, b in zip(expected, actual, strict=True)
        )
    if type(expected) is dict:
        return (
            all(type(key) is str for key in actual)
            and expected.keys() == actual.keys()
            and all(_same_value(value, actual[key]) for key, value in expected.items())
        )
    if type(expected) in _DSL_NODES:
        return all(
            _same_value(vars(expected)[f.name], vars(actual)[f.name]) for f in fields(expected)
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


class _SourceGuards:
    def __init__(
        self, before: _Snapshot, after: _Snapshot, spec: Spec, modules: dict[str, dict]
    ) -> None:
        self.before = before
        self.after = after
        self.actions = {id(action) for action in spec.actions}
        self.scoped = {id(scope.entity_cls) for scope in spec.scopes}
        self.modules = modules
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

    def _local(self, key: str, node: ast.expr) -> tuple[str, Any]:
        file = key.rpartition(":")[0]
        spelling = _dotted_name(node)
        old = _local_key(self.before, key, spelling)
        new = _local_key(self.after, key, spelling)
        if old is None or old != new or not self._single(f"{file}:{spelling.split('.')[0]}"):
            raise _Unavailable("A guard binding changed between revisions.")
        self._unchanged(old)
        origin, _, name = old.rpartition(":")
        value = self.modules.get(origin, {}).get(name, _MISSING)
        if value is _MISSING or self._read(file, node) is not value:
            raise _Unavailable("A local guard binding does not match the loaded module.")
        return old, value

    def _field(self, key: str, node: ast.expr) -> tuple[str, FieldDescriptor]:
        if not isinstance(node, ast.Attribute):
            raise _Unavailable("Expected a direct singleton entity field.")
        ref, entity = self._local(key, node.value)
        declaration = self.after.definitions[ref].node
        if (
            not isinstance(declaration, ast.ClassDef)
            or type(entity) is not EntityMeta
            or not issubclass(entity, Entity)
            or id(entity) in self.scoped
        ):
            raise _Unavailable("Guard field needs an unchanged local singleton entity.")
        desc = vars(entity).get(node.attr)
        if type(desc) is not FieldDescriptor or desc.entity_cls is not entity:
            raise _Unavailable("Guard field must be declared directly on its entity.")
        return ref, desc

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
                    enum_ref, enum = self._local(key, rhs.value)
                    entity = desc.entity_cls
                    annotation = entity.__annotations__.get(desc.field_name)
                    if isinstance(annotation, str):
                        annotation = self.modules[ref.rpartition(":")[0]].get(annotation)
                    if (
                        type(enum) is EnumType
                        and annotation is enum
                        and isinstance(self.after.definitions[enum_ref].node, ast.ClassDef)
                        and enum.__bases__ in ((Enum,), (StrEnum,))
                    ):
                        member = vars(enum)["_member_map_"].get(rhs.attr)
                        if type(member) is enum:
                            return desc, operators[0](desc, member)
        raise _Unavailable("Guard is outside the simple boolean, literal or enum whitelist.")

    def _current(self, file: str, node: ast.expr) -> Any:
        """Recognize retained expressions for order checking without running spec code."""
        if (value := _literal(node)) is not _MISSING:
            return value
        if isinstance(node, ast.List):
            return [self._current(file, item) for item in node.elts]
        if isinstance(node, ast.BinOp) and (op := _ARITHMETIC.get(type(node.op))) is not None:
            return op(self._current(file, node.left), self._current(file, node.right))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            operators = _COMPARISONS.get(type(node.ops[0]))
            if operators is not None:
                left = self._current(file, node.left)
                right = self._current(file, node.comparators[0])
                symbolic = (FieldDescriptor, *_ARITHMETIC.values())
                if type(left) in symbolic:
                    return operators[0](left, right)
                if type(right) in symbolic:
                    return operators[1](right, left)
        if isinstance(node, ast.Call) and all(kw.arg is not None for kw in node.keywords):
            factory = self._read(file, node.func)
            if any(factory is item for item in _FACTORIES):
                args = [self._current(file, arg) for arg in node.args]
                kwargs = {
                    kw.arg: self._current(file, kw.value)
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

    def action(self, key: str) -> tuple[Action, list[ast.expr], list[ast.expr], _Alignment]:
        old_call, old = _guard_list(self.before, key)
        new_call, new = _guard_list(self.after, key)
        file, _, name = key.rpartition(":")
        loaded = self.modules.get(file, {}).get(name)
        if (
            not self._single(key)
            or self._read(file, new_call.func) is not Action
            or self._constructor_binding(self.before, file, old_call.func)
            != self._constructor_binding(self.after, file, new_call.func)
            or type(loaded) is not Action
            or id(loaded) not in self.actions
        ):
            raise _Unavailable("No unambiguous registered non-parameterized Action binding.")
        action = cast(Action, loaded)
        if action.params or action.family or action._bindings is not None:
            raise _Unavailable("Parameterized actions are outside guard restoration scope.")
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

    def _constructor_binding(self, snapshot: _Snapshot, file: str, func: ast.expr) -> str:
        imports = snapshot.external_imports[file]
        match func:
            case ast.Name(id=name):
                suffix = ""
            case ast.Attribute(value=ast.Name(id=name), attr=attr):
                suffix = "." + attr
            case _:
                raise _Unavailable("Action constructor must be directly imported.")
        origin = imports.get(name, "") + suffix
        if not self._single(f"{file}:{name}") or not origin.startswith("analint."):
            raise _Unavailable("Action constructor binding is opaque or changed.")
        return origin


def prepare_restorations(
    root: Path,
    before: _Snapshot,
    after: _Snapshot,
    spec: Spec,
    modules: list[ModuleType],
    changes: list[dict],
) -> tuple[dict, dict[int, Trial]]:
    """Return JSON-ready evidence and separate executable trials keyed by row index."""
    edits = [r for r in changes if r["component"] == "pre" and r["classification"] != "added"]
    if not edits:
        return {"rows": [], "pending": 0, "status": "completed"}, {}
    bindings = {}
    for module in modules:
        names = vars(module)
        if filename := names.get("__file__"):
            path = Path(filename).resolve()
            if path.is_relative_to(root):
                bindings[str(path.relative_to(root))] = names
    source = _SourceGuards(before, after, spec, bindings)
    rows, plans, actions = [], {}, {}
    for change in edits:
        key = change["key"]
        row = {
            "action_id": change["id"],
            "source": {"id": key, "line": after.definitions[key].line},
            "classification": change["classification"],
            "before": change["before"],
            "after": change["after"],
        }
        try:
            if key not in actions:
                try:
                    actions[key] = source.action(key)
                except _Unavailable as exc:
                    actions[key] = str(exc)
            prepared = actions[key]
            if isinstance(prepared, str):
                raise _Unavailable(prepared)
            action, old, new, (retained, old_anchors, new_anchors) = prepared
            row["action_id"] = action.id
            index = (row["before"] or {}).get("index")
            target = (row["after"] or {}).get("index")
            if index is None or (row["after"] is not None and target is None) or index in retained:
                raise _Unavailable("No unambiguous removed or replaced occurrence.")
            position = _position(index, target, old_anchors, new_anchors, len(old), len(new))
            desc, restored = source.simple(key, old[index])
            pre = list(action.pre)
            if target is None:
                pre.insert(position, restored)
            else:
                current_desc, expected = source.simple(key, new[target])
                if current_desc is not desc or not _same_value(expected, pre[target]):
                    raise _Unavailable("Replacement must match the loaded guard on the same field.")
                pre[target] = restored
            variant = action.model_copy(update={"pre": pre})
            plans[len(rows)] = Trial(action, variant, "pre", index, row["before"]["expression"])
            row.update(
                target_index=position,
                status="unresolved",
                example_status="pending",
                property_status="pending",
                reason="Example trials have not completed.",
            )
        except _Unavailable as exc:
            row.update(status="unavailable", reason=str(exc))
        rows.append(row)
    report = {"rows": rows}
    finish_restorations(report)
    return report, plans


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
    spec: Spec, result: ValidationResult, plans: dict[int, Trial], *, valid: bool
) -> None:
    review = result.change_review
    assert review is not None
    rows = review["guard_restorations"]["rows"]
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
        _focus("guard_restoration_examples", "stock", trial)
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
    plans: dict[int, Trial],
    *,
    max_states: int | None,
    sliced: bool,
    fast: bool,
) -> None:
    assert result.change_review is not None
    report = result.change_review["guard_restorations"]
    rows = report["rows"]
    for index, trial in plans.items():
        row = rows[index]
        if (
            row["example_status"] not in ("missed", "untested")
            or row["property_status"] != "pending"
        ):
            continue
        _focus("guard_restoration_properties", "auto" if fast else "stock", trial)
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
