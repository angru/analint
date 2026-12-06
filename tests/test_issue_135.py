"""Phase 1 engine routing through the normal verification entry points."""

import json
import shutil
from subprocess import TimeoutExpired
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from analint.backends.fast import check as fast_check
from analint.backends.fast import graph as fast_graph
from analint.backends.fast import native, smt_bmc
from analint.backends.fast.graph import Graph
from analint.cli import app

MODEL = """\
from analint import Action, Add, AlwaysHolds, Contract, DeadActions, Entity, Field
from analint import Invariant, Reachable, Spec

class Count(Entity):
    value: int = Field(0, ge=0, le=3)

up = Action(pre=[Count.value < 3], effect=[Add(Count.value, 1)])
can_reach = Reachable(Count.value == 3)
also_reaches = Reachable(Count.value == 2)
safe = Invariant(Count.value <= 3)
live = DeadActions()
part = Contract(id="part", invariants=[safe], queries=[can_reach])
spec = Spec(id="counter", name="Counter", actions=[up], imports=[part],
            queries=[also_reaches, live])
"""


@pytest.fixture
def spec_file(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(MODEL)
    return entry


def check(path, *args, exit_code=0):
    run = CliRunner().invoke(app, ["check", str(path), "-f", "json", *args])
    assert run.exit_code == exit_code, (run.exception, run.stdout, run.stderr)
    return json.loads(run.stdout)


def rows(report):
    return {row["id"]: row for row in [*report["queries"], *report["invariants"]]}


def test_profiles_are_ignored_by_stock_and_explicit_stock_does_not_build_bdd(
    spec_file, monkeypatch
):
    def unexpected_load():
        pytest.fail("the stock route loaded the BDD engine")

    monkeypatch.setattr(native, "load", unexpected_load)
    spec_file.with_name("analint.toml").write_text("invalid TOML")
    plain = check(spec_file.parent, "--profile", "missing.toml", "--engine", "invalid")
    assert plain["verdict"] == "PASS"
    assert all("attempts" not in row and "backend" not in row for row in rows(plain).values())
    report = check(
        spec_file,
        "--fast",
        "--check",
        "can_reach",
        "--profile",
        str(spec_file),
        exit_code=2,
    )
    assert "engine profile" in report["error"]
    spec_file.with_name("analint.toml").write_text(
        '[fast.engines]\n"invariant:*" = "stock"\n"query:Reachable" = "stock"\nlive = "stock"\n'
    )
    monkeypatch.undo()

    def unexpected_graph(*args, **kwargs):
        pytest.fail("the stock route constructed a BDD graph")

    monkeypatch.setattr(Graph, "__init__", unexpected_graph)
    routed = check(spec_file, "--fast")
    assert routed["verdict"] == plain["verdict"]
    for row in rows(routed).values():
        assert row["backend"] == "stock"
        [attempt] = row["attempts"]
        assert attempt["engine"] == "stock" and attempt["source"] == "profile"
        assert attempt["outcome"] == "decided"
        assert attempt["bounds"]["max_states"] > 0


def test_exact_selector_precedes_groups_and_cli_precedes_profile(spec_file, tmp_path):
    spec_file.with_name("analint.toml").write_text("invalid TOML")
    profile = tmp_path / "choose.toml"
    profile.write_text(
        '[fast.engines]\n"contract:part" = "stock"\n"query:can_reach" = "bdd"\n"live" = "stock"\n'
    )
    report = rows(
        check(
            spec_file,
            "--fast",
            "--profile",
            str(profile),
            "--engine",
            "query:Reachable=stock",
            "--engine",
            "can_reach=bdd",
        )
    )
    assert {name: row["backend"] for name, row in report.items()} == {
        "can_reach": "bdd",
        "also_reaches": "stock",
        "safe": "stock",
        "live": "stock",
    }
    assert report["can_reach"]["attempts"][0]["source"] == "cli"
    assert report["can_reach"]["trace"] == ["up"] * 3
    assert report["safe"]["attempts"][0]["source"] == "profile"
    adjacent = rows(check(spec_file, "--fast", "--profile", str(profile)))
    assert adjacent["can_reach"]["backend"] == "bdd"
    assert adjacent["can_reach"]["attempts"][0]["source"] == "profile"


@pytest.mark.parametrize(
    ("rules", "options", "message"),
    [
        ('"contract:part" = "stock"\n"query:Reachable" = "bdd"', (), "conflicting"),
        ('"can_reach" = "bdd"\n"query:can_reach" = "stock"', (), "conflicting"),
        ('"query:Unreachable" = "bdd"', (), "matches no check"),
        ('"contract:missing" = "stock"', (), "matches no check"),
        ('"also_reaches" = "mistyped"', (), "unknown engine"),
        ('"live" = {engine = "bdd", strict = "true"}', (), "boolean"),
        ("", ("--engine", "can_reach"), "SELECTOR=ENGINE"),
        ("", ("--engine", "also_reaches=bdd", "--engine", "also_reaches=stock"), "conflicting"),
    ],
)
def test_engine_usage_errors_resolve_before_check_filter(spec_file, rules, options, message):
    spec_file.with_name("analint.toml").write_text(f"[fast.engines]\n{rules}\n")
    report = check(spec_file, "--fast", "--check", "live", *options, exit_code=2)
    assert message in report["error"]


def test_unavailable_smt_has_ordered_fallback_or_strict_inconclusive(spec_file, monkeypatch):
    monkeypatch.setattr(smt_bmc, "which", lambda _: None)
    profile = spec_file.with_name("analint.toml")
    profile.write_text(
        '[fast.engines]\ncan_reach = "smt-bmc"\n'
        'also_reaches = {engine = "smt-bmc", strict = true, max_depth = 32}\n'
    )
    report = check(spec_file, "--fast", exit_code=4)
    by_id = rows(report)
    assert [(a["engine"], a["source"], a["outcome"]) for a in by_id["can_reach"]["attempts"]] == [
        ("smt-bmc", "profile", "unavailable"),
        ("bdd", "auto", "decided"),
    ]
    strict = by_id["also_reaches"]
    assert strict["status"] == "INCONCLUSIVE" and "backend" not in strict
    assert [a["engine"] for a in strict["attempts"]] == ["smt-bmc"]
    assert strict["attempts"][0]["bounds"]["max_depth"] == 32


def test_strict_bdd_timeout_cannot_poison_subsequent_checks(spec_file):
    spec_file.with_name("analint.toml").write_text(
        '[fast.engines]\nalso_reaches = {engine = "bdd", strict = true, timeout_seconds = 1e-12}\n'
    )
    report = rows(check(spec_file, "--fast", exit_code=4))
    timed_out = report["also_reaches"]
    assert timed_out["status"] == "INCONCLUSIVE" and "backend" not in timed_out
    [attempt] = timed_out["attempts"]
    assert (attempt["engine"], attempt["outcome"]) == ("bdd", "limit_reached")
    assert attempt["bounds"] == {"timeout_seconds": 1e-12}
    assert report["can_reach"]["backend"] == "bdd"


@pytest.mark.parametrize("target", ["can_reach", "safe"])
def test_explicit_stock_deadline_bounds_the_deciding_search(spec_file, target):
    profile = spec_file.with_name("analint.toml")
    profile.write_text(
        f'[fast.engines]\n{target} = {{engine = "stock", timeout_seconds = 1e-12}}\n'
    )
    row = rows(check(spec_file, "--fast", "--check", target, exit_code=4))[target]
    assert row["status"] == "INCONCLUSIVE" and "backend" not in row
    [attempt] = row["attempts"]
    assert (attempt["engine"], attempt["outcome"]) == ("stock", "limit_reached")
    assert attempt["bounds"]["timeout_seconds"] == 1e-12


def test_missing_bdd_runtime_records_attempt_and_single_terminal_fallback(spec_file, monkeypatch):
    loads = 0

    def unavailable():
        nonlocal loads
        loads += 1
        raise native.NativeUnavailable("missing test compiler")

    monkeypatch.setattr(native, "load", unavailable)
    monkeypatch.setattr(smt_bmc, "which", lambda _: None)
    report = rows(check(spec_file, "--fast"))
    assert loads == 1
    for name, row in report.items():
        assert row["backend"] == "stock"
        first, *middle, last = row["attempts"]
        assert (first["engine"], first["outcome"], first["reason"]) == (
            "bdd",
            "unavailable",
            "missing test compiler",
        )
        expected = [("smt-bmc", "unavailable")] if name in {"can_reach", "also_reaches"} else []
        assert [(a["engine"], a["outcome"]) for a in middle] == expected
        assert (last["engine"], last["outcome"]) == ("stock", "decided")
    terminal = CliRunner().invoke(app, ["check", str(spec_file), "--fast"])
    assert terminal.exit_code == 0
    assert (
        terminal.stdout.count("Engine fallback to smt-bmc for 2 check(s), stock for 4 check(s)")
        == 1
    )


def test_failed_replay_is_reported_then_stock_proves_the_query(spec_file, monkeypatch):
    def bad_replay(*args, **kwargs):
        raise native.ReplayError("planted mismatch")

    monkeypatch.setattr(Graph, "_replay", bad_replay)
    row = rows(check(spec_file, "--fast", "--check", "can_reach", "--engine", "can_reach=bdd"))[
        "can_reach"
    ]
    assert row["status"] == "PASS" and row["backend"] == "stock"
    assert row["trace"] == ["up"] * 3
    first, second = row["attempts"]
    assert (first["outcome"], first["reason"]) == ("replay_failed", "planted mismatch")
    assert (second["engine"], second["outcome"]) == ("stock", "decided")


def test_compatible_routes_share_graph_construction(spec_file, monkeypatch):
    built = []
    init = Graph.__init__

    def capture(self, *args, **kwargs):
        built.append(self)
        init(self, *args, **kwargs)

    monkeypatch.setattr(Graph, "__init__", capture)
    report = rows(check(spec_file, "--fast", "--check", "can_reach", "--check", "also_reaches"))
    assert {row["backend"] for row in report.values()} == {"bdd"}
    assert len(built) == 1


def test_strict_query_keeps_mandatory_change_rule_coverage(spec_file):
    spec_file.write_text(
        MODEL.replace(
            "effect=[Add(Count.value, 1)])",
            "effect=[Add(Count.value, 1)], ensures=[Count.value < 2])",
        )
    )
    spec_file.with_name("analint.toml").write_text(
        '[fast.engines]\ncan_reach = {engine = "smt-bmc", strict = true}\n'
    )
    result = check(spec_file, "--fast", "--check", "can_reach", exit_code=1)
    assert rows(result)["can_reach"]["status"] == "INCONCLUSIVE"
    assert any(f["code"] == "transition.ensure_violated" for f in result["exploration"])


@pytest.mark.parametrize(
    ("error", "constructions"),
    [(native.LimitReached, 1), (native.RouteDeadline, 3)],
)
def test_graph_failures_are_shared_only_for_native_limits(
    spec_file, monkeypatch, error, constructions
):
    spec_file.write_text(
        MODEL.replace(
            "spec = Spec(",
            "third = Reachable(Count.value == 1)\nspec = Spec(",
        ).replace("queries=[also_reaches, live]", "queries=[also_reaches, live, third]")
    )
    builds = 0

    def fail_build(*args, **kwargs):
        nonlocal builds
        builds += 1
        raise error("planted graph limit")

    monkeypatch.setattr(Graph, "__init__", fail_build)
    monkeypatch.setattr(smt_bmc, "which", lambda _: None)
    report = rows(
        check(
            spec_file,
            "--fast",
            "--check",
            "can_reach",
            "--check",
            "also_reaches",
            "--check",
            "third",
        )
    )
    assert builds == constructions
    for row in report.values():
        assert row["backend"] == "stock"
        assert [a["outcome"] for a in row["attempts"]] == [
            "limit_reached",
            "unavailable",
            "decided",
        ]


@pytest.mark.parametrize(
    ("outcome", "backend"),
    [("decided", "smt-bmc"), ("limit_reached", "stock"), ("replay_failed", "stock")],
)
def test_auto_tries_short_smt_after_bdd(spec_file, monkeypatch, outcome, backend):
    def unsupported(*args, **kwargs):
        raise native.Unsupported("planted BDD skip")

    def solve(args, *, input, timeout, **kwargs):
        assert 0 < timeout <= 0.5
        if outcome == "limit_reached":
            raise TimeoutExpired(args, timeout)
        depth = 1 if outcome == "replay_failed" else 3
        if f"(declare-const b{depth} Int)" not in input:
            return SimpleNamespace(stdout="unsat")
        choices = " ".join(f"(a{i} 0)" for i in range(depth))
        return SimpleNamespace(stdout=f"sat\n({choices})" if "(get-value" in input else "sat")

    monkeypatch.setattr(native, "load", lambda: object())
    monkeypatch.setattr(Graph, "__init__", unsupported)
    monkeypatch.setattr(smt_bmc, "which", lambda _: "z3")
    monkeypatch.setattr(smt_bmc, "run", solve)
    row = rows(check(spec_file, "--fast", "--check", "can_reach"))["can_reach"]
    assert row["status"] == "PASS" and row["backend"] == backend
    assert row["trace"] == ["up"] * 3
    expected = [("bdd", "unsupported"), ("smt-bmc", outcome)]
    if backend == "stock":
        expected.append(("stock", "decided"))
    assert [(a["engine"], a["outcome"]) for a in row["attempts"]] == expected


def test_auto_skips_smt_for_no_dead_end(spec_file, monkeypatch):
    spec_file.write_text(
        MODEL.replace(
            "import Invariant, Reachable", "import Invariant, NoDeadEnd, Reachable"
        ).replace("can_reach = Reachable(", "can_reach = NoDeadEnd(")
    )

    def unavailable():
        raise native.NativeUnavailable("missing test compiler")

    monkeypatch.setattr(native, "load", unavailable)
    row = rows(check(spec_file, "--fast", "--check", "can_reach"))["can_reach"]
    assert row["backend"] == "stock"
    assert [a["engine"] for a in row["attempts"]] == ["bdd", "stock"]


def test_completed_bdd_decision_survives_deadline(spec_file, monkeypatch):
    now = 0.0
    evaluate = fast_check._query_result

    def decide(*args, **kwargs):
        nonlocal now
        result = evaluate(*args, **kwargs)
        now = 21.0
        return result

    monkeypatch.setattr(fast_check, "monotonic", lambda: now)
    monkeypatch.setattr(native, "monotonic", lambda: now)
    monkeypatch.setattr(fast_graph, "monotonic", lambda: now)
    monkeypatch.setattr(fast_check, "_query_result", decide)
    row = rows(check(spec_file, "--fast", "--check", "can_reach", "--max-states", "2"))["can_reach"]
    assert row["status"] == "PASS" and row["backend"] == "bdd"
    assert [attempt["outcome"] for attempt in row["attempts"]] == ["decided"]


def test_missing_bdd_runtime_warns_eagerly_for_stock_only_route(spec_file, monkeypatch):
    def unavailable():
        raise native.NativeUnavailable("missing test compiler")

    monkeypatch.setattr(native, "load", unavailable)
    run = CliRunner().invoke(
        app,
        [
            "check",
            str(spec_file),
            "--fast",
            "--check",
            "safe",
            "--engine",
            "safe=stock",
            "-f",
            "json",
        ],
    )
    assert run.exit_code == 0, (run.exception, run.stdout, run.stderr)
    report = json.loads(run.stdout)
    assert [attempt["engine"] for attempt in rows(report)["safe"]["attempts"]] == ["stock"]
    assert [finding["code"] for finding in report["exploration"]] == ["fast.unavailable"]
    assert run.stderr.count("fast backend unavailable") == 1


def test_dead_actions_stock_fallback_reuses_completed_bdd_coverage(spec_file, monkeypatch):
    spec_file.write_text(
        MODEL.replace(
            "spec = Spec(",
            "class Other(Entity):\n"
            "    done: bool = False\n"
            "finish = Action(effect=[Set(Other.done, True)])\n"
            "spec = Spec(",
        )
        .replace("actions=[up]", "actions=[up, finish]")
        .replace(
            "from analint import Invariant, Reachable, Spec",
            "from analint import Invariant, Reachable, Set, Spec",
        )
    )
    init = Graph.__init__
    cover = fast_check.cover_actions
    stock_calls = []

    def build(self, library, spec, *args, **kwargs):
        if any(action.id == "finish" for action in spec.actions):
            raise native.Unsupported("planted unsupported action")
        init(self, library, spec, *args, **kwargs)

    def stock(analysis, *args, actions, assessed, firing_proofs, **kwargs):
        stock_calls.append(tuple(action.id for action in actions))
        assert assessed == {id(action) for action in analysis.spec.actions if action.id == "up"}
        assert firing_proofs is not None
        return cover(
            analysis,
            *args,
            actions=actions,
            assessed=assessed,
            firing_proofs=firing_proofs,
            **kwargs,
        )

    monkeypatch.setattr(Graph, "__init__", build)
    monkeypatch.setattr(fast_check, "cover_actions", stock)
    row = rows(check(spec_file, "--fast", "--check", "live"))["live"]
    assert row["status"] == "PASS" and row["backend"] == "stock"
    assert [attempt["outcome"] for attempt in row["attempts"]] == ["unsupported", "decided"]
    assert stock_calls == [("finish",)]


@pytest.mark.parametrize("route_limited", [False, True])
def test_native_time_limit_is_classified_by_active_budget(route_limited):
    bdd = native.BDD(native.load(), 1)
    bdd.activate(native.monotonic() + 1 if route_limited else None)
    # This interval is below native clock resolution.
    bdd.lib.bdd_use(bdd.handle, 1e-15)
    bdd.ensure(poll_deadline=False)
    with pytest.raises(native.RouteDeadline if route_limited else native.LimitReached) as exc:
        bdd.ensure()
    assert type(exc.value) is (native.RouteDeadline if route_limited else native.LimitReached)
    with pytest.raises(type(exc.value)):
        bdd.ensure(poll_deadline=False)


def test_native_resource_limit_stays_cacheable_under_route_budget():
    bdd = native.BDD(native.load(), 1)
    bdd.activate(native.monotonic() + 1)
    bdd.var(2)
    bdd.lib.bdd_use(bdd.handle, 1e-15)
    with pytest.raises(native.LimitReached) as exc:
        bdd.ensure()
    assert type(exc.value) is native.LimitReached


WIDE_MODEL = """\
from analint import Action, Add, Entity, Field, Reachable, Spec

class Wallet(Entity):
    balance: int = Field(0, ge=0, le=10**12)

cent = Action(pre=[Wallet.balance < 10**12], effect=[Add(Wallet.balance, 1)])
bundle = Action(pre=[Wallet.balance <= 10**12 - 97], effect=[Add(Wallet.balance, 97)])
batch = Action(pre=[Wallet.balance <= 5*10**11], effect=[Add(Wallet.balance, 5*10**11)])
funded = Reachable(Wallet.balance == 5*10**11 + 1)
spec = Spec(id="wallet", name="Wallet", actions=[cent, bundle, batch], queries=[funded])
"""


@pytest.fixture
def wide_spec(spec_file):
    spec_file.write_text(WIDE_MODEL)
    return spec_file


@pytest.mark.parametrize("real_solver", [False, True])
def test_smt_wide_balance_cli(wide_spec, monkeypatch, real_solver):
    if real_solver:
        if shutil.which("z3") is None:
            pytest.skip("Z3 executable unavailable")
    else:
        monkeypatch.setattr(smt_bmc, "which", lambda _: "z3")

        def solve(args, *, input, timeout, **kwargs):
            assert args == ["z3", "-in", "-smt2"]
            assert 0 < timeout <= 2
            assert "(assert (<= 0 b0 1000000000000))" in input
            assert "(assert (= b0 0))" in input
            if "(declare-const b2 Int)" not in input:
                return SimpleNamespace(stdout="unsat")
            assert "(= b2 (+ b1 500000000000))" in input
            assert "(<= b1 999999999903)" in input
            assert "(assert (= b2 500000000001))" in input
            return SimpleNamespace(
                stdout="sat\n((a0 2) (a1 0))" if "(get-value" in input else "sat"
            )

        monkeypatch.setattr(smt_bmc, "run", solve)

    options = ("--fast", "--max-states", "2")
    row = rows(check(wide_spec, *options, "--engine", "funded=smt-bmc"))["funded"]
    assert row["backend"] == "smt-bmc"
    assert sorted(row["trace"]) == ["batch", "cent"]
    assert [a["outcome"] for a in row["attempts"]] == ["decided"]

    wide_spec.with_name("analint.toml").write_text(
        '[fast.engines]\nfunded = {engine = "smt-bmc", strict = true, max_depth = 1}\n'
    )
    row = rows(check(wide_spec, *options, exit_code=4))["funded"]
    assert row["status"] == "INCONCLUSIVE"
    [attempt] = row["attempts"]
    assert attempt["outcome"] == "limit_reached"
    assert attempt["bounds"]["max_depth"] == 1


@pytest.mark.parametrize(
    ("answer", "timeout", "outcome"),
    [
        ("sat\n((a0 0))", 2, "replay_failed"),
        ("sat", 1e-12, "limit_reached"),
    ],
)
def test_strict_smt_rejects_bad_witness_or_timeout(
    wide_spec, monkeypatch, answer, timeout, outcome
):
    monkeypatch.setattr(smt_bmc, "which", lambda _: "z3")

    def solve(*args, input, **kwargs):
        if "(declare-const a0 Int)" not in input:
            return SimpleNamespace(stdout="unsat")
        return SimpleNamespace(stdout=answer if "(get-value" in input else "sat")

    monkeypatch.setattr(smt_bmc, "run", solve)
    wide_spec.with_name("analint.toml").write_text(
        '[fast.engines]\nfunded = {engine = "smt-bmc", strict = true, '
        f"timeout_seconds = {timeout}}}\n"
    )
    row = rows(check(wide_spec, "--fast", "--max-states", "2", exit_code=4))["funded"]
    assert row["status"] == "INCONCLUSIVE"
    [attempt] = row["attempts"]
    assert attempt["outcome"] == outcome


@pytest.mark.parametrize("engine", ["auto", "smt-bmc"])
def test_smt_witness_keeps_off_path_defect_checks(wide_spec, monkeypatch, engine):
    wide_spec.write_text(
        WIDE_MODEL.replace(
            "spec = Spec(",
            "overflow = Action(effect=[Add(Wallet.balance, 10**12 + 1)])\nspec = Spec(",
        ).replace("actions=[cent, bundle, batch]", "actions=[cent, bundle, batch, overflow]")
    )
    monkeypatch.setattr(smt_bmc, "which", lambda _: "z3")

    def unavailable():
        raise native.NativeUnavailable("missing test compiler")

    monkeypatch.setattr(native, "load", unavailable)

    def solve(*args, input, **kwargs):
        if "(declare-const a1 Int)" not in input:
            return SimpleNamespace(stdout="unsat")
        return SimpleNamespace(stdout="sat\n((a0 0) (a1 2))" if "(get-value" in input else "sat")

    monkeypatch.setattr(smt_bmc, "run", solve)
    report = check(
        wide_spec, "--fast", "--engine", f"funded={engine}", "--max-states", "2", exit_code=1
    )
    row = rows(report)["funded"]
    assert row["status"] == "PASS" and row["backend"] == "smt-bmc"
    assert any(f["location"] == "action:overflow" for f in report["exploration"])


def test_smt_route_is_learned_and_replayed_from_lock(wide_spec, monkeypatch):
    monkeypatch.setattr(smt_bmc, "which", lambda _: "z3")

    def solve(args, *, input, timeout, **kwargs):
        if "(declare-const b2 Int)" not in input:
            return SimpleNamespace(stdout="unsat")
        return SimpleNamespace(stdout="sat\n((a0 2) (a1 0))" if "(get-value" in input else "sat")

    monkeypatch.setattr(smt_bmc, "run", solve)
    wide_spec.with_name("analint.toml").write_text('[fast.engines]\nfunded = "smt-bmc"\n')
    row = rows(check(wide_spec, "--fast"))["funded"]
    assert row["backend"] == "smt-bmc"
    lock = wide_spec.with_name("analint.lock")
    assert '= "smt-bmc"' in lock.read_text()

    for options in ((), ("--locked",)):
        row = rows(check(wide_spec, *options))["funded"]
        assert row["backend"] == "smt-bmc"
        assert row["attempts"][0]["source"] == "lock"
