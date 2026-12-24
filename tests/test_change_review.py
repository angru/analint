"""Full change checks combine the current verdict with source-only review."""

import json
import signal
import subprocess

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.impact import impact
from analint.validator.engine import validate
from analint.validator.selection import SelectionError

MODEL = """
from analint import Action, Entity, Reachable, Scenario, Set, Spec

class Approval(Entity):
    eligible: bool = False
    approved: bool = False

approve = Action(id="approve", pre=[Approval.eligible], effect=[Set(Approval.approved, True)])
example = Scenario(action=approve, given=[Approval(eligible=True)], then=[Approval.approved == True])
goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])
spec = Spec(id="approval", name="Approval", actions=[approve], scenarios=[example], queries=[goal])
"""
NO_GUARD = MODEL.replace("pre=[Approval.eligible], ", "")


def baseline(tmp_path, source=MODEL):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-b", "main")
    path = tmp_path / "spec.py"
    path.write_text(source)
    git("add", "spec.py")
    git("commit", "-m", "baseline", "--no-gpg-sign")
    return path, git("rev-parse", "HEAD")


def check(path, *args, code=0):
    result = CliRunner().invoke(app, ["check", str(path), *args])
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


@pytest.mark.parametrize("compact", [(), ("--compact",)])
def test_removed_last_guard_keeps_review_open(tmp_path, compact):
    path, commit = baseline(tmp_path)
    path.write_text(NO_GUARD)
    args = ("-f", "json", *compact)
    plain = json.loads(check(path, *args))
    focused = json.loads(check(path, *args, "--base", "HEAD"))
    assert plain["verdict"] == focused["verdict"] == "PASS"
    assert "change_review" not in plain and "change_review" not in focused
    assert "CHANGE REVIEW" not in check(path, "--base", "HEAD")

    report = json.loads(check(path, *args, "--base", "HEAD", "--full", "--strict", code=4))
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
    assert report["scenarios"][0]["passed"]
    assert report["queries"][0]["status"] == "PASS"
    assert (
        report["never_fired_scope"]
        == focused["never_fired_scope"]
        == {"base": commit, "actions": ["approve"]}
    )
    review = report["change_review"]
    assert review["base"] == commit
    assert review["open_reasons"]["changed_action_rules"]
    (row,) = review["changed_action_rules"]
    assert (row["id"], row["component"], row["classification"]) == ("approve", "pre", "removed")
    assert row["before"]["expression"] == "Approval.eligible" and row["after"] is None
    # All static evidence has the same row shapes and contents as standalone impact.
    for key, value in impact("HEAD", path).items():
        assert review[key] == value
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "approve pre: removed" in terminal and "Approval.eligible" in terminal
    assert "INCONCLUSIVE" in terminal and "change_review in -f json" in terminal


def test_import_only_reversal_without_action_or_declaration_deltas(tmp_path):
    source = MODEL.replace("Reachable,", "Unreachable as Check,").replace(
        "goal = Reachable", "goal = Check"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("Unreachable as Check", "Reachable as Check"))
    check(path, "--base", "HEAD")
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["never_fired_scope"]["actions"] == []
    assert "never_fired_scope_note" in report
    review = report["change_review"]
    assert review["added"] == review["removed"] == review["changed"] == []
    (row,) = review["changed_checks"]
    assert (row["id"], row["component"], row["classification"]) == (
        "goal",
        "declaration",
        "reversed",
    )
    assert row["before"]["constructor"] == "Unreachable"
    assert row["after"]["constructor"] == "Reachable"
    assert review["open_reasons"]["changed_checks"]


