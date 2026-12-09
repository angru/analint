"""Learned routes through the CLI and the reusable Spec API."""

import json
import shutil
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor

import pytest
from typer.testing import CliRunner

from analint.backends.fast import check as fast_check
from analint.backends.fast import smt_bmc
from analint.backends.fast.native import LimitReached
from analint.cli import app
from analint.validator import engine_lock
from analint.validator.engine import prepare_model, validate_spec
from analint.validator.engine_lock import EngineLock

MODEL = """\
from analint import Action, Add, DeadActions, Entity, Field, Invariant, Reachable, Scenario, Spec

class Counter(Entity):
    value: int = Field(0, ge=0, le=9)
    other: int = 0
    spare: int = 0

step = Action(pre=[Counter.value < 9], effect=[Add(Counter.value, 1)])
smoke = Scenario(name="Increment", given=[Counter()], action=step, then=[Counter.value >= 1])
target = Reachable(Counter.value >= 3, label="Target reached")
other = Reachable(Counter.other == 0)
live = DeadActions()
safe = Invariant(Counter.value <= 9, label="Within bounds")
spec = Spec(id="counter", name="Counter", actions=[step],
            queries=[target, other, live], invariants=[safe], scenarios=[smoke])
"""
CLI = [sys.executable, "-B", "-c", "from analint.cli import app; app()"]


