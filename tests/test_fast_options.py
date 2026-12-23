"""Entry-point and fallback guarantees for the optional symbolic backend."""

import json
import os
import subprocess
import sys
from itertools import count
from pathlib import Path
from random import Random
from time import sleep

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    Add,
    AlwaysHolds,
    And,
    DeadActions,
    Entity,
    Event,
    Field,
    Invariant,
    Lifecycle,
    NoDeadEnd,
    Reachable,
    Set,
    Spec,
    Unreachable,
)
from analint.backends.fast import graph, native
from analint.backends.fast.circuits import DOMAIN_LIMIT, Circuits
from analint.backends.fast.native import BDD, Unsupported, load
from analint.cli import app
from analint.reporter.base import Code
from analint.validator import explorer
from analint.validator.engine import validate, validate_spec
from analint.validator.selection import SelectionError

CLOAK = Path(__file__).parent.parent / "examples" / "cloak"


@pytest.fixture
def no_smt_solver(monkeypatch):
    """Keep the stock fallback reachable when the optional SMT extra is installed."""
    monkeypatch.setitem(sys.modules, "analint.backends.fast.smt_relation", None)


@pytest.mark.parametrize("wide", [False, True])
def test_fast_checks_root_domain_before_building_graph(monkeypatch, wide):
    class Counter(Entity):
        value: int = Field(0, ge=0, le=10 * DOMAIN_LIMIT)

    if wide:
        query = AlwaysHolds(
            Counter.value < DOMAIN_LIMIT,
            given_any=[[Counter(value=value)] for value in range(DOMAIN_LIMIT + 1)],
            id="check",
        )

        def unexpected_graph(*args, **kwargs):
            pytest.fail("the wide slice should fall back before graph construction")

        monkeypatch.setattr(native, "load", lambda: object())
        monkeypatch.setattr(graph.Graph, "__init__", unexpected_graph)
    else:
        query = Reachable(Counter.value == 1, id="check")

    spec = Spec(
        id="counter",
        name="Counter",
        actions=[Action(id="increment", pre=[Counter.value == 0], effect=[Add(Counter.value, 1)])],
        queries=[query],
    )
    stock = validate_spec(spec, checks=["check"])
    result = validate_spec(spec, fast=True, checks=["check"])

    assert result.verdict == stock.verdict
    [checked] = result.query_results
    assert checked.status == stock.query_results[0].status
    assert checked.backend == ("stock" if wide else "bdd")


