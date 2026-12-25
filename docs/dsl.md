# DSL reference

Import public declarations from `analint`. The
[first-spec tutorial](getting-started.md) is a complete runnable model; snippets
below illustrate individual declarations and may refer to names defined there
or in the linked examples.

## Migrating to 0.19.1

Specifications and route locks work unchanged. Use 0.19.1 instead of 0.19.0 for
`check --base REV --full` on a large specification: the default deadline is now
60 seconds, and a review takes about two ordinary checks. Allow more on a slow
machine, for example `--deadline 300`. Refresh a local copy of the agent skill:
it now explains how to act on an open review.

## Migrating to 0.19.0

Existing specifications and 0.17.x route locks work unchanged. Try
[`check --base main --full`](cli.md#full-change-review) before merging a change:
it lists changed and removed rules and checks, including those that no current
check noticed. It runs the Python code of the base revision, so use it only on
a repository you trust. Large specifications need more than the default five
seconds, for example `--deadline 120`. Refresh a local copy of the agent skill
to pick up the new final check.

## Migrating to 0.18.0

Existing specifications and 0.17.x route locks work unchanged. Use
[`check --base main`](cli.md#actions-that-never-fired) to focus
`never_fired` notes on affected actions. This option leaves the requested
checks and verdict unchanged. Omit it to see all coverage notes.
If you keep a local copy of the agent skill, refresh it to pick up the
[changed checks guidance](agents.md#finish-with-evidence).

## Migrating to 0.17.3

Existing specifications and 0.17.x route locks work unchanged. A query
can retry its decision with the completed reachable states under the
original deadline. If a focused `DeadActions` check with `given_any` now
passes, look in `model_findings` for violations of unselected invariants.
Select the invariant with another `--only` to include it in the verdict.
See [selection and diagnostic scope](cli.md#selecting-checks-over-one-model).

## Migrating to 0.17.2

Existing specifications and 0.17.x route locks work unchanged.
With [`check --prove`](cli.md#inductive-safety-proofs), each safety query
uses its declared starts or the canonical defaults. Invariants still cover
all supplementary starts. Review any new proofs before updating the lock
with `check --fast --prove`. Focused `DeadActions` checks can now reuse
completed proofs for canonical starts.

## Migrating to 0.17.1

Specifications and route locks from 0.17.0 work unchanged. The native BDD
engine releases large tables directly on macOS. The first run after upgrading
rebuilds the native library. If your runner uses a prewarmed native cache,
prepare it again before running checks in a restricted environment.
See the [0.17.0 notes](#migrating-to-0170) if upgrading from an earlier release.

## Migrating to 0.17.0

Existing declarations and locks work unchanged. Install `analint[smt]` and
try [`check --prove`](cli.md#inductive-safety-proofs) for an extra safety
check. Upgrade all readers before committing a lock from `--fast --prove`.
Version 0.16.0 rejects the new `[proofs]` section with `--locked`.
Review `induction.lost` separately even when validation passes.

[`mutate --base`](cli.md#mutate) selects changed items within shared literal
lists more precisely. Inspect `statement_review` and `loop_review` for changes
outside the declaration graph.

## Migrating to 0.16.0

Existing specifications and engine locks work unchanged. After a rule change,
try [`analint mutate --base main`](cli.md#mutate) to review example coverage.
The command is experimental. Keep `check` as the CI gate.

When a `--what-if` file fails to load, `check --only` now reports the load
error first and exits with code 3. An unknown check ID in a valid model still
returns code 2.

## Migrating to 0.15.1

Rerun checks with multiple initial states and terminal lifecycles. Earlier
versions could miss a violation when a terminal state came first. Review
invariants that start with `Present` and then read the same slot. Use
`Implies` only if absence really is allowed. Existing syntax is unchanged.
See [exploration limits](cli.md#exploration-limits) for reporting changes.

## Migrating to 0.15.0

Existing specifications and engine locks work unchanged. JSON consumers
should accept an optional [`never_fired` field](cli.md#actions-that-never-fired)
on passing invariants and queries. The field groups action IDs by starting
states. It leaves the verdict and `--strict` behavior unchanged.

`refs` and `impact` can now show additional dependencies through simple
module-level `for` loops. Refresh any saved source reports and the
[agent skill](agents.md#agent-skill-recommended) used for review.

## Migrating to 0.14.1

Existing specifications and route locks work unchanged. Check the
[shared example hints](cli.md#shared-constants-in-examples) for thresholds
supplied by field defaults or used in emitted events. These hints leave
the verdict unchanged, including under `--strict`.

The optional `analint[mcp]` extra requires the Python MCP SDK 2.x. Update
any 1.x pin before upgrading and refresh your environment's lock file.

## Migrating to 0.14.0

No DSL changes are required. Rerun checks that use flags, especially when
a flag can take a third value or a guard can short-circuit an expression.
Slicing now preserves more transitions in these cases. Check changed
verdicts against `check --no-fast --no-slice` on a small model.
Use [`refs --actions`](cli.md#trace-a-rule-to-registered-actions-and-examples)
on a trusted specification to find the actions and examples linked to a rule.

## Migrating to 0.13.0

Existing specifications and route locks work unchanged. The
[`impact` report](cli.md#impact) adds `loop_review` for changes to
module-level loops. Clients that validate a closed list of report fields
should allow the new field. Review generated cases against the saved
inventory from before the edit. Shared example hints cover more expressions
and remain informational under `--strict`.

## Migrating to 0.12.0

Existing declarations and route locks work unchanged. On POSIX, use the
[optional time limits](cli.md#limit-elapsed-time) to bound a check. When a
limit interrupts validation, read `interruption` in the JSON report for the
active check and pending work. Exit code 4 means the result is inconclusive.
A failure found before the limit still takes precedence.

## Migrating to 0.11.1

Existing specifications keep explicit membership. A standalone `--what-if`
file now includes checks in lists and tuples. Give each check an explicit
`id=` or a module-level name. Rerun older hypotheses to catch checks that
previously went unreported. The DSL and lock format are unchanged.

## Migrating to 0.11.0

Existing DSL declarations work unchanged.

- CLI and MCP `refs` still prioritize model targets. A plain name without
  a model match can now return [source references](cli.md#find-a-shared-rule-in-python-source)
  with schema `analint.source_refs/v1`. Consumers that require model membership
  should check for `analint.refs/v1`.
- [`impact`](cli.md#impact) also follows explicit package-qualified imports
  and sibling imports from standalone entries. Review any newly visible paths.
- Flows containing only `Assert` steps check their initial snapshots without
  an empty-flow warning. A flow with zero steps still triggers that warning.

## Migrating to 0.10.0

No DSL changes are needed. Python source checks can now include two
informational codes in `structural`. Look for `model.shared_example_boundary`
and `model.shared_example_constant` when reviewing
[shared constants in examples](cli.md#shared-constants-in-examples).
Both leave the verdict unchanged, including under `--strict`.

## Migrating to 0.9.0

- Update compact JSON consumers to read `analint.check.compact/v2`.
  [Compact reports](cli.md#compact-findings) summarize large inventories in
  `selection.counts`. For complete ID lists, omit `--compact` in the CLI or
  set `compact=False` in Python and MCP. Full reports retain `analint.check/v1`.
- Model declarations are unchanged. Use
  [`--explain-invariants`](cli.md#invariants-in-scenarios-and-flows)
  to see which checks run on a partial example.

## Migrating to 0.8.0

- Replace `analint affects TARGET` with [`analint refs TARGET`](cli.md#refs)
  and rename the MCP tool call to `refs`. The old name has been removed.
- Read `analint.refs/v1` reports. For fields, use `related_scenarios` in
  place of `scenarios`. Use `scenario_assertions` and `flow_assertions` to
  find checks that reference the field in an assertion. Unknown fields and
  ambiguous targets now return an error.
- Check IDs must be unique across scenarios, flows, queries and invariants
  when used without a prefix. If a scenario shares an ID with a flow, use
  `--only flow:ID` or `--only scenario:ID`. Existing `--check` and
  `--scenario` options remain available.

## Migrating to 0.7.0

- Update JSON consumers to expect `backend: "bdd"` for BDD results. The
  previous value was `"fast"`. Portfolio results also report ordered engine
  `attempts`.
- `analint check --fast` writes learned engine routes to `analint.lock` beside
  the spec entry point. Commit the lockfile to share routes. A plain
  `analint check` with a lockfile tries the recorded engines first.
  Runs with `--engine`, `--profile`, or `--max-states` leave the lockfile
  read-only. Use `--locked` in CI to require current routes.
- Install `analint[smt]` to enable the Z3-backed SMT-BMC engine.
  See [engine routing](cli.md#choosing-verification-engines) for configuration.

## Migrating to 0.6.0

- An `Expect.FAIL` scenario now fails with an evaluation error if its `given`
  omits an entity needed to evaluate a precondition. To test a refusal, supply
  the required entity snapshot and choose values that make the precondition
  false. (#144)
- Entity classes may no longer define or inherit custom copy or state hooks,
  such as `__copy__` or `__getstate__`. Remove those hooks from entity classes
  and their base classes. Move custom serialization outside the entity class.
  (#139)

## Migrating to 0.5.0

- Invariants check reachable states. Exploration continues through invariant
  violations, including at initial states. A model can report a failed invariant
  alongside a passing reachability query.
- `Reachable` passes when every admissible root has a concrete witness path.
  Any observed goal-predicate evaluation error is reported as a
  `query.evaluation_error` warning. Use `--strict` to fail on these warnings.
- A positive `Present(slot)` conjunct at the top level of `Action.pre`, including
  within a top-level `And`, guards reads of that slot throughout `pre` regardless
  of order. Targeting the slot with `Set`, `Add`, `Subtract`, or `Delete` provides
  the same guard. An absent guarded slot rejects the action before execution,
  so `Expect.FAIL` can verify the rejection.
- Parameterized action `where=` filters reject state-dependent field reads.
  Move conditions that need runtime field values to `pre=`.
- Move guards used only to bound exploration to `Action.explore_pre` for one
  action's source states or `Spec.explore_states` for the whole graph. Scenarios
  and flows ignore both exploration limits. Keep business conditions in `pre`.

When upgrading from 0.2.0 or earlier, also review the
[earlier migration notes](#migrating-to-030).

## Migrating to 0.3.0

The 0.3.0 `analint.check/v1` report is not fully backward-compatible with
0.2.0. Required keys and field types are unchanged. Update consumers that
rely on the previous sliced-report behavior:

- Accept an absent `slice` on projection-decided results.
- Treat `states_explored` as a reported graph count. It can count a smaller
  proof graph. Use `model.relation` and `model.attempts` to identify the proof
  and its graph counts.
- Accept `selected_slices_from_verification_roots` in `model_coverage.scope`
  for sliced selections. Read `selection.covered_actions` and
  `selection.unassessed_actions` before comparing coverage.
- Expect sliced selections to omit unrelated transition defects from
  `model_findings`. Keep using `verdict` for the run outcome.

See the [selection contract](cli.md#selecting-checks-over-one-model).

## Migrating to 0.2.0

When upgrading from 0.1.0, review these changes before comparing old results.

- Queries whose `max_states` is omitted or `None` now inherit `Spec.max_states`.
  An explicit query budget still takes precedence over the spec, and an invocation
  override takes precedence over both. Set `max_states=10_000` on a query to keep
  the previous independent default. A changed budget can change whether a check
  completes; INCONCLUSIVE is still not a proof.
- `saturate=True` now enforces `values` and exclusive `gt`/`lt` constraints after
  clamping. Models that previously relied on those constraints being skipped can
  report transition defects. The new `saturate="low"` and `saturate="high"` modes
  clamp only the selected inclusive bound and keep other constraints hard.
- Multi-root `Reachable` requires a path from every admissible root. A witness
  from only one root no longer proves the query. Invalid roots remain blocking
  failures; their diagnostics now explain why exploration did not expand them.
- Native checks support composing `Lookup` and `//`. TLC supports a narrower,
  provable integer domain: it refuses `Lookup(...) // n`, division of a field
  written by `Lookup`, and dynamic divisors. Unsupported exports remain
  INCONCLUSIVE instead of approximating the expression.

The older [0.1.0 migration notes](#migrating-to-010) still apply when upgrading
from 0.0.x. Stable check ids and CLI exit codes are unchanged.

## Migrating to 0.1.0

When upgrading from 0.0.x, review these changes to the verification contract.

- Operand literals are limited to `None`, `bool`, `int`, `float`, `str`, `Enum`
  and instance references. Declared `Entity` classes remain valid identities in
  parameter filters. Opaque Python objects are structural errors, including
  `Decimal` and `date` values that previously worked in native comparisons.
  Convert both literals and model field values consistently: for example,
  represent fixed-precision amounts as integer minor units with explicit rounding
  at the input boundary, and calendar dates as integer day ordinals or an explicit
  finite enum. Do not replace exact decimal arithmetic with floats indiscriminately.
  Define finite bounds for explored numeric domains. These are modeling choices;
  the checker does not convert values automatically.
- Use `And`, `Or` and `Not` for symbolic expressions. Replace Python `and`/`or`/`not`
  and chained comparisons such as `0 <= Account.balance <= 100` with
  `And(0 <= Account.balance, Account.balance <= 100)`. Boolean conversion now raises
  instead of silently losing part of a condition.
- Selected checks put unrelated defects encountered during exploration in
  `model_findings`, outside the selected verdict. **0.3.0:** sliced
  selections list actions outside action coverage in `selection.unassessed_actions`.
  Read `model_coverage` for the bounds on coverage.
- Handle INCONCLUSIVE (CLI exit 4), including when excluded event-subscriber
  actions prevent a proof. Do not infer success from an absence of counterexamples.
- TLC can find a transition defect while the target property stays INCONCLUSIVE.
  The overall check can still FAIL (exit 1). Property and aggregate sections may
  repeat that defect for attribution; their counts are not a unique-defect total.

## State: Entity and Field

Subclass `Entity` and annotate fields. An instance carries values; a class-level
field is an expression used in predicates and effects.

Entities are plain data. Declared effects specify state changes. A spec is
invalid if an entity defines or inherits custom copy, serialization, or state
hooks such as `__copy__`, `__deepcopy__`, `__reduce__`, `__getstate__`,
or `__setattr__`. Custom instance layouts declared with `__slots__` also
produce a structural error.

```python
from analint import Entity, Field


class Wallet(Entity):
    balance: int = Field(0, ge=0, le=5)


Wallet(balance=3)       # concrete snapshot
Wallet.balance >= 1    # predicate, evaluated against a state later
```

Fields without defaults are required in snapshots. Unknown, missing required or
constraint-violating values are rejected at construction.

| Field option | Meaning |
| --- | --- |
| `Field(default, ge=..., gt=..., le=..., lt=...)` | Numeric constraints, checked on snapshots and transitions |
| `Field(default, values=[...])` | Explicit finite scalar domain |
| `Field(default, ge=..., le=..., saturate=True)` | Clamp numeric effects at both bounds |
| `Field(default, ge=..., le=..., saturate="low" / "high")` | Clamp only the selected bound; other constraints remain hard |
| `Lifecycle(...)` as a field default | Initial value, allowed edges and terminal states for a state field |

Booleans, enums, lifecycle states, bounded integers and explicit value domains
can supply finite choices to `Initial`. Numeric bounds define the abstraction:
use thresholds deliberately, especially with saturation.

## Predicates and expressions

Comparisons `==`, `!=`, `<`, `<=`, `>` and `>=` build predicate values. Fields and
arithmetic expressions support `+`, `-` and `*`. Name expressions and predicates
to reuse them; they are data, not callbacks.

```python
from analint import And, Implies, In, IsNotNull, IsNull, Not, Or

can_pay = And(Wallet.balance >= Order.total, Order.total > 0)
remaining = Wallet.balance - Order.total
```

Use `And(...)`, `Or(...)`, `Not(...)` and `Implies(a, b)`, rather than Python
`and`, `or`, `not` or chained comparisons. `In(field, values)`, `IsNull(field)`
and `IsNotNull(field)` cover membership and null checks. Boolean fields can
appear directly in predicate positions, such as `pre=[Client.active]`.

`And`, `Or`, `Not` and `Implies` accept literal `True` and `False` operands.
For example, `Or(Not(Market.closed), False)` uses a constant for one arm of a
reusable condition. Operands still short-circuit in order, and any evaluation
error in a reached operand is reported.

## Invariant

`Invariant(predicate, id="", label="")` describes a state relationship.

```python
from analint import Implies, Invariant

resolved_leaves_no_open_ticket = Invariant(
    Implies(Ticket.status != Status.NEW, Queue.open_tickets == 0),
    label="Resolving the only ticket clears the queue counter",
)
```

Listed invariants are automatically verified from the canonical roots and
checked before and after scenario/flow actions where applicable. Unguarded reads
of a missing instance make an invariant inapplicable to that snapshot. Quantified
reads follow present scope members. Keep one-field constraints in `Field`;
use invariants for relationships between fields or entities.

**0.1.0:** symbolic predicates, fields and arithmetic expressions reject
Python truth-value conversion with a `TypeError`. Use `And`/`Or`/`Not`, and
write `And(0 <= Account.balance, Account.balance <= 100)` instead of a chained
comparison. This prevents Python from silently discarding part of a condition.

## Action and effects

`Action(pre=[...], effect=[...], post=[...], ensures=[...], emits=[...])` declares a transition.
Its optional `explore_pre=[...]` adds exploration-only source predicates.
Metadata includes `id`, `name`, `description` and `tags`.

```python
from analint import Action, Set, Subtract

pay = Action(
    pre=[Wallet.balance >= Order.total],
    effect=[
        Subtract(Wallet.balance, Order.total),
        Set(Order.paid, True),
    ],
    post=[Order.paid],
)
```

| Effect | Meaning |
| --- | --- |
| `Set(field, value_or_expression)` | The field has this value in the next state |
| `Add(field, amount)` / `Subtract(field, amount)` | Arithmetic forms of `Set` |
| `Create(ref, **fields)` | An absent scoped slot becomes present; omitted fields take defaults |
| `Delete(ref)` | A present scoped slot becomes absent |

Effects are **simultaneous**: every right-hand side reads the pre-state, so list
order cannot express a sequence. Two writes to one field are invalid. A slot
cannot be created/deleted and also written by another effect in the same action.
Use multiple actions in a flow when intermediate states matter.

### Sibling action enabledness

`Enabled(action, **params)` is a state predicate. It holds when a registered
action can take a business transition from the state being checked. It checks
the preconditions and terminal locks, evaluates simultaneous effects, and uses
the resulting state for field constraints, lifecycle edges, postconditions and
event payloads. A false postcondition makes the predicate false and still
produces a defect if verification executes that transition. Evaluation errors
remain errors. The predicate leaves the state and accumulated events intact.

Applicability uses the probe's field reads, including those from candidate
bindings, conditional effects, postconditions, lifecycle checks and event
payloads. For example, a scenario that omits an entity read by the probe
skips an invariant that uses it, just as it skips an invariant that reads the
entity directly. A fixture with all required inputs still checks the invariant.

For an action family, each omitted parameter ranges over its finite domain.
At least one binding admitted by the family's `where` must accept. A supplied
parameter can be a domain value or a DSL expression evaluated in the current
state. Unknown parameter names and out-of-domain literals are validation
errors. An expression with no matching admitted binding makes the predicate
false. Pass `action.bind(...)` to check a single concrete instance.

```python
from analint import AlwaysHolds, Enabled, Implies

same_withdrawal_hold = AlwaysHolds(
    Implies(
        Enabled(transfer_converted),
        Enabled(transfer_plain, amount=Quote.debited_usd),
    )
)
```

This checks that the converted path is available only when the plain path
accepts the same amount. Use `Enabled` in invariants, queries, scenario and flow
assertions, or action predicates. In an `ensures` rule,
`Old(Enabled(action))` checks the source state. The probe ignores
`explore_pre`, `Spec.explore_states`, and the tested action's `ensures` rules.
References must be acyclic. This version supports actions with singleton
effect targets. Actions with scoped effect targets or custom event constructors
produce validation errors.

### Change rules

Use `ensures` to check a property of each accepted execution of an action.
Ordinary reads use the final state after effects and field saturation.
`Old(expr)` evaluates the entire expression in the pre-state. It is valid
only inside `ensures`.

```python
from analint import Action, Add, Old, Subtract

total = Wallet.balance + Peer.balance
transfer = Action(
    pre=[Wallet.balance >= 1],
    effect=[Subtract(Wallet.balance, 1), Add(Peer.balance, 1)],
    ensures=[total == Old(total)],
)
```

A false `post` prevents the transition. A false `ensures` rule reports a
violation and leaves the transition available to flows and queries. Each
rule is evaluated independently in its own list entry.

For scoped slots, `Present(slot)` tests post-state presence and
`Old(Present(slot))` tests pre-state presence. A created slot exposes its
fields in the post-state and a deleted slot exposes them through `Old`.
An evaluated read of an absent slot is an error. Use a short-circuit guard
such as `Implies(Old(Present(slot)), Old(slot.balance) >= 0)` when the slot may
have been absent.

## Lifecycle

Declare a lifecycle inline as a field default:

```python
from analint import Lifecycle

status: Status = Lifecycle(
    initial=Status.NEW,
    transitions={
        Status.NEW: [Status.RESOLVED],
        Status.RESOLVED: [Status.ARCHIVED],
    },
    terminal=[Status.ARCHIVED],
)
```

Effects that change the field must follow a declared edge. `terminal` freezes
the **whole entity**, including its other fields and deletion. Missing outgoing
edges do not implicitly declare a terminal state. A declared edge out of a
terminal state is a structural error.

When canonical roots are available, `check` warns if a scenario fixture's
lifecycle value lies outside the declared paths from all admitted canonical
root values for that entity or scope slot. A slot absent from every root has
no seed for this warning. The scenario still runs from its own snapshots.

## Scope, presence and instance references

A `Scope(EntityClass, keys=[...])` allocates a fixed finite universe. Indexing
returns an `InstanceRef`; `ref.field` addresses a particular instance and
`ref(field=value)` creates its snapshot.

```python
from analint import Absent, Present, Scope

wallets = Scope(Wallet, keys=["alice", "bob"])
alice = wallets["alice"]
bob = wallets["bob"]

alice_has_funds = alice.balance > 0
alice_exists = Present(alice)
# Snapshot entries: alice(balance=3), Absent(bob)
```

Use instance fields rather than ambiguous `Wallet.balance` once Wallet is scoped.
Only one scope per entity type is supported. `Absent(ref)` marks a slot absent;
`Present(ref_or_bound_or_param)` tests membership. Scenarios/flows omit slots as
absent, while exploration defaults them to present unless overridden.

Ordinary field reads and writes need a present slot. `Create` requires absence,
`Delete` requires presence; a mismatch rejects the action before effects. Keys
never grow dynamically.

In `Action.pre`, the top-level precondition list is a conjunction for presence:
a positive `Present(ref)` conjunct anywhere in `pre` (including top-level
`And(...)`), or targeting `ref` with `Set`, `Add`, `Subtract` or `Delete` in
`effect`, guarantees `ref` is present for its reads across `pre`. `Create` does
not imply pre-state presence, `Present` under `Not` or `Or` guards nothing on
its own, and `Implies` / quantifiers retain their local short-circuit rules.
Other unguarded reads of a scoped slot emit a structural warning and raise an
evaluation error when the slot is absent. In invariants and queries, guard
possibly absent reads explicitly. Put the guard before the read.

- `And(Present(ref), ref.field == value)` requires the slot to exist and
  contain the expected value. Deleting it violates the invariant.
- `Implies(Present(ref), ref.field == value)` checks the value only when
  the slot exists. An absent slot satisfies this condition.

An unguarded invariant such as `Invariant(ref.field == value)` still skips
absent slots. When no explored state allows evaluation, the check reports
`NOT_CHECKED` and JSON includes `states_inapplicable` for that exploration.

### Declared keys and initial presence

The following APIs are available **since 0.0.4**.

`Key(ref_or_param_or_bound)` is a value expression returning the slot's declared
key, with its original type. It accepts an `InstanceRef`, a `Param` whose entire
domain consists of instance references, or a quantified `Bound`. Values may be
`None`, booleans, integers, finite floats, strings or Enum members. Other hashable
scope keys remain supported as identities but cannot be used with `Key`.
Identity is independent of presence: `Key(ref)` works for an absent slot and
reads no state. A `Bound` needs an enclosing quantifier/aggregate; an instance
`Param` is substituted during action expansion. Static `Action.where` filters
can compare keys. There is no automatic conversion between a scope key and a
foreign-key field: use the same domain values, such as Enum members, in both.

`Scope(..., initially_present=False)` makes omitted slots absent when building
canonical and query roots. The default is `True`, preserving existing models.
Explicit `ref(...)` and `Absent(ref)` snapshots override the policy. Each
query-owned `given`, `given_any` world or `Initial` is built independently from
the scope defaults and its own snapshots; it does not merge canonical snapshots.
Queries without their own source inherit the canonical worlds. Scenarios and
flows continue to treat omitted slots as absent regardless of this policy.
Varying a field of an absent slot remains an error; supply a present snapshot
before including that field in `Initial.vary`.

This complete example starts with an empty scope, then records an absent slot's
identity as the owner of a created slot:

```python title="scope-identity-spec.py"
from analint import (
    Absent, Action, And, Bound, Create, Delete, Entity, ForAll, In,
    Invariant, Key, Not, Present, Reachable, Scenario, Scope, Spec,
)


class Item(Entity):
    owner: str = "none"


slots = Scope(Item, keys=["a", "b"], initially_present=False)
a, b = slots["a"], slots["b"]
x = Bound("x", slots)

create = Action(effect=[Create(b, owner=Key(a))])
delete = Action(effect=[Delete(b)])
safe = Invariant(ForAll(x, In(x.owner, ["none", Key(a)])))
query = Reachable(And(Present(b), b.owner == Key(a)))

created = Scenario(
    name="Create with the declared owner", action=create, given=[Absent(b)],
    then=[Present(b), b.owner == "a"],
)
deleted = Scenario(
    name="Delete an owned slot", action=delete, given=[b(owner="a")],
    then=[Not(Present(b))],
)

spec = Spec(
    id="scope-identity", name="Declared identity and empty initial scope",
    actions=[create, delete], invariants=[safe], queries=[query],
    scenarios=[created, deleted],
)
```

`check` proves the invariant and reaches the query through `create`; the complete
graph contains two states. `trace query` shows `Item['b'].owner` becoming `"a"`.
The exploration/trace JSON schemas keep their existing scalar representation
(Enum values use `Type.MEMBER`); model views add `initially_present` to scope
metadata. TLC exports keys through its existing literal encoding. Unsupported
values such as floating-point keys cause an explicit export refusal and leave
the check INCONCLUSIVE; they are never approximated.

## Param: finite action families

`Param(name, *domain)` accepts explicit values, entity classes, enums, booleans
or a scope. `Param(name, ge=N, le=M)` declares an inclusive integer range.

```python
from analint import Action, Add, Param, Subtract

src = Param("src", wallets)
dst = Param("dst", wallets)

transfer = Action(
    params=[src, dst],
    where=[src != dst],
    pre=[src.balance >= 1, dst.balance < 5],
    effect=[Subtract(src.balance, 1), Add(dst.balance, 1)],
)

alice_pays_bob = transfer.bind(src=alice, dst=bob)
```

The declaration expands into ordinary bound actions when the Spec is built.
`where` filters static parameter combinations; state-dependent conditions,
including `Present`, belong in `pre`. List the family on `Spec.actions`.
`Param` and parameter fields support `+`, `-`, `*` (including reflected forms)
and all six comparisons directly; `p + 0` wrappers are unnecessary. Use
`.bind(...)` to select the concrete action for a scenario or flow. Do not generate
model elements with Python factory loops; finite families belong in `Param`.

**0.1.0:** binding refreshes the concrete action from the current family
declaration, including nested guard/effect/payload edits. Rebinding the same
family and arguments preserves the action's identity so existing scenario and
flow references still match Spec expansion. Those references see the refreshed
contents; this is not an immutable model snapshot. Copied families own separate
binding memos. Rebinding preserves established action IDs and family labels.
A bound action's ID comes from its family ID and parameter values, even when
the loader infers the family ID after `.bind(...)` runs. Traces, diagnostics,
and `show action` identify `alice_pays_bob` by its `transfer(...)` binding ID.
A scenario for that binding covers the family. A discarded family no longer
leaves its memo in a global store.
Refresh happens on `.bind(...)` or a new family expansion, not automatically when
an existing Spec is validated. Rebuild the Spec after changing parameter domains,
`where`, or referenced model elements so membership/reference closure is current.
Do not edit declarations during an active verification run.

## Bound, quantifiers and aggregates

`Bound(name, scope)` binds a variable over present instances of that scope.

```python
from analint import Bound, Count, Exists, ForAll, Max, Min, Sum

wallet = Bound("wallet", wallets)
all_nonnegative = ForAll(wallet, wallet.balance >= 0)
someone_has_funds = Exists(wallet, wallet.balance > 0)
funded_count = Count(wallet, wallet.balance > 0)
total_balance = Sum(wallet, wallet.balance)
```

`ForAll` and `Exists` are predicates. `Count`, `Sum`, `Min` and `Max` are arithmetic
expressions usable in comparisons or effect right-hand sides. A bound field must
occur within its quantifier/aggregate, or in the supported `Initial.vary` position.

| Empty present set | Result |
| --- | --- |
| `ForAll` | `True` |
| `Exists` | `False` |
| `Count`, `Sum` | `0` |
| `Min`, `Max` | Evaluation error |

## Initial

`Initial(vary=[...], where=[...], given=[...], max_candidates=10000)` enumerates
admissible roots. `given` fixes values, and `where` filters combinations with
ordinary predicates and aggregates.

**Since 0.0.4:** `vary` can be omitted or empty. `Initial(given=[...])` starts
with one candidate built from defaults plus the supplied snapshots, then applies
`where`. `Initial()` uses the defaults alone. A rejected candidate leaves no roots
and fails validation; an evaluation error also fails. Versions before 0.0.4 require at least one varying field.

```python
from analint import Initial

starting_balances = Initial(
    vary=[alice.balance],
    where=[alice.balance >= 1],
    given=[bob(balance=0)],
)
```

Attach it to `Spec.initial` for canonical verification or to a query's `initial`
for that query only. Candidate overflow and evaluation errors fail rather than
silently removing combinations. See [initial states](concepts.md#initial-states-and-domains).

### Fixed-root example

Save this complete source as `spec.py` with analint 0.0.4 or newer installed and run
`analint check .`. Both slots start absent; creating one increments the counter.
The required Limit value comes from `given`. An independent noise action shows
why property slices can be smaller than `analint explore .`'s whole-model graph.
`already_created` supplies its own fixed root and needs no action to find a witness.

```python title="fixed-root-spec.py"
from analint import (
    Absent, Action, Add, Bound, Create, Entity, Field, Initial,
    Invariant, Not, Present, Reachable, Scenario, Scope, Set, Spec, Sum,
)


class Limit(Entity):
    max_created: int


class Counter(Entity):
    n: int = Field(0, ge=0, le=1)


class Item(Entity):
    units: int = Field(1, ge=1, le=1)


class Noise(Entity):
    on: bool = False


items = Scope(Item, keys=["one", "spare"])
one = items["one"]
spare = items["spare"]
item = Bound("item", items)

create = Action(
    pre=[Counter.n < Limit.max_created],
    effect=[Create(one), Add(Counter.n, 1)],
)
flip_noise = Action(pre=[Not(Noise.on)], effect=[Set(Noise.on, True)])
balanced = Invariant(Sum(item, item.units) == Counter.n)
created = Reachable(Present(one))
already_created = Reachable(
    Present(one),
    initial=Initial(given=[Limit(max_created=1), Counter(n=1), one(), Absent(spare)]),
)
create_once = Scenario(
    action=create,
    given=[Limit(max_created=1), Counter(), Absent(one), Absent(spare)],
    then=[Present(one), Counter.n == 1],
)
noise_once = Scenario(action=flip_noise, given=[Noise()], then=[Noise.on])

spec = Spec(
    id="fixed_initial",
    name="Fixed initial world",
    initial=Initial(given=[Limit(max_created=1), Absent(one), Absent(spare)]),
    actions=[create, flip_noise],
    scenarios=[create_once, noise_once],
    invariants=[balanced],
    queries=[created, already_created],
)
```

The canonical whole-model graph has one root and four states; the invariant and
`created` each need only two states in their slices. Use `analint trace created`
with `-p .` for the `create` witness, or `analint trace already_created -p .` for
the query-specific initial-state witness.

## Event and Emitted

`Event` uses typed fields like Entity. `Action.emits` accepts an event class or a
payload template whose fields bind to state expressions:

```python
from analint import Emitted, Event


class PaymentRecorded(Event):
    amount: int


# On an action: emits=[PaymentRecorded(amount=Order.total)]
# In Scenario.then or Flow.steps
# Emitted(PaymentRecorded, amount=1500)
```

Payload templates are type-checked and materialized against the post-state. Emission
does not dispatch another action. A scenario can supply an Event instance in
`given` to test an action with payload preconditions; such external inputs are
not generated by reachability exploration. They are reported as unassessed.

`Emitted(PaymentRecorded, amount=1500)` looks for one emission of the exact
event class whose supplied fields match the type and value of each concrete
expectation. For example, `True` and `1` are distinct; an `int` is accepted for a `float` field, because `Set` and emits store it unconverted. Structural
validation checks each expectation against the field's resolved annotation.
Omitted fields can have any value. A scenario checks the action's emissions.
A flow checks emissions from all actions run before the checkpoint.
`Emitted(PaymentRecorded)` also accepts a bare class emission. A payload
match requires a materialized event instance. On failure, the diagnostic
shows the expected fields and any actual emissions of that class.

**0.1.0:** a materialized payload that violates its event's `Field`
constraints produces a `transition.field_constraint` defect rather than raising
an exception. Scenarios and flows fail, including scenarios with `Expect.FAIL`;
exploration reports the path and attempted action without adding an invalid
transition. Resolution or constructor errors use `transition.evaluation_error`.
Event payloads are validated without clamping, even with `saturate=True`; that
option clamps state updates, not event construction. Bare event classes still
carry no payload. TLC exports supported payload bounds and enumerated values as
transition-defect checks over the post-state, including the kernel's acceptance
of `None`. Invalid payloads reject the transition without clamping. A reachable
TLC transition defect makes the run FAIL even if the requested predicate remains
INCONCLUSIVE because TLC stopped at that defect; its diagnostic includes the
attempted action. Custom event constructors, unsupported scalar bounds such as
floats, and literal strings equal to the reserved `__null__` sentinel are refused
with `tlc.not_exported` rather than approximated.

One-sided saturation applies to effect results and `Create`, before postconditions.
`"low"` requires `ge`; `"high"` requires `le`; `True` still requires both.
The opposite bound, exclusive bounds and `values` remain checked after clamping.
Initial snapshots and event payloads are validated without clamping.

### Boolean predicate values

`BoolValue(predicate)` turns a DSL predicate into an ordinary boolean operand.
It also accepts a bare boolean field. This lets a parameterized action update
flags without duplicating an action for each enum value:

```python
from enum import Enum
from analint import Action, BoolValue, Entity, Or, Param, Set

class Method(Enum):
    CARD = "card"
    WALLET = "wallet"

class Client(Entity):
    card_deposited: bool = False

method = Param("method", Method)
deposit = Action(
    id="deposit",
    params=[method],
    effect=[Set(Client.card_deposited,
                BoolValue(Or(Client.card_deposited, method == Method.CARD)))],
)
```

CARD sets the flag; WALLET preserves its previous value. Every effect RHS reads
the pre-state, including predicates inside `BoolValue`. `Create` fields use the
same rule; emitted payload templates still read the post-state. Scope Params, quantifiers and presence guards bind normally. In `Action.pre`,
positive `Present(slot)` conjuncts and `Set`/`Add`/`Subtract`/`Delete` targets
guard reads of those slots regardless of condition order; reading any other
absent instance without a guard warns statically and remains an evaluation
defect. References inside the predicate participate in model closure, `refs`
reports, slicing and cache identity.

Use `True`/`False` directly for constants. `BoolValue` does not accept Python
callbacks or coerce Python truthiness. A raw predicate in `Set` remains invalid:
wrap it explicitly. Duplicate writes to one target remain invalid; this API adds
values, not conditional effect lists.

Structural validation reports `structural.type_conflict` for provable boolean
and integer assignment conflicts in `Set`, `Create` and emitted payloads.
For example, a boolean value cannot be written to a declared integer field, and
an integer cannot be written to a declared boolean field. `Add` and
`Subtract` reject boolean targets and directly known boolean amounts.
Writing an arithmetic expression or a `Sum`, `Min` or `Max` whose operand
is a `BoolValue` also fails the structural check.

The check uses supported declared scalar and union types. It leaves fields
annotated as `Any`, unresolved annotations, and operands with unknown
results to ordinary validation. Defaults and bounds do not establish a type,
annotation expressions are not executed, and operators such as `+` are not
assumed to return numbers. Native state evaluation and TLC retain their
existing limits on what they can evaluate or export.

For ordered comparisons (`<`, `<=`, `>`, `>=`) involving `BoolValue`, native
evaluation retains standard Python comparison semantics (`False < True`), whereas
TLC export refuses ordered comparisons (`ExportError`) because TLA+ booleans have no
ordered relation. Equality and inequality (`==`, `!=`) are supported natively and in TLC.
TLC exports boolean values and equality/membership within proven boolean domains; it checks roots
and writes instead of trusting annotations. It explicitly refuses numeric uses
of `BoolValue`, mixed boolean/integer domains, ordered or null comparisons, and
numeric field constraints on these values. Existing unsupported predicates (for
example a `Min`/`Max` expression) still refuse export. A refused fallback remains
INCONCLUSIVE with `tlc.not_exported`, never an approximated proof.

### Conditional values and predicates

`If(condition, then_value, else_value)` selects a value for an effect,
predicate operand, payload or another expression. For example, a payment
action can add to the prepaid balance only for the prepaid method.

```python
from analint import Add, If

Add(Client.prepaid_due, If(method == Method.PREPAID, amount, 0))
```

When both arms are DSL predicates, `If` is itself a predicate. Use it directly
in `Action.pre` or wherever a predicate is accepted.

```python
from analint import Action, And, If, Not

remove = Action(
    pre=[If(Sample.special, Not(Sample.removed), And(Sample.group, Not(Sample.removed)))]
)
```

The condition is a DSL predicate, a boolean field reference or a literal
`True` or `False`. Evaluation checks the condition once and reads only the
selected arm. Errors in the condition or selected arm propagate.
`If(Present(slot), slot.amount, 0)` can therefore read a scoped field safely.

The condition and both arms contribute static references, including slice
dependencies. Even a statically unselected arm is validated. Definite type
conflicts fail validation, and booleans are distinct from numeric operands.
Effect operands use the pre-state. Emitted payloads use the post-state.

The BDD checker infers an effect's domain from the selected arm when the
condition evaluates to a definite boolean, all of its inputs agree across
the exploration roots, and no model action writes those inputs. Otherwise
domain inference considers both arms. TLC renders
`IF … THEN … ELSE …`, including presence guards on either arm, and reports
`tlc.not_exported` if it cannot represent an arm exactly.

### Enum constant lookup

`Lookup(Account.kind, {Kind.STANDARD: 60, Kind.PRO: 30})` is an integer-valued
expression that composes with arithmetic, predicates and effects. The table must
cover every member of one enum; values must be integer constants, excluding bool.
The constructor copies the table. Params and quantified/scoped fields work as
selectors. An unmatched selector raises an evaluation error, with no default arm.
Scalar enums retain Python equality (`IntEnum`/`StrEnum` match their underlying
values), consistent with ordinary DSL comparisons and state identity.

TLC exports literal enum selectors and fields whose roots and writes are known
to contain members of that enum. It explicitly refuses other selector domains;
this prevents scalar-enum encoding from hiding an invalid native selector.

### Integer floor division

Integer expressions support `//` and reflected forms (`100 // Account.leverage`),
including Params, scoped fields and aggregates. The result rounds toward negative
infinity: `-5 // 2 == -3`, `5 // -2 == -3`. Integer operands produce integer results. Native evaluation follows Python numeric
semantics, including bool/int and equal integer/float values; other operand types
are rejected. TLC retains its existing integer-only numeric domain. A literal zero divisor is a structural error;
a state-dependent zero divisor becomes an evaluation finding and fails the check.

TLC supports provably integer numerators and nonzero constant integer divisors
(including bound Params). It checks root values and writes rather than trusting
annotations; bool/float numerator domains and dynamic divisors are explicitly refused, leaving a capped check INCONCLUSIVE; no
approximate division or ignored zero case is exported. `/` and `%` are not added.

## Scenario and Flow

`Scenario(action=..., given=[...], then=[...], expected=Expect.PASS)` checks one
action. `then` accepts predicates and `Emitted` checks. `Expect.FAIL` expects
an evaluated precondition or an implicit presence or lifecycle guard to
reject the action. Supply the entity snapshots an action's preconditions need
in `given`. A missing input produces an error naming the entity and precondition
and fails the scenario under either expectation. The same error fails a flow
when its current state lacks a required precondition input.

When a `then` assertion, action `post` condition, or `ensures` rule reads a
missing snapshot, its evaluation error names the input field and the check.
Fixture validation also warns when it can identify the missing read from
`given`, and `analint show scenario <id>` displays those warnings. Conditional
and short-circuited reads only need the inputs they evaluate. Checks that
depend on fields or slot presence changed by the action are diagnosed during
execution using the appropriate snapshot.

Give generated scenarios an explicit, unique `id=` for stable selection.
The loader can infer IDs from module-level variable names. A missing-ID error
includes the display name when supplied and the zero-based index in the
composed scenario list, which includes imported scenarios.

`Flow(given=[...], steps=[...])` executes a journey. Steps mix actions,
`Refused(action)`, `Assert(predicate)` and `Emitted(EventClass)`. The required
`given` supplies the present instances, and `given=[]` starts with an empty
world. Each plain action must be accepted and advances the state.

A flow containing only `Assert` steps checks calculations on the supplied
snapshot. For example, suppose `fee` is a model expression for a 20% fee
rounded down to whole units. Check the result using independent bounds and
a fixed example that exercises rounding.

```python
fee_rounding = Flow(
    given=[Invoice(amount=14)],
    steps=[
        Assert(fee == 2),
        Assert(5 * fee <= Invoice.amount),
        Assert(Invoice.amount < 5 * (fee + 1)),
    ],
)
```

This checks one input. Include other snapshots at the boundaries of each
rate or use an invariant to check the relation over reachable states.

Both `Scenario.given` and `Flow.given` accept event instances, such as
`Request(verified=True)`, as local payloads for event-gated actions. A
snapshot may supply one instance per event type. A flow can read its supplied
payload in later steps, even if an action emits the same type. `Emitted`
checks only the events produced by actions. Event payloads supplied to
scenarios and flows are local to those checks.

Use `Refused(action)` to require a precondition, presence guard or terminal
lifecycle lock to reject a registered action in the current flow state, just
as in `Expect.FAIL`. The next step sees the same state and accumulated events.
The refusal reason is marked as expected in the report. An accepted action or
a transition defect fails the refusal check.

```python
from analint import Action, Assert, Entity, Flow, Not, Refused, Set


class Market(Entity):
    closed: bool = False


close = Action(effect=[Set(Market.closed, True)])
trade = Action(pre=[Not(Market.closed)])
journey = Flow(
    given=[Market()],
    steps=[close, Refused(trade), Assert(Market.closed)],
)
```

Both declarations accept `id`, `name` and `description`. A flow name is
a display label in terminal, JSON and `show flow`; selection still uses its id.
Unnamed flows retain their previous report shape. The tutorial shows complete examples.

## Queries

| Declaration | Requirement |
| --- | --- |
| `Reachable(predicate)` | A matching state can be reached from each root (observed predicate errors stay warnings when all roots have witnesses) |
| `Unreachable(predicate)` | No matching state can be reached |
| `AlwaysHolds(predicate)` | The predicate holds in every applicable reachable state |
| `NoDeadEnd(goal=predicate, *, where=None)` | A goal state remains reachable from every reachable state selected by `where` (default: all reachable states) |
| `DeadActions()` | Assess which actions can never fire in the explored model |

Each accepts `id`, `label`, `max_states` and one optional initial source:
`given`, `given_any` or `initial`. Queries with none inherit the canonical roots.
`DeadActions(given_any=[...])` adds supplementary roots to the canonical roots.
An action can fire from either set to count as live. Proving it dead requires
exact coverage of both sets. `given` and `initial` still supply their own roots.

### Exploration limits

Use `Action(explore_pre=[...])` for sampling limits on one action. Its
predicates read the source state and may use that action's parameters.
Use `Spec(explore_states=[...])` for limits on every exploration root and
successor. Both lists default to empty and require every predicate to hold.

For example, an incoming transfer can use
`explore_pre=[Account.balance + amount <= SAMPLE_CAP]` without imposing
the same cap on an action that closes a profitable position. A genuine
limit on the entire sampled graph belongs in `explore_states`.

The explorer first checks the business transition, including hard `Field`
constraints, lifecycle edges, postconditions, and event payloads. It then
evaluates the source limit and the state limit against the materialized
successor. A cut contributes neither an edge nor a firing. An out-of-limit
root or an evaluation error produces a diagnostic. Invariants and action
change rules are checked on admitted states and edges, respectively.

Scenarios and flows ignore both exploration limits. Business guards belong
in `pre` and business field constraints apply in every execution mode.

### Recovery scope

`NoDeadEnd.where` selects only the states where the recovery obligation applies;
paths and goal states are never restricted by `where`. An empty complete scope
reports `query.vacuous`, and selector evaluation errors fail with
`query.evaluation_error`.
NoDeadEnd is recoverability, not a guarantee that every execution terminates.
Excluded event-input actions are unassessed, not dead.

**0.3.0.** With slicing, `NoDeadEnd` can prove recovery on a projection using
intact actions that reduce the rank to a goal. If that certificate fails,
the exact path can omit local boolean disablers
when every affected flag has an always-available action that restores it. The
goal and invariants must be independent of those flags, and terminal-lock
dependencies are preserved. A complete, clean proof within the budget reports
the smaller graph, with `restorable_flags` in its JSON `slice` summary. When
the smaller graph cannot certify a pass, the full slice determines the verdict
and any shortest counterexample and its diagnostics.

## Spec, Contract and loading

`Spec(id=..., name=..., actions=[...], invariants=[...], scenarios=[...],
flows=[...], queries=[...])` is the root. It can additionally list entities, events,
scopes and lifecycles, which are otherwise derived from referenced behaviour.
`Spec.initial` supplies canonical roots; `Spec.max_states` sets the canonical
exploration budget and the default query budget (default 10,000). A query with
`max_states=None` (the default) inherits this value, including with its own roots.
An explicit query budget wins; `check --max-states N` overrides both for one run.

**0.2.0:** omitted query budgets inherit `Spec.max_states` rather than
always using 10,000. Use an explicit `max_states=10_000` on a query to retain
the old budget. Inheritance is resolved per check, so a shared query can be used
with different Specs without being mutated.

`Contract(id=..., actions=[...], ...)` is an explicit reusable fragment with the
same content lists. `Spec(imports=[contract, ...], ...)` combines those lists
with the root's own. Contract `version` is descriptive metadata, not a resolver
that downloads dependencies.

Load one entry point: a `spec.py` directory or an explicit Python file. Multi-file
models should be packages with `__init__.py` and relative imports. List behaviour
explicitly: merely importing a file does not register its actions or properties.
The loader names empty ids from variable names, warns about unlisted behaviour
and unreachable files, and rejects multiple Spec roots in one import graph.
An empty behaviour model is an error.

For example, keep `book/__init__.py` empty and define an `orders` contract
in `book/orders.py` with its actions and scenarios. Import the contract
object in `book/spec.py`.

```python
from analint import Spec
from .orders import orders

spec = Spec(id="shop", name="Shop", imports=[orders])
```

Use `analint show -p book` to inspect membership and `analint check book --strict`
to catch omitted files or checks. File lists and dynamic imports can hide
changes from `impact`.

The [taskboard](examples.md) and broker examples show composition. Use
`analint show contract ID -p PATH` to inspect a contract's public surface.

## Reusing a Spec with invocation settings

Available in 0.1.0.

Keep actions, constraints, flows and properties in one root model. The Python
verification functions take selection and budgets separately from that model:

```python
from analint.validator import validate_spec

# spec is the same already-declared Spec on every call; explicit ids are required.
checkout_result = validate_spec(spec, checks=["flow:checkout"])
property_result = validate_spec(
    spec, checks=["query:shipment_keeps_reservation"], max_states=100, cache=True
)
full_result = validate_spec(spec)
```

`validate(path, checks=[...])` provides the same contract for a loaded file.
Neither function edits the declaration lists, query budgets or fixtures. Results
with a selection describe its scope; only that scope is established by PASS.
Structural checks always cover the whole model, and reachability checks retain
dependency-related invariant proofs and action-defect coverage. **0.3.0:**
sliced selections report actions outside that coverage in
`selection.unassessed_actions`. Unrelated defects encountered during exploration
go into `model_findings` with `model_coverage`, outside the selected verdict.
An unfiltered run still aggregates all checks and defects. See the
[CLI selection contract](cli.md#selecting-checks-over-one-model) for
supporting checks, scenario/tag compatibility and trace settings. A static shared
model for two flows and cross-flow properties is in `benchmarks/shared_checks.py`.

**0.2.0:** repeated checks and traces observe edits to nested
invariant expressions and lists as well as replacement of the whole expression.
Compiled invariant checks and applicability plans live only for one synchronous
exploration or verification scan; they are not stored on declarations or carried
into model copies. Do not edit a model during a running check. A shallow Python
or `model_copy()` copy still shares its nested declarations; changing them also
changes the original. This repair does not re-expand parameter families or add
newly referenced entities to an existing Spec automatically; see
[parameterized actions](#param-finite-action-families).

A second example, `benchmarks/independent_checks.py`, has an independent failed
invariant: selecting `safe_a` succeeds while the full check fails. The report
preserves the B findings without treating them as a failure of A's selected check.
