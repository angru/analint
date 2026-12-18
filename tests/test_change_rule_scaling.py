"""Guard the amount of work in the timing benchmark across machines."""

import pytest
from scripts.bench_change_rules import STATES_BY_SPAN, run

from analint.backends.fast.native import BDD


@pytest.mark.parametrize(("span", "states"), STATES_BY_SPAN.items())
def test_change_rule_scaling(span, states):
    result, _ = run(span)
    assert result.verdict == "PASS"
    assert {q.query_id: (q.backend, q.states_explored) for q in result.query_results} == {
        "combined": ("bdd", states),
        "single": ("bdd", (states + 1) // 2),
    }

    work = result.exploration_work
    assert work is not None
    assert work["change_rule_fallbacks"] == []
    # Each root checks the two clauses together. The union needs no new proof.
    assert sorted(
        (group["root_source"], group["rules"]) for group in work["change_rule_groups"]
    ) == [("canonical", [1, 2]), ("query:single", [1, 2])]
    stages = [row for row in work["stages"] if row["phase"] == "change_rules"]
    assert sum(row["calls"] for row in stages if row["stage"] == "change_rule") == 2
    for stage in ("graph_build", "solve"):
        assert sum(row["calls"] for row in stages if row["stage"] == stage) <= 1


def test_wide_domain_avoids_cartesian_product(monkeypatch):
    # Raising the pair limit would also avoid fallback, but still intersect
    # all 809 × 405 operand guards. Count intersections across the whole run
    # with room for unrelated graph work (currently about 62k calls total).
    calls = 0
    both = BDD.both

    def counted(self, left, right):
        nonlocal calls
        calls += 1
        return both(self, left, right)

    monkeypatch.setattr(BDD, "both", counted)
    result, _ = run(101_000)
    assert result.verdict == "PASS"
    assert 0 < calls < 150_000
