"""SMT admission parity and portfolio evidence."""

from __future__ import annotations

import json
import sys
from collections import deque
from importlib import import_module

import pytest
from typer.testing import CliRunner

from analint.backends.fast import native, smt_bmc
from analint.backends.fast.graph import Graph
from analint.cli import app
from analint.validator.engine import prepare_model
from analint.validator.exploration_limits import step_explored
from analint.validator.explorer import build_canonical_initials, state_key
from analint.validator.kernel import Outcome, TransitionResult
from analint.validator.slicing import SliceAnalysis

MODEL = """\
from enum import Enum

from analint import (
    Action, Add, And, BoolValue, Bound, Count, Create, DeadActions, Delete,
    Entity, Event, Exists, Field, ForAll, If, Initial, Lifecycle, Lookup, Not,
    Present, Reachable, Scope, Set, Spec,
)

class Mode(Enum):
    A = "a"
    B = "b"

class Status(Enum):
    OPEN = "open"
    CLOSED = "closed"

class Core(Entity):
    mode: Mode = Mode.A
    a: int = Field(2, ge=0, le=10)
    b: int = Field(4, ge=-10, le=10)
    ready: bool = False

class Item(Entity):
    amount: int = Field(0, ge=-3, le=3, saturate=True)
    state: Status = Lifecycle(
        Status.OPEN, transitions={Status.OPEN: [Status.CLOSED]}, terminal=[Status.CLOSED]
    )

class Changed(Event):
    amount: int = Field(ge=-3, le=3)

items = Scope(Item, keys=[0], initially_present=False)
slot = items[0]
item = Bound("item", items)
divisor = Lookup(Core.mode, {Mode.A: -3, Mode.B: 3})

open_item = Action(
    pre=[Not(Core.ready)],
    effect=[
        Set(Core.a, Core.b), Set(Core.b, Core.a),
        Set(Core.ready, BoolValue(Not(Core.ready))),
        Create(slot, amount=If(Present(slot), slot.amount, Core.b // divisor)),
    ],
    post=[Present(slot)],
    emits=[Changed(amount=slot.amount)],
)
adjust = Action(
    pre=[slot.amount < 3],
    effect=[Add(slot.amount, 10)],
    explore_pre=[Core.a < 6],
)
close_item = Action(pre=[Present(slot)], effect=[Set(slot.state, Status.CLOSED)])
delete_item = Action(effect=[Delete(slot)])
loop = Action(pre=[ForAll(item, item.amount >= -3)])
cut = Action(effect=[Set(Core.a, 9)])
source_cut = Action(explore_pre=[Core.a > 10])
bad = Action(effect=[Set(Core.a, 12)])
bad_payload = Action(pre=[Not(Core.ready)], effect=[Set(Core.b, 4)], emits=[Changed(amount=Core.b)])
external = Action(pre=[Changed.amount == 0])
goal = Reachable(
    And(Core.ready, Core.a == 4, Core.b == 2, Exists(item, item.amount != 0),
        Count(item, item.amount != 0) == 1),
)
live = DeadActions()
spec = Spec(
    id="smt", name="SMT model", initial=Initial(vary=[Core.mode]), explore_states=[Core.a <= 8],
    actions=[open_item, adjust, close_item, delete_item, loop, cut, source_cut, bad,
             bad_payload, external],
    queries=[goal, live],
)
"""


