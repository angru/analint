#!/usr/bin/env python
"""Issue #135: bounded witness search on a single integer balance.

Run with an existing Z3 executable: python scripts/trial_smt_bmc.py --solver z3
The benchmark prints JSON with both widths, stock/BDD outcomes, maximum and
witness depths, and wall time across solver calls. The encoding is specific to
this fixture. A replayed witness only establishes this Reachable property.

At a ceiling of one trillion cents, the BDD backend exceeds its finite
domain inference limit before allocating an arena. The reduced stock run
finds a two-edge witness. Solver timing includes subprocess startup and
model extraction. An unavailable solver yields no witness measurement.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass
from time import monotonic

from analint import Action, Add, Entity, Field, Reachable, Spec
from analint.backends.fast.graph import Graph
from analint.backends.fast.native import Unsupported, load
from analint.models.entity import all_fields
from analint.reporter.base import QueryStatus
from analint.validator.engine import validate_spec
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate

WIDE = 10**12
SMALL = 100
CREDIT_NAMES = ("credit_cent", "credit_bundle", "credit_batch")
Solver = Callable[[str, float], str]


@dataclass(frozen=True)
class BalanceTrial:
    ceiling: int

    @property
    def increments(self) -> tuple[int, ...]:
        return (1, 97, self.ceiling // 2)

    @property
    def goal(self) -> int:
        return self.ceiling // 2 + 1

    def model(self) -> tuple[Spec, Reachable, dict]:
        ceiling = self.ceiling

        class Wallet(Entity):
            balance: int = Field(0, ge=0, le=ceiling)

        balance = all_fields(Wallet)["balance"]
        actions = [
            Action(
                id=name,
                pre=[balance <= ceiling - amount],
                effect=[Add(balance, amount)],
            )
            for name, amount in zip(CREDIT_NAMES, self.increments, strict=True)
        ]
        query = Reachable(balance == self.goal, id="funded")
        spec = Spec(
            id="smt_balance_trial",
            name="Balance trial",
            entities=[Wallet],
            actions=actions,
            queries=[query],
        )
        return spec, query, {Wallet: Wallet()}

    def formula(self, depth: int) -> str:
        lines = ["(set-logic QF_LIA)", "(set-option :produce-models true)"]
        for index in range(depth + 1):
            lines.append(f"(declare-const b{index} Int)")
            lines.append(f"(assert (and (<= 0 b{index}) (<= b{index} {self.ceiling})))")
        lines.append("(assert (= b0 0))")
        for index in range(depth):
            lines.append(f"(declare-const a{index} Int)")
            edges = " ".join(
                f"(and (= a{index} {choice}) (<= b{index} {self.ceiling - amount}) "
                f"(= b{index + 1} (+ b{index} {amount})))"
                for choice, amount in enumerate(self.increments)
            )
            lines.append(f"(assert (or {edges}))")
        lines.append(f"(assert (= b{depth} {self.goal}))")
        return "\n".join(lines) + "\n(check-sat)\n"


@dataclass
class SearchResult:
    status: QueryStatus
    reason: str
    max_depth: int
    searched_depth: int
    search_seconds: float
    trace: list[str] | None = None
    witness_depth: int | None = None


def call_z3(executable: str, formula: str, timeout: float) -> str:
    return subprocess.run(
        [executable, "-in", "-smt2"],
        input=formula,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=True,
    ).stdout.strip()


def search(trial: BalanceTrial, max_depth: int, timeout: float, solve: Solver) -> SearchResult:
    spec, query, root = trial.model()
    started = monotonic()
    elapsed = 0.0
    depth = 0

    def result(reason: str, trace: list[str] | None = None) -> SearchResult:
        status = QueryStatus.INCONCLUSIVE if trace is None else QueryStatus.PASS
        return SearchResult(
            status, reason, max_depth, depth, elapsed, trace, None if trace is None else len(trace)
        )

    def ask(formula: str) -> str:
        nonlocal elapsed
        remaining = timeout - (monotonic() - started)
        if remaining <= 0:
            raise TimeoutError
        before = monotonic()
        try:
            return solve(formula, remaining)
        finally:
            elapsed += monotonic() - before

    try:
        for depth in range(max_depth + 1):
            formula = trial.formula(depth)
            answer = ask(formula)
            if answer == "unsat":
                continue
            if answer != "sat":
                return result("solver_unknown" if answer == "unknown" else "solver_output")
            choices = []
            if depth:
                names = " ".join(f"a{index}" for index in range(depth))
                model = ask(formula + f"(get-value ({names}))\n")
                pairs = re.findall(r"\(a(\d+)\s+([012])\)", model)
                if (
                    not model.startswith("sat\n")
                    or len(pairs) != depth
                    or {int(index) for index, _ in pairs} != set(range(depth))
                ):
                    return result("solver_output")
                choices = [
                    int(choice) for _, choice in sorted(pairs, key=lambda pair: int(pair[0]))
                ]
            context = root
            trace = []
            for choice in choices:
                action = spec.actions[choice]
                edge = step(spec, action, context)
                if edge.outcome != Outcome.ACCEPTED or edge.post_context is None or edge.findings:
                    return result("replay_failed")
                context = edge.post_context
                trace.append(action.id)
            if not evaluate(query.predicate, context):
                return result("replay_failed")
            return result("witness", trace)
    except (TimeoutError, subprocess.TimeoutExpired):
        return result("timeout")
    except OSError:
        return result("solver_unavailable")
    except subprocess.CalledProcessError:
        return result("solver_error")
    return result("depth_exhausted")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--solver", default="z3")
    parser.add_argument("--max-depth", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args()
    if args.max_depth < 0 or args.timeout <= 0:
        parser.error("depth must be nonnegative and timeout must be positive")

    def solve(formula: str, timeout: float) -> str:
        return call_z3(args.solver, formula, timeout)

    rows = []
    for ceiling in (WIDE, SMALL):
        trial = BalanceTrial(ceiling)
        spec, _, root = trial.model()
        reference = validate_spec(spec, max_states=ceiling + 1 if ceiling == SMALL else 2)
        [query] = reference.query_results
        bdd_reason = None
        if ceiling == WIDE:
            try:
                Graph(load(), spec, [root], [1])
            except Unsupported as exc:
                bdd_reason = str(exc)
        witness = search(trial, args.max_depth, args.timeout, solve)
        rows.append(
            {
                "ceiling": ceiling,
                "stock": {"status": query.status, "trace": query.trace},
                "bdd_reason": bdd_reason,
                "smt": asdict(witness),
                "stock_agrees": (
                    query.status == witness.status
                    and query.trace is not None
                    and witness.witness_depth == len(query.trace)
                    if ceiling == SMALL and witness.status == QueryStatus.PASS
                    else None
                ),
            }
        )
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
