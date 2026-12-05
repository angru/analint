# Class-level fields appear to the type checker as their annotated value types.
# ty: ignore[invalid-argument-type]
"""Public acceptance tests for exploration-only limits (issue #121)."""

import ast
import json
import os
import subprocess
import sys
import tokenize
from pathlib import Path
from random import Random

import pytest

from analint import (
    Action,
    Add,
    AlwaysHolds,
    Assert,
    DeadActions,
    Entity,
    Expect,
    Field,
    Flow,
    Implies,
    In,
    NoDeadEnd,
    Not,
    Param,
    Reachable,
    Scenario,
    Set,
    Spec,
    Unreachable,
)
from analint.backends.tlc import TlcUnavailable, find_tlc
from analint.reporter.base import Code, Severity, ValidationResult
from analint.reporter.json_reporter import result_to_dict
from analint.reporter.terminal import report_terminal
from analint.validator.derived_model import derive
from analint.validator.engine import validate, validate_spec
from analint.validator.slicing import SliceAnalysis

GRAPH_ENGINES = ("sliced", "whole", "fast", "tlc-sliced", "tlc-whole")
RECOVERY_ENGINES = ("sliced", "whole", "fast")


@pytest.fixture
def run(request):
    mode = request.param
    if mode.startswith("tlc"):
        try:
            find_tlc()
        except TlcUnavailable as exc:
            pytest.skip(f"TLC unavailable: {exc}")

    def check(spec, **options):
        settings = {
            "sliced": not mode.endswith("whole"),
            "fast": mode == "fast",
            "tlc": mode.startswith("tlc"),
            "max_states": 1 if mode.startswith("tlc") else 100,
            "tlc_timeout": 15,
        }
        result = validate_spec(spec, **(settings | options))
        assert not [f for f in result.structural_findings if f.severity == Severity.ERROR]
        return result

    return mode, check


def report(result: ValidationResult) -> dict:
    return {query["id"]: query for query in result_to_dict(result)["queries"]}


def assert_backend(mode: str, *queries: dict) -> None:
    if mode.startswith("tlc"):
        assert {query.get("backend") for query in queries} == {"tlc"}
    elif mode == "fast":
        assert {query.get("backend") for query in queries} == {"fast"}


class Account(Entity):
    balance: int = Field(0, ge=0, le=3)
    enabled: bool = True


def transfer_book(*, state_limit=False):
    amount = Param("amount", 1)
    transfer = Action(
        id="transfer_in",
        params=[amount],
        pre=[Account.enabled, Account.balance < 2],
        effect=[Add(Account.balance, amount)],
        **{"explore_pre": [Account.balance + amount <= 1]},
    )
    close = Action(
        id="close_profitable_position",
        pre=[Account.balance == 1],
        effect=[Set(Account.balance, 3)],
    )
    settle = Action(id="settle", pre=[Account.balance == 3], effect=[Set(Account.balance, 0)])
    return Spec(
        id="book",
        name="Transfer book",
        actions=[transfer, close, settle],
        scenarios=[
            Scenario(
                id="incoming_above_sample_cap",
                given=[Account(balance=1)],
                action=transfer.bind(amount=1),
                then=[Account.balance == 2],
            ),
            Scenario(
                id="actual_rule_still_rejects",
                given=[Account(balance=1, enabled=False)],
                action=transfer.bind(amount=1),
                expected=Expect.FAIL,
            ),
        ],
        flows=[
            Flow(
                id="two_incoming_transfers",
                given=[Account()],
                steps=[
                    transfer.bind(amount=1),
                    transfer.bind(amount=1),
                    Assert(Account.balance == 2),
                ],
            )
        ],
        queries=[
            Reachable(Account.balance == 1, id="first_transfer"),
            Unreachable(Account.balance == 2, id="repeat_transfer"),
            Unreachable(Account.balance == 3, id="profit"),
            NoDeadEnd(Account.balance == 0, id="can_settle"),
            DeadActions(id="coverage"),
        ],
        **{"explore_states": [Account.balance <= 1] if state_limit else []},
    )


@pytest.mark.parametrize("run", GRAPH_ENGINES, indirect=True)
@pytest.mark.parametrize("state_limit", [False, True])
def test_transfer_cap_is_local_and_state_cap_is_global(run, state_limit):
    mode, check = run
    result = check(transfer_book(state_limit=state_limit))
    assert {s.scenario_id: s.passed for s in result.scenario_results} == {
        "incoming_above_sample_cap": True,
        "actual_rule_still_rejects": True,
    }
    assert {f.flow_id: f.passed for f in result.flow_results} == {"two_incoming_transfers": True}
    assert not [f for f in result.exploration_findings if f.severity == Severity.ERROR]

    queries = report(result)
    first, repeat, profit = (
        queries[name] for name in ("first_transfer", "repeat_transfer", "profit")
    )
    assert [first["status"], repeat["status"], profit["status"]] == [
        "PASS",
        "PASS",
        "PASS" if state_limit else "FAIL",
    ]
    assert len(first["trace"]) == 1
    assert first["trace"][0].startswith("transfer_in")
    if not state_limit:
        assert profit["trace"] == [*first["trace"], "close_profitable_position"]
    assert repeat["exploration_limited"] is True
    assert profit["exploration_limited"] is True
    assert_backend(mode, repeat, profit)


