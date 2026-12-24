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
    from analint.validator.action_execution import collect_firings

    graph = Exploration()
    graph.action_code("unused")
    graph.action_code("used")
    graph.fired.add("used")
    result = QueryResult("target", "Reachable")
    with collect_firings({"actions": ["unused", "used"]}):
        graph.capped = True
        graph.report_firings(result)
        assert not result.never_fired and not result.exact_firings
        graph.capped = False
        graph.excluded["event"] = "needs payload"
        graph.report_firings(result)
        assert not result.never_fired and not result.exact_firings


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


@pytest.mark.parametrize("engine", ["--fast", "--no-fast"])
def test_full_execution_inventory(tmp_path, engine):
    source = """
from analint import (Action, AlwaysHolds, Entity, Expect, Flow, Implies, Initial,
                     Invariant, Not, Param, Refused, Scenario, Set, Spec)

class Account(Entity):
    funded: bool = True
    sent: bool = False
    closed: bool = False
    error: bool = False

class Other(Entity):
    active: bool = False

send = Action(pre=[Account.funded, Not(Account.closed)],
              effect=[Set(Account.funded, False), Set(Account.sent, True)])
close = Action(pre=[Not(Account.funded), Not(Account.error)],
               effect=[Set(Account.closed, True)])
refund = Action(pre=[Account.error, Account.sent],
                effect=[Set(Account.funded, True), Set(Account.sent, False)])
unrelated = Action(effect=[Set(Other.active, True)])
record = Action(params=[Param("n", 1, 2)], pre=[Not(Other.active)],
                effect=[Set(Other.active, True)])
blocked = Action(pre=[Account.closed, Account.error], effect=[Set(Account.funded, False)])
empty = Implies(Account.closed, Not(Account.funded))
closed_empty = Invariant(empty)
safe = AlwaysHolds(empty, given=[Account(error=True), Other()])
example = Flow(given=[Account(error=True)], steps=[send, refund, Refused(refund)])
accepted = Scenario(action=record.bind(n=1), given=[Other()])
refused = Scenario(action=record.bind(n=2), given=[Other(active=True)], expected=Expect.FAIL)
blocked_example = Scenario(action=blocked, given=[Account()], expected=Expect.FAIL)
spec = Spec(id="bank", name="Bank", actions=[send, close, refund, unrelated, record, blocked],
            initial=Initial(given=[Account(), Other()]), invariants=[closed_empty],
            queries=[safe], flows=[example], scenarios=[accepted, refused, blocked_example])
"""
    path, _ = baseline(
        tmp_path,
        source.replace(
            "actions=[send, close, refund, unrelated, record, blocked]", "actions=[send]"
        ).replace("flows=[example], scenarios=[accepted, refused, blocked_example]", "flows=[]"),
    )
    path.write_text(source)
    args = (engine, "--base", "HEAD", "--full")
    report = json.loads(check(path, *args, "-f", "json", code=4))
    inventory = report["change_review"]["action_execution"]
    assert [row["action_id"] for row in inventory] == report["never_fired_scope"]["actions"]
    rows = {row["action_id"]: row for row in inventory}
    assert set(rows) == {"blocked", "close", "record(n=1)", "record(n=2)", "refund", "unrelated"}
    assert rows["unrelated"] == {
        "action_id": "unrelated",
        "accepted_scenarios": [],
        "refused_scenarios": [],
        "accepted_flows": [],
        "refused_flows": [],
        "property_firings": [],
        "property_misses": [],
        "property_evidence": "unavailable",
    }
    assert rows["record(n=1)"]["accepted_scenarios"] == ["accepted"]
    assert rows["record(n=1)"]["refused_scenarios"] == []
    assert rows["record(n=2)"]["accepted_scenarios"] == []
    assert rows["record(n=2)"]["refused_scenarios"] == ["refused"]
    refund = rows["refund"]
    assert refund["accepted_flows"] == refund["refused_flows"] == ["example"]
    assert refund["property_evidence"] == "exact"
    assert refund["property_firings"] == [
        {"kind": "invariant", "id": "closed_empty", "root_group": "query:safe"},
        {"kind": "query", "id": "safe", "root_group": "query:safe"},
    ]
    assert refund["property_misses"] == [
        {"kind": "invariant", "id": "closed_empty", "root_group": "canonical"},
    ]
    assert rows["blocked"]["refused_scenarios"] == ["blocked_example"]
    assert rows["blocked"]["property_misses"]
    assert not rows["blocked"]["property_firings"]
    assert rows["close"]["property_firings"] == [
        {"kind": "invariant", "id": "closed_empty", "root_group": "canonical"},
    ]
    assert rows["close"]["property_misses"] == [
        {"kind": "invariant", "id": "closed_empty", "root_group": "query:safe"},
        {"kind": "query", "id": "safe", "root_group": "query:safe"},
    ]
    assert not rows["close"]["accepted_flows"] and not rows["close"]["accepted_scenarios"]
    if engine == "--fast":
        assert report["invariants"][0]["backend"] == report["queries"][0]["backend"] == "bdd"
        assert report["invariants"][0]["slice"]["actions"] == 7
    compact = json.loads(check(path, *args, "-f", "json", "--compact", code=4))
    assert compact["change_review"]["action_execution"] == inventory
    terminal = " ".join(check(path, *args, code=4).split())
    assert "unrelated: no exact property evidence" in terminal
    assert "blocked: refusal-only examples; exact property miss" in terminal
    assert "record(n=2): refusal-only examples; no exact property evidence" in terminal


