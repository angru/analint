"""One local deletion, direct example replay and bounded counterexamples."""

import json
import subprocess
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from analint import Action, Assert, Entity, Field, Flow, Invariant, Refused, Set, Spec
from analint.cli import app
from analint.mutation import experiment


class Door(Entity):
    locked: bool = Field(default=False)
    open: bool = Field(default=False)


def test_one_use_at_a_time_replays_chains_and_preserves_loaded_objects():
    guard = Door.locked == False  # noqa: E712
    lock = Action(id="lock", effect=[Set(Door.locked, True)])
    enter = Action(id="enter", pre=[guard], effect=[Set(Door.open, True)])
    exit_door = Action(id="exit", pre=[guard])
    happy = Flow(id="happy", given=[Door()], steps=[enter])
    refused = Flow(id="denied", given=[Door(locked=True)], steps=[Refused(exit_door)])
    spec = Spec(id="s", name="S", actions=[lock, enter, exit_door], flows=[happy, refused])
    report = experiment(spec, [enter], 1, 100)
    assert report["total"] == 2
    rejection, effect = report["review"]
    assert rejection["flow"] == {
        "given_from": "happy",
        "given_kind": "flow",
        "actions": ["lock", "enter"],
        "expected": "refused",
    }
    assert effect["flow"] == {
        "given_from": "happy",
        "given_kind": "flow",
        "actions": ["enter"],
        "expected": "Door.open == True",
    }
    assert happy.steps[0] is enter and enter.pre[0] is guard and exit_door.pre[0] is guard
    assert not happy.given[0].open
    happy.steps.append(Assert(Door.open))
    refused.steps.append(Refused(enter))
    covered = experiment(spec, [enter], 1, 100)
    assert covered["detected"] == {"enter.pre.0": "denied", "enter.effect.0": "happy"}
    assert not covered["review"]


def test_pre_state_limits_and_no_solver_are_not_equivalence(monkeypatch):
    monkeypatch.setattr("analint.mutation.find_spec", lambda _: None)
    lock = Action(id="lock", effect=[Set(Door.locked, True)])
    enter = Action(id="enter", pre=[Door.locked == False])  # noqa: E712
    happy = Flow(id="happy", given=[Door()], steps=[enter])
    spec = Spec(id="s", name="S", actions=[lock, enter], flows=[happy])
    for depth, states in [(0, 100), (1, 1)]:
        report = experiment(spec, [enter], depth, states)
        assert report["review"][0]["status"] == "unknown"
    spec.invariants.append(Invariant(Door.locked == False, id="unlocked"))  # noqa: E712
    assert experiment(spec, [enter], 1, 100)["review"][0]["status"] == "unknown"


def test_failed_original_is_not_credited():
    enter = Action(id="enter", effect=[Set(Door.open, True)])
    broken = Flow(id="broken", given=[Door()], steps=[Refused(enter)])
    spec = Spec(id="s", name="S", actions=[enter], flows=[broken])
    assert "broken" in experiment(spec, [enter], 1, 100)["error"]


