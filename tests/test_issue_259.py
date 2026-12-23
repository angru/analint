"""A cold query can exhaust its first arena after computing the reachable states."""

import pytest

from analint import Action, Add, And, Entity, Field, NoDeadEnd, Reachable, Set, Spec
from analint.backends.fast import check, native
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


def test_focused_counter_replays_the_entire_witness():
    # The 14-bit counter fits the small native arena, but computing its
    # closure and all witness layers in the same arena exceeds the node limit.
    class Counter(Entity):
        low: int = Field(0, ge=0, le=31)
        mid: int = Field(0, ge=0, le=31)
        high: int = Field(0, ge=0, le=15)

    tick = Action(id="tick", pre=[Counter.low < 31], effect=[Add(Counter.low, 1)])
    carry = Action(
        id="carry",
        pre=[Counter.low == 31, Counter.mid < 31],
        effect=[Set(Counter.low, 0), Add(Counter.mid, 1)],
    )
    roll = Action(
        id="roll",
        pre=[Counter.low == 31, Counter.mid == 31, Counter.high < 15],
        effect=[Set(Counter.low, 0), Set(Counter.mid, 0), Add(Counter.high, 1)],
    )
    target = Reachable(And(Counter.low == 0, Counter.mid == 31, Counter.high == 7), id="target")
    spec = Spec(id="counter", name="Counter", actions=[tick, carry, roll], queries=[target])
    result = validate_spec(spec, fast=True, checks=["target"], max_states=2)
    (row,) = result.query_results
    assert (row.status, row.backend, row.states_explored) == ("PASS", "bdd", 16384)
    block = (["tick"] * 31 + ["carry"]) * 31
    assert row.trace == (block + ["tick"] * 31 + ["roll"]) * 7 + block
    assert not result.exploration_findings


@pytest.mark.parametrize("failure", ["once", "always", "deadline"])
def test_query_retry_keeps_defects_and_respects_limits(monkeypatch, failure):
    class State(Entity):
        ready: bool = False

    advance = Action(
        id="advance",
        effect=[Set(State.ready, True)],
        post=[State.ready == False],  # noqa: E712
    )
    query = NoDeadEnd(State.ready == True, id="ready")  # noqa: E712
    spec = Spec(id="ready", name="Ready", actions=[advance], queries=[query])
    original = check._query_result
    attempts = []

    def decide(graph, *args, **kwargs):
        attempts.append(graph.bdd.handle)
        if failure == "deadline":
            raise native.RouteDeadline("test deadline")
        if failure == "always" or len(attempts) == 1:
            raise native.LimitReached("test node limit")
        return original(graph, *args, **kwargs)

    monkeypatch.setattr(check, "_query_result", decide)
    result = validate_spec(spec, fast=True, checks=["ready"], explain_work=True)
    (row,) = result.query_results
    assert len(attempts) == (1 if failure == "deadline" else 2)
    assert row.backend == ("bdd" if failure == "once" else "stock")
    assert result.verdict == "FAIL"
    codes = {f.code for f in result.exploration_findings}
    assert Code.POSTCONDITION_VIOLATED in codes
    assert (Code.FAST_LIMIT_REACHED in codes) == (failure != "once")
    if failure == "once":
        assert attempts[0] != attempts[1]
        assert result.exploration_work
        assert any(
            stage["stage"] == "closure_cache_hit" and stage["location"] == "query:ready"
            for stage in result.exploration_work["stages"]
        )


@pytest.mark.parametrize(
    ("failures", "sizes", "backend"),
    [
        ([native.Unsupported, native.LimitReached], [2, 1, 1], "bdd"),
        ([native.LimitReached] * 3, [2, 2, 1], "stock"),
    ],
)
def test_whole_graph_passes_only_an_unused_retry_to_the_slice(
    monkeypatch, failures, sizes, backend
):
    class State(Entity):
        ready: bool = False
        other: bool = False

    advance = Action(id="advance", effect=[Set(State.ready, True)])
    unrelated = Action(id="unrelated", effect=[Set(State.other, True)])
    query = NoDeadEnd(State.ready == True, id="ready")  # noqa: E712
    spec = Spec(id="ready", name="Ready", actions=[advance, unrelated], queries=[query])
    original = check._query_result
    attempts = []

    def decide(graph, *args, **kwargs):
        attempts.append(len(graph.spec.actions))
        if len(attempts) <= len(failures):
            raise failures[len(attempts) - 1]("test failure")
        return original(graph, *args, **kwargs)

    monkeypatch.setattr(check, "_query_result", decide)
    result = validate_spec(spec, fast=True)
    (row,) = result.query_results
    assert (row.status, row.backend) == ("PASS", backend)
    assert attempts == sizes
