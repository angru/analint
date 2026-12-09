"""Conditional predicates in guards use the selected branch in every engine."""

import pytest

from analint import (
    Action,
    And,
    Create,
    Entity,
    Expect,
    If,
    Not,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.query import describe
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Sample(Entity):
    special: bool = False
    removed: bool = False
    group: bool = True


def test_conditional_guard_from_issue():
    remove = Action(
        id="remove",
        pre=[If(Sample.special, Not(Sample.removed), And(Sample.group, Not(Sample.removed)))],
    )
    spec = Spec(
        id="sample",
        name="Conditional predicate",
        actions=[remove],
        scenarios=[
            Scenario(id="standard", action=remove, given=[Sample()]),
            Scenario(id="special", action=remove, given=[Sample(special=True, group=False)]),
            Scenario(
                id="no_group", action=remove, given=[Sample(group=False)], expected=Expect.FAIL
            ),
            Scenario(
                id="already_removed",
                action=remove,
                given=[Sample(special=True, removed=True)],
                expected=Expect.FAIL,
            ),
        ],
    )
    report = validate_spec(spec)
    assert report.verdict == "PASS", report
    assert all(result.passed for result in report.scenario_results)
    assert describe(spec, "action", "remove")["pre"] == [
        "If(Sample.special, NOT(Sample.removed == True), "
        "AND(Sample.group == True, NOT(Sample.removed == True)))"
    ]


class Item(Entity):
    eligible: bool = True


@pytest.mark.parametrize("mode", ["sliced", "whole", "bdd", "smt-bmc", "tlc"])
def test_scoped_guard_preserves_branch_local_presence_and_slice_dependencies(mode):
    items = Scope(Item, keys=["only"], id="items", initially_present=False)
    item = items["only"]
    act = Action(
        id="act",
        pre=[And(If(Present(item), And(item.eligible, Sample.special), And(Sample.group)))],
        effect=[Set(Sample.removed, True)],
    )
    spec = Spec(
        id="branches",
        name="Scoped guard",
        scopes=[items],
        actions=[
            act,
            Action(id="create", effect=[Create(item)]),
            Action(id="enable_special", effect=[Set(Sample.special, True)]),
        ],
        queries=[
            Reachable(And(Not(Present(item)), Sample.removed), id="fallback"),
            Reachable(
                And(Present(item), Sample.removed),
                given=[Sample(group=False)],
                id="present",
            ),
        ],
    )
    options = {}
    if mode == "tlc":
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))
        options = {"max_states": 1, "tlc": True, "tlc_timeout": 20}
    elif mode == "smt-bmc":
        pytest.importorskip("z3")
        options = {"engines": ["fallback=smt-bmc", "present=smt-bmc"]}
    report = validate_spec(spec, sliced=mode != "whole", fast=mode in {"bdd", "smt-bmc"}, **options)
    assert report.verdict == "PASS", report
    assert {q.query_id: q.status for q in report.query_results} == {
        "fallback": "PASS",
        "present": "PASS",
    }
    if mode in {"bdd", "smt-bmc", "tlc"}:
        assert {q.backend for q in report.query_results} == {mode}
    if mode == "sliced":
        for result in report.query_results:
            assert result.slice is not None
            assert {"Sample.special", "Sample.group"} <= set(result.slice["fields"])


@pytest.mark.parametrize("mode", ["sliced", "whole", "bdd"])
@pytest.mark.parametrize("missing", ["condition", "selected_arm"])
def test_missing_input_is_a_defect_even_when_rejection_is_expected(mode, missing):
    items = Scope(Item, keys=["only"], id="items", initially_present=False)
    item = items["only"]
    read = And(item.eligible)
    guard = (
        If(read, And(True), And(False)) if missing == "condition" else If(True, read, And(False))
    )
    act = Action(id="act", pre=[guard], effect=[Set(Sample.removed, True)])
    spec = Spec(
        id="missing",
        name="Missing guard input",
        scopes=[items],
        actions=[act],
        scenarios=[
            Scenario(id="missing_input", action=act, given=[Sample()], expected=Expect.FAIL)
        ],
        queries=[Reachable(And(Sample.removed), id="done")],
    )
    report = validate_spec(spec, sliced=mode != "whole", fast=mode == "bdd")
    assert report.verdict == "FAIL"
    scenario = report.scenario_results[0]
    assert not scenario.passed
    assert Code.EVALUATION_ERROR in {finding.code for finding in scenario.findings}
    assert Code.EXPECTED_REJECTION not in {finding.code for finding in scenario.findings}
    assert report.query_results[0].status == "FAIL"
    assert Code.EVALUATION_ERROR in {finding.code for finding in report.exploration_findings}