def assert_partition(plain, focused):
    for key in ("verdict", "passed", "summary", "structural", "exploration", "selection"):
        assert focused.get(key) == plain.get(key)
    for kind in ("queries", "invariants"):
        assert [row["id"] for row in focused[kind]] == [row["id"] for row in plain[kind]]
        for original, row in zip(plain[kind], focused[kind], strict=True):
            for key in (
                "status",
                "states_explored",
                "trace",
                "findings",
                "backend",
                "slice",
                "exploration_limited",
            ):
                assert row.get(key) == original.get(key)
            actual = original.get("never_fired", {})
            inside = row.get("never_fired", {})
            outside = row.get("never_fired_outside_scope", {})
            assert "never_fired_outside_scope" not in original
            assert actual.keys() == inside.keys() | outside.keys()
            selected = focused["never_fired_scope"]["actions"]
            for root, ids in actual.items():
                assert inside.get(root, []) == [name for name in ids if name in selected]
                assert outside.get(root, []) == [name for name in ids if name not in selected]
            for key in ("never_fired", "never_fired_outside_scope"):
                if key in row:
                    assert row[key] and all(row[key].values())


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
    assert_partition(json.loads(check(path, *args)), report)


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
    assert all("never_fired" not in x for x in clean["queries"] + clean["invariants"])
    assert "never_fired_scope_note" not in clean
    assert_partition(plain, clean)
    # Each CLI process loads a fresh entry.
    (tmp_path / "edit").mkdir()
    path, _ = baseline(tmp_path / "edit", source)
    path.write_text(source.replace("refund = Action(", 'refund = Action(name="Return", '))
    report = json.loads(check(path, *args))
    assert report["invariants"][0]["never_fired"] == {"canonical": ["refund"]}
    assert "never_fired" not in report["queries"][0]
    assert report["queries"][0]["never_fired_outside_scope"] == {"query:safe": ["close"]}
    assert report["invariants"][0]["never_fired_outside_scope"] == {"query:safe": ["close"]}
    assert_partition(json.loads(check(path, "-f", "json")), report)
    full = json.loads(check(path, *args, "--full", code=4))
    for kind in ("queries", "invariants"):
        for key in ("never_fired", "never_fired_outside_scope"):
            assert full[kind][0].get(key) == report[kind][0].get(key)
    assert "never fired (canonical): refund" in check(path, "--base", "main")
    assert "never fired (query:safe): close" in check(path)


ORDER_MODEL = """
from analint import (Action, AlwaysHolds, And, Entity, Implies, Invariant,
                     Not, Scenario, Set, Spec)

class Order(Entity):
    open: bool = False
    approved: bool = False
    paid: bool = False

start = Action(pre=[Not(Order.open)], effect=[Set(Order.open, True)])
approve = Action(pre=[Order.open], effect=[Set(Order.approved, True)])
pay = Action(pre=[Order.approved, Not(Order.paid)], effect=[Set(Order.paid, True)])
safe = AlwaysHolds(Implies(Order.paid, Order.approved))
invariant = Invariant(Implies(Order.paid, And(Order.approved, Order.open)))
start_example = Scenario(action=start, given=[Order()])
approve_example = Scenario(action=approve, given=[Order(open=True, approved=True, paid=True)])
pay_example = Scenario(action=pay, given=[Order(open=True, approved=True)])
spec = Spec(id="orders", name="Orders", actions=[start, approve, pay],
            queries=[safe], invariants=[invariant],
            scenarios=[start_example, approve_example, pay_example])
"""