def test_compare_accepted_transitions_without_exploration_filters():
    pytest.importorskip("z3")

    class Number(Entity):
        n: int = Field(default=1)
        divisor: int = Field(default=-2)

    action = Action(
        id="divide",
        pre=[Number.n // Number.divisor == -1, Number.n == Number.n],
        explore_pre=[Number.n == 1, Number.divisor == -2],
        effect=[Set(Number.n, Number.n)],
    )
    spec = Spec(id="s", name="S", actions=[action], explore_states=[Number.n == 1])
    report = experiment(spec, [action], 1, 100)
    assert report["same_transition"] == 2
    assert [(row["id"], row["status"]) for row in report["review"]] == [
        ("divide.pre.0", "different")
    ]


def test_survivor_detected_by_property():
    lock = Action(id="lock", pre=[Door.locked], effect=[Set(Door.locked, True)])
    invariant = Invariant(Door.locked == False, id="unlocked")  # noqa: E712
    spec = Spec(id="s", name="S", actions=[lock], invariants=[invariant])
    assert "lock.pre.0" in {r["id"] for r in experiment(spec, [lock], 1, 100)["review"]}
    report = experiment(spec, [lock], 1, 100, properties=True)
    assert report["detected"]["lock.pre.0"] == "property check"


def _invoke(path, *args, code=0):
    result = CliRunner().invoke(app, ["mutate", "-p", str(path), *args])
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def test_change_to_shared_helper_selects_only_consumers(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path,
            check=True,
        )

    git("init", "-b", "main")
    entry = tmp_path / "spec.py"
    source = dedent("""\
        from analint import Action, Entity, Field, Flow, Set, Spec
        class Switch(Entity):
            on: bool = Field(default=False)
        allowed = Switch.on == True
        toggle = Action(effect=[Set(Switch.on, True)])
        press = Action(pre=allowed)
        click = Action(pre=allowed)
        demo = Flow(given=[Switch()], steps=[press])
        spec = Spec(id='s', name='S', actions=[press, click, toggle], flows=[demo])
    """)
    entry.write_text(source)
    git("add", "spec.py")
    git("commit", "-m", "baseline", "--no-gpg-sign")
    entry.write_text(source.replace("== True", "== False"))
    report = json.loads(_invoke(entry, "--base", "main", "-f", "json"))
    assert report["actions"] == ["press", "click"]
    assert report["review"][0]["source"] == {"id": "spec.py:press", "line": 6}
    assert "toggle -> press (refused)" in _invoke(entry, "--action", "press")
    assert "Unknown action" in _invoke(entry, "--action", "oops", code=1)
    _invoke(entry, "--base", "main", "--action", "press", code=2)
    patch = tmp_path / "more.py"
    patch.write_text(report["review"][0]["flow"]["python"])
    replay = json.loads(_invoke(entry, "--action", "press", "--what-if", str(patch), "-f", "json"))
    assert replay["detected"] == {"press.pre.0": "probe"}
    patch.write_text(
        "from analint_spec import Switch, press\n"
        "from analint import Scenario, Expect\n"
        "deny = Scenario(action=press, given=[Switch(on=True)], expected=Expect.FAIL)\n"
    )
    report = json.loads(_invoke(entry, "--action", "press", "--what-if", str(patch), "-f", "json"))
    assert report["detected"] == {"press.pre.0": "deny"}
    assert not report["review"]
    patch.write_text("broken !\n")
    assert "more.py" in _invoke(entry, "--action", "press", "--what-if", str(patch), code=3)


def test_family_effect_hypothesis_round_trip(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        dedent("""\
        from analint import Action, Entity, Field, Flow, Param, Set, Spec
        class Volume(Entity):
            level: int = Field(default=0)
        amount = Param("amount", 1, 2)
        adjust = Action(params=[amount], effect=[Set(Volume.level, amount)])
        demo = Flow(given=[Volume()], steps=[adjust.bind(amount=1)])
        spec = Spec(id="s", name="S", actions=[adjust], flows=[demo])
    """)
    )
    report = json.loads(_invoke(entry, "--action", "adjust", "-f", "json"))
    assert report["total"] == 2
    first, second = report["review"]
    assert first["source"]["id"] == "spec.py:adjust"
    assert "adjust.bind(amount=1)" in first["flow"]["python"]
    patch = tmp_path / "case.py"
    patch.write_text(first["flow"]["python"])
    replay = json.loads(_invoke(entry, "--action", "adjust", "--what-if", str(patch), "-f", "json"))
    assert replay["detected"] == {first["id"]: "probe"}
    assert [r["id"] for r in replay["review"]] == [second["id"]]


def test_presence_changes_replay_even_without_symbolic_scope_support():
    from analint import Absent, Create, Delete, Scope

    doors = Scope(Door, keys=["front"], id="doors")
    slot = doors["front"]
    install = Action(id="install", effect=[Create(slot)])
    remove = Action(id="remove", effect=[Delete(slot)])
    start = Flow(id="installed", given=[Absent(slot)], steps=[install])
    end = Flow(id="removed", given=[slot()], steps=[remove])
    spec = Spec(id="s", name="S", actions=[install, remove], flows=[start, end])
    report = experiment(spec, spec.actions, 0, 10)
    assert [row["status"] for row in report["review"]] == ["witness", "witness"]


def _baseline(tmp_path, before, after):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path,
            check=True,
        )

    git("init", "-b", "main")
    entry = tmp_path / "spec.py"
    entry.write_text("raise RuntimeError('never execute base')\n" + dedent(before))
    git("add", "*.py")
    git("commit", "-m", "baseline", "--no-gpg-sign")
    entry.write_text(dedent(after))
    return entry


