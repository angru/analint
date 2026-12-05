# Class-level Entity fields are DSL descriptors at runtime, even when annotated as scalars.
# ty: ignore[invalid-argument-type]
"""Acceptance tests for issue #120's lazy, typed conditional value."""

from enum import Enum
from random import Random
from typing import Any

import pytest

import analint
from analint import (
    Action,
    Add,
    AlwaysHolds,
    And,
    Assert,
    Bound,
    Create,
    Entity,
    Field,
    Flow,
    ForAll,
    In,
    Not,
    Param,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
    Subtract,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code, Severity
from analint.validator.engine import validate_spec

MODES = ("sliced", "whole", "fast", "tlc")


def if_value(*args: Any) -> Any:
    # Resolve at test time so the pre-feature baseline collects every case.
    constructor = vars(analint).get("If")
    if constructor is None:
        pytest.fail("analint.If is not exported")
    return constructor(*args)


def _check(spec: Spec, mode: str):
    match mode:
        case "tlc":
            try:
                find_tlc()
            except TlcUnavailable as exc:
                pytest.skip(str(exc))
            return validate_spec(spec, max_states=1, tlc=True, tlc_timeout=20)
        case "fast":
            return validate_spec(spec, fast=True)
        case "sliced" | "whole":
            return validate_spec(spec, sliced=mode == "sliced")
        case _:
            raise AssertionError(mode)


def _assert_queries(report, mode, expected):
    assert not [f for f in report.structural_findings if f.severity == Severity.ERROR]
    assert {q.query_id: q.status for q in report.query_results} == expected
    backend = mode if mode in {"fast", "tlc"} else None
    assert {q.query_id: q.backend for q in report.query_results} == dict.fromkeys(expected, backend)


class Method(Enum):
    CARD = "card"
    PREPAID = "prepaid"
    EWALLET = "ewallet"


@pytest.mark.parametrize("mode", MODES)
def test_prepaid_delta_replaces_the_enum_mask_in_both_directions(mode):
    class Ledger(Entity):
        due: int = Field(0, ge=0, le=2)
        rail: Method = Method.CARD
        outstanding: bool = False

    method = Param("method", Method)
    amount = Param("amount", 2)
    delta = if_value(method == Method.PREPAID, amount, 0)
    deposit = Action(
        id="deposit",
        params=[method, amount],
        pre=[Not(Ledger.outstanding)],
        effect=[Set(Ledger.outstanding, True), Set(Ledger.rail, method), Add(Ledger.due, delta)],
    )
    withdraw = Action(
        id="withdraw",
        params=[method, amount],
        pre=[Ledger.outstanding, Ledger.rail == method],
        effect=[Set(Ledger.outstanding, False), Subtract(Ledger.due, delta)],
    )
    scenarios = []
    flows = []
    for rail in Method:
        outstanding_due = 2 if rail is Method.PREPAID else 0
        pay_in = deposit.bind(method=rail, amount=2)
        pay_out = withdraw.bind(method=rail, amount=2)
        scenarios.append(
            Scenario(
                id=f"deposit_{rail.value}",
                given=[Ledger()],
                action=pay_in,
                then=[Ledger.due == outstanding_due],
            )
        )
        flows.append(
            Flow(
                id=f"round_trip_{rail.value}",
                given=[Ledger()],
                steps=[
                    pay_in,
                    Assert(Ledger.due == outstanding_due),
                    pay_out,
                    Assert(Ledger.due == 0),
                ],
            )
        )
    expected_due = if_value(And(Ledger.outstanding, Ledger.rail == Method.PREPAID), 2, 0)
    spec = Spec(
        id="payments",
        name="Payments",
        actions=[deposit, withdraw],
        scenarios=scenarios,
        flows=flows,
        queries=[AlwaysHolds(expected_due == Ledger.due, id="due_matches_method")],
    )
    report = _check(spec, mode)
    _assert_queries(report, mode, {"due_matches_method": "PASS"})
    assert {r.scenario_id: r.passed for r in report.scenario_results} == {
        f"deposit_{rail.value}": True for rail in Method
    }
    assert {r.flow_id: r.passed for r in report.flow_results} == {
        f"round_trip_{rail.value}": True for rail in Method
    }
    assert report.verdict == "PASS", report


@pytest.mark.parametrize("mode", MODES)
def test_slice_keeps_the_condition_and_both_branches_and_reads_pre_state(mode):
    class Control(Entity):
        pick_left: bool = False

    class Inputs(Entity):
        left: int = Field(0, ge=0, le=3)
        right: int = Field(0, ge=0, le=3)
        unrelated: int = Field(0, ge=0, le=3)

    class Output(Entity):
        n: int = Field(0, ge=0, le=3)

    value = if_value(Control.pick_left, Inputs.left, Inputs.right)
    spec = Spec(
        id="copy",
        name="Copy selected input",
        actions=[
            Action(id="choose_left", effect=[Set(Control.pick_left, True)]),
            Action(id="raise_left", effect=[Set(Inputs.left, 2)]),
            Action(id="raise_right", effect=[Set(Inputs.right, 3)]),
            Action(id="noise", effect=[Set(Inputs.unrelated, 1)]),
            Action(
                id="copy",
                pre=[value > 0],
                effect=[Set(Output.n, value), Set(Control.pick_left, False)],
            ),
        ],
        queries=[Reachable(Output.n == 2, id="left"), Reachable(Output.n == 3, id="right")],
    )
    report = _check(spec, mode)
    _assert_queries(report, mode, {"left": "PASS", "right": "PASS"})
    if mode == "sliced":
        for query in report.query_results:
            assert query.slice is not None
            assert set(query.slice["fields"]) == {
                "Control.pick_left",
                "Inputs.left",
                "Inputs.right",
                "Output.n",
            }
    assert report.verdict == "PASS", report


@pytest.mark.parametrize("mode", MODES)
def test_absent_slot_is_read_only_on_the_selected_path(mode):
    class Item(Entity):
        n: int = Field(0, ge=0, le=7)

    class Output(Entity):
        n: int = Field(0, ge=0, le=7)

    scope = Scope(Item, keys=["only"], initially_present=False, id="items")
    item = scope["only"]
    bound = Bound("item", scope)
    read = if_value(Not(Present(item)), 2, item.n)
    spec = Spec(
        id="lazy",
        name="Read a present item",
        actions=[
            Action(id="create", effect=[Create(item, n=7)]),
            Action(id="read", effect=[Set(Output.n, read)]),
        ],
        queries=[
            AlwaysHolds(
                And(
                    if_value(Present(item), item.n, 2) > 0,
                    ForAll(bound, if_value(bound.n == 7, bound.n, 0) == 7),
                    In(Output.n, [0, 2, 7]),
                ),
                id="safe_read",
            ),
        ],
    )
    report = _check(spec, mode)
    _assert_queries(report, mode, {"safe_read": "PASS"})
    assert report.verdict == "PASS", report
    # The absent slot admits outputs 0 and 2. Once created, it also admits 7.
    assert report.query_results[0].states_explored == 5


@pytest.mark.parametrize("mode", ("sliced", "whole", "fast"))
def test_selected_arm_and_condition_errors_fail_the_query(mode):
    class Operand(Entity):
        n: int = Field(0, ge=0, le=1)

    division = 1 // Operand.n
    spec = Spec(
        id="errors",
        name="Conditional evaluation errors",
        actions=[Action(id="advance", effect=[Set(Operand.n, 1)])],
        queries=[
            AlwaysHolds(if_value(Operand.n == 0, division, 1) == 1, id="then"),
            AlwaysHolds(if_value(Operand.n != 0, 1, division) == 1, id="else"),
            AlwaysHolds(if_value(division == 1, 1, 1) == 1, id="condition"),
            AlwaysHolds(if_value(Operand.n == 0, 1, division) == 1, id="guarded"),
        ],
    )
    report = _check(spec, mode)
    _assert_queries(
        report, mode, {"then": "FAIL", "else": "FAIL", "condition": "FAIL", "guarded": "PASS"}
    )
    for query in report.query_results:
        if query.status == "FAIL":
            assert {f.code for f in query.findings} == {Code.QUERY_EVALUATION_ERROR}


@pytest.mark.parametrize("mode", MODES)
def test_unselected_wrong_type_is_still_a_structural_error(mode):
    class Counter(Entity):
        n: int = Field(0, ge=0, le=2)

    action = Action(id="bad", effect=[Set(Counter.n, if_value(Counter.n <= 2, 1, True))])
    spec = Spec(id="types", name="Conditional branch types", actions=[action])
    report = _check(spec, mode)
    assert report.verdict == "FAIL"
    assert any(
        f.location == "action:bad" and f.code == Code.TYPE_CONFLICT
        for f in report.structural_findings
    ), report.structural_findings


@pytest.mark.parametrize("mode", MODES)
def test_conditional_preserves_boolean_and_enum_values(mode):
    class Choice(Entity):
        ready: bool = False
        rail: Method = Method.CARD

    choose = Action(
        id="select",
        effect=[
            Set(Choice.ready, if_value(Choice.ready, False, True)),
            Set(Choice.rail, if_value(Choice.ready, Method.CARD, Method.PREPAID)),
        ],
    )
    spec = Spec(
        id="typed",
        name="Boolean and enum values",
        actions=[choose],
        flows=[
            Flow(
                id="toggle_twice",
                given=[Choice()],
                steps=[
                    choose,
                    Assert(And(Choice.ready, Choice.rail == Method.PREPAID)),
                    choose,
                    Assert(And(Not(Choice.ready), Choice.rail == Method.CARD)),
                ],
            )
        ],
        queries=[
            AlwaysHolds(
                if_value(Choice.ready, Method.PREPAID, Method.CARD) == Choice.rail, id="rail"
            )
        ],
    )
    report = _check(spec, mode)
    _assert_queries(report, mode, {"rail": "PASS"})
    assert [(r.flow_id, r.passed) for r in report.flow_results] == [("toggle_twice", True)]
    assert report.verdict == "PASS", report


@pytest.mark.parametrize("mode", MODES)
def test_seeded_conditional_transitions_match_independent_search(mode):
    class Cell(Entity):
        n: int = Field(0, ge=0, le=7)

    rng = Random(120)
    rules = [(base + 1, rng.randrange(7), base) for base in rng.sample(range(1, 7), 3)]
    reached = {0}
    pending = [0]
    while pending:
        state = pending.pop()
        for pivot, yes, no in rules:
            successor = (yes if state == pivot else no) + 1
            if successor not in reached:
                reached.add(successor)
                pending.append(successor)

    actions = [
        Action(id=f"rule_{i}", effect=[Set(Cell.n, if_value(Cell.n == pivot, yes, no) + 1)])
        for i, (pivot, yes, no) in enumerate(rules)
    ]
    spec = Spec(
        id="random",
        name="Finite conditional transitions",
        actions=actions,
        queries=[AlwaysHolds(In(Cell.n, sorted(reached)), id="expected_states")],
    )
    report = _check(spec, mode)
    _assert_queries(report, mode, {"expected_states": "PASS"})
    assert report.verdict == "PASS", report
    assert report.query_results[0].states_explored == len(reached)