@pytest.mark.usefixtures("no_smt_solver")
def test_fast_uses_stock_for_selected_checks_when_compiler_is_unavailable(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("ANALINT_FAST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CC", str(tmp_path / "missing-compiler"))
    requested = ["win_is_reachable"]
    stock = validate(CLOAK, checks=requested)
    run_query = explorer.run_query

    def check_stderr_then_run(*args, **kwargs):
        [notice] = capsys.readouterr().err.splitlines()
        assert "fast backend unavailable" in notice and "running the stock checker" in notice
        assert "missing-compiler" in notice
        assert "ANALINT_FAST_CACHE_DIR" in notice
        return run_query(*args, **kwargs)

    monkeypatch.setattr(explorer, "run_query", check_stderr_then_run)
    result = validate(CLOAK, fast=True, checks=requested)
    assert [(q.query_id, q.status, q.backend) for q in result.query_results] == [
        (q.query_id, q.status, "stock") for q in stock.query_results
    ]
    assert any(f.code is Code.FAST_UNAVAILABLE for f in result.exploration_findings)


@pytest.mark.usefixtures("no_smt_solver")
def test_fast_cli_keeps_fallback_notice_out_of_json_stdout(tmp_path, monkeypatch):
    monkeypatch.setenv("ANALINT_FAST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CC", str(tmp_path / "missing-compiler"))
    entry = tmp_path / "spec.py"
    entry.write_bytes((CLOAK / "spec.py").read_bytes())
    args = ["check", str(entry), "--fast", "--check", "win_is_reachable"]
    cli = CliRunner().invoke(app, [*args, "-f", "json"])
    assert cli.exit_code == 0, cli.exception
    [notice] = cli.stderr.splitlines()
    assert "fast backend unavailable" in notice and "running the stock checker" in notice
    report = json.loads(cli.stdout)
    [query] = report["queries"]
    assert query["status"] == "PASS"
    assert query["backend"] == "stock"
    assert any(f["code"] == "fast.unavailable" for f in report["exploration"])
    assert report["summary"]["warnings"] == 1

    terminal_entry = tmp_path / "terminal.py"
    terminal_entry.write_bytes(entry.read_bytes())
    cli = CliRunner().invoke(
        app, ["check", str(terminal_entry), "--fast", "--check", "win_is_reachable"]
    )
    assert cli.exit_code == 0, cli.exception
    assert "fast backend unavailable" in cli.stdout


@pytest.mark.usefixtures("no_smt_solver")
def test_fast_cli_reports_domain_timeout_once(tmp_path, monkeypatch):
    ticks = count()
    monkeypatch.setattr(graph, "monotonic", lambda: float(next(ticks)))
    entry = tmp_path / "spec.py"
    entry.write_bytes((CLOAK / "spec.py").read_bytes())
    args = ["check", str(entry), "--fast", "-f", "json"]
    cli = CliRunner().invoke(app, args)
    assert cli.exit_code == 0, cli.exception
    [notice] = cli.stderr.splitlines()
    assert "finite domain inference timed out" in notice
    report = json.loads(cli.stdout)
    assert all(
        query["status"] == "PASS" and query["backend"] == "stock" for query in report["queries"]
    )
    assert [finding["code"] for finding in report["exploration"]] == ["fast.inference_timeout"]


def test_fast_selection_and_incompatible_options():
    requested = ["win_is_reachable"]
    result = validate(CLOAK, fast=True, checks=requested)
    assert [(q.query_id, q.status, q.backend) for q in result.query_results] == [
        ("win_is_reachable", "PASS", "bdd")
    ]
    with pytest.raises(SelectionError, match="incompatible"):
        validate(CLOAK, fast=True, sliced=False)
    for option in ("--no-slice", "--tlc", "--cache", "--explain-recovery"):
        cli = CliRunner().invoke(app, ["check", str(CLOAK), "--fast", option])
        assert cli.exit_code == 2


def test_fast_preserves_separate_roots_across_a_terminal_lock():
    class Ticket(Entity):
        phase: str = Lifecycle(
            initial="open", transitions={"open": ["closed"]}, terminal=["closed"]
        )
        pages: int = Field(0, ge=0, le=1, saturate=True)

    query = Reachable(
        Ticket.pages == 1, id="written", given_any=[[Ticket()], [Ticket(phase="closed")]]
    )
    spec = Spec(
        id="tickets",
        name="Tickets",
        actions=[Action(id="write", effect=[Add(Ticket.pages, 1)])],
        queries=[query],
    )
    [result] = validate_spec(spec, fast=True).query_results
    assert result.status == validate_spec(spec).query_results[0].status == "FAIL"
    assert result.backend == "bdd"
    assert any(
        finding.code == Code.INITIAL_STATE and "Ticket.phase='closed'" in finding.message
        for finding in result.findings
    )


@pytest.mark.usefixtures("no_smt_solver")
def test_failed_symbolic_witness_replay_uses_stock(monkeypatch):
    from analint.backends.fast.graph import Graph
    from analint.backends.fast.native import ReplayError

    def broken_replay(*args, **kwargs):
        raise ReplayError("injected replay failure")

    monkeypatch.setattr(Graph, "_replay", broken_replay)
    result = validate(CLOAK, fast=True, checks=["win_is_reachable"])
    [query] = result.query_results
    assert (query.status, query.backend) == ("PASS", "stock")
    assert any(f.code is Code.FAST_REPLAY_FAILED for f in result.exploration_findings)


def _statuses(result):
    return {
        **{item.invariant_id: item.status for item in result.invariant_results},
        **{item.query_id: item.status for item in result.query_results},
    }


def test_fast_fallback_requires_real_firing_for_dead_actions():
    class Parcel(Entity):
        price: float = 0.5
        shipped: int = Field(0, ge=0, le=5)
        attempts: int = Field(0, ge=0, le=5)

    ship = Action(
        id="ship",
        pre=[Parcel.attempts == 2, Parcel.shipped < 5],
        effect=[Add(Parcel.shipped, 1)],
    )
    bump = Action(
        id="bump",
        pre=[Parcel.price < 0.7, Parcel.attempts < 5],
        effect=[Set(Parcel.price, 1.5), Add(Parcel.attempts, 1)],
    )
    spec = Spec(
        id="parcels", name="Parcels", actions=[ship, bump], queries=[DeadActions(id="dead")]
    )
    assert (
        _statuses(validate_spec(spec))
        == _statuses(validate_spec(spec, fast=True))
        == {"dead": "FAIL"}
    )


@pytest.mark.parametrize("with_query", [False, True])
def test_fast_proves_invariant_when_excluded_action_preserves_it(with_query):
    class Job(Entity):
        value: int = Field(0, ge=0, le=2, saturate=True)
        tries: int = 0
        done: bool = False

    class Paid(Event):
        amount: int = 0

    pay = Action(id="pay", pre=[Paid.amount == 1], effect=[Add(Job.value, 1)])
    retry = Action(id="retry", pre=[Job.tries < 3], effect=[Add(Job.value, 1), Add(Job.tries, 1)])
    inv = Invariant(And(Job.tries < 5, Job.done == False), id="bounded")  # noqa: E712
    queries = [Reachable(Job.done == True, id="finishes")] if with_query else []  # noqa: E712
    spec = Spec(id="jobs", name="Jobs", actions=[pay, retry], invariants=[inv], queries=queries)
    expected = {"bounded": "PASS", **({"finishes": "FAIL"} if with_query else {})}
    stock, fast = validate_spec(spec), validate_spec(spec, fast=True)
    assert _statuses(stock) == _statuses(fast) == expected
    assert fast.invariant_results[0].backend == "bdd"
    assert (
        fast.invariant_results[0].states_explored == stock.invariant_results[0].states_explored == 4
    )
    assert fast.invariant_results[0].trace is stock.invariant_results[0].trace is None


def test_fast_selected_unsupported_query_uses_stock():
    class Counter(Entity):
        value: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="count",
        name="Count",
        actions=[Action(id="up", pre=[Counter.value < 2], effect=[Add(Counter.value, 1)])],
        invariants=[Invariant(Counter.value <= 2, id="bounded")],
        queries=[AlwaysHolds(Counter.value < (1 << 1025), id="safe")],
    )
    stock = validate_spec(spec, checks=["safe"])
    fast = validate_spec(spec, checks=["safe"], fast=True)
    assert _statuses(fast) == _statuses(stock) == {"safe": "PASS"}
    assert fast.query_results[0].backend == "stock"
    assert fast.selection == {
        **stock.selection,
        "options": {**stock.selection["options"], "fast": True},
    }


