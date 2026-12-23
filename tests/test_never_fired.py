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
    assert "250 (IDs in JSON)" in out and "action_0" not in out


def baseline(tmp_path, source=MODEL):
    import subprocess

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


@pytest.mark.parametrize("flags", [("--no-fast",), ("--fast", "--compact")])
def test_base_filters_only_notes_and_keeps_real_ids(tmp_path, flags):
    path, commit = baseline(tmp_path)
    source = MODEL.replace("refund = Action(", 'refund = Action(id="reverse", ')
    # The new action is dead in the same graph as the changed one.
    source = source.replace(
        "example = Flow",
        """extra = Action(pre=[Account.error], effect=[Set(Account.funded, False)])
example = Flow""",
    ).replace("refund, unrelated]", "refund, unrelated, extra]")
    path.write_text(source)
    args = (*flags, "-f", "json", "--only", "safe")
    report = json.loads(check(path, *args, "--base", "main"))
    assert report["never_fired_scope"] == {"base": commit, "actions": ["extra", "reverse"]}
    assert report["queries"][0]["never_fired"] == {"canonical": ["extra", "reverse"]}
    assert report["verdict"] == "PASS"
    assert "never fired (canonical): extra, reverse" in check(path, "--base", "HEAD")
    assert report["selection"] == json.loads(check(path, *args))["selection"]


def test_base_preserves_root_sets_and_filters_unrelated_actions(tmp_path):
    source = MODEL.replace(
        "pre=[Not(Account.funded)]", "pre=[Not(Account.funded), Not(Account.error)]"
    ).replace("AlwaysHolds(empty)", "AlwaysHolds(empty, given=[Account(error=True), Other()])")
    path, _ = baseline(tmp_path, source)
    plain = json.loads(check(path, "-f", "json"))
    assert "never_fired_scope" not in plain
    assert plain["invariants"][0]["never_fired"] == {
        "canonical": ["refund"],
        "query:safe": ["close"],
    }
    args = ("--base", "HEAD", "-f", "json")
    clean = json.loads(check(path, *args))
    assert clean["never_fired_scope"]["actions"] == []
    assert "warning" not in clean["never_fired_scope"]
    assert "without --base" not in check(path, "--base", "HEAD")
    assert all("never_fired" not in x for x in clean["queries"] + clean["invariants"])
    # Each CLI process loads a fresh entry.
    (tmp_path / "edit").mkdir()
    path, _ = baseline(tmp_path / "edit", source)
    path.write_text(source.replace("refund = Action(", 'refund = Action(name="Return", '))
    report = json.loads(check(path, *args))
    assert report["invariants"][0]["never_fired"] == {"canonical": ["refund"]}
    assert "never_fired" not in report["queries"][0]
    assert "never fired (canonical): refund" in check(path, "--base", "main")
    assert "never fired (query:safe): close" in check(path)


def test_base_follows_shared_rules_and_parameter_bindings(tmp_path):
    source = "from analint import Param\n" + MODEL.replace(
        "unrelated = Action",
        """block = Account.error
shared = block
n = Param("n", 1, 2)
family = Action(params=[n], pre=[shared], effect=[Set(Account.funded, False)])
unrelated = Action""",
    ).replace("refund, unrelated]", "refund, unrelated, family]")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("block = Account.error", "block = Account.error == True"))
    report = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    names = report["never_fired_scope"]["actions"]
    assert len(names) == 2 and all(name.startswith("family(") for name in names)
    assert report["queries"][0]["never_fired"] == {"canonical": names}
    assert report["invariants"][0]["never_fired"] == {"canonical": names}


def test_base_errors_and_verdict(tmp_path):
    path, _ = baseline(tmp_path)
    error = json.loads(check(path, "--base", "no-such-ref", "--fast", "-f", "json", code=2))
    assert error["kind"] == "usage" and "--base" in error["error"]
    assert not (tmp_path / "analint.lock").exists()


