"""Lifecycle fixture warnings use all admitted canonical roots per slot."""

from enum import Enum

import pytest

from analint import Action, Entity, Initial, Lifecycle, Reachable, Scenario, Scope, Set, Spec
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Tier(Enum):
    BASIC = "basic"
    NONE = "none"
    PARTIAL = "partial"


class Client(Entity):
    tier: Tier = Lifecycle(initial=Tier.BASIC, transitions={Tier.NONE: [Tier.PARTIAL]})


def fixture_warnings(result):
    return [
        finding
        for finding in result.structural_findings
        if finding.code == Code.UNREACHABLE_LIFECYCLE_STATE
    ]


@pytest.mark.parametrize("mode", ["sliced", "whole", "fast", "tlc"])
def test_canonical_override_seeds_lifecycle(mode):
    if mode == "tlc":
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))

    submit = Action(
        id="submit", pre=[Client.tier == Tier.NONE], effect=[Set(Client.tier, Tier.PARTIAL)]
    )
    from_none = Scenario(
        id="from_none",
        action=submit,
        given=[Client(tier=Tier.NONE)],
        then=[Client.tier == Tier.PARTIAL],
    )
    spec = Spec(
        id="sample",
        name="Lifecycle root override",
        initial=Initial(given=[Client(tier=Tier.NONE)]),
        actions=[submit],
        scenarios=[from_none],
        queries=[Reachable(Client.tier == Tier.PARTIAL, id="partial")],
    )

    result = validate_spec(
        spec,
        sliced=mode != "whole",
        fast=mode == "fast",
        tlc=mode == "tlc",
        max_states=1 if mode == "tlc" else None,
    )
    assert result.verdict == "PASS"
    assert result.scenario_results[0].passed
    assert result.query_results[0].status == "PASS"
    assert fixture_warnings(result) == []
    if mode == "tlc":
        assert result.query_results[0].backend == "tlc"

    payload = show(spec, "lifecycle", "Client.tier")
    assert payload["reachability_source"] == "declaration_default"
    assert payload["reachable"] == ["Tier.BASIC"]


def test_scoped_roots_are_unioned_per_slot_after_filtering():
    clients = Scope(Client, keys=["first", "second"], id="clients")
    first, second = clients["first"], clients["second"]
    inspect = Action(id="inspect")
    spec = Spec(
        id="sample",
        name="Scoped lifecycle roots",
        scopes=[clients],
        initial=Initial(
            vary=[first.tier, second.tier],
            where=[first.tier != Tier.PARTIAL, second.tier == Tier.BASIC],
        ),
        actions=[inspect],
        scenarios=[
            Scenario(id="seed", action=inspect, given=[first(tier=Tier.NONE)]),
            Scenario(id="descendant", action=inspect, given=[first(tier=Tier.PARTIAL)]),
            Scenario(id="other_slot", action=inspect, given=[second(tier=Tier.NONE)]),
        ],
    )

    result = validate_spec(spec)
    assert result.verdict == "PASS"
    assert all(scenario.passed for scenario in result.scenario_results)
    warnings = fixture_warnings(result)
    assert [finding.location for finding in warnings] == ["scenario:other_slot"]
    assert f"{second!r}.tier" in warnings[0].message


def test_fixture_warning_does_not_replace_transition_or_root_failures():
    invalid = Action(id="invalid", effect=[Set(Client.tier, Tier.BASIC)])
    scenario = Scenario(id="invalid_edge", action=invalid, given=[Client(tier=Tier.NONE)])
    spec = Spec(
        id="sample",
        name="Invalid lifecycle edge",
        initial=Initial(given=[Client(tier=Tier.NONE)]),
        actions=[invalid],
        scenarios=[scenario],
    )

    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert fixture_warnings(result) == []
    assert any(
        finding.code == Code.UNDECLARED_LIFECYCLE_EDGE
        for finding in result.scenario_results[0].findings
    )

    spec.explore_states = [Client.tier == Tier.BASIC]
    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert any(
        finding.code == Code.CANONICAL_INITIAL_ERROR for finding in result.exploration_findings
    )

    selected = validate_spec(spec, scenario_ids=["invalid_edge"])
    assert selected.verdict == "FAIL"
    assert selected.exploration_findings == []
    assert fixture_warnings(selected) == []