def test_fast_selected_invariant_ignores_unrelated_failing_invariant():
    class Counter(Entity):
        value: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="count",
        name="Count",
        actions=[Action(id="up", pre=[Counter.value < 2], effect=[Add(Counter.value, 1)])],
        invariants=[
            Invariant(Counter.value < 1, id="stop"),
            Invariant(Counter.value <= 2, id="bounded"),
        ],
    )
    stock = validate_spec(spec, checks=["bounded"])
    fast = validate_spec(spec, fast=True, checks=["bounded"])
    assert _statuses(stock) == _statuses(fast) == {"bounded": "PASS"}
    assert stock.verdict == fast.verdict == "PASS"


def test_symbolic_graph_survives_time_spent_in_stock(monkeypatch):
    class Counter(Entity):
        value: int = Field(0, ge=0, le=100)

    spec = Spec(
        id="count",
        name="Count",
        max_states=5,
        actions=[Action(id="up", pre=[Counter.value < 100], effect=[Add(Counter.value, 1)])],
        queries=[
            AlwaysHolds(Counter.value <= 100, id="before"),
            AlwaysHolds(Counter.value < 100.5, id="stock"),
            AlwaysHolds(Counter.value <= 100, id="after"),
        ],
    )
    run_query = explorer.run_query

    def slow_stock(query, *args, **kwargs):
        if query.id == "stock":
            sleep(4.05)
        return run_query(query, *args, **kwargs)

    monkeypatch.setattr(explorer, "run_query", slow_stock)
    result = validate_spec(spec, fast=True)
    assert [(q.status, q.backend) for q in result.query_results] == [
        ("PASS", "bdd"),
        ("INCONCLUSIVE", None),
        ("PASS", "bdd"),
    ]


