"""Single-rule variants and example replay shared by mutation and change review."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

from analint.models.action import Action
from analint.models.conditional import _If
from analint.models.effect import Add, Create, Set, Subtract
from analint.models.expr import _BinaryExpr
from analint.models.flow import Flow, Refused, step_action
from analint.models.predicate import Predicate, _And, _Implies, _Not, _Or
from analint.models.quantifier import _Max, _Min, _Sum
from analint.models.root import Spec
from analint.models.scenario import Scenario
from analint.query import _effect_str
from analint.reporter.base import ValidationResult
from analint.validator.flow_runner import run_flow
from analint.validator.run_budget import current_budget
from analint.validator.scenario_runner import run_scenario
from analint.validator.structural import _describe, _describe_operand


@dataclass
class Trial:
    action: Action
    variant: Action
    part: str
    index: int
    rule: str
    path: str = ""

    @property
    def id(self) -> str:
        return deletion_id(self.action.id, self.part, self.index, self.path)

    def substitute(self, flow: Flow) -> Flow:
        steps = list(flow.steps)
        for i, entry in enumerate(steps):
            if step_action(entry) is self.action:
                steps[i] = Refused(self.variant) if isinstance(entry, Refused) else self.variant
        return replace(flow, steps=steps)


def deletion_id(action_id: str, part: str, index: int, path: str = "") -> str:
    return f"{action_id}.{part}.{index}" + (f".{path}" if path else "")


def occurrence(row: dict) -> tuple[str, str, int, str]:
    return row["action_id"], row["component"], row["index"], row.get("path", "")


def _nested_paths(predicate: Predicate, prefix: str = "") -> Iterator[str]:
    if isinstance(predicate, (_And, _Or)):
        for index, child in enumerate(predicate.exprs):
            path = f"{prefix}exprs.{index}"
            if len(predicate.exprs) >= 2:
                yield path
            yield from _nested_paths(child, path + ".")
    elif isinstance(predicate, _Not):
        yield from _nested_paths(predicate.expr, prefix + "expr.")
    elif isinstance(predicate, _Implies):
        yield from _nested_paths(predicate.left, prefix + "left.")
        yield from _nested_paths(predicate.right, prefix + "right.")


def _conditional_paths(operand: Any, prefix: str) -> Iterator[str]:
    if isinstance(operand, _If):
        yield f"{prefix}.then_value"
        yield f"{prefix}.else_value"
        yield from _conditional_paths(operand.then_value, f"{prefix}.then_value")
        yield from _conditional_paths(operand.else_value, f"{prefix}.else_value")
    elif isinstance(operand, _BinaryExpr):
        yield from _conditional_paths(operand.left, f"{prefix}.left")
        yield from _conditional_paths(operand.right, f"{prefix}.right")
    elif isinstance(operand, (_Sum, _Min, _Max)):
        yield from _conditional_paths(operand.operand, f"{prefix}.operand")


def _trial_occurrences(action: Action) -> Iterator[tuple[str, int, str]]:
    for index, predicate in enumerate(action.pre):
        yield "pre", index, ""
        for path in _nested_paths(predicate):
            yield "pre", index, path
    for index, effect in enumerate(action.effect):
        yield "effect", index, ""
        if isinstance(effect, Set):
            operands = [("value", effect.value)]
        elif isinstance(effect, (Add, Subtract)):
            operands = [("amount", effect.amount)]
        elif isinstance(effect, Create):
            operands = [(f"fields.{name}", value) for name, value in effect.fields.items()]
        else:
            continue
        for prefix, operand in operands:
            for path in _conditional_paths(operand, prefix):
                yield "effect", index, path


def _remove_operand(predicate: Predicate, path: list[str]) -> tuple[Predicate, Predicate]:
    """Return a copied expression path and the original removed operand."""
    field, *remaining = path
    if isinstance(predicate, (_And, _Or)):
        index = int(remaining[0])
        children = list(predicate.exprs)
        if len(remaining) == 1:
            removed = children.pop(index)
        else:
            children[index], removed = _remove_operand(children[index], remaining[1:])
        return replace(predicate, exprs=children), removed
    assert isinstance(predicate, (_Not, _Implies))
    child, removed = _remove_operand(getattr(predicate, field), remaining)
    return replace(predicate, **{field: child}), removed


def _replace_branch(operand: Any, path: list[str]) -> tuple[Any, str]:
    field, *remaining = path
    original = getattr(operand, field)
    if remaining:
        replacement, rule = _replace_branch(original, remaining)
    else:
        assert isinstance(operand, _If)
        replacement = operand.else_value if field == "then_value" else operand.then_value
        rule = f"Replace {_describe_operand(original)} with {_describe_operand(replacement)}"
    return replace(operand, **{field: replacement}), rule


def deletion_trial(action: Action, part: str, index: int, path: str = "") -> Trial:
    if path and part == "pre":
        replacement, removed = _remove_operand(action.pre[index], path.split("."))
        pre = list(action.pre)
        pre[index] = replacement
        variant = action.model_copy(update={"pre": pre})
        return Trial(action, variant, part, index, _describe(removed), path)
    if path:
        effects = list(action.effect)
        effect = effects[index]
        field, *remaining = path.split(".")
        if isinstance(effect, Create):
            name, *remaining = remaining
            value, rule = _replace_branch(effect.fields[name], remaining)
            effects[index] = Create(effect.target, **(effect.fields | {name: value}))
        else:
            assert isinstance(effect, (Set, Add, Subtract))
            value, rule = _replace_branch(getattr(effect, field), remaining)
            effects[index] = replace(effect, **{field: value})
        variant = action.model_copy(update={"effect": effects})
        return Trial(action, variant, part, index, rule, path)
    items = getattr(action, part)
    variant = action.model_copy(update={part: items[:index] + items[index + 1 :]})
    rule = _describe(items[index]) if part == "pre" else _effect_str(items[index])
    return Trial(action, variant, part, index, rule)


def relevant_examples(spec: Spec, action: Action) -> list[Scenario | Flow]:
    examples: list[Scenario | Flow] = [s for s in spec.scenarios if s.action is action]
    examples.extend(f for f in spec.flows if any(step_action(e) is action for e in f.steps))
    return examples


def first_failure(
    spec: Spec, examples: list[Scenario | Flow], trial: Trial | None = None
) -> Scenario | Flow | None:
    timer = current_budget.get()
    for example in examples:
        if timer is not None:
            timer.poll()
        if isinstance(example, Flow):
            result = run_flow(trial.substitute(example) if trial else example, spec)
        else:
            case = example.model_copy(update={"action": trial.variant}) if trial else example
            result = run_scenario(case, spec)
        if timer is not None:
            timer.poll()
        if not result.passed:
            return example
    return None


def review_actions(spec: Spec, ids: list[str]) -> list[Action]:
    wanted = set(ids)
    return sorted((a for a in spec.actions if a.id in wanted), key=lambda a: a.id)


def prepare_example_trials(spec: Spec, ids: list[str]) -> dict:
    total = sum(1 for a in review_actions(spec, ids) for _ in _trial_occurrences(a))
    return {"status": "not_run", "total": total, "pending": total}


def example_skip_reason(spec: Spec, result: ValidationResult, *, valid: bool) -> str | None:
    if not valid:
        return "Invalid model structure."
    if (
        len(result.scenario_results) != len(spec.scenarios)
        or len(result.flow_results) != len(spec.flows)
        or any(not item.passed for item in (*result.scenario_results, *result.flow_results))
    ):
        return "Original examples failed or did not complete."
    return None


def example_outcome(spec: Spec, examples: list[Scenario | Flow], trial: Trial) -> dict:
    failed = first_failure(spec, examples, trial)
    if failed is None:
        return {"status": "missed" if examples else "untested"}
    return {
        "status": "detected",
        "first_failure": {
            "kind": "flow" if isinstance(failed, Flow) else "scenario",
            "id": failed.id,
        },
    }


def trial_status(row: dict) -> str:
    """Classify an occurrence from its replay evidence."""
    example, prop = row.get("example_status"), row.get("property_status")
    if row.get("first_failure") and (
        (example == "detected" and prop == "not_needed")
        or (example in ("missed", "untested") and prop == "detected")
    ):
        return "detected"
    if example in ("missed", "untested") and prop in ("passed", "no_obligations"):
        return "missed"
    return "unresolved"


def record_example_outcome(row: dict, outcome: dict) -> None:
    status = outcome.pop("status")
    row.update(
        example_status=status,
        property_status="not_needed" if status == "detected" else "pending",
        **outcome,
    )
    row["status"] = trial_status(row)


def replay_example_trials(
    spec: Spec, result: ValidationResult, sources: dict[str, dict], *, valid: bool
) -> None:
    """Reuse the completed baseline and record each trial only after replay finishes."""
    assert result.change_review is not None and result.never_fired_scope is not None
    section = result.change_review["example_trials"]
    rows = result.change_review["rule_deletions"]["rows"]
    if reason := example_skip_reason(spec, result, valid=valid):
        section.update(status="skipped", reason=reason)
        return

    timer = current_budget.get()
    if timer is not None:
        timer.stage = "example_trials"
        timer.backend = "stock"
        timer.focus("example trials")
        timer.poll()
    section["status"] = "running"
    for action in review_actions(spec, result.never_fired_scope["actions"]):
        examples = relevant_examples(spec, action)
        for part, index, path in _trial_occurrences(action):
            if timer is not None:
                timer.focus(f"action:{deletion_id(action.id, part, index, path)}")
                timer.poll()
            trial = deletion_trial(action, part, index, path)
            outcome = example_outcome(spec, examples, trial)
            row = {
                "action_id": action.id,
                "component": part,
                "index": index,
                "rule": trial.rule,
                "source": sources.get(action.id),
            }
            record_example_outcome(row, outcome)
            if path:
                row["path"] = path
            if timer is not None:
                timer.poll()
            rows.append(row)
    section["pending"] = section["total"] - len(rows)
    section["status"] = "completed"
