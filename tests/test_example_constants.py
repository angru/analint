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
    return [f for f in data["structural"] if f["code"] == Code.SHARED_EXAMPLE_CONSTANT]


def test_review_deduplicates_without_failing_strict_and_respects_selection(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(SIMPLE)
    [hint] = _hints(path)
    assert hint["severity"] == "INFO"
    assert hint["location"] == "spec.py:9"
    assert "LIMIT is shared by due and archive (spec.py:8)" in hint["message"]
    [other] = _hints(path, scenario_ids=["early"])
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
        assert "model.shared_example_constant" in result.stdout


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