def test_base_does_not_hide_failures(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(
        MODEL.replace("given=[Account(), Other()", "given=[Account(error=True), Other()")
    )
    report = json.loads(check(path, "--base", "HEAD", "-f", "json", code=1))
    assert report["verdict"] == "FAIL"
    path = tmp_path / "broken.py"
    path.write_text("invalid ?")
    broken = json.loads(check(path, "--base", "no-such-ref", "-f", "json", code=3))
    assert broken["load_errors"]


def test_base_names_short_lists_across_roots_in_partial_reports(capsys):
    from analint.reporter.terminal import report_terminal
    from analint.validator.run_budget import RunBudget

    timer = RunBudget(10, None)
    timer.result.never_fired_scope = {"base": "a" * 40, "actions": ["close", "refund"]}
    item = QueryResult("safe", "AlwaysHolds")
    item.never_fired = {
        "canonical": ["refund", "other"],
        "query:safe": ["close"],
        "third": ["other"],
    }
    timer.result.query_results.append(item)
    result = timer.partial()
    assert item.never_fired == {"canonical": ["refund"], "query:safe": ["close"]}
    report_terminal(result)
    assert "close, refund" in " ".join(capsys.readouterr().out.split())


def test_base_summarizes_repeated_long_lists_once(capsys):
    from analint.reporter.base import ValidationResult
    from analint.reporter.terminal import report_terminal

    names = ["return_one", "return_two", "return_three", "return_four"]
    result = ValidationResult("bank", "Bank")
    result.never_fired_scope = {"base": "b" * 40, "actions": [*names, "fired_ok"]}
    for key in ("first", "second"):
        item = QueryResult(key, "AlwaysHolds")
        item.never_fired = {"canonical": names}
        result.query_results.append(item)
    report_terminal(result)
    text = capsys.readouterr().out
    assert all(text.count(name) == 1 for name in names)
    assert "fired_ok" not in text
    assert text.count("4 (IDs in JSON)") == 2


@pytest.fixture(params=[True, False], ids=["direct-binding", "expanded-family"])
def changed_guard(tmp_path, request):
    # A separate action can share the family name. Only the concrete IDs must be unique.
    bind = ".bind(n=1)"
    bound = request.param
    source = f"""
from analint import Action, AlwaysHolds, Entity, Initial, Not, Param, Scenario, Set, Spec
class Gate(Entity):
    locked: bool = True
    open: bool = False
guard = Gate.locked == False
n = Param("n", 1, 2)
fire = Action(id="fire", params=[n], pre=[guard], effect=[Set(Gate.open, True)]){bind if bound else ""}
other = Action(id="fire", pre=[Not(Gate.locked)], effect=[Set(Gate.open, True)])
example = Scenario(given=[Gate(locked=False)], action=fire{"" if bound else bind})
extra = Scenario(given=[Gate(locked=False)], action=other)
q = AlwaysHolds(Not(Gate.open))
spec = Spec(id="s", name="S", initial=Initial(), actions=[fire, other],
            scenarios=[example, extra], queries=[q])
"""
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("Gate.locked == False", "Gate.locked != True"))
    return path, ["fire(n=1)"] if bound else ["fire(n=1)", "fire(n=2)"]


@pytest.mark.parametrize("engine", ["--fast", "--no-fast"])
def test_base_resolves_registered_bindings_without_id_collisions(changed_guard, engine):
    path, expected = changed_guard
    report = json.loads(check(path, engine, "--strict", "--base", "HEAD", "-f", "json"))
    assert report["never_fired_scope"]["actions"] == expected
    assert report["queries"][0]["never_fired"] == {"canonical": expected}


def test_mutate_uses_the_same_concrete_actions_and_replays_direct_binding(changed_guard):
    path, expected = changed_guard
    result = CliRunner().invoke(app, ["mutate", "-p", str(path), "--base", "HEAD", "-f", "json"])
    assert result.exit_code == 0, result.exception
    report = json.loads(result.output)
    assert report["actions"] == expected
    assert {row["source"]["id"] for row in report["review"]} == {"spec.py:fire"}
    if len(expected) == 1:
        witness = next(row["flow"]["python"] for row in report["review"] if "flow" in row)
        probe = path.with_name("probe.py")
        probe.write_text(witness)
        check(path, "--what-if", str(probe), "--only", "probe")


