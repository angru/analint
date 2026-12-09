# Class-level fields are typed as their values, so DSL comparisons look like bools.
# ty: ignore[invalid-argument-type, invalid-assignment, unsupported-operator]
from random import Random

import pytest

from analint import Action, Entity, Event, If, Invariant, Reachable, Scenario, Set, Spec
from analint.query import show
from analint.reporter.base import Code, QueryStatus
from analint.validator.engine import validate_spec


class Request(Event):
    verified: bool


class Sample(Entity):
    blocked: bool = False
    value: int = 0


def sample_spec(blocked_value: int, open_value: int, *, event_gate: bool = True) -> Spec:
    block = Action(
        id="block",
        pre=[Request.verified] if event_gate else [],
        effect=[Set(Sample.blocked, True)],
    )
    update = Action(
        id="update",
        effect=[Set(Sample.value, If(Sample.blocked, blocked_value, open_value))],
    )
    return Spec(
        id="sample",
        name="Event-gated action and a safety property",
        actions=[block, update],
        scenarios=[
            Scenario(
                id="local",
                action=block,
                given=[Sample(), Request(verified=True)],
                then=[Sample.blocked],
            )
        ],
        invariants=[Invariant(Sample.value >= 0, id="safe")],
    )


def test_event_gated_dependency_can_preserve_invariant():
    spec = sample_spec(1, 2)
    for sliced in (True, False):
        stock = validate_spec(spec, sliced=sliced, fast=False)
        assert stock.invariant_results[0].status == QueryStatus.INCONCLUSIVE
        assert stock.invariant_results[0].states_explored == 2
        assert stock.scenario_results[0].passed

    fast = validate_spec(spec, fast=True, checks=["safe"])
    result = fast.invariant_results[0]
    assert result.status == QueryStatus.PASS
    assert result.backend == "bdd"
    assert result.states_explored == 2
    assert result.trace is None
    assert any(
        finding.code == Code.ACTION_EXCLUDED and finding.location == "action:block"
        for finding in fast.exploration_findings
    )


def test_symbolic_proof_cannot_supply_a_reachability_witness():
    spec = sample_spec(1, 2)
    spec.queries = [Reachable(Sample.value == 1, id="needs_event")]
    result = validate_spec(spec, fast=True, checks=["safe", "needs_event"])
    assert result.invariant_results[0].status == QueryStatus.PASS
    assert result.query_results[0].status == QueryStatus.INCONCLUSIVE
    assert result.query_results[0].trace is None


def test_concrete_violation_keeps_its_trace():
    spec = sample_spec(1, -1)
    stock = validate_spec(spec, fast=False, checks=["safe"]).invariant_results[0]
    fast = validate_spec(spec, fast=True, checks=["safe"]).invariant_results[0]
    assert fast.status == stock.status == QueryStatus.FAIL
    assert fast.trace == stock.trace == ["update"]
    assert fast.states_explored == stock.states_explored == 2


def test_invariant_evaluation_error_after_event_effect_prevents_proof():
    spec = sample_spec(1, 2)
    spec.invariants = [Invariant(1 // (Sample.value - 1) <= 1, id="safe")]
    result = validate_spec(spec, fast=True, checks=["safe"]).invariant_results[0]
    assert result.status == QueryStatus.INCONCLUSIVE
    assert result.trace is None


def test_invariant_proof_preserves_concrete_transition_defects():
    spec = sample_spec(1, 2)
    spec.actions[1].post = [Sample.value < 2]
    result = validate_spec(spec, fast=True, checks=["safe"])
    assert result.invariant_results[0].status == QueryStatus.PASS
    assert any(
        finding.code == Code.POSTCONDITION_VIOLATED and finding.location == "action:update"
        for finding in result.exploration_findings
    )


def test_event_effect_cannot_use_an_exploration_limit_to_hide_violation():
    spec = sample_spec(1, 2)
    spec.actions[0].effect.append(Set(Sample.value, -1))
    spec.explore_states = [Sample.value >= 0]
    result = validate_spec(spec, fast=True, checks=["safe"]).invariant_results[0]
    assert result.status == QueryStatus.INCONCLUSIVE
    assert result.trace is None


def test_event_payload_in_effect_needs_a_payload_model():
    spec = sample_spec(1, 2)
    spec.actions[0].effect = [Set(Sample.blocked, Request.verified)]
    result = validate_spec(spec, fast=True, checks=["safe"]).invariant_results[0]
    assert result.status == QueryStatus.INCONCLUSIVE
    assert result.trace is None
    assert show(spec, "action", "block")["pre"]


@pytest.mark.parametrize("seed", range(16))
def test_event_effect_proof_matches_stock_with_arbitrary_event_availability(seed):
    random = Random(seed)
    blocked_value, open_value = (random.randint(-4, 4) for _ in range(2))
    spec = sample_spec(blocked_value, open_value)
    unrestricted = sample_spec(blocked_value, open_value, event_gate=False)
    stock = validate_spec(unrestricted, fast=False, checks=["safe"]).invariant_results[0]
    fast = validate_spec(spec, fast=True, checks=["safe"]).invariant_results[0]

    if stock.status == QueryStatus.PASS:
        assert fast.status == stock.status
        assert fast.backend == "bdd"
    elif open_value < 0:
        assert fast.status == stock.status == QueryStatus.FAIL
        assert fast.trace == ["update"]
    else:
        assert stock.status == QueryStatus.FAIL
        assert fast.status == QueryStatus.INCONCLUSIVE
        assert fast.trace is None


def test_unprovable_event_gated_action_keeps_the_stock_fallback_reason():
    from analint import Add, And, Field

    class Job(Entity):
        value: int = Field(0, ge=0, le=2, saturate=True)
        tries: int = 0
        done: bool = False

    class Paid(Event):
        amount: int = 0

    pay = Action(id="pay", pre=[Paid.amount == 1], effect=[Add(Job.value, 1), Set(Job.done, True)])
    retry = Action(id="retry", pre=[Job.tries < 3], effect=[Add(Job.value, 1), Add(Job.tries, 1)])
    inv = Invariant(And(Job.tries < 5, Job.done == False), id="bounded")  # noqa: E712
    spec = Spec(id="jobs", name="Jobs", actions=[pay, retry], invariants=[inv])

    result = validate_spec(spec, fast=True).invariant_results[0]

    assert [(a.engine, a.outcome) for a in result.attempts] == [
        ("bdd", "unsupported"),
        ("stock", "inconclusive"),
    ]
    assert result.attempts[0].reason == "excluded actions prevent a symbolic invariant proof"