_GATES = """\
    from enum import StrEnum
    from analint import Action, Entity, Field, Set, Spec
    class Door(Entity):
        n: int = Field(default=1)
        used: bool = False
    limit = 3
    common = [Door.n > 0, Door.n < limit]
    gates = (*common, Door.n != 2)
    enter = Action(pre=[*gates, Door.n != 4], effect=[Set(Door.used, True)])
    leave = Action(pre=[Door.n != 5, *common])
    spec = Spec(id="s", name="S", actions=[enter, leave])
"""


def _selected(entry):
    report = json.loads(_invoke(entry, "--base", "main", "-f", "json"))
    return (
        set(report["same_transition_ids"])
        | {r["id"] for r in report["review"]}
        | set(report["detected"])
    )


def test_unpacking_unchanged_rules_and_writes_is_a_refactor(tmp_path):
    old = _GATES.replace("*gates", "Door.n > 0, Door.n < limit, Door.n != 2")
    new = _GATES.replace("enter =", "writes = [Set(Door.used, True)]\n    enter =").replace(
        "effect=[Set(Door.used, True)]", "effect=[*writes]"
    )
    assert _selected(_baseline(tmp_path, old, new)) == set()


@pytest.mark.parametrize(
    ("old", "new", "indices"),
    [
        ("limit = 3", "limit = 4", (1, 2)),
        ("Door.n > 0", "Door.n > 1", (0, 1)),
        ("common = [", "common = [Door.n != 6, ", (0, 1)),
    ],
)
def test_shared_guard_selected_in_each_consumer(tmp_path, old, new, indices):
    entry = _baseline(tmp_path, _GATES, _GATES.replace(old, new))
    assert _selected(entry) == {f"enter.pre.{indices[0]}", f"leave.pre.{indices[1]}"}


def test_imported_guard_keeps_dependencies_from_its_own_module(tmp_path):
    rules = tmp_path / "door_guards.py"
    source, _ = dedent(_GATES).split("enter =")
    rules.write_text(source)
    entry_source = """
        from analint import Action, Spec
        from door_guards import Door, gates as shared
        import door_guards as rules
        limit = 10
        enter = Action(pre=[*shared, Door.n < limit])
        leave = Action(pre=[Door.n > 0, *rules.common])
        spec = Spec(id="s", name="S", actions=[enter, leave])
    """
    entry = _baseline(tmp_path, entry_source, entry_source)
    rules.write_text(source.replace("limit = 3", "limit = 4"))
    assert _selected(entry) == {"enter.pre.1", "leave.pre.2"}


def test_unpacking_a_destructured_list_is_opaque(tmp_path):
    source = _GATES.replace(
        "common = [Door.n > 0, Door.n < limit]",
        "common, other = [[Door.n > 0, Door.n < limit], []]",
    )
    entry = _baseline(tmp_path, source, source.replace("limit = 3", "limit = 4"))
    assert len(_selected(entry)) == 7


@pytest.mark.parametrize(
    "operation", ["common.reverse()", "common[0] = Door.n > 2", "common += [Door.n > 3]"]
)
def test_in_place_edits_prevent_guessing_indices(tmp_path, operation):
    source = _GATES.replace("gates =", f"{operation}\n    gates =")
    entry = _baseline(tmp_path, source, source.replace("limit = 3", "limit = 4"))
    assert len(_selected(entry)) == (9 if "+=" in operation else 7)


@pytest.mark.parametrize(
    "change",
    [
        "if True:\n    common.reverse()",
        "for _ in range(1):\n    common.reverse()",
        "def reorder(items):\n    items.reverse()\nreorder(common)",
        "alias = common\nalias.reverse()",
        "common[0], common[1] = common[1], common[0]",
    ],
)
def test_indirect_reordering_cannot_hide_a_changed_guard(tmp_path, change):
    source = dedent(_GATES).replace("gates =", change + "\ngates =")
    entry = _baseline(tmp_path, source, source.replace("limit = 3", "limit = 4"))
    assert _selected(entry) == {
        f"{action}.pre.{i}" for action, count in (("enter", 4), ("leave", 3)) for i in range(count)
    }


