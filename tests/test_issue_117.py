"""Public recoverability checks with an explicit scope of starting states."""

from collections import deque
from pathlib import Path
from random import Random

import pytest

from analint import (
    Action,
    Bound,
    Entity,
    Field,
    ForAll,
    In,
    Min,
    NoDeadEnd,
    Scope,
    Set,
    Spec,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code, QueryResult, Severity, ValidationResult
from analint.validator.engine import prepare_model, validate_spec

MODES = [
    pytest.param(True, False, id="sliced"),
    pytest.param(False, False, id="whole"),
    pytest.param(True, True, id="fast"),
]
BROKER = Path(__file__).resolve().parents[1] / "examples" / "broker"


class Node(Entity):
    n: int = Field(0, ge=0, le=5)


def _query_result(result: ValidationResult, *, symbolic: bool = False) -> QueryResult:
    assert not [f for f in result.structural_findings if f.severity == Severity.ERROR]
    [query] = result.query_results
    if symbolic:
        assert query.backend == "fast", (query, result.exploration_findings)
    return query


def _edge(name: str, source: int, target: int) -> Action:
    return Action(
        id=name,
        pre=[Node.n == source],  # ty: ignore[invalid-argument-type]
        effect=[Set(Node.n, target)],  # ty: ignore[invalid-argument-type]
    )


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_broker_recovery_requires_support(sliced: bool, fast: bool) -> None:
    prepared = prepare_model(BROKER)
    assert not prepared.load_errors
    broker = prepared.spec
    assert broker is not None
    [query] = [q for q in broker.queries if q.id == "verification_never_stuck"]
    [reopen] = [a for a in broker.actions if a.id == "support_reopens_identity"]

    def check(actions: list[Action]) -> QueryResult:
        probe = Spec(
            id=broker.id,
            name=broker.name,
            actions=actions,
            initial=broker.initial,
            max_states=broker.max_states,
            queries=[query],
        )
        return _query_result(
            validate_spec(probe, checks=[query.id], sliced=sliced, fast=fast), symbolic=fast
        )

    assert check(broker.actions).status == "PASS"
    locked = check([action for action in broker.actions if action is not reopen])
    assert locked.status == "FAIL"
    assert Code.DEAD_END in {finding.code for finding in locked.findings}
    assert locked.trace and locked.trace[-1] == "lock_identity"


@pytest.mark.parametrize(("sliced", "fast"), MODES)
@pytest.mark.parametrize("enter_scope", [False, True])
def test_where_filters_obligations_and_keeps_paths_through_other_states(
    sliced: bool, fast: bool, enter_scope: bool
) -> None:
    actions = [
        _edge("enter_detour", 0, 4),
        _edge("enter_scope", 0, 1),
        _edge("leave_scope", 1, 2),
        _edge("finish", 2, 3),
    ]
    if enter_scope:
        actions.append(_edge("become_stuck", 4, 5))
    query = NoDeadEnd(
        goal=Node.n == 3,  # ty: ignore[invalid-argument-type]
        where=In(Node.n, [1, 5]),  # ty: ignore[unknown-argument]
        id="recover",
    )
    spec = Spec(id="journey", name="Journey", actions=actions, queries=[query])
    result = _query_result(validate_spec(spec, sliced=sliced, fast=fast), symbolic=fast)

    # State 1 recovers through 2 to 3. The dead end at 4 is outside the scope.
    # State 5 is only reachable by going through 4, and is inside the scope.
    if enter_scope:
        assert result.status == "FAIL"
        assert Code.DEAD_END in {finding.code for finding in result.findings}
        assert result.trace == ["enter_detour", "become_stuck"]
    else:
        assert result.status == "PASS"


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_where_only_field_and_its_writer_are_kept_in_the_selected_slice(
    sliced: bool, fast: bool
) -> None:
    class Selection(Entity):
        included: bool = False

    query = NoDeadEnd(
        goal=Node.n == 1,  # ty: ignore[invalid-argument-type]
        where=Selection.included,  # ty: ignore[unknown-argument]
        id="recover",
    )
    spec = Spec(
        id="scope_writer",
        name="Scope writer",
        actions=[
            _edge("finish", 0, 1),
            _edge("get_stuck", 0, 2),
            Action(
                id="admit",
                pre=[Node.n == 2],  # ty: ignore[invalid-argument-type]
                effect=[Set(Selection.included, True)],  # ty: ignore[invalid-argument-type]
            ),
        ],
        queries=[query],
    )
    result = validate_spec(spec, checks=["recover"], sliced=sliced, fast=fast)
    recovery = _query_result(result, symbolic=fast)
    assert recovery.status == "FAIL"
    assert Code.DEAD_END in {finding.code for finding in recovery.findings}
    assert recovery.trace == ["get_stuck", "admit"]


@pytest.mark.parametrize(("sliced", "fast"), MODES)
@pytest.mark.parametrize("scope_value", [False, True])
def test_where_can_reference_an_entity_used_only_by_the_query(
    sliced: bool, fast: bool, scope_value: bool
) -> None:
    class Selection(Entity):
        included: bool = scope_value

    query = NoDeadEnd(
        goal=Node.n == 1,  # ty: ignore[invalid-argument-type]
        where=Selection.included,  # ty: ignore[unknown-argument]
        given_any=[[Node(n=0)], [Node(n=2)]],
        id="recover",
    )
    spec = Spec(
        id="scope_only", name="Scope only", actions=[_edge("finish", 0, 1)], queries=[query]
    )
    result = _query_result(validate_spec(spec, sliced=sliced, fast=fast), symbolic=fast)
    assert result.status == "FAIL"
    if scope_value:
        assert Code.DEAD_END in {finding.code for finding in result.findings}
    else:
        assert any(
            finding.code == Code.QUERY_VACUOUS
            and ("scope" in finding.message.lower() or "where" in finding.message.lower())
            for finding in result.findings
        )


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_a_root_with_no_selected_states_does_not_make_the_union_empty(
    sliced: bool, fast: bool
) -> None:
    query = NoDeadEnd(
        goal=Node.n == 1,  # ty: ignore[invalid-argument-type]
        where=In(Node.n, [1]),  # ty: ignore[unknown-argument]
        given_any=[[Node(n=2)], [Node(n=0)]],
        id="recover",
    )
    spec = Spec(
        id="multi_root", name="Multiple roots", actions=[_edge("finish", 0, 1)], queries=[query]
    )
    assert (
        _query_result(validate_spec(spec, sliced=sliced, fast=fast), symbolic=fast).status == "PASS"
    )


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_where_evaluation_error_is_reported(sliced: bool, fast: bool) -> None:
    slots = Scope(Node, keys=["empty"], initially_present=False)
    slot = Bound("slot", slots)
    query = NoDeadEnd(
        goal=ForAll(slot, slot.n >= 0),  # true on the empty scope
        where=Min(slot, slot.n) == 0,  # ty: ignore[unknown-argument]
        id="recover",
    )
    spec = Spec(id="empty_min", name="Empty minimum", queries=[query])
    result = _query_result(validate_spec(spec, sliced=sliced, fast=fast))
    assert result.status == "FAIL"
    assert Code.QUERY_EVALUATION_ERROR in {finding.code for finding in result.findings}


def _reached(start: int, edges: list[tuple[int, int]]) -> set[int]:
    reached = {start}
    pending = deque([start])
    while pending:
        state = pending.popleft()
        for source, target in edges:
            if source == state and target not in reached:
                reached.add(target)
                pending.append(target)
    return reached


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_random_graphs_match_independent_forward_search(sliced: bool, fast: bool) -> None:
    random = Random(117)
    states = range(6)
    candidates = [(a, b) for a in states for b in states if a != b]
    outcomes = set()
    for case in range(24):
        edges = random.sample(candidates, random.randrange(1, 13))
        scope = random.sample(list(states), random.randrange(7))
        goal = random.choice(states)
        required = _reached(0, edges).intersection(scope)
        expected = (
            "PASS" if required and all(goal in _reached(s, edges) for s in required) else "FAIL"
        )
        outcomes.add((bool(required), expected))
        query = NoDeadEnd(
            goal=Node.n == goal,  # ty: ignore[invalid-argument-type]
            where=In(Node.n, scope),  # ty: ignore[unknown-argument]
            id="recover",
        )
        spec = Spec(
            id=f"random_{case}",
            name="Random graph",
            actions=[_edge(f"edge_{a}_{b}", a, b) for a, b in edges],
            queries=[query],
        )
        result = _query_result(validate_spec(spec, sliced=sliced, fast=fast), symbolic=fast)
        assert result.status == expected, (case, edges, scope, goal)
        if not required:
            assert Code.QUERY_VACUOUS in {finding.code for finding in result.findings}

    assert outcomes == {(False, "FAIL"), (True, "FAIL"), (True, "PASS")}


def test_tlc_reports_that_scoped_recoverability_has_no_invariant_form() -> None:
    try:
        find_tlc()
    except TlcUnavailable as exc:
        pytest.skip(str(exc))

    query = NoDeadEnd(
        goal=Node.n == 3,  # ty: ignore[invalid-argument-type]
        where=In(Node.n, [1]),  # ty: ignore[unknown-argument]
        id="recover",
    )
    spec = Spec(
        id="tlc_boundary",
        name="TLC boundary",
        actions=[_edge("enter_scope", 0, 1), _edge("leave_scope", 1, 2), _edge("finish", 2, 3)],
        queries=[query],
    )
    result = _query_result(validate_spec(spec, max_states=1, tlc=True, tlc_timeout=5))
    assert result.status == "INCONCLUSIVE"
    assert Code.TLC_NO_INVARIANT_FORM in {finding.code for finding in result.findings}
