"""Reference reports must include initialization, expressions and implicit guards."""

import json
from enum import Enum
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from analint import (
    Action,
    Add,
    Assert,
    BoolValue,
    Bound,
    Count,
    Create,
    DeadActions,
    Delete,
    Emitted,
    Enabled,
    Entity,
    Event,
    Expect,
    Field,
    Flow,
    ForAll,
    Invariant,
    Key,
    Lifecycle,
    Max,
    Min,
    NoDeadEnd,
    Not,
    Old,
    Param,
    Present,
    Reachable,
    Refused,
    Scenario,
    Scope,
    Set,
    Spec,
    Subtract,
    Sum,
)
from analint import query as q
from analint.cli import app
from analint.mcp_server import refs_target, show_spec
from analint.validator.engine import build_spec, validate


@pytest.fixture
def issue4(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        dedent("""\
        from analint import Absent, Action, Create, Entity, Field, Not, Present, Scenario, Scope, Set, Spec

        class Record(Entity):
            flag: bool = Field(default=False)

        records = Scope(Record, keys=["record"], id="records")
        record = records["record"]
        create_record = Action(pre=[Not(Present(record))], effect=[Create(record, flag=True)])
        set_flag = Action(pre=[Present(record), record.flag == False], effect=[Set(record.flag, True)])
        create_initializes_flag = Scenario(
            action=create_record, given=[Absent(record)],
            then=[Present(record), record.flag == True],
        )
        set_updates_flag = Scenario(
            action=set_flag, given=[record(flag=False)], then=[record.flag == True],
        )
        probe = Spec(
            id="refs_create_probe", name="Create field initialization probe",
            actions=[create_record, set_flag],
            scenarios=[create_initializes_flag, set_updates_flag],
        )
        """)
    )
    return path


def test_issue4_reports_both_writers_and_their_scenarios(issue4):
    result = validate(issue4)
    assert result.effective_verdict() == "PASS"
    assert len(result.scenario_results) == 2
    payload = refs_target("Record.flag", str(issue4))
    assert {w["action"] for w in payload["written_by"]} == {"create_record", "set_flag"}
    assert payload["written_by"][0] == {
        "action": "create_record",
        "effect": "Create(Record['record'], flag=True)",
        "initialization": "explicit",
    }
    assert payload["related_scenarios"] == ["create_initializes_flag", "set_updates_flag"]
    assert payload["scenario_assertions"] == payload["related_scenarios"]
    assert refs_target("create_record", str(issue4))["writes"] == [
        "Create(Record['record'], flag=True)"
    ]
    entity = show_spec(str(issue4), "entity", "Record")
    assert entity["written_by"] == ["create_record", "set_flag"]


@pytest.mark.parametrize("target", ["Record.flag", "Record", "create_record", "set_flag"])
def test_issue4_query_cli_and_mcp_agree(issue4, target):
    spec, _, errors = build_spec(issue4)
    assert spec is not None, errors
    expected = q.refs(spec, target)
    cli = CliRunner().invoke(app, ["refs", target, "-p", str(issue4)])
    assert cli.exit_code == 0, cli.output
    assert json.loads(cli.output) == expected == refs_target(target, str(issue4))
    assert expected["schema"] == "analint.refs/v1"