@pytest.mark.parametrize(
    "access", ["from shared_gate import common as gates", "import shared_gate as g"]
)
def test_foreign_mutation_invalidates_literal_indices(tmp_path, access):
    shared = tmp_path / "shared_gate.py"
    source, _ = dedent(_GATES).split("gates =")
    shared.write_text(source)
    target = "gates" if access.startswith("from") else "g.common"
    main = f"""from analint import Action, Spec
{access}
{target}.reverse()
enter = Action(pre=[*{target}])
spec = Spec(id="s", name="S", actions=[enter])
"""
    entry = _baseline(tmp_path, main, main)
    shared.write_text(source.replace("limit = 3", "limit = 4"))
    assert _selected(entry) == {"enter.pre.0", "enter.pre.1"}


def test_statement_only_edit_is_visible_even_without_a_declaration_change(tmp_path):
    source = dedent(_GATES).replace(
        "gates =", "alias = common\nif True:\n    alias.reverse()\ngates ="
    )
    entry = _baseline(tmp_path, source, source.replace("alias.reverse()", "alias[0] = Door.n > 2"))
    for opts in ([], ["--full"]):
        report = json.loads(_invoke(entry, "--base", "main", *opts, "-f", "json"))
        # _baseline also removes the guard that prevents executing the Git version.
        assert report["statement_review"] == [{"path": "spec.py", "before": [1, 10], "after": [9]}]
    assert "Changed statements" in _invoke(entry, "--base", "main")


def test_dynamic_unpacking_reviews_entire_changed_part(tmp_path):
    source = _GATES.replace(
        "common = [Door.n > 0, Door.n < limit]", "common = [Door.n < n for n in (2, limit)]"
    )
    entry = _baseline(tmp_path, source, source.replace("limit = 3", "limit = 4"))
    assert _selected(entry) == {
        f"{a}.pre.{i}" for a, count in (("enter", 4), ("leave", 3)) for i in range(count)
    }


_COLOR = _GATES.replace(
    "class Door", 'class Color(StrEnum):\n        RED = "red"\n    class Door'
).replace("used: bool", "color: Color = Color.RED\n        used: bool")


def test_new_type_only_used_in_new_field_does_not_change_other_rules(tmp_path):
    assert _selected(_baseline(tmp_path, _GATES, _COLOR)) == set()


def test_existing_enum_dependency_still_reaches_consumers(tmp_path):
    source = _COLOR.replace(
        "used: bool", "expected: Color = Color.RED\n        used: bool"
    ).replace("Door.n != 4", "Door.color == Door.expected")
    entry = _baseline(tmp_path, source, source.replace('"red"', '"ruby"'))
    assert "enter.pre.3" in _selected(entry)


def test_base_filters_by_item_preserving_indirect_changes_and_duplicates(tmp_path):
    source = """\
        from analint import Action, Entity, Field, Set, Spec
        class Meter(Entity):
            value: int = Field(default=1)
        limit = 3
        allowed = Meter.value < limit
        edit = Action(pre=[allowed, Meter.value > 0], effect=[Set(Meter.value, 1)])
        read = Action(pre=[Meter.value > 0])
        spec = Spec(id="s", name="S", actions=[edit,read])
    """
    new = source.replace("limit = 3", "limit = 4").replace(
        "allowed, Meter.value > 0", "Meter.value > 0, allowed, Meter.value > 0"
    )
    entry = _baseline(tmp_path, source, new)
    report = json.loads(_invoke(entry, "--base", "main", "-f", "json"))
    assert report["total"] == 2
    assert {r["id"] for r in report["review"]} | set(report["same_transition_ids"]) == {
        "edit.pre.1",
        "edit.pre.2",
    }
    assert json.loads(_invoke(entry, "--base", "main", "--full", "-f", "json"))["total"] == 4


def test_shared_writes_and_unrelated_uses_of_a_changed_class(tmp_path):
    source = """\
        from analint import Action, Entity, Field, Set, Spec
        class Meter(Entity):
            value: int = Field(default=1)
        writes = [Set(Meter.value, 0)]
        clear = Action(pre=[Meter.value > 0], effect=writes)
        reset = Action(effect=[*writes])
        read = Action(pre=[Meter.value == 1])
        spec = Spec(id="s", name="S", actions=[clear,reset,read])
    """
    new = source.replace("value: int", "used: bool = False\n            value: int").replace(
        "writes = [", "writes = [Set(Meter.used, True), "
    )
    entry = _baseline(tmp_path, source, new)
    report = json.loads(_invoke(entry, "--base", "main", "-f", "json"))
    assert report["actions"] == ["clear", "reset"]
    assert report["total"] == 2
    assert [r["id"] for r in report["review"]] == ["clear.effect.0", "reset.effect.0"]
    full = json.loads(_invoke(entry, "--base", "main", "--full", "-f", "json"))
    assert full["total"] == 6


