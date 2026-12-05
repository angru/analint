"""Reachability witnesses survive evaluation defects found with more states."""

from random import Random
from typing import cast

import pytest

from analint import Action, Add, Delete, Entity, Field, If, Or, Reachable, Scope, Spec
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.models.entity import FieldDescriptor
from analint.reporter.base import Code, QueryResult, Severity, ValidationResult
from analint.reporter.json_reporter import result_to_dict
from analint.validator.engine import validate_spec


class Counter(Entity):
    n: int = Field(1, ge=0, le=20)


number = cast(FieldDescriptor, Counter.n)


def _assert_witness(result: ValidationResult, *, error: bool) -> QueryResult:
    [query] = result.query_results
    assert (query.status, result.verdict) == ("PASS", "PASS"), query.findings
    assert any(f.code == Code.WITNESS for f in query.findings)
    errors = [f for f in query.findings if f.code == Code.QUERY_EVALUATION_ERROR]
    assert bool(errors) == error, query.findings
    assert all(f.location == "query:reach" and f.severity == Severity.WARNING for f in errors)
    return query


@pytest.mark.parametrize("sliced", [True, False], ids=["sliced", "whole"])
@pytest.mark.parametrize("budget", [1, 5, 17, 1000])
def test_same_query_at_several_budgets(sliced: bool, budget: int) -> None:
    spec = Spec(
        id="late_error",
        name="Late error",
        actions=[Action(id="up", pre=[number < 20], effect=[Add(number, 1)])],
        queries=[Reachable(Or(number == 2, 1 // (number - 18) == 7), id="reach")],
    )
    result = validate_spec(spec, sliced=sliced, max_states=budget)
    if budget == 1:
        assert result.query_results[0].status == result.verdict == "INCONCLUSIVE"
        return

    query = _assert_witness(result, error=budget == 1000)
    assert query.trace == ["up"]
    if budget == 1000:
        report = result_to_dict(result)
        [payload] = report["queries"]
        assert report["verdict"] == payload["status"] == "PASS"
        assert payload["trace"] == ["up"]
        assert {f["code"] for f in payload["findings"]} >= {
            "query.witness",
            "query.evaluation_error",
        }
        assert result.effective_verdict(strict=True) == "FAIL"


@pytest.mark.parametrize("sliced", [True, False], ids=["sliced", "whole"])
def test_error_before_witness_can_still_be_resolved(sliced: bool) -> None:
    spec = Spec(
        id="early_error",
        name="Early error",
        actions=[Action(id="up", pre=[number < 4], effect=[Add(number, 1)])],
        queries=[Reachable(Or(number == 3, 1 // (number - 1) == 7), id="reach")],
    )
    prefix = validate_spec(spec, sliced=sliced, max_states=1)
    [query] = prefix.query_results
    assert query.status == prefix.verdict == "INCONCLUSIVE", query.findings
    assert any(f.code == Code.QUERY_EVALUATION_ERROR for f in query.findings)

    complete = validate_spec(spec, sliced=sliced, max_states=20)
    assert _assert_witness(complete, error=True).trace == ["up", "up"]


def _closure(root: int, increments: tuple[int, int]) -> set[int]:
    reached = {root}
    pending = [root]
    while pending:
        state = pending.pop()
        for step in increments:
            target = state + step
            if target <= 8 and target not in reached:
                reached.add(target)
                pending.append(target)
    return reached


@pytest.mark.parametrize(
    "sliced,fast", [(True, False), (False, False), (True, True)], ids=["sliced", "whole", "fast"]
)
def test_seeded_multi_root_reachability(sliced: bool, fast: bool) -> None:
    rng = Random(116)
    outcomes = set()
    for _ in range(16):
        roots = rng.sample(range(6), 2)
        first, second = sorted(rng.sample(range(1, 4), 2))
        increments = (first, second)
        goal, fault = rng.sample(range(9), 2)
        closures = [_closure(root, increments) for root in roots]
        witnesses = sum(goal in closure for closure in closures)
        error = any(fault in closure for closure in closures)
        outcomes.add((witnesses, error))
        spec = Spec(
            id="random_roots",
            name="Random roots",
            actions=[
                Action(
                    id="first",
                    pre=[number <= 8 - first],
                    effect=[Add(number, first)],
                ),
                Action(
                    id="second",
                    pre=[number <= 8 - second],
                    effect=[Add(number, second)],
                ),
            ],
            queries=[
                Reachable(
                    Or(number == goal, 1 // (number - fault) == 7),
                    id="reach",
                    given_any=[[Counter(n=root)] for root in roots],
                )
            ],
        )
        result = validate_spec(spec, sliced=sliced, fast=fast, max_states=64)
        [query] = result.query_results
        case = (roots, increments, goal, fault, closures)
        if fast:
            assert query.backend == "fast", (case, query.findings)
        if witnesses == len(roots):
            assert result.verdict == "PASS", (case, query.findings)
            _assert_witness(result, error=error)
        else:
            assert (query.status, result.verdict) == ("FAIL", "FAIL"), (case, query.findings)
            assert any(f.code == Code.QUERY_EVALUATION_ERROR for f in query.findings) == error, case
            assert not any(f.code == Code.WITNESS for f in query.findings), case
    assert outcomes == {(0, False), (0, True), (1, True), (2, False), (2, True)}


@pytest.mark.parametrize(
    "sliced,fast,tlc",
    [
        (True, False, False),
        (False, False, False),
        (True, True, False),
        (True, False, True),
        (False, False, True),
    ],
    ids=["sliced", "whole", "fast", "tlc-sliced", "tlc-whole"],
)
def test_presence_fault_on_a_branch_after_the_witness(sliced: bool, fast: bool, tlc: bool) -> None:
    if tlc:
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))

    class Sample(Entity):
        value: int = Field(0, ge=0, le=1)

    samples = Scope(Sample, keys=["sample"])
    sample = samples["sample"]
    spec = Spec(
        id="presence_fault",
        name="Presence fault",
        scopes=[samples],
        actions=[
            Action(id="up", pre=[number < 5], effect=[Add(number, 1)]),
            Action(id="remove", pre=[number == 4], effect=[Delete(sample)]),
        ],
        queries=[Reachable(Or(number == 3, If(number == 4, sample.value, 0) == 1), id="reach")],
    )
    budget = 1 if tlc else 64
    if tlc:
        [native] = validate_spec(spec, sliced=sliced, max_states=budget).query_results
        assert native.status == "INCONCLUSIVE"
    result = validate_spec(
        spec, sliced=sliced, fast=fast, tlc=tlc, max_states=budget, tlc_timeout=20 if tlc else None
    )
    if tlc or fast:
        assert result.query_results[0].backend == ("tlc" if tlc else "fast"), result.query_results[
            0
        ].findings
    assert _assert_witness(result, error=True).trace == ["up", "up"]