def test_native_growth_preserves_old_refs_and_exact_counts():
    # Equality with all left bits first forces the arena to grow repeatedly,
    # including the move from heap storage to mapped tables on macOS.
    width = 16
    bdd = BDD(load(), 2 * width)
    early = bdd.var(0)
    initial_bytes = bdd.memory()
    equal = 1
    for bit in range(width):
        left = bdd.var(2 * bit)
        right = bdd.var(2 * (width + bit))
        equal = bdd.both(equal, bdd.ite(left, right, right ^ 1))
    bdd.ensure()
    assert bdd.memory() > initial_bytes
    total = 1 << (2 * width)
    assert bdd.cardinality(equal) == 1 << width
    assert bdd.cardinality(equal ^ 1) == total - (1 << width)
    assert bdd.cardinality(early) == total // 2
    assert bdd.cardinality(bdd.both(early, equal)) == 1 << (width - 1)
    assert bdd.var(0) == early
    assert bdd.cardinality(0) == 0
    assert bdd.cardinality(1) == total


def test_circuit_pair_loop_stops_at_the_native_limit(monkeypatch):
    bdd = BDD(load(), 1)
    circuits = Circuits(bdd, {}, frozenset())
    compared = []

    def compare(a, b):
        compared.append((a, b))
        return a == b

    def ensure():
        if len(compared) >= 20:
            raise Unsupported("injected circuit deadline")

    monkeypatch.setattr(bdd, "ensure", ensure)
    with pytest.raises(Unsupported, match="injected circuit deadline"):
        circuits.binary({(int, 0): 1}, {(int, i): 1 for i in range(10_000)}, compare)
    assert len(compared) < 10_000


