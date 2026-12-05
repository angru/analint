"""Tests for scoped NoDeadEnd(..., *, where=None) across all engines and tooling."""

from pathlib import Path

import pytest

from analint import (
    Action,
    And,
    Bound,
    Create,
    Entity,
    Event,
    Field,
    ForAll,
    NoDeadEnd,
    Present,
    Scope,
    Set,
    Spec,
)
from analint import query as q
from analint.reporter.base import Code, Severity
from analint.validator.engine import validate, validate_spec
from analint.validator.exploration_service import trace_query
from analint.validator.structural import validate_structural

MODES = [
    pytest.param(True, False, id="sliced"),
    pytest.param(False, False, id="whole"),
    pytest.param(True, True, id="fast"),
]


class Node(Entity):
    n: int = Field(0, ge=0, le=5)


class Flag(Entity):
    active: bool = False


class Ping(Event):
    code: int = 0


def test_where_is_keyword_only_and_normalizes_boolean_field():
    with pytest.raises(TypeError):
        NoDeadEnd(Node.n == 1, [], [], "", "", None, None, Flag.active)  # type: ignore[call-arg]
    query = NoDeadEnd(Node.n == 1, where=Flag.active, id="recover")
    spec = Spec(id="s", name="S", entities=[Node, Flag], queries=[query])
    payload = q.show(spec, "query", "recover")
    assert payload["goal"] == "Node.n == 1"
    assert payload["where"] == "Flag.active == True"

    unscoped = NoDeadEnd(Node.n == 1, id="plain")
    spec2 = Spec(id="s2", name="S2", entities=[Node], queries=[unscoped])
    assert q.show(spec2, "query", "plain")["where"] is None


def test_structural_validation_checks_where_predicates():
    from analint.models.entity import FieldDescriptor

    slots = Scope(Node, keys=["a"])
    slot = Bound("slot", slots)

    # Unknown field and unbound variable in `where`
    bad_field = NoDeadEnd(
        ForAll(slot, slot.n >= 0),
        where=FieldDescriptor(Node, "nonexistent") == 1,
        id="bad_field",
    )
    spec1 = Spec(id="s1", name="S1", scopes=[slots], queries=[bad_field])
    errors1 = [f for f in validate_structural(spec1) if f.severity == Severity.ERROR]
    assert any(f.code == Code.UNKNOWN_FIELD and f.location == "query:bad_field" for f in errors1)

    unbound = NoDeadEnd(
        ForAll(slot, slot.n >= 0),
        where=slot.n == 1,  # type: ignore[arg-type]
        id="unbound",
    )
    spec2 = Spec(id="s2", name="S2", scopes=[slots], queries=[unbound])
    errors2 = [f for f in validate_structural(spec2) if f.severity == Severity.ERROR]
    assert any(f.code == Code.UNBOUND_VARIABLE and f.location == "query:unbound" for f in errors2)

    ambiguous_scoped = NoDeadEnd(
        ForAll(slot, slot.n >= 0),
        where=Node.n == 1,
        id="ambiguous",
    )
    spec3 = Spec(id="s3", name="S3", scopes=[slots], queries=[ambiguous_scoped])
    errors3 = [f for f in validate_structural(spec3) if f.severity == Severity.ERROR]
    assert any(f.location == "query:ambiguous" for f in errors3)


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_where_inapplicable_event_field_reports_vacuous(sliced: bool, fast: bool):
    query = NoDeadEnd(goal=Node.n == 0, where=Ping.code == 1, id="recover")
    spec = Spec(id="event_where", name="Event where", events=[Ping], queries=[query])
    result = validate_spec(spec, sliced=sliced, fast=fast)
    [qr] = result.query_results
    if fast:
        assert qr.backend == "fast"
    assert qr.status == "FAIL"
    assert Code.QUERY_VACUOUS in {f.code for f in qr.findings}


def test_excluded_action_prevents_vacuous_scope_verdict():
    trigger = Action(
        id="trigger",
        pre=[Ping.code == 1],
        effect=[Set(Flag.active, True)],
    )
    query = NoDeadEnd(goal=Node.n == 0, where=Flag.active, id="recover")
    spec = Spec(
        id="excluded",
        name="Excluded",
        entities=[Node, Flag],
        events=[Ping],
        actions=[trigger],
        queries=[query],
    )
    result = validate_spec(spec)
    [qr] = result.query_results
    assert qr.status == "INCONCLUSIVE"
    assert Code.QUERY_VACUOUS not in {f.code for f in qr.findings}


@pytest.mark.parametrize(("sliced", "fast"), MODES)
def test_where_with_scoped_create_and_explain_and_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sliced: bool, fast: bool
):
    slots = Scope(Node, keys=["a"], initially_present=False)
    a = slots["a"]
    spawn = Action(id="spawn", effect=[Create(a, n=1)])
    stick = Action(id="stick", pre=[a.n == 1], effect=[Set(a.n, 2)])
    s = Bound("s", slots)
    query = NoDeadEnd(
        goal=ForAll(s, s.n == 0),
        where=And(Present(a), a.n == 2),
        id="recover",
    )
    spec = Spec(id="scoped", name="Scoped", scopes=[slots], actions=[spawn, stick], queries=[query])
    result = validate_spec(
        spec,
        sliced=sliced,
        fast=fast,
        explain_slice=sliced and not fast,
    )
    [qr] = result.query_results
    if fast:
        assert qr.backend == "fast"
    assert qr.status == "FAIL"
    assert qr.trace == ["spawn", "stick"]
    assert Code.DEAD_END in {f.code for f in qr.findings}

    # Verify CLI/service trace and cache on a real spec file
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(tmp_path / "cache"))
    spec_file = tmp_path / "spec.py"
    spec_file.write_text(
        "from analint import Action, Entity, Field, NoDeadEnd, Set, Spec\n"
        "class Box(Entity):\n"
        "    n: int = Field(0, ge=0, le=3)\n"
        "    watched: bool = False\n"
        "step1 = Action(pre=[Box.n == 0], effect=[Set(Box.n, 1), Set(Box.watched, True)])\n"
        "step2 = Action(pre=[Box.n == 0], effect=[Set(Box.n, 2)])\n"
        "recover = NoDeadEnd(goal=Box.n == 2, where=Box.watched)\n"
        "spec = Spec(id='s', name='S', actions=[step1, step2], queries=[recover])\n"
    )
    cached_1 = validate(spec_file, cache=True)
    cached_2 = validate(spec_file, cache=True)
    assert cached_1.query_results[0].trace == ["step1"]
    assert cached_2.query_results[0].trace == ["step1"]
    traced = trace_query(spec_file, "recover", cache=True)
    assert traced["status"] == "FAIL"
    assert [s["action"] for s in traced["steps"]] == ["step1"]
