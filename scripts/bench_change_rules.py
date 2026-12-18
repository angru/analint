"""Measure validation and grouped ensures checks on a growing integer domain."""

from statistics import median
from time import perf_counter
from typing import cast

from analint import Action, Add, AlwaysHolds, Entity, Field, If, Old, Spec
from analint.models.entity import FieldDescriptor
from analint.reporter.base import ValidationResult
from analint.validator.engine import validate_spec

STATES_BY_SPAN = {30_500: 245, 101_000: 809}


def ledger(span: int) -> Spec:
    lo, hi = -(span // 2), span // 2
    step = 125

    class Ledger(Entity):
        balance: int = Field(lo, ge=lo, le=hi)

    x = cast(FieldDescriptor, Ledger.balance)
    advance = Action(
        id="advance",
        pre=[x < hi],
        effect=[Add(x, step)],
        ensures=[
            x == Old(x) + step,
            # The positive part before the step, expressed in both states.
            Old(x - If(x < 0, x, 0)) == If(x <= step, 0, x - step),
        ],
    )
    # The union comes first so reuse must work regardless of query order.
    combined = AlwaysHolds(x <= hi, id="combined", given_any=[[Ledger()], [Ledger(balance=0)]])
    single = AlwaysHolds(x <= hi, id="single", given=[Ledger(balance=0)])
    return Spec(
        id="ledger",
        name="Ledger",
        actions=[advance],
        queries=[combined, single],
        explore_states=[x <= hi],
    )


def run(span: int) -> tuple[ValidationResult, float]:
    model = ledger(span)
    start = perf_counter()
    # The larger graph exceeds the stock budget, exposing accidental fallback.
    result = validate_spec(model, fast=True, max_states=512, explain_work=True)
    return result, (perf_counter() - start) * 1000


def main() -> None:
    print("### Change rules (median of 3 runs, ms)")
    print("| Balance span | Validation | Ensures |")
    print("| ---: | ---: | ---: |")
    for span in STATES_BY_SPAN:
        totals, checks = [], []
        for _ in range(3):
            result, elapsed = run(span)
            if result.verdict != "PASS":
                raise SystemExit(f"Ledger span {span} returned {result.verdict}")
            assert result.exploration_work is not None
            totals.append(elapsed)
            # Graph construction and solving are nested in change_rule.
            checks.append(
                sum(
                    row["elapsed_ms"]
                    for row in result.exploration_work["stages"]
                    if row["phase"] == "change_rules" and row["stage"] == "change_rule"
                )
            )
        print(f"| {span:,} | {median(totals):.2f} | {median(checks):.2f} |")


if __name__ == "__main__":
    main()
