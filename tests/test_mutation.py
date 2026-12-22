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
        "actions": ["lock", "enter"],
        "expected": "refused",
    }
    assert effect["flow"] == {
        "given_from": "happy",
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