def _load_native_in_child(*, umask=0o022, **env):
    return subprocess.run(
        [sys.executable, "-B", "-c", "from analint.backends.fast.native import load; load()"],
        env={k: v for k, v in os.environ.items() if k != "ANALINT_FAST_CACHE_DIR"} | env,
        umask=umask,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_native_cache_starts_with_a_group_writable_umask(tmp_path):
    proc = _load_native_in_child(umask=0o002, HOME=str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / ".cache").stat().st_mode & 0o022 == 0
    assert ((tmp_path / ".cache" / "analint-fast").stat().st_mode & 0o777) == 0o700


def test_native_cache_uses_private_temp_directory_when_default_is_a_file(tmp_path, monkeypatch):
    home_cache = tmp_path / "home" / ".cache"
    home_cache.mkdir(parents=True)
    (home_cache / "analint-fast").touch()
    temp = tmp_path / "temp"
    temp.mkdir()

    monkeypatch.setattr(Path, "home", lambda: home_cache.parent)
    monkeypatch.setattr(native.tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(native, "_open_library", lambda library: library)
    library = native._library.__wrapped__(None, "cc")
    cache = temp / f"analint-fast-{os.getuid()}"
    assert library.parent == cache
    assert cache.stat().st_mode & 0o777 == 0o700


def test_native_cache_rebuilds_an_unloadable_library(tmp_path):
    env = {"ANALINT_FAST_CACHE_DIR": str(tmp_path / "cache")}
    first = _load_native_in_child(**env)
    assert first.returncode == 0, first.stderr
    [library] = (tmp_path / "cache").glob("*.so")
    library.chmod(0o700)
    library.write_bytes(b"")
    second = _load_native_in_child(**env)
    assert second.returncode == 0, second.stderr
    assert library.stat().st_size > 0
    assert library.stat().st_mode & 0o777 == 0o500


@pytest.mark.usefixtures("no_smt_solver")
def test_fast_warns_and_falls_back_on_unresolvable_cache_path(monkeypatch):
    monkeypatch.setenv("ANALINT_FAST_CACHE_DIR", "~analint-no-such-user/cache")
    result = validate(CLOAK, fast=True, checks=["win_is_reachable"])
    assert [(q.status, q.backend) for q in result.query_results] == [("PASS", "stock")]
    assert any(f.code is Code.FAST_UNAVAILABLE for f in result.exploration_findings)


@pytest.mark.parametrize("seed", range(60))
def test_mixed_models_preserve_stock_decisions(seed):
    random = Random(seed)

    class Core(Entity):
        step: int = Field(0, ge=0, le=4)

    class Order(Entity):
        tries: int = Field(0, ge=0, le=4, saturate=True)
        done: bool = False
        price: float = 0.5

    class Paid(Event):
        amount: int = 0

    limit = random.randrange(1, 5)
    goal = random.randrange(5)
    guards = random.choice(
        [[], [Order.price < 0.7], [Paid.amount == 1], [Order.price < 0.7, Paid.amount == 1]]
    )
    actions = [
        Action(id="core", pre=[Core.step < limit], effect=[Add(Core.step, 1)]),
        Action(id="retry", pre=[Order.tries < limit], effect=[Add(Order.tries, 1)]),
        Action(id="reprice", pre=guards, effect=[Set(Order.price, 1.5), Add(Order.tries, 1)]),
        Action(id="finish", pre=[Order.tries == goal], effect=[Set(Order.done, True)]),
    ]
    queries = [
        Reachable(Core.step == goal, id="core_goal"),
        AlwaysHolds(Core.step < limit + 0.5, id="float_literal"),
        random.choice([Reachable, Unreachable, AlwaysHolds, NoDeadEnd])(
            Order.done == True,  # noqa: E712
            id="mixed",
        ),
        DeadActions(id="dead"),
    ]
    inv = Invariant(And(Order.tries <= limit, Order.done == False), id="bounded")  # noqa: E712
    spec = Spec(
        id="mixed",
        name="Mixed model",
        actions=actions,
        invariants=[inv],
        queries=queries,
        max_states=random.choice([3, 5, 50]),
    )
    stock = _statuses(validate_spec(spec))
    fast = validate_spec(spec, fast=True)
    assert fast.query_results[0].backend == "bdd"
    fallback = fast.query_results[1]
    assert fallback.backend == (None if fallback.status == "INCONCLUSIVE" else "stock")
    assert [attempt.engine for attempt in fallback.attempts] == ["bdd", "stock"]
    for check, status in _statuses(fast).items():
        if stock[check] != "INCONCLUSIVE":
            assert status == stock[check]


def test_earlier_checks_do_not_use_up_the_limit_of_later_ones():
    class Box(Entity):
        a: int = Field(0, ge=0, le=15)
        b: int = Field(0, ge=0, le=15)
        c: int = Field(0, ge=0, le=15)
        d: int = Field(0, ge=0, le=15)

    fields = [Box.a, Box.b, Box.c, Box.d]
    actions = [Action(id=f"up_{x.field_name}", pre=[x < 15], effect=[Add(x, 1)]) for x in fields]
    queries = []
    for i in range(16):
        p, q, r = 1 + i % 3, 1 + i // 3 % 3, 1 + i // 9
        total = Box.a * p + Box.b * q + Box.c * r + Box.d
        queries.append(AlwaysHolds(total <= 15 * (p + q + r + 1), id=f"q{i}"))
    for order in (queries, queries[::-1]):
        spec = Spec(id="boxes", name="Boxes", actions=actions, queries=order)
        result = validate_spec(spec, fast=True)
        assert [(q.status, q.backend) for q in result.query_results] == [("PASS", "bdd")] * 16
        assert sum(q.elapsed_ms for q in result.query_results) > 10


def test_stock_fallback_can_rely_on_actions_assessed_symbolically():
    class A(Entity):
        v: int = Field(0, ge=0, le=3, saturate=True)

    class B(Entity):
        v: int = Field(0, ge=0, le=3, saturate=True)
        price: float = 0.5

    class C(Entity):
        v: int = Field(0, ge=0, le=3, saturate=True)
        flag: bool = False

    spec = Spec(
        id="partial",
        name="Partial coverage",
        actions=[
            Action(id="a0", pre=[A.v < 2, B.price < 0.7], effect=[Add(B.v, 1), Set(B.price, 1.5)]),
            Action(id="a1", effect=[Add(C.v, 1), Set(C.flag, True)]),
            Action(id="a2", effect=[Add(C.v, 1), Set(B.price, 1.5)]),
            Action(id="a3", pre=[A.v < 2], effect=[Add(A.v, 1)]),
        ],
        invariants=[Invariant(And(C.v <= 3, C.v <= 3), id="bounded")],
        max_states=40,
    )
    assert _statuses(validate_spec(spec)) == {"bounded": "PASS"}
    assert _statuses(validate_spec(spec, fast=True)) == {"bounded": "PASS"}


def test_fast_replays_a_long_counter_witness():
    class Counter(Entity):
        low: int = Field(0, ge=0, le=31)
        high: int = Field(0, ge=0, le=31)

    spec = Spec(
        id="long_counter",
        name="Long counter",
        actions=[
            Action(id="increment", pre=[Counter.low < 31], effect=[Add(Counter.low, 1)]),
            Action(
                id="carry",
                pre=[Counter.low == 31, Counter.high < 31],
                effect=[Set(Counter.low, 0), Add(Counter.high, 1)],
            ),
        ],
        queries=[Reachable(And(Counter.high == 31, Counter.low == 31), id="at_limit")],
    )

    [query] = validate_spec(spec, fast=True, max_states=2, checks=["at_limit"]).query_results
    assert (query.status, query.backend) == ("PASS", "bdd")
    assert query.trace == (["increment"] * 31 + ["carry"]) * 31 + ["increment"] * 31


@pytest.mark.usefixtures("no_smt_solver")
def test_fast_reports_each_witness_limit_with_one_stderr_notice(monkeypatch, capsys):
    class Counter(Entity):
        value: int = Field(0, ge=0, le=2, saturate=True)

    spec = Spec(
        id="limited_counter",
        name="Limited counter",
        actions=[Action(id="increment", effect=[Add(Counter.value, 1)])],
        queries=[
            Reachable(Counter.value == 1, id="first"),
            Reachable(Counter.value == 2, id="second"),
        ],
    )

    def hit_limit(self, *args, **kwargs):
        raise native.LimitReached("native BDD node or time limit reached during witness search")

    monkeypatch.setattr(BDD, "image", hit_limit)
    result = validate_spec(spec, fast=True)
    assert [(q.status, q.backend) for q in result.query_results] == [("PASS", "stock")] * 2
    [notice] = capsys.readouterr().err.splitlines()
    assert "limit reached" in notice and "using stock" in notice
    limits = [f for f in result.exploration_findings if f.code == Code.FAST_LIMIT_REACHED]
    assert [f.location for f in limits] == ["query:first", "query:second"]
    assert all("during witness search" in f.message for f in limits)
