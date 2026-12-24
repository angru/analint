"""Trusted historical-rule feasibility probe.

Run: uv run --frozen python -m scripts.probe_historical_rules

Historical baseline (2026-12-24, before named integer restoration), measured
with python -B -m scripts.probe_historical_rules in the provisioned Python
3.14 environment (uv unavailable):
- Removed move guard: both approaches detect move-card/inactive-user.
- Stock deduction 1 -> 2: both detect checkout/stock with == 3, both miss < 5.
- Named deduction constant 1 -> 2: historical replay detects checkout/stock;
  the restoration inventory at that time had no row for the edit.
- Missing local revision: no historical evidence. All four positive loads use
  HEAD^, with the edited model committed at HEAD and loaded separately.
- Child startup + model preparation + JSON: 0.217-0.218 s per case (one run,
  excluding Git extraction and replay).

Roughly 80 lines of loading, canonicalization and two-node rebinding could be
reused. Compare with roughly 140 lines of literal/shape interpretation and
runtime matching (_same_value, _literal, _normalize, simple, _current,
_simple_effect), within the 1,245-line guard_restorations module. The existing
alignment, nested occurrence splicing, ambiguity handling and replay still
need equivalents or reuse. This probe selects known top-level occurrences and
checks unchanged neighbours. A general solution also needs unambiguous action
and field identity across revisions, compatible schema/enum checks, scoped and
bound references, a lossless whitelist of executable nodes, and provenance for
source reporting. Cache canonicalization is sufficient here but need not be
reversible in general. No general equivalence is established.

Recommendation: keep the current interpreter and no-historical-execution promise
for now. Explore a trusted opt-in loader only if matching and rebinding can be
shared without growing the replacement beyond the interpreter it removes.
The follow-up extends the static interpreter to resolve changed, unambiguously
bound integer constants. The probe now requires parity with historical replay.
A subprocess isolates modules/classes and has a 10-second wall-time limit; it
does not sandbox Python side effects. Only run on trusted specs.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from analint.example_trials import Trial, example_outcome, first_failure, relevant_examples
from analint.guard_restorations import RESTORATION_SECTIONS
from analint.impact import _git
from analint.models.action import Action
from analint.models.effect import Subtract
from analint.models.entity import FieldDescriptor
from analint.models.predicate import _Eq
from analint.models.root import Spec
from analint.validator.engine import prepare_model
from analint.validator.exploration_cache import _canon, _PortableClasses
from analint.validator.model_memo import ModelMemo


def load(path: Path) -> Spec:
    prepared = prepare_model(path)
    if prepared.spec is None or prepared.load_errors or prepared.has_structural_errors:
        raise ValueError(
            f"Model preparation failed: {prepared.load_errors or prepared.structural_findings}"
        )
    return prepared.spec


def registered_action(spec: Spec, action_id: str) -> Action:
    (action,) = [a for a in spec.actions if a.id == action_id]
    assert not action.params and not action.family and action._bindings is None
    return action


def rules(spec: Spec, action_id: str, part: str) -> list:
    return _canon(getattr(registered_action(spec, action_id), part), _PortableClasses())


def historical_rules(
    repo: Path, revision: str, destination: Path, action_id: str, part: str
) -> tuple[str, list, float] | None:
    try:
        # Resolve exactly once; every object read below uses the resolved commit/tree.
        commit = _git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        commit = commit.decode().strip()
        destination.mkdir(parents=True, exist_ok=False)
        for entry in _git(repo, "ls-tree", "-rz", commit).split(b"\0"):
            if not entry:
                continue
            metadata, name = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            relative = Path(os.fsdecode(name))
            if mode not in (b"100644", b"100755") or kind != b"blob" or relative.suffix != ".py":
                continue
            assert not relative.is_absolute() and ".." not in relative.parts
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_git(repo, "cat-file", "blob", oid.decode()))
        start = perf_counter()
        child = subprocess.run(
            [
                sys.executable,
                "-IB",
                str(Path(__file__).resolve()),
                "--child",
                str(destination),
                action_id,
                part,
            ],
            cwd=destination,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        elapsed = perf_counter() - start
        return commit, json.loads(child.stdout), elapsed
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Historical evidence unavailable: {exc}")
        if isinstance(exc, subprocess.CalledProcessError):
            print(exc.stderr)
        return None


def restore_rule(spec: Spec, encoded: list) -> Any:
    # Deliberately only the two node shapes used by this experiment. Canonical
    # cache data is descriptive; it is not a general executable wire format.
    match encoded:
        case ["analint.models.predicate._Eq", ["field", {"c": owner}, name], bool() as value]:
            constructor = _Eq
        case ["analint.models.effect.Subtract", ["field", {"c": owner}, name], int() as value] if (
            type(value) is int
        ):
            constructor = Subtract
        case _:
            raise ValueError(f"Outside probe scope: {encoded}")
    names = _PortableClasses()
    (entity,) = [cls for cls in spec.entities if names.name(cls) == owner]
    assert all(scope.entity_cls is not entity for scope in spec.scopes)
    field = vars(entity)[name]
    assert type(field) is FieldDescriptor and field.entity_cls is entity
    restored = constructor(field, value)
    assert _canon(restored, names) == encoded
    return restored


def replay(spec: Spec, action_id: str, part: str, index: int, old: list) -> dict:
    action = registered_action(spec, action_id)
    current = rules(spec, action_id, part)
    encoded = old[index]
    assert old.count(encoded) == 1 and encoded not in current
    items = getattr(action, part)
    new_items = list(items)
    restored = restore_rule(spec, encoded)
    if part == "pre":
        assert old[:index] + old[index + 1 :] == current
        assert restored.left.field_name == "is_active" and restored.right is True
        new_items.insert(index, restored)
    else:
        assert len(old) == len(current) and old[:index] == current[:index]
        assert old[index + 1 :] == current[index + 1 :]
        assert restored.field is items[index].field and restored.field.field_name == "stock"
        assert restored.amount == 1 and items[index].amount == 2
        new_items[index] = restored
    variant = action.model_copy(update={part: new_items})
    assert _canon(getattr(variant, part), _PortableClasses()) == old
    trial = Trial(action, variant, part, index, repr(encoded))
    examples = relevant_examples(spec, action)
    with ModelMemo().activate():
        assert examples and first_failure(spec, examples) is None
        outcome = example_outcome(spec, examples, trial)
    assert getattr(action, part) is items and rules(spec, action_id, part) == current
    return outcome


def commit_edits(path: Path) -> None:
    _git(path, "add", ".")
    _git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "-c",
        "core.hooksPath=.git/no-hooks",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "Probe edit",
    )


def main() -> None:
    from tests.test_full_review_examples import (
        CASES,
        apply_edits,
        check,
        isolated_example,
        stock_check,
    )

    # Do not inherit hooks' repository/index overrides into the temporary repos.
    for key in list(os.environ):
        if key.startswith("GIT_"):
            del os.environ[key]
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    cases = {case.name: case for case in CASES}
    named_base = cases["named-constant"].edits
    named_change = (("spec.py", "ITEMS_PER_ORDER = 1", "ITEMS_PER_ORDER = 2"), *stock_check("== 3"))
    with TemporaryDirectory(dir=Path.cwd()) as temp:
        root = Path(temp)
        for name in (
            "allow-inactive-move",
            "double-stock-exact-check",
            "double-stock-weak-check",
            "change-named-constant",
        ):
            named = name == "change-named-constant"
            case = cases["double-stock-exact-check" if named else name]
            repo, env = isolated_example(root / name, case.example)
            if named:
                apply_edits(repo, named_base)
                commit_edits(repo)
            apply_edits(repo, named_change if named else case.edits)
            commit_edits(repo)
            guard = case.example == "taskboard"
            action_id, part, index = ("move_card", "pre", 0) if guard else ("checkout", "effect", 2)
            destination = root / "historical" / name / case.example
            history = historical_rules(repo, "HEAD^", destination, action_id, part)
            assert history is not None
            commit, old, seconds = history
            spec = load(repo)
            outcome = replay(spec, action_id, part, index, old)
            expected = (
                {"status": "missed"}
                if name == "double-stock-weak-check"
                else {
                    "status": "detected",
                    "first_failure": {
                        "kind": "scenario",
                        "id": "move-card/inactive-user" if guard else "checkout/stock",
                    },
                }
            )
            assert outcome == expected, outcome
            report, _ = check(repo, env, "--base", commit, "--full")
            rows = report["change_review"][RESTORATION_SECTIONS[part]]["rows"]
            (row,) = rows
            assert row["action_id"] == action_id and row["before"]["index"] == index
            assert row["target_index"] == index and row["status"] == outcome["status"]
            assert row["example_status"] == outcome["status"]
            assert row.get("first_failure") == outcome.get("first_failure")
            if named:
                assert row["definition_key"] == "spec.py:ITEMS_PER_ORDER"
                assert row["before"]["expression"] == "1" and row["after"]["expression"] == "2"
            print(
                f"{name}: {action_id}.{part}.{index}, child {seconds:.3f}s, "
                f"historical {outcome}, current {rows}"
            )
            assert all(row["passed"] for row in report["scenarios"])
        missing = root / "missing"
        assert historical_rules(repo, "missing-local-revision", missing, action_id, part) is None
        assert not missing.exists()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _, _, source, action_id, part = sys.argv
        print(json.dumps(rules(load(Path(source)), action_id, part)))
    else:
        main()
