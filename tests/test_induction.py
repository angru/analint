"""Static safety guarantees checked against independent, exhaustive stock exploration."""

import json
import random
import subprocess
import sys
import tomllib

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    Add,
    AlwaysHolds,
    Entity,
    Field,
    Initial,
    Invariant,
    Reachable,
    Set,
    Spec,
    Unreachable,
)
from analint.cli import app
from analint.validator.engine import validate, validate_spec

MODEL = """\
from analint import Action, Add, Entity, Invariant, Spec, AlwaysHolds, Unreachable, Reachable
class Counter(Entity):
    n: int = 0
tick = Action(pre=[Counter.n < 4], explore_pre=[Counter.n < 2], effect=[Add(Counter.n, 1)])
sample = Invariant(Counter.n <= 2)
safe = AlwaysHolds(Counter.n <= 4)
no_negative = Unreachable(Counter.n < 0)
live = Reachable(Counter.n == 1)
spec = Spec(id="sample",name="Counter",actions=[tick],invariants=[sample],queries=[safe,no_negative,live])
"""


@pytest.fixture
def solver():
    return pytest.importorskip("z3")


@pytest.fixture
def entry(tmp_path):
    p = tmp_path / "spec.py"
    p.write_text(MODEL)
    return p


def check(entry, *options):
    r = CliRunner().invoke(app, ["check", str(entry), "-f", "json", *options])
    assert r.exit_code == 0, (r.exception, r.output)
    return json.loads(r.stdout)


@pytest.mark.parametrize("state_limit", [False, True])
def test_limited_pass_survives_but_induction_exposes_next_step(entry, solver, state_limit):
    if state_limit:
        entry.write_text(
            MODEL.replace("explore_pre=[Counter.n < 2], ", "").replace(
                "actions=[tick]", "actions=[tick],explore_states=[Counter.n <= 2]"
            )
        )
    ordinary = check(entry)
    assert "induction" not in ordinary
    result = check(entry, "--prove", "--compact")
    assert result["verdict"] == ordinary["verdict"] == "PASS"
    rows = result["induction"]["properties"]
    assert set(rows) == {"invariant:sample", "query:safe", "query:no_negative"}
    step = rows["invariant:sample"]
    assert step["status"] == "not_proved" and step["action"] == "tick"
    assert step["before"] == {"Counter.n": 2} and step["after"] == {"Counter.n": 3}
    assert rows["query:safe"]["status"] == rows["query:no_negative"]["status"] == "proved"
    focused = check(entry, "--prove", "--only", "safe")
    assert list(focused["induction"]["properties"]) == ["query:safe"]
    terminal = CliRunner().invoke(app, ["check", str(entry), "--prove"])
    assert terminal.exit_code == 0 and "Hypothetical step" in terminal.stdout


def test_missing_solver_keeps_the_ordinary_verdict(entry, monkeypatch):
    monkeypatch.setitem(sys.modules, "z3", None)
    result = check(entry, "--prove", "--no-fast")
    assert all(
        r["status"] == "unsupported" and "analint[smt]" in r["reason"]
        for r in result["induction"]["properties"].values()
    )


def test_loss_is_reported_without_erasing_lock_or_trusting_old_proof(entry, solver):
    lock = entry.with_name("analint.lock")
    check(entry, "--prove", "--fast")
    original = lock.read_bytes()
    assert tomllib.loads(lock.read_text())["proofs"]["spec.py"] == [
        "query:no_negative",
        "query:safe",
    ]
    assert check(entry, "--locked", "--prove")["induction"]["lost"] == []
    assert lock.read_bytes() == original
    # The loader imports a given path once per process, as Python does.
    entry.write_text(MODEL.replace("Counter.n < 4", "Counter.n < 50"))

    def rerun(*args):
        return json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from analint.cli import app; app()",
                    "check",
                    str(entry),
                    "-f",
                    "json",
                    *args,
                ],
                text=True,
            )
        )

    rerun("--fast")
    assert rerun("--prove", "--only", "no_negative")["induction"]["lost"] == []
    changed = lock.read_bytes()
    report = rerun("--prove", "--locked")["induction"]
    assert report["lost"] == ["query:safe"]
    assert report["properties"]["query:safe"]["status"] == "not_proved"
    assert lock.read_bytes() == changed
    assert rerun("--prove", "--fast")["induction"]["lost"] == ["query:safe"]
    assert lock.read_bytes() == changed


class Pair(Entity):
    x: int = Field(0, ge=-3, le=3, saturate=True)
    y: int = Field(0, ge=-3, le=3, saturate=True)