@pytest.fixture
def impact():
    class Status(Enum):
        ACTIVE = "active"
        CLOSED = "closed"

    class Source(Entity):
        value: int = Field(default=1, ge=0, le=3)

    class Item(Entity):
        value: int = Field(default=0, ge=0, le=3)
        owner: str = "none"
        status: Status = Lifecycle(
            initial=Status.ACTIVE,
            transitions={Status.ACTIVE: [Status.CLOSED]},
            terminal=[Status.CLOSED],
        )

    class Notice(Event):
        value: int

    class IdentityNotice(Event):
        owner: str

    slots = Scope(Item, keys=["a", "b"], initially_present=False, id="slots")
    a, b = slots["a"], slots["b"]
    item = Bound("item", slots)
    target = Param("target", slots)
    create = Action(id="create", params=[target], effect=[Create(target, value=Source.value + 1)])
    defaults = Action(id="defaults", effect=[Create(a)])
    copy = Action(id="copy", effect=[Set(a.value, (Source.value + 1) * 2)])
    add = Action(id="add", effect=[Add(a.value, Source.value)])
    subtract = Action(id="subtract", effect=[Subtract(b.value, Source.value)])
    delete = Action(id="delete", effect=[Delete(a)])
    absent = Action(id="absent", pre=[Not(Present(a))])
    keys = Action(id="keys", emits=[IdentityNotice(owner=Key(a))])
    quantified = Action(id="quantified", pre=[ForAll(item, Key(item) == "a")])
    emit = Action(id="emit", emits=[Notice(value=Source.value + 1)])
    aggregate = Action(
        id="aggregate",
        emits=[Notice(value=Sum(item, item.value) + Count(item, item.value > Source.value))],
    )
    extrema = Action(
        id="extrema", emits=[Notice(value=Min(item, item.value) + Max(item, item.value))]
    )
    membership = Invariant(Count(item, Key(item) == "a") <= 1, id="membership")
    spec = Spec(
        id="impact",
        name="Impact inventory",
        actions=[
            create,
            defaults,
            copy,
            add,
            subtract,
            delete,
            absent,
            keys,
            quantified,
            emit,
            aggregate,
            extrema,
        ],
        invariants=[membership],
    )
    return spec


def test_create_initializes_defaults_and_expanded_targets(impact):
    payload = q.refs(impact, "Item.value")
    creates = [w for w in payload["written_by"] if w["effect"].startswith("Create(")]
    assert len(creates) == 3
    assert {w["initialization"] for w in creates} == {"default", "explicit"}
    assert {w["effect"] for w in creates} == {
        "Create(Item['a'], value=(Source.value + 1))",
        "Create(Item['b'], value=(Source.value + 1))",
        "Create(Item['a'])",
    }
    owner = q.refs(impact, "Item.owner")
    assert len(owner["written_by"]) == 3
    assert all(w["initialization"] == "default" for w in owner["written_by"])
    assert "delete" not in {w["action"] for w in payload["written_by"]}


def test_rhs_and_event_expression_readers_are_included(impact):
    payload = q.refs(impact, "Source.value")
    create_ids = {a.id for a in impact.actions if a.id.startswith("create(")}
    assert len(create_ids) == 2
    assert set(payload["read_by"]) == create_ids | {"copy", "add", "subtract", "emit", "aggregate"}
    assert payload["event_bindings"] == [
        {"action": "emit", "event": "Notice", "payload_field": "value"},
        {"action": "aggregate", "event": "Notice", "payload_field": "value"},
    ]
    assert q.refs(impact, "copy")["reads"] == ["Item['a'].status", "Source.value"]
    assert q.refs(impact, "emit")["emits"] == ["Notice(value=(Source.value + 1))"]
    assert q.describe(impact, "entity", "Source")["read_by"] == payload["read_by"]


@pytest.mark.parametrize("action,slot", [("add", "a"), ("subtract", "b")])
def test_numeric_updates_read_the_old_target(impact, action, slot):
    payload = q.refs(impact, action)
    assert payload["reads"] == [f"Item['{slot}'].status", f"Item['{slot}'].value", "Source.value"]
    assert payload["presence_reads"] == [f"Item['{slot}']"]
    assert payload["presence_writes"] == []


@pytest.mark.parametrize("action", ["aggregate", "extrema"])
def test_aggregate_payloads_read_fields_and_domain_presence(impact, action):
    payload = q.refs(impact, action)
    assert {"Item['a'].value", "Item['b'].value"} <= set(payload["reads"])
    assert payload["presence_reads"] == ["Item['a']", "Item['b']"]
    bindings = q.refs(impact, "Item.value")["event_bindings"]
    assert {b["action"] for b in bindings} == {"aggregate", "extrema"}


