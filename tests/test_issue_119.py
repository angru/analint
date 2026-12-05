"""Presence in Action.pre is declarative, and real evaluation defects stay visible."""

from collections import deque
from itertools import permutations
from pathlib import Path
from random import Random

import pytest

from analint import (
    Action,
    And,
    Assert,
    Bound,
    Create,
    Delete,
    Entity,
    Expect,
    Field,
    Flow,
    Initial,
    Min,
    Not,
    Or,
    Param,
    Predicate,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code, Severity, ValidationResult
from analint.validator.engine import validate, validate_spec

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
STOCK_AND_FAST = ["sliced", "whole", "fast"]
ENGINES = [*STOCK_AND_FAST, "tlc-sliced", "tlc-whole"]


class Item(Entity):
    ready: bool = False


class Audit(Entity):
    removed: bool = False


class Counter(Entity):
    n: int = Field(0, ge=0, le=3)


def _options(engine: str) -> dict:
    options = {"sliced": not engine.endswith("whole")}
    if engine == "fast":
        options["fast"] = True
    if engine.startswith("tlc"):
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(f"TLC unavailable: {exc}")
        return {**options, "tlc": True, "max_states": 1, "tlc_timeout": 15}
    return options


def _check_path(engine: str, result: ValidationResult, trace: list[str]) -> None:
    [query] = result.query_results
    assert (query.status, query.trace) == ("PASS", trace), query.findings
    assert result.verdict == "PASS", (
        result.exploration_findings,
        result.scenario_results,
        result.flow_results,
    )
    if engine == "fast":
        assert query.backend == "fast"
    elif engine.startswith("tlc"):
        assert query.backend == "tlc"


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    "ordering",
    [*permutations(("present", "ready")), ("ready",)],
    ids=["presence-first", "field-first", "implicit-presence"],
)
def test_issue_example_all_orders_and_implicit_presence(engine, ordering):
    items = Scope(Item, keys=["a"], id="items", initially_present=False)
    a = items["a"]
    add = Action(id="add", effect=[Create(a)])
    conditions = {"present": Present(a), "ready": a.ready == False}  # noqa: E712
    finish = Action(
        id="finish", pre=[conditions[name] for name in ordering], effect=[Set(a.ready, True)]
    )
    blocked = Scenario(id="absent", name="Absent slot", action=finish, expected=Expect.FAIL)
    journey = Flow(
        id="journey",
        given=[],
        steps=[add, finish, Assert(a.ready == True)],  # noqa: E712
    )
    spec = Spec(
        id="example",
        name="Issue reproduction",
        scopes=[items],
        actions=[add, finish],
        scenarios=[blocked],
        flows=[journey],
        queries=[Reachable(And(Present(a), a.ready == True), id="done")],  # noqa: E712
    )
    result = validate_spec(spec, **_options(engine))
    _check_path(engine, result, ["add", "finish"])
    [scenario] = result.scenario_results
    assert scenario.passed
    assert Code.EXPECTED_REJECTION in {finding.code for finding in scenario.findings}
    [flow] = result.flow_results
    assert (flow.passed, flow.trace) == (True, ["add", "finish"])


@pytest.mark.parametrize("engine", ENGINES)
def test_bound_delete_infers_its_target_and_can_read_an_explicitly_guarded_peer(engine):
    items = Scope(Item, keys=["a", "peer"], id="items", initially_present=False)
    a, peer = items["a"], items["peer"]
    target = Param("target", items)
    add = Action(id="add", effect=[Create(a), Create(peer, ready=True)])
    remove = Action(
        id="remove",
        params=[target],
        pre=[target.ready == False, peer.ready == True, Present(peer)],  # noqa: E712
        effect=[Delete(target), Set(Audit.removed, True)],  # ty: ignore[invalid-argument-type]
    )
    bound = remove.bind(target=a)
    missing_peer = Scenario(
        id="missing_peer",
        name="A separate peer must be present",
        action=bound,
        given=[a(), Audit()],
        expected=Expect.FAIL,
    )
    spec = Spec(
        id="pairs",
        name="Guarded deletion",
        actions=[add, remove],
        scenarios=[missing_peer],
        queries=[
            Reachable(
                And(Audit.removed == True, Not(Present(a))),  # noqa: E712  # ty: ignore[invalid-argument-type]
                id="removed",
            )
        ],
    )
    result = validate_spec(spec, **_options(engine))
    _check_path(engine, result, ["add", bound.id])
    assert result.scenario_results[0].passed


@pytest.mark.parametrize("engine", STOCK_AND_FAST)
@pytest.mark.parametrize("kind", ["peer", "create_target"])
def test_unguarded_scoped_reads_have_static_diagnostics(engine, kind):
    items = Scope(Item, keys=["a", "peer"], id="items", initially_present=False)
    a, peer = items["a"], items["peer"]
    target = peer if kind == "peer" else a
    effect = Set(a.ready, True) if kind == "peer" else Create(a)
    unsafe = Action(
        id="unsafe",
        # The disjunction can be true even when the slot is absent.
        pre=[Or(Present(target), Not(Present(target))), target.ready == True],  # noqa: E712
        effect=[effect],
    )
    result = validate_spec(
        Spec(
            id="unsafe_model",
            name="Unsafe read",
            actions=[unsafe],
            queries=[Reachable(Present(a), id="present")],
        ),
        **_options(engine),
    )
    assert any(
        finding.severity is Severity.WARNING
        and finding.location == "action:unsafe"
        and repr(target) in finding.message
        and "ready" in finding.message
        for finding in result.structural_findings
    ), result.structural_findings
    assert result.verdict == "FAIL"
    assert any(finding.code == Code.EVALUATION_ERROR for finding in result.exploration_findings)


