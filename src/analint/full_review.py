"""Loaded-model comparison followed by current-only deletion probes."""

from __future__ import annotations

import os
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from analint.models.enabled import _Enabled
from analint.models.root import Spec, model_nodes
from analint.reporter.base import ValidationResult
from analint.review_snapshot import encoded


def row(kind: str, key: str, part: str, before: Any, after: Any, **indices: Any) -> dict:
    return {
        "change": kind,
        "id": key,
        "component": part,
        "before": before,
        "after": after,
        **indices,
    }


def _field_changes(key: str, old: list, new: list) -> list[dict]:
    """Keep a changed domain field or enum member visible on its own row."""
    before = {item[0]: item[1:] for item in old}
    after = {item[0]: item[1:] for item in new}
    rows = []
    for name in sorted(before.keys() | after.keys()):
        a, b = before.get(name), after.get(name)
        if a == b:
            continue
        if a is None or b is None:
            rows.append(row("removed" if b is None else "added", key, "fields", a, b, field=name))
        elif len(a) == len(b) == 3:
            for component, x, y in zip(
                ("annotation", "resolved_type", "descriptor"), a, b, strict=True
            ):
                if x != y:
                    if component == "descriptor":
                        for attribute in sorted(x.keys() | y.keys()):
                            if x.get(attribute) != y.get(attribute):
                                rows.append(
                                    row(
                                        "changed",
                                        key,
                                        "fields",
                                        x.get(attribute),
                                        y.get(attribute),
                                        field=name,
                                        field_component=attribute,
                                    )
                                )
                    else:
                        rows.append(
                            row(
                                "changed",
                                key,
                                "fields",
                                x,
                                y,
                                field=name,
                                field_component=component,
                            )
                        )
        else:
            rows.append(
                row(
                    "changed",
                    key,
                    "fields",
                    a[0] if len(a) == 1 else a,
                    b[0] if len(b) == 1 else b,
                    field=name,
                )
            )
    if set(before) == set(after) and list(before) != list(after):
        rows.append(row("changed", key, "field_order", list(before), list(after)))
    return rows


def changes(before: dict, after: dict) -> list[dict]:
    old, new = before["records"], after["records"]
    rows = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new:
            rows.append(
                row(
                    "removed" if key in old else "added",
                    key,
                    "declaration",
                    old.get(key),
                    new.get(key),
                )
            )
            continue
        for part in sorted(old[key].keys() | new[key].keys()):
            a, b = old[key].get(part), new[key].get(part)
            if a == b:
                continue
            if key.startswith("class:") and part == "fields":
                rows.extend(_field_changes(key, a, b))
                continue
            if isinstance(a, list) and isinstance(b, list) and a[:1] == b[:1] == ["list"]:
                if len(a[1]) == len(b[1]):
                    # Keep stable positions when duplicates mask a changed rule.
                    for index, (old_value, new_value) in enumerate(zip(a[1], b[1], strict=True)):
                        if old_value != new_value:
                            rows.append(
                                row(
                                    "changed",
                                    key,
                                    part,
                                    old_value,
                                    new_value,
                                    before_index=index,
                                    after_index=index,
                                )
                            )
                    continue
                match = SequenceMatcher(
                    None, list(map(encoded, a[1])), list(map(encoded, b[1])), autojunk=False
                )
                for op, i, j, k, end in match.get_opcodes():
                    if op == "equal":
                        continue
                    for x, y in zip(range(i, j), range(k, end), strict=False):
                        rows.append(
                            row(
                                "changed",
                                key,
                                part,
                                a[1][x],
                                b[1][y],
                                before_index=x,
                                after_index=y,
                            )
                        )
                    paired = min(j - i, end - k)
                    for x in range(i + paired, j):
                        rows.append(row("removed", key, part, a[1][x], None, before_index=x))
                    for y in range(k + paired, end):
                        rows.append(row("added", key, part, None, b[1][y], after_index=y))
            else:
                rows.append(row("changed", key, part, a, b))
    return sorted(
        rows,
        key=lambda r: (
            r["change"] == "added",
            r["id"] == "spec",
            r["id"],
            r["component"],
            r.get("before_index", r.get("after_index", 0)),
        ),
    )