def test_presence_and_terminal_guards_are_separate_from_field_writes(impact):
    delete = q.refs(impact, "delete")
    assert delete["reads"] == ["Item['a'].status"]
    assert delete["writes"] == ["Delete(Item['a'])"]
    assert delete["presence_reads"] == ["Item['a']"]
    assert delete["presence_writes"] == [{"instance": "Item['a']", "present": False}]
    defaults = q.refs(impact, "defaults")
    assert defaults["reads"] == []  # Create has no terminal-state lock.
    assert defaults["presence_reads"] == ["Item['a']"]
    assert defaults["presence_writes"] == [{"instance": "Item['a']", "present": True}]
    assert q.refs(impact, "absent")["reads"] == []
    assert q.refs(impact, "absent")["presence_reads"] == ["Item['a']"]
    assert q.refs(impact, "Item.status")["read_roles"]["delete"] == ["implicit_guard"]
    entity = q.refs(impact, "Item")
    assert "delete" in entity["written_by"]
    assert "absent" in entity["read_by"]
    assert "absent" in entity["presence_read_by"]
    assert "delete" in entity["presence_written_by"]
    assert "membership" in entity["invariants"]
    assert q.describe(impact, "invariant", "membership")["entities"] == ["Item"]


def test_key_values_have_no_reads_but_quantifiers_read_membership(impact):
    keys = q.refs(impact, "keys")
    assert keys["reads"] == keys["presence_reads"] == []
    quantified = q.refs(impact, "quantified")
    assert quantified["reads"] == []
    assert quantified["presence_reads"] == ["Item['a']", "Item['b']"]
    assert "keys" not in q.refs(impact, "Item")["read_by"]


def test_payload_only_reader_includes_its_scenario():
    class Source(Entity):
        value: int = 1

    class Notice(Event):
        value: int

    emit = Action(id="emit", emits=[Notice(value=Source.value + Source.value)])
    scenario = Scenario(id="payload", action=emit, given=[Source()])
    spec = Spec(id="s", name="S", actions=[emit], scenarios=[scenario])
    payload = q.refs(spec, "Source.value")
    assert payload["read_by"] == ["emit"]
    assert payload["related_scenarios"] == ["payload"]
    assert payload["scenario_assertions"] == []
    assert payload["read_roles"] == {"emit": ["emits"]}
    assert payload["event_bindings"] == [
        {"action": "emit", "event": "Notice", "payload_field": "value"}
    ]


def test_nonterminal_lifecycle_assignment_reads_the_old_state():
    class Status(Enum):
        START = "start"
        END = "end"

    class Job(Entity):
        status: Status = Lifecycle(initial=Status.START, transitions={Status.START: [Status.END]})

    finish = Action(id="finish", effect=[Set(Job.status, Status.END)])
    spec = Spec(id="s", name="S", actions=[finish])
    assert q.refs(spec, "finish")["reads"] == ["Job.status"]
    assert q.refs(spec, "Job.status")["read_by"] == ["finish"]


@pytest.fixture(params=["effect", "operand", "predicate"])
def unsupported_dependency(tmp_path, request):
    entry = tmp_path / "spec.py"
    declaration = {
        "effect": "weird = Action(effect=[Foreign(Counter.n)])",
        "operand": "weird = Action(pre=[IsNotNull(Plain(Counter.n))])",
        "predicate": "weird = Invariant(Unknown(Counter.n))",
    }[request.param]
    membership = "invariants=[weird]" if request.param == "predicate" else "actions=[weird]"
    entry.write_text(
        dedent(f"""\
        from dataclasses import dataclass
        from analint import Action, Entity, Invariant, IsNotNull, Spec
        from analint.models.effect import Effect
        from analint.models.predicate import Predicate
        class Counter(Entity):
            n: int = 0
        @dataclass
        class Foreign(Effect):
            child: object
        @dataclass
        class Plain:
            child: object
        @dataclass
        class Unknown(Predicate):
            child: object
        {declaration}
        spec = Spec(id='invalid', name='Invalid', entities=[Counter], {membership})
        """)
    )
    return entry, request.param


def test_unsupported_refs_is_a_shared_error_without_traceback(unsupported_dependency):
    entry, kind = unsupported_dependency
    spec, _, errors = build_spec(entry)
    assert spec is not None, errors
    targets = ["Counter.n", "Counter"] + ([] if kind == "predicate" else ["weird"])
    for target in targets:
        expected = q.refs(spec, target)
        assert expected["schema"] == "analint.refs/v1"
        assert "unsupported" in expected["error"]
        assert "analint check" in expected["error"]
        result = CliRunner().invoke(app, ["refs", target, "-p", str(entry)])
        assert result.exit_code == 1, result.output
        assert "Traceback" not in result.output and "_Unsliceable" not in result.output
        assert json.loads(result.output) == refs_target(target, str(entry)) == expected