def test_source_fallback_without_inventory_or_declaration_deltas(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(MODEL.replace("Action, Entity,", "Action, Entity, Field,"))
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert review["open_reasons"].keys() == {"source_edits"}
    assert review["source_edits"] == ["spec.py"]
    assert report["never_fired_scope"]["actions"] == []


def test_removed_check_and_membership_are_retained(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(
        MODEL.replace(
            "goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])\n", ""
        ).replace(", queries=[goal]", "")
    )
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert review["changed_checks"][0]["id"] == "goal"
    assert review["changed_checks"][0]["classification"] == "removed"
    assert review["membership_review"][0]["id"] == "goal"
    assert review["open_reasons"]["membership_review"]
    assert "goal declaration: removed" in " ".join(
        check(path, "--base", "HEAD", "--full", code=4).split()
    )


@pytest.mark.parametrize("source", [MODEL, NO_GUARD])
def test_field_edit_has_independent_review_evidence(tmp_path, source):
    path, _ = baseline(tmp_path)
    path.write_text(source.replace("eligible: bool = False", "eligible: bool = True"))
    check(path, "--base", "HEAD")
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert "spec.py:Approval" in review["changed"]
    assert bool(review["changed_action_rules"]) == (source == NO_GUARD)
    assert review["open_reasons"]["changed"]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "spec.py:Approval (no direct rule or check inventory row)" in terminal


@pytest.mark.parametrize("source", [MODEL, "# Comment\n\n" + MODEL.replace("pre=[", "pre = [")])
def test_identical_source_or_formatting_only_is_pass(tmp_path, source):
    path, _ = baseline(tmp_path)
    path.write_text(source)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json"))
    assert report["verdict"] == "PASS" and report["passed"] is True
    assert not report["change_review"]["open_reasons"]
    assert not report["change_review"]["source_edits"]
    assert "never_fired_scope_note" not in report
    assert validate(path, base="HEAD", full=True).is_successful


def test_base_is_not_executed_and_source_statements_are_reported(tmp_path):
    marker = tmp_path / "base-executed"
    path, _ = baseline(
        tmp_path,
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "raise RuntimeError('historical code')\n" + MODEL,
    )
    path.write_text(MODEL)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["change_review"]["statement_review"]
    assert not marker.exists()


@pytest.mark.parametrize("strict", [False, True])
def test_current_failures_take_precedence(tmp_path, strict):
    path, _ = baseline(tmp_path)
    if strict:
        path.write_text(NO_GUARD + "\norphan = Action()\n")
        flags = ("--strict",)
    else:
        path.write_text(NO_GUARD.replace("Approval.approved == True", "Approval.approved == False"))
        flags = ()
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *flags, code=1))
    assert report["verdict"] == "FAIL" and report["passed"] is False
    assert report["change_review"]["changed_action_rules"]
    assert "FAIL" in check(path, "--base", "HEAD", "--full", *flags, code=1)


@pytest.mark.parametrize(
    "flags",
    [
        (),
        ("--base", "HEAD", "--only", "goal"),
        ("--base", "HEAD", "--check", "goal"),
        ("--base", "HEAD", "--scenario", "example"),
        ("--base", "HEAD", "--tag", "example"),
        ("--base", "HEAD", "--what-if", "extra.py"),
        ("--base", "no-such-ref"),
    ],
)
def test_full_usage_errors(tmp_path, flags):
    path, _ = baseline(tmp_path)
    error = json.loads(check(path, "--full", *flags, "-f", "json", code=2))
    assert error["kind"] == "usage"
    assert "--full" in error["error"] or "--base" in error["error"]


def test_comparison_error_and_current_load_error(tmp_path):
    path, _ = baseline(tmp_path, "return\n" + MODEL)
    path.write_text(MODEL)
    error = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))
    assert error["kind"] == "usage" and "--base" in error["error"]
    broken = tmp_path / "broken.py"
    broken.write_text("invalid ?")
    report = json.loads(check(broken, "--base", "HEAD", "--full", "-f", "json", code=3))
    assert report["load_errors"]


def test_library_rejects_partial_selection(tmp_path):
    path, _ = baseline(tmp_path)
    with pytest.raises(SelectionError, match="--full"):
        validate(path, base="HEAD", full=True, checks=["goal"])


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_interrupted_check_retains_prepared_review(tmp_path, monkeypatch):
    from analint.validator import engine

    path, _ = baseline(tmp_path)
    path.write_text(NO_GUARD)

    def interrupt(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(engine, "run_scenario", interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    assert report["interruption"]["pending_checks"]
    assert report["change_review"]["changed_action_rules"][0]["classification"] == "removed"
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
