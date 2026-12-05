"""Invariant checks cover every distinct root set without changing query verdicts."""

import pytest

from analint import Action, Add, AlwaysHolds, Entity, Field, Initial, Invariant, Spec
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Counter(Entity):
    n: int = Field(0, ge=0, le=3)


@pytest.fixture(params=["sliced", "whole", "fast", "tlc", "tlc-whole"])
def mode(request):
    if request.param.startswith("tlc"):
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))
        return {"tlc": True, "max_states": 2, "sliced": request.param == "tlc"}
    return {"sliced": request.param != "whole", "fast": request.param == "fast"}


@pytest.fixture
def spec():
    return Spec(
        id="roots",
        name="Roots",
        actions=[Action(id="up", pre=[Counter.n > 0, Counter.n < 3], effect=[Add(Counter.n, 1)])],
        invariants=[Invariant(Counter.n < 3, id="bounded")],
        queries=[
            AlwaysHolds(Counter.n >= 0, id="canonical"),
            AlwaysHolds(Counter.n >= 0, id="one", given=[Counter(n=1)]),
            AlwaysHolds(Counter.n >= 0, id="same", initial=Initial(given=[Counter(n=1)])),
            AlwaysHolds(Counter.n >= 0, id="many", given_any=[[Counter()], [Counter(n=2)]]),
            AlwaysHolds(Counter.n >= 0, id="reordered", given_any=[[Counter(n=2)], [Counter()]]),
        ],
    )


def violations(findings):
    return [f.message for f in findings if f.code == Code.INVARIANT_VIOLATED]


def test_invariant_checks_each_distinct_root_set(spec, mode):
    result = validate_spec(spec, **mode)
    assert result.verdict == "FAIL"
    assert all(query.status == "PASS" for query in result.query_results)
    [checked] = result.invariant_results
    assert checked.status == "FAIL"
    assert checked.trace == ["up", "up"]
    assert checked.backend == ("tlc" if mode.get("tlc") else "fast" if mode.get("fast") else None)
    one, many = violations(checked.findings)
    assert "query:one (given)" in one and "up → up" in one
    assert "query:many (given_any)" in many and "init #2" in many
    assert "up" in many and "up → up" not in many
    assert violations(result.exploration_findings) == [one, many]


def test_selected_invariant_retains_canonical_witness_and_own_root_findings(spec, mode):
    spec.initial = Initial(given=[Counter(n=2)])
    result = validate_spec(spec, checks=["invariant:bounded"], **mode)
    assert result.verdict == "FAIL"
    assert result.query_results == []
    [checked] = result.invariant_results
    assert checked.trace == ["up"]
    canonical, one, many = violations(checked.findings)
    assert "query:" not in canonical
    assert "query:one (given)" in one
    assert "query:many (given_any)" in many


def test_query_only_selection_reports_own_root_violation_as_model_finding(spec, mode):
    result = validate_spec(spec, checks=["query:same"], **mode)
    assert result.verdict == "PASS"
    assert result.invariant_results == []
    assert not violations(result.exploration_findings)
    [finding] = violations(result.model_findings)
    assert "query:same (initial)" in finding and "up → up" in finding


def test_passing_query_roots_do_not_replace_an_unbuildable_canonical_state(mode):
    class Need(Entity):
        n: int

    spec = Spec(
        id="need",
        name="Need",
        actions=[Action(id="up", pre=[Need.n < 3], effect=[Add(Need.n, 1)])],
        invariants=[Invariant(Need.n <= 3, id="bounded")],
        queries=[AlwaysHolds(Need.n >= 0, id="own", given=[Need(n=1)])],
    )
    [checked] = validate_spec(spec, **mode).invariant_results
    assert checked.status == "NOT_CHECKED"
    assert [f.code for f in checked.findings] == [Code.INVARIANT_NOT_CHECKED]
