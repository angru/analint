# DSL comparisons with boolean literals build predicates.
# ruff: noqa: E712
# Class-level fields build DSL nodes at runtime but have their value types in ty.
# ty: ignore[invalid-argument-type, invalid-assignment]

"""Public behavior once invariant failures no longer stop exploration."""

from collections import deque
from random import Random

import pytest

from analint import (
    Action,
    Add,
    AlwaysHolds,
    Create,
    DeadActions,
    Delete,
    Entity,
    Field,
    In,
    Initial,
    Invariant,
    Lifecycle,
    NoDeadEnd,
    Not,
    Present,
    Reachable,
    Scope,
    Set,
    Spec,
    Unreachable,
)
from analint.reporter.base import Code, Severity, ValidationResult
from analint.validator.engine import validate_spec

MODES = [
    pytest.param(True, False, id="sliced"),
    pytest.param(False, False, id="whole"),
    pytest.param(True, True, id="fast"),
]


def verdicts(result: ValidationResult) -> dict[str, str]:
    assert not [f for f in result.structural_findings if f.severity == Severity.ERROR]
    return {q.query_id: q.status for q in result.query_results} | {
        inv.invariant_id: inv.status for inv in result.invariant_results
    }


def assert_violation(result: ValidationResult, invariant_id: str, trace: list[str]) -> None:
    [check] = [inv for inv in result.invariant_results if inv.invariant_id == invariant_id]
    assert check.status == "FAIL"
    assert check.trace == trace
    assert any(
        finding.code == Code.INVARIANT_VIOLATED and finding.location == f"invariant:{invariant_id}"
        for finding in [*check.findings, *result.exploration_findings]
    )


