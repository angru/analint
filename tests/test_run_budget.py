"""CLI interruptions must preserve evidence without publishing partial route locks."""

import contextlib
import json
import signal
import subprocess
import sys
import time

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.reporter.base import ValidationResult
from analint.validator import explorer
from analint.validator.exploration_work import measure_stage
from analint.validator.run_budget import current_budget, run_bounded

pytestmark = pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")

MODEL = """
from analint import Action, AlwaysHolds, Entity, Set, Spec

class Wallet(Entity):
    balance: int = 0
    fee: float = 0.5

credit = Action(id='credit', effect=[Set(Wallet.balance, 1)])
spec = Spec(id="wallet", name="Wallet", actions=[credit], queries=[
    AlwaysHolds(Wallet.balance >= 0, id='nonnegative'),
    AlwaysHolds(Wallet.fee < 1.0, id='fraction'),
])
"""


def test_live_decline_before_stock_and_partial_report(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(MODEL)
    runner = """
import sys
from analint.cli import app
from analint.validator import explorer

def block(*args, **kwargs):
    sys.stdin.readline()
    raise AssertionError("stock must wait for the deadline")

explorer.run_query = block
app()
"""
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            runner,
            "check",
            str(entry),
            "--fast",
            "--deadline",
            "2",
            "-f",
            "json",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stderr is not None
        notice = proc.stderr.readline()
        assert proc.poll() is None
        assert "query:fraction" in notice and "bdd declined, using stock" in notice
        assert proc.wait(timeout=6) == 4
        assert proc.stdout is not None
        report = json.load(proc.stdout)
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["queries"][0]["id"] == "nonnegative"
    assert report["queries"][0]["status"] == "PASS"
    stop = report["interruption"]
    assert stop["pending_checks"] == ["query:fraction"]
    assert stop["attempts"][0]["engine"] == "bdd"
    assert stop["attempts"][0]["reason"]
    assert stop["backend"] == "stock"
    assert not (tmp_path / "analint.lock").exists()


def test_timeout_in_change_rule_leaves_previous_lock(tmp_path, monkeypatch):
    from analint.backends.fast.check import FastRun

    entry = tmp_path / "spec.py"
    entry.write_text(MODEL.replace("effect=[Set", "ensures=[Wallet.balance == 1], effect=[Set"))
    runner = CliRunner()
    args = ["check", str(entry), "--fast", "-f", "json"]
    assert runner.invoke(app, args).exit_code == 0
    lock = tmp_path / "analint.lock"
    original = lock.read_bytes()

    def interrupt(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(FastRun, "_ensure_shared", interrupt)
    result = runner.invoke(app, [*args, "--deadline", "10"])
    assert result.exit_code == 4, result.exception
    report = json.loads(result.stdout)
    assert report["summary"]["queries_passed"] == 2
    assert report["interruption"]["stage"] == "change_rule"
    assert report["interruption"]["pending_change_rules"] == [
        "action:credit (canonical roots, ensures #1)"
    ]
    assert lock.read_bytes() == original
    assert current_budget.get() is None


def test_stock_coverage_interruption_is_not_a_pass(tmp_path, monkeypatch):
    entry = tmp_path / "spec.py"
    entry.write_text(MODEL)
    monkeypatch.setattr(explorer.SliceAnalysis, "local_enabler_slice", lambda *args: time.sleep(2))
    result = CliRunner().invoke(
        app, ["check", str(entry), "--no-fast", "--coverage-seconds", "0.05", "-f", "json"]
    )
    assert result.exit_code == 4, result.exception
    stop = json.loads(result.stdout)["interruption"]
    assert stop["limit"] == "coverage"
    assert stop["pending_actions"] == ["action:credit"]
    assert stop["pending_checks"] == ["query:nonnegative", "query:fraction"]


def test_coverage_seconds_are_shared_across_calls_and_nested_fallback(monkeypatch):
    from analint.validator import run_budget

    clock = 0.0
    monkeypatch.setattr(run_budget, "monotonic", lambda: clock)

    def check():
        nonlocal clock
        with measure_stage("action_coverage", "bdd"), measure_stage("action_coverage", "stock"):
            clock += 3
        clock += 10  # non-coverage work
        with measure_stage("action_coverage", "stock"):
            assert signal.getitimer(signal.ITIMER_REAL)[0] == pytest.approx(2, abs=0.1)
        return ValidationResult("done", "Done")

    assert run_bounded(check, 30, 5).is_successful
    assert not signal.getitimer(signal.ITIMER_REAL)[0]


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-2"])
@pytest.mark.parametrize("args", [[], ["--base", "HEAD", "--full"]])
def test_invalid_deadline(value, args):
    cli = CliRunner().invoke(app, ["check", *args, "--deadline", value, "-f", "json"])
    assert cli.exit_code == 2
    assert json.loads(cli.stdout)["kind"] == "usage"


@pytest.mark.parametrize(
    ("args", "seconds"),
    [
        ([], None),
        (["--base", "HEAD"], None),
        (["--base", "HEAD", "--full"], 60),
        (["--base", "HEAD", "--full", "--deadline", "2"], 2),
        (["--base", "HEAD", "--full", "--deadline", "20"], 20),
        (["--base", "HEAD", "--full", "--coverage-seconds", "2"], 60),
    ],
)
def test_full_review_default_and_overrides(monkeypatch, args, seconds):
    if seconds is None:

        def validate(*_args, **_kwargs):
            assert current_budget.get() is None
            assert not signal.getitimer(signal.ITIMER_REAL)[0]
            return ValidationResult("done", "Done")

        monkeypatch.setattr("analint.cli.validate", validate)
        result = CliRunner().invoke(app, ["check", *args, "-f", "json"])
    else:
        # Full review starts the timed validation in a fresh process. Verify
        # the absolute deadline and coverage allowance at the process boundary.
        from pathlib import Path

        from analint import review_loader

        monkeypatch.setattr(review_loader, "monotonic", lambda: 100.0)
        monkeypatch.setattr(
            review_loader, "git", lambda *_args, **_kwargs: str(Path.cwd()).encode()
        )

        def run_worker(_directory, payload, _cwd, timeout):
            assert current_budget.get() is None
            assert payload["end"] == 100.0 + seconds
            assert timeout == pytest.approx(seconds + 0.3)
            assert payload["coverage"] == (2 if "--coverage-seconds" in args else None)
            return ValidationResult("done", "Done")

        monkeypatch.setattr(review_loader, "run_worker", run_worker)
        result = CliRunner().invoke(app, ["check", "examples/ecommerce", *args, "-f", "json"])
    assert result.exit_code == 0, result.exception
    assert current_budget.get() is None


def test_swallowed_alarm_cannot_turn_into_pass():
    def finalizer_like_check():
        with contextlib.suppress(BaseException):
            signal.raise_signal(signal.SIGALRM)
        return ValidationResult("done", "Done")

    partial = run_bounded(finalizer_like_check, 20, None)
    assert partial.verdict == "INCONCLUSIVE"
    assert not signal.getitimer(signal.ITIMER_REAL)[0]


def test_nested_coverage_is_counted_once_in_property_time():
    from analint.validator.exploration_work import measure_work

    with (
        measure_work(True, portfolio=True) as work,
        measure_stage("property_decision", "stock"),
        measure_stage("action_coverage", "bdd"),
        measure_stage("action_coverage", "stock"),
    ):
        pass
    assert work is not None
    inner, outer, decision = work.stages.values()
    assert decision["elapsed_ms"] >= decision["nested_coverage_ms"] > 0
    assert decision["nested_coverage_ms"] == outer["elapsed_ms"]
    assert outer["elapsed_ms"] >= inner["elapsed_ms"]


def test_deadline_preserves_existing_failure_and_read_only_replay(tmp_path, monkeypatch):
    from analint.backends.fast.check import FastRun

    entry = tmp_path / "spec.py"
    entry.write_text(MODEL.replace("Wallet.balance >= 0", "Wallet.balance < 0"))
    runner = CliRunner()
    args = ["check", str(entry), "-f", "json"]
    assert runner.invoke(app, [*args, "--fast"]).exit_code == 1
    lock = tmp_path / "analint.lock"
    original = lock.read_bytes()
    decide = FastRun.decide

    def interrupt(self, route, attempt, *, location):
        if location == "query:fraction":
            signal.raise_signal(signal.SIGALRM)
        return decide(self, route, attempt, location=location)

    monkeypatch.setattr(FastRun, "decide", interrupt)
    result = runner.invoke(app, [*args, "--locked", "--deadline", "10", "--compact"])
    assert result.exit_code == 1, result.exception
    report = json.loads(result.stdout)
    assert report["verdict"] == "FAIL"
    assert report["queries"][0]["status"] == "FAIL"
    assert report["interruption"]["pending_checks"] == ["query:fraction"]
    assert lock.read_bytes() == original
