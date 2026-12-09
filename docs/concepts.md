# Verification concepts

A specification is a model of state and transitions. Verification asks what can
happen under **all enabled action choices** from the declared initial states.
Results depend on the completeness of that model: an omitted action, guard or
domain case can make the model prove a property the real system does not satisfy.

## Scenarios, flows and exploration

| Check | Starts from | Establishes |
| --- | --- | --- |
| `Scenario` | Its concrete `given` snapshot | One action accepts or correctly rejects this example |
| `Flow` | Its concrete `given` snapshot | This sequence of actions and checkpoints executes successfully |
| Canonical invariant verification | `Spec.initial`, or defaults | Each listed invariant holds throughout reachable states |
| Query | Its own initial source, otherwise the canonical roots | The reachability or safety property for those roots |

A passing scenario covers that example. A passing flow shows one executable
journey. Neither establishes that all other action orders are safe; that is what
the reachability engine examines.

Scenarios and flows have **partial** worlds: only supplied entity instances are
present, and omitted scoped slots are absent. Canonical exploration starts with
entities constructible from defaults and scoped slots present by default. Supply
required field values and explicit `Absent(ref)` snapshots through an initial
relation or a query's `given` when needed. A missing required default can prevent
canonical verification even though all scenarios pass.

**Since 0.0.4:** `Scope(..., initially_present=False)` opts into absent defaults
for canonical/query worlds. Explicit snapshots override the scope policy; each
query-owned initial source starts independently from those defaults. Scenario
and flow partial worlds keep the same behavior. See the
[identity and presence example](dsl.md#declared-keys-and-initial-presence).

## Initial states and domains

`Spec.initial=Initial(vary=[...], where=[...], given=[...])` declares a finite set
of canonical roots. `vary` enumerates field domains; `where` filters combinations;
`given` fixes other field values or supplies instances without defaults.

Domains can come from booleans, enums, lifecycle states, bounded integer fields
or `Field(values=[...])`. A `BoundField` in `vary` expands over its scope.
`max_candidates` limits candidate generation; exceeding it is an error, never a
truncated selection of roots.

**Since 0.0.4:** omit `vary` (or use `vary=[]`) for a fixed relation:
`Initial(given=[...])` builds one candidate from defaults plus those snapshots.
`where` still applies, so a false filter yields an error rather than a vacuous
PASS. `Initial()` selects the defaults-built world. This does not require
enumerating finite domains for fields that stay fixed. Versions before 0.0.4 require a non-empty `vary`. See the [fixed-root example](dsl.md#fixed-root-example).

A query can specify **one** of `given`, `given_any` or `initial`:

- `given=[...]` supplies or overrides instances in the defaults-built root.
- `given_any=[[...], [...]]` enumerates admissible roots explicitly.
- `initial=Initial(...)` generates them declaratively.

Without its own initial source, a query uses the canonical roots. Multi-root
queries must satisfy their requirement for **every** admissible root; for
`Reachable`, each root must have a path to a matching state. A trace records which
root it starts from. For a passing multi-root `Reachable`, the trace is one
representative witness; the verdict checks every root, including paths that
merge. A concrete witness from every root establishes `PASS` even if another
reachable state hits a predicate evaluation error; any observed error stays
visible as a `query.evaluation_error` warning (causing `--strict` to fail).
A complete failure identifies an initial state with no path (a native
trace has that root and zero steps) and retains any evaluation-error
diagnostic. Missing paths under a capped or excluded transition relation
remain INCONCLUSIVE (retaining any observed evaluation-error warning). TLC
checks projected roots separately and runs a separate error scan when
presence-dependent reads can fail; its witness state count sums the witness
runs, and its timeout applies to each export.

Every declared initial state is expanded normally for queries, even if it
violates a world invariant. Invariant violations and evaluation errors fail their
own invariant check without blocking or altering query verdicts. Each invariant
is checked from the canonical roots and every distinct query-owned root set,
with one shortest violation witness and a separate evaluation-error diagnostic
per root set. A query-only selection reports incidental invariant violations
from its own roots under `model_findings`.

Numeric annotations alone do not bound a domain. An increasing `int` counter
without an upper bound may generate infinitely many distinct states. Use finite
abstractions and explicit bounds that reflect the requirement. Ordinary hard
bounds reject an out-of-range transition with a finding; `saturate=True` clamps
values at the thresholds and therefore changes the model's meaning.

## Verdicts and completeness

The command's overall `verdict` has three values. Individual invariant and query
results can additionally report `NOT_CHECKED`.

| Result | Meaning | Overall consequence |
| --- | --- | --- |
| `PASS` | The check established its requirement for the model and roots | Can contribute to overall PASS |
| `FAIL` | A counterexample, evaluation defect or other failure was found | Overall FAIL |
| `INCONCLUSIVE` | The available exploration did not settle the property | Prevents overall PASS |
| `NOT_CHECKED` | The property could not be evaluated, for example because no canonical initial state could be built | Prevents overall PASS |

An existential witness can settle a reachability check before the graph closes;
universal safety or unreachability requires sufficient complete coverage. A
concrete defect can fail a capped run. A property applicable in zero states
cannot silently pass: vacuous queries fail, while an invariant never evaluated
is NOT_CHECKED on a complete exploration and INCONCLUSIVE on a capped one.

Automatic invariant verification and scenario checks are distinct. An invariant
whose direct entity/slot references are absent from a scenario is skipped there;
finite quantifiers instead range over the present members. Empty `ForAll` is
true; empty `Min`/`Max` is an evaluation error. Include the required data when
using scenarios to exercise a rule.

For `check`, JSON `passed` is true only for an effective PASS. `--strict` makes
warnings fail the run. Exit codes are documented in the [CLI reference](cli.md#exit-codes).

## Transition semantics

All execution paths use one transition kernel. Preconditions and terminal/presence
guards can reject an action before effects. Effects apply simultaneously: every
right-hand side reads the pre-state. The checker then verifies postconditions and
materializes emitted events. Each accepted edge can then be checked against
its action's `ensures` rules using both snapshots. Failed change rules keep
the accepted edge, including self-loops and edges into a previously visited
state. Scenarios fail when an accepted action violates a change rule, and flows
record the failure while continuing through that action's successor.

The checker also evaluates world invariants. In bounded reachability, a state violating an invariant
is recorded as a counterexample and exploration still continues from it;
invariants are checks, never state-space filters.

An action cannot modify **any field** of an entity whose lifecycle is terminal,
or delete that terminal entity. Two effects writing the same field are a
structural error. In `Action.pre`, top-level positive `Present(slot)` conjuncts
and `Set`/`Add`/`Subtract`/`Delete` targets imply presence for their slot
reads regardless of order (so an absent slot rejects cleanly); other unguarded
reads of an absent scoped instance warn statically and remain evaluation defects,
and `Create`'s occupied-target check remains after `pre`.

`Expect.FAIL` passes only for an intended pre-execution rejection. An effect
error, failed postcondition, failed change rule or failed `then` assertion is
still a failed scenario.
Events are materialized observations; emission does not automatically dispatch
another action. Exploration excludes actions requiring external event payloads
and reports them as unassessed rather than falsely declaring them dead.

## Slices, budgets and repeated checks

By default, `check` limits exploration to the property’s **cone of influence**:
the state it reads, the actions that can affect it, and the dependencies of those
actions. Independent processes need not pay for their full Cartesian product.
JSON records exact slices in `slice` and derived-model decisions in
`model.relation`. `check --no-slice` uses the whole model instead.

`Spec.max_states` bounds canonical invariant exploration and supplies the default
budget for queries, including queries with their own roots. An explicit query
`max_states` overrides that default. `check --max-states N` overrides all budgets for that invocation.
Change rules get independent closed slices and are checked from canonical
roots and the initial roots of selected checks, within their action scope.
Reads used only by rules stay out of query dependency closures.
`--fast` searches reachable sources of accepted edges and replays a violating
edge through the transition kernel. It falls back to bounded stock exploration
per rule when necessary.

An exhausted budget preserves INCONCLUSIVE. Raising the budget can help a large
finite model, but cannot close an unbounded domain.

`trace` follows the property exploration used by `check`; `trace --no-slice`
selects the whole-model path. `explore` always explores the whole model for its
chosen roots. Sliced traces keep out-of-slice fields at their root values.
Exploration limits define the graph used by reachability checks.
`Action.explore_pre` restricts edges by their source state and
`Spec.explore_states` restricts roots and materialized destinations.
The checker diagnoses business defects before applying either edge limit
and checks invariants over admitted states. See the [DSL reference](dsl.md#exploration-limits).

`NoDeadEnd` evaluates only the transition graph, its goal, and any `where`
selector, independent of world invariants, so sliced and whole-model
`NoDeadEnd` checks share the same recovery relation over their reachable
transitions.

**Since 0.0.3:** `check --cache` persists explorations by a digest of the slice,
roots, budget and engine source. An unchanged slice can reuse work across runs;
model changes invalidate the relevant entries. The cache returns the same
semantic findings as a fresh run. Check timing can change because it measures
work actually performed, and shared work is charged to its first consumer.

### Projected proofs (0.3.0)

Sliced verification can first check an invariant or `Unreachable` on a
projection of its effective initial states. It follows every expanded writer
of a retained field and keeps inputs to visible updates, postconditions,
payloads and lifecycle checks. It erases hidden writes and can weaken a
precondition by removing a conjunct that reads an erased field. The projected
graph covers every reachable concrete state for the retained fields.

A complete, error-free result with an applicable concrete root can prove safety
without invariant pruning. A projected counterexample describes a candidate
path, which the checker replays from matching concrete roots with the original
transition kernel. When the exact retry reaches its budget, a replayed violation
still establishes failure. Transition diagnostics use separate action
obligations, checked on a projection that keeps the target intact or on its
exact slice. Reachable and DeadActions can use concrete replay for witnesses,
and NoDeadEnd can prove recovery through ranked intact steps. Unsupported or
unsuccessful proofs fall back to exact verification.

For invariants, `Unreachable` and `AlwaysHolds`, a singleton enum mode can
stay at its starting value when that value is neutral in every root. For
example, a guard `mode != CLOSED` and an implication
`Implies(mode == RESTRICTED, small)` are most permissive in `NORMAL`. When the
property does not read the mode, its slice can omit actions that only switch
the mode. The search starts from the original roots, so counterexamples
remain executable.

The planner retains switch writers when a root is restricted, a switch has
other effects, or the guard proof cannot rule out newly enabled actions or
evaluation errors. Reads in effects, postconditions, payloads and exploration
limits also keep the mode dependency. Recovery, reachability and per-action
checks use their usual dependencies, including the switches they need.

## TLC fallback

`check --tlc` hands supported properties left INCONCLUSIVE to TLC on the same
slice. It requires Java and a TLC jar, selected by `ANALINT_TLC_JAR` or a discovered
Quint/Apalache installation. Use `--tlc-timeout SECONDS` to bound each exported
check. A result decided by TLC carries `backend: "tlc"`. TLC decides state properties. An action change rule with
incomplete stock coverage remains unchecked.
Invariants are pure checks in TLA+ as well: they do not prune transitions. See
[check selection](cli.md#selecting-checks-over-one-model).

The exporter mirrors the transition kernel and refuses constructs it cannot
represent. Unsupported exports and timeouts leave the property INCONCLUSIVE.
Current fallback supports invariants and `Reachable`, `Unreachable` and
`AlwaysHolds`; `NoDeadEnd` and `DeadActions` are not exported. For `Reachable`,
witness discovery and presence-error scanning use separate targets so an early
absent-slot error does not mask a valid witness. Floats, `Min`/`Max`, variable
divisors, and unsafe non-`Reachable` absent-slot reads are examples of export
restrictions.
**0.1.0:** emitted payload constraints use the same post-state, nullable and
non-clamping rules as native verification. A transition defect found by TLC makes
the run FAIL; the target property's status can remain INCONCLUSIVE when TLC stops
before deciding it. Defect diagnostics show the reachable prefix and attempted
action. Custom event constructors and literal strings colliding with the reserved
`__null__` representation remain explicit export refusals.
TLC is an additional verifier for the same finite abstraction; it does not turn
an unbounded or incomplete model into a proven system.

## Recoverability and scope boundaries

`NoDeadEnd(goal=..., *, where=None)` asks whether a path to the goal exists from
every reachable state selected by `where` (or every reachable state when `where`
is omitted). `where` selects only the states carrying the recovery obligation;
intermediate paths and goal states can lie outside `where`. A complete check
whose `where` scope selects no reachable states fails with `query.vacuous`. A
system can satisfy `NoDeadEnd` while repeatedly choosing a loop and never
finishing. The query establishes **recoverability**, not liveness, fairness or
termination of every execution.

analint does not model scheduling fairness, real time, probabilities, unbounded
collections, automatic event delivery or concurrency inside one action. Model
finite state alternatives explicitly and keep these assumptions visible. It
also does not check that implementation code conforms to the model.
