"""Review hints for examples whose data changes along with a rule."""

import json
from types import ModuleType

from typer.testing import CliRunner

from analint.cli import app
from analint.mcp_server import check_spec
from analint.reporter import Code
from analint.validator.example_constants import example_findings

HEADER = """from analint import Action, Assert, Entity, Expect, Field, Flow, Param, Refused, Scenario, Set, Spec

class Account(Entity):
    age: int = Field(default=0)

LIMIT = 3
"""

SIMPLE = (
    HEADER
    + """
archive = Action(pre=[Account.age >= LIMIT])
due = Scenario(action=archive, given=[Account(age=LIMIT)])
early = Scenario(action=archive, given=[Account(age=LIMIT-1)], expected=Expect.FAIL)
fixed = Scenario(action=archive, given=[Account(age=3)])
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive],scenarios=[due,early,fixed])
"""
)


def _hints(path, **options):
    data = check_spec(str(path), **options)
    assert data["verdict"] == "PASS", data
    codes = {Code.SHARED_EXAMPLE_CONSTANT, Code.SHARED_EXAMPLE_BOUNDARY}
    return [f for f in data["structural"] if f["code"] in codes]


def test_review_deduplicates_without_failing_strict_and_respects_selection(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(SIMPLE)
    [hint] = _hints(path)
    assert hint["severity"] == "INFO"
    assert hint["code"] == Code.SHARED_EXAMPLE_BOUNDARY
    assert "-1 in early (spec.py:10)" in hint["message"]
    assert hint["location"] == "spec.py:9"
    assert "LIMIT is shared by due and archive (spec.py:8)" in hint["message"]
    [other] = _hints(path, scenario_ids=["early"])
    assert other["code"] == Code.SHARED_EXAMPLE_CONSTANT
    assert "early" in other["message"]
    assert _hints(path, scenario_ids=["fixed"]) == []
    runner = CliRunner()
    args = ["check", str(path), "--strict"]
    text = runner.invoke(app, args)
    assert text.exit_code == 0 and "REVIEW" in text.stdout and "LIMIT" in text.stdout
    for compact in (False, True):
        result = runner.invoke(app, [*args, "-f", "json", *(["--compact"] if compact else [])])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == check_spec(str(path), compact=compact)
        assert "model.shared_example_boundary" in result.stdout


def test_relative_imports_named_helpers_and_fixture_data(tmp_path):
    pkg = tmp_path / "boundary_cases"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "rules.py").write_text(
        HEADER
        + """
def eligible(age):
    return LIMIT <= age

threshold = eligible(Account.age)
archive = Action(pre=[threshold])
"""
    )
    (pkg / "spec.py").write_text("""from analint import Spec, Scenario
from .rules import LIMIT as DAYS, archive, Account

sample = Account(age=DAYS)
due = Scenario(action=archive,given=[sample])
spec = Spec(id="sample", name="Sample", actions=[archive], entities=[Account], scenarios=[due])
""")
    [hint] = _hints(pkg)
    assert hint["location"] == "spec.py:4"
    assert "LIMIT" in hint["message"] and "rules.py:9" in hint["message"]


def test_table_uses_only_the_selected_rows_and_their_own_actions(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
archive = Action(pre=[Account.age >= LIMIT])
other = Action(pre=[Account.age > 0])
rows = [("unrelated",other,LIMIT),("fixed",archive,3),("moving",archive,LIMIT)]
samples = [
    Scenario(id=f"{label}_{i}",action=rule,given=[Account(age=days)])
    for i in (0,1)
    for label,rule,days in rows
]
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive,other],scenarios=samples)
"""
    )
    assert _hints(path, scenario_ids=["unrelated_0", "fixed_1"]) == []
    [hint] = _hints(path, scenario_ids=["moving_1"])
    assert "moving_1" in hint["message"]


def test_uses_bindings_instead_of_values_and_skips_shadowed_names(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
OTHER = 3
def eligible(LIMIT):
    return Account.age >= LIMIT
archive = Action(pre=[eligible(3)])
second = Action(pre=[Account.age >= LIMIT])
a = Scenario(action=archive, given=[Account(age=LIMIT)])
b = Scenario(action=second, given=[Account(age=OTHER)])
c = Scenario(action=second, given=[Account(age=3)], name=f"At {LIMIT}")
spec = Spec(id="sample",name="Sample",actions=[archive,second],entities=[Account],scenarios=[a,b,c])
"""
    )
    assert _hints(path) == []


