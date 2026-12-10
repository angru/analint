"""BDD inference for exact bounded integer grids."""

import pytest

from analint import Action, Add, Entity, If, In, Invariant, Reachable, Set, Spec
from analint.validator.engine import validate_spec

STEP = 125


class Ledger(Entity):
    balance: int = 0


def counter(cap, *invariants):
    return Spec(
        id="bounded-counter",
        name="Bounded counter",
        actions=[
            Action(
                id="credit",
                pre=[Ledger.balance <= cap - STEP],
                effect=[Add(Ledger.balance, STEP)],
            )
        ],
        invariants=list(invariants),
        explore_states=[Ledger.balance <= cap],
    )


@pytest.mark.parametrize("cap", [30_500, 63_875, 64_000, 101_000])
def test_counter_grid_matches_stock(cap, record_property):
    spec = counter(cap, Invariant(Ledger.balance <= cap, id="within_cap"))
    for stock in (validate_spec(spec, sliced=False), validate_spec(spec)):
        [invariant] = stock.invariant_results
        assert stock.verdict == invariant.status == "PASS"
        assert invariant.states_explored == cap // STEP + 1

    fast = validate_spec(spec, fast=True, explain_work=True)
    [invariant] = fast.invariant_results
    assert fast.verdict == invariant.status == "PASS"
    assert invariant.backend == "bdd"
    assert invariant.states_explored == cap // STEP + 1
    assert fast.exploration_work is not None
    timings = [
        row["elapsed_ms"]
        for row in fast.exploration_work["stages"]
        if row["stage"] == "domain_inference" and row["backend"] == "bdd"
    ]
    assert timings
    record_property("atoms", cap // STEP + 1)
    record_property("bdd_domain_inference_ms", sum(timings))


def test_grid_holes_and_last_reachable_value():
    cap = 64_000
    spec = counter(
        cap,
        Invariant(Ledger.balance != cap - 1, id="hole"),
        Invariant(Ledger.balance < cap, id="boundary"),
    )
    for fast, sliced in [(False, False), (False, True), (True, True)]:
        result = validate_spec(spec, fast=fast, sliced=sliced)
        assert result.verdict == "FAIL"
        assert {
            inv.invariant_id: (inv.status, inv.states_explored) for inv in result.invariant_results
        } == {"hole": ("PASS", 513), "boundary": ("FAIL", 513)}
        if fast:
            assert all(inv.backend == "bdd" for inv in result.invariant_results)


def test_oversize_grid_names_field_and_atom_limit():
    cap = 128_000
    spec = counter(cap, Invariant(Ledger.balance <= cap, id="within_cap"))
    result = validate_spec(spec, fast=True, max_states=1)

    [invariant] = result.invariant_results
    assert invariant.status == "INCONCLUSIVE"
    [bdd] = [attempt for attempt in invariant.attempts or [] if attempt.engine == "bdd"]
    assert bdd.reason is not None
    assert "balance" in bdd.reason
    assert "1,025 atoms exceeds the 1,024-atom limit" in bdd.reason


def test_state_limit_applies_to_the_selected_update_value():
    class Grid(Entity):
        x: int = 0
        y: int = 0
        snapshot: int = 0

    spec = Spec(
        id="limited-grid",
        name="Limited snapshot of a wider grid",
        actions=[
            Action(id="advance", pre=[Grid.x < 32], effect=[Add(Grid.x, 1), Add(Grid.y, 33)]),
            Action(
                id="capture",
                effect=[Set(Grid.snapshot, If(Grid.x > 0, Grid.x + Grid.y, 0))],
            ),
        ],
        explore_states=[In(Grid.snapshot, [0, 34])],
        queries=[Reachable(Grid.snapshot == 34, id="first_snapshot")],
    )
    [stock] = validate_spec(spec).query_results
    [fast] = validate_spec(spec, fast=True).query_results
    assert fast.status == stock.status == "PASS"
    assert fast.states_explored == stock.states_explored
    assert fast.trace == stock.trace == ["advance", "capture"]
    assert fast.backend == "bdd"
