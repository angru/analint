"""Restrictive enum modes preserve the safety projection of a neutral root."""

from enum import Enum

import pytest

from analint import (
    Action,
    Add,
    AlwaysHolds,
    And,
    DeadActions,
    Entity,
    Field,
    Implies,
    Invariant,
    NoDeadEnd,
    Not,
    Or,
    Set,
    Spec,
    Unreachable,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.query import show
from analint.validator.engine import validate_spec


class Mode(Enum):
    NORMAL = "normal"
    RESTRICTED = "restricted"
    CLOSED = "closed"


class Sample(Entity):
    mode: Mode = Mode.NORMAL
    restricted: bool = False
    closed: bool = False
    small: bool = True
    opened: int = Field(0, ge=0, le=2)


def _spec(*, boolean=False, query=None, extra=()):
    if boolean:
        switches = [
            Action(id="enter_restricted", effect=[Set(Sample.restricted, True)]),
            Action(id="enter_closed", effect=[Set(Sample.closed, True)]),
            Action(id="leave_restricted", effect=[Set(Sample.restricted, False)]),
            Action(id="leave_closed", effect=[Set(Sample.closed, False)]),
        ]
        guards = [Not(Sample.closed), Implies(Sample.restricted, Sample.small)]
    else:
        switches = [
            Action(
                id="enter_restricted",
                pre=[Sample.mode == Mode.NORMAL],
                effect=[Set(Sample.mode, Mode.RESTRICTED)],
            ),
            Action(
                id="enter_closed",
                pre=[Sample.mode == Mode.NORMAL],
                effect=[Set(Sample.mode, Mode.CLOSED)],
            ),
            Action(
                id="leave_mode",
                pre=[Sample.mode != Mode.NORMAL],
                effect=[Set(Sample.mode, Mode.NORMAL)],
            ),
        ]
        guards = [
            Sample.mode != Mode.CLOSED,
            Implies(Sample.mode == Mode.RESTRICTED, Sample.small),
        ]
    open_position = Action(
        id="open_position", pre=[*guards, Sample.opened < 2], effect=[Add(Sample.opened, 1)]
    )
    if query is None:
        query = Unreachable(Sample.opened > 2, id="safety", given=[Sample(small=False)])
    return Spec(
        id="sample",
        name="Restriction modes",
        entities=[Sample],
        actions=[*switches, open_position, *extra],
        queries=[query],
    )


@pytest.mark.parametrize("fast", [False, True])
def test_enum_and_boolean_safety_projections(fast):
    for boolean in (True, False):
        spec = _spec(boolean=boolean)
        report = validate_spec(spec, checks=["safety"], fast=fast, explain_slice=not fast)
        assert report.verdict == "PASS"
        result = report.query_results[0]
        assert result.states_explored == 3
        assert report.selection["dependencies"]["query:safety"]["actions"] == (
            ["leave_restricted", "leave_closed", "open_position"] if boolean else ["open_position"]
        )
        if fast:
            assert result.backend == "bdd"
    full = validate_spec(_spec(), checks=["safety"], sliced=False)
    assert full.verdict == "PASS"
    assert full.query_results[0].states_explored == 9


def test_safety_invariant_and_query_preview():
    spec = _spec(query=AlwaysHolds(Sample.opened <= 2, id="safety"))
    spec.invariants = [Invariant(Sample.opened <= 2, id="bounded")]
    report = validate_spec(spec, checks=["safety", "bounded"])
    assert report.verdict == "PASS"
    assert report.query_results[0].states_explored == 3
    assert report.invariant_results[0].states_explored == 3
    assert show(spec, "query", "safety")["slice"]["actions"] == 1
    assert show(spec, "invariant", "bounded")["slice"]["actions"] == 1


@pytest.mark.parametrize("fast", [False, True])
def test_real_safety_violation_has_a_concrete_trace(fast):
    spec = _spec(query=Unreachable(Sample.opened == 2, id="safety"))
    report = validate_spec(spec, checks=["safety"], fast=fast)
    result = report.query_results[0]
    assert result.status == "FAIL"
    assert result.trace == ["open_position", "open_position"]


@pytest.mark.parametrize(
    ("predicate", "roots"),
    [
        (Sample.mode == Mode.CLOSED, [[Sample()]]),
        (Sample.opened == 2, [[Sample()], [Sample(mode=Mode.CLOSED)]]),
    ],
    ids=["observed-mode", "restricted-root"],
)
def test_mode_reads_and_restricted_roots_keep_switches(predicate, roots):
    spec = _spec(query=Unreachable(predicate, id="safety", given_any=roots))
    report = validate_spec(spec, checks=["safety"])
    assert report.query_results[0].status == "FAIL"
    assert "enter_closed" in report.selection["dependencies"]["query:safety"]["actions"]


@pytest.mark.parametrize(
    "extra",
    [
        Action(
            id="extra",
            pre=[Sample.mode == Mode.CLOSED],
            effect=[Set(Sample.opened, 2)],
        ),
        Action(
            id="extra",
            effect=[Set(Sample.mode, Mode.CLOSED), Set(Sample.opened, 2)],
        ),
    ],
    ids=["mode-enables-action", "switch-writes-observed-field"],
)
def test_mode_dependent_violation_is_retained(extra):
    query = Unreachable(Sample.opened == 2, id="safety")
    spec = _spec(query=query, extra=[extra])
    spec.actions[-2].pre.append(Sample.opened < 1)
    report = validate_spec(spec, checks=["safety"])
    result = report.query_results[0]
    assert result.status == "FAIL"
    assert result.trace in (["extra"], ["enter_closed", "extra"])


def test_a_restriction_can_expose_a_guard_defect():
    spec = _spec()
    spec.actions[-1].pre = [
        Implies(Sample.mode == Mode.RESTRICTED, Sample.opened // Sample.opened == 1),
    ]
    report = validate_spec(spec, checks=["safety"])
    assert report.verdict == "FAIL"
    assert any("division" in finding.message for finding in report.exploration_findings)
    assert "enter_restricted" in report.selection["dependencies"]["query:safety"]["actions"]


def test_neutral_mode_cannot_replace_a_short_circuit_around_a_defect():
    spec = _spec(query=Unreachable(Sample.opened == 1, id="safety"))
    spec.actions[-1].pre = [
        Or(And(Sample.mode != Mode.CLOSED, Sample.opened // Sample.opened == 1), True),
    ]
    report = validate_spec(spec, checks=["safety"])
    result = report.query_results[0]
    assert result.status == "FAIL"
    assert result.trace == ["enter_closed", "open_position"]


def test_recovery_and_action_coverage_keep_mode_switches():
    spec = _spec(query=NoDeadEnd(Sample.opened == 2, id="recovery"))
    spec.actions = [action for action in spec.actions if action.id != "leave_mode"]
    spec.queries.append(DeadActions(id="coverage"))
    report = validate_spec(spec, checks=["recovery", "coverage"])
    assert [result.status for result in report.query_results] == ["FAIL", "PASS"]
    assert "enter_closed" in report.selection["dependencies"]["query:recovery"]["actions"]


def test_tlc_decides_the_same_safety_slice():
    try:
        find_tlc()
    except TlcUnavailable as exc:
        pytest.skip(str(exc))
    report = validate_spec(_spec(), checks=["safety"], max_states=2, tlc=True)
    assert report.verdict == "PASS"
    result = report.query_results[0]
    assert result.backend == "tlc"
    assert result.states_explored == 3
