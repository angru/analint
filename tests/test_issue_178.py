"""Regression coverage for sharing BDD work across change rules."""

from random import Random

import pytest

from analint import Action, Add, And, Entity, Field, Invariant, Old, Reachable, Set, Spec
from analint.backends.fast import check
from analint.backends.fast.native import Unsupported
from analint.reporter.base import Code
from analint.validator.engine import validate_spec


class Sample(Entity):
    done: bool = False
    first: bool = False
    second: bool = False


def sample_spec(*, split=True):
    preservation = [Sample.first == Old(Sample.first), Sample.second == Old(Sample.second)]
    finish = Action(
        id="finish",
        effect=[Set(Sample.done, True)],
        ensures=preservation if split else [And(*preservation)],
    )
    return Spec(
        id="sample",
        name="Change rule grouping",
        actions=[finish],
        invariants=[Invariant(Sample.done == Sample.done, id="valid")],
    )


@pytest.mark.parametrize("sliced", [True, False])
def test_preservation_repro_stock(sliced):
    assert validate_spec(sample_spec(), sliced=sliced).verdict == "PASS"


def test_split_preservation_shares_the_grouped_rules_graph_budget(monkeypatch):
    graphs = []
    init = check.Graph.__init__

    def record(self, library, spec, roots, numbers, variables=None, **kwargs):
        init(self, library, spec, roots, numbers, variables, **kwargs)
        graphs.append(None if variables is None else {name for _, name in variables})

    monkeypatch.setattr(check.Graph, "__init__", record)
    for split in (False, True):
        graphs.clear()
        result = validate_spec(sample_spec(split=split), fast=True)
        assert result.verdict == "PASS"
        assert result.invariant_results[0].backend == "bdd"
        assert graphs == [None, {"done", "first", "second"}]


def test_unsupported_shared_graph_retries_the_original_slices(monkeypatch):
    init = check.Graph.__init__
    attempted = []

    def reject_union(self, library, spec, roots, numbers, variables=None, **kwargs):
        if variables is not None:
            names = {name for _, name in variables}
            attempted.append(names)
            if {"first", "second"} <= names:
                raise Unsupported("test union only")
        init(self, library, spec, roots, numbers, variables, **kwargs)

    monkeypatch.setattr(check.Graph, "__init__", reject_union)
    result = validate_spec(sample_spec(), fast=True)
    assert result.verdict == "PASS"
    assert attempted == [{"done", "first", "second"}, {"done", "first"}, {"done", "second"}]
    assert all(f.code != Code.FAST_ENSURE_FALLBACK for f in result.model_findings)


def test_varying_roots_keep_distinct_rule_results():
    finish = Action(
        id="finish",
        effect=[Set(Sample.done, True)],
        ensures=[Old(Sample.first) == False, Old(Sample.second) == False],  # noqa: E712
    )
    spec = Spec(
        id="multi_root",
        name="Distinct roots",
        actions=[finish],
        queries=[
            Reachable(
                Sample.done == True,  # noqa: E712
                id="finish_from_every_root",
                given_any=[[], [Sample(first=True)], [Sample(second=True)]],
            )
        ],
    )
    stock = validate_spec(spec)
    fast = validate_spec(spec, fast=True)
    assert _change_findings(fast) == _change_findings(stock)
    messages = [f.message for f in _change_findings(fast)]
    assert len(messages) == 2
    assert "ensures #1" in messages[0] and "init #2" in messages[0]
    assert "ensures #2" in messages[1] and "init #3" in messages[1]


def _change_findings(result):
    return [f for f in result.exploration_findings if f.code == Code.ENSURE_VIOLATED]


class Progress(Entity):
    level: int = Field(0, ge=0, le=5)
    first: bool = False
    second: bool = False
    third: bool = False


def test_random_compatible_change_rules_match_stock():
    rng = Random(178)
    for _ in range(24):
        limit = rng.randint(1, 5)
        first, second = (rng.choice([True, False]) for _ in range(2))
        finish = Action(
            id="advance",
            pre=[Progress.level < limit],
            effect=[Add(Progress.level, 1)],
            ensures=[
                first == Old(Progress.first),
                second == Old(Progress.second),
                Progress.third == Old(Progress.third),
            ],
        )
        spec = Spec(
            id="random_rules",
            name="Random change rules",
            actions=[finish],
            queries=[Reachable(Progress.level == limit, id="finish")],
        )
        stock = validate_spec(spec)
        fast = validate_spec(spec, fast=True)
        assert fast.verdict == stock.verdict
        assert fast.query_results[0].backend == "bdd"
        assert fast.query_results[0].states_explored == stock.query_results[0].states_explored
        assert fast.query_results[0].trace == stock.query_results[0].trace
        assert _change_findings(fast) == _change_findings(stock)