def bfs[State](
    root: State, outgoing: dict[State, list[tuple[str, State]]]
) -> tuple[set[State], set[str]]:
    """Explore a plain adjacency table using only its action-labelled edges."""
    pending = deque([root])
    seen = {root}
    fired: set[str] = set()
    while pending:
        for action, target in outgoing[pending.popleft()]:
            fired.add(action)
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return seen, fired


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_issue_115_unrelated_invariant_changes_neither_query(sliced, fast):
    class Light(Entity):
        on: bool = False

    class Counter(Entity):
        n: int = Field(1, ge=0, le=3)

    spec = Spec(
        id="m",
        name="m",
        actions=[
            Action(id="switch_on", effect=[Set(Light.on, True)]),
            Action(id="switch_off", effect=[Set(Light.on, False)]),
            Action(id="grow", pre=[Counter.n < 2], effect=[Add(Counter.n, 1)]),
        ],
        invariants=[Invariant(Counter.n == 1, id="inv")],
        queries=[
            NoDeadEnd(Light.on == True, id="recover"),
            Reachable(Light.on == True, id="reach", given_any=[[Counter(n=1)], [Counter(n=2)]]),
        ],
    )
    result = validate_spec(spec, sliced=sliced, fast=fast)

    assert verdicts(result) == {"recover": "PASS", "reach": "PASS", "inv": "FAIL"}
    assert_violation(result, "inv", ["grow"])
    assert result.verdict == "FAIL"


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_violating_roots_are_witnesses_and_can_take_actions(sliced, fast):
    class Counter(Entity):
        n: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="roots",
        name="Roots",
        initial=Initial(vary=[Counter.n], where=[Counter.n <= 1]),
        actions=[
            Action(id="start", pre=[Counter.n == 0], effect=[Set(Counter.n, 1)]),
            Action(id="finish", pre=[Counter.n == 1], effect=[Set(Counter.n, 2)]),
        ],
        invariants=[Invariant(Counter.n != 0, id="positive")],
        queries=[
            Reachable(Counter.n == 0, given=[Counter(n=0)], id="at_own_root"),
            Reachable(Counter.n == 2, given=[Counter(n=0)], id="from_own_root"),
            Reachable(Counter.n == 2, id="from_every_canonical_root"),
            NoDeadEnd(Counter.n == 2, id="recover"),
            DeadActions(id="firing"),
        ],
    )
    result = validate_spec(spec, sliced=sliced, fast=fast)

    assert verdicts(result) == {
        "at_own_root": "PASS",
        "from_own_root": "PASS",
        "from_every_canonical_root": "PASS",
        "recover": "PASS",
        "firing": "PASS",
        "positive": "FAIL",
    }
    queries = {query.query_id: query for query in result.query_results}
    assert queries["at_own_root"].trace == []
    assert queries["from_own_root"].trace == ["start", "finish"]
    assert_violation(result, "positive", [])


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_search_reports_a_second_invariant_beyond_the_first_violation(sliced, fast):
    class Counter(Entity):
        n: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="steps",
        name="Steps",
        actions=[
            Action(id="enter", pre=[Counter.n == 0], effect=[Set(Counter.n, 1)]),
            Action(id="leave", pre=[Counter.n == 1], effect=[Set(Counter.n, 2)]),
        ],
        invariants=[
            Invariant(Counter.n != 1, id="skip_middle"),
            Invariant(Counter.n != 2, id="skip_end"),
        ],
        queries=[
            AlwaysHolds(Counter.n < 2, id="always"),
            Unreachable(Counter.n == 2, id="never"),
            NoDeadEnd(Counter.n == 2, id="recover"),
            DeadActions(id="firing"),
        ],
    )
    result = validate_spec(spec, sliced=sliced, fast=fast)

    assert verdicts(result) == {
        "always": "FAIL",
        "never": "FAIL",
        "recover": "PASS",
        "firing": "PASS",
        "skip_middle": "FAIL",
        "skip_end": "FAIL",
    }
    assert_violation(result, "skip_middle", ["enter"])
    assert_violation(result, "skip_end", ["enter", "leave"])
    queries = {query.query_id: query for query in result.query_results}
    assert queries["never"].trace == ["enter", "leave"]
    if fast:
        # Exercise symbolic search and replay through the violation.
        assert queries["never"].backend == "fast"


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_create_delete_can_pass_through_an_invariant_violation(sliced, fast):
    class Item(Entity):
        n: int = 0

    class Receipt(Entity):
        issued: bool = False

    items = Scope(Item, keys=["slot"], initially_present=False)
    slot = items["slot"]
    spec = Spec(
        id="presence",
        name="Presence",
        scopes=[items],
        actions=[
            Action(id="create", pre=[Receipt.issued == False], effect=[Create(slot)]),
            Action(id="delete", effect=[Delete(slot), Set(Receipt.issued, True)]),
        ],
        invariants=[Invariant(Not(Present(slot)), id="empty")],
        queries=[
            Reachable(Receipt.issued == True, id="issued"),
            NoDeadEnd(Receipt.issued == True, id="recover"),
            DeadActions(id="firing"),
        ],
    )
    result = validate_spec(spec, sliced=sliced, fast=fast)

    assert verdicts(result) == {
        "issued": "PASS",
        "recover": "PASS",
        "firing": "PASS",
        "empty": "FAIL",
    }
    assert_violation(result, "empty", ["create"])
    assert result.query_results[0].trace == ["create", "delete"]


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_lifecycle_can_finish_after_violation_and_terminal_lock_still_applies(sliced, fast):
    class Ticket(Entity):
        phase: str = Lifecycle(
            initial="new",
            transitions={"new": ["open"], "open": ["sealed"]},
            terminal=["sealed"],
        )
        edited: bool = False

    spec = Spec(
        id="lifecycle",
        name="Lifecycle",
        actions=[
            Action(id="open", pre=[Ticket.phase == "new"], effect=[Set(Ticket.phase, "open")]),
            Action(id="seal", pre=[Ticket.phase == "open"], effect=[Set(Ticket.phase, "sealed")]),
            Action(id="edit", pre=[Ticket.phase == "sealed"], effect=[Set(Ticket.edited, True)]),
        ],
        invariants=[Invariant(Ticket.phase != "open", id="never_open")],
        queries=[
            Reachable(Ticket.phase == "sealed", id="sealed"),
            Unreachable(Ticket.edited == True, id="locked"),
            NoDeadEnd(Ticket.phase == "sealed", id="can_seal"),
            NoDeadEnd(Ticket.phase == "new", id="can_reopen"),
            DeadActions(id="firing"),
        ],
    )
    result = validate_spec(spec, sliced=sliced, fast=fast)

    assert verdicts(result) == {
        "sealed": "PASS",
        "locked": "PASS",
        "can_seal": "PASS",
        "can_reopen": "FAIL",
        "firing": "FAIL",
        "never_open": "FAIL",
    }
    assert_violation(result, "never_open", ["open"])
    queries = {query.query_id: query for query in result.query_results}
    trap = queries["can_reopen"]
    assert trap.trace == ["open"]
    assert any(finding.code == Code.DEAD_END for finding in trap.findings)
    firing = queries["firing"]
    [dead_actions] = [finding for finding in firing.findings if finding.code == Code.DEAD_ACTIONS]
    assert "edit" in dead_actions.message
    assert "seal" not in dead_actions.message


