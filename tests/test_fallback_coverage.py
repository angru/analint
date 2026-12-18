# ty: ignore[invalid-argument-type]
"""Fallback can retain complete diagnostics even after native arena eviction."""

import pytest

from analint import Action, AlwaysHolds, Entity, Old, Set, Spec
from analint.backends.fast.check import FastRun
from analint.validator.engine import validate_spec
from analint.validator.slicing import SliceAnalysis


class Wallet(Entity):
    amount: int = 0
    unrelated: bool = False
    blocked: bool = False


@pytest.mark.parametrize("broken", [True, False])
def test_equivalent_projections_keep_defect_and_firing_evidence(broken):
    action = Action(
        id="set",
        pre=[Wallet.blocked == False],  # noqa: E712
        effect=[Set(Wallet.amount, 1)],
        post=[Wallet.amount == (0 if broken else 1)],
    )
    model = Spec(id="wallet", name="Wallet", actions=[action])
    analysis = SliceAnalysis(model)
    run = FastRun(model.id, selected=False, routes={})
    first = [{Wallet: Wallet()}]
    other = [{Wallet: Wallet(unrelated=True)}]
    initial = run.cover(analysis, first, 20, {}, canonical=False)[id(action)]
    run.cache.clear()
    reused = run.cover(analysis, other, 20, {}, canonical=False, reuse_only=True)[id(action)]
    assert reused is initial
    assert bool(reused.findings) == broken
    assert "set" in reused.fired
    assert analysis.symbolic[analysis.roots_key(other), 20][0][1] is reused
    different = [{Wallet: Wallet(blocked=True)}]
    fresh = run.cover(analysis, different, 20, {}, canonical=False, reuse_only=True)[id(action)]
    assert fresh is not initial and "set" not in fresh.fired
    assert (
        run.cover(analysis, other, 2, {}, canonical=False, reuse_only=True)[id(action)]
        is not initial
    )


def test_fallback_keeps_independent_change_rule(monkeypatch):
    action = Action(
        id="set", effect=[Set(Wallet.amount, 1)], ensures=[Wallet.amount == Old(Wallet.amount)]
    )
    model = Spec(
        id="wallet",
        name="Wallet",
        actions=[action],
        queries=[
            AlwaysHolds(Wallet.amount >= 0, id="first"),
            AlwaysHolds(Wallet.amount <= 1, id="second"),
        ],
    )
    original = FastRun.decide

    def decline(self, route, attempt, *, location):
        if location == "query:second":
            route.bdd_ran = True
            route.record("bdd", "unsupported", "test decline", 0, {})
            return None
        return original(self, route, attempt, location=location)

    monkeypatch.setattr(FastRun, "decide", decline)
    result = validate_spec(model, fast=True, explain_work=True)
    assert [r.backend for r in result.query_results] == ["bdd", "stock"]
    assert result.verdict == "FAIL"
    assert any("ensures" in f.message for f in result.exploration_findings)
    assert result.exploration_work
    assert any(
        row["stage"] == "coverage_cache_hit" and row["phase"] == "query:second"
        for row in result.exploration_work["stages"]
    )


def test_stock_reuses_exact_diagnostics_only(monkeypatch):
    from analint.validator import derived_proof

    # Exercise exact stock coverage after both symbolic and derived declines.
    monkeypatch.setattr(derived_proof, "cover_defects", lambda *a, **kw: None)
    action = Action(id="set", effect=[Set(Wallet.amount, 1)], post=[Wallet.amount == 0])
    model = Spec(id="wallet", name="Wallet", actions=[action])
    analysis = SliceAnalysis(model)
    run = FastRun(model.id, selected=False, routes={})
    first = [{Wallet: Wallet()}]
    other = [{Wallet: Wallet(unrelated=True)}]
    initial = run.cover(analysis, first, 20, {}, reuse_only=True)[id(action)]
    assert initial.findings
    initial.release_graph()
    reused = run.cover(analysis, other, 20, {}, reuse_only=True)[id(action)]
    assert reused is initial and reused.findings
    assert analysis.reused_diagnostics[analysis.roots_key(other), 20][0][1] is reused
    assert not analysis.symbolic
    capped = run.cover(analysis, first, 1, {}, reuse_only=True)[id(action)]
    assert capped.capped
    assert run.cover(analysis, other, 1, {}, reuse_only=True)[id(action)] is not capped