def test_show_entity_reports_unsupported_dependencies(unsupported_dependency):
    entry, _ = unsupported_dependency
    result = CliRunner().invoke(app, ["show", "entity", "Counter", "-p", str(entry)])
    assert result.exit_code == 1, result.output
    expected = json.loads(result.output)
    assert expected["schema"] == "analint.show/v1"
    assert "unsupported" in expected["error"]
    assert expected == show_spec(str(entry), "entity", "Counter")
    # Overview remains useful for inspecting a broken model.
    assert CliRunner().invoke(app, ["show", "-p", str(entry)]).exit_code == 0


@pytest.mark.parametrize("cache", [False, True])
def test_plain_dataclass_invariant_fails_check_cli_and_mcp(tmp_path, monkeypatch, cache):
    from analint.mcp_server import check_spec

    monkeypatch.setenv("ANALINT_CACHE_DIR", str(tmp_path / "cache"))
    entry = tmp_path / "spec.py"
    entry.write_text(
        dedent("""\
        from dataclasses import dataclass
        from analint import Entity, Invariant, IsNotNull, Spec
        class Counter(Entity):
            n: int = 0
        @dataclass
        class Plain:
            child: object
        invalid = Invariant(IsNotNull(Plain(Counter.n)))
        spec = Spec(id='plain', name='Plain', invariants=[invalid])
        """)
    )
    args = ["check", str(entry), "-f", "json"] + (["--cache"] if cache else [])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["verdict"] == "FAIL"
    assert "unsupported operand node: Plain" in result.output
    assert check_spec(str(entry), cache=cache)["verdict"] == "FAIL"


def test_unknown_field_fails_in_cli_and_mcp(issue4):
    result = CliRunner().invoke(app, ["refs", "Record.falg", "-p", str(issue4)])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload == refs_target("Record.falg", str(issue4))
    assert "error" in payload and payload["known"] == ["Record.flag"]


def test_ambiguous_names_fail_closed():
    class Task(Entity):
        done: bool = False

    spec = Spec(
        id="tasks",
        name="Tasks",
        entities=[Task],
        actions=[Action(id="Task"), Action(id="Task.done")],
    )
    for target in ("Task", "Task.done"):
        assert "Ambiguous" in q.refs(spec, target)["error"]


def test_family_and_exact_dotted_variant_across_surfaces(tmp_path):
    entry = tmp_path / "spec.py"
    entry.write_text(
        dedent("""\
        from enum import Enum
        from analint import Action, Assert, Enabled, Entity, Flow, Param, Refused, Scenario, Set, Spec

        class Method(Enum):
            CARD = "card"
            CASH = "cash"

        class Account(Entity):
            method: Method = Method.CASH

        method = Param("method", Method)
        choose = Action(params=[method], pre=[Account.method != method],
                        effect=[Set(Account.method, method)])
        card = Scenario(action=choose.bind(method=Method.CARD), given=[Account()])
        cash = Flow(given=[Account()], steps=[
            Assert(Enabled(choose, method=Method.CARD)),
            Refused(choose.bind(method=Method.CASH)),
        ])
        spec = Spec(id="s", name="S", actions=[choose], scenarios=[card], flows=[cash])
        """)
    )
    spec, _, errors = build_spec(entry)
    assert spec is not None, errors
    card, cash = [a.id for a in spec.actions]
    assert "." in card
    for target in ("choose", card, cash):
        cli = CliRunner().invoke(app, ["refs", target, "-p", str(entry)])
        assert cli.exit_code == 0, cli.output
        assert json.loads(cli.output) == q.refs(spec, target) == refs_target(target, str(entry))
    family = q.refs(spec, "choose")
    assert family["kind"] == "action_family"
    assert family["variants"] == [card, cash]
    assert family["reads"] == ["Account.method"]
    assert family["flows"] == ["cash"]
    assert family["scenarios"] == ["card"]
    assert q.refs(spec, card)["flows"] == []
    assert q.refs(spec, cash)["scenarios"] == []
    assert family["invocations"] == [{"kind": "scenario", "id": "card", "action": card}]
    assert family["expected_refusals"] == [
        {"kind": "flow", "id": "cash", "step": 2, "action": cash}
    ]
    assert (
        family["enabled_checks"]
        == q.refs(spec, card)["enabled_checks"]
        == [
            {
                "kind": "flow",
                "id": "cash",
                "step": 1,
                "role": "assert",
                "expression": "Enabled(choose, method=Method.CARD)",
                "match": "exact",
            }
        ]
    )
    assert q.refs(spec, cash)["enabled_checks"] == []


