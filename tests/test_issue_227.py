"""Cross-action enabledness is a state predicate across verification engines."""

from enum import Enum

import pytest

from analint import (
    Action,
    AlwaysHolds,
    And,
    Assert,
    Enabled,
    Entity,
    Event,
    Field,
    Flow,
    Implies,
    Invariant,
    Lifecycle,
    NoDeadEnd,
    Not,
    Old,
    Param,
    Present,
    Reachable,
    Scenario,
    Scope,
    Set,
    Spec,
    Unreachable,
)
from analint.backends.tla import Target, export_tla
from analint.backends.tlc import TlcUnavailable, find_tlc, run_tlc
from analint.query import describe
from analint.reporter.base import Code
from analint.validator.engine import validate_spec
from analint.validator.explorer import build_canonical_initials


class Client(Entity):
    withdrawal_blocked: bool = False


class Quote(Entity):
    debited_usd: int = 2


class Wallet(Entity):
    remaining: int = Field(3, ge=0, le=3)


def transfers(*, both_check_hold: bool) -> Spec:
    amount = Param("amount", 1, 2, 3)
    hold = Not(Client.withdrawal_blocked)
    plain = Action(
        id="plain",
        params=[amount],
        where=[amount != 3],
        pre=[hold, Wallet.remaining >= amount],
        effect=[Set(Wallet.remaining, Wallet.remaining - amount)],
    )
    converted = Action(
        id="converted",
        pre=[*([hold] if both_check_hold else []), Wallet.remaining >= Quote.debited_usd],
        effect=[Set(Wallet.remaining, Wallet.remaining - Quote.debited_usd)],
    )
    place_hold = Action(
        id="place_hold",
        effect=[Set(Client.withdrawal_blocked, True)],
        ensures=[Implies(Old(Enabled(plain, amount=2)), Not(Enabled(plain, amount=2)))],
    )
    same_rule = Implies(Enabled(converted), Enabled(plain, amount=Quote.debited_usd))
    return Spec(
        id="transfers",
        name="Sibling transfers",
        actions=[plain, converted, place_hold],
        queries=[AlwaysHolds(same_rule, id="same_rule")],
    )


@pytest.mark.parametrize("mode", ["sliced", "whole", "bdd"])
@pytest.mark.parametrize("both_check_hold", [True, False])
def test_one_sided_hold_change(mode, both_check_hold):
    spec = transfers(both_check_hold=both_check_hold)
    result = validate_spec(spec, sliced=mode != "whole", fast=mode == "bdd")
    status = "PASS" if both_check_hold else "FAIL"
    assert result.verdict == status, result
    [query] = result.query_results
    assert query.status == status
    if mode == "bdd":
        assert query.backend == "bdd"
    if not both_check_hold:
        assert query.trace == ["place_hold"]
    data = describe(spec, "query", "same_rule")
    assert "Enabled(converted)" in data["predicate"]
    assert "Enabled(plain, amount=Quote.debited_usd)" in data["predicate"]
    assert {"Client.withdrawal_blocked", "Wallet.remaining", "Quote.debited_usd"} <= set(
        data["slice"]["fields"]
    )


@pytest.mark.parametrize("engine", ["sliced", "whole", "bdd", "smt-bmc", "tlc"])
def test_finite_bindings_and_limits(engine):
    amount = Param("amount", 1, 2)
    plain = Action(
        id="plain",
        params=[amount],
        pre=[Wallet.remaining >= amount],
        effect=[Set(Wallet.remaining, Wallet.remaining - amount)],
        post=[Wallet.remaining >= 1],
        explore_pre=[Wallet.remaining > 3],
    )
    prepare = Action(id="prepare", pre=[Enabled(plain)], effect=[Set(Quote.debited_usd, 1)])
    predicate = And(Enabled(plain), Enabled(plain, amount=Quote.debited_usd))
    spec = Spec(
        id="bindings",
        name="Finite bindings",
        actions=[plain, prepare],
        explore_states=[Wallet.remaining == 3],
        queries=[Reachable(And(Quote.debited_usd == 1, predicate), id="goal")],
    )
    if engine == "tlc":
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(str(exc))
        # Starting from remaining=3 exercises the substituted post-state and
        # confirms that the business predicate ignores both exploration limits.
        roots, _ = build_canonical_initials(spec)
        assert roots is not None
        export = export_tla(spec, roots, target=Target("always", predicate))
        checked = run_tlc(export, timeout=30)
        assert checked.status == "ok", checked.output
        return

    options = {}
    if engine == "smt-bmc":
        pytest.importorskip("z3")
        options["engines"] = ["goal=smt-bmc"]
    result = validate_spec(
        spec, sliced=engine != "whole", fast=engine in {"bdd", "smt-bmc"}, **options
    )
    assert result.verdict == "PASS", result
    [query] = result.query_results
    assert query.status == "PASS"
    if engine in {"bdd", "smt-bmc"}:
        assert query.backend == engine


@pytest.mark.parametrize("fast", [False, True])
def test_refused_post_is_false_but_remains_a_transition_defect(fast):
    bad = Action(
        id="bad",
        effect=[Set(Wallet.remaining, Wallet.remaining - 1)],
        post=[Wallet.remaining == 3],
    )
    spec = Spec(
        id="post",
        name="Postcondition",
        actions=[bad],
        queries=[Unreachable(Enabled(bad), id="bad_enabled")],
    )
    result = validate_spec(spec, fast=fast)
    assert result.verdict == "FAIL"
    assert result.query_results[0].status == "PASS"
    assert any(f.code is Code.POSTCONDITION_VIOLATED for f in result.exploration_findings)


