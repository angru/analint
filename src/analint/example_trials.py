"""Single-rule deletions and example replay shared by mutation and change review."""

from __future__ import annotations

from dataclasses import dataclass, replace

from analint.models.action import Action
from analint.models.flow import Flow, Refused, step_action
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

    @property
    def id(self) -> str:
        return f"{self.action.id}.{self.part}.{self.index}"

    def substitute(self, flow: Flow) -> Flow:
        steps = list(flow.steps)
        for i, entry in enumerate(steps):
            if step_action(entry) is self.action:
                steps[i] = Refused(self.variant) if isinstance(entry, Refused) else self.variant
        return replace(flow, steps=steps)


def deletion_trial(action: Action, part: str, index: int) -> Trial:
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
    total = sum(len(a.pre) + len(a.effect) for a in review_actions(spec, ids))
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
        for part in ("pre", "effect"):
            for index in range(len(getattr(action, part))):
                if timer is not None:
                    timer.focus(f"action:{action.id}.{part}.{index}")
                    timer.poll()
                trial = deletion_trial(action, part, index)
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
