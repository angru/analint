"""Soundness and differential checks for the isolated balance experiment."""

import shutil
import subprocess

import pytest
from scripts.trial_smt_bmc import SMALL, WIDE, BalanceTrial, call_z3, search

from analint.backends.fast.graph import Graph
from analint.backends.fast.native import Unsupported
from analint.reporter.base import QueryStatus
from analint.validator.engine import validate_spec


def test_wide_balance_exceeds_bdd_domain_limit():
    spec, _, root = BalanceTrial(WIDE).model()
    # Domain inference runs before the native arena is allocated.
    with pytest.raises(Unsupported, match="could not infer a small finite domain for balance"):
        Graph(None, spec, [root], [1])
    [stock] = validate_spec(spec, max_states=2).query_results
    assert stock.status == QueryStatus.INCONCLUSIVE


@pytest.mark.parametrize("ceiling", [SMALL, WIDE])
def test_witness_is_replayed_and_matches_stock_depth(ceiling):
    trial = BalanceTrial(ceiling)
    responses = iter(("unsat", "unsat", "sat", "sat\n((a1 2) (a0 0))"))
    result = search(trial, 4, 5, lambda *_: next(responses))
    assert result.status == QueryStatus.PASS
    assert result.trace == ["credit_cent", "credit_batch"]
    assert result.searched_depth == result.witness_depth == 2
    assert result.search_seconds >= 0
    if ceiling == SMALL:
        spec, _, _ = trial.model()
        [stock] = validate_spec(spec, max_states=SMALL + 1).query_results
        assert stock.status == result.status
        assert stock.trace == result.trace


@pytest.mark.parametrize(
    ("responses", "reason"),
    [
        (["unsat", "unsat", "unsat", "unsat"], "depth_exhausted"),
        (["unknown"], "solver_unknown"),
        (["unsat", "sat", "sat\n((a0 0))"], "replay_failed"),
        (["unsat", "unsat", "unsat", "sat", "sat\n((a0 2) (a1 2) (a2 2))"], "replay_failed"),
    ],
)
def test_inconclusive_without_a_replayed_witness(responses, reason):
    answers = iter(responses)
    result = search(BalanceTrial(WIDE), 3, 5, lambda *_: next(answers))
    assert result.status == QueryStatus.INCONCLUSIVE
    assert result.reason == reason
    assert result.trace is None and result.witness_depth is None


def test_solver_timeout_is_inconclusive():
    def timeout(*_args):
        raise subprocess.TimeoutExpired("z3", 5)

    result = search(BalanceTrial(WIDE), 4, 5, timeout)
    assert result.status == QueryStatus.INCONCLUSIVE
    assert result.reason == "timeout"
    assert result.trace is None


@pytest.mark.skipif(shutil.which("z3") is None, reason="Z3 executable unavailable")
@pytest.mark.parametrize("ceiling", [SMALL, WIDE])
def test_smt_encoding_with_z3(ceiling):
    trial = BalanceTrial(ceiling)

    def solve(formula: str, timeout: float) -> str:
        return call_z3("z3", formula, timeout)

    assert search(trial, 1, 5, solve).reason == "depth_exhausted"
    result = search(trial, 4, 5, solve)
    assert result.status == QueryStatus.PASS
    assert result.witness_depth == 2
    if ceiling == SMALL:
        spec, _, _ = trial.model()
        [stock] = validate_spec(spec, max_states=SMALL + 1).query_results
        assert stock.status == result.status
        assert stock.trace is not None
        assert len(stock.trace) == result.witness_depth
