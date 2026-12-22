"""The TLC backend (research/36 R6) must mirror the analint transition system
exactly: identical distinct-state counts on every exportable example, the same
verdicts on planted properties, and an explicit refusal where TLA+ cannot
follow analint. Local runs skip when Java or a TLC jar is missing; the dedicated
CI job requires both before running this suite."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from threading import Barrier

import pytest

from analint import (
    Absent,
    Action,
    Add,
    And,
    Create,
    Delete,
    Entity,
    Field,
    Implies,
    Initial,
    Invariant,
    Lifecycle,
    Not,
    Or,
    Present,
    Scope,
    Set,
    Spec,
)
from analint.backends import tlc
from analint.backends.tla import ExportError, Target, export_tla
from analint.backends.tlc import TlcUnavailable, find_tlc, run_tlc
from analint.validator.engine import prepare_model, validate
from analint.validator.explorer import build_canonical_initials, explore
from analint.validator.slicing import SliceAnalysis

try:
    find_tlc()
except TlcUnavailable as exc:  # pragma: no cover - depends on the machine
    pytest.skip(f"TLC unavailable: {exc}", allow_module_level=True)

ROOT = Path(__file__).parent.parent
EXAMPLES = sorted(p.name for p in (ROOT / "examples").iterdir() if (p / "spec.py").exists())
# sliced models: projected roots, frozen fields and switched-off flags
SLICED = [ROOT / "examples" / name for name in EXAMPLES] + [
    ROOT / "benchmarks" / "broker" / f"{name}.py"
    for name in ("m5_partners", "m5_profile_partners", "m6_methods")
]


def test_concurrent_runs_isolate_java_standard_module_files(monkeypatch):
    class Counter(Entity):
        n: int = Field(0, ge=0, le=2)

    tick = Action(id="tick", pre=[Counter.n < 2], effect=[Add(Counter.n, 1)])
    spec = Spec(id="parallel", name="Parallel", actions=[tick])
    roots, _ = build_canonical_initials(spec)
    export = export_tla(spec, roots, target=Target("always", Counter.n <= 2))
    run = tlc.subprocess.run
    ready = Barrier(2)
    directories = []

    def synchronized_run(command, **kwargs):
        if "tlc2.TLC" in command:
            # Concurrent verdicts alone can pass by chance on the broken runner.
            # Also pin Java's extraction directory, not just cwd or -metadir.
            directory = kwargs["cwd"]
            assert f"-Djava.io.tmpdir={directory}" in command
            directories.append(directory)
            ready.wait(timeout=30)
        return run(command, **kwargs)

    monkeypatch.setattr(tlc.subprocess, "run", synchronized_run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_tlc, export, timeout=30) for _ in range(2)]
        results = [future.result() for future in futures]
    assert len(set(directories)) == 2
    for result in results:
        assert result.status == "ok", result.output
        assert result.distinct_states == 3


@pytest.mark.parametrize("name", EXAMPLES)
def test_whole_model_state_counts_match(name):
    spec = prepare_model(ROOT / "examples" / name).spec
    initials, _ = build_canonical_initials(spec)
    if initials is None:
        pytest.skip("no canonical initial state")
    try:
        export = export_tla(spec, initials, target=Target("always", True))
    except ExportError as exc:
        pytest.skip(f"not exportable: {exc}")
    exp = explore(spec, initials, 100_000)
    assert not exp.capped
    outcome = run_tlc(export)
    assert outcome.distinct_states == len(exp.states), outcome.output[-2000:]


@pytest.mark.parametrize("path", SLICED, ids=lambda p: p.stem if p.suffix else p.name)
def test_slice_exports_match_the_sliced_explorations(path):
    # --tlc exports the very slice analint explored: projected roots and frozen
    # fields must give the same state count
    spec = prepare_model(path).spec
    initials, _ = build_canonical_initials(spec)
    if initials is None or not spec.invariants:
        pytest.skip("no canonical invariants")
    verdicts = {r.invariant_id: r.status for r in validate(path).invariant_results}
    analysis = SliceAnalysis(spec)
    pieces = {}
    for inv in spec.invariants:
        piece = analysis.invariant_slice(inv)
        if piece.vars is not None:
            pieces[piece.key] = (inv, piece)
    if not pieces:
        pytest.skip("nothing sliced")
    for inv, piece in pieces.values():
        roots, numbers = analysis.project_roots(piece, initials)
        sliced = analysis.sliced_spec(piece)
        try:
            export = export_tla(sliced, roots, target=Target("holds", inv.expression))
        except ExportError as exc:
            pytest.skip(f"not exportable: {exc}")
        exp = explore(sliced, roots, 100_000, root_numbers=numbers)
        assert not exp.capped
        outcome = run_tlc(export)
        assert outcome.distinct_states == len(exp.states), (inv.id, outcome.output[-2000:])
        if outcome.status == "ok":
            assert verdicts[inv.id] in {"PASS", "NOT_CHECKED"}, inv.id
        elif outcome.violated == "Target":
            assert verdicts[inv.id] == "FAIL", inv.id


class _Door(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class _Box(Entity):
    n: int = Field(0, ge=0, le=3)
    door: _Door = Lifecycle(
        _Door.OPEN, transitions={_Door.OPEN: [_Door.CLOSED]}, terminal=[_Door.CLOSED]
    )


_BOX = Spec(
    id="box",
    name="box",
    entities=[_Box],
    actions=[
        Action(id="bump", pre=[_Box.n < 3], effect=[Add(_Box.n, 1)]),
        Action(id="close", pre=[_Box.n == 0], effect=[Set(_Box.door, _Door.CLOSED)]),
    ],
)


def _tlc(spec: Spec, target: Target):
    initials, _ = build_canonical_initials(spec)
    return run_tlc(export_tla(spec, initials, target=target))


def test_invariant_violation_comes_with_a_shortest_trace():
    outcome = _tlc(_BOX, Target("holds", _Box.n <= 1))
    assert (outcome.status, outcome.violated) == ("violation", "Target")
    assert outcome.trace == ["bump", "bump"]


def test_terminal_lock_freezes_the_entity():
    # a closed box can no longer be bumped: closed states keep n == 0
    outcome = _tlc(_BOX, Target("never", And(_Box.n == 1, _Box.door == _Door.CLOSED)))
    assert (outcome.status, outcome.distinct_states) == ("ok", 5)


def test_a_hard_field_bound_is_a_reported_defect():
    class Meter(Entity):
        n: int = Field(0, ge=0, le=1)

    spec = Spec(
        id="m", name="m", entities=[Meter], actions=[Action(id="bump", effect=[Add(Meter.n, 1)])]
    )
    outcome = _tlc(spec, Target("always", True))
    assert outcome.status == "violation"
    assert outcome.violated.startswith("NoDefect_")
    assert outcome.trace == ["bump"]  # the state from which the next bump breaks le=1


def test_guarded_invariant_checks_absence_after_delete():
    class Seat(Entity):
        taken: bool = True

    seats = Scope(Seat, keys=["a"])
    a = seats["a"]
    spec = Spec(
        id="seats",
        name="Seats",
        scopes=[seats],
        entities=[Seat],
        actions=[Action(id="remove", effect=[Delete(a)])],
    )
    required = _tlc(spec, Target("holds", And(Present(a), a.taken)))
    assert (required.status, required.trace) == ("violation", ["remove"])
    assert _tlc(spec, Target("holds", Implies(Present(a), a.taken))).status == "ok"


def test_presence_guards_creation_and_modification():
    class Seat(Entity):
        taken: bool = False

    class Tally(Entity):
        made: int = Field(0, ge=0, le=5)

    seats = Scope(Seat, keys=["a"])
    a = seats["a"]
    spec = Spec(
        id="s",
        name="s",
        entities=[Seat, Tally],
        scopes=[seats],
        actions=[
            # an absent slot can't be marked; a present one can't be made again
            Action(id="make", effect=[Create(a), Add(Tally.made, 1)]),
            Action(id="mark", effect=[Set(a.taken, True)]),
        ],
    )
    initials = [{a: Absent(a), Tally: Tally()}]
    outcome = run_tlc(export_tla(spec, initials, target=Target("always", True)))
    assert outcome.distinct_states == len(explore(spec, initials, 100).states) == 3


def test_a_root_violating_outside_the_slice_still_expands():
    class Flag(Entity):
        start: bool = False
        on: bool = False

    class Other(Entity):
        bad: bool = False

    never_on = Invariant(Not(Flag.on), id="never_on")
    spec = Spec(
        id="s",
        name="s",
        entities=[Flag, Other],
        actions=[Action(id="switch_on", pre=[Flag.start], effect=[Set(Flag.on, True)])],
        invariants=[Invariant(Not(Other.bad), id="other_ok"), never_on],
        initial=Initial(vary=[Flag.start, Other.bad], where=[Flag.start == Other.bad]),
    )
    initials, _ = build_canonical_initials(spec)
    analysis = SliceAnalysis(spec)
    piece = analysis.invariant_slice(never_on)
    roots, _ = analysis.project_roots(piece, initials)
    sliced = analysis.sliced_spec(piece)
    outcome = run_tlc(export_tla(sliced, roots, target=Target("holds", never_on.expression)))
    assert outcome.status == "violation"
    assert outcome.trace == ["switch_on"]


def test_reading_a_slot_that_may_be_absent_is_refused():
    class Seat(Entity):
        taken: bool = False

    seats = Scope(Seat, keys=["a"])
    a = seats["a"]
    spec = Spec(
        id="s",
        name="s",
        entities=[Seat],
        scopes=[seats],
        actions=[
            Action(id="make", effect=[Create(a)]),
            Action(id="take", pre=[Present(a), a.taken == False], effect=[Set(a.taken, True)]),  # noqa: E712
        ],
    )
    initials = [{a: Absent(a)}]
    export_tla(spec, initials, target=Target("always", True))  # guarded reads export
    # a Present conjunct / antecedent guards the read, as analint short-circuits
    export_tla(spec, initials, target=Target("never", And(Present(a), a.taken == True)))  # noqa: E712
    export_tla(spec, initials, target=Target("always", Implies(Present(a), a.taken == False)))  # noqa: E712
    with pytest.raises(ExportError, match="absent"):
        export_tla(spec, initials, target=Target("never", And(a.taken == True, Present(a))))  # noqa: E712
    with pytest.raises(ExportError, match="absent"):
        export_tla(spec, initials, target=Target("never", a.taken == True))  # noqa: E712

    # Action.pre treats top-level Present(slot) and Set/Add/Subtract/Delete targets as guards
    for pre in (
        [a.taken == False, Present(a)],  # noqa: E712
        [And(a.taken == False, Present(a))],  # noqa: E712
    ):
        spec_pre = Spec(
            id="s",
            name="s",
            entities=[Seat],
            scopes=[seats],
            actions=[Action(id="make", effect=[Create(a)]), Action(id="check", pre=pre)],
        )
        export_tla(spec_pre, initials, target=Target("always", True))
    spec_target = Spec(
        id="s",
        name="s",
        entities=[Seat],
        scopes=[seats],
        actions=[
            Action(id="make", effect=[Create(a)]),
            Action(id="take", pre=[a.taken == False], effect=[Set(a.taken, True)]),  # noqa: E712
        ],
    )
    export_tla(spec_target, initials, target=Target("always", True))
    spec_or = Spec(
        id="s",
        name="s",
        entities=[Seat],
        scopes=[seats],
        actions=[
            Action(id="make", effect=[Create(a)]),
            Action(id="bad", pre=[Or(Present(a), a.taken == False)]),  # noqa: E712
        ],
    )
    with pytest.raises(ExportError, match="absent"):
        export_tla(spec_or, initials, target=Target("always", True))


def test_check_tlc_decides_what_the_budget_left_open(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Action, Add, Entity, Field, Invariant, Reachable, Spec, Unreachable\n"
        "class Gauge(Entity):\n"
        "    n: int = Field(0, ge=0, le=30)\n"
        "tick = Action(pre=[Gauge.n < 30], effect=[Add(Gauge.n, 1)])\n"
        "bounded = Invariant(Gauge.n <= 30)\n"
        "below_25 = Invariant(Gauge.n < 25)\n"
        "never_31 = Unreachable(Gauge.n == 31)\n"
        "never_20 = Unreachable(Gauge.n == 20)\n"
        "reaches_30 = Reachable(Gauge.n == 30)\n"
        "reaches_31 = Reachable(Gauge.n == 31)\n"
        "spec = Spec(id='g', name='g', actions=[tick], invariants=[bounded, below_25],\n"
        "            queries=[never_31, never_20, reaches_30, reaches_31])\n"
    )
    # below_25 fails at n == 25, but exploration continues so 30 is reached.
    capped = validate(entry, max_states=5)
    assert {r.status for r in capped.invariant_results + capped.query_results} == {"INCONCLUSIVE"}
    decided = validate(entry, max_states=5, tlc=True)
    full = validate(entry, max_states=1000)

    def outcomes(result):
        out = {r.invariant_id: (r.status, r.trace) for r in result.invariant_results}
        return out | {r.query_id: (r.status, r.trace) for r in result.query_results}

    assert outcomes(decided) == outcomes(full)
    assert {k: s for k, (s, _) in outcomes(decided).items()} == {
        "bounded": "PASS",
        "below_25": "FAIL",
        "never_31": "PASS",
        "never_20": "FAIL",
        "reaches_30": "PASS",
        "reaches_31": "FAIL",
    }
    assert {r.backend for r in decided.invariant_results + decided.query_results} == {"tlc"}
    assert outcomes(decided)["never_20"][1] == ["tick"] * 20
    assert decided.verdict == "FAIL"


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize(
    ("constraint", "payload"),
    [
        ("ge=0, le=10", "Counter.n - 10"),
        ("ge=0, le=10", "Counter.n + 10"),
        ("gt=0, lt=10", "Counter.n - 2"),
        ("gt=0, lt=10", "Counter.n + 8"),
        ("values=[0, 5]", "Counter.n"),
        ("values=[None]", "Counter.n"),
        ("ge=0, le=10, saturate=True", "Counter.n - 10"),
    ],
)
def test_constrained_emissions_cannot_be_ignored_by_tlc(tmp_path, sliced, constraint, payload):
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Action, Add, AlwaysHolds, Entity, Event, Field, Spec\n"
        "class Counter(Entity):\n"
        "    n: int = Field(0, ge=0, le=2)\n"
        "class Paid(Event):\n"
        f"    amount: int = Field(0, {constraint})\n"
        "tick = Action(pre=[Counter.n < 2], effect=[Add(Counter.n, 1)])\n"
        # Writing the queried field keeps pay in the property slice as well as
        # its own defect slice, so TLC must account for its payload validation.
        "pay = Action(pre=[Counter.n == 2], effect=[Add(Counter.n, 0)],\n"
        f"             emits=[Paid(amount={payload})])\n"
        "safe = AlwaysHolds(Counter.n >= 0)\n"
        "spec = Spec(id='s', name='S', actions=[tick, pay], queries=[safe])\n"
    )
    full = validate(entry, sliced=sliced)
    assert full.verdict == "FAIL"
    assert any(f.code.value == "transition.field_constraint" for f in full.exploration_findings)
    capped = validate(entry, sliced=sliced, max_states=1, tlc=True)
    assert capped.verdict == "FAIL"
    [query] = capped.query_results
    assert query.status == "INCONCLUSIVE"
    assert query.backend != "tlc"
    assert any(
        f.code.value == "tlc.transition_defect" and "tick → tick → pay" in f.message
        for f in query.findings
    )
    assert any("tick → tick → pay" in f.message for f in full.exploration_findings)
    selected = validate(entry, checks=["safe"], sliced=sliced, max_states=1, tlc=True)
    assert selected.verdict == full.verdict
    from analint.validator.exploration_service import trace_query

    trace = trace_query(entry, "safe", sliced=sliced, max_states=1, tlc=True)
    assert trace["verification_verdict"] == "FAIL"
    assert any(f["code"] == "tlc.transition_defect" for f in trace["findings"])


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize(
    ("annotation", "constraint", "payload"),
    [
        ("int", "ge=0, le=3", "Counter.n"),
        ("int", "gt=2, lt=4", "Counter.n"),
        ("int", "values=[3]", "Counter.n"),
        ("int", "ge=0, le=3, saturate=True", "Counter.n"),
        ("int | None", "ge=0, le=3", "Counter.m"),
        ("int | None", "values=[3]", "None"),
        ("int | None", "values=[None, 3]", "Counter.n"),
        ("int | None", "values=[None]", "Counter.m"),
        ("Mode", "values=[Mode.OK]", "Mode.OK"),
        ("bool", "values=[True]", "True"),
    ],
)
def test_valid_constrained_payloads_can_be_decided_by_tlc(
    tmp_path, sliced, annotation, constraint, payload
):
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from enum import Enum\n"
        "from analint import Action, Add, AlwaysHolds, Entity, Event, Field, Spec\n"
        "class Mode(Enum):\n    OK = 'ok'\n"
        "class Counter(Entity):\n    n: int = Field(0, ge=0, le=3)\n"
        "    m: int | None = None\n"
        f"class Paid(Event):\n    amount: {annotation} = Field(None, {constraint})\n"
        "tick = Action(pre=[Counter.n < 2], effect=[Add(Counter.n, 1)])\n"
        "pay = Action(pre=[Counter.n == 2], effect=[Add(Counter.n, 1)],\n"
        f"             emits=[Paid(amount={payload})])\n"
        "safe = AlwaysHolds(Counter.n <= 3)\n"
        "spec = Spec(id='s', name='S', actions=[tick, pay], queries=[safe])\n"
    )
    full = validate(entry, sliced=sliced)
    capped = validate(entry, sliced=sliced, max_states=1, tlc=True)
    assert full.verdict == capped.verdict == "PASS"
    assert capped.query_results[0].backend == "tlc"
    assert capped.query_results[0].states_explored == full.query_results[0].states_explored == 4
    # The payload reads n=3 after pay; pre-state evaluation would reject three
    # of the cases above and silently clamp the saturated case instead.


@pytest.mark.parametrize("sliced", [False, True])
def test_invalid_enum_payload_is_a_tlc_transition_defect(tmp_path, sliced):
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from enum import Enum\n"
        "from analint import Action, Add, AlwaysHolds, Entity, Event, Field, Set, Spec\n"
        "class Mode(Enum):\n    OK = 'ok'\n    BAD = 'bad'\n"
        "class C(Entity):\n    n: int = Field(0, ge=0, le=2)\n"
        "    mode: Mode = Field(Mode.OK, values=list(Mode))\n"
        "class E(Event):\n    value: Mode = Field(Mode.OK, values=[Mode.OK])\n"
        "tick = Action(pre=[C.n < 2], effect=[Add(C.n, 1)])\n"
        "pay = Action(pre=[C.n == 2], effect=[Add(C.n, 0), Set(C.mode, Mode.BAD)],\n"
        "             emits=[E(value=C.mode)])\n"
        "safe = AlwaysHolds(C.n <= 2)\n"
        "spec = Spec(id='s', name='S', actions=[tick, pay], queries=[safe])\n"
    )
    assert validate(entry, sliced=sliced).verdict == "FAIL"
    report = validate(entry, sliced=sliced, max_states=1, tlc=True)
    assert report.verdict == "FAIL"
    assert any(f.code.value == "tlc.transition_defect" for f in report.exploration_findings)


@pytest.mark.parametrize("sliced", [False, True])
def test_tlc_payload_defect_blocks_invariant_runs_and_cli(tmp_path, sliced):
    import json

    from typer.testing import CliRunner

    from analint.cli import app
    from analint.mcp_server import check_spec

    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Action, Add, Entity, Event, Field, Invariant, Spec\n"
        "class C(Entity):\n    n: int = Field(0, ge=0, le=2)\n"
        "class E(Event):\n    value: int = Field(0, ge=0)\n"
        "tick = Action(pre=[C.n < 2], effect=[Add(C.n, 1)])\n"
        "pay = Action(pre=[C.n == 2], effect=[Add(C.n, 0)], emits=[E(value=C.n-3)])\n"
        "safe = Invariant(C.n >= 0)\n"
        "spec = Spec(id='s', name='S', actions=[tick, pay], invariants=[safe])\n"
    )
    options = {"sliced": sliced, "max_states": 1, "tlc": True}
    for checks in (None, ["safe"]):
        report = validate(entry, checks=checks, **options)
        assert report.verdict == "FAIL"
        assert any(f.code.value == "tlc.transition_defect" for f in report.exploration_findings)
    cli = CliRunner().invoke(
        app,
        ["check", str(entry), "--tlc", "--max-states", "1", "-f", "json"]
        + ([] if sliced else ["--no-slice"]),
    )
    assert cli.exit_code == 1
    assert json.loads(cli.stdout)["verdict"] == "FAIL"
    assert check_spec(str(entry), slice=sliced, max_states=1, tlc=True)["verdict"] == "FAIL"


@pytest.mark.parametrize(("open_at", "status"), [(30, "PASS"), (31, "NOT_CHECKED")])
def test_check_tlc_tells_a_never_applicable_invariant(tmp_path, open_at, status):
    # the seat exists only after n reaches open_at (31 is out of range: never)
    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Absent, Action, Add, Create, Entity, Field, Initial, Invariant\n"
        "from analint import Scope, Spec\n"
        "class Gauge(Entity):\n"
        "    n: int = Field(0, ge=0, le=30)\n"
        "class Seat(Entity):\n"
        "    taken: bool = False\n"
        "seats = Scope(Seat, keys=['a'])\n"
        "a = seats['a']\n"
        "tick = Action(pre=[Gauge.n < 30], effect=[Add(Gauge.n, 1)])\n"
        f"make = Action(pre=[Gauge.n == {open_at}], effect=[Create(a)])\n"
        "seat_free = Invariant(a.taken == False)\n"
        "spec = Spec(id='g', name='g', actions=[tick, make], invariants=[seat_free],\n"
        "            initial=Initial(vary=[Gauge.n], where=[Gauge.n == 0], given=[Absent(a)]))\n"
    )
    assert [r.status for r in validate(entry, max_states=5).invariant_results] == ["INCONCLUSIVE"]
    decided = validate(entry, max_states=5, tlc=True)
    full = validate(entry, max_states=1000)
    assert [(r.status, r.backend) for r in decided.invariant_results] == [(status, "tlc")]
    assert [r.status for r in full.invariant_results] == [status]


@pytest.mark.parametrize("sliced", [False, True])
def test_selected_check_and_trace_use_the_same_tlc_decision(tmp_path, sliced):
    from analint.validator.exploration_service import trace_query

    entry = tmp_path / "spec.py"
    entry.write_text(
        (ROOT / "benchmarks/shared_checks.py")
        .read_text()
        .replace("pre=[Order.reserved, Not(Order.shipped)],", "pre=[Order.reserved],")
    )
    options = {"max_states": 1, "sliced": sliced, "tlc": True, "tlc_timeout": 30}
    selected = validate(entry, checks=["shipment_keeps_reservation"], **options)
    [query] = selected.query_results
    assert (query.status, query.backend) == ("FAIL", "tlc")
    trace = trace_query(entry, "shipment_keeps_reservation", **options)
    assert trace["status"] == query.status
    assert trace["backend"] == "tlc"
    assert trace["selection"] == selected.selection
    assert trace["action_trace"] == query.trace == ["reserve", "ship", "release"]
    assert trace["state_trace_available"] is False
    assert trace["root"] is None and trace["steps"] == [] and trace["final_state"] == {}


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("related_defect", [False, True])
def test_selected_tlc_defect_scope_matches_native_check_and_trace(tmp_path, sliced, related_defect):
    from analint.validator.exploration_service import trace_query

    entry = tmp_path / "spec.py"
    entry.write_text(
        "from analint import Action, Add, AlwaysHolds, Entity, Field, Invariant, Spec\n"
        "class A(Entity):\n    n: int = Field(0, ge=0, le=3)\n"
        "class B(Entity):\n    n: int = Field(0, ge=0, le=2)\n"
        f"a = Action(pre=[A.n < 3], effect=[Add(A.n, 1)], post=[A.n < {2 if related_defect else 4}])\n"
        "b = Action(effect=[Add(B.n, 5)])\n"
        "bound = Invariant(A.n <= 3)\n"
        "safe = AlwaysHolds(A.n <= 3)\n"
        "spec = Spec(id='s', name='S', actions=[a,b], invariants=[bound], queries=[safe])\n"
    )
    native = validate(entry, checks=["safe"], sliced=sliced)
    options = {"sliced": sliced, "max_states": 2, "tlc": True, "tlc_timeout": 30}
    report = validate(entry, checks=["safe"], **options)
    assert report.verdict == native.verdict == ("FAIL" if related_defect else "PASS")
    assert any(f.location == "action:b" for f in report.model_findings) is not sliced
    trace = trace_query(entry, "safe", **options)
    assert trace["verification_verdict"] == report.verdict
    assert trace["selection"] == report.selection
    if related_defect:
        assert any(f.code.value == "tlc.transition_defect" for f in report.exploration_findings)
    else:
        assert report.query_results[0].backend == trace["backend"] == "tlc"
        assert trace["status"] == "PASS"
