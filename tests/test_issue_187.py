"""Witnesses check the concrete output of emitted events."""

import pytest

from analint import Action, Emitted, Entity, Event, Field, Flow, Scenario, Set, Spec
from analint.query import show
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Reward(Event):
    cents: int


class Account(Entity):
    balance: int = 0


def _witnesses(issue, reward, *, given=(), prefix=()):
    return Spec(
        id="sample",
        name="Event payload assertion",
        actions=[*prefix, issue],
        scenarios=[Scenario(id="local", action=issue, given=list(given), then=[reward])],
        flows=[Flow(id="journey", given=list(given), steps=[*prefix, issue, reward])],
    )


def _assert_results(result, passed):
    assert not result.structural_findings
    assert result.is_successful is passed
    assert result.scenario_results[0].passed is passed
    assert result.flow_results[0].passed is passed


@pytest.mark.parametrize(
    "options",
    [{}, {"sliced": False}, {"fast": True}, {"tlc": True}],
    ids=["sliced", "no-slice", "fast", "tlc"],
)
@pytest.mark.parametrize("cents", [1, 2])
def test_reward_reproduction(options, cents):
    issue = Action(id="issue", emits=[Reward(cents=cents)])
    spec = _witnesses(issue, Emitted(Reward, cents=1))
    result = validate_spec(spec, **options)

    _assert_results(result, passed=cents == 1)
    if cents == 2:
        for findings, code in (
            (result.scenario_results[0].findings, Code.EVENT_NOT_EMITTED),
            (result.flow_results[0].findings, Code.CHECKPOINT_EVENT_NOT_EMITTED),
        ):
            finding = next(finding for finding in findings if finding.code == code)
            assert "Reward(cents=1)" in finding.message
            assert "Reward(cents=2)" in finding.message


def test_show_and_match_the_post_state_payload():
    issue = Action(
        id="issue", effect=[Set(Account.balance, 1)], emits=[Reward(cents=Account.balance)]
    )
    spec = _witnesses(issue, Emitted(Reward, cents=1), given=[Account()])

    _assert_results(validate_spec(spec), passed=True)
    assert show(spec, "scenario", "local")["then"] == ["emitted: Reward(cents=1)"]
    assert show(spec, "flow", "journey")["steps"] == ["issue", "emitted: Reward(cents=1)"]


def test_flow_keeps_prior_emissions_with_their_original_values():
    before = Action(id="before", emits=[Reward(cents=Account.balance)])
    issue = Action(
        id="issue", effect=[Set(Account.balance, 2)], emits=[Reward(cents=Account.balance)]
    )
    spec = _witnesses(issue, Emitted(Reward, cents=1), given=[Account(balance=1)], prefix=[before])
    result = validate_spec(spec)

    assert not result.scenario_results[0].passed
    assert result.flow_results[0].passed


def test_match_all_requested_fields_on_one_instance_and_ignore_omitted_fields():
    class TaggedReward(Reward):
        source: str

    issue = Action(
        id="issue",
        emits=[TaggedReward(cents=1, source="first"), TaggedReward(cents=2, source="later")],
    )
    for fields, passed in [
        ({"cents": 2}, True),
        ({"cents": 2, "source": "later"}, True),
        ({"cents": 1, "source": "later"}, False),
    ]:
        result = validate_spec(_witnesses(issue, Emitted(TaggedReward, **fields)))
        _assert_results(result, passed)
    message = result.scenario_results[0].findings[0].message
    assert "TaggedReward(cents=1, source='first')" in message
    assert "TaggedReward(cents=2, source='later')" in message


def test_bare_class_matches_by_type_only_and_given_is_never_an_emission():
    given = [Reward(cents=1)]
    issue = Action(id="issue", emits=[Reward])
    _assert_results(validate_spec(_witnesses(issue, Emitted(Reward))), passed=True)
    result = validate_spec(_witnesses(issue, Emitted(Reward, cents=1), given=given))
    _assert_results(result, passed=False)
    assert "no payload" in result.flow_results[0].findings[0].message

    quiet = Action(id="quiet")
    _assert_results(validate_spec(_witnesses(quiet, Emitted(Reward), given=given)), passed=False)


@pytest.mark.parametrize(
    ("fields", "message"),
    [({"cent": 1}, "no payload field 'cent'"), ({"cents": Account.balance}, "concrete value")],
)
def test_invalid_matchers_fail_structural_validation(fields, message):
    issue = Action(id="issue", emits=[Reward(cents=1)])
    result = validate_spec(_witnesses(issue, Emitted(Reward, **fields)))

    assert not result.is_successful
    assert not result.scenario_results and not result.flow_results
    assert {
        finding.location
        for finding in result.structural_findings
        if finding.code == Code.INVALID_ENTRY and message in finding.message
    } == {"scenario:local", "flow:journey"}


def test_a_matching_emission_cannot_hide_a_payload_materialization_defect():
    class PositiveReward(Event):
        cents: int = Field(ge=1)

    issue = Action(
        id="issue", emits=[PositiveReward(cents=1), PositiveReward(cents=Account.balance)]
    )
    result = validate_spec(_witnesses(issue, Emitted(PositiveReward, cents=1), given=[Account()]))
    _assert_results(result, passed=False)
    for witness in [result.scenario_results[0], result.flow_results[0]]:
        assert any(finding.code == Code.FIELD_CONSTRAINT for finding in witness.findings)
