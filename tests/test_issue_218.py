"""Share change-rule searches while preserving independent edge findings."""

import pytest

from analint import Action, Add, Entity, Field, Invariant, Old, Reachable, Spec
from analint.backends.fast import check, circuits, graph
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


def _ledger(*, mutate=False, unsupported=False):
    class Ledger(Entity):
        cash: int = Field(0, ge=0, le=5)
        floor: int = 5

    advance = Action(
        id="advance",
        pre=[Ledger.cash < 5, Ledger.cash >= Ledger.floor],
        effect=[Add(Ledger.cash, 1)],
        ensures=[
            Ledger.cash == Old(Ledger.cash) + 1,
            Old(Ledger.cash) < (3 if mutate else 5),
            Ledger.cash > (0.5 if unsupported else 0),
        ],
    )
    seeded = Reachable(
        Ledger.cash == 5,
        id="seeded",
        given_any=[[Ledger(floor=0)], [Ledger(floor=0)], [Ledger(cash=3, floor=3)]],
    )
    # Block the action canonically. The supplemental search must still check it.
    return Spec(
        id="ledger",
        name="Ledger change rules",
        actions=[advance],
        invariants=[Invariant(Ledger.cash >= 0, id="nonnegative")],
        queries=[seeded],
    )


def _work(result, field):
    assert result.exploration_work is not None
    return result.exploration_work[field]


@pytest.mark.parametrize(("fast", "sliced"), [(False, True), (False, False), (True, True)])
@pytest.mark.parametrize("mutate", [False, True])
def test_shared_change_rule_search_and_root_witness(fast, sliced, mutate):
    result = validate_spec(_ledger(mutate=mutate), fast=fast, sliced=sliced, explain_work=True)
    assert result.verdict == ("FAIL" if mutate else "PASS")
    violations = [f for f in result.exploration_findings if f.code == Code.ENSURE_VIOLATED]
    if mutate:
        [violation] = violations
        assert "query:seeded: ensures #2" in violation.message
        assert "init #3 ⊢ advance" in violation.message
    else:
        assert not violations

    backend = "bdd" if fast else "stock"
    [group] = [
        row
        for row in _work(result, "change_rule_groups")
        if row["root_source"] == "query:seeded" and row["backend"] == backend
    ]
    assert group == {
        "backend": backend,
        "location": "action:advance",
        "root_source": "query:seeded",
        "rules": [1, 2, 3],
    }


def test_group_decline_shares_one_capped_stock_search(monkeypatch):
    original = check.FastRun._ensure_transition

    def decline_noncanonical(graph, action):
        if len(graph.roots) > 1:
            raise check.Unsupported("test change-rule graph decline")
        return original(graph, action)

    monkeypatch.setattr(check.FastRun, "_ensure_transition", staticmethod(decline_noncanonical))
    result = validate_spec(_ledger(), fast=True, explain_work=True, max_states=3)
    assert result.verdict == "INCONCLUSIVE"
    assert sorted(
        row["rule"]
        for row in _work(result, "change_rule_fallbacks")
        if row["root_source"] == "query:seeded"
    ) == [1, 2, 3]
    [search] = [
        row
        for row in _work(result, "native_graphs")
        if row["phase"] == "change_rules" and row["root_source"] == "query:seeded"
    ]
    assert search["capped"]
    assert sum(f.code == Code.ENSURE_NOT_CHECKED for f in result.exploration_findings) == 3


def test_unsupported_rule_keeps_symbolic_sibling_results():
    result = validate_spec(_ledger(mutate=True, unsupported=True), fast=True, explain_work=True)
    assert result.verdict == "FAIL"
    [fallback] = _work(result, "change_rule_fallbacks")
    assert fallback["rule"] == 3
    assert "float" in fallback["reason"]
    [violation] = [f for f in result.exploration_findings if f.code == Code.ENSURE_VIOLATED]
    assert "ensures #2" in violation.message and "init #3 ⊢ advance" in violation.message


def test_immutable_retries_share_graphs_and_one_deadline(monkeypatch):
    monkeypatch.setattr(circuits, "DOMAIN_LIMIT", 8)
    monkeypatch.setattr(graph, "DOMAIN_LIMIT", 8)
    deadlines = []
    original = check.FastRun._run

    def record(self, *args, **kwargs):
        if args[3] == "action:credit" and kwargs.get("inputs") is not None:
            deadlines.append(kwargs["probe"].deadline)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(check.FastRun, "_run", record)

    class Wallet(Entity):
        cash: int = Field(0, ge=0, le=14)
        fee: int = 15

    credit = Action(
        id="credit",
        pre=[Wallet.cash + Wallet.fee <= 14],
        effect=[Add(Wallet.cash, Wallet.fee)],
        ensures=[
            Wallet.cash == Old(Wallet.cash) + Old(Wallet.fee),
            Wallet.cash > Old(Wallet.cash),
        ],
    )
    query = Reachable(Wallet.fee > 0, id="funded", given_any=[[Wallet(fee=2)], [Wallet(fee=3)]])
    spec = Spec(id="wallet", name="Partitioned wallet", actions=[credit], queries=[query])
    result = validate_spec(spec, fast=True, explain_work=True, max_states=1)
    assert result.verdict == "PASS"
    assert not _work(result, "change_rule_fallbacks")
    assert len(deadlines) == 4  # canonical, supplemental union, and two partitions
    assert deadlines[1] is not None and deadlines[1:] == [deadlines[1]] * 3
    assert [
        row["rules"]
        for row in _work(result, "change_rule_groups")
        if row["root_source"] == "query:funded"
    ] == [[1, 2]] * 3  # union and two immutable partitions