@pytest.mark.parametrize(("sliced", "fast"), MODES)
@pytest.mark.parametrize("seed", range(16))
def test_random_graphs_agree_with_independent_bfs(seed, sliced, fast):
    class Node(Entity):
        value: int = Field(0, ge=0, le=4)

    class Noise(Entity):
        on: bool = False

    rng = Random(seed)
    nodes = range(5)
    roots = [(0, False), (3, False)]
    goal = rng.choice([0, 2, 4])
    allowed = {0, 2} if seed % 2 else {0, 2, 3}
    edges = [(0, 1), (1, 2), *rng.sample([(i, j) for i in nodes for j in nodes], 3)]
    outgoing: dict[tuple[int, bool], list[tuple[str, tuple[int, bool]]]] = {}
    actions: list[Action] = []
    for value in nodes:
        for on in (False, True):
            outgoing[value, on] = [("off" if on else "on", (value, not on))]
    for index, (source, target) in enumerate(edges):
        action_id = f"edge_{index}"
        for on in (False, True):
            outgoing[source, on].append((action_id, (target, on)))
        actions.append(
            Action(id=action_id, pre=[Node.value == source], effect=[Set(Node.value, target)])
        )
    actions += [
        Action(id="on", pre=[Noise.on == False], effect=[Set(Noise.on, True)]),
        Action(id="off", pre=[Noise.on == True], effect=[Set(Noise.on, False)]),
    ]

    reachable_by_root = {root: bfs(root, outgoing) for root in outgoing}
    reached = {root: reachable_by_root[root][0] for root in outgoing}
    reachable = set().union(*(reached[root] for root in roots))
    fired = set().union(*(reachable_by_root[root][1] for root in roots))
    goals = {(goal, False), (goal, True)}
    expected = {
        "reachable": all(goals & reached[root] for root in roots),
        "unreachable": not goals & reachable,
        "always": all(value in allowed for value, _ in reachable),
        "recover": all(goals & reached[state] for state in reachable),
        "firing": fired == {action.id for action in actions},
        "allowed": all(value in allowed for value, _ in reachable),
        "quiet": all(not on for _, on in reachable),
    }

    spec = Spec(
        id="random",
        name="Random graph",
        initial=Initial(vary=[Node.value], where=[In(Node.value, [0, 3])]),
        actions=actions,
        invariants=[
            Invariant(In(Node.value, sorted(allowed)), id="allowed"),
            Invariant(Noise.on == False, id="quiet"),
        ],
        queries=[
            Reachable(Node.value == goal, id="reachable"),
            Unreachable(Node.value == goal, id="unreachable"),
            AlwaysHolds(In(Node.value, sorted(allowed)), id="always"),
            NoDeadEnd(Node.value == goal, id="recover"),
            DeadActions(id="firing"),
        ],
    )
    want = {check: "PASS" if holds else "FAIL" for check, holds in expected.items()}
    result = validate_spec(spec, sliced=sliced, fast=fast)
    assert verdicts(result) == want, (goal, edges)
