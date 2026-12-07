import pytest

from analint import Action, DeadActions, Entity, Field, Initial, Invariant, Lifecycle, Set, Spec
from analint.validator.engine import validate_spec
from analint.validator.slicing import SliceAnalysis


class CoverageState(Entity):
    mode: int = Field(default=0, values=[0, 1, 2, 3])


def coverage_spec(*, supplementary: bool, dead: bool) -> Spec:
    actions = [Action(id="canonical", pre=[CoverageState.mode == 1])]
    if supplementary:
        actions.append(Action(id="supplementary", pre=[CoverageState.mode == 2]))
    if dead:
        actions.append(Action(id="never", pre=[CoverageState.mode == 3]))
    return Spec(
        id="coverage",
        name="Coverage",
        actions=actions,
        initial=Initial(given=[CoverageState(mode=1)]),
        queries=[DeadActions(id="live", given_any=[[CoverageState(mode=2)]])],
    )


def test_fast_uses_only_canonical_graph_when_it_fires_every_action(monkeypatch, tmp_path):
    def unexpected_slice(self, action, initials=None):
        pytest.fail(f"unexpected per-action slice for {action.id}")

    monkeypatch.setattr(SliceAnalysis, "action_slice", unexpected_slice)
    spec = coverage_spec(supplementary=False, dead=False)
    spec.invariants.append(Invariant(CoverageState.mode >= 0, id="valid_mode"))
    [result] = validate_spec(
        spec, fast=True, lock_entry=tmp_path / "spec.py", write_lock=True
    ).query_results

    assert result.status == "PASS"
    assert result.backend == "bdd"
    assert [(attempt.engine, attempt.outcome) for attempt in result.attempts] == [
        ("bdd", "decided")
    ]
    assert result.states_explored == 1
    assert result.slice == {"per_action": False, "slices": 1}


@pytest.mark.parametrize(("fast", "sliced"), [(False, False), (False, True), (True, True)])
@pytest.mark.parametrize("dead", [False, True])
def test_action_can_fire_from_either_root_set(fast, sliced, dead):
    spec = coverage_spec(supplementary=True, dead=dead)
    [result] = validate_spec(spec, fast=fast, sliced=sliced).query_results

    assert result.status == ("FAIL" if dead else "PASS")
    if dead:
        [finding] = result.findings
        assert finding.message.endswith(": never")
    if fast:
        assert result.backend == "bdd"
        assert result.states_explored == 2 + dead
        assert result.slice == {"per_action": True, "slices": 2 + dead}


@pytest.mark.parametrize("fast", [False, True])
def test_supplementary_roots_keep_distinct_terminal_locks(fast):
    class Ticket(Entity):
        closed: bool = Lifecycle(initial=False, transitions={False: [True]}, terminal=[True])
        seen: bool = False

    action = Action(id="view", effect=[Set(Ticket.seen, True)])
    spec = Spec(
        id="tickets",
        name="Tickets",
        actions=[action],
        initial=Initial(given=[Ticket(closed=True)]),
        queries=[DeadActions(id="live", given_any=[[Ticket(closed=True)], [Ticket(closed=False)]])],
    )
    [result] = validate_spec(spec, fast=fast).query_results

    assert result.status == "PASS"
