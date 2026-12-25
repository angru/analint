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
from analint.review_loader import (
    Observation,
    checkpoint,
    describe_prepared,
    diagnostics,
    historical_snapshot,
    revision,
)
from analint.review_snapshot import encoded
from analint.review_source import changed_lines


def row(kind: str, key: str, part: str, before: Any, after: Any, **indices: Any) -> dict:
    return dict(change=kind, id=key, component=part, before=before, after=after, **indices)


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
            components = [("annotation", a[0], b[0]), ("resolved_type", a[1], b[1])]
            components.extend(
                (attr, a[2].get(attr), b[2].get(attr)) for attr in sorted(a[2].keys() | b[2].keys())
            )
            for component, x, y in components:
                if x != y:
                    rows.append(
                        row("changed", key, "fields", x, y, field=name, field_component=component)
                    )
        else:
            old_value = a[0] if len(a) == 1 else a
            new_value = b[0] if len(b) == 1 else b
            rows.append(row("changed", key, "fields", old_value, new_value, field=name))
    if set(before) == set(after) and list(before) != list(after):
        rows.append(row("changed", key, "field_order", list(before), list(after)))
    return rows


def changes(before: dict, after: dict) -> list[dict]:
    old, new = before["records"], after["records"]
    rows = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new:
            kind = "removed" if key in old else "added"
            rows.append(row(kind, key, "declaration", old.get(key), new.get(key)))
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
                    # Preserve occurrence indices even when rules are repeated.
                    opcodes = [("replace", 0, len(a[1]), 0, len(b[1]))]
                else:
                    opcodes = SequenceMatcher(
                        None, list(map(encoded, a[1])), list(map(encoded, b[1])), autojunk=False
                    ).get_opcodes()
                for op, i, j, k, end in opcodes:
                    if op == "equal":
                        continue
                    for x, y in zip(range(i, j), range(k, end), strict=False):
                        if a[1][x] == b[1][y]:
                            continue
                        indices = {"before_index": x, "after_index": y}
                        rows.append(row("changed", key, part, a[1][x], b[1][y], **indices))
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
        set(before["unsupported"] + after["unsupported"])
        | set(before["source_reasons"] + after["source_reasons"])
    )
    phase_changes = before["loading_sources"] ^ after["loading_sources"]
    locations = {}
    for name in sorted(before["syntax"].keys() | after["syntax"].keys() | phase_changes):
        lines = changed_lines(before["syntax"].get(name), after["syntax"].get(name))
        if lines or name in phase_changes:
            locations[name] = lines or ["1"]
    places = [f"{name}:{line}" for name, lines in locations.items() for line in lines]
    read_edits = sorted(
        name for name, digest in before["reads"].items() if after["reads"].get(name) != digest
    )
    warnings = set(map(tuple, after["warnings"])) - set(map(tuple, before["warnings"]))
    if "diagnostics" in before:
        warnings.update(set(after["diagnostics"]) - set(before["diagnostics"]))
    reasons = {}
    if rows:
        reasons["changes"] = "Review changed rules and checks."
    if unsupported:
        reasons["unsupported"] = "Loaded identity or source independence is unverified."
    if locations:
        reasons["source_edits"] = (
            "The loaded model did not change. Review these lines because different code can produce different values tomorrow."
            if not rows and not (before["unsupported"] or after["unsupported"])
            else "Review changed source lines."
        )
    if read_edits:
        reasons["read_edits"] = "Review changed files read during loading or checking."
    if warnings:
        reasons["new_diagnostics"] = "Review new model preparation diagnostics."
    return {
        "base": commit,
        "changes": rows,
        "unsupported": unsupported,
        "source_edits": list(locations),
        "source_locations": places[:20],
        "source_locations_omitted": max(0, len(places) - 20),
        "read_edits": read_edits,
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


def preview_pair(before: Any, after: Any, limit: int = 170) -> tuple[str, str]:
    """Shorten both values around their first difference, so that it stays visible."""
    texts = (_render(before), _render(after))
    if max(map(len, texts)) <= limit:
        return texts
    pairs = enumerate(zip(*texts, strict=False))
    same = next((i for i, (a, b) in pairs if a != b), min(map(len, texts)))
    # Start at a word shortly before the difference.
    start = texts[0].rfind(" ", 0, max(0, same - 40)) + 1

    def cut(text: str) -> str:
        part = ("…" if start else "") + text[start:]
        return part if len(part) <= limit else part[: limit - 1] + "…"

    return cut(texts[0]), cut(texts[1])


def compact_review(review: dict) -> dict:
    result = dict(review)
    for section in (
        "changes",
        "unsupported",
        "source_edits",
        "read_edits",
        "new_diagnostics",
        "affected_actions",
    ):
        if section == "affected_actions" and section not in review:
            continue
        values = review.get(section, [])
        if section == "changes":
            pairs = [preview_pair(item["before"], item["after"]) for item in values[:5]]
            previews = [
                {
                    **item,
                    "id": item["id"][:170],
                    "component": item["component"][:170],
                    **({"field": item["field"][:170]} if "field" in item else {}),
                    "before": before,
                    "after": after,
                }
                for item, (before, after) in zip(values[:5], pairs, strict=True)
            ]
        elif section == "affected_actions":
            previews = [item[:170] for item in values[:5]]
        else:
            previews = [preview(item) for item in values[:3]]
        result[section] = {
            "count": len(values),
            "examples": previews,
            "omitted": len(values) - len(previews),
        }
    if inventory := review.get("rule_deletions"):
        rows = inventory["rows"]
        counts = Counter(item["status"] for item in rows)

        def deletion_preview(item: dict) -> dict:
            brief = {
                key: value[:170] if isinstance(value, str) else value
                for key, value in item.items()
                if key != "first_failure"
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
        stage = review["example_trials"]
        pending_status = "interrupted" if stage["status"] == "interrupted" else "untested"
        counts[pending_status] += stage["pending"]
        result["rule_deletions"] = {
            "status": inventory["status"],
            "counts": dict(counts),
            "examples": examples,
            "detected_examples": detected,
            "omitted": len(rows) - len(examples) - len(detected),
        }
    return result


def edited_actions(rows: list[dict], before: dict, after: dict) -> set[str]:
    """Changed actions, and actions that changed or removed examples execute."""

    def actions(value: Any) -> set[str]:
        if isinstance(value, dict):
            return set().union(*map(actions, value.values()))
        if not isinstance(value, (list, tuple)):
            return set()
        if len(value) == 2 and value[0] == "ref" and str(value[1]).startswith("Action:"):
            return {value[1].split(":", 1)[1]}
        return set().union(*map(actions, value))

    found = set()
    for key in {r["id"] for r in rows if r["change"] != "added" or r["id"].startswith("Action:")}:
        kind, _, name = key.partition(":")
        if kind == "Action":
            found.add(name)
        elif kind in ("scenarios", "flows"):
            found |= actions(before["records"].get(key)) | actions(after["records"].get(key))
    return found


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


def review_current(payload: dict, observation: Observation) -> ValidationResult:
    from time import monotonic

    from analint.example_trials import prepare_example_trials, replay_example_trials
    from analint.property_trials import (
        finish_deletion_trials,
        record_property_baseline,
        replay_property_trials,
    )
    from analint.validator.engine import _validate_prepared, prepare_model
    from analint.validator.run_budget import current_budget, run_bounded
    from analint.validator.selection import SelectionError, select_checks

    def check() -> ValidationResult:
        timer = current_budget.get()
        assert timer is not None
        path = payload["entry"]
        observation.active = True
        prepared = prepare_model(payload["path"])
        observation.active = False
        timer.result.structural_findings = prepared.structural_findings
        timer.result.load_errors = [str(error) for error in prepared.load_errors]
        if prepared.spec is not None:
            timer.result.spec_id = prepared.spec.id
            timer.result.spec_name = prepared.spec.name
        options: dict[str, Any] = {**payload["options"], "write_lock": False}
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
        observation.active = True
        started = monotonic()
        result = _validate_prepared(prepared, **options)
        check_seconds = monotonic() - started
        observation.active = False
        observation.finish(after, prepared)
        after["diagnostics"] = diagnostics(result, root)
        timer.result = result
        current_passed = result.is_successful
        result.change_review = {
            "base": commit,
            "open_reasons": {"pending": "Historical comparison unfinished."},
        }
        checkpoint(Path(payload["directory"]), result)
        timer.stage, timer.backend = "history", None
        timer.focus("historical model")
        before = historical_snapshot(
            root,
            entry,
            commit,
            Path(payload["directory"]),
            timer.until,
            after,
            options if current_passed and not after["source_reasons"] else None,
        )
        observation.reasons.update(after["source_reasons"])
        observation.finish(after, prepared, set(before["reads"]))
        timer.stage = "comparison"
        timer.focus("loaded comparison")
        report = compare(before, after, commit)
        result.change_review = report
        if not report["open_reasons"]:
            return result
        if report["changes"] and current_passed:
            report["current_checks"] = "No current check failed because of these changes."
        if not report["changes"] and not before["unsupported"] and not after["unsupported"]:
            return result
        spec = prepared.spec
        affected = edited_actions(report["changes"], before, after)
        if before["unsupported"] or after["unsupported"] or prepared.has_structural_errors:
            affected = {a.id for a in spec.actions}
            report["trial_scope"] = "all_current_actions"
        else:
            include_action_dependents(spec, affected)
            report["trial_scope"] = "loaded_action_changes"
        ids = sorted(affected & {a.id for a in spec.actions})
        report["affected_actions"] = ids
        if not ids:
            return result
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
            check_seconds=check_seconds,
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
