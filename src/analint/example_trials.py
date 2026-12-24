"""Single-rule deletions and example replay shared by mutation and change review."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace

from analint.models.action import Action
from analint.models.flow import Flow, Refused, step_action
from analint.models.predicate import Predicate, _And, _Implies, _Not, _Or
from analint.models.root import Spec
from analint.models.scenario import Scenario
from analint.query import _effect_str
from analint.reporter.base import ValidationResult
from analint.validator.flow_runner import run_flow
from analint.validator.run_budget import current_budget
from analint.validator.scenario_runner import run_scenario
from analint.validator.structural import _describe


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


def _deletion_occurrences(action: Action) -> Iterator[tuple[str, int, str]]:
    for index, predicate in enumerate(action.pre):
        yield "pre", index, ""
        for path in _nested_paths(predicate):
            yield "pre", index, path
    for index in range(len(action.effect)):
        yield "effect", index, ""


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


def deletion_trial(action: Action, part: str, index: int, path: str = "") -> Trial:
    if path:
        replacement, removed = _remove_operand(action.pre[index], path.split("."))
        pre = list(action.pre)
        pre[index] = replacement
        variant = action.model_copy(update={"pre": pre})
        return Trial(action, variant, part, index, _describe(removed), path)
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
    total = sum(1 for a in review_actions(spec, ids) for _ in _deletion_occurrences(a))
    return {"status": "not_run", "total": total, "pending": total, "rows": []}


def replay_example_trials(
    spec: Spec, result: ValidationResult, sources: dict[str, dict], *, valid: bool
) -> None:
    """Reuse the completed baseline and record each trial only after replay finishes."""
    assert result.change_review is not None and result.never_fired_scope is not None
    section = result.change_review["example_trials"]
    if not valid:
        section.update(status="skipped", reason="Invalid model structure.")
        return
    if (
        len(result.scenario_results) != len(spec.scenarios)
        or len(result.flow_results) != len(spec.flows)
        or any(not item.passed for item in (*result.scenario_results, *result.flow_results))
    ):
        section.update(status="skipped", reason="Original examples failed or did not complete.")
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
        for part, index, path in _deletion_occurrences(action):
            if timer is not None:
                timer.focus(f"action:{deletion_id(action.id, part, index, path)}")
                timer.poll()
            trial = deletion_trial(action, part, index, path)
            failed = first_failure(spec, examples, trial)
            row = {
                "action_id": action.id,
                "component": part,
                "index": index,
                "rule": trial.rule,
                "source": sources.get(action.id),
                "status": "detected"
                if failed is not None
                else "missed"
                if examples
                else "untested",
            }
            if path:
                row["path"] = path
            if failed is not None:
                row["first_failure"] = {
                    "kind": "flow" if isinstance(failed, Flow) else "scenario",
                    "id": failed.id,
                }
            if timer is not None:
                timer.poll()
            section["rows"].append(row)
            section["pending"] -= 1
    section["status"] = "completed"