@pytest.fixture
def model(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(MODEL)
    return entry


@pytest.fixture
def solver():
    return pytest.importorskip("z3", reason="requires the optional analint[smt] extra")


def check(entry, *options, code=0):
    run = CliRunner().invoke(app, ["check", str(entry), "-f", "json", *options])
    assert run.exit_code == code, (run.exception, run.stdout, run.stderr)
    return json.loads(run.stdout)


def test_relation_matches_every_kernel_edge(solver, model):
    relation_module = import_module("analint.backends.fast.smt_relation")
    spec = prepare_model(model).spec
    assert spec is not None
    roots, error = build_canonical_initials(spec)
    assert roots and error is None
    analysis = SliceAnalysis(spec)
    relation = relation_module.Relation(analysis, analysis.whole, roots, float("inf"))
    queued = deque(roots)
    seen = set()
    outcomes = set()
    while queued:
        context = queued.popleft()
        key = state_key(context)
        if key in seen:
            continue
        seen.add(key)
        for action, encoded in zip(relation.actions, relation.edges, strict=True):
            actual = step_explored(spec, action, context)
            outcomes.add(actual.outcome)
            search = solver.Solver()
            search.add(encoded, *relation.snapshot(relation.pre, context))
            if actual.outcome is Outcome.ACCEPTED:
                assert actual.post_context is not None
                search.push()
                search.add(*relation.snapshot(relation.post, actual.post_context))
                assert search.check() == solver.sat, action.id
                search.pop()
                search.add(
                    solver.Not(solver.And(*relation.snapshot(relation.post, actual.post_context)))
                )
                queued.append(actual.post_context)
            assert search.check() == solver.unsat, action.id
    assert outcomes == {Outcome.ACCEPTED, Outcome.REJECTED, Outcome.CUT, Outcome.DEFECT}
    assert len(seen) > len(roots)
    assert "external" not in {action.id for action in relation.actions}


def test_reachable_replays_both_roots_and_keeps_transition_defects(solver, model):
    model.write_text(
        MODEL.replace("post=[Present(slot)]", "post=[Present(slot)], ensures=[Core.a == 2]")
    )
    report = check(model, "--fast", "--engine", "goal=smt-bmc", "--check", "goal", code=1)
    [result] = report["queries"]
    assert result["trace"] == ["open_item"]
    assert result["backend"] == "smt-bmc"
    messages = [finding["message"] for finding in result["findings"]]
    assert len(messages) == 2
    assert "init #1" in messages[0] and "init #2" in messages[1]
    assert {f["location"] for f in report["exploration"]} >= {"action:bad", "action:bad_payload"}
    assert any(f["code"] == "transition.ensure_violated" for f in report["exploration"])


def test_smt_declines_partial_goals_and_stock_keeps_the_error(solver, model):
    model.write_text(
        MODEL.replace("Exists(item, item.amount != 0)", "slot.amount != 0").replace(
            "And(Core.ready, Core.a == 4, Core.b == 2, slot.amount != 0,\n        Count(item, item.amount != 0) == 1)",
            "And(slot.amount != 0, Core.ready)",
        )
    )
    report = check(model, "--fast", "--engine", "goal=smt-bmc", "--check", "goal", code=1)
    [result] = report["queries"]
    assert result["attempts"][0]["outcome"] == "unsupported"
    assert "total" in result["attempts"][0]["reason"]
    assert any(f["code"] == "query.evaluation_error" for f in result["findings"])


def test_live_records_only_replayed_accepted_firings(solver, model):
    model.with_name("analint.toml").write_text(
        '[fast.engines]\nlive = {engine = "smt-bmc", strict = true, max_depth = 3}\n'
    )
    report = check(model, "--fast", "--check", "live", code=1)
    [result] = report["queries"]
    [attempt] = result["attempts"]
    assert result["status"] == "INCONCLUSIVE"
    assert attempt["outcome"] == "partial"
    assert attempt["fired"] == {
        "open_item": 1,
        "adjust": 2,
        "close_item": 2,
        "delete_item": 2,
        "loop": 1,
    }
    assert not any(f["code"] == "query.dead_actions" for f in result["findings"])
    stock = check(model, "--no-fast", "--check", "live", code=1)["queries"][0]
    assert stock["status"] == "FAIL"
    assert any("source_cut" in f["message"] for f in stock["findings"])


def test_live_wins_with_an_excluded_action_and_self_loop(solver, model):
    model.write_text(
        MODEL.replace(
            "actions=[open_item, adjust, close_item, delete_item, loop, cut, source_cut, bad,\n"
            "             bad_payload, external]",
            "actions=[open_item, adjust, close_item, delete_item, loop, external]",
        )
    )
    report = check(model, "--fast", "--engine", "live=smt-bmc", "--check", "live")
    [result] = report["queries"]
    assert result["backend"] == "smt-bmc"
    assert result["attempts"][0]["fired"]["loop"] == 1
    assert any(
        "external" in f["message"] and "not assessed" in f["message"] for f in result["findings"]
    )


WIDE = """\
from analint import Action, Add, Entity, Field, Reachable, Spec

class Wallet(Entity):
    balance: int = Field(0, ge=0, le=10**12)

cent = Action(effect=[Add(Wallet.balance, 1)])
batch = Action(effect=[Add(Wallet.balance, 5*10**11)])
funded = Reachable(Wallet.balance == 5*10**11 + 1)
spec = Spec(id="wallet", name="Wallet", actions=[cent, batch], queries=[funded], max_states=2)
"""


def test_auto_learns_and_locks_smt_for_a_wide_slice(solver, model):
    # Guard the additions to preserve off-path defect parity.
    model.write_text(
        WIDE.replace("cent = Action(", "cent = Action(pre=[Wallet.balance < 10**12], ").replace(
            "batch = Action(", "batch = Action(pre=[Wallet.balance <= 5*10**11], "
        )
    )
    cold = check(model, "--fast", "--check", "funded")["queries"][0]
    warm = check(model, "--locked", "--check", "funded")["queries"][0]
    assert cold["backend"] == warm["backend"] == "smt-bmc"
    assert cold["attempts"][0]["source"] == "auto"
    assert warm["attempts"][0]["source"] == "lock"
    assert sorted(warm["trace"]) == ["batch", "cent"]


def test_replay_mismatch_falls_through_to_bdd(solver, model, monkeypatch):
    def reject(*args, **kwargs):
        return TransitionResult(Outcome.REJECTED)

    monkeypatch.setattr(smt_bmc, "step_explored", reject)
    report = check(model, "--fast", "--check", "goal", "--engine", "goal=smt-bmc", code=1)
    [result] = report["queries"]
    assert result["status"] == "PASS"
    assert result["attempts"][0]["outcome"] == "replay_failed"
    assert result["backend"] in {"bdd", "stock"}


def test_bdd_unavailable_falls_through_to_smt(solver, model, monkeypatch):
    def unavailable():
        raise native.NativeUnavailable("missing test compiler")

    monkeypatch.setattr(native, "load", unavailable)
    report = check(model, "--fast", "--check", "goal", code=1)
    [result] = report["queries"]
    assert result["backend"] == "smt-bmc"
    assert [(a["engine"], a["outcome"]) for a in result["attempts"]] == [
        ("bdd", "unavailable"),
        ("smt-bmc", "decided"),
    ]


def test_missing_solver_falls_through_to_bdd(model, monkeypatch):
    monkeypatch.setitem(sys.modules, "analint.backends.fast.smt_relation", None)
    report = check(model, "--fast", "--check", "goal", "--engine", "goal=smt-bmc", code=1)
    [result] = report["queries"]
    assert result["status"] == "PASS"
    assert result["attempts"][0]["outcome"] == "unavailable"
    assert "analint[smt]" in result["attempts"][0]["reason"]


@pytest.mark.parametrize("with_dead", [False, True])
def test_smt_firings_merge_with_exact_coverage(solver, model, monkeypatch, with_dead):
    source = """\
from analint import Action, DeadActions, Entity, Set, Spec

class First(Entity):
    ready: bool = False

class Second(Entity):
    ready: bool = False

first = Action(effect=[Set(First.ready, True)])
second = Action(effect=[Set(Second.ready, True)])
live = DeadActions()
spec = Spec(id="mixed", name="Mixed coverage", actions=[first, second], queries=[live])
"""
    if with_dead:
        source = source.replace(
            "live = DeadActions()",
            "dead = Action(pre=[Second.ready == True, Second.ready == False])\nlive = DeadActions()",
        ).replace("actions=[first, second]", "actions=[first, second, dead]")
    model.write_text(source)
    build = Graph.__init__

    def unsupported_second(self, library, spec, *args, **kwargs):
        if any(action.id in {"second", "dead"} for action in spec.actions):
            raise native.Unsupported("planted BDD rejection")
        build(self, library, spec, *args, **kwargs)

    monkeypatch.setattr(Graph, "__init__", unsupported_second)
    [result] = check(model, "--fast", "--check", "live", code=int(with_dead))["queries"]
    engines = [a["engine"] for a in result["attempts"]]
    assert result["attempts"][1]["fired"] == {"second": 1}
    if with_dead:
        assert engines == ["bdd", "smt-bmc", "stock"]
        assert result["backend"] == "stock"
        assert result["status"] == "FAIL"
        [finding] = result["findings"]
        assert finding["message"].endswith(": dead")
    else:
        assert engines == ["bdd", "smt-bmc"]
        assert result["backend"] == "smt-bmc"


def test_strict_depth_limit_never_proves_unreachability(solver, model):
    model.write_text(WIDE)
    model.with_name("analint.toml").write_text(
        '[fast.engines]\nfunded = {engine = "smt-bmc", strict = true, max_depth = 1}\n'
    )
    [result] = check(model, "--fast", "--check", "funded", code=4)["queries"]
    assert result["status"] == "INCONCLUSIVE"
    [attempt] = result["attempts"]
    assert attempt["outcome"] == "limit_reached"
    assert attempt["bounds"] == {"timeout_seconds": 2.0, "max_depth": 1}