@pytest.mark.parametrize("engine", STOCK_AND_FAST)
def test_create_of_an_occupied_slot_cannot_hide_a_precondition_defect(engine):
    items = Scope(Item, keys=["occupied"], id="items", initially_present=False)
    occupied = items["occupied"]
    pool_scope = Scope(Counter, keys=["empty"], id="pool_scope", initially_present=False)
    member = Bound("member", pool_scope)
    # This aggregate is structurally valid but raises because its domain is empty.
    broken = Action(id="broken", pre=[Min(member, member.n) == 0], effect=[Create(occupied)])
    case = Scenario(
        id="occupied",
        name="Occupied target and broken guard",
        given=[occupied()],
        action=broken,
        expected=Expect.FAIL,
    )
    flow = Flow(id="occupied_flow", given=case.given, steps=[broken])
    spec = Spec(
        id="defect",
        name="Precondition defect",
        initial=Initial(given=[occupied()]),
        actions=[broken],
        scenarios=[case],
        flows=[flow],
        queries=[Reachable(Present(occupied), id="occupied_reachable")],
    )
    result = validate_spec(spec, **_options(engine))
    assert result.verdict == "FAIL"
    [scenario] = result.scenario_results
    assert not scenario.passed
    assert Code.EVALUATION_ERROR in {finding.code for finding in scenario.findings}
    [journey] = result.flow_results
    assert not journey.passed
    assert Code.EVALUATION_ERROR in {finding.code for finding in journey.findings}
    assert (Code.EVALUATION_ERROR, "action:broken") in {
        (finding.code, finding.location) for finding in result.exploration_findings
    }


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("example", "defects"),
    [
        ("coin", {"supply_never_overflows": Code.PROPERTY_VIOLATED}),
        (
            "trollbridge",
            {"no_softlock": Code.DEAD_END, "hp_never_negative": Code.PROPERTY_VIOLATED},
        ),
    ],
)
def test_existing_example_defects_remain_reported(engine, example, defects):
    options = _options(engine)
    if engine.startswith("tlc"):
        # TLC can check the safety properties. The recoverability check uses native search.
        defects = {query: code for query, code in defects.items() if code != Code.DEAD_END}
        options["checks"] = list(defects)
    result = validate(EXAMPLES / example, **options)
    assert result.verdict == "FAIL"
    reported = {
        (query.query_id, finding.code)
        for query in result.query_results
        if query.status == "FAIL"
        for finding in query.findings
        if finding.severity is Severity.ERROR
    }
    assert defects.items() <= reported
    if engine.startswith("tlc"):
        assert all(query.backend == "tlc" for query in result.query_results)


def _distances(edges: list[tuple[int, int]]) -> dict[int, int]:
    distances = {-1: 0}  # -1 is the absent slot
    pending = deque([-1])
    while pending:
        source = pending.popleft()
        for start, end in edges:
            if source == start and end not in distances:
                distances[end] = distances[source] + 1
                pending.append(end)
    return distances


@pytest.mark.parametrize("engine", STOCK_AND_FAST)
def test_seeded_slot_graph_matches_independent_search(engine):
    rng = Random(119)
    slots = Scope(Counter, keys=["cell"], id="slots", initially_present=False)
    cell = slots["cell"]
    for seed_case in range(5):
        edges = [
            (-1, 0),
            (0, 1),
            (1, -1),
            *rng.sample([(source, end) for source in range(2) for end in (-1, 0, 1, 2)], 3),
        ]
        actions = []
        for index, (source, end) in enumerate(edges):
            if source == -1:
                actions.append(Action(id=f"a{index}", effect=[Create(cell, n=end)]))
                continue
            pre: list[Predicate] = [cell.n == source]
            if rng.choice([True, False]):
                pre.append(Present(cell))
            rng.shuffle(pre)
            effect = Delete(cell) if end == -1 else Set(cell.n, end)
            actions.append(Action(id=f"a{index}", pre=pre, effect=[effect]))

        distances = _distances(edges)
        for goal in (1, 2, 3):
            spec = Spec(
                id=f"seed_{seed_case}_{goal}",
                name="Seeded slot graph",
                actions=actions,
                queries=[Reachable(And(Present(cell), cell.n == goal), id="goal")],
            )
            result = validate_spec(spec, **_options(engine))
            assert not [f for f in result.exploration_findings if f.severity is Severity.ERROR]
            [query] = result.query_results
            expected = distances.get(goal)
            assert query.status == ("PASS" if expected is not None else "FAIL"), (edges, goal)
            assert (None if query.trace is None else len(query.trace)) == expected, (edges, goal)
            if engine == "fast":
                assert query.backend == "fast"
