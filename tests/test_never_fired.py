"""Firing evidence belongs to the property and its roots, even on shared graphs."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.reporter.base import QueryResult
from analint.reporter.terminal import _print_query
from analint.validator.explorer import Exploration

MODEL = """
from analint import (Action, AlwaysHolds, Entity, Flow, Implies, Initial,
                     Invariant, Not, Set, Spec)

class Account(Entity):
    funded: bool = True
    sent: bool = False
    closed: bool = False
    error: bool = False

class Other(Entity):
    active: bool = False

send = Action(pre=[Account.funded, Not(Account.closed)],
              effect=[Set(Account.funded, False), Set(Account.sent, True)])
close = Action(pre=[Not(Account.funded)], effect=[Set(Account.closed, True)])
refund = Action(pre=[Account.error, Account.sent],
                effect=[Set(Account.funded, True), Set(Account.sent, False)])
unrelated = Action(pre=[Other.active], effect=[Set(Other.active, False)])
empty = Implies(Account.closed, Not(Account.funded))
closed_empty = Invariant(empty, label="A closed account is empty")
safe = AlwaysHolds(empty)
example = Flow(given=[Account(error=True)], steps=[send, refund])
spec = Spec(id="bank", name="Bank", actions=[send, close, refund, unrelated],
            initial=Initial(given=[Account(), Other()]), invariants=[closed_empty],
            queries=[safe], flows=[example])
"""


def check(path, *args, code=0):
    result = CliRunner().invoke(app, ["check", str(path), *args])
    assert result.exit_code == code, result.output
    return result.output


@pytest.mark.parametrize("flags", [[], ["--fast"]])
def test_pass_distinguishes_a_flow_from_actual_firings(tmp_path, flags):
    path = tmp_path / "spec.py"
    path.write_text(MODEL)
    report = json.loads(check(path, *flags, "-f", "json"))
    assert report["verdict"] == "PASS"
    for kind in ("queries", "invariants"):
        assert report[kind][0]["never_fired"] == {"canonical": ["refund"]}
    assert check(path, *flags).count("never fired (canonical): refund") == 2

    path = tmp_path / "changed.py"
    path.write_text(
        MODEL.replace("given=[Account(), Other()", "given=[Account(error=True), Other()")
    )
    report = json.loads(check(path, *flags, "-f", "json", code=1))
    for kind in ("queries", "invariants"):
        assert report[kind][0]["status"] == "FAIL"
        assert "never_fired" not in report[kind][0]


@pytest.mark.parametrize("flags", [[], ["--fast"]])
def test_query_firing_cannot_hide_a_canonical_miss(tmp_path, flags):
    path = tmp_path / "spec.py"
    # A refund is possible from these roots, but closing is now guarded.
    source = MODEL.replace(
        "pre=[Not(Account.funded)]", "pre=[Not(Account.funded), Not(Account.error)]"
    )
    source = source.replace(
        "AlwaysHolds(empty)", "AlwaysHolds(empty, given=[Account(error=True), Other()])"
    )
    path.write_text(source)
    report = json.loads(check(path, *flags, "-f", "json"))
    assert report["verdict"] == "PASS"
    assert report["invariants"][0]["never_fired"] == {
        "canonical": ["refund"],
        "query:safe": ["close"],
    }
    assert report["queries"][0]["never_fired"] == {"query:safe": ["close"]}

    path = tmp_path / "other.py"
    path.write_text(
        source.replace(
            "Account(error=True), Other()", "Account(closed=True, funded=False), Other()"
        )
    )
    report = json.loads(check(path, *flags, "-f", "json"))
    assert report["queries"][0]["never_fired"] == {"query:safe": ["refund", "send"]}
    assert report["invariants"][0]["never_fired"] == {
        "canonical": ["refund"],
        "query:safe": ["refund", "send"],
    }


def test_partial_graph_does_not_claim_absence():
    graph = Exploration()
    graph.action_code("unused")
    result = QueryResult("target", "Reachable")
    graph.capped = True
    graph.report_firings(result)
    assert not result.never_fired
    graph.capped = False
    graph.excluded["event"] = "needs payload"
    graph.report_firings(result)
    assert not result.never_fired


def test_terminal_bounds_large_lists(capsys):
    result = QueryResult("safe", "AlwaysHolds")
    result.never_fired = {"canonical": [f"action_{i}" for i in range(250)]}
    _print_query(result)
    out = capsys.readouterr().out
    assert "action_0" in out and "(+247)" in out and "action_3" not in out