def test_field_assertions_are_independent_of_actions_and_query_roles():
    class Account(Entity):
        balance: int = 0

    class Receipt(Event):
        amount: int

    deposit = Action(id="deposit", pre=[Account.balance >= 0], effect=[Add(Account.balance, 1)])
    report = Action(id="report", emits=[Receipt(amount=0)])
    spec = Spec(
        id="s",
        name="S",
        actions=[deposit, report],
        scenarios=[
            Scenario(id="related", given=[Account()], action=deposit),
            Scenario(
                id="direct",
                given=[Account()],
                action=report,
                then=[Account.balance == 0, Emitted(Receipt, amount=0)],
            ),
        ],
        flows=[
            Flow(id="path", given=[Account()], steps=[deposit]),
            Flow(
                id="check",
                given=[Account()],
                steps=[report, Assert(Account.balance == 0), Emitted(Receipt, amount=0)],
            ),
        ],
        queries=[
            Reachable(Account.balance > 0, id="positive"),
            NoDeadEnd(Account.balance > 1, where=Account.balance == 0, id="more"),
            DeadActions(id="dead"),
        ],
    )
    field = q.refs(spec, "Account.balance")
    assert field["read_roles"] == {"deposit": ["pre", "effect"]}
    assert field["related_scenarios"] == ["related"]
    assert field["scenario_assertions"] == ["direct"]
    assert field["related_flows"] == ["path"]
    assert field["flow_assertions"] == ["check"]
    assert field["queries"] == [
        {"id": "positive", "roles": ["predicate"]},
        {"id": "more", "roles": ["goal", "where"]},
    ]
    event = q.refs(spec, "Receipt.amount")
    assert event["emitted_by"] == q.refs(spec, "Receipt")["emitted_by"]
    assert event["scenario_assertions"] == ["direct"]
    assert event["flow_assertions"] == ["check"]


def test_refs_expand_enabled_and_report_invalid_bindings():
    class Account(Entity):
        balance: int = 0

    deposit = Action(id="deposit", pre=[Account.balance >= 0])
    probe = Action(id="probe", pre=[Enabled(deposit)])
    spec = Spec(id="s", name="S", actions=[deposit, probe])
    assert q.refs(spec, "Account")["presence_read_by"] == ["probe"]
    assert q.refs(spec, "probe")["presence_reads"] == ["Account"]
    assert q.refs(spec, "Account.balance")["read_roles"]["probe"] == ["pre"]
    spec.queries.append(Reachable(Enabled(deposit, typo=1), id="invalid"))
    assert "unknown parameter" in q.refs(spec, "Account.balance")["error"]


