"""Small complete state spaces are a reference for the sliced and fast engines."""

from itertools import product

import pytest

from analint import (
    Action,
    AlwaysHolds,
    Entity,
    Implies,
    Not,
    Or,
    Reachable,
    Set,
    Spec,
    Unreachable,
)
from analint.validator.engine import validate_spec
from analint.validator.explorer import run_query
from analint.validator.slicing import SliceAnalysis


@pytest.mark.parametrize("on,initial", list(product((True, False), (None, True, False))))
@pytest.mark.parametrize("fast", [False, True])
def test_enabler_must_work_from_each_actual_root(on, initial, fast):
    class Gate(Entity):
        flag: bool | None = initial
        done: bool = False

    reset = Action(id="reset", effect=[Set(Gate.flag, not on)])
    enable = Action(id="enable", pre=[Gate.flag == (not on)], effect=[Set(Gate.flag, on)])
    finish = Action(id="finish", pre=[Gate.flag == on], effect=[Set(Gate.done, True)])
    spec = Spec(
        id="g",
        name="Gate",
        actions=[reset, enable, finish],
        queries=[Reachable(Gate.done, id="can"), Unreachable(Gate.done, id="never")],
    )
    whole = validate_spec(spec, sliced=False, fast=False)
    actual = validate_spec(spec, fast=fast)
    assert [q.status for q in whole.query_results] == ["PASS", "FAIL"]
    for expected, observed in zip(whole.query_results, actual.query_results, strict=True):
        assert (observed.status, observed.trace) == (expected.status, expected.trace)


def test_root_override_cannot_inherit_a_binary_slice():
    class Gate(Entity):
        flag: bool = False
        done: bool = False

    reset = Action(id="reset", effect=[Set(Gate.flag, False)])
    off = False
    enable = Action(id="enable", pre=[Gate.flag == off], effect=[Set(Gate.flag, True)])
    finish = Action(id="finish", pre=[Gate.flag], effect=[Set(Gate.done, True)])
    spec = Spec(id="g", name="Gate", actions=[reset, enable, finish])
    analysis = SliceAnalysis(spec)
    ordinary = {Gate: Gate()}
    override = {Gate: Gate(flag=None)}
    for roots, needed in [([ordinary], False), ([ordinary, override], True), ([ordinary], False)]:
        piece = analysis.action_slice(finish, roots)
        assert ("reset" in {a.id for a in piece.actions}) is needed
    query = Unreachable(Gate.done, id="never", given=[override[Gate]])
    trace = ["reset", "enable", "finish"]
    assert run_query(query, spec, {}, analysis=analysis).trace == trace
    spec.queries = [query]
    for fast in (True, False):
        assert validate_spec(spec, fast=fast).query_results[0].trace == trace
    # A query with both initials must still find a witness from the non-binary root.
    spec.queries = [Reachable(Gate.done, id="can", given_any=[[Gate()], [Gate(flag=None)]])]
    for fast in (True, False):
        assert validate_spec(spec, fast=fast).query_results[0].status == "PASS"


@pytest.mark.parametrize("connective", ["or", "implies"])
@pytest.mark.parametrize("fast", [False, True])
def test_disabling_flag_exposes_error_in_short_circuit_guard(connective, fast):
    class Switch(Entity):
        ok: bool = True
        x: int = 0
        d: int = 0

    bad = Switch.x // Switch.d == 1
    guard = Or(Switch.ok, bad) if connective == "or" else Implies(Not(Switch.ok), bad)
    spec = Spec(
        id="s",
        name="Switch",
        actions=[
            Action(id="off", effect=[Set(Switch.ok, False)]),
            Action(id="faulty", pre=[guard], effect=[Set(Switch.x, 1)]),
        ],
        queries=[AlwaysHolds(Switch.x >= 0, id="safe")],
    )
    for result in (validate_spec(spec, sliced=False, fast=False), validate_spec(spec, fast=fast)):
        assert result.verdict == "FAIL"
        assert any(
            f.code == "transition.evaluation_error" and f.location == "action:faulty"
            for f in result.exploration_findings
        )


def test_binary_root_with_nonbinary_intermediate_value():
    class Gate(Entity):
        flag: bool | int = False
        started: bool = False
        done: bool = False

    off = False
    spec = Spec(
        id="g",
        name="Gate",
        actions=[
            Action(id="start", effect=[Set(Gate.flag, 2), Set(Gate.started, True)]),
            Action(id="reset", effect=[Set(Gate.flag, off)]),
            Action(
                id="enable", pre=[Gate.flag == off, Gate.started], effect=[Set(Gate.flag, True)]
            ),
            Action(
                id="finish",
                pre=[Gate.flag == (not off), Gate.started],
                effect=[Set(Gate.done, True)],
            ),
        ],
        queries=[Reachable(Gate.done, id="can")],
    )
    for options in ({"sliced": False}, {"fast": False}, {"fast": True}):
        (result,) = validate_spec(spec, **options).query_results
        assert result.trace == ["start", "reset", "enable", "finish"]