LIMITED_ORDER = ORDER_MODEL.replace(
    "queries=[safe]", "explore_states=[Not(Order.approved)], queries=[safe]"
)
APPROVE = "approve = Action(pre=[Order.open], effect=[Set(Order.approved, True)])"


@pytest.mark.parametrize("engine", ["--no-fast", "--fast"])
@pytest.mark.parametrize("compact", [[], ["--compact"]])
def test_base_preserves_gaps_from_changed_state_limits(tmp_path, engine, compact):
    path, commit = baseline(tmp_path, ORDER_MODEL)
    path.write_text(LIMITED_ORDER)
    args = (engine, *compact, "-f", "json", "--strict")
    plain = json.loads(check(path, *args))
    lock = path.with_name("analint.lock")
    before = lock.read_bytes() if engine == "--fast" else None
    report = json.loads(check(path, *args, "--base", "HEAD"))
    assert report["verdict"] == "PASS"
    assert report["never_fired_scope"] == {"base": commit, "actions": []}
    assert "could not link edits to registered actions" in report["never_fired_scope_note"]
    for kind in ("queries", "invariants"):
        assert plain[kind][0]["never_fired"] == {"canonical": ["approve", "pay"]}
        assert report[kind][0]["never_fired_outside_scope"] == plain[kind][0]["never_fired"]
    assert_partition(plain, report)
    full = json.loads(check(path, *args, "--base", "HEAD", "--full", code=4))
    assert full["verdict"] == "INCONCLUSIVE" and full["passed"] is False
    assert full["never_fired_scope"] == report["never_fired_scope"]
    assert full["never_fired_scope_note"] == report["never_fired_scope_note"]
    review = full["change_review"]
    assert review["open_reasons"]["changed_checks"]
    assert any(row["component"] == "explore_states" for row in review["changed_checks"])
    for kind in ("queries", "invariants"):
        assert (
            full[kind][0]["never_fired_outside_scope"]
            == report[kind][0]["never_fired_outside_scope"]
        )
    if engine == "--fast":
        assert lock.read_bytes() == before
        locked_full = json.loads(
            check(
                path,
                "--locked",
                *compact,
                "-f",
                "json",
                "--strict",
                "--base",
                "HEAD",
                "--full",
                code=4,
            )
        )
        assert locked_full["change_review"] == review
        assert lock.read_bytes() == before
        args = ("--locked", *compact, "-f", "json", "--strict", "--only", "safe")
        assert_partition(
            json.loads(check(path, *args)), json.loads(check(path, *args, "--base", "HEAD"))
        )
        assert lock.read_bytes() == before
    else:
        assert not lock.exists()
    terminal = " ".join(check(path, engine, "--base", "HEAD", "--strict").split())
    assert "could not link edits to registered actions" in terminal
    assert "Never fired outside scope: approve, pay" in terminal
    assert "gaps can predate the change" in terminal


@pytest.mark.parametrize("engine", ["--no-fast", "--fast"])
@pytest.mark.parametrize("change", ["registration", "guard", "loop", "if", "factory"])
def test_base_preserves_downstream_and_dynamically_registered_gaps(tmp_path, engine, change):
    source = ORDER_MODEL
    selected = ["approve"] if change == "guard" else []
    if change == "registration":
        source = LIMITED_ORDER.replace("actions=[start, approve, pay]", "actions=[start, pay]")
        source = source.replace(
            "start_example, approve_example, pay_example", "start_example, pay_example"
        )
        edited = LIMITED_ORDER
    else:
        if change == "loop":
            source = source.replace(APPROVE, "for name in ['approve']:\n    " + APPROVE)
        elif change == "if":
            source = source.replace(APPROVE, "if True:\n    " + APPROVE)
        elif change == "factory":
            source = source.replace(
                APPROVE,
                "def make_approve():\n    return "
                + APPROVE.replace("approve = Action(", 'Action(id="approve", '),
            ).replace("actions=[start, approve, pay]", "actions=[start, make_approve(), pay]")
            source = source.replace(
                "approve_example = Scenario(action=approve, given=[Order(open=True, approved=True, paid=True)])\n",
                "",
            ).replace("start_example, approve_example, pay_example", "start_example, pay_example")
        edited = source.replace("pre=[Order.open]", "pre=[Order.open, Order.paid]")
    path, commit = baseline(tmp_path, source)
    path.write_text(edited)
    args = (engine, "-f", "json")
    plain = json.loads(check(path, *args))
    report = json.loads(check(path, *args, "--base", "HEAD"))
    assert report["verdict"] == "PASS"
    assert report["never_fired_scope"] == {"base": commit, "actions": selected}
    assert ("never_fired_scope_note" in report) == (not selected)
    for kind in ("queries", "invariants"):
        assert plain[kind][0]["never_fired"] == {"canonical": ["approve", "pay"]}
    assert_partition(plain, report)
    strict_code = 1 if change == "factory" else 0
    assert_partition(
        json.loads(check(path, *args, "--strict", code=strict_code)),
        json.loads(check(path, *args, "--strict", "--base", "HEAD", code=strict_code)),
    )
    terminal = " ".join(check(path, engine, "--base", "HEAD").split())
    if selected:
        assert "never fired (canonical): approve" in terminal
        assert "Never fired outside scope: pay" in terminal
    else:
        assert "could not link edits to registered actions" in terminal
        assert "Never fired outside scope: approve, pay" in terminal