def test_action_refs_separate_direct_probes_acceptance_and_rejection():
    class Account(Entity):
        available: bool = True

    class Receipt(Event):
        available: bool

    pay = Action(id="pay", pre=[Account.available])
    available = Enabled(pay)
    inspect = Action(
        id="inspect",
        pre=[available],
        explore_pre=[available],
        effect=[Set(Account.available, BoolValue(available))],
        post=[available],
        ensures=[Old(available)],
        emits=[Receipt(available=BoolValue(available))],
    )
    spec = Spec(
        id="s",
        name="S",
        actions=[pay, inspect],
        scenarios=[
            Scenario(id="deny", action=pay, expected=Expect.FAIL),
            Scenario(id="indirect", action=inspect),
            Scenario(id="direct", action=inspect, then=[Not(available)]),
        ],
        flows=[
            Flow(id="steps", given=[], steps=[Refused(pay), pay, Refused(pay)]),
            Flow(id="indirect", given=[], steps=[inspect, Assert(Enabled(inspect))]),
            Flow(id="direct", given=[], steps=[Assert(available), inspect, Assert(Not(available))]),
        ],
        invariants=[Invariant(Not(available), id="blocked")],
        queries=[
            NoDeadEnd(available, where=Not(available), id="recover"),
            Reachable(available, id="allowed"),
            DeadActions(id="dead"),
        ],
    )
    report = q.refs(spec, "pay")
    assert report == q.refs(spec, "pay")
    assert report["scenarios"] == ["deny"]
    assert report["flows"] == ["steps"]
    assert report["invocations"] == [{"kind": "flow", "id": "steps", "step": 2, "action": "pay"}]
    assert report["expected_refusals"] == [
        {"kind": "scenario", "id": "deny", "action": "pay"},
        {"kind": "flow", "id": "steps", "step": 1, "action": "pay"},
        {"kind": "flow", "id": "steps", "step": 3, "action": "pay"},
    ]
    assert [(p["kind"], p["id"], p["role"], p.get("step")) for p in report["enabled_checks"]] == [
        *(
            ("action", "inspect", role, None)
            for role in ("pre", "explore_pre", "effect", "post", "ensures", "emits")
        ),
        ("scenario", "direct", "then", None),
        ("flow", "direct", "assert", 1),
        ("flow", "direct", "assert", 3),
        ("invariant", "blocked", "expression", None),
        ("query", "recover", "goal", None),
        ("query", "recover", "where", None),
        ("query", "allowed", "predicate", None),
    ]


def test_family_refs_filter_literals_and_bound_actions_but_mark_dynamic_probes():
    class Quote(Entity):
        amount: int = 1

    amount = Param("amount", 1, 2, 3)
    send = Action(id="send", params=[amount], where=[amount != 3])
    one = send.bind(amount=1)
    two = send.bind(amount=2)
    inspect = Action(id="inspect", params=[amount], pre=[Enabled(send, amount=amount)])
    spec = Spec(
        id="s",
        name="S",
        actions=[send, inspect],
        queries=[
            Reachable(Enabled(one), id="bound"),
            Reachable(Enabled(send, amount=2), id="literal"),
            Reachable(Enabled(send, amount=3), id="filtered"),
            Reachable(Enabled(send), id="any"),
        ],
        flows=[
            Flow(
                id="hold",
                given=[Quote()],
                steps=[
                    Assert(Enabled(send, amount=Quote.amount)),
                    inspect.bind(amount=1),
                ],
            ),
        ],
    )

    def matches(target):
        report = q.refs(spec, target)
        assert not report["flows"]
        return [(p["id"], p["match"]) for p in report["enabled_checks"]]

    assert matches("send") == [
        ("inspect(amount=1)", "exact"),
        ("inspect(amount=2)", "exact"),
        ("inspect(amount=3)", "filtered"),
        ("hold", "possible"),
        ("bound", "exact"),
        ("literal", "exact"),
        ("filtered", "filtered"),
        ("any", "possible"),
    ]
    assert matches(one.id) == [
        ("inspect(amount=1)", "exact"),
        ("hold", "possible"),
        ("bound", "exact"),
        ("any", "possible"),
    ]
    assert matches(two.id) == [
        ("inspect(amount=2)", "exact"),
        ("hold", "possible"),
        ("literal", "exact"),
        ("any", "possible"),
    ]


def test_action_refs_ignore_unregistered_objects_sharing_the_target_id():
    registered = Action(id="pay")
    foreign = Action(id="pay")
    spec = Spec(
        id="s",
        name="S",
        actions=[registered],
        scenarios=[Scenario(id="other", action=foreign, then=[Enabled(foreign)])],
        flows=[
            Flow(
                id="foreign", given=[], steps=[foreign, Refused(foreign), Assert(Enabled(foreign))]
            )
        ],
    )
    report = q.refs(spec, "pay")
    for key in ("flows", "scenarios", "invocations", "expected_refusals", "enabled_checks"):
        assert report[key] == []
