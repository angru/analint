"""Public acceptance tests for action-scoped, non-pruning change rules."""

from collections import deque
from random import Random
from typing import Any, cast

import pytest

import analint
from analint import (
    Action,
    Add,
    And,
    Assert,
    BoolValue,
    Create,
    Delete,
    Entity,
    Expect,
    Field,
    Flow,
    Implies,
    NoDeadEnd,
    Not,
    Param,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
    Unreachable,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.models.entity import FieldDescriptor
from analint.validator.engine import validate_spec

VIOLATED = "transition.ensure_violated"
EVALUATION_ERROR = "transition.ensure_evaluation_error"


def old(expr: object) -> Any:
    # Resolve at test time so the suite collects before the new public API exists.
    constructor = vars(analint).get("Old")
    assert callable(constructor), "analint must export Old(expr)"
    return constructor(expr)


def action(*, ensures: list | None = None, **kwargs: Any) -> Action:
    if ensures is not None:
        kwargs["ensures"] = ensures
    return Action(**kwargs)


@pytest.fixture(params=["sliced", "whole", "fast"])
def backend(request):
    if request.param == "tlc":
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(f"TLC unavailable: {exc}")
    return request.param


def check(spec, backend):
    if backend == "fast":
        return validate_spec(spec, fast=True, max_states=1)
    if backend == "tlc":
        # A stock budget of one stops before expanding even the root.
        return validate_spec(spec, tlc=True, max_states=1, tlc_timeout=15)
    return validate_spec(spec, sliced=backend == "sliced")


def query_statuses(result, backend):
    assert not [f for f in result.structural_findings if f.severity.value == "ERROR"]
    expected_backend = backend if backend in {"fast", "tlc"} else None
    assert {item.backend for item in result.query_results} == {expected_backend}
    return {item.query_id: item.status for item in result.query_results}


def search(root, successors):
    """Enumerate a tiny graph in plain Python, retaining edges into seen states."""
    paths = {root: ()}
    edges = []
    pending = deque([root])
    while pending:
        source = pending.popleft()
        for name, target in successors(source):
            edges.append((source, name, target))
            if target not in paths:
                paths[target] = (*paths[source], name)
                pending.append(target)
    return paths, edges


class Account(Entity):
    balance: int = Field(2, ge=0, le=3)


class Peer(Entity):
    balance: int = Field(0, ge=0, le=3)


# Class access returns DSL descriptors even though snapshots carry integers.
balance = cast(FieldDescriptor, Account.balance)
peer_balance = cast(FieldDescriptor, Peer.balance)


def transfer_model(backend, checked):
    total = balance + peer_balance
    conservation = [total == old(total)] if checked else None
    return Spec(
        id="transfer_model",
        name="Transfer model",
        actions=[
            action(
                id="transfer",
                pre=[balance == 2, peer_balance == 0],
                effect=[Add(balance, -1), Add(peer_balance, 1)],
                ensures=conservation,
            ),
            Action(
                id="deposit",
                pre=[balance == 2],
                effect=[Add(balance, 1)],
            ),
            action(
                id="leak",
                pre=[balance == 3],
                effect=[Add(balance, -2), Add(peer_balance, 1)],
                ensures=conservation,
            ),
        ],
        queries=[
            Reachable(peer_balance == 1, id="peer_paid"),
            Unreachable(total == 4, id="no_money_created"),
            # TLC currently decides state properties, including the two above.
            *([] if backend == "tlc" else [NoDeadEnd(peer_balance == 1, id="can_pay")]),
        ],
    )


def test_change_rule_reports_the_violating_edge_and_preserves_query_answers(backend):
    def successors(state):
        return {
            (2, 0): [("transfer", (1, 1)), ("deposit", (3, 0))],
            (3, 0): [("leak", (1, 1))],
        }.get(state, [])

    paths, edges = search((2, 0), successors)
    assert paths[(1, 1)] == ("transfer",)
    [witness] = [
        (*paths[source], name)
        for source, name, target in edges
        if name != "deposit" and sum(source) != sum(target)
    ]
    can_pay = {state for state in paths if state[1] == 1}
    while missing := {source for source, _, target in edges if target in can_pay} - can_pay:
        can_pay.update(missing)
    expected = {
        "peer_paid": "PASS" if any(peer == 1 for _, peer in paths) else "FAIL",
        "no_money_created": "FAIL" if any(sum(state) == 4 for state in paths) else "PASS",
    }
    if backend != "tlc":
        expected["can_pay"] = "PASS" if can_pay == paths.keys() else "FAIL"

    plain = check(transfer_model(backend, checked=False), backend)
    assert query_statuses(plain, backend) == expected
    assert plain.verdict == "PASS"

    spec = transfer_model(backend, checked=True)
    if backend in {"fast", "tlc"}:
        capped = validate_spec(spec, max_states=1)
        assert not any(f.code.value == VIOLATED for f in capped.exploration_findings)

    checked = check(spec, backend)
    assert query_statuses(checked, backend) == expected
    assert checked.verdict == "FAIL"
    violations = [f for f in checked.exploration_findings if f.code.value == VIOLATED]
    assert {f.location for f in violations} == {"action:leak"}
    assert any(" → ".join(witness) in f.message for f in violations)


def test_rule_only_reads_keep_their_writers_in_the_action_check(backend):
    class Policy(Entity):
        minimum: int = Field(0, ge=0, le=3)

    # The policy writer supplies a dependency in ensures alone. A slice built
    # only from the action's guard and effects would keep minimum frozen at 0.
    minimum = cast(FieldDescriptor, Policy.minimum)
    raise_minimum = Action(id="raise_minimum", effect=[Set(minimum, 3)])
    debit = action(
        id="debit",
        pre=[balance == 2],
        effect=[Set(balance, 1)],
        ensures=[old(balance) >= old(minimum)],
    )
    spec = Spec(
        id="policy_check",
        name="Policy check",
        actions=[raise_minimum, debit],
        queries=[Reachable(balance == 1, id="debited")],
    )
    result = check(spec, backend)
    assert query_statuses(result, backend) == {"debited": "PASS"}
    assert result.verdict == "FAIL"
    assert any(
        f.code.value == VIOLATED
        and f.location == "action:debit"
        and "raise_minimum → debit" in f.message
        for f in result.exploration_findings
    )


def test_scenario_expect_fail_and_flow_use_the_same_change_rule():
    debit = action(
        id="debit",
        pre=[balance == 2],
        effect=[Set(balance, 1)],
        ensures=[balance == old(balance)],
    )
    refund = action(
        id="refund",
        pre=[balance == 1],
        effect=[Set(balance, 2)],
        ensures=[old(balance) + 1 == balance],
    )
    spec = Spec(
        id="journey",
        name="Journey",
        actions=[debit, refund],
        scenarios=[
            Scenario(id="accepted", given=[Account()], action=debit, then=[balance == 1]),
            Scenario(id="broken_rule", given=[Account()], action=debit, expected=Expect.FAIL),
            Scenario(id="rejected", given=[Account(balance=0)], action=debit, expected=Expect.FAIL),
        ],
        flows=[
            Flow(
                id="round_trip",
                given=[Account()],
                steps=[debit, Assert(balance == 1), refund, Assert(balance == 2)],
            )
        ],
    )
    result = validate_spec(spec)
    assert not [f for f in result.structural_findings if f.severity.value == "ERROR"]
    assert result.verdict == "FAIL"
    scenarios = {s.scenario_id: s for s in result.scenario_results}
    assert {name: s.passed for name, s in scenarios.items()} == {
        "accepted": False,
        "broken_rule": False,
        "rejected": True,
    }
    for name in ("accepted", "broken_rule"):
        assert any(f.code.value == VIOLATED and not f.expected for f in scenarios[name].findings)
    assert not any(f.code.value == VIOLATED for f in scenarios["rejected"].findings)
    [flow] = result.flow_results
    assert not flow.passed
    assert flow.trace == ["debit", "refund"]
    assert flow.actions_run == 2
    assert {f.code.value for f in flow.findings} == {VIOLATED}


def test_create_delete_check_presence_in_the_correct_state_and_bind_slots(backend):
    class Ticket(Entity):
        value: int = Field(0, ge=0, le=2)

    tickets = Scope(Ticket, keys=["a", "b"], initially_present=False)
    slot: Any = Param("slot", tickets)
    was_present = old(BoolValue(Present(slot))) == True  # noqa: E712
    issue = action(
        id="issue",
        params=[slot],
        effect=[Create(slot, value=2)],
        ensures=[
            Not(was_present),
            Implies(was_present, old(slot.value) == slot.value),
            And(Present(slot), slot.value == 2),
        ],
    )
    close = action(
        id="close",
        params=[slot],
        effect=[Delete(slot)],
        ensures=[was_present, old(slot.value) == 2, Not(Present(slot))],
    )
    spec = Spec(
        id="tickets",
        name="Tickets",
        actions=[issue, close],
        flows=[
            Flow(
                id="issue_and_close",
                given=[],
                steps=[issue.bind(slot=tickets["b"]), close.bind(slot=tickets["b"])],
            )
        ],
        scenarios=[
            Scenario(
                id="wrong_value_before_close",
                given=[tickets["b"](value=1)],
                action=close.bind(slot=tickets["b"]),
            )
        ],
        queries=[Reachable(Present(tickets["b"]), id="issued")],
    )
    result = check(spec, backend)
    assert query_statuses(result, backend) == {"issued": "PASS"}
    assert result.verdict == "FAIL"
    assert not [f for f in result.exploration_findings if f.severity.value == "ERROR"]
    [scenario] = result.scenario_results
    assert not scenario.passed
    assert any(f.code.value == VIOLATED for f in scenario.findings)
    [flow] = result.flow_results
    assert flow.passed and flow.actions_run == 2


def test_unguarded_old_read_of_a_created_slot_is_an_error_and_keeps_the_edge(backend):
    class Ticket(Entity):
        value: int = Field(0, ge=0, le=2)

    ticket = Scope(Ticket, keys=["a"], initially_present=False)["a"]
    issue = action(
        id="issue",
        effect=[Create(ticket, value=2)],
        ensures=[ticket.value == old(ticket.value)],
    )
    result = check(
        Spec(
            id="unguarded_create",
            name="Unguarded create",
            actions=[issue],
            queries=[Reachable(Present(ticket), id="issued")],
        ),
        backend,
    )
    assert query_statuses(result, backend) == {"issued": "PASS"}
    assert result.verdict == "FAIL"
    assert any(
        f.code.value == EVALUATION_ERROR and f.location == "action:issue"
        for f in result.exploration_findings
    )


def test_old_is_rejected_outside_change_rules():
    illegal = Action(id="illegal", pre=[old(balance) == 2])
    report = validate_spec(Spec(id="illegal_old", name="Illegal Old", actions=[illegal]))
    assert report.verdict == "FAIL"
    assert any(
        f.location == "action:illegal" and "Old" in f.message and "ensures" in f.message
        for f in report.structural_findings
    )


def test_seeded_change_rule_matches_an_independent_search(backend):
    rng = Random(118)
    short = rng.choice([2, 3])
    long = rng.choice([step for step in range(short + 1, 7) if step % short])
    bound = rng.randrange(10, 15)

    class Counter(Entity):
        value: int = Field(0, ge=0, le=bound)

    def successors(value):
        if value + short <= bound:
            yield "advance", value + short
        if 0 < value <= bound - long:
            yield "jump", value + long

    value = cast(FieldDescriptor, Counter.value)
    paths, edges = search(0, successors)
    bad_paths = {
        " → ".join((*paths[source], name))
        for source, name, target in edges
        if target - source > short
    }
    assert bad_paths
    # A non-multiple cannot be reached by advance alone.
    reached = max(state for state in paths if state % short)
    max_change = value <= old(value) + short
    spec = Spec(
        id="random_walk",
        name="Random walk",
        actions=[
            action(
                id="advance",
                pre=[value <= bound - short],
                effect=[Add(value, short)],
                ensures=[max_change],
            ),
            action(
                id="jump",
                pre=[value > 0, value <= bound - long],
                effect=[Add(value, long)],
                ensures=[max_change],
            ),
        ],
        queries=[Reachable(value == reached, id="highest")],
    )
    result = check(spec, backend)
    assert query_statuses(result, backend) == {"highest": "PASS"}
    assert result.verdict == "FAIL"
    violations = [f for f in result.exploration_findings if f.code.value == VIOLATED]
    assert {f.location for f in violations} == {"action:jump"}
    assert any(path in f.message for path in bad_paths for f in violations)


def test_tlc_reports_change_rules_as_unchecked():
    # TLC decides state properties only; a capped run must not claim the rules hold.
    try:
        find_tlc()
    except TlcUnavailable as exc:
        pytest.skip(f"TLC unavailable: {exc}")
    spec = transfer_model("tlc", checked=True)
    result = validate_spec(spec, tlc=True, max_states=1, tlc_timeout=15)
    assert result.verdict != "PASS"
    unchecked = [
        f for f in result.exploration_findings if f.code.value == "transition.ensure_not_checked"
    ]
    assert unchecked and all(f.location.startswith("action:") for f in unchecked)
