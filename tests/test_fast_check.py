# Class-level fields are typed as their values, so DSL comparisons look like bools.
# ty: ignore[invalid-argument-type, invalid-assignment, unsupported-operator]
"""Behaviour of `check --fast`, pinned before the engine exists.

Everything goes through `run_fast`. With ANALINT_FAST_ORACLE=1 it runs the stock
pipeline with a large budget instead, which must leave this file green: that
checks the tests, not the engine. Expected verdicts are literals wherever the
semantics are easy to get wrong; `test_random_models` covers the combinations.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from enum import StrEnum
from functools import cache
from pathlib import Path
from random import Random
from typing import Any

import pytest
from typer.testing import CliRunner

from analint import (
    Absent,
    Action,
    Add,
    AlwaysHolds,
    And,
    Bound,
    Count,
    Create,
    DeadActions,
    Delete,
    Entity,
    Event,
    Exists,
    Expect,
    Field,
    ForAll,
    Implies,
    Initial,
    Invariant,
    IsNull,
    Lifecycle,
    Min,
    NoDeadEnd,
    Not,
    Or,
    Param,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
    Subtract,
    Sum,
    Unreachable,
)
from analint.backends.fast.circuits import abstract, atom, field_var
from analint.cli import app
from analint.reporter.base import Code, InvariantResult, Severity, ValidationResult
from analint.validator.engine import validate, validate_spec
from analint.validator.explorer import build_canonical_initials, resolve_query_initials
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate
from analint.validator.state_checks import invariant_is_applicable

ORACLE = os.environ.get("ANALINT_FAST_ORACLE") == "1"
BUDGET = 20_000
EXAMPLES = Path(__file__).parent.parent / "examples"


def run_fast(spec: Any, *, cli: bool = False) -> Any:
    """The only door to the new mode: a Spec, a path, or a path through the CLI."""
    if cli:
        mode = ["--max-states", str(BUDGET)] if ORACLE else ["--fast"]
        return CliRunner().invoke(app, ["check", str(spec), "-f", "json", *mode])
    options: Any = {"max_states": BUDGET} if ORACLE else {"fast": True}
    return (validate if isinstance(spec, Path) else validate_spec)(spec, **options)


def model(*actions: Action, **parts: Any) -> Spec:
    return Spec(id="m", name="m", actions=list(actions), **parts)


def statuses(result: ValidationResult) -> dict[str, str]:
    assert not [f for f in result.structural_findings if f.severity is Severity.ERROR]
    found = {r.query_id: str(r.status) for r in result.query_results}
    return found | {r.invariant_id: str(r.status) for r in result.invariant_results}


def defects(result: ValidationResult) -> set[tuple[Code, str]]:
    """What broke and where. Stock words and counts findings per trace: not compared."""
    return {
        (f.code, f.location) for f in result.exploration_findings if f.severity is Severity.ERROR
    }


class Phase(StrEnum):
    NEW = "new"
    OPEN = "open"
    DONE = "done"


class Box(Entity):
    n: int = Field(0, ge=0, le=3)
    m: int = Field(1, ge=0, le=3)
    flag: bool = False


class Doc(Entity):
    phase: Phase = Lifecycle(
        initial=Phase.NEW,
        transitions={Phase.NEW: [Phase.OPEN], Phase.OPEN: [Phase.DONE]},
        terminal=[Phase.DONE],
    )
    pages: int = Field(0, ge=0, le=2)


class Item(Entity):
    v: int = Field(0, ge=0, le=3)


class Free(Entity):
    n: int = 1


# ── transitions ──────────────────────────────────────────────────────────────


def test_effects_are_simultaneous():
    swap = Action(id="swap", effect=[Set(Box.n, Box.m), Set(Box.m, Box.n)])
    result = run_fast(model(swap, queries=[AlwaysHolds(Box.n + Box.m == 1, id="sum")]))
    assert statuses(result) == {"sum": "PASS"}


def test_bound_parameter_can_make_an_action_limit_bound_a_counter():
    counters = Scope(Free, keys=["sampled"])
    counter = Param("counter", counters)
    sample = Param("sample", True)
    advance = Action(
        id="advance",
        params=[counter, sample],
        effect=[Add(counter.n, 1)],
        explore_pre=[Implies(sample == True, counter.n + 1 <= 3)],  # noqa: E712
    )
    result = run_fast(
        model(advance, scopes=[counters], queries=[AlwaysHolds(counters["sampled"].n <= 3, id="q")])
    )
    (query,) = result.query_results
    assert statuses(result) == {"q": "PASS"}
    assert query.states_explored == 3
    if not ORACLE:
        assert query.backend == "bdd"


def test_wide_post_candidates_keep_business_defects_before_the_state_limit():
    class Pair(Entity):
        x: int = 0
        y: int = 0
        code: int = 0

    value = Param("value", *range(32))
    set_x = Action(id="set_x", params=[value], effect=[Set(Pair.x, value)])
    set_y = Action(id="set_y", params=[value], effect=[Set(Pair.y, value)])
    encode = Action(
        id="encode",
        effect=[Set(Pair.code, Pair.x * 32 + Pair.y)],
        post=[Pair.code < 1023],
    )
    result = run_fast(
        model(
            set_x,
            set_y,
            encode,
            explore_states=[Pair.code == 0],
            queries=[AlwaysHolds(Pair.code == 0, id="sampled")],
        )
    )
    (query,) = result.query_results
    assert statuses(result) == {"sampled": "PASS"}
    assert query.states_explored == 1024
    assert defects(result) == {(Code.POSTCONDITION_VIOLATED, "action:encode")}
    if not ORACLE:
        assert query.backend == "bdd"


def test_coarse_integer_inference_avoids_the_pair_limit():
    left = set(range(0, 802_000, 2_000))
    right = set(range(-400_000, 402_000, 2_000))
    right.remove(398_000)
    fields = {
        field_var(Box.n): {atom(value) for value in left},
        field_var(Box.m): {atom(value) for value in right},
    }
    values = abstract(Box.n - Box.m, fields, lambda: None, allow_wide_result=True)
    assert values == {atom(x - y) for x in left for y in right}


def test_coarse_integer_domains_keep_holes_and_exact_difference():
    class Pair(Entity):
        x: int = 0
        y: int = 0
        difference: int = 0

    x = Action(id="x", pre=[Pair.x < 330], effect=[Add(Pair.x, 10)])
    y = Action(id="y", pre=[Pair.y < 330], effect=[Add(Pair.y, 10)])
    difference = Action(
        id="difference",
        pre=[Pair.x < Pair.y],
        effect=[Set(Pair.difference, Pair.x - Pair.y)],
    )
    spec = model(
        x,
        y,
        difference,
        explore_states=[Pair.difference >= -20],
        queries=[
            Reachable(Pair.difference == -20, id="allowed"),
            Unreachable(Pair.difference == -15, id="hole"),
        ],
    )
    stock, fast = validate_spec(spec), run_fast(spec)
    assert statuses(stock) == statuses(fast) == {"allowed": "PASS", "hole": "PASS"}
    assert fast.query_results[0].trace == stock.query_results[0].trace == ["y", "y", "difference"]
    if not ORACLE:
        assert all(query.backend == "bdd" for query in fast.query_results)


@pytest.mark.parametrize(
    ("saturate", "low", "high"),
    [(False, False, False), (True, True, True), ("low", True, False), ("high", False, True)],
)
def test_saturation_clamps_only_its_side_and_the_other_side_is_a_defect(saturate, low, high):
    class Tank(Entity):
        n: int = Field(1, ge=0, le=2, saturate=saturate)

    spec = model(
        Action(id="up", effect=[Add(Tank.n, 5)], post=[Tank.n <= 2]),
        Action(id="down", effect=[Subtract(Tank.n, 5)]),
        queries=[
            Reachable(Tank.n == 2, id="top"),
            Reachable(Tank.n == 0, id="bottom"),
            DeadActions(id="dead"),
        ],
    )
    result = run_fast(spec)
    expected = {True: "PASS", False: "FAIL"}
    # an action that only ever breaks its own bound still fired: it is not dead
    assert statuses(result) == {"top": expected[high], "bottom": expected[low], "dead": "PASS"}
    broken = {f"action:{name}" for name, ok in (("up", high), ("down", low)) if not ok}
    assert defects(result) == {(Code.FIELD_CONSTRAINT, where) for where in broken}


def test_terminal_state_locks_the_whole_entity_but_no_other_instance():
    class Ticket(Entity):
        phase: Phase = Lifecycle(
            initial=Phase.OPEN, transitions={Phase.OPEN: [Phase.DONE]}, terminal=[Phase.DONE]
        )
        pages: int = Field(0, ge=0, le=1, saturate=True)

    tickets = Scope(Ticket, keys=["a", "b"])
    a, b = tickets["a"], tickets["b"]
    spec = model(
        Action(id="close", effect=[Set(a.phase, Phase.DONE)]),
        Action(id="write_a", pre=[a.phase == Phase.DONE], effect=[Add(a.pages, 1)]),
        Action(id="write_b", pre=[a.phase == Phase.DONE], effect=[Add(b.pages, 1)]),
        Action(id="drop_a", pre=[a.phase == Phase.DONE], effect=[Delete(a)]),
        scopes=[tickets],
        queries=[
            Reachable(b.pages == 1, id="other"),
            Reachable(a.pages == 1, id="field"),
            Reachable(Not(Present(a)), id="deleted"),
            NoDeadEnd(Or(a.phase == Phase.OPEN, b.pages == 1), id="recover"),
            DeadActions(id="dead"),
        ],
    )
    result = run_fast(spec)
    assert statuses(result) == {
        "other": "PASS",
        "field": "FAIL",
        "deleted": "FAIL",
        "recover": "PASS",
        "dead": "FAIL",
    }
    assert defects(result) == set()  # locked means disabled, not broken


def test_lifecycle_edges():
    spec = model(
        Action(id="stay", effect=[Set(Doc.phase, Phase.NEW)], pre=[Doc.phase == Phase.NEW]),
        Action(id="jump", effect=[Set(Doc.phase, Phase.DONE)], pre=[Doc.phase == Phase.NEW]),
        queries=[Unreachable(Doc.phase == Phase.DONE, id="jumped"), DeadActions(id="dead")],
    )
    result = run_fast(spec)
    assert statuses(result) == {"jumped": "PASS", "dead": "PASS"}
    assert defects(result) == {(Code.UNDECLARED_LIFECYCLE_EDGE, "action:jump")}


def test_create_resets_every_field_and_may_start_in_any_lifecycle_state():
    docs = Scope(Doc, keys=["a"])
    a = docs["a"]
    spec = model(
        Action(id="write", pre=[Present(a), a.pages == 0], effect=[Set(a.pages, 2)]),
        Action(id="drop", effect=[Delete(a)]),
        Action(id="make", effect=[Create(a, phase=Phase.OPEN)]),
        scopes=[docs],
        queries=[
            Unreachable(
                Exists(x := Bound("x", docs), And(x.phase == Phase.OPEN, x.pages == 2)), id="q"
            ),
            Reachable(Exists(x, x.phase == Phase.OPEN), id="reopened"),
        ],
    )
    spec.actions[0].pre.append(a.phase == Phase.NEW)
    result = run_fast(spec)
    assert statuses(result) == {"q": "PASS", "reopened": "PASS"}
    assert defects(result) == set()


def test_postconditions_and_payloads_defect_even_without_effects():
    class Sent(Event):
        n: int = Field(0, ge=0, le=1, saturate=True)  # events never clamp

    spec = model(
        Action(id="post", post=[Box.n == 1]),
        Action(id="emit", emits=[Sent(n=Box.m + 1)]),
        Action(id="lost", effect=[Set(Box.flag, True)], emits=[Sent(n=Box.m + 1)]),
        queries=[Unreachable(Box.flag == True, id="q"), DeadActions(id="dead")],  # noqa: E712
    )
    result = run_fast(spec)
    assert statuses(result) == {"q": "PASS", "dead": "PASS"}  # a defect leaves no edge
    assert defects(result) == {
        (Code.POSTCONDITION_VIOLATED, "action:post"),
        (Code.FIELD_CONSTRAINT, "action:emit"),
        (Code.FIELD_CONSTRAINT, "action:lost"),
    }


# ── values ───────────────────────────────────────────────────────────────────


def test_integers_are_python_integers():
    class Big(Entity):
        n: int = 3
        sign: int = -3

    spec = model(
        Action(id="square", pre=[Big.n < 2**70], effect=[Set(Big.n, Big.n * Big.n)]),
        Action(id="halve", pre=[Big.sign == -3], effect=[Set(Big.sign, Big.sign // 2)]),
        queries=[
            AlwaysHolds(Big.n > 0, id="no_wrap"),
            Reachable(Big.n == 3**64, id="exact"),
            Reachable(Big.sign == -2, id="floor"),
        ],
    )
    assert statuses(run_fast(spec)) == {"no_wrap": "PASS", "exact": "PASS", "floor": "PASS"}


def test_none_passes_bounds_but_cannot_be_ordered():
    class Opt(Entity):
        n: int | None = Field(0, ge=0, le=1)

    clear = Action(id="clear", effect=[Set(Opt.n, None)])
    queries = [Reachable(IsNull(Opt.n), id="null"), AlwaysHolds(Opt.n >= 0, id="ordered")]
    result = run_fast(model(clear, queries=queries))
    assert statuses(result) == {"null": "PASS", "ordered": "FAIL"}
    assert defects(result) == set()


# ── absent slots and evaluation errors ───────────────────────────────────────


def test_reading_an_absent_slot():
    items = Scope(Item, keys=["a", "b"], initially_present=False)
    a, b = items["a"], items["b"]
    x = Bound("x", items)
    spec = model(
        Action(id="make", effect=[Create(b, v=1)]),
        Action(
            id="careless", pre=[a.v == 0], effect=[Set(b.v, 1)]
        ),  # unguarded non-target read: defect
        Action(
            id="inferred", pre=[a.v == 0], effect=[Set(a.v, 1)]
        ),  # Set target implies Present(a)
        Action(id="guarded", pre=[And(Present(a), a.v == 0)], effect=[Set(a.v, 1)]),
        Action(id="blind", effect=[Set(a.v, 1)]),  # presence guard: merely disabled
        scopes=[items],
        invariants=[Invariant(a.v == 9, id="never"), Invariant(b.v == 1, id="later")],
        queries=[
            AlwaysHolds(b.v == 1, id="error"),  # a query, unlike an invariant, must guard itself
            Reachable(b.v == 1, id="witness_and_error"),
            AlwaysHolds(Implies(Present(b), b.v == 1), id="guards"),
            AlwaysHolds(ForAll(x, x.v == 1), id="vacuous_forall"),
            Reachable(Min(x, x.v) == 1, id="empty_min"),
            Reachable(And(Count(x, x.v >= 0) == 0, Sum(x, x.v) == 0), id="empty_sum"),
        ],
    )
    result = run_fast(spec)
    assert statuses(result) == {
        "error": "FAIL",
        "witness_and_error": "PASS",
        "guards": "PASS",
        "vacuous_forall": "PASS",
        "empty_min": "PASS",
        "empty_sum": "PASS",
        "never": "NOT_CHECKED",
        "later": "PASS",
    }
    for qid in ("witness_and_error", "empty_min"):
        qr = next(q for q in result.query_results if q.query_id == qid)
        assert any(
            f.code == Code.QUERY_EVALUATION_ERROR and f.severity == Severity.WARNING
            for f in qr.findings
        )
    assert defects(result) == {(Code.EVALUATION_ERROR, "action:careless")}


def test_connectives_short_circuit_errors_but_quantifiers_do_not():
    items = Scope(Item, keys=["a", "b"])
    x = Bound("x", items)
    spec = model(
        Action(id="noop"),
        scopes=[items],
        queries=[
            Reachable(Or(Box.n == 0, 1 // Box.n == 1), id="or"),
            Reachable(Exists(x, Or(x.v == 0, 1 // Box.n == 1)), id="exists_guarded"),
            Reachable(Exists(x, Or(x.v == 1, 1 // x.v == 1)), id="exists"),
        ],
    )
    spec.queries[2].given = [items["a"](v=1), items["b"](v=0)]
    assert statuses(run_fast(spec)) == {"or": "PASS", "exists_guarded": "PASS", "exists": "FAIL"}


# ── invariant-violating states and roots ───────────────────────────────────────


def test_an_invariant_violation_does_not_prune_queries():
    up = Action(id="up", pre=[Box.n < 3], effect=[Add(Box.n, 1)])
    spec = model(
        up,
        invariants=[Invariant(Box.n < 2, id="inv")],
        queries=[
            Reachable(Box.n == 2, id="at"),
            Reachable(Box.n == 3, id="beyond"),
            Unreachable(Box.n == 2, id="forbidden"),
            AlwaysHolds(Box.n < 3, id="always"),
            NoDeadEnd(Box.n == 3, id="goal_beyond_violation"),
            NoDeadEnd(Box.n == 1, id="stuck"),
        ],
    )
    result = run_fast(spec)
    assert statuses(result) == {
        "at": "PASS",
        "beyond": "PASS",
        "forbidden": "FAIL",
        "always": "FAIL",
        "goal_beyond_violation": "PASS",
        "stuck": "FAIL",
        "inv": "FAIL",
    }
    assert defects(result) == {(Code.INVARIANT_VIOLATED, "invariant:inv")}


@pytest.mark.parametrize("mode", ["stock", "whole", "fast"])
@pytest.mark.parametrize(
    "goal, verdict, severity", [(2, "PASS", Severity.WARNING), (129, "FAIL", Severity.ERROR)]
)
def test_reachable_reports_repeated_evaluation_error_once(mode, goal, verdict, severity):
    class CounterState(Entity):
        n: int = Field(0, ge=0, le=128)

    n = CounterState.n
    up = Action(id="up", pre=[n < 128], effect=[Add(n, 1)])
    spec = model(up, queries=[Reachable(Or(n == goal, 1 // (n - n) == 7), id="reach")])
    result = run_fast(spec) if mode == "fast" else validate_spec(spec, sliced=mode == "stock")

    [query] = result.query_results
    assert query.status == result.verdict == verdict
    assert query.states_explored == 129
    if mode == "fast" and not ORACLE:
        assert query.backend == "bdd"
    [error] = [f for f in query.findings if f.code == Code.QUERY_EVALUATION_ERROR]
    assert error.severity == severity
    assert error.location == "query:reach"
    assert "(initial state)" in error.message


def test_reachable_means_from_every_root_and_unreachable_from_none():
    finish = Action(id="finish", pre=[Box.m > 0], effect=[Set(Box.flag, True)])
    roots = Initial(vary=[Box.m])
    spec = model(
        finish,
        queries=[
            Reachable(Box.flag == True, id="some", initial=roots),  # noqa: E712
            Reachable(Box.flag == True, id="all", given_any=[[Box(m=1)], [Box(m=2)]]),  # noqa: E712
            Unreachable(Box.flag == True, id="none", initial=roots),  # noqa: E712
        ],
    )
    assert statuses(run_fast(spec)) == {"some": "FAIL", "all": "PASS", "none": "FAIL"}


def test_a_violating_root_still_answers_queries():
    spec = model(
        Action(id="noop"),
        invariants=[Invariant(Box.n == 0, id="inv")],
        queries=[
            Reachable(Box.n == 1, id="reach", given=[Box(n=1)]),
            Unreachable(Box.n == 1, id="unreach", given=[Box(n=1)]),
        ],
    )
    assert statuses(run_fast(spec)) == {"reach": "PASS", "unreach": "FAIL", "inv": "FAIL"}


def test_both_stock_modes_ignore_unrelated_invariant_violations():
    spec = model(
        Action(id="finish", effect=[Set(Box.flag, True)]),
        Action(id="reset", effect=[Set(Box.flag, False)]),
        Action(id="grow", pre=[Free.n < 2], effect=[Add(Free.n, 1)]),
        invariants=[Invariant(Free.n == 1, id="inv")],
        queries=[
            NoDeadEnd(Box.flag == True, id="recover"),  # noqa: E712
            Reachable(Box.flag == True, id="reach", given_any=[[Free(n=1)], [Free(n=2)]]),  # noqa: E712
        ],
    )
    assert statuses(validate_spec(spec, sliced=False)) == {
        "recover": "PASS",
        "reach": "PASS",
        "inv": "FAIL",
    }
    result = run_fast(spec)
    assert statuses(result) == {"recover": "PASS", "reach": "PASS", "inv": "FAIL"}
    assert result.verdict == "FAIL"


# ── what is explored, and when no verdict is owed ────────────────────────────


def test_defects_are_reported_only_from_roots_some_check_explores():
    boom = Action(id="boom", pre=[Box.flag == True], effect=[Set(Box.n, Box.m + 3)])  # noqa: E712
    assert run_fast(model(boom)).verdict == "PASS"  # nothing to check, nothing explored
    query = Reachable(Box.m == 1, id="q", given=[Box(flag=True)])
    result = run_fast(model(boom, queries=[query]))
    assert statuses(result) == {"q": "PASS"}
    assert defects(result) == {(Code.FIELD_CONSTRAINT, "action:boom")}


def test_event_payload_preconditions_leave_passes_inconclusive():
    class Paid(Event):
        n: int = 0

    spec = model(
        Action(id="pay", pre=[Paid.n == 1], effect=[Set(Box.n, 1)]),
        Action(id="up", pre=[Box.n == 0], effect=[Set(Box.n, 2)]),
        queries=[
            Unreachable(Box.n == 3, id="open"),
            Unreachable(Box.n == 2, id="refuted"),
            NoDeadEnd(Box.n == 2, id="recover"),
            DeadActions(id="dead"),
            Reachable(Paid.n == 0, id="vacuous"),
        ],
    )
    assert statuses(run_fast(spec)) == {
        "open": "INCONCLUSIVE",
        "refuted": "FAIL",
        "recover": "INCONCLUSIVE",
        "dead": "PASS",
        "vacuous": "FAIL",
    }


def test_a_finite_model_over_the_declared_budget_is_decided():
    up = Action(id="up", pre=[Free.n < 50], effect=[Add(Free.n, 1)])
    queries = [AlwaysHolds(Free.n <= 50, id="pass"), Unreachable(Free.n == 50, id="fail")]
    spec = model(up, queries=queries, max_states=5)
    assert statuses(validate_spec(spec)) == {"pass": "INCONCLUSIVE", "fail": "INCONCLUSIVE"}
    assert statuses(run_fast(spec)) == {"pass": "PASS", "fail": "FAIL"}


def test_the_full_graph_may_overturn_a_pass_stock_decided_on_a_prefix():
    up = Action(id="up", pre=[Free.n < 20], effect=[Add(Free.n, 1)])
    over = Action(id="over", pre=[Free.n == 15], effect=[Set(Box.n, Box.m + 3)])
    query = Reachable(Or(Free.n == 2, 1 // (Free.n - 18) == 7), id="q")
    error = model(up, queries=[query], max_states=5)
    defect = model(up, over, queries=[Reachable(Free.n == 2, id="q")], max_states=5)

    prefix_error = validate_spec(error)
    assert prefix_error.verdict == "PASS"
    assert not any(
        f.code == Code.QUERY_EVALUATION_ERROR for f in prefix_error.query_results[0].findings
    )
    full_error = run_fast(error)
    assert (statuses(full_error), full_error.verdict) == ({"q": "PASS"}, "PASS")
    assert any(
        f.code == Code.QUERY_EVALUATION_ERROR and f.severity == Severity.WARNING
        for f in full_error.query_results[0].findings
    )

    assert validate_spec(defect).verdict == "PASS"
    full_defect = run_fast(defect)
    assert (statuses(full_defect), full_defect.verdict) == ({"q": "PASS"}, "FAIL")


def test_an_infinite_model_terminates_without_a_proof():
    up = Action(id="up", effect=[Add(Free.n, 1)])
    queries = [AlwaysHolds(Free.n > 0, id="open"), Reachable(Free.n == 9, id="witness")]
    assert statuses(run_fast(model(up, queries=queries))) == {
        "open": "INCONCLUSIVE",
        "witness": "PASS",
    }


# ── unsupported values, other checks, entry points ───────────────────────────


class Priced(Entity):
    price: float = 0.5
    name: str = "x"


def test_unrepresentable_values_get_the_stock_answer_and_the_result_says_so():
    spec = model(
        Action(id="third", pre=[Priced.price == 0.5], effect=[Set(Priced.price, 0.1 + 0.2)]),
        Action(id="rename", effect=[Set(Priced.name, "y")]),
        queries=[
            Reachable(Priced.price == 0.3, id="rounded"),
            Reachable(Priced.name == "y", id="text"),
        ],
    )
    result = run_fast(spec)
    assert statuses(result) == {"rounded": "FAIL", "text": "PASS"}
    if not ORACLE:  # stock has no second backend to name; see QUESTIONS.md
        exact = run_fast(model(Action(id="noop"), queries=[Reachable(Box.n == 0, id="q")]))
        assert exact.query_results[0].backend != result.query_results[0].backend


def test_scenarios_and_structural_errors_are_unchanged():
    up = Action(id="up", pre=[Box.n == 0], effect=[Add(Box.n, 1)])
    good = Scenario(id="good", name="good", given=[Box()], action=up, then=[Box.n == 1])
    bad = Scenario(id="bad", name="bad", given=[Box()], action=up, expected=Expect.FAIL)
    result = run_fast(model(up, scenarios=[good, bad]))
    assert [(r.scenario_id, r.passed) for r in result.scenario_results] == [
        ("good", True),
        ("bad", False),
    ]
    clash = Action(id="clash", effect=[Set(Box.n, 1), Set(Box.n, 2)])
    result = run_fast(model(clash, queries=[Reachable(Box.n == 1, id="q")]))
    assert result.verdict == "FAIL" and not result.query_results


@pytest.mark.parametrize("name", ["cloak", "trollbridge"])
def test_path_and_cli_agree_with_stock(name, tmp_path):
    stock = validate(EXAMPLES / name)
    result = run_fast(EXAMPLES / name)
    assert (statuses(result), defects(result)) == (statuses(stock), defects(stock))
    entry = tmp_path / "spec.py"
    entry.write_bytes((EXAMPLES / name / "spec.py").read_bytes())
    ran = run_fast(entry, cli=True)
    assert ran.exit_code == (0 if stock.verdict == "PASS" else 1), ran.output
    assert json.loads(ran.stdout)["verdict"] == stock.verdict


# ── random models ────────────────────────────────────────────────────────────


def random_model(seed: int) -> Spec:
    rng = Random(seed)
    n, flip = rng.randint, lambda: rng.random() < 0.5

    class Tank(Entity):
        n: int = Field(0, ge=0, le=3, saturate=rng.choice([False, True, "low", "high"]))
        m: int = Field(1, ge=0, le=2)
        flag: bool = False

    class Job(Entity):
        phase: Phase = Lifecycle(
            initial=Phase.NEW,
            transitions={Phase.NEW: [Phase.OPEN], Phase.OPEN: [Phase.NEW, Phase.DONE]},
            terminal=[Phase.DONE],
        )
        pages: int = Field(0, ge=0, le=2, saturate=True)

    class Part(Entity):
        v: int = Field(0, ge=0, le=2)

    parts = Scope(Part, keys=["a", "b"], initially_present=flip())
    a, b = parts["a"], parts["b"]
    x = Bound("x", parts)

    def atom() -> Any:
        return rng.choice(
            [
                Tank.n >= n(1, 3),
                Tank.n == n(0, 3),
                Tank.m != n(0, 2),
                Tank.n + Tank.m <= n(1, 4),
                Tank.flag == flip(),
                Job.phase == rng.choice(list(Phase)),
                Job.pages < n(1, 2),
                Present(rng.choice([a, b])),
                And(Present(a), a.v == n(0, 2)),
                Exists(x, x.v == n(0, 2)),
                ForAll(x, x.v <= n(0, 1)),
                Count(x, x.v >= 0) == n(0, 2),
                Sum(x, x.v) < n(1, 3),
            ]
        )

    def pred() -> Any:
        p, q = atom(), atom()
        return rng.choice([p, p, And(p, q), Or(p, q), Not(p), Implies(p, q)])

    source_phase = {Phase.NEW: Phase.OPEN, Phase.OPEN: Phase.NEW, Phase.DONE: Phase.OPEN}

    def move() -> Action:
        target = rng.choice(list(Phase))
        declared = [Job.phase == source_phase[target]] if rng.random() < 0.9 else []
        return Action(pre=declared, effect=[Set(Job.phase, target)])

    def effects() -> list[Any]:
        """At most one effect per group, so a pair never conflicts."""
        groups = [
            [Add(Tank.n, 1), Subtract(Tank.n, 1), Set(Tank.n, Tank.m), Add(Tank.n, Tank.m)],
            [Set(Tank.m, n(0, 2)), Set(Tank.m, 2 - Tank.m), Set(Tank.flag, flip())],
            [Add(Job.pages, 1)],
            [Create(a, v=Tank.m), Delete(a), Set(a.v, n(0, 2)), Add(a.v, 1)],
            [Create(b), Delete(b), Set(b.v, Tank.m)],
        ]
        return [rng.choice(group) for group in rng.sample(groups, rng.choice([1, 1, 2]))]

    actions = []
    for i in range(n(3, 6)):
        action = move() if rng.random() < 0.2 else Action(effect=effects())
        action.id = f"a{i}"
        action.pre += [pred() for _ in range(rng.choice([0, 0, 1]))]
        action.post = [pred()] if rng.random() < 0.05 else []
        actions.append(action)

    def roots() -> dict[str, Any]:
        return rng.choice(
            [
                {},
                {},
                {"given": [Tank(n=n(0, 3))]},
                {"given_any": [[Tank(m=0)], [Tank(flag=True), Absent(a)], [a(v=1)]]},
                {"initial": Initial(vary=[Tank.flag, Tank.m])},
            ]
        )

    return Spec(
        id=f"s{seed}",
        name="random",
        entities=[Tank, Job],
        scopes=[parts],
        actions=actions,
        invariants=[Invariant(Or(pred(), atom()), id=f"i{i}") for i in range(n(0, 2))],
        queries=[
            Reachable(pred(), id="reachable", **roots()),
            Unreachable(And(atom(), atom()), id="unreachable", **roots()),
            AlwaysHolds(Or(atom(), atom()), id="always", **roots()),
            NoDeadEnd(pred(), id="recover", **roots()),
            DeadActions(id="dead", **roots()),
        ],
        initial=Initial(vary=[Tank.flag]) if rng.random() < 0.3 else None,
    )


def test_locked_after_bootstrap_random_models(tmp_path):
    tested = 0
    saw_not_checked = False
    for seed in range(80):
        directory = tmp_path / str(seed)
        directory.mkdir()
        entry = directory / "spec.py"
        spec = random_model(seed)
        # Guarded reads are evaluable even when the slot is absent (#248).
        # Keep exercising NOT_CHECKED on an actual unguarded read.
        spec.invariants.append(Invariant(spec.scopes[0]["a"].v >= 0, id="slot_domain"))
        boot = validate_spec(spec, lock_entry=entry, fast=True, write_lock=True)
        if any(f.severity == Severity.ERROR for f in boot.structural_findings):
            continue

        lock = entry.with_name("analint.lock")
        original = lock.read_bytes()
        locked = validate_spec(spec, lock_entry=entry, locked=True)
        assert statuses(locked) == statuses(boot), seed
        saw_not_checked |= "NOT_CHECKED" in statuses(boot).values()
        assert lock.read_bytes() == original
        tested += 1
    assert tested and saw_not_checked


@cache
def stock(seed: int) -> tuple[Spec, ValidationResult, ValidationResult]:
    spec = random_model(seed)
    sliced, whole = (validate_spec(spec, max_states=BUDGET, sliced=s) for s in (True, False))
    return spec, sliced, whole


def can_reach(spec: Spec, goal: Any, state: dict) -> bool:
    query = Reachable(goal, id="replay", given=list(state.values()))
    probe = spec.model_copy(update={"queries": [query]})
    [result] = validate_spec(probe, checks=["replay"], max_states=BUDGET).query_results
    return result.status == "PASS"


def replay(spec: Spec, roots: list[dict], checked: Any, reproduces: Any) -> None:
    """The trace runs through the kernel to what it claims."""
    findings = checked.findings[:1] if isinstance(checked, InvariantResult) else checked.findings
    text = " ".join(f.message for f in findings)
    if named := re.search(r"init #(\d+)", text):
        roots = [roots[int(named[1]) - 1]]
    actions = {action.id: action for action in spec.actions}
    for state in roots:
        for name in checked.trace:
            result = step(spec, actions[name], state)
            if result.outcome is not Outcome.ACCEPTED:
                break
            assert result.post_context is not None
            state = result.post_context
        else:
            if reproduces(state):
                return
    pytest.fail(f"trace {checked.trace} of {checked} does not replay")


def check_traces(spec: Spec, result: ValidationResult, expected: ValidationResult) -> None:
    canonical, _ = build_canonical_initials(spec)
    pairs = zip(spec.invariants, result.invariant_results, expected.invariant_results, strict=True)
    for inv, got, want in pairs:
        if got.status == "FAIL" and want.trace is not None:
            roots = canonical
            if got.root_query_id is not None:
                query = next(q for q in spec.queries if q.id == got.root_query_id)
                roots, _ = resolve_query_initials(query, spec)
            assert got.trace is not None and roots is not None
            replay(
                spec,
                roots,
                got,
                lambda s, i=inv: invariant_is_applicable(i, s) and not evaluate(i.expression, s),
            )
    for query, got, want in zip(
        spec.queries, result.query_results, expected.query_results, strict=True
    ):
        if isinstance(query, DeadActions) or want.trace is None or got.status != want.status:
            continue
        assert got.trace is not None, f"{got.query_id}: stock has a trace"
        roots, _ = resolve_query_initials(query, spec)
        assert roots is not None
        if isinstance(query, NoDeadEnd):
            judge: Any = lambda s, q=query: not can_reach(spec, q.goal, s)  # noqa: E731
        elif isinstance(query, Reachable) and got.status == "FAIL":
            judge = lambda s, q=query: not can_reach(spec, q.predicate, s)  # noqa: E731
        else:
            wanted = not isinstance(query, AlwaysHolds)
            judge = lambda s, q=query, w=wanted: evaluate(q.predicate, s) is w  # noqa: E731
        replay(spec, roots, got, judge)


def compare(seed: int) -> None:
    spec, sliced, whole = stock(seed)
    result = run_fast(spec)
    got, default, full = statuses(result), statuses(sliced), statuses(whole)
    assert got.keys() == default.keys()
    # where stock's two modes disagree, the named test above decides, not a seed
    wrong = {k: (got[k], default[k]) for k in got if got[k] not in (default[k], full[k])}
    assert not wrong, f"seed {seed}: (fast, stock) = {wrong}"
    assert defects(result) == defects(sliced), f"seed {seed}"
    assert result.verdict == sliced.verdict
    check_traces(spec, result, sliced)


SEEDS = range(300)


@pytest.mark.parametrize("seed", SEEDS)
def test_random_models(seed):
    compare(seed)


def test_random_models_reach_both_verdicts_of_every_kind():
    seen: Counter = Counter()
    for seed in SEEDS:
        _, result, _ = stock(seed)
        seen.update((r.kind, str(r.status)) for r in result.query_results)
        seen.update(("Invariant", str(r.status)) for r in result.invariant_results)
        seen["clean" if not defects(result) else "broken"] += 1
    kinds = ["Reachable", "Unreachable", "AlwaysHolds", "NoDeadEnd", "DeadActions", "Invariant"]
    for kind in kinds:
        low = min(seen[kind, "PASS"], seen[kind, "FAIL"])
        assert low >= 0.15 * (seen[kind, "PASS"] + seen[kind, "FAIL"]), (kind, seen)
    assert min(seen["clean"], seen["broken"]) >= 0.15 * len(SEEDS), seen


@pytest.mark.benchmark
@pytest.mark.parametrize("block", range(10))
def test_many_random_models(block):
    for seed in range(1000 + 300 * block, 1300 + 300 * block):
        compare(seed)
        stock.cache_clear()


@pytest.mark.benchmark
@pytest.mark.parametrize("name", sorted(p.parent.name for p in EXAMPLES.glob("*/spec.py")))
def test_every_example_agrees_with_stock(name):
    expected, result = validate(EXAMPLES / name), run_fast(EXAMPLES / name)
    got = statuses(result)
    decided = {k: v for k, v in statuses(expected).items() if v != "INCONCLUSIVE"}
    assert {k: got[k] for k in decided} == decided
    assert defects(result) >= defects(expected)
