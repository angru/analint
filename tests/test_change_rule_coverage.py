"""Coverage regressions for independent action change rules."""

import pytest

from analint import (
    Action,
    Add,
    AlwaysHolds,
    Bound,
    Entity,
    Field,
    ForAll,
    Implies,
    Old,
    Reachable,
    Scope,
    Set,
    Spec,
    Sum,
)
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Counter(Entity):
    value: int = Field(0, ge=0, le=9)


class Policy(Entity):
    limit: int = Field(0, ge=0, le=9)


def test_an_incomplete_rule_does_not_consume_the_query_budget():
    update = Action(id="update", effect=[Set(Counter.value, 1)], ensures=[Old(Policy.limit) <= 9])
    increase_limit = Action(
        id="increase_limit",
        pre=[Policy.limit < 9],
        effect=[Add(Policy.limit, 1)],
    )
    query = AlwaysHolds(Counter.value <= 1, id="counter_ok")
    spec = Spec(id="s", name="S", actions=[update, increase_limit], queries=[query])
    result = validate_spec(spec, max_states=3)

    [checked] = result.query_results
    assert checked.status == "PASS"
    assert result.verdict == "INCONCLUSIVE"
    assert [(f.code, f.location) for f in result.exploration_findings] == [
        (Code.ENSURE_NOT_CHECKED, "action:update")
    ]


@pytest.mark.parametrize("fast", [False, True])
def test_selected_check_uses_its_own_roots_and_action_scope(fast):
    update = Action(id="update", effect=[Set(Counter.value, 1)], ensures=[Old(Policy.limit) == 0])
    unrelated = Action(id="idle", ensures=[Old(Policy.limit) < 0])
    query = Reachable(Counter.value == 1, id="updated", given_any=[[Policy()], [Policy(limit=1)]])
    spec = Spec(id="s", name="S", actions=[update, unrelated], queries=[query])
    result = validate_spec(spec, checks=["updated"], fast=fast)

    assert result.query_results[0].status == "PASS"
    assert result.verdict == "FAIL"
    [finding] = result.exploration_findings
    assert finding.code is Code.ENSURE_VIOLATED
    assert finding.location == "action:update"
    assert "query:updated" in finding.message
    assert "init #2 ⊢ update" in finding.message


@pytest.mark.parametrize("fast", [False, True])
def test_effectless_edge_checks_both_old_quantifiers_and_absent_reads(fast):
    slots = Scope(Policy, keys=["a", "b"], initially_present=False)
    slot = slots["a"]
    member = Bound("member", slots)
    # The quantifier runs on the old slot set. Its binding remains available
    # inside the nested Old on the bound field.
    stable = Old(ForAll(member, Old(member.limit) == member.limit))
    idle = Action(
        id="idle",
        ensures=[
            Implies(stable == True, Old(Sum(member, member.limit)) == 1),  # noqa: E712
            Old(slot.limit) == slot.limit,
        ],
    )
    spec = Spec(id="s", name="S", actions=[idle])
    result = validate_spec(spec, fast=fast)
    assert result.verdict == "FAIL"
    assert {f.code for f in result.exploration_findings} == {
        Code.ENSURE_VIOLATED,
        Code.ENSURE_EVALUATION_ERROR,
    }
    assert all(f.location == "action:idle" for f in result.exploration_findings)
    assert all("[after: idle]" in f.message for f in result.exploration_findings)