class Status(Enum):
    OPEN = "open"
    CLOSED = "closed"


class Account(Entity):
    balance: int = Field(0, ge=0, le=2, saturate=True)
    status: Status = Lifecycle(initial=Status.OPEN, terminal=[Status.CLOSED])


def test_fixtures_and_old_check_the_correct_state():
    probe = Action(
        id="probe",
        effect=[Set(Account.balance, 4), Set(Quote.debited_usd, Account.balance)],
        post=[Account.balance == 2, Quote.debited_usd == 0],
    )
    toggle = Action(
        id="toggle",
        pre=[Account.balance == 0],
        effect=[Set(Account.balance, 1)],
        ensures=[Old(Enabled(probe)), Not(Enabled(probe))],
    )
    noop = Action(id="noop")
    spec = Spec(
        id="fixtures",
        name="Enabled fixtures",
        actions=[probe, toggle, noop],
        invariants=[
            Invariant(
                Implies(Account.status == Status.CLOSED, Not(Enabled(probe))), id="closed_probe"
            )
        ],
        flows=[
            Flow(
                id="change",
                given=[Account(), Quote()],
                steps=[Assert(Enabled(probe)), toggle, Assert(Not(Enabled(probe)))],
            ),
        ],
        scenarios=[
            Scenario(
                id="terminal",
                action=noop,
                given=[Account(status=Status.CLOSED), Quote()],
                then=[Not(Enabled(probe))],
            ),
        ],
    )
    result = validate_spec(spec, checks=["change"], scenario_ids=["terminal"])
    assert result.verdict == "PASS", result
    assert result.scenario_results[0].passed
    assert result.flow_results[0].passed


@pytest.mark.parametrize("fast", [False, True])
def test_scoped_reads_and_where_filtered_instances(fast):
    wallets = Scope(Wallet, keys=["first"], initially_present=False)
    first = wallets["first"]
    amount = Param("amount", 1, 2)
    plain = Action(
        id="plain",
        params=[amount],
        where=[amount == 1],
        pre=[Present(first), first.remaining >= amount],
    )
    spec = Spec(
        id="where",
        name="Admitted bindings",
        actions=[plain],
        queries=[
            AlwaysHolds(Not(Enabled(plain, amount=2)), id="where_filtered"),
            AlwaysHolds(Not(Enabled(plain, amount=Quote.debited_usd)), id="expression_filtered"),
            NoDeadEnd(
                Enabled(plain.bind(amount=1)),
                where=Enabled(plain),
                given=[first()],
                id="can_recover",
            ),
        ],
    )
    result = validate_spec(spec, fast=fast)
    assert result.verdict == "PASS", result
    assert {q.query_id: q.status for q in result.query_results} == {
        "where_filtered": "PASS",
        "expression_filtered": "PASS",
        "can_recover": "PASS",
    }


class Receipt(Event):
    amount: int = Field(0, ge=0)


@pytest.mark.parametrize("fast", [False, True])
def test_payload_refuses_candidate_and_evaluation_error_stays_visible(fast):
    invalid_payload = Action(
        id="invalid_payload",
        effect=[Set(Quote.debited_usd, -1)],
        emits=[Receipt(amount=Quote.debited_usd)],
    )
    invalid_effect = Action(
        id="invalid_effect",
        effect=[Set(Quote.debited_usd, 1 // (Wallet.remaining - 3))],
    )
    spec = Spec(
        id="defects",
        name="Business defects",
        actions=[invalid_payload, invalid_effect],
        queries=[
            Unreachable(Enabled(invalid_payload), id="bad_receipt"),
            AlwaysHolds(Not(Enabled(invalid_effect)), id="bad_expression"),
        ],
    )
    result = validate_spec(spec, fast=fast)
    assert result.verdict == "FAIL"
    queries = {query.query_id: query for query in result.query_results}
    assert queries["bad_receipt"].status == "PASS"
    assert queries["bad_expression"].status == "FAIL"
    assert any(f.code is Code.QUERY_EVALUATION_ERROR for f in queries["bad_expression"].findings)
    assert {Code.FIELD_CONSTRAINT, Code.EVALUATION_ERROR} <= {
        f.code for f in result.exploration_findings
    }


@pytest.mark.parametrize("error", ["foreign", "unknown", "domain", "scope", "cycle"])
def test_invalid_enabled_declarations(error):
    p = Param("amount", 1, 2)
    action = Action(id="plain", params=[p])
    actions = [action]
    predicate = Enabled(action)
    if error == "foreign":
        predicate = Enabled(Action(id="plain"))
        expected = "unregistered action"
    elif error == "unknown":
        predicate = Enabled(action, units=1)
        expected = "unknown parameter"
    elif error == "domain":
        predicate = Enabled(action, amount=3)
        expected = "outside the domain"
    elif error == "scope":
        wallets = Scope(Wallet, keys=["target"])
        action.effect = [Set(wallets["target"].remaining, 1)]
        expected = "scoped effect targets are unsupported"
    else:
        action.pre = [predicate]
        expected = "cyclic Enabled reference"
    spec = Spec(
        id="invalid",
        name="Invalid Enabled",
        actions=actions,
        queries=[AlwaysHolds(predicate, id="invalid")],
    )
    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert any(expected in finding.message for finding in result.structural_findings)