def test_failed_lemma_cannot_hide_a_later_failure(solver):
    enable = Action(id="enable", effect=[Set(Pair.y, 1)])
    cross = Action(id="cross", pre=[Pair.y == 1], effect=[Set(Pair.x, 1)])
    initial = Invariant(Pair.y == 0, id="initial")
    guarded = Invariant(Pair.x == 0, id="guarded")
    spec = Spec(id="pair", name="Pair", actions=[enable, cross], invariants=[initial, guarded])
    rows = validate_spec(spec, prove=True).induction["properties"]
    assert rows["invariant:initial"]["action"] == "enable"
    assert rows["invariant:guarded"]["action"] == "cross"


def test_helper_must_hold_at_other_queries_roots(solver):
    cross = Action(id="cross", pre=[Pair.y == 1], effect=[Set(Pair.x, 1)])
    spec = Spec(
        id="pair",
        name="Pair",
        actions=[cross],
        invariants=[Invariant(Pair.y == 0, id="frozen"), Invariant(Pair.x == 0, id="guarded")],
    )
    assert all(
        r["status"] == "proved"
        for r in validate_spec(spec, prove=True).induction["properties"].values()
    )
    spec.queries.append(Reachable(Pair.x == 1, id="other", given_any=[[Pair()], [Pair(y=1)]]))
    rows = validate_spec(spec, prove=True).induction["properties"]
    assert rows["invariant:frozen"]["status"] == "not_proved"
    assert rows["invariant:guarded"]["action"] == "cross"


@pytest.mark.parametrize("focused", [False, True])
def test_query_proofs_use_local_lemmas_despite_an_unrelated_root(solver, focused):
    cross = Action(id="cross", pre=[Pair.y == 1], effect=[Set(Pair.x, 1)])
    guarded = Unreachable(Pair.x == 1, id="guarded", given=[Pair()])
    helper = AlwaysHolds(Pair.y == 0, id="frozen", initial=Initial(given=[Pair()]))
    canonical = AlwaysHolds(Pair.x == 0, id="canonical")
    other = Reachable(Pair.x == 1, id="other", given=[Pair(y=1)])
    spec = Spec(
        id="pair", name="Pair", actions=[cross], queries=[guarded, helper, canonical, other]
    )
    checks = ["guarded", "frozen", "canonical"] if focused else None
    result = validate_spec(spec, checks=checks, prove=True)
    assert result.verdict == "PASS"
    assert {k: v["status"] for k, v in result.induction["properties"].items()} == {
        "query:guarded": "proved",
        "query:frozen": "proved",
        "query:canonical": "proved",
    }
    alone = validate_spec(spec, checks=["guarded"], prove=True)
    assert alone.induction["properties"]["query:guarded"]["action"] == "cross"


def test_local_lemma_cannot_escape_to_another_query_or_invariant(solver):
    cross = Action(id="cross", pre=[Pair.y == 1], effect=[Set(Pair.x, 1)])
    spec = Spec(
        id="pair",
        name="Pair",
        actions=[cross],
        invariants=[Invariant(Pair.x == 0, id="all")],
        queries=[
            AlwaysHolds(Pair.y == 0, id="frozen"),
            AlwaysHolds(Pair.x == 0, id="local"),
            AlwaysHolds(Pair.x == 0, id="mixed", given_any=[[Pair()], [Pair(y=1)]]),
            Unreachable(Pair.y == 1, id="bad", given_any=[[Pair()], [Pair(y=1)]]),
        ],
    )
    result = validate_spec(spec, prove=True)
    rows = result.induction["properties"]
    assert rows["query:frozen"]["status"] == rows["query:local"]["status"] == "proved"
    assert rows["query:mixed"]["action"] == rows["invariant:all"]["action"] == "cross"
    assert rows["query:bad"]["root"] == "query:bad root 2"
    assert result.verdict == "FAIL"


def test_unsupported_text_writer_cannot_be_ignored(solver):
    class State(Entity):
        word: str = "ok"
        n: int = 0

    write = Action(id="write", pre=[State.word == "ok"], effect=[Set(State.n, 1)])
    spec = Spec(
        id="pair",
        name="Pair",
        actions=[write],
        entities=[State, Pair],
        invariants=[Invariant(State.n == 0, id="broken"), Invariant(Pair.x == 0, id="independent")],
    )
    rows = validate_spec(spec, prove=True).induction["properties"]
    assert rows["invariant:broken"]["status"] == "unsupported"
    assert rows["invariant:independent"]["status"] == "proved"


def test_unsupported_query_preserves_other_queries_mutual_proof(solver):
    class State(Entity):
        word: str = "ok"
        n: int = 0

    write = Action(id="write", pre=[State.word == "ok"], effect=[Set(State.n, 1)])
    cross = Action(id="cross", pre=[Pair.y == 1], effect=[Set(Pair.x, 1)])
    spec = Spec(
        id="pair",
        name="Pair",
        actions=[write, cross],
        queries=[
            AlwaysHolds(Pair.x == 0, id="guarded"),
            AlwaysHolds(Pair.y == 0, id="frozen"),
            AlwaysHolds(State.n == 0, given=[Pair(y=1)], id="text"),
        ],
    )
    rows = validate_spec(spec, prove=True).induction["properties"]
    assert rows["query:text"]["status"] == "unsupported"
    assert rows["query:guarded"]["status"] == rows["query:frozen"]["status"] == "proved"