def compare(before: dict, after: dict, commit: str) -> dict:
    rows = changes(before, after)
    unsupported = sorted(
        set(
            before["unsupported"]
            + after["unsupported"]
            + before["source_reasons"]
            + after["source_reasons"]
        )
    )
    source_edits = sorted(
        name
        for name in before["syntax"].keys() | after["syntax"].keys()
        if before["syntax"].get(name) != after["syntax"].get(name)
    )
    # Unloaded/orphan diagnostics are model evidence; line shifts and display
    # metadata can change other diagnostics without changing the model.
    warnings = set(map(tuple, after["warnings"])) - set(map(tuple, before["warnings"]))
    reasons = {}
    if rows:
        reasons["changes"] = "Review changed rules and checks."
    if unsupported:
        reasons["unsupported"] = "Loaded identity or source independence is unverified."
    if source_edits:
        reasons["source_edits"] = "Review source edits for independence of the checks."
    if warnings:
        reasons["new_diagnostics"] = "Review new model preparation diagnostics."
    return {
        "base": commit,
        "changes": rows,
        "unsupported": unsupported,
        "source_edits": source_edits,
        "new_diagnostics": sorted(warnings),
        "open_reasons": reasons,
    }


def _render(value: Any) -> str:
    if value is None:
        return "absent"
    if not isinstance(value, list) or not value or not isinstance(value[0], str):
        if isinstance(value, dict):
            return ", ".join(f"{key}={_render(item)}" for key, item in value.items())
        return encoded(value)
    tag, *items = value
    if tag in ("str", "int", "bool", "NoneType"):
        return encoded(items[0])
    if tag == "float":
        return str(float.fromhex(items[0]))
    if tag == "ref":
        return items[0].split(":")[-1]
    if tag == "slot":
        return f"{_render(items[0])}[{_render(items[1])}]"
    if tag in ("field", "enum"):
        return f"{_render(items[0])}.{items[1]}"
    if tag == "record":
        kind = items[0].split(":")[-1]
        fields = items[1]
        operator = {
            "_Eq": "==",
            "_Ne": "!=",
            "_Gt": ">",
            "_Gte": ">=",
            "_Lt": "<",
            "_Lte": "<=",
            "_AddExpr": "+",
            "_SubExpr": "-",
        }.get(kind)
        if operator and set(fields) == {"left", "right"}:
            return f"{_render(fields['left'])} {operator} {_render(fields['right'])}"
        return f"{kind.lstrip('_')}({_render(fields)})"
    if tag == "snapshot":
        return f"{_render(items[0])}({_render(items[1])})"
    if tag in ("list", "tuple", "set", "frozenset"):
        return "[" + ", ".join(map(_render, items[0])) + "]"
    if tag == "dict":
        return "{" + ", ".join(f"{_render(k)}: {_render(v)}" for k, v in items[0]) + "}"
    return encoded(value)


