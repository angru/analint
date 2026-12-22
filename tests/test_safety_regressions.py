"""Regression cases for lifecycle projections, guarded slots and exploration limits."""

from enum import Enum

import pytest

from analint import (
    Absent,
    Action,
    Add,
    AlwaysHolds,
    And,
    Delete,
    Entity,
    Field,
    Flow,
    Implies,
    Initial,
    Invariant,
    Lifecycle,
    Not,
    Or,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
    Unreachable,
)
from analint.reporter.json_reporter import result_to_dict
from analint.reporter.terminal import report_terminal
from analint.validator.engine import validate_spec


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("closed_first", [False, True])
def test_terminal_lock_is_part_of_root_projection(fast, closed_first):
    Status = Enum("Status", ["CLOSED", "OPEN"] if closed_first else ["OPEN", "CLOSED"])

    class Order(Entity):
        refunded: bool = False
        status: Status = Lifecycle(
            initial=Status.OPEN,
            transitions={Status.OPEN: [Status.CLOSED]},
            terminal=[Status.CLOSED],
        )

    query = Unreachable(Order.refunded, id="never")
    spec = Spec(
        id="orders",
        name="Orders",
        initial=Initial(vary=[Order.status]),
        actions=[Action(id="refund", effect=[Set(Order.refunded, True)])],
        invariants=[Invariant(Not(Order.refunded), id="locked")],
        queries=[query, AlwaysHolds(Not(Order.refunded), id="safe")],
    )
    result = validate_spec(spec, fast=fast)
    checks = result.invariant_results + result.query_results
    assert [r.status for r in checks] == ["FAIL"] * 3
    assert [r.trace for r in checks] == [["refund"]] * 3


@pytest.mark.parametrize("fast,sliced", [(False, False), (False, True), (True, True)])
def test_present_guard_decides_absent_slot_before_field_read(fast, sliced):
    class Reserve(Entity):
        amount: int = 100

    main = Scope(Reserve, keys=["main"])["main"]
    delete = Action(id="remove", effect=[Delete(main)])
    required = And(Present(main), main.amount == 100)
    conditional = Implies(Present(main), main.amount == 100)
    spec = Spec(
        id="reserve",
        name="Reserve",
        initial=Initial(given=[main()]),
        actions=[delete],
        invariants=[
            Invariant(required, id="required"),
            Invariant(conditional, id="optional"),
            Invariant(Or(Not(Present(main)), main.amount == 100), id="alternative"),
            Invariant(main.amount == 100, id="bare"),
        ],
        queries=[AlwaysHolds(required, id="always"), AlwaysHolds(conditional, id="if_present")],
        scenarios=[Scenario(id="remove_once", given=[main()], action=delete)],
        flows=[Flow(id="remove_flow", given=[main()], steps=[delete])],
    )
    result = validate_spec(spec, fast=fast, sliced=sliced, explain_invariants=True)
    assert [r.status for r in result.invariant_results] == ["FAIL", "PASS", "PASS", "PASS"]
    assert [r.status for r in result.query_results] == ["FAIL", "PASS"]
    assert result.invariant_results[0].trace == ["remove"]
    for example in [*result.flow_results, *result.scenario_results]:
        assert not example.passed
        assert [f.location for f in example.findings if f.location.startswith("invariant:")] == [
            "invariant:required"
        ]
    assert result.invariant_coverage is not None
    assert set(result.invariant_coverage["groups"][-1]["skipped"]) == {"bare"}


def test_missing_unguarded_input_is_still_skipped():
    class Reserve(Entity):
        amount: int = 100

    main = Scope(Reserve, keys=["main"])["main"]
    spec = Spec(
        id="absent",
        name="Absent",
        initial=Initial(given=[Absent(main)]),
        invariants=[
            Invariant(And(main.amount == 100, Present(main)), id="late_guard"),
            Invariant(Implies(Present(main), main.amount == 100), id="optional"),
        ],
    )
    result = validate_spec(spec)
    assert [r.status for r in result.invariant_results] == ["NOT_CHECKED", "PASS"]
    assert result_to_dict(result)["invariants"][0]["states_inapplicable"] == 1


@pytest.mark.parametrize("fast,sliced", [(False, False), (False, True), (True, True)])
@pytest.mark.parametrize("global_limit", [False, True])
def test_partial_exploration_labels_pass_even_when_action_fired(fast, sliced, global_limit, capsys):
    class Box(Entity):
        n: int = Field(0, ge=0, le=2)
        closed: bool = False

    add = Action(
        id="add",
        pre=[Box.n < 2],
        explore_pre=[] if global_limit else [Box.n == 0],
        effect=[Add(Box.n, 1)],
    )
    spec = Spec(
        id="partial",
        name="Partial",
        actions=[add],
        scenarios=[Scenario(id="example", given=[Box()], action=add, then=[Box.n == 1])],
        explore_states=[Box.n <= 1] if global_limit else [],
        invariants=[Invariant(Box.n <= 1, id="bounded"), Invariant(Not(Box.closed), id="open")],
        queries=[AlwaysHolds(Box.n <= 1, id="always"), Reachable(Box.n == 1, id="once")],
    )
    result = validate_spec(spec, fast=fast, sliced=sliced)
    for compact in (True, False):
        report = result_to_dict(result, strict=True, compact=compact)
        assert report["verdict"] == "PASS"
        assert [r["exploration_limited"] for r in report["invariants"]] == [
            True,
            global_limit or not sliced,
        ]
        assert all(r["exploration_limited"] for r in report["queries"])
        assert report["summary"]["limited_passes"] == (4 if global_limit or not sliced else 3)
        assert report["summary"]["limited_actions"] == int(not global_limit)
        assert report["summary"]["state_limits"] == int(global_limit)
    report_terminal(result)
    assert "PASS within exploration limits" in " ".join(capsys.readouterr().out.split())
    spec.flows = [Flow(id="twice", given=[Box()], steps=[add, add])]
    assert not validate_spec(spec, checks=["twice"]).flow_results[0].passed
