"""Reproduce the independent randomized review with a bounded, deterministic CI corpus.

Compare proofs to unsliced exploration, then run the exact bound action once
from each reported pre-state. A later violation in the same graph is insufficient.
"""

import random
from enum import Enum

import pytest

from analint import (
    Absent,
    Action,
    Add,
    AlwaysHolds,
    And,
    BoolValue,
    Bound,
    Count,
    Create,
    Delete,
    Entity,
    Exists,
    Field,
    ForAll,
    If,
    Implies,
    In,
    Invariant,
    Lifecycle,
    Lookup,
    Not,
    Or,
    Param,
    Present,
    Scope,
    Set,
    Spec,
    Subtract,
    Sum,
    Unreachable,
)
from analint.models.scope import InstanceRef, context_key_label, is_present
from analint.validator.engine import validate_spec
from analint.validator.explorer import build_initial
from analint.validator.kernel import Outcome, step
from analint.validator.rule_checker import evaluate


class Stage(Enum):
    NEW = "new"
    MID = "mid"
    END = "end"


class Kind(Enum):
    A = "a"
    B = "b"


class Ledger(Entity):
    n: int = Field(0, ge=-3, le=4)
    m: int = Field(1, ge=-2, le=3, saturate=True)
    kind: Kind = Kind.A
    flag: bool = False


class Job(Entity):
    stage: Stage = Lifecycle(
        initial=Stage.NEW,
        transitions={Stage.NEW: [Stage.MID, Stage.END], Stage.MID: [Stage.END, Stage.NEW]},
        terminal=[Stage.END],
    )
    value: int = Field(0, ge=0, le=3)


class Item(Entity):
    quantity: int = Field(0, ge=0, le=2)
    active: bool = False


def _model(seed):
    rng = random.Random(seed)
    slots = Scope(Item, keys=["a", "b"], initially_present=rng.choice([True, False]))
    a, b = slots["a"], slots["b"]
    item = Bound("item", slots)
    n, m = Ledger.n, Ledger.m
    amount = Param("amount", rng.randint(-2, 0), rng.randint(1, 3))

    def number():
        return rng.choice(
            [
                n,
                m,
                Job.value,
                n + m,
                n * m,
                n - Job.value,
                n // rng.choice([-2, 2, 3]),
                n // m,
                Count(item, item.active),
                Sum(item, item.quantity),
                If(Present(a), a.quantity, 0),
                If(Ledger.flag, m, n),
                Lookup(Ledger.kind, {Kind.A: rng.randint(-2, 2), Kind.B: rng.randint(-2, 2)}),
            ]
        )

    def predicate():
        return rng.choice(
            [
                number() <= number(),
                number() != number(),
                Ledger.kind == rng.choice(list(Kind)),
                In(Job.stage, rng.sample(list(Stage), 2)),
                Present(rng.choice([a, b])),
                Exists(item, item.quantity > 0),
                ForAll(item, item.quantity <= 1),
                Ledger.flag == rng.choice([True, False]),
            ]
        )

    actions = [
        Action(
            id="move",
            params=[amount],
            pre=[amount >= -2, Or(predicate(), predicate())],
            effect=[Add(n, amount), Subtract(m, amount)],
        ),
        Action(
            id="advance", effect=[Set(Job.stage, rng.choice(list(Stage))), Set(Job.value, number())]
        ),
        Action(id="create", effect=[Create(a, quantity=rng.randrange(3), active=True)]),
        Action(id="delete", effect=[Delete(rng.choice([a, b]))]),
        Action(
            id="change",
            pre=[predicate()],
            effect=rng.choice(
                [
                    [Create(b, quantity=m)],
                    [Add(a.quantity, 1)],
                    [Set(b.active, True)],
                    [Set(Ledger.flag, BoolValue(predicate()))],
                    [Set(Ledger.kind, If(predicate(), Kind.A, Kind.B))],
                ]
            ),
        ),
        Action(
            id="compute",
            effect=[Set(n, number()), Set(m, number())],
            post=[predicate()] if rng.random() < 0.3 else [],
        ),
    ]
    roots = [
        [
            Ledger(n=rng.randint(-1, 2), m=rng.randint(0, 2), flag=rng.choice([True, False])),
            Job(stage=rng.choice([Stage.NEW, Stage.MID]), value=rng.randrange(2)),
        ]
        for _ in range(2)
    ]
    return Spec(
        id="sample",
        name="Sample",
        entities=[Ledger, Job, Item],
        scopes=[slots],
        actions=actions,
        invariants=[
            Invariant(predicate(), id="single"),
            Invariant(Implies(predicate(), predicate()), id="conditional"),
            Invariant(m >= rng.randint(-2, 1), id="minimum"),
        ],
        queries=[
            AlwaysHolds(predicate(), id="always"),
            Unreachable(predicate(), id="never"),
            AlwaysHolds(n <= rng.randint(1, 3), id="maximum"),
            Unreachable(And(predicate(), predicate()), id="multiple", given_any=roots),
        ],
    )


def _replay(spec, predicate, row, seed):
    (action,) = [a for a in spec.actions if a.id == row["action"]]
    keys = {context_key_label(k): k for k in (Ledger, Job, *spec.scopes[0])}
    fields = {label: {} for label in keys}
    for path, value in row["before"].items():
        label, _, name = path.rpartition(".")
        if name == "kind":
            value = Kind[value]
        elif name == "stage":
            value = Stage[value]
        fields[label][name] = value
    given = []
    for label, key in keys.items():
        values = fields[label]
        if isinstance(key, InstanceRef) and not values.pop("@present", bool(values)):
            given.append(Absent(key))
        else:
            given.append(key(**values))
    before, error = build_initial(spec, given)
    assert before is not None, (seed, error)
    assert evaluate(predicate, before), (seed, row)
    transition = step(spec, action, before)
    assert transition.outcome is Outcome.ACCEPTED, (seed, row)
    after = transition.post_context
    for path, want in row["after"].items():
        label, _, name = path.rpartition(".")
        key = keys[label]
        actual = is_present(after, key) if name == "@present" else getattr(after[key], name)
        assert (actual.name if isinstance(actual, Enum) else actual) == want, (seed, path, row)
    try:
        holds = evaluate(predicate, after)
    except ZeroDivisionError:
        # An undefined post-state predicate also fails the safety obligation.
        return
    assert not holds, (seed, row)


def test_randomized_stock_proofs_and_single_step_replay():
    pytest.importorskip("z3")
    proofs = steps = bound_steps = 0
    for seed in range(700001, 700081):
        spec = _model(seed)
        result = validate_spec(spec, sliced=False, fast=False, prove=True, max_states=60000)
        assert result.induction, (seed, result.structural_findings)
        checks = {f"query:{q.query_id}": q for q in result.query_results}
        checks.update({f"invariant:{i.invariant_id}": i for i in result.invariant_results})
        predicates = {f"invariant:{i.id}": i.expression for i in spec.invariants}
        predicates.update(
            {
                f"query:{q.id}": Not(q.predicate) if isinstance(q, Unreachable) else q.predicate
                for q in spec.queries
            }
        )
        assert predicates.keys() == result.induction["properties"].keys()
        for key, row in result.induction["properties"].items():
            if row["status"] == "proved":
                assert checks[key].status == "PASS", (seed, key)
                proofs += 1
            if "before" in row:
                _replay(spec, predicates[key], row, seed)
                steps += 1
                bound_steps += row["action"].startswith("move(")
    assert proofs > 30 and steps > 30 and bound_steps > 5, (proofs, steps, bound_steps)