@pytest.mark.parametrize("engine", ["--no-fast", "--fast"])
@pytest.mark.parametrize("compact", [(), ("--compact",)])
def test_full_review_focuses_new_action_registration(tmp_path, engine, compact):
    from analint.impact import impact

    source = LIMITED_ORDER.replace("actions=[start, approve, pay]", "actions=[start, pay]")
    source = source.replace(
        "start_example, approve_example, pay_example", "start_example, pay_example"
    )
    path, commit = baseline(tmp_path, source)
    path.write_text(LIMITED_ORDER)
    args = (engine, *compact, "-f", "json", "--strict")
    plain = json.loads(check(path, *args))
    focused = json.loads(check(path, *args, "--base", "HEAD"))
    assert focused["never_fired_scope"]["actions"] == []
    assert plain["verdict"] == focused["verdict"] == "PASS"
    report = json.loads(check(path, *args, "--base", "HEAD", "--full", code=4))
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
    assert report["never_fired_scope"] == {"base": commit, "actions": ["approve"]}
    assert "never_fired_scope_note" not in report
    review = report["change_review"]
    assert review["open_reasons"]["action_membership_review"]
    assert review["changed_action_rules"] == []
    assert review["action_membership_review"] == impact("HEAD", path)["action_membership_review"]
    (row,) = review["action_membership_review"]
    assert (row["key"], row["classification"]) == ("spec.py:approve", "added")
    assert row["before"] is None and row["after"]["expression"] == "approve"
    for kind in ("queries", "invariants"):
        assert report[kind][0]["status"] == "PASS"
        assert report[kind][0]["never_fired"] == {"canonical": ["approve"]}
        assert report[kind][0]["never_fired_outside_scope"] == {"canonical": ["pay"]}
    assert_partition(plain, {**report, "verdict": "PASS", "passed": True})
    terminal = " ".join(check(path, engine, "--base", "HEAD", "--full", code=4).split())
    assert "approve actions: added" in terminal
    assert "never fired (canonical): approve" in terminal
    assert "Never fired outside scope: pay" in terminal


@pytest.mark.parametrize("change", ["added", "removed", "statement"])
def test_base_discloses_unlinked_edits_even_without_gaps(tmp_path, change):
    source = ORDER_MODEL
    edited = source
    if change == "added":
        edited += "\nlocal_note = 1\n"
    elif change == "removed":
        source += "\nlocal_note = 1\n"
    else:
        source += "\nif True:\n    local_note = 1\n"
        edited += "\nif True:\n    local_note = 2\n"
    path, _ = baseline(tmp_path, source)
    path.write_text(edited)
    for compact in ([], ["--compact"]):
        args = ("--strict", "-f", "json", *compact)
        report = json.loads(check(path, *args, "--base", "HEAD"))
        assert report["never_fired_scope"]["actions"] == []
        assert "could not link edits to registered actions" in report["never_fired_scope_note"]
        assert_partition(json.loads(check(path, *args)), report)
        assert all(
            "never_fired_outside_scope" not in row
            for row in report["queries"] + report["invariants"]
        )
    terminal = " ".join(check(path, "--base", "HEAD", "--strict").split())
    assert "could not link edits to registered actions" in terminal
    assert "Never fired outside scope:" not in terminal