def test_unchanged_extracted_expression_and_changed_factory_item(tmp_path):
    source = """\
        from analint import Action, Entity, Field, Set, Spec
        class Meter(Entity):
            value: int = Field(default=1)
        def pair(x):
            first = Action(pre=[x > 0])
            second = Action(pre=[x > 0, x < 2], effect=[Set(x, 0)])
            return first, second
        a, b = pair(Meter.value)
        spec = Spec(id="s", name="S", actions=[a,b])
    """
    new = (
        source.replace(
            "def pair(x):", "def positive(v):\n            return v > 0\n        def pair(x):"
        )
        .replace("x > 0", "positive(x)")
        .replace("x < 2", "x < 3")
    )
    entry = _baseline(tmp_path, source, new)
    report = json.loads(_invoke(entry, "--base", "main", "-f", "json"))
    assert report["actions"] == ["b"]
    assert report["total"] == 1 and report["review"][0]["id"] == "b.pre.1"


def test_replay_from_scenario_and_unrelated_flow(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        dedent("""\
        from analint import Action, Entity, Field, Scenario, Flow, Spec, Set
        class Meter(Entity):
            value: int = Field(default=1)
        edit = Action(pre=[Meter.value > 0], effect=[Set(Meter.value, 3)])
        other = Action(pre=[Meter.value == 0])
        empty = Flow(given=[Meter(value=0)], steps=[other])
        positive = Scenario(action=edit, given=[Meter()])
        spec = Spec(id="s", name="S", actions=[edit, other], scenarios=[positive], flows=[empty])
    """)
    )
    report = json.loads(_invoke(entry, "--action", "edit", "-f", "json"))
    refusal, effect = [r["flow"] for r in report["review"]]
    assert (refusal["given_kind"], refusal["given_from"]) == ("flow", "empty")
    assert (effect["given_kind"], effect["given_from"]) == ("scenario", "positive")
    patch = tmp_path / "case.py"
    patch.write_text(effect["python"])
    replay = json.loads(_invoke(entry, "--action", "edit", "--what-if", str(patch), "-f", "json"))
    assert replay["detected"] == {"edit.effect.0": "probe"}


def test_property_timeout_keeps_variant_visible_and_continues(monkeypatch):
    import signal
    import time

    from analint.reporter.base import ValidationResult

    if not hasattr(signal, "setitimer"):
        pytest.skip("POSIX deadlines")
    monkeypatch.setattr("analint.mutation.find_spec", lambda _: None)
    calls = []

    def check(model, **kwargs):
        calls.append(len(model.actions[0].pre))
        if len(calls) == 2:
            time.sleep(2)
            pytest.fail("deadline did not interrupt the variant")
        return ValidationResult("s", "S")

    monkeypatch.setattr("analint.mutation.validate_spec", check)
    action = Action(id="try", pre=[Door.locked, Door.open])
    spec = Spec(id="s", name="S", actions=[action])
    report = experiment(spec, [action], 0, 1, properties=True, property_timeout=0.05)
    assert calls == [2, 1, 1]
    first, second = report["review"]
    assert first["properties"] == "INCONCLUSIVE" and first["property_timeout"] == 0.05
    assert second["properties"] == "PASS"
    assert not report["detected"]


def test_generated_action_and_fixture_use_registered_ids(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        dedent("""\
        from analint import Action, Entity, Field, Scenario, Set, Spec
        class Meter(Entity):
            value: int = Field(default=1)
        edits = [Action(id="edit", effect=[Set(Meter.value, 3)])]
        cases = [Scenario(id="sample", action=edits[0], given=[Meter()])]
        spec = Spec(id="s", name="S", actions=edits, scenarios=cases)
    """)
    )
    report = json.loads(_invoke(entry, "--action", "edit", "-f", "json"))
    probe = report["review"][0]["flow"]["python"]
    patch = tmp_path / "case.py"
    patch.write_text(probe)
    replay = json.loads(_invoke(entry, "--action", "edit", "--what-if", str(patch), "-f", "json"))
    assert replay["detected"] == {"edit.effect.0": "probe"}
