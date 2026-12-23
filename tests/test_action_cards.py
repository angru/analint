"""Action cards must preserve all conditions and the meaning of named expressions."""

import json
from types import ModuleType

import pytest
from typer.testing import CliRunner

from analint import Action, Entity, Param, Scenario, Set, Spec
from analint.cli import app
from analint.reporter.cards import action_cards

MODEL = """
from analint import Action, And, Entity, Event, Expect, Not, Or, Scenario, Set, Spec

class Cart(Entity):
    items: int = 0

class Paid(Event):
    count: int

total = Cart.items + 1
nonempty = Cart.items > 0
eligible = And(nonempty, Not(Or(Cart.items == 2, Cart.items == 3)))
rules = [eligible, Cart.items < 10]
pay = Action(id="pay", name="Pay for cart", description="Confirm payment.",
    pre=[*rules, nonempty, Cart.items > 0, eligible],
    explore_pre=[Cart.items != 9], effect=[Set(Cart.items, total)],
    post=[nonempty], ensures=[Cart.items > 0], emits=[Paid(count=total)])
clear = Action(id="clear", pre=[eligible])
accepted = Scenario(id="accepted", action=pay, given=[Cart(items=1)])
refused = Scenario(id="refused", action=pay, given=[Cart()], expected=Expect.FAIL)
spec = Spec(id="shop", name="Shop", entities=[Cart], events=[Paid],
    actions=[pay, clear], scenarios=[accepted, refused])
"""


@pytest.fixture
def show(tmp_path):
    (tmp_path / "spec.py").write_text(MODEL)

    def invoke(*args, code=0):
        result = CliRunner().invoke(app, ["show", *args, "-p", str(tmp_path)])
        assert result.exit_code == code, (result.output, result.exception)
        return result.output

    return invoke


def _conditions(text):
    return text.split("**Allowed when**\n\n")[1].split("\n\n")[0].splitlines()


def test_every_precondition_appears_in_order_even_if_repeated_or_structurally_equal(show):
    full = json.loads(show("action", "pay"))
    card = show("action", "pay", "--card")
    assert _conditions(card) == [
        "- `eligible`",
        "- `Cart.items < 10`",
        "- `nonempty`",
        "- `Cart.items > 0`",
        "- `eligible`",
    ]
    expanded = show("action", "pay", "--card", "--expand", "eligible", "--expand", "nonempty")
    assert _conditions(expanded) == [f"- `{p}`" for p in full["pre"]]
    assert "AND(Cart.items > 0, NOT(OR(Cart.items == 2, Cart.items == 3)))" in expanded
    assert "AND(nonempty, NOT(OR(" in show("action", "pay", "--card", "--expand", "eligible")
    assert "Cart.items = total" in card and "Paid(count=total)" in card
    assert "Cart.items = (Cart.items + 1)" in show("action", "pay", "--card", "--expand", "total")
    assert "Cart.items != 9" in card and "**Postconditions**" in card and "**Ensures**" in card
    assert "**Expect acceptance**\n\n- `accepted`" in card
    assert "**Expect refusal**\n\n- `refused`" in card
    assert json.loads(show("action", "pay")) == full


def test_all_cards_include_transitive_definitions_once_for_review(show):
    cards = show("action", "--card")
    assert cards == show("action", "--card")
    assert cards.index("## `clear`") < cards.index("## `pay`") < cards.index("## Named expressions")
    assert cards.count("eligible = AND(nonempty, NOT(OR(") == 1
    assert cards.count("nonempty = Cart.items > 0") == 1
    assert cards.count("total = (Cart.items + 1)") == 1


@pytest.mark.parametrize(
    "args",
    [
        ["action", "pay", "--expand", "eligible"],
        ["action", "pay", "--card", "--expand", "typo"],
        ["action", "missing", "--card"],
        ["entity", "Cart", "--card"],
    ],
)
def test_bad_request_does_not_silently_return_an_unrelated_card(show, args):
    show(*args, code=2)


class Counter(Entity):
    n: int = 0


def test_names_from_different_modules_do_not_hide_each_other():
    left, right = ModuleType("left"), ModuleType("right")
    vars(left)["ready"] = Counter.n > 0
    vars(right)["ready"] = Counter.n < 5
    action = Action(id="go", pre=[vars(left)["ready"], vars(right)["ready"]])
    spec = Spec(id="s", name="S", actions=[action])
    cards = action_cards(spec, [left, right], "go", ["left.ready"])
    assert "Counter.n > 0" in cards and "right.ready" in cards


def test_family_cards_keep_variants_and_examples_with_their_own_declaration():
    first = Param("n", 1)
    second = Param("n", 2)
    a = Action(id="set", params=[first], where=[first > 0], effect=[Set(Counter.n, first)])
    b = Action(id="set", params=[second], effect=[Set(Counter.n, second)])
    sc = Scenario(id="two", action=b.bind(n=2))
    spec = Spec(id="s", name="S", actions=[a, b], scenarios=[sc])
    _, one, two = action_cards(spec, [], None, []).split("## `set`")
    assert "n > 0" in one and "set(n=1)" in one and "two" not in one
    assert "set(n=2)" in two and "two" in two and "set(n=1)" not in two
    assert "Counter.n = 2" in action_cards(spec, [], "set(n=2)", [])