@pytest.mark.parametrize("run", RECOVERY_ENGINES, indirect=True)
@pytest.mark.parametrize("state_limit", [False, True])
def test_cut_edges_change_recovery_and_fired_actions(run, state_limit):
    mode, check = run
    queries = report(check(transfer_book(state_limit=state_limit)))
    for name in ("can_settle", "coverage"):
        query = queries[name]
        assert query["status"] == ("FAIL" if state_limit else "PASS")
        assert query["exploration_limited"] is True
    assert_backend(mode, queries["can_settle"])
    if state_limit:
        assert len(queries["can_settle"]["trace"]) == 1
        findings = queries["coverage"]["findings"]
        assert any(
            f["code"] == Code.DEAD_ACTIONS
            and "close_profitable_position" in f["message"]
            and "settle" in f["message"]
            for f in findings
        )


class Signal(Entity):
    open: bool = False


def test_limit_dependencies_follow_retained_writes():
    class Ledger(Entity):
        entries: int = 0

    advance = Action(
        id="advance",
        effect=[Set(Account.balance, 2)],
        **{"explore_pre": [Signal.open]},
    )
    log_entry = Action(id="log_entry", effect=[Add(Ledger.entries, 1)])
    query = Unreachable(Account.balance == 2, id="balance_is_capped")
    spec = Spec(
        id="ledger",
        name="Independent sampling limits",
        actions=[advance, log_entry],
        queries=[query],
        **{"explore_states": [Account.balance <= 1, Ledger.entries <= 100]},
    )
    analysis = SliceAnalysis(spec)
    exact = analysis.predicate_slice(query.predicate)
    assert exact.summary()["fields"] == ["Account.balance", "Signal.open"]
    assert [action.id for action in exact.actions] == ["advance"]

    projection = derive(analysis, query.predicate, exact)
    assert projection is not None
    assert projection.fields == ["Account.balance"]
    assert projection.spec.explore_states[0] is spec.explore_states[0]
    assert len(projection.spec.explore_states) == 1
    assert not projection.spec.actions[0].explore_pre
    proof = report(validate_spec(spec, checks=[query.id], max_states=8))[query.id]
    assert proof["status"] == "PASS"
    assert proof["states_explored"] == 1