@pytest.mark.parametrize("changed", ["first", "second"])
def test_disjoint_families_with_one_name_preserve_selection_and_witness(tmp_path, changed):
    source = """
from analint import Action, AlwaysHolds, Entity, Initial, Not, Param, Scenario, Set, Spec
class Gate(Entity):
    locked: bool = True
    open: bool = False
first_guard = Not(Gate.locked)
second_guard = Not(Gate.locked)
first = Action(id="fire", params=[Param("n", 1, 2)], pre=[first_guard], effect=[Set(Gate.open, True)])
second = Action(id="fire", params=[Param("n", 3, 4)], pre=[second_guard], effect=[Set(Gate.open, True)])
a = Scenario(given=[Gate(locked=False)], action=first.bind(n=1))
b = Scenario(given=[Gate(locked=False)], action=second.bind(n=3))
q = AlwaysHolds(Not(Gate.open))
spec = Spec(id="s", name="S", initial=Initial(), actions=[first, second],
            scenarios=[a, b], queries=[q])
"""
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace(
            f"{changed}_guard = Not(Gate.locked)", f"{changed}_guard = Gate.locked != True"
        )
    )
    expected = [f"fire(n={n})" for n in ((1, 2) if changed == "first" else (3, 4))]
    report = json.loads(check(path, "--strict", "--base", "HEAD", "-f", "json"))
    assert report["never_fired_scope"]["actions"] == expected
    assert report["queries"][0]["never_fired"] == {"canonical": expected}
    result = CliRunner().invoke(
        app, ["mutate", "-p", str(path), "--base", "HEAD", "--full", "-f", "json"]
    )
    assert result.exit_code == 0, result.exception
    report = json.loads(result.output)
    assert report["actions"] == expected
    assert {row["source"]["id"] for row in report["review"]} == {f"spec.py:{changed}"}
    witness = next(row["flow"]["python"] for row in report["review"] if "flow" in row)
    assert f"{changed}.bind(" in witness
    probe = path.with_name("probe.py")
    probe.write_text(witness)
    check(path, "--what-if", str(probe), "--only", "probe")


ORDER = """
from analint import Action, AlwaysHolds, Entity, Implies, Not, Set, Spec
class Order(Entity):
    open: bool = False
    approved: bool = False
    paid: bool = False

start = Action(pre=[Not(Order.open)], effect=[Set(Order.open, True)])
approve = Action(pre=[Order.open], effect=[Set(Order.approved, True)])
pay = Action(pre=[Order.approved, Not(Order.paid)], effect=[Set(Order.paid, True)])
safe = AlwaysHolds(Implies(Order.paid, Order.approved))
spec = Spec(id="s", name="S", actions=[start, approve, pay], queries=[safe])
"""


@pytest.mark.parametrize("kind", ["limit", "loop", "branch", "factory", "mixed"])
def test_base_warns_about_unattributed_changes_without_changing_checks(tmp_path, kind):
    old = ORDER
    if kind in ("loop", "mixed"):
        old = old.replace("approve = Action", "for i in [1]:\n    approve = Action")
    elif kind == "branch":
        old = old.replace("approve = Action", "if True:\n    approve = Action")
    elif kind == "factory":
        old = (
            old.replace("approve = Action", "def make():\n    return Action")
            .replace("start, approve, pay", "start, make(), pay")
            .replace("return Action(", 'return Action(id="approve", ')
        )
    path, _ = baseline(tmp_path, old)
    new = old.replace("pre=[Order.open]", "pre=[Order.open, Order.paid]")
    if kind == "limit":
        new = old.replace("queries=[safe]", "queries=[safe], explore_states=[Not(Order.approved)]")
    if kind == "mixed":
        new = new.replace("pay = Action(", 'pay = Action(name="Pay", ')
    path.write_text(new)
    args = ("--only", "safe", "-f", "json")
    plain = json.loads(check(path, *args, "--fast"))
    lock = (tmp_path / "analint.lock").read_bytes()
    focused = json.loads(check(path, *args, "--base", "HEAD", "--locked"))
    assert focused["verdict"] == plain["verdict"] == "PASS"
    assert focused["selection"] == plain["selection"]
    assert plain["queries"][0]["never_fired"] == {"canonical": ["approve", "pay"]}
    assert focused["summary"] == plain["summary"]
    assert (tmp_path / "analint.lock").read_bytes() == lock
    assert "without --base" in focused["never_fired_scope"]["warning"]
    assert "without --base" in " ".join(check(path, "--base", "HEAD").split())


def test_base_direct_registration_of_existing_action(tmp_path):
    source = MODEL.replace("close, refund, unrelated", "close, unrelated").replace(
        "flows=[example]", "flows=[]"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("close, unrelated", "close, refund, unrelated"))
    report = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert report["never_fired_scope"]["actions"] == ["refund"]
    assert report["queries"][0]["never_fired"] == {"canonical": ["refund"]}


def test_base_is_not_a_downstream_reachability_diff(tmp_path):
    path, _ = baseline(tmp_path, ORDER)
    path.write_text(ORDER.replace("pre=[Order.open]", "pre=[Order.open, Order.paid]"))
    plain = json.loads(check(path, "-f", "json"))
    focused = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert plain["queries"][0]["never_fired"] == {"canonical": ["approve", "pay"]}
    assert focused["queries"][0]["never_fired"] == {"canonical": ["approve"]}
    assert "warning" not in focused["never_fired_scope"]