def test_unknown_is_never_a_proof(entry, solver, monkeypatch):
    monkeypatch.setattr(solver.Solver, "check", lambda *args: solver.unknown)
    result = validate(entry, prove=True, fast=False)
    assert all(row["status"] == "not_proved" for row in result.induction["properties"].values())


def test_unbounded_variable_floor_division_uses_python_signs(solver):
    class Numbers(Entity):
        x: int = 5
        y: int = -2
        q: int = 0

    divide = Action(
        id="divide",
        pre=[Numbers.x == 5, Numbers.y == -2],
        effect=[Set(Numbers.q, Numbers.x // Numbers.y)],
    )
    spec = Spec(
        id="div",
        name="Division",
        actions=[divide],
        queries=[
            Unreachable(Numbers.q == -3, id="floor"),
            AlwaysHolds(Numbers.q >= -3, id="lower"),
        ],
    )
    rows = validate_spec(spec, prove=True).induction["properties"]
    assert rows["query:floor"]["status"] == "not_proved"
    assert rows["query:lower"]["status"] == "proved"


def test_only_induction_ignores_limits_and_leaves_the_spec_intact(solver):
    advance = Action(
        id="advance", pre=[Pair.x < 3], explore_pre=[Pair.x < 1], effect=[Add(Pair.x, 1)]
    )
    spec = Spec(
        id="counter",
        name="Counter",
        actions=[advance],
        explore_states=[Pair.x < 2],
        queries=[AlwaysHolds(Pair.x <= 1, id="small")],
    )
    result = validate_spec(spec, prove=True)
    assert result.induction["properties"]["query:small"]["status"] == "not_proved"
    assert advance.explore_pre and spec.explore_states
    assert validate_spec(spec).query_results[0].status == "PASS"
    unrestricted = spec.model_copy(
        update={"explore_states": [], "actions": [advance.model_copy(update={"explore_pre": []})]}
    )
    assert validate_spec(unrestricted).query_results[0].status == "FAIL"


def test_reachable_and_absent_slots(solver):
    from analint import Create, Present, Scope

    slots = Scope(Pair, keys=[0], initially_present=False)
    slot = slots[0]
    create = Action(id="create", effect=[Create(slot, x=1)])
    spec = Spec(
        id="slots",
        name="Slots",
        scopes=[slots],
        actions=[create],
        queries=[Unreachable(Present(slot), id="empty")],
    )
    result = validate_spec(spec, prove=True)
    assert result.query_results[0].status == "FAIL"
    assert result.induction["properties"]["query:empty"]["action"] == "create"


def test_induction_timeout_does_not_replace_pass(entry, solver, monkeypatch):
    from analint.validator import induction

    monkeypatch.setattr(induction, "_TOTAL_SECONDS", 0)
    report = check(entry, "--prove")
    assert all(
        r["status"] == "not_proved" and "limit" in r["reason"]
        for r in report["induction"]["properties"].values()
    )


def test_randomized_induction_never_proves_a_stock_counterexample(solver):
    rng = random.Random(250)
    proved = failed = 0
    for _ in range(80):
        actions = []
        for i in range(3):
            x, y = rng.choice([(Pair.x, Pair.y), (Pair.y, Pair.x)])
            guard = rng.choice([x <= rng.randint(-2, 2), x != y, y >= 0])
            effect = rng.choice(
                [Set(x, y), Add(x, rng.choice([-1, 1])), Set(x, x * y), Set(x, x - y)]
            )
            actions.append(Action(id=f"a{i}", pre=[guard], effect=[effect]))
        bound = rng.randint(0, 3)
        spec = Spec(
            id="random",
            name="Random",
            actions=actions,
            queries=[
                AlwaysHolds(Pair.x <= bound, id="upper"),
                Unreachable(Pair.y < -bound, id="lower", given=[Pair(y=rng.randint(-2, 2))]),
                AlwaysHolds(
                    Pair.x != 3,
                    id="mixed",
                    given_any=[[Pair()], [Pair(x=rng.randint(-2, 3), y=1)]],
                ),
            ],
            invariants=[Invariant(Pair.x + Pair.y <= bound, id="sum")],
        )
        exact = validate_spec(spec, sliced=False, fast=False, prove=True)
        for key, row in exact.induction["properties"].items():
            status = {
                "query:upper": exact.query_results[0].status,
                "query:lower": exact.query_results[1].status,
                "query:mixed": exact.query_results[2].status,
                "invariant:sum": exact.invariant_results[0].status,
            }[key]
            assert status in ("PASS", "FAIL")
            if row["status"] == "proved":
                assert status == "PASS", (key, actions)
                proved += 1
            failed += status == "FAIL"
    assert proved > 10 and failed > 10