@pytest.fixture
def entry(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(MODEL)
    path.with_name("analint.toml").write_text(
        '[fast.engines]\n"invariant:*" = "stock"\n"query:Reachable" = "stock"\nlive = "stock"\n'
    )
    return path


@pytest.fixture
def no_solver(monkeypatch):
    monkeypatch.setitem(sys.modules, "analint.backends.fast.smt_relation", None)


def check(entry, *options, code=0):
    run = subprocess.run(
        [*CLI, "check", str(entry), "-f", "json", *options],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode == code, (run.stdout, run.stderr)
    return json.loads(run.stdout)


def routes(report):
    return {
        row["id"]: [(a["engine"], a["source"]) for a in row.get("attempts", ())]
        for row in [*report["queries"], *report["invariants"]]
    }


def rows(path):
    return tomllib.loads(path.read_text())["entries"]


def test_enroll_move_edit_and_prune(entry, tmp_path):
    assert all(not attempts for attempts in routes(check(entry)).values())
    cold = check(entry, "--fast")
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()
    assert all(attempts == [("stock", "profile")] for attempts in routes(cold).values())
    assert all(attempts == [("stock", "lock")] for attempts in routes(check(entry)).values())
    assert lock.read_bytes() == original

    moved = tmp_path / "moved"
    shutil.copytree(entry.parent, moved)
    entry = moved / entry.name
    lock = moved / lock.name
    assert all(
        attempts == [("stock", "lock")] for attempts in routes(check(entry, "--locked")).values()
    )
    entry.write_text(MODEL.replace("spare: int = 0", "spare: int = 100"))
    assert all(attempts == [("stock", "lock")] for attempts in routes(check(entry)).values())
    assert lock.read_bytes() == original

    entry.write_text(
        MODEL.replace("Counter.value < 9", "Counter.value <= 7").replace(
            "Add(Counter.value, 1)", "Add(Counter.value, 2)"
        )
    )
    error = check(entry, "--locked", code=2)
    assert "stale route" in str(error)
    assert lock.read_bytes() == original
    assert routes(check(entry, "--locked", "--check", "other")) == {"other": [("stock", "lock")]}
    selected = check(entry, "--check", "target")
    assert routes(selected) == {"target": [("stock", "profile")]}
    assert len(rows(lock)[entry.name]) == 5  # selected run kept the stale target
    assert routes(check(entry)) == {
        "target": [("stock", "lock")],
        "other": [("stock", "lock")],
        "live": [("stock", "profile")],
        "safe": [("stock", "profile")],
    }
    assert len(rows(lock)[entry.name]) == 4


def test_budget_profile_and_invocation_overrides(entry, tmp_path):
    lock = entry.with_name("analint.lock")
    assert "missing" in str(check(entry, "--locked", code=2))
    check(entry, "--fast")
    original = lock.read_bytes()
    profile = entry.with_name("analint.toml")
    custom = tmp_path / "custom.toml"
    custom.write_bytes(profile.read_bytes())
    extra = tmp_path.parent / f"{tmp_path.name}_patch.py"
    extra.write_text("# Empty hypothesis\n")
    for opts in [
        ("--max-states", "100"),
        ("--profile", str(custom)),
        ("--engine", "target=stock"),
        ("--what-if", str(extra)),
    ]:
        check(entry, *opts, "--check", "target")
        check(entry, "--locked", *opts, code=2)
        assert lock.read_bytes() == original
    for option in ("--no-fast", "--no-slice", "--explain-recovery"):
        assert routes(check(entry, option, "--check", "target")) == {"target": []}
    explained = check(entry, "--explain-work", "--check", "target")
    assert routes(explained) == {"target": [("stock", "lock")]}
    assert explained["exploration_work"]["properties"]["query:target"]["backend"] == "stock"
    profile.write_text(profile.read_text() + 'target = { engine = "stock", timeout_seconds = 8 }\n')
    check(entry, "--locked", "--check", "target", code=2)
    assert routes(check(entry)) == {
        "target": [("stock", "profile")],
        "other": [("stock", "lock")],
        "live": [("stock", "lock")],
        "safe": [("stock", "lock")],
    }
    entry.write_text(MODEL.replace('name="Counter"', 'name="Counter", max_states=100'))
    check(entry, "--locked", "--check", "other", code=2)


def test_invalid_lock_is_preserved_and_locked_is_usage_error(entry):
    path = entry.with_name("analint.lock")
    path.write_text("invalid TOML")
    check(entry, "--locked", code=2)
    assert routes(check(entry, "--check", "target")) == {"target": [("stock", "profile")]}
    assert path.read_text() == "invalid TOML"


def test_locked_bdd_cannot_fall_back(entry, monkeypatch, no_solver):
    entry.with_name("analint.toml").unlink()
    check(entry, "--fast", "--check", "target")
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()

    def unsupported(*args):
        args[-1].failure = "unsupported", "test limit"
        return None

    monkeypatch.setattr(fast_check, "run_query_fast", unsupported)
    runner = CliRunner()
    args = ["check", str(entry), "-f", "json", "--check", "target"]
    locked = runner.invoke(app, [*args, "--locked"])
    assert locked.exit_code == 4, locked.output
    report = json.loads(locked.stdout)
    assert routes(report) == {"target": [("bdd", "lock")]}
    assert "locked engine" in str(report)
    assert lock.read_bytes() == original
    normal = runner.invoke(app, args)
    assert normal.exit_code == 0, normal.output
    row = json.loads(normal.stdout)["queries"][0]
    assert [(a["engine"], a["source"], a["outcome"]) for a in row["attempts"]] == [
        ("bdd", "lock", "unsupported"),
        ("smt-bmc", "auto", "unavailable"),
        ("stock", "auto", "decided"),
    ]
    rerun = runner.invoke(app, [*args, "--locked"])
    assert rerun.exit_code == 0, rerun.output
    assert routes(json.loads(rerun.stdout)) == {"target": [("stock", "lock")]}


def test_learning_a_fallback_preserves_strict_verdict(entry, monkeypatch, no_solver):
    entry.with_name("analint.toml").unlink()

    def limit(*args, **kwargs):
        raise LimitReached("test resource limit")

    monkeypatch.setattr(fast_check.Graph, "__init__", limit)
    runner = CliRunner()
    args = ["check", str(entry), "-f", "json", "--check", "target", "--strict"]
    cold = runner.invoke(app, [*args, "--fast"])
    warm = runner.invoke(app, args)
    assert cold.exit_code == warm.exit_code == 0
    cold_report, warm_report = json.loads(cold.stdout), json.loads(warm.stdout)
    assert any(f["code"] == "fast.limit_reached" for f in cold_report["exploration"])
    assert routes(cold_report) == {
        "target": [("bdd", "auto"), ("smt-bmc", "auto"), ("stock", "auto")]
    }
    assert routes(warm_report) == {"target": [("stock", "lock")]}


@pytest.mark.parametrize("replay_failed", [False, True])
def test_stock_fallback_learning_after_smt_failure(entry, monkeypatch, replay_failed):
    entry.write_text(
        MODEL.replace(
            'name="Counter", actions=[step]', 'name="Counter", actions=[step], max_states=2'
        )
    )
    entry.with_name("analint.toml").write_text('[fast.engines]\ntarget = "smt-bmc"\n')

    def unsupported(*args):
        args[-1].failure = "unsupported", "planted BDD limit"
        return None

    def fail_smt(*args):
        if replay_failed:
            raise smt_bmc.ReplayError("planted mismatch")
        raise TimeoutError("planted timeout")

    monkeypatch.setattr(fast_check, "run_query_fast", unsupported)
    monkeypatch.setattr(smt_bmc, "_reachable", fail_smt)
    runner = CliRunner()
    args = ["check", str(entry), "-f", "json", "--check", "target"]
    cold = runner.invoke(app, [*args, "--fast"])
    assert cold.exit_code == 4, cold.output
    cold_report = json.loads(cold.stdout)
    assert routes(cold_report) == {
        "target": [("smt-bmc", "profile"), ("bdd", "auto"), ("stock", "auto")]
    }
    [row] = cold_report["queries"]
    assert row["attempts"][0]["outcome"] == ("replay_failed" if replay_failed else "limit_reached")
    assert row["attempts"][-1]["outcome"] == "inconclusive"
    if replay_failed:
        locked = runner.invoke(app, [*args, "--locked"])
        assert locked.exit_code == 2, locked.output
    else:
        for options in ([], [], ["--locked"]):
            warm = runner.invoke(app, [*args, *options])
            assert warm.exit_code == 4, warm.output
            assert routes(json.loads(warm.stdout)) == {"target": [("stock", "lock")]}


def test_library_only_writes_with_explicit_opt_in(entry):
    spec = prepare_model(entry).spec
    assert spec is not None
    lock = entry.with_name("analint.lock")
    validate_spec(spec, fast=True, lock_entry=entry)
    assert not lock.exists()
    validate_spec(spec, fast=True, lock_entry=entry, write_lock=True)
    assert lock.is_file()
    original = lock.read_bytes()
    result = validate_spec(spec, lock_entry=entry, locked=True)
    assert result.verdict == "PASS"
    assert all(r.attempts[0].source == "lock" for r in result.query_results)
    assert lock.read_bytes() == original


def test_own_root_invariant_routes_are_distinct(entry):
    entry.write_text(
        MODEL.replace("Counter.other == 0)", "Counter.other == 0, given=[Counter(value=2)])")
    )
    check(entry, "--fast")
    lock = entry.with_name("analint.lock")
    assert sum(key.startswith("invariant:safe|") for key in rows(lock)[entry.name]) == 2
    assert routes(check(entry, "--locked"))["safe"] == [("stock", "lock"), ("stock", "lock")]


@pytest.mark.skipif(
    engine_lock._lock_directory is None, reason="POSIX advisory locking unavailable"
)
def test_concurrent_merge_and_entry_partition(entry):
    lock = entry.with_name("analint.lock")
    check(entry, "--fast")
    original = rows(lock)[entry.name]
    neighbor = entry.with_name("neighbor.py")
    first = EngineLock(entry, locked=False, write=True, selected=False)
    second = EngineLock(entry, locked=False, write=True, selected=True)
    third = EngineLock(neighbor, locked=False, write=True, selected=True)
    concurrent = "query:concurrent|sha256:" + "1" * 64
    retained = next(iter(original))
    first.seen.add(retained)
    second.learned[concurrent] = "bdd"
    third.learned[concurrent] = "stock"
    with ThreadPoolExecutor(max_workers=3) as pool:
        for saved in pool.map(EngineLock.save, (first, second, third)):
            assert saved is None
    assert rows(lock) == {
        entry.name: {retained: original[retained], concurrent: "bdd"},
        neighbor.name: {concurrent: "stock"},
    }


def test_display_names_keep_locked_routes(entry):
    check(entry, "--fast")
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()
    entry.write_text(
        MODEL.replace("step = Action(", 'step = Action(name="Increment counter", ')
        .replace("Within bounds", "Valid counter")
        .replace("Target reached", "At least three")
    )
    report = check(entry, "--locked")
    assert all(attempts == [("stock", "lock")] for attempts in routes(report).values())
    assert lock.read_bytes() == original


def test_locked_after_bootstrap_with_unbuildable_roots(tmp_path):
    # Reduced from the review's fuzz seed 2, whose canonical root lacks a
    # required value but whose other query provides its own valid root.
    entry = tmp_path / "spec.py"
    entry.write_text(
        """\
from analint import Entity, Invariant, Reachable, Spec

class Need(Entity):
    value: int

canonical = Reachable(Need.value == 1)
own = Reachable(Need.value == 1, given=[Need(value=1)])
safe = Invariant(Need.value >= 0)
spec = Spec(id="roots", name="Roots", queries=[canonical, own], invariants=[safe])
"""
    )
    boot = check(entry, "--fast", code=1)
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()
    locked = check(entry, "--locked", code=1)
    assert routes(boot)["canonical"] == routes(locked)["canonical"] == []
    assert routes(locked)["own"][0][1] == "lock"
    for group in ("queries", "invariants"):
        assert [r["status"] for r in locked[group]] == [r["status"] for r in boot[group]]
    assert lock.read_bytes() == original


def test_locked_after_bootstrap_with_incomplete_transition_relation(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        """\
from analint import Action, Add, AlwaysHolds, Entity, Event, Field, Spec

class Counter(Entity):
    value: int = Field(0, ge=0, le=9)

class Signal(Event):
    ready: bool = True

increment = Action(pre=[Signal.ready == True], effect=[Add(Counter.value, 1)])
safe = AlwaysHolds(Counter.value >= 0)
spec = Spec(id="counter", name="Counter", actions=[increment], queries=[safe])
"""
    )
    boot = check(entry, "--fast", code=4)
    lock = entry.with_name("analint.lock")
    original = lock.read_bytes()
    assert "portfolio" in rows(lock)[entry.name].values()
    locked = check(entry, "--locked", code=4)
    assert boot["queries"][0]["status"] == locked["queries"][0]["status"] == "INCONCLUSIVE"
    assert routes(boot) == routes(locked)
    assert lock.read_bytes() == original


def test_save_without_posix_locking(entry, monkeypatch, capsys):
    monkeypatch.setattr(engine_lock, "_lock_directory", None)
    lock = EngineLock(entry, locked=False, write=True, selected=False)
    key = "query:target|sha256:" + "1" * 64
    lock.learned[key] = "stock"
    lock.save()
    assert rows(lock.path)[entry.name] == {key: "stock"}
    assert capsys.readouterr().err == ""