def test_flow_refused_binding_and_asserted_effect(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
RESET = 1
age = Param("age", 2, 3)
archive = Action(params=[age], pre=[age >= LIMIT])
reset = Action(effect=[Set(Account.age, RESET)])
flow = Flow(given=[Account(age=5)], steps=[
    Refused(archive.bind(age=LIMIT-1)),reset,Assert(Account.age == RESET)
])
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive,reset],flows=[flow])
"""
    )
    hints = _hints(path)
    assert [f["message"].split()[0] for f in hints] == ["LIMIT", "RESET"]


def test_derived_check_and_unavailable_source(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
def ready():
    return Account.age >= LIMIT

review = Action(pre=[Account.age > 0])
due = Scenario(action=review, given=[Account(age=LIMIT)], then=[ready()])
spec = Spec(id="sample",name="Sample",actions=[review],entities=[Account],scenarios=[due])
"""
    )
    [hint] = _hints(path)
    assert "ready" in hint["message"]

    from analint.validator.engine import build_spec

    spec, modules, errors = build_spec(path)
    assert spec and not errors
    path.unlink()
    assert example_findings([*modules, ModuleType("no_source")], tmp_path, spec.scenarios) == []


def test_constant_alias_and_named_boundary_sample(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
THRESHOLD = LIMIT
EARLY = LIMIT - 1
archive = Action(pre=[Account.age >= THRESHOLD])
early = Scenario(action=archive, given=[Account(age=EARLY)], expected=Expect.FAIL)
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive],scenarios=[early])
"""
    )
    [hint] = _hints(path)
    assert hint["message"].startswith("LIMIT is shared by early and archive")


def test_referencing_an_existing_predicate_does_not_count_as_using_its_limit(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
ready = Account.age >= LIMIT
review = Action(pre=[ready])
due = Scenario(action=review, given=[Account(age=3)], then=[ready])
spec = Spec(id="sample",name="Sample",actions=[review],entities=[Account],scenarios=[due])
"""
    )
    assert _hints(path) == []


def test_compound_boundary_must_share_the_same_base_and_action(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
RESERVE = 1
archive = Action(pre=[Account.age + RESERVE >= LIMIT])
other = Action(pre=[Account.age >= LIMIT])
at = Scenario(action=archive, given=[Account(age=LIMIT-RESERVE)])
near = Scenario(action=archive, given=[Account(age=LIMIT-RESERVE-1)], expected=Expect.FAIL)
different_base = Scenario(action=archive, given=[Account(age=LIMIT+1)])
different_action = Scenario(action=other, given=[Account(age=LIMIT-RESERVE-1)], expected=Expect.FAIL)
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive,other],
    scenarios=[at,near,different_base,different_action])
"""
    )
    [pair] = _hints(path)
    assert pair["code"] == Code.SHARED_EXAMPLE_BOUNDARY
    assert "-1 in near" in pair["message"]
    [single] = _hints(path, scenario_ids=["at", "different_base", "different_action"])
    assert single["code"] == Code.SHARED_EXAMPLE_CONSTANT


def test_repeated_inputs_in_a_single_flow_can_form_a_pair(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
age = Param("age", 3, 4)
review = Action(params=[age], pre=[age <= LIMIT])
flow = Flow(given=[Account()], steps=[
    review.bind(age=LIMIT),
    Refused(review.bind(age=LIMIT+1)),
])
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[review],flows=[flow])
"""
    )
    [pair] = _hints(path)
    assert pair["code"] == Code.SHARED_EXAMPLE_BOUNDARY
    assert "+1" in pair["message"] and "spec.py:12" in pair["message"]