@pytest.mark.parametrize("comment_only", [False, True])
def test_base_clean_source_comparison_reports_neutral_distinct_count(tmp_path, comment_only):
    path, _ = baseline(tmp_path, LIMITED_ORDER)
    if comment_only:
        path.write_text(
            "# A comment shifts every line\n"
            + LIMITED_ORDER.replace("Order.open]", "Order.open  ]")
        )
    args = ("--strict", "-f", "json")
    report = json.loads(check(path, *args, "--base", "HEAD"))
    assert report["never_fired_scope"]["actions"] == []
    assert "never_fired_scope_note" not in report
    assert_partition(json.loads(check(path, *args)), report)
    terminal = " ".join(check(path, "--base", "HEAD", "--strict").split())
    assert terminal.count("Never fired outside scope: 2 distinct action IDs") == 1
    assert "never_fired_outside_scope in JSON" in terminal
    assert "could not link" not in terminal and "gaps can predate" not in terminal


def test_base_preserves_suppression_on_reduced_and_capped_graphs(tmp_path):
    source = ORDER_MODEL.replace("And(Order.approved, Order.open)", "Order.approved")
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace("queries=[safe]", "explore_states=[Not(Order.approved)], queries=[safe]")
    )
    args = ("--no-fast", "-f", "json")
    plain = json.loads(check(path, *args))
    report = json.loads(check(path, *args, "--base", "HEAD"))
    assert report["invariants"][0]["model"]["relation"] == "over-approx"
    assert "never_fired_outside_scope" not in report["invariants"][0]
    assert_partition(plain, report)
    for strict, code in (([], 4), (["--strict"], 1)):
        capped = (*args, "--max-states", "1", *strict)
        plain = json.loads(check(path, *capped, code=code))
        report = json.loads(check(path, *capped, "--base", "HEAD", code=code))
        assert_partition(plain, report)
        assert all(
            "never_fired" not in row and "never_fired_outside_scope" not in row
            for row in report["queries"] + report["invariants"]
        )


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
    assert report["queries"][0]["never_fired_outside_scope"] == {"canonical": ["refund"]}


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
    assert_partition(json.loads(check(path, "-f", "json", code=1)), report)
    path = tmp_path / "broken.py"
    path.write_text("invalid ?")
    broken = json.loads(check(path, "--base", "no-such-ref", "-f", "json", code=3))
    assert broken["load_errors"]


def test_base_names_short_lists_across_roots_in_partial_reports(capsys):
    from analint.reporter.base import InvariantResult
    from analint.reporter.json_reporter import result_to_dict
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
    invariant = InvariantResult("invariant", "A test invariant", never_fired=item.never_fired)
    timer.result.invariant_results.append(invariant)
    timer.invariants_pending = False
    timer.result.filter_firing_notes()
    result = timer.partial()
    assert item.never_fired == {"canonical": ["refund"], "query:safe": ["close"]}
    assert item.never_fired_outside_scope == {"canonical": ["other"], "third": ["other"]}
    for compact in (False, True):
        report = result_to_dict(result, compact=compact)
        for kind in ("queries", "invariants"):
            assert report[kind][0]["never_fired"] == item.never_fired
            assert report[kind][0]["never_fired_outside_scope"] == item.never_fired_outside_scope
    # A subsequent partition may put a formerly outside ID inside the scope.
    result.never_fired_scope["actions"] = ["other"]
    result.filter_firing_notes()
    assert item.never_fired == {"canonical": ["other"], "third": ["other"]}
    assert item.never_fired_outside_scope == {"canonical": ["refund"], "query:safe": ["close"]}
    result.never_fired_scope["actions"] = ["close", "refund"]
    result.filter_firing_notes()
    report_terminal(result)
    assert "close, refund" in " ".join(capsys.readouterr().out.split())


def test_base_summarizes_repeated_long_lists_once(capsys):
    from analint.reporter.base import ValidationResult
    from analint.reporter.terminal import report_terminal

    names = ["return_one", "return_two", "return_three", "return_four"]
    outside = ["outside_one", "outside_two", "outside_three", "outside_four"]
    result = ValidationResult("bank", "Bank")
    result.never_fired_scope = {"base": "b" * 40, "actions": [*names, "fired_ok"]}
    for key in ("first", "second"):
        item = QueryResult(key, "AlwaysHolds")
        item.never_fired = {"canonical": names + outside, "query:safe": outside}
        result.query_results.append(item)
    result.filter_firing_notes()
    report_terminal(result)
    text = " ".join(capsys.readouterr().out.split())
    assert all(text.count(name) == 1 for name in names)
    assert "fired_ok" not in text
    assert text.count("4 (IDs in JSON)") == 2
    assert all(name not in text for name in outside)
    assert text.count("Never fired outside scope: 4 distinct action IDs") == 1
    assert text.count("never_fired_outside_scope in JSON") == 1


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