def test_unchanged_state_limits_preserve_short_circuit_order():
    class Divisor(Entity):
        value: int = 1

    zero = Action(id="zero", effect=[Set(Divisor.value, 0)])
    query = Unreachable(Divisor.value == 0, id="nonzero")
    limits = [Not(Signal.open), Divisor.value > 0, 1 // Divisor.value >= 1]
    spec = Spec(
        id="divisor",
        name="Ordered state limits",
        actions=[zero],
        queries=[query],
        **{"explore_states": limits},
    )
    assert validate_spec(spec).verdict == "PASS"

    # The same candidate produces an evaluation error if its first changed
    # predicate reads the denominator before the zero check can cut the edge.
    reordered = spec.model_copy(update={"explore_states": [limits[0], limits[2], limits[1]]})
    result = validate_spec(reordered)
    assert result.verdict == "FAIL"
    assert any(f.code == Code.EXPLORATION_LIMIT_ERROR for f in result.exploration_findings)


@pytest.mark.parametrize("run", GRAPH_ENGINES, indirect=True)
@pytest.mark.parametrize("limit_kind", ["transition", "state"])
def test_witness_depends_on_a_field_read_only_by_a_limit(run, limit_kind):
    mode, check = run
    prime = Action(id="prime", effect=[Set(Account.balance, 1)])
    unlock = Action(
        id="open_signal",
        pre=[Account.balance == 1],
        effect=[Set(Signal.open, True)],
    )
    arrive = Action(
        id="arrive",
        pre=[Account.balance == 1],
        effect=[Set(Account.balance, 2)],
        **{"explore_pre": [Signal.open] if limit_kind == "transition" else []},
    )
    limits = [Implies(Account.balance == 2, Signal.open)] if limit_kind == "state" else []
    spec = Spec(
        id="slice",
        name="Limit-only dependency",
        actions=[prime, unlock, arrive],
        queries=[Unreachable(Account.balance == 2, id="arrive_is_forbidden")],
        **{"explore_states": limits},
    )
    query = report(check(spec))["arrive_is_forbidden"]
    assert query["status"] == "FAIL"
    assert query["trace"] == ["prime", "open_signal", "arrive"]
    assert_backend(mode, query)


@pytest.mark.parametrize("run", GRAPH_ENGINES, indirect=True)
@pytest.mark.parametrize("defect", [Code.FIELD_CONSTRAINT, Code.POSTCONDITION_VIOLATED])
@pytest.mark.parametrize("limit_kind", ["transition", "state"])
def test_transition_defect_is_reported_before_cut(run, defect, limit_kind):
    mode, check = run
    advance = Action(id="advance", pre=[Account.balance == 0], effect=[Set(Account.balance, 1)])
    broken = Action(
        id="broken",
        pre=[Account.balance == 1],
        effect=[Set(Account.balance, 4 if defect == Code.FIELD_CONSTRAINT else 2)],
        post=[Account.balance == 3] if defect == Code.POSTCONDITION_VIOLATED else [],
        **{"explore_pre": [Account.balance == 0] if limit_kind == "transition" else []},
    )
    spec = Spec(
        id="defect",
        name="A limit cannot hide a defect",
        actions=[advance, broken],
        queries=[AlwaysHolds(Account.balance <= 1, id="admitted_balances")],
        **{"explore_states": [Account.balance <= 1] if limit_kind == "state" else []},
    )
    result = check(spec)
    assert result.verdict == "FAIL"
    expected = Code.TLC_TRANSITION_DEFECT if mode.startswith("tlc") else defect
    assert any(
        f.code == expected and "broken" in f.location + f.message
        for f in result.exploration_findings
    )


@pytest.mark.parametrize("run", RECOVERY_ENGINES, indirect=True)
def test_business_field_bound_still_applies_in_scenarios_and_flows(run):
    _, check = run
    invalid = Action(
        id="invalid",
        pre=[Account.balance == 3],
        effect=[Add(Account.balance, 1)],
        **{"explore_pre": [Account.balance < 3]},
    )
    spec = Spec(
        id="hard_bound",
        name="Business constraint",
        actions=[invalid],
        scenarios=[
            Scenario(
                id="invalid_amount",
                given=[Account(balance=3)],
                action=invalid,
                expected=Expect.FAIL,
            )
        ],
        flows=[Flow(id="invalid_flow", given=[Account(balance=3)], steps=[invalid])],
    )
    result = check(spec)
    (scenario,) = result.scenario_results
    (flow,) = result.flow_results
    for execution in (scenario, flow):
        assert not execution.passed
        assert any(f.code == Code.FIELD_CONSTRAINT for f in execution.findings)


def reachable(start: int, edges: set[tuple[int, int]]) -> set[int]:
    seen = {start}
    pending = [start]
    while pending:
        source = pending.pop()
        for edge_source, dest in edges:
            if edge_source == source and dest not in seen:
                seen.add(dest)
                pending.append(dest)
    return seen


@pytest.mark.parametrize("run", GRAPH_ENGINES, indirect=True)
def test_random_limits_match_independent_graph(run):
    mode, check = run
    tlc = mode.startswith("tlc")
    rng = Random(121)
    for trial in range(3 if tlc else 12):
        states = {0, 1, 2, 3}
        state_limit = {0} | {state for state in sorted(states - {0}) if rng.randrange(2)}
        raw = [(a, b, bool(rng.randrange(2))) for a in sorted(states) for b in sorted(states)]
        raw = [(a, b, allowed) for a, b, allowed in raw if a != b and rng.randrange(3)]
        edges = {(a, b) for a, b, allowed in raw if allowed and b in state_limit}
        reached = reachable(0, edges)
        goal = rng.randrange(1, 4)
        spec = Spec(
            id="random",
            name=f"Finite graph {trial}",
            actions=[
                Action(
                    id=f"edge_{a}_{b}",
                    pre=[Account.balance == a],
                    effect=[Set(Account.balance, b)],
                    **{"explore_pre": [Account.balance == (a if allowed else b)]},
                )
                for a, b, allowed in raw
            ],
            queries=[
                Unreachable(Account.balance == goal, id="unreachable"),
                NoDeadEnd(Account.balance == goal, id="recover"),
                DeadActions(id="dead"),
            ],
            **{"explore_states": [In(Account.balance, sorted(state_limit))]},
        )
        selection = {"checks": ["unreachable"]} if tlc else {}
        queries = report(check(spec, **selection))
        expected_pass = {
            "unreachable": goal not in reached,
            "recover": all(goal in reachable(start, edges) for start in reached),
            "dead": all(a in reached and (a, b) in edges for a, b, _ in raw),
        }
        assert {name: q["status"] for name, q in queries.items()} == {
            name: "PASS" if expected_pass[name] else "FAIL"
            for name in (["unreachable"] if tlc else expected_pass)
        }, (trial, raw, state_limit, goal)
        assert all(q["exploration_limited"] is True for q in queries.values())
        assert_backend(mode, queries["unreachable"])
        if not tlc:
            assert_backend(mode, queries["recover"])


def test_explicit_root_outside_state_limits_cannot_prove_unreachability():
    spec = Spec(
        id="bad_root",
        name="Out-of-limit query root",
        queries=[Unreachable(Account.balance == 2, id="outside", given=[Account(balance=2)])],
        **{"explore_states": [Account.balance <= 1]},
    )
    result = validate_spec(spec)
    query = report(result)["outside"]
    assert query["status"] == "FAIL"
    assert query["exploration_limited"] is True
    assert query["trace"] is None
    assert any("limit" in f["message"].lower() for f in query["findings"])


def test_limit_scope_is_visible_in_terminal_and_json(capsys):
    result = validate_spec(transfer_book(), checks=["repeat_transfer", "can_settle", "coverage"])
    assert all(query["exploration_limited"] is True for query in report(result).values())
    report_terminal(result)
    assert "exploration limits" in " ".join(capsys.readouterr().out.lower().split())


@pytest.mark.parametrize("sliced", [False, True])
def test_limits_participate_in_exploration_cache_identity(monkeypatch, tmp_path, sliced):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    for state_limit, verdict in [(True, "PASS"), (False, "FAIL"), (True, "PASS")]:
        result = validate_spec(
            transfer_book(state_limit=state_limit), checks=["profit"], sliced=sliced, cache=True
        )
        assert report(result)["profit"]["status"] == verdict


@pytest.mark.benchmark
def test_exness_migration_preserves_check_verdicts():
    root = os.environ.get("ANALINT_121_EXNESS_ROOT")
    package = Path(root or ".") / "exness"
    if not root or not (package / "spec.py").is_file():
        pytest.skip("Set ANALINT_121_EXNESS_ROOT to the Exness checkout under test")

    # Catch deleting only the comments from the numeric guards cited by the issue.
    cap_names = {"DEPOSIT_CAP", "EQUITY_CAP", "PREPAID_CAP", "PEER_BAL_CAP"}
    legacy_guards = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        with path.open("rb") as source:
            comments = [
                token.start[0]
                for token in tokenize.tokenize(source.readline)
                if token.type == tokenize.COMMENT
                and token.string.casefold().startswith("# exploration")
            ]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not (
                isinstance(node.func, ast.Name) and node.func.id == "Action"
            ):
                continue
            for kw in node.keywords:
                if kw.arg != "pre":
                    continue
                legacy_guards.extend(
                    (path.name, line)
                    for line in comments
                    if kw.value.lineno <= line <= (kw.value.end_lineno or kw.value.lineno)
                )
                legacy_guards.extend(
                    (path.name, ref.lineno)
                    for ref in ast.walk(kw.value)
                    if isinstance(ref, ast.Name) and ref.id in cap_names
                )
    assert not legacy_guards, f"Exploration-only guards still in Action.pre: {legacy_guards}"

    # Verdicts must match the unmigrated checkout given in ANALINT_121_EXNESS_BASE.
    base = os.environ.get("ANALINT_121_EXNESS_BASE")
    if not base:
        pytest.skip("Set ANALINT_121_EXNESS_BASE to the unmigrated Exness checkout")
    result = result_to_dict(validate(package))
    # A separate process: both checkouts define the same `exness` package.
    cli = Path(sys.executable).with_name("analint")
    run = subprocess.run(
        [str(cli), "check", str(Path(base) / "exness"), "-f", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    expected = json.loads(run.stdout)
    assert result["verdict"] == expected["verdict"] == "PASS"
    free_margin = next(
        s for s in result["scenarios"] if s["id"] == "sc_transfer_to_peer_over_free_margin"
    )
    assert any(f["code"] == Code.PRE_FAILED for f in free_margin["findings"])

    def verdicts(res):
        return {
            group: {
                row["id"]: row["passed"] if "passed" in row else row["status"] for row in res[group]
            }
            for group in ("scenarios", "flows", "invariants", "queries")
        }

    assert verdicts(result) == verdicts(expected)

    # The migration must keep the symbolic engine: no fallback to stock.
    fast = result_to_dict(validate(package, fast=True))
    assert verdicts(fast) == verdicts(expected)
    assert all(row.get("backend") == "fast" for row in fast["queries"] + fast["invariants"])