def test_unpaired_references_remain_available_and_compact_groups_are_separate(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
MAXIMUM = 8
MINIMUM = 1
archive = Action(pre=[Account.age >= LIMIT, Account.age <= MAXIMUM, Account.age >= MINIMUM])
at = Scenario(action=archive,given=[Account(age=LIMIT)])
early = Scenario(action=archive,given=[Account(age=LIMIT-1)],expected=Expect.FAIL)
low = Scenario(action=archive,given=[Account(age=MINIMUM)],expected=Expect.FAIL)
high = Scenario(action=archive,given=[Account(age=MAXIMUM)])
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[archive],scenarios=[at,early,low,high])
"""
    )
    assert len(_hints(path)) == 3
    assert {hint["code"]: hint["count"] for hint in _hints(path, compact=True)} == {
        Code.SHARED_EXAMPLE_CONSTANT: 2,
        Code.SHARED_EXAMPLE_BOUNDARY: 1,
    }
    args = ["check", str(path), "--strict"]
    full = CliRunner().invoke(app, args)
    assert full.exit_code == 0
    assert full.output.count("REVIEW") == 1 and "2 shared constants" in full.output
    scoped = CliRunner().invoke(app, [*args, "--only", "low", "--only", "high"])
    assert scoped.exit_code == 0
    assert "MINIMUM" in scoped.output and "MAXIMUM" in scoped.output
    assert "REVIEW" not in scoped.output


def test_literal_arithmetic_pairs_with_neighbor_without_folding_another_binding(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
CUTOFF = 22 * 60
OTHER = 1320
BEFORE = CUTOFF - 1
at_limit = Account.age >= CUTOFF
review = Action(effect=[Set(Account.age, 1)], pre=[at_limit])
due = Scenario(action=review, given=[Account(age=CUTOFF)])
early = Scenario(action=review, given=[Account(age=BEFORE)], expected=Expect.FAIL)
fixed = Scenario(action=review, given=[Account(age=OTHER)])
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[review],scenarios=[due,early,fixed])
"""
    )
    [pair] = _hints(path)
    assert pair["code"] == Code.SHARED_EXAMPLE_BOUNDARY
    assert pair["message"].startswith("CUTOFF is shared by due and review")
    assert "-1 in early" in pair["message"]
    assert _hints(path, scenario_ids=["fixed"]) == []


def test_field_equality_in_a_positional_action_expression_tracks_table_rows(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
from analint import If

def record(amount):
    return Action(effect=[Set(Account.age, amount)])

special = LIMIT == Account.age
amount = If(special, 10, 5)
review = record(amount)
samples = [
    Scenario(id=label, action=review, given=[Account(age=age)], then=[Account.age == result])
    for label, age, result in [("moving", LIMIT, 10), ("fixed", 3, 10)]
]
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[review],scenarios=samples)
"""
    )
    [hint] = _hints(path)
    assert hint["code"] == Code.SHARED_EXAMPLE_CONSTANT
    assert hint["message"].startswith("LIMIT is shared by moving and review")
    assert _hints(path, scenario_ids=["fixed"]) == []


def test_field_comparisons_ignore_bare_parameter_choices_and_metadata(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
choice = Param("choice", LIMIT, 7)
review = Action(params=[choice], pre=[choice == LIMIT], explore_pre=[Account.age == LIMIT])
selected = Scenario(action=review.bind(choice=LIMIT), given=[Account(age=LIMIT)])
other = Action(pre=[Account.age != LIMIT])
denied = Scenario(action=other, given=[Account(age=LIMIT)], expected=Expect.FAIL)
spec = Spec(id="sample",name="Sample",entities=[Account],actions=[review,other],scenarios=[selected,denied])
"""
    )
    assert _hints(path, scenario_ids=["selected"]) == []
    [hint] = _hints(path)
    assert hint["message"].startswith("LIMIT is shared by denied and other")


