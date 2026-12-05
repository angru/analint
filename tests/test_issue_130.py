"""Reachable must prove every initial state even when only a lock differs."""

from collections import deque
from enum import StrEnum
from random import Random

import pytest

from analint import Action, Entity, Field, Initial, Lifecycle, Reachable, Scope, Set, Spec
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code, Severity
from analint.validator.engine import validate_spec


class Phase(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class Job(Entity):
    phase: Phase = Lifecycle(  # ty: ignore[invalid-assignment]
        Phase.OPEN, transitions={Phase.OPEN: [Phase.CLOSED]}, terminal=[Phase.CLOSED]
    )
    touched: bool = False


class Progress(Entity):
    position: int = Field(0, ge=0, le=3)


@pytest.fixture(params=["sliced", "whole", "fast", "tlc-sliced", "tlc-whole"])
def check(request):
    mode = request.param
    tlc = mode.startswith("tlc")
    if tlc:
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(f"TLC unavailable: {exc}")

    def run(spec, *, selected=False):
        result = validate_spec(
            spec,
            checks=["query:goal"] if selected else None,
            sliced=not mode.endswith("whole"),
            fast=mode == "fast",
            tlc=tlc,
            max_states=1 if tlc else 100,
            tlc_timeout=15,
        )
        assert not [f for f in result.structural_findings if f.severity == Severity.ERROR]
        (query,) = result.query_results
        assert query.query_id == "goal"
        if tlc or mode == "fast":
            assert query.backend == ("tlc" if tlc else "fast"), query.findings
        assert result.verdict == query.status
        return query

    return run


def goal_reachable(phase: Phase, goal: int, edges: list[tuple[int, int, bool]]) -> bool:
    """Search one root in a plain graph, with no DSL evaluation or projection."""
    pending = deque([0])
    seen = {0}
    while pending:
        source = pending.popleft()
        if source == goal:
            return True
        for start, end, touches_job in edges:
            if source != start or end in seen or (touches_job and phase == Phase.CLOSED):
                continue
            seen.add(end)
            pending.append(end)
    return False


def test_reachable_keeps_terminal_root_obligation(check):
    finish = Action(
        id="finish",
        effect=[Set(Job.touched, True)],  # ty: ignore[invalid-argument-type]
    )
    query = Reachable(
        Job.touched,  # ty: ignore[invalid-argument-type]
        initial=Initial(vary=[Job.phase]),
        id="goal",
    )
    spec = Spec(id="lock", name="Terminal root", actions=[finish], queries=[query])

    witnesses = [goal_reachable(phase, 1, [(0, 1, True)]) for phase in Phase]
    assert witnesses == [True, False]
    result = check(spec)
    assert result.status == ("PASS" if all(witnesses) else "FAIL")
    assert any(f.code == Code.NOT_REACHABLE for f in result.findings)
    assert any(
        f.code == Code.INITIAL_STATE and "Job.phase=Phase.CLOSED" in f.message
        for f in result.findings
    )


def test_seeded_lock_graphs_match_per_root_search(check):
    jobs = Scope(Job, keys=["a"])
    job = jobs["a"]
    rng = Random(130)
    outcomes = set()
    for trial in range(4):
        # The open root can always reach the goal. The locked root has to find
        # a route through edges that only modify Progress.
        edges = [(0, 1, True), (1, 3, True)]
        edges.extend(
            (source, target, bool(rng.randrange(2)))
            for source, target in [(0, 2), (1, 2), (2, 1), (2, 3)]
        )
        touch = Set(job.touched, True)
        actions = [
            Action(
                id=f"move_{source}_{target}",
                pre=[Progress.position == source],  # ty: ignore[invalid-argument-type]
                effect=[
                    Set(Progress.position, target),  # ty: ignore[invalid-argument-type]
                    *([touch] if touches_job else []),
                ],
            )
            for source, target, touches_job in edges
        ]
        spec = Spec(
            id="random_locks",
            name=f"Lock graph {trial}",
            initial=Initial(vary=[job.phase]),
            actions=actions,
            queries=[
                Reachable(
                    Progress.position == 3,  # ty: ignore[invalid-argument-type]
                    id="goal",
                )
            ],
        )
        expected = "PASS" if all(goal_reachable(phase, 3, edges) for phase in Phase) else "FAIL"
        outcomes.add(expected)
        result = check(spec, selected=True)
        assert result.status == expected, (trial, edges, result.findings)
    assert outcomes == {"PASS", "FAIL"}