def preview(value: Any, limit: int = 170) -> str:
    text = _render(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def compact_review(review: dict) -> dict:
    result = {
        key: value
        for key, value in review.items()
        if key
        not in (
            "changes",
            "unsupported",
            "source_edits",
            "new_diagnostics",
            "rule_deletions",
            "affected_actions",
        )
    }
    for section in ("changes", "unsupported", "source_edits", "new_diagnostics"):
        values = review.get(section, [])
        if section == "changes":
            previews = [
                {
                    **item,
                    "id": item["id"][:170],
                    "component": item["component"][:170],
                    **({"field": item["field"][:170]} if "field" in item else {}),
                    "before": preview(item["before"]),
                    "after": preview(item["after"]),
                }
                for item in values[:5]
            ]
        else:
            previews = [preview(item) for item in values[:3]]
        result[section] = {
            "count": len(values),
            "examples": previews,
            "omitted": len(values) - len(previews),
        }
    if "affected_actions" in review:
        ids = review["affected_actions"]
        result["affected_actions"] = {
            "count": len(ids),
            "examples": [i[:170] for i in ids[:5]],
            "omitted": max(0, len(ids) - 5),
        }
    if inventory := review.get("rule_deletions"):
        rows = inventory["rows"]
        counts = Counter(item["status"] for item in rows)

        def deletion_preview(item: dict) -> dict:
            brief = {
                key: value[:170] if isinstance(value, str) else value
                for key, value in item.items()
                if key
                in (
                    "action_id",
                    "component",
                    "index",
                    "path",
                    "status",
                    "example_status",
                    "property_status",
                    "rule",
                    "reason",
                    "edited_check",
                )
            }
            if failure := item.get("first_failure"):
                brief["first_failure"] = {
                    key: str(value)[:170]
                    for key, value in failure.items()
                    if key in ("kind", "id", "code", "location")
                }
            return brief

        examples = [deletion_preview(item) for item in rows if item["status"] != "detected"][:5]
        # A small sample of detections identifies the first failing check,
        # while the full inventory stays in regular JSON.
        detected = [deletion_preview(item) for item in rows if item["status"] == "detected"][:2]
        counts["interrupted"] += (
            review["example_trials"]["pending"]
            if review["example_trials"]["status"] == "interrupted"
            else 0
        )
        counts["untested"] += (
            review["example_trials"]["pending"]
            if review["example_trials"]["status"] != "interrupted"
            else 0
        )
        result["rule_deletions"] = {
            "status": inventory["status"],
            "counts": dict(counts),
            "examples": examples,
            "detected_examples": detected,
            "omitted": len(rows) - len(examples) - len(detected),
        }
    return result


def include_action_dependents(spec: Spec, affected: set[str]) -> None:
    """Follow family bindings and Enabled references to a fixed point."""
    dependencies = {
        action.id: {node.action.id for node in model_nodes([action]) if isinstance(node, _Enabled)}
        | ({action.family} if action.family else set())
        for action in (*spec._declared_actions, *spec.actions)
    }
    while True:
        dependents = {key for key, reads in dependencies.items() if reads & affected} - affected
        if not dependents:
            return
        affected.update(dependents)


def review_current(payload: dict) -> ValidationResult:
    from time import monotonic

    from analint.example_trials import prepare_example_trials, replay_example_trials
    from analint.property_trials import (
        finish_deletion_trials,
        record_property_baseline,
        replay_property_trials,
    )
    from analint.review_loader import describe_prepared, historical_snapshot, revision
    from analint.validator.engine import _validate_prepared, prepare_model
    from analint.validator.run_budget import current_budget, run_bounded
    from analint.validator.selection import SelectionError, select_checks

    def check() -> ValidationResult:
        timer = current_budget.get()
        assert timer is not None
        path = payload["entry"]
        prepared = prepare_model(payload["path"])
        timer.result.structural_findings = prepared.structural_findings
        timer.result.load_errors = [str(error) for error in prepared.load_errors]
        if prepared.spec is not None:
            timer.result.spec_id = prepared.spec.id
            timer.result.spec_name = prepared.spec.name
        options = dict(payload["options"])
        options["lock_entry"] = path if prepared.spec is not None else None
        if not prepared.spec or prepared.load_errors:
            return _validate_prepared(prepared, **options)
        root, entry, commit = revision(path, payload["base"])
        requested = Path(os.path.abspath(payload["path"]))
        requested_entry = requested / "spec.py" if requested.is_dir() else requested
        if (
            requested.is_symlink()
            or requested_entry.is_symlink()
            or any(
                parent.is_symlink() and parent.parent.resolve().is_relative_to(root)
                for parent in requested_entry.parents
            )
        ):
            raise SelectionError("--base: symbolic entry path cannot establish historical identity")
        if not prepared.has_structural_errors:
            timer.selection = select_checks(prepared.spec, None, None, None)
        timer.stage = "snapshot"
        timer.focus("current model snapshot")
        after = describe_prepared(prepared, root, path)
        result = _validate_prepared(prepared, **options)
        timer.result = result
        result.change_review = {
            "base": commit,
            "open_reasons": {"pending": "Historical comparison unfinished."},
        }
        from analint.review_loader import checkpoint

        checkpoint(Path(payload["directory"]), result)
        timer.stage, timer.backend = "history", None
        timer.focus("historical model")
        before = historical_snapshot(root, entry, commit, Path(payload["directory"]), timer.until)
        timer.stage = "comparison"
        timer.focus("loaded comparison")
        report = compare(before, after, commit)
        result.change_review = report
        if not report["open_reasons"]:
            return result
        spec = prepared.spec
        # A complete loaded comparison can identify action-only deltas even
        # when source independence is open. Other loaded changes, unknown
        # values or source-only edits require a wider current probe scope.
        action_rows = [r for r in report["changes"] if r["id"].startswith("Action:")]
        affected = {r["id"].split(":", 1)[1] for r in action_rows}
        if (
            len(action_rows) != len(report["changes"])
            or before["unsupported"]
            or after["unsupported"]
            or prepared.has_structural_errors
            or report["new_diagnostics"]
            or not affected
        ):
            affected = {a.id for a in spec.actions}
            report["trial_scope"] = "all_current_actions"
        else:
            include_action_dependents(spec, affected)
            report["trial_scope"] = "loaded_action_changes"
        ids = sorted(affected & {a.id for a in spec.actions})
        report["affected_actions"] = ids
        # The baseline's ordinary diagnostics are preserved; the trial helpers
        # use this temporary scope only to select executable occurrences.
        result.never_fired_scope = {"base": commit, "actions": ids}
        result.filter_firing_notes()
        report["example_trials"] = prepare_example_trials(spec, ids)
        report["property_trials"] = {"status": "not_run", "total": 0, "pending": 0}
        report["rule_deletions"] = {"status": "incomplete", "rows": []}
        checkpoint(Path(payload["directory"]), result)
        valid = not prepared.has_structural_errors
        if valid:
            timer.selection = select_checks(spec, None, None, None)
        record_property_baseline(spec, result)
        replay_example_trials(spec, result, valid=valid)
        checkpoint(Path(payload["directory"]), result)
        stock_only = (
            not options["sliced"]
            or options["tlc"]
            or options["cache"]
            or options["explain_slice"]
            or options["explain_recovery"]
            or options["tlc_timeout"] is not None
        )
        portfolio = not stock_only and (
            options["fast"]
            or options["locked"]
            or (options["fast"] is None and path.with_name("analint.lock").is_file())
        )
        replay_property_trials(
            spec,
            result,
            max_states=options["max_states"],
            sliced=options["sliced"],
            fast=bool(portfolio),
        )
        finish_deletion_trials(report)
        mark_edited_checks(report)
        return result

    return run_bounded(check, max(0.000001, payload["end"] - monotonic()), payload["coverage"])


def mark_edited_checks(report: dict) -> None:
    edits = [row for row in report.get("changes", []) if row["change"] != "removed"]
    edited = {row["id"] for row in edits}
    for item in report.get("rule_deletions", {}).get("rows", []):
        failure = item.get("first_failure", {})
        kind, key = failure.get("kind"), failure.get("id")
        if kind in ("scenario", "flow"):
            item["edited_check"] = f"{kind}s:{key}" in edited
        elif location := failure.get("location"):
            kind, _, key = location.partition(":")
            if kind in ("invariant", "query"):
                item["edited_check"] = f"{kind}s:{key}" in edited or f"queries:{key}" in edited
            elif kind == "action" and failure.get("code", "").startswith("transition.ensure"):
                item["edited_check"] = any(
                    row["id"] == f"Action:{key}" and row["component"] in ("ensures", "declaration")
                    for row in edits
                )