def test_table_samples_follow_a_field_default_in_an_emitted_decision(tmp_path):
    pkg = tmp_path / "parcel_cases"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "rules.py").write_text("""from analint import Action, Entity, Event, Field, If

CAP = 12

class Parcel(Entity):
    weight: int = 0
    capacity: int = Field(CAP, ge=0)

class Quote(Event):
    cost: int

fits = Parcel.weight <= Parcel.capacity
quote = Quote(cost=If(fits, 1, 2))
price = Action(emits=[quote])
""")
    path = pkg / "spec.py"
    source = """from analint import Emitted, Flow, Spec
from .rules import CAP as LIMIT, Parcel, Quote, price

def packed(parcel):
    return [parcel]

cases = [
    Flow(id=label, given=packed(Parcel(weight=weight,
        **({"capacity": cap} if cap != LIMIT else {}))),
        steps=[price, Emitted(Quote, cost=cost)])
    for label, weight, cap, cost in [
        ("at", LIMIT, LIMIT, 1),
        ("over", LIMIT + 1, LIMIT, 2),
        ("custom", LIMIT + 1, 20, 1),
    ]
]
spec = Spec(id="sample",name="Sample",actions=[price],flows=cases)
"""
    path.write_text(source)
    [hint] = _hints(pkg)
    assert hint["code"] == Code.SHARED_EXAMPLE_BOUNDARY
    assert hint["location"] == "spec.py:12"
    assert "CAP is shared by at and price (rules.py:12)" in hint["message"]
    assert "Parcel.capacity defaults to CAP (rules.py:7)" in hint["message"]
    assert "+1 in over (spec.py:13)" in hint["message"]
    assert _hints(pkg, checks=["custom"]) == []
    [one] = _hints(pkg, checks=["over"])
    assert one["code"] == Code.SHARED_EXAMPLE_CONSTANT
    path.write_text(source.replace("LIMIT, LIMIT,", "12, LIMIT,").replace("LIMIT + 1,", "13,"))
    assert _hints(pkg) == []


def test_default_match_requires_the_compared_input_and_no_independent_override(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
OTHER = 3
class Cart(Entity):
    count: int = 0
    limit: int = Field(default=LIMIT)
    note: int = 0

order = Action(pre=[Cart.limit >= Cart.count])
moving = Scenario(action=order, given=[Cart(count=LIMIT)])
fixed = Scenario(action=order, given=[Cart(count=OTHER)])
override = Scenario(action=order, given=[Cart(count=LIMIT, limit=3)])
unrelated = Scenario(action=order, given=[Cart(count=3, note=LIMIT)])
expanded = Scenario(action=order, given=[Cart(count=LIMIT, **{"limit": 3})])
spec = Spec(id="sample",name="Sample",actions=[order],
            scenarios=[moving,fixed,override,unrelated,expanded])
"""
    )
    [one] = _hints(path)
    assert "Cart.limit defaults to LIMIT" in one["message"]
    assert _hints(path, scenario_ids=["fixed", "override", "unrelated", "expanded"]) == []


def test_one_default_used_by_different_comparisons_does_not_make_a_pair(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
class Box(Entity):
    width: int = 0
    height: int = 0
    size: int = LIMIT

pack = Action(pre=[Box.width <= Box.size, Box.height <= Box.size])
wide = Scenario(action=pack, given=[Box(width=LIMIT)])
tall = Scenario(action=pack, given=[Box(height=LIMIT-1)])
spec = Spec(id="sample",name="Sample",actions=[pack],scenarios=[wide,tall])
"""
    )
    [one] = _hints(path)
    assert one["code"] == Code.SHARED_EXAMPLE_CONSTANT


def test_field_constraints_and_opaque_factories_are_not_named_defaults(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        HEADER
        + """
def bounded(maximum):
    return Field(3, le=maximum)

class Box(Entity):
    item: int = 0
    size: int = bounded(LIMIT)
    height: int = Field(3, le=LIMIT)

pack = Action(pre=[Box.item <= Box.size, Box.item <= Box.height])
due = Scenario(action=pack, given=[Box(item=LIMIT)])
spec = Spec(id="sample",name="Sample",actions=[pack],scenarios=[due])
"""
    )
    assert _hints(path) == []
