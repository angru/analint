"""Regression tests for conditional values beyond the issue acceptance cases."""

from enum import Enum, StrEnum

import pytest

from analint import (
    Action,
    Add,
    BoolValue,
    Bound,
    Entity,
    If,
    Invariant,
    Lookup,
    Not,
    Param,
    Present,
    Scope,
    Set,
    Spec,
    Subtract,
    Sum,
)
from analint.reporter.base import Code, Severity
from analint.validator.engine import validate_spec
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import compile_operand, resolve
from analint.validator.structural import validate_structural


class Method(Enum):
    CARD = "card"
    PREPAID = "prepaid"
    EWALLET = "ewallet"


class Client(Entity):
    prepaid_due: int = 0


@pytest.mark.parametrize("rail", list(Method))
@pytest.mark.parametrize("amount", [500, 1000])
def test_prepaid_amount_matches_lookup_for_deposit_and_withdrawal(rail, amount):
    method = Param("method", Method)
    size = Param("amount", 500, 1000)
    mask = Lookup(method, {Method.CARD: 0, Method.PREPAID: 1, Method.EWALLET: 0})
    conditional = If(method == Method.PREPAID, size, 0)
    expected = amount if rail is Method.PREPAID else 0
    for direction, initial, due in ((Add, 0, expected), (Subtract, amount, amount - expected)):
        results = []
        for delta in (mask * size, conditional):
            family = Action(
                id=direction.__name__,
                params=[method, size],
                effect=[direction(Client.prepaid_due, delta)],
            )
            spec = Spec(id="payments", name="Payments", actions=[family])
            action = family.bind(method=rail, amount=amount)
            result = step(spec, action, {Client: Client(prepaid_due=initial)})
            assert result.outcome is Outcome.ACCEPTED
            results.append(result.post_context[Client].prepaid_due)
        assert results == [due, due]


@pytest.mark.parametrize("fast", [False, True])
def test_invariant_checks_fallback_in_an_absent_slot(fast):
    scope = Scope(Client, keys=["client"], initially_present=False, id="clients")
    client = scope["client"]
    invariant = Invariant(If(Not(Present(client)), 2, client.prepaid_due) == 1, id="fallback")
    spec = Spec(id="clients", name="Clients", invariants=[invariant])
    result = validate_spec(spec, fast=fast)
    assert result.verdict == "FAIL"
    assert result.invariant_results[0].status == "FAIL"


def test_condition_rejects_python_truthiness():
    class Flag(Entity):
        enabled: bool = True

    with pytest.raises(TypeError, match="If needs"):
        If(1, 2, 3)
    expression = If(Flag.enabled, 2, 3)
    context = {Flag: Flag(enabled=1)}
    for run in (lambda: resolve(expression, context), lambda: compile_operand(expression)(context)):
        with pytest.raises(TypeError, match="must evaluate to a boolean"):
            run()
    assert resolve(If(True, 7, Flag.enabled), {}) == 7
    assert resolve(If(False, Flag.enabled, 7), {}) == 7


class Label(StrEnum):
    FIRST = "first"
    SECOND = "second"


@pytest.mark.parametrize("fallback", [Label.SECOND, "plain"])
def test_conditional_string_field_accepts_str_enum_arms(fallback):
    class Choice(Entity):
        enabled: bool = True
        label: str = ""

    action = Action(
        id="choose", effect=[Set(Choice.label, If(Choice.enabled, Label.FIRST, fallback))]
    )
    spec = Spec(id="choices", name="Choices", actions=[action])
    assert not [f for f in validate_structural(spec) if f.severity is Severity.ERROR]

    for enabled, expected in ((True, Label.FIRST), (False, fallback)):
        result = step(spec, action, {Choice: Choice(enabled=enabled)})
        assert result.outcome is Outcome.ACCEPTED
        assert result.post_context[Choice].label is expected


@pytest.mark.parametrize(
    ("effect", "message"),
    [(Set, "BoolValue cannot be used in effect expression"), (Add, "Add amount cannot use")],
)
def test_conditional_arm_rejects_bool_value_arithmetic(effect, message):
    class Counter(Entity):
        enabled: bool = True
        count: int = 0

    value = If(Counter.enabled, 0, If(Counter.enabled, BoolValue(Counter.enabled) + 1, 0))
    action = Action(id="update", effect=[effect(Counter.count, value)])
    spec = Spec(id="counters", name="Counters", actions=[action])
    findings = [f for f in validate_structural(spec) if f.severity is Severity.ERROR]
    assert [f.code for f in findings] == [Code.TYPE_CONFLICT]
    assert message in findings[0].message


def test_sum_rejects_bool_value_in_conditional_arm():
    class Item(Entity):
        enabled: bool = True

    items = Scope(Item, keys=["item"], id="items")
    item = Bound("item", items)
    total = Sum(item, If(item.enabled, BoolValue(item.enabled), False))
    action = Action(id="sum", effect=[Set(Client.prepaid_due, total)])
    spec = Spec(id="totals", name="Totals", actions=[action])
    findings = [f for f in validate_structural(spec) if f.severity is Severity.ERROR]
    assert [f.code for f in findings] == [Code.TYPE_CONFLICT]
    assert "BoolValue cannot be used in effect expression" in findings[0].message
