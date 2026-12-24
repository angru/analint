# AGENTS.md — analint

Context for AI agents working in this repository.

## Working language

- The user may write prompts in Russian; interpret them in English and reply in
  English unless the user explicitly requests another language.
- Write all new repository content, code comments, documentation, reviews, and
  commit messages in English.
- Existing Russian documents are historical content. Do not translate them
  mechanically as part of unrelated work, but do not add new Russian sections.

## What this project is

analint is a **Python DSL for declaring and verifying system behaviour**: domain entities, constraints, actions (state transitions), lifecycles, and scenarios — checked by a linter/validator. The domain is intentionally generic: business analytics, game rules, and narrative consistency all use the same primitives (see `examples/`).

The central idea: constraints are predicate expressions over entity fields (`Wallet.balance >= Order.total`), actions declare pre/effect/post, scenarios provide concrete instances, and the validator evaluates everything against that data.

`research/` holds the design research (universal DSL, declarative semantics, reachability roadmap, AI-agent use case). **`ROADMAP.md` is the single source of truth for status and priorities** — research files are dated rationale it links to. Current phase is v1.3 (semantic core: false-green fixes, one transition kernel, canonical `Spec.initial`, executable traces); the priority pivot is recorded in research/17, critically corrected in research/18, and positioning/backends are refined in research/19.

## Repository layout

```
src/analint/
  __init__.py               ← public API — all user-facing symbols exported here
  cli.py                    ← typer CLI: check / show / refs / impact / explore / trace (bare PATH → check)
  query.py                  ← read-only model queries (overview, describe, refs)
  source_refs.py            ← locate Python declarations and navigate the impact graph
  impact.py                 ← static comparison of Git and working tree Python sources
  mcp_server.py             ← MCP stdio server (optional `mcp` extra)

  models/
    contract.py            ← Contract: explicit reusable public spec fragment
    entity.py               ← Entity, Field constraints, EntityMeta, FieldDescriptor
    event.py                ← Event base class (same metaclass as Entity)
    boolean.py              ← BoolValue: explicit predicate-as-value operand
    predicate.py            ← _Eq, _Gte, _Implies … dataclasses + And/Or/Not/Implies factories
    invariant.py            ← Invariant dataclass (world-level constraint)
    initial.py              ← Initial relation over finite field domains
    action.py               ← Action (pre / effect / post / ensures / emits)
    effect.py               ← Set, Subtract, Add, Create, Delete effects
    lifecycle.py            ← Lifecycle with a transition mapping and terminal states
    scenario.py             ← Scenario, Expect enum
    flow.py                 ← Flow, Assert, Emitted, Refused dataclasses
    query.py                ← Reachable/Unreachable/AlwaysHolds/NoDeadEnd/DeadActions
    param.py                ← Param/ParamField + expansion of parameterized actions
    quantifier.py           ← Bound fields + finite quantifier/aggregate AST
    scope.py                ← Scope refs/fields + Absent snapshots/presence helpers
    root.py                 ← Spec (top-level aggregate)

  validator/
    engine.py               ← orchestration: load → name + what-if merge → structural → scenarios → flows → invariants → queries
    structural.py           ← static validation (refs, cycles, payload bindings, terminal)
    kernel.py               ← step(spec, action, ctx): the one transition primitive (scenario + explorer + flow)
    scenario_runner.py      ← one transition via kernel.step + invariants/then
    flow_runner.py          ← executable Flow: a journey of actions + checkpoints via kernel.step
    state_checks.py         ← shared invariant checks over a state (scenario + flow)
    rule_checker.py         ← evaluate/resolve (the semantics) + compile_predicate (the
                              explorer's fast path; mirrors them, differential-tested)
    explorer.py             ← bounded reachability: BFS, traces, query + canonical invariant verification
    slicing.py              ← cone-of-influence slices: each check explores only its slice
    exploration_cache.py    ← `check --cache`: on-disk memo of explore(), keyed by a canonical digest

    tlc_fallback.py         ← `check --tlc`: hands INCONCLUSIVE checks (on their slice) to TLC

  backends/
    tla.py                  ← TLA+ export of a (sliced) model mirroring the kernel exactly
    tlc.py                  ← locate Java + TLC jar, run TLC, parse verdict/trace
    fast/                   ← opt-in BDD saturation, finite circuits, native loader and replay

  reporter/                 ← Finding/ScenarioResult/ValidationResult, terminal + JSON output

  loader/
    discovery.py            ← discover_files (used only for unloaded-file warnings)
    python_loader.py        ← entry-point import, closure cache, collect_from_modules

examples/
  ecommerce/spec.py         ← single-file example
  taskboard/                ← multi-file example (relative imports, 16 scenarios)
  cloak/spec.py             ← Cloak of Darkness — game spec example
tests/                      ← test_models, test_validator, test_loader + fixtures/
```

## Core concepts

### Entity / Event

`EntityMeta` converts annotated fields to `FieldDescriptor` objects at class
creation. Class-level access returns the descriptor (for predicates);
instance-level access returns the value. `Field(...)` declares single-field
constraints and numeric exploration bounds. `Lifecycle(...)` is attached as
the field default and contributes its initial value. `Event` reuses the same
metaclass, so event payloads work in predicates exactly like entity fields.
`_init_fields` raises on unknown, missing required, and constraint-violating
fields.

Entities are plain data. Structural validation rejects custom copy and state
hooks, including inherited hooks and custom slots, because transitions must
change only declared effect targets. `check`, `show`, and TLA+ export share
this check.

### Predicates

`FieldDescriptor` overloads comparison operators to return `@dataclass` predicate objects. Combinators: `And/Or/Not/Implies/In/IsNull/IsNotNull`. Predicates are plain values — specs name and reuse them (`board_is_active = Board.status == BoardStatus.ACTIVE`).

`And/Or/Not/Implies` accept `True` and `False` operands, normalized to
comparisons against `True`. Preserve the original operand order and each
engine's short-circuit semantics. Python truth conversion of symbolic
expressions still raises.

Imports inside operator methods are deferred to avoid a circular import between `entity.py` and `predicate.py`.

`BoolValue(predicate)` explicitly embeds a predicate as an operand. Effect RHS
values read the pre-state; event payloads read the post-state. Keep predicate
binding, compilation, reference/presence walkers, slicing and cache traversal
inside the wrapper. TLC exports proven boolean domains and refuses numeric
coercions; never erase a nested evaluation error by constant-folding its result.

`If(condition, then_value, else_value)` selects an operand lazily, using a
DSL predicate, boolean field or boolean literal. Traverse all three children
for binding, structure, slices and cache identity. Applicability leaves reads
in the arms to evaluation. Keep compiled evaluation, symbolic true/false
masks and TLC branch-local presence guards aligned with the interpreter.
Two predicate arms make `If` usable as a predicate, including in `Action.pre`.
This form lowers to a comparison of the existing lazy `If` with `BoolValue` arms,
so only the selected predicate runs and its evaluation errors propagate.

`Enabled(action, **params)` lowers admitted finite bindings to existing
predicate nodes for stock, BDD, SMT-BMC and TLC. It checks business acceptance
from the current snapshot, including simultaneous effects and the resulting
postconditions. Exploration limits and the probed action's change rules are
outside this check. Validate action membership by identity and reject cyclic
references and scoped effect targets. Invariant and query applicability,
slicing, cache identity and lock routes follow the lowered field reads,
including conditional arms, locks, effects and payloads. Fixture invariants
skip when those inputs are missing. Business guard evaluation keeps its lazy
semantics.

`Action.ensures` checks accepted edges, with ordinary reads in the final
post-state and `Old(expr)` reads in the pre-state. `Old` is legal only there.
Evaluate both snapshots lazily without implicit applicability checks. Guard
optional data with presence predicates in the appropriate snapshot. Violations
and evaluation errors fail scenarios and flows while allowing the flow to
continue through the accepted edge.

### Evaluation model

```python
context = {instance_context_key(inst): inst for inst in scenario.given}
# singleton key = entity/event type; scoped key = InstanceRef
resolve(FieldDescriptor, context) → getattr(context[desc.entity_cls], desc.field_name)
resolve(InstanceField, context) → getattr(context[field.instance], field.field_name)
resolve(BoundField, context, bindings) → current quantified instance field
resolve(Sum/Min/Max/Count, context, bindings) → exhaustive finite aggregation
evaluate(_Gte(a, b), context) → resolve(a) >= resolve(b)
```

### Check preparation

A prepared check shares compiled predicate and operand closures, static and
all-present field references, and transition plans by declaration identity.
A transition plan also depends on the active lifecycle list. Fixture invariant
plans recompute applicability as presence changes. Each preparation owns its
memo, so edits to declarations between runs are seen by the next check.

### Scenario execution order (scenario_runner.py)

1. World invariants (skipped when `given` lacks the referenced entities) + `action.pre`
   (top-level positive `Present(slot)` conjuncts and `Set`/`Add`/`Subtract`/`Delete`
   targets guard reads of that slot across `pre`, rejecting absent slots cleanly;
   `Create` keeps its occupied-target check after `pre`; other unguarded scoped
   reads warn structurally and stay evaluation defects)
2. Terminal guard: entity whose lifecycle field is terminal must not be touched by effects
3. Effects applied **simultaneously**: all right-hand sides resolved against the *pre*-state
4. `action.post` + invariants re-checked against the post-state
5. `then` assertions, including `Emitted(EventClass, field=value)` over the
   kernel's materialized emissions
6. `Expect.FAIL` passes when an evaluated precondition or an implicit presence
   or terminal guard rejects the action in a valid starting state. Missing
   entity inputs to a precondition are evaluation errors under either
   expectation and also fail flows.

Evaluated missing reads in `then`, `post` and `ensures` name the input field
and check. Fixture validation and `show scenario` use the lazy evaluator to
warn on missing inputs provable from `given`. Defer checks that can depend on
the action's field or presence changes to execution.

`Flow.steps` accepts `Refused(action)` for a registered action. It uses the
same kernel rejection outcome as `Expect.FAIL` in the current flow state.
A satisfied refusal preserves state and accumulated events, and its finding
is marked expected. Acceptance or a transition defect fails the flow.

`Scenario.given` and `Flow.given` share validation for entity and event
snapshots, including duplicate keys and scope membership. Supplied event
payloads remain available across flow steps. `Emitted` checks the events
produced by actions. Structural validation checks expected payload values against
resolved field annotations. Each payload check matches the type and value of all
supplied fields on one instance of the exact event class. Flow checkpoints search
emissions from prior steps. Class-only checks also accept bare event class emissions.
Exploration roots use entity snapshots.

`check --only scenario:ID` (also `--scenario ID`) validates the whole model structure and runs only the
selected scenarios, including each step's applicable invariants and change
rules. It skips canonical root expansion, lifecycle fixture warnings and backend
routing. Repeat `--only` to select flows or properties as well. A tag-only filter
keeps the full check and filters its scenarios.

Full verification checks lifecycle fixtures against the union of declared
lifecycle paths from admitted canonical roots for the same slot. Slots absent
from every root have no starting value for this diagnostic.

### Loader (python_loader.py)

The spec is loaded through a **single entry point** (`spec.py` or an explicit file) via the standard import system:

- packaged specs (with `__init__.py`) are imported under their real qualified name — this prevents the duplicate-class-identity bug; multi-file specs must use **relative imports**
- standalone files are imported under a synthetic unique name (nothing imports the entry itself)
- the import closure is cached per entry path (`_CLOSURE_CACHE`) so repeated loads in one process reuse identities
- `collect_from_modules` walks the loaded modules and **fills empty `id`
  fields from variable names**; it never decides membership (research/35 R3)
- bound actions take their IDs from the family and parameter values. Naming an
  inferred family updates its existing bindings regardless of alias order.
  Coverage, traces, diagnostics and `show` use the resolved identity.
- the model is exactly what `Spec` and its imported `Contract`s list, plus the
  reference closure below; there is no auto-population and no per-field mixed
  mode (research/35 R1, R5); a `Spec` listing no behaviour is an "empty model"
  structural error. `--what-if` is the one scanned module: its objects are
  merged into a copy of the cached root (R6)
- multiple `Spec` objects in one import graph are a load error; use one root
  `Spec` plus imported contracts instead of implicit merging
- reference closure (research/35 R2, `Spec.close_references`): entities,
  events, scopes and inline lifecycles referenced by listed behaviour
  (pre/effects/post/emits, scenario/flow `given`, `Initial`, quantifier
  binders, `Param` domains) join the model without being listed; behaviour is
  never derived. Two `Scope`s over one entity type stay a structural error
- a `.py` file in the directory not reachable from the entry point → warning (engine.`_unloaded_file_warnings`)
- a behaviour object (action/invariant/scenario/flow/query) bound in a spec
  module but absent from the model → orphan warning (engine.`_orphan_warnings`,
  research/35 R4); explicit membership must not silently drop behaviour

### Reachability engine (explorer.py)

State = field values of singleton entities plus every instance in bounded
`Scope`; key = a layout id followed by the values in label-sorted layout order
(an absent slot contributes only its presence flag). Labels live in the shared
layout, not in each key; tests that hash states render them labelled.
Guards and invariants run as compiled closures (`compile_predicate`), which
must stay equivalent to `evaluate` — value or exception type and message —
as `tests/test_compiled_predicates.py` checks; change both together.
BFS from an initial context (entity defaults, overridden by `query.given`);
an action is enabled when its `pre` holds and no terminal-lifecycle entity is
touched. En route the explorer reports invariant violations, `Field`
constraint violations (hard bounds prune the branch; `saturate=True` clamps), and
undeclared lifecycle transitions — all with traces (`Exploration.trace_to`).
States are stored compactly (research/36 R4): a state is its key (16-bit
codes of interned per-slot value tuples), its context is rebuilt on demand
(`decode_state`, shared read-only instances), parents/edges are integer
arrays; `Exploration.states/parents/edges` keep the key-based read interface.
Explorations are cached per (initial state key, max_states) within one
validate() run; exceeding max_states → `INCONCLUSIVE`, never a hang.
Successor generation is incremental (`_guard_invalidation`,
`_invariant_rechecks`). An action REJECTED in a state stays rejected in a
successor whose transition wrote none of its guard reads (`pre`, presence
guards, terminal lock), and a successor re-checks only the invariants that read
what the transition wrote. Any new kernel guard must be added to
`_guard_reads`. `explore()` is a pure function of its spec, roots, root
numbers and budget. `check --cache` memoises it on disk by a canonical digest of
exactly those inputs (`exploration_cache.digest`). A model attribute the
explorer starts reading must join `_canon`; an unknown node or value raises
`_Uncacheable`, and that exploration simply runs.
`tests/test_exploration_cache.py` holds the gates: reports must equal a
fresh run's (in process and across processes), and each digest ingredient
has a probe. `test_skipped_guards_and_invariants_change_nothing`
compares the result against a run that evaluates everything.
Exploration findings retain internal finding-to-state indices (`finding_states`),
including every origin of a coalesced evaluation error, preserved across cache
encoding/decoding. Public Finding JSON is unchanged.

**Soundness rules (research/14 §7 — do not regress):**
- an unknown predicate node raises `UnsupportedPredicateError`, never `True`
- evaluation errors become findings (`Exploration.report_once`) or FAIL
  non-reachability checks — they are never swallowed into "no violation"
- for `Reachable`: a concrete witness path from every admissible root proves
  PASS; any observed predicate evaluation error stays visible as a
  `query.evaluation_error` `WARNING` at `query:<id>` (default verdict stays
  PASS; `--strict` fails). An uncovered root stays `INCONCLUSIVE` on a capped
  or excluded graph (keeping any error warning) and `FAIL` on a complete graph
  (keeping the error diagnostic). Vacuity, invalid initial relations, and
  transition defects keep their existing rules
- a query predicate that is applicable in zero states → FAIL ("vacuous"),
  not a silent PASS
- `Expect.FAIL` passes only on **pre-execution rejection** (precondition,
  presence guard, or terminal lock). Invalid starting states and evaluation
  errors fail the scenario, including missing inputs to a precondition.
- unsupported state domains (unhashable values) are rejected up front
- actions with event-payload preconditions are **excluded** from exploration
  and reported (`Exploration.excluded`); DeadActions lists them as "not
  assessed", not dead — full event-pool semantics is future work (research/07)

**Property slicing (validator/slicing.py, research/34 §5).** `check` runs
every invariant and query on its slice, the least closed variable set. An
action that writes a slice variable joins the slice with all its reads and
writes, including guards, effect right-hand sides, post, emitted payloads,
presence guards and the terminal lock. An invariant that mentions a slice
variable joins with all its variables. Each action is also explored in its
own slice for defect parity and DeadActions. Do not regress:
- a slice state is a full state (out-of-slice fields stay at root values), so
  slice traces are real traces; roots are deduplicated by projection, and
  invariant-violating roots expand normally while failing under their own
  invariant check;
- an unknown AST node makes the property fall back to the whole model, never a
  smaller slice;
- a complete exploration of a closed superset may answer a smaller slice; a
  capped one may not;
- the characterization snapshot pins the **monolithic** path
  (`validate(sliced=False)`); `tests/test_slicing.py` gates slicing against
  it on every example, plus planted-defect probes, one per closure rule;
- `NoDeadEnd` includes terminal-lock reads because a closed lock can create a
  dead end. `Reachable` also includes those reads and their dependencies when
  its roots differ in an omitted lock field of a retained action, including
  scoped slots. Stock, fast and TLC use that same slice plan. Root projection
  retains the original number of each representative; a failed check can
  identify the blocked root.
- invariants are pure checks, never pruning constraints or support dependencies:
  exploration continues through invariant-violating states (recording the
  shortest violation and shortest evaluation error per invariant per root set),
  and invariants never pull other checks or constrain queries (`NoDeadEnd` uses
  only the transition graph, its goal, and any `where` selector);
- `NoDeadEnd(goal, *, where=None)` selects starting-state obligations with
  `where` over the reachable union of all roots without restricting paths or
  goals; `where` joins the slice and BDD support, runs on the exact slice (no
  rank/restorable-flag shortcuts yet), fails with `query.vacuous` on a complete
  empty scope, and reports `query.evaluation_error` on selector errors;
- disable-only writers: a writer that only sets a *flag* (`SliceAnalysis.flags`)
  to its `off` value does not join a slice through it. A flag is constant-written,
  read only antitonically in `pre` (or by a boolean enabler) and never in
  post/RHS/payloads; a lifecycle flag only ever written `off`. NoDeadEnd slices,
  properties reading the flag and action slices with non-antitone guard reads
  of it keep those writers. Slice identity (cache key, superset reuse) includes
  the action set;
- safety slices (invariants, Unreachable and AlwaysHolds) can freeze a
  singleton enum at the neutral member already present in each root. Omit
  only standalone constant mode switches, and require that every other
  guard reading the mode is at least as permissive at neutral. Check
  totality of mode-dependent guard terms so short-circuiting cannot hide a
  defect or block an accepted transition. Properties that read the mode and
  action coverage, change rules, Reachable and NoDeadEnd retain their usual
  dependencies. Stock, BDD and TLC use the same root-aware planner;
- local boolean enablers whose roots all start off may use a complete narrow
  firing proof only when their guard/effect inputs are the flag alone and no
  postcondition or emitted event reads can add a later defect. Both off/on states
  have been checked; terminal locks only reject. Unsuccessful or capped probes
  widen. Never use an initial firing alone to skip an action's later
  state-dependent defects;
- `explore` remains whole-model; `trace` replays `check`'s pipeline
  (`verify_invariants`/`run_query` report the exploration each result was
  decided on via `explorations=`), so it traces the slice `check` decided on
  (`--no-slice` for the whole model).
- `DeadActions(given_any=...)` adds roots to the canonical coverage obligation.
  Fast uses a clean, exact canonical BDD summary first and explores supplementary
  slices only for actions without a canonical firing. If that summary is
  unavailable, assess the combined roots. Keep differing terminal locks in
  action slices so root projection preserves both lock values. Count each graph used once.

**Exploration limits.** `Action.explore_pre` reads the source state after
parameter binding. `Spec.explore_states` reads every root and the materialized
successor. Evaluate edge limits after the business kernel succeeds. A cut adds
neither an edge nor a firing. Limit evaluation errors and out-of-limit roots
produce diagnostics. Scenarios and flows ignore both lists. Invariants check
admitted states only. Preserve limit reads and their writers in slices and
projections, include both lists in cache identity, and replay only admitted
edges. TLA+/TLC uses exploration constraints while keeping defect checks on
business transitions.

**Action change rules.** Check canonical roots and the roots of selected
reachability checks within action scope. Close each rule's slice over its reads
and the action's dependencies, including presence and terminal locks. Rule-only
reads never enter query slices. Stock checks inspect each accepted edge before
state deduplication, including self-loops. Rules on the same action, root
set and exact slice share one bounded stock search. Fast schedules symbolic
work by root set to reuse graphs across actions and gives each action and
root set one BDD deadline across slices and partition retries. It shares a BDD graph across
rules with the same retained actions whose slices differ only by singleton
fields that no model action writes and whose values agree across all roots.
Only complete positive proofs use the shared graph. Each rule still searches
its own slice for witnesses and replays the final edge through the kernel.
On a domain-width failure it may
retry a rule on all partitions of the projected roots by fields with no writers
in the model. Preserve the representative root numbers. An undecided partition
returns the whole obligation to stock, retains replayed findings, and reports
`fast.ensure_fallback`. Keep each rule's findings and completion independent.
`--explain-work` names the rules that shared a graph attempt or stock search.
Incomplete coverage reports
`transition.ensure_not_checked` and prevents PASS. TLC decides state
properties and leaves any remaining change-rule coverage incomplete.

**TLC backend (research/36 R6).** `check --tlc` exports each check left
INCONCLUSIVE to TLA+ on the slice analint used and lets TLC decide it
(`backend: "tlc"`). The export must mirror the kernel exactly; anything it
cannot mirror raises `ExportError`, and the check stays INCONCLUSIVE. Do
not approximate. A kernel change (guards, presence, terminal lock, effects,
bounds, lifecycle edges) needs the same change in `backends/tla.py`.
`tests/test_tlc_backend.py` gates it: equal state counts on examples and
slices, and verdicts and traces equal to full-budget analint. It skips without
Java or a TLC jar (`ANALINT_TLC_JAR`, else Quint's Apalache jar).

**Symbolic backend (`check --fast`).** Use the default sliced check as the
reference. An unfiltered check shares a whole-model BDD graph (`_whole_graph`)
when complete, non-vacuous and error-free on canonical roots. Keep the symbolic
circuits in `backends/fast/` equivalent to the kernel and rule checker.
Graph reuse within a run includes projected root numbers, slot layout, and
the fields read by guards, locks, limits and replay. Replay uses the current
check's root snapshots. Action preparation and small operand domains can be
shared across slices. A circuit can move between native arenas only when
its input and output domains match. Remap both current and next bits and
preserve the existing arena budgets and eviction.
Share inferred writer domains only for identical writer inputs. Skip
memoizing inference that needed correlated stock probes. Reuse a symbolic
forward closure only when its encoded roots, variable domains and
state-changing circuits match. Check overflow, firings and defects using
the current slice's own circuits and replay context.
Narrow conditional effect domains only when the selector's reads, including
slot presence, agree across the roots and no model action writes them. Use
the same BDD condition masks as transition compilation. Include these fixed
facts in operand-domain memo keys and keep both arms in slice dependencies.
When local post-state bounds constrain a target, allow wider assignment
results through nested conditional arms. Cap the admitted encoding after
applying the bounds. Keep full values in the transition circuits for business
checks before the state limit.
Follow the new-value frontier for integer self-updates, including conditional
assignments. Revisit an update when another input grows. Keep exact atoms
across roots and guard or state-limit gaps. The BDD
inference cap is 1,024 atoms and the budget is 1.5 s per graph. Declines
identify the field or expression and the exceeded budget. SMT preflight
keeps its independent 512-value routing threshold.
If independent value sets exceed the domain cap on related integer updates,
try a bounded stock search of the field's dependency slice with all writers
and terminal locks. Use only a complete search for the encoding and retain
the BDD's reachable overflow check before accepting the graph.
Unsupported values, limits and failed kernel replays fall back to stock per
check unless a concrete engine preference is strict. Resolve `[fast.engines]`
in the adjacent `analint.toml` or `--profile PATH`, then apply repeatable
`--engine SELECTOR=ENGINE` overrides. Resolve exact query and invariant IDs,
`contract:ID`, `invariant:*` and `query:<Type>` against the composed model
before filtering with `--check`. Exact matches take precedence within a source.
  Unmatched or conflicting rules are usage errors. Plain stock checks ignore profiles.
  CLI `check --fast` enrolls the spec in `analint.lock` beside its entry point.
  A subsequent plain check uses the portfolio and tries each learned engine
  first. `--locked` requires a match for each requested routed obligation
  (usage error on a miss), turns an undecided attempt into INCONCLUSIVE, and
  leaves the lock read-only. Stock-only switches and `--no-fast` bypass the lock.
  Use the logical slice, effective roots, budgets and selected profile rule for
  portable keys. Bump `engine_lock.POLICY` on routing or default-budget changes.
  Library runs only write routes when explicitly requested.
  BDD may prove an invariant on a wider graph with excluded event-gated
  actions reduced to their payload-independent effects. Drop state limits
  that read their writes. Use the wider graph only for a positive proof,
  and keep counts, action coverage, and witnesses on the concrete graph.
`--explain-work` preserves stock, FAST and locked routing. The exclusive
`coverage_self_ms` per stage accounts for coverage without counting nested
stages twice. Record graph builds
and reuse, coverage, change rules, property decisions, solving and replay at
their existing execution boundaries. Change-rule fallback rows identify the
action, rule, root source and reason even when every property is decided
symbolically.

Keep ordered engine `attempts` separate from `model.attempts`. In portfolio
mode report the deciding engine in `backend`. The optional `analint[smt]` extra
supplies Z3 for bounded `Reachable` and `DeadActions` firing witnesses. Auto
routes eligible checks through BDD, SMT-BMC and stock, with SMT first when a
fine additive step predicts a wide BDD domain. The default SMT budget is 24
edges and two seconds per check. Keep its scalar, presence and definedness
encoding aligned with the kernel. Replay must match every projected state and
admit every edge. Reachable needs a total goal and a witness from each projected
root. SMT firings are positive evidence only. Exact coverage decides dead
actions, and defect and change-rule coverage use the existing pipeline. The
  wheel ships the C source and builds the core into a private, per-user cache on demand. An OS
  error using the default cache retries in `$TMPDIR/analint-fast-<uid>`.
  An explicit `ANALINT_FAST_CACHE_DIR` is used as the sole cache location.
  If the core is unavailable, emit one stderr warning on first use
  and record it as `fast.unavailable` in the result. Include the first compiler
  diagnostic line when available. A finite-domain inference timeout emits
  one stderr notice per run and records `fast.inference_timeout`. Smaller
  symbolic slices and stock fallback remain available. Build witnesses by
  meeting a bounded forward prefix with backward layers in the reached set,
  then replay the path through the kernel. When a native limit forces stock
  fallback, report `fast.limit_reached` at each affected check and emit one
  stderr notice per run. Keep integer sumsets exact, including holes, and
  retain coverage summaries after arena eviction. A root or an unambiguous
  one-edge witness can be selected before restricting every event to reached
  sources. Both forms use normal replay. Ambiguous choices use the restricted
  event order. Coverage tests for intersection with the reached set without
  building the intersection.

### Bounded multiplicity

`Scope(EntityClass, keys=[...])` declares a fixed finite universe. Each key
has a stable `InstanceRef`; `ref.field` is an `InstanceField`, and
`ref(field=value)` creates an identified snapshot for `given`. `Param` accepts
a Scope as its domain and expands actions over instance refs. Class-level
`Entity.field` is structurally rejected for scoped entity types because it is
ambiguous.

Since 0.0.4: `Key(ref_or_param_or_bound)` returns the declared scalar or
Enum scope key, independent of presence. It is a closed value-expression node;
parameter expansion and quantifier binding preserve it, and it reads no state.
JSON continues to serialize resolved values using the existing scalar encoding.
TLC exports its literal value or refuses unsupported domains (including floats).
OAuth/Kubernetes now key their scopes with their domain Enum identifiers.

`Bound("item", scope)` introduces a finite quantifier variable.
`ForAll(bound, predicate)` and `Exists(bound, predicate)` are explicit
predicate AST nodes, not Python callbacks. The evaluator exhaustively binds
the variable to every `InstanceRef`; structural walkers expand those bindings
only for reference/applicability analysis. Bound fields outside a quantifier
or aggregate and binders over unregistered scopes are structural errors.
`Count(bound, predicate)` and `Sum/Min/Max(bound, operand)` are arithmetic
AST nodes, so they compose with field math and may be used in predicates and
effect right-hand sides.

Presence is membership in the fixed bounded universe. `ref(...)` snapshots are
present; `Absent(ref)` creates an absent snapshot; `Present(ref/bound/param)`
is a predicate AST node. Quantifiers and aggregates range only over present
slots. Empty-domain semantics: ForAll=true, Exists=false, Count/Sum=0,
Min/Max=evaluation error. Scenario slots omitted from `given` are absent;
explorer defaults remain present for backwards compatibility. Reading or
modifying an absent slot is rejected when guarded (either via a positive
`Present(slot)` conjunct anywhere in top-level `Action.pre`, local
`Implies`/`And` short-circuit, or as a `Set`/`Add`/`Subtract`/`Delete` target);
other unguarded reads of an absent slot warn structurally and fail as evaluation
errors. `Present` is state-dependent and is allowed in `pre`, not static `where`.

Since 0.0.4: `Scope(..., initially_present=False)` opts into absent
canonical/query defaults. Explicit present/absent snapshots override the policy;
query-owned roots use their own snapshots, not canonical ones. Scenarios/flows
still omit slots as absent. The policy participates in the cache digest and
read-only scope metadata; the fixed key universe and transition kernel are unchanged.

`Create(ref, **fields)` and `Delete(ref)` are next-state facts about a slot's
presence, symmetric to `Set` over a field value. `Create` requires the slot
absent in the pre-state and makes it present (unspecified fields take defaults,
range/saturation checked like a `Set` target); `Delete` requires it present and
makes it absent. Both reject the mismatched pre-state before effects, so
`Expect.FAIL` covers them. A slot's presence may change at most once per action,
and a slot under `Create`/`Delete` may not also be a `Set`/`Add`/`Subtract`
target (simultaneous-fact conflicts, structural errors). Targets accept an
instance `Param`, bound at expansion. In the explorer presence is part of the
state key, so creation and deletion participate in reachability, quantifiers and
aggregates; the universe of keys stays fixed.

### Declarative initial relations

`Initial(vary=[...], where=[...])` expands finite field domains into the
multi-root BFS input. Domains come from bool/Enum annotations, bounded integer
`Field(ge=..., le=...)`, lifecycle states, or `Field(values=[...])`.
`BoundField` in `vary` expands across every instance in its registered Scope;
`where` uses ordinary predicates and aggregates for correlations such as
exactly one Mafia. Candidate expansion is rejected above `max_candidates`,
never truncated, and predicate evaluation errors fail the query. A query may
use only one of `given`, `given_any`, or `initial`.

Omitting `vary` (or using `vary=[]`) selects one candidate built from defaults
plus `given`; `where` still applies. `Initial()` is the defaults-only form.
An empty relation or a filter evaluation error fails closed. This fixed-root
form is available since 0.0.4.

### Model completion (engine.py)

`_complete_model` names the loaded objects and merges a what-if module; it adds
nothing else. Dedup of instances is **by object identity** (`id(obj)`), never
`==` — dataclass equality on predicate fields hits the overloaded operators.

## Key design decisions

- analint has no outside users yet, so backward compatibility is not a
  constraint. Fix inconsistent stock behavior or file an issue instead of
  preserving it. Propose changes that make the DSL more declarative, and keep
  its declarative semantics in every change.
- **Effects are facts, not commands** — simultaneous semantics, RHS on pre-state, two effects on one field = structural error. Don't make them sequential. (research/07)
- **No `BusinessRule`/`RuleType` wrappers** — preconditions are plain predicates in `pre=`, world constraints are `Invariant(...)`. Placement *is* the semantics.
- **No pydantic for Entity/Event/predicates/effects/Invariant/Lifecycle** — metaclass conflict / unnecessary; pydantic only for `Action`, `Scenario`, `Spec`.
- **ids are optional** — derived from module-level variable names by the loader. Tests constructing objects directly must pass `id=` explicitly.
- Generated scenarios without a module-level variable must pass `id=`. Their
  missing-ID errors show the display name when supplied and the zero-based
  position in the composed scenario list.
- **Terminal lifecycle states block modification** — both statically (no transition out) and at runtime (effects on a terminal entity fail).
- **Field placement carries semantics** — one-field domains/ranges belong in
  `Field(...)`; relations between fields/entities belong in `Invariant(...)`;
  state transitions belong in the field's inline `Lifecycle(...)`.
- **Event payload templates** — `emits=[CardCreated(card_id=Card.id)]` binds payload to state expressions; structural validation checks fields and annotation compatibility; subscriber `pre` can reference event fields because Event instances can live in `given`.

## Commands

```bash
uv run pytest                          # default fast suite
uv run pytest -m benchmark             # expensive model checks
uv run pytest -m ''                    # full suite
uv run analint examples/ecommerce/    # 4 scenarios  (= analint check …)
uv run analint examples/taskboard/    # 16 scenarios, multi-file
uv run analint examples/cloak/        # 11 scenarios + 5 reachability queries, all green
uv run analint examples/trollbridge/  # deliberately broken: queries find softlock + hp<0
uv run analint examples/fulfillment/  # order saga: 16 actions, compensations, NoDeadEnd green
uv run analint check . -f json         # machine-readable validation
uv run analint show action create_card -p examples/taskboard/
uv run analint refs Board.card_count -p examples/taskboard/
uv run analint check . --what-if /tmp/hypothesis.py   # hypothesis without editing files
uv run python scripts/bench.py         # indicative timing + state counts per example (not a gate)
```

`tests/test_characterization.py` is the coarse behavioural regression oracle: a
committed golden snapshot (`tests/snapshots/examples.json`) of every example's
verdict, per-scenario status/rules/findings, and per-query graph hashes, traces,
findings, roots, fired/excluded actions and completeness — including the
intentionally-failing coin/trollbridge. See `tests/snapshots/README.md` for the
regen rule (never mechanical) and the kernel's expected deltas. Timing is
deliberately excluded (hardware-dependent) — use `scripts/bench.py`. The
fine-grained kernel gate is `tests/test_transition_conformance.py`: agreed
semantics stay green; known target changes are `xfail(strict=True)`, so fixing
one produces XPASS/failure until its marker is deliberately removed.

Exit codes: 0 ok · 1 findings · 2 usage · 3 spec failed to load · 4 inconclusive (incomplete verification or open full change review). JSON carries a three-valued `verdict` (PASS/FAIL/INCONCLUSIVE); `passed` is true only on an effective PASS (and honours `--strict`).

## Working on a spec as an agent (the intended loop)

1. **Orient** — save `analint show -p <spec>` for the model overview and
   the `show scenario` and `show flow` details for generated cases. Inspect
   individual actions with `show action <id>`.
2. **Inspect references** — run `analint refs Card.status -p <spec>` to find
   readers, writers, constraints and assertions. Distinguish scenarios and
   flows using related actions from those asserting the value. Locate existing
   definitions with `analint refs --source NAME -p <spec>`. Use
   `analint refs CONSUMER --to RULE -p <spec>` to inspect one source path.
   Use `analint refs --actions NAME -p <spec>` on a trusted model for paths to
   registered actions and their examples. Check group members individually.
   Check the source locations before introducing another implementation.
3. **Test the hypothesis** — write the new invariant/scenario into a standalone
   file and run `analint check <spec> --what-if <file>`; iterate until the
   outcome matches the intent.
4. **Apply** — move the change into the spec files and run `analint check <spec>`.
   Compare the loaded IDs per kind with the saved overview. Review `impact`
   including `loop_review` and check for formerly different cases with matching
   inputs, actions and expectations. Explain additions, removals and matches.
   Finish with `analint check <spec> --base REV --full -f json` against the
   original revision. The whole review shares a five-second default deadline.
   Inspect completed evidence and pending work on interruption, and rerun
   with a larger `--deadline` on POSIX as needed. Unfinished work is
   INCONCLUSIVE unless a known failure takes precedence. Fix findings and commit.

Full review restores retained uses of edited named guards and direct integer
operands of `Set`, `Add` and `Subtract` through shared source discovery and
binding verification. Resolve each relevant declaration pair once and share its
written occurrences and retained syntax matches across named discovery and
restoration planning. Keep named candidates even when loaded-value or alignment
verification fails. Top-level and nested guards share retained-neighbour gaps
and order and duplicate checks. Top-level restoration must match the reported
old and new indices, with ambiguous gaps rejected locally. Nested variadic
operands reject mixed additions and removals in unequal gaps, and fixed
operands require matching arity and retained positions. Effects correspond by
verified target field, including reordered writes. Distinguish omitted effects
from opaque arguments. Require stable, unique module bindings before use,
unchanged singleton targets and loaded-value agreement. Replay each occurrence
independently, preserving other current uses and checks. Keep definition
identity, values, lines and occurrence indices in the existing restoration
inventories. Historical source is inspected as syntax. Restoration evidence
alone leaves static open reasons in place. The terminal review uses a single
restoration row for an exact matching source occurrence, previews unmatched
source evidence and keeps incomplete work and the JSON pointer visible. Keep
both JSON inventories and all open reasons unchanged by terminal formatting.
Compare named action and check declarations in one traversal. Business rules
prefer retained subsequences when duplicates are inserted or removed, and model
predicates match first occurrences. In terminal review, identical Action
declaration rows appear once under the check warning if its preview displays
them. Keep rows beyond that preview under the business rule warning, along
with distinct business rule evidence.

Keep one ordered `rule_deletions.rows` record per completed example deletion
trial, keyed by concrete action ID, component, index and optional path.
Record property outcomes on these same rows. Deletions and restorations share
outcome recording and classification (`trial_status`), including the detection
check used by source resolution. Stage metadata and pending counts live in
`example_trials` and `property_trials` for deletions and each restoration inventory
for restorations. On interruption, reclassify recorded evidence before deriving
counts and comparisons. Preserve unavailable restorations and stage-specific skip
reasons. Resolve source edits only with unique, completed detection evidence
including the first failure where required.

After all replays, compare deletions before restorations using one lazy
preparation per full review. Load the optional solver only for eligible misses
and build canonical roots or record their construction error at most once,
with `explore_states` cleared. Each stage keeps its own per-action allowance
bounded by the global deadline.
Record deletion and restoration solver outcomes under `comparison` on each
eligible missed occurrence. Keep joint guard comparisons in
`rule_deletions.groups`, and `pending_comparisons` per inventory and
`rule_deletions.pending_groups` independent of replay completion. Derive
actionable flags from individual and joint outcomes, keeping equal guards
actionable while potentially related comparisons are pending. Partial review
finalizes the existing evidence, preserving completed outcomes. Guard rewrite
resolution requires completed replay, no pending individual or joint deletion
comparisons, no actionable deletions and the exact restoration evidence
(including the existing solver-unavailable exception).

Full review dispatches source proofs through `prove_source_rewrite` after
checking complete loaded-source coverage and excluding supplemental sources.
All supported proofs undo their verified edits in a copy of the sole edited
module and compare its complete syntax, including imports and statement order.
Other compared modules must agree. Keep the edit-specific validation and
distinct namespace and declarative-use policies. The shared reconstruction
supports expression substitution, removal of verified assignments, and removal
of fresh action and scenario registrations, including newly introduced lists.
Resolution shares the passing nonempty baseline gate and exact occurrence
evidence. Identity edits require completed example trials. Action, integer and
guard edits also require completed applicable property trials and accepted
execution. Apply successful resolutions to a separate review so interruption
retains the original open reasons and completed evidence.

Full review can resolve one exact extraction into a fresh, single-use module
name immediately before a directly registered action. It covers simple guards
in explicit `pre` lists and integer literal operands of `Set`, `Add` or
`Subtract`. Verify `resolved_name_extraction` and the retained source evidence.
The complete compared syntax must agree after substitution, with matching
loaded bindings and no opaque registration or supplemental source uncertainty.
Every compared module must stay within the namespace-independent declarative
subset: direct local and supported Analint, enum and future imports, scalar
builtins, plain entity, event and enum classes, and single-return helpers.
Require unique module bindings with no builtin shadowing. Calls must directly
name approved constructors or helpers, and attributes
must name known module declarations or class members. Reject reflective reads,
dynamic calls and unsupported syntax even in unchanged modules. Retain the
fresh-name occurrence checks as well.
Existing missed deletions do not block this identity proof. Current validation
and interruption still control the verdict.

The same final identity path resolves a single explicit literal-string Action
description edit when the loaded value matches and restoring the old literal
reproduces all compared syntax. Keep the scope to simple declarative sources
with direct Analint imports, plain entity, event and enum classes, and direct
action registrations and Scenario action references. Scenario and contract
objects may only be used in explicit registration lists. Reject object aliases,
helpers, reflective reads, unsupported imports or syntax, opaque registration,
and supplemental source uncertainty. Preserve evidence in
`resolved_description_edit` and the existing validation precedence.

Full review can resolve additive root `Spec.scenarios` edits through the same
final path. Require fresh direct Scenario declarations and explicit ordered
registration, including the first scenario and expected refusals. Removing just
the additions must reproduce the complete base syntax. Require both declarative
registration uses and namespace independence in the shared source inspection,
with their distinct call, attribute, annotation, binding and import restrictions.
Require explicit unambiguous membership and identity agreement with the loaded
scenarios and existing non-parameterized actions. Reclose references from the
original explicit domain and retained behaviour to ensure new fixtures introduce no
entities, events, scopes or lifecycle changes. Reject indirect reads, opaque or
duplicate registrations, supplemental source uncertainty and mixed edits.
Keep source evidence and the scenario IDs in `resolved_scenario_additions`.
Require completed passing validation and preserve strict warnings and
interruption precedence. Existing deletion coverage is independent.

The additive source proof also covers one fresh, directly declared action
registered in the root `Spec.actions` list, with new root scenarios in the
same module. Require at least one rule in explicit `pre` or `effect` lists.
Other behavioral components (including postconditions, change rules,
emissions, exploration guards and parameterization) are outside this proof.
Action uses must be its registration and added Scenario action references.
Remove the action from both action lists on the retained-model copy before
reference closure. Require completed passing validation, an accepted
execution and exact deletion detection with a first failure for every rule
occurrence, including nested paths. Missing, ambiguous, missed or unresolved
evidence keeps review open, as does registering a previously declared action.
Use the existing trial evidence and report the reason in
`action_execution[].review_resolution`.
No extra verification or solver is required.

Reuse the scenario removal proof and prepared effect restoration to resolve
one direct integer literal or existing single-use local integer operand
change on the same singleton field of an explicitly registered
non-parameterized action. Permit only additive root scenarios in that module.
Restoring the old operand or definition and removing exactly those scenarios
must reproduce the complete base syntax. Keep the same registration,
namespace, loaded identity, domain and supplemental-source gates. A named
operand used by any other rule or check cannot qualify. Require completed
passing validation, an accepted execution and independent detections of
deletion at the exact current effect index and empty path and of restoration
of its old value. Unresolved or missed evidence for either keeps review open.
Retain other trials and source evidence. Report the reason on the existing
effect restoration row as `review_resolution`.

The `allow-inactive-move` case in `tests/test_full_review_examples.py` remains
a strict known gap. The current model passes, the completed guard restoration
detects the removed named top-level guard at index 0 with the added scenario
`move-card/inactive-user` as its first failure, and the independent reversal
fails exactly that scenario. Example trials completed and the passing baseline
has checks but no property obligations. Full review is still INCONCLUSIVE.
The original and current composed membership can be resolved explicitly and
the loaded membership helper accepts the current model. The obstacles are the single
edited-module dispatcher, root-only scenario removal, and the source-use
restrictions. `_single_use` rejects the fresh scenario's import alias, while
the combined `_safe_source` policy rejects the relative imports, fixture
helpers and flow action references. The namespace-only policy accepts the
taskboard sources, including an experimental retained check using a helper
that returns `Enabled(move_card)`. That experiment still detects restoration
at the new scenario, so namespace inspection and trial success alone cannot
establish independence of the retained checks.

A narrow prototype reused the reconstruction, membership, domain and trial
helpers. It resolved the target and left missed restoration, weakened retained
checks and the indirect helper probe open. After formatting it required 203
production insertions and seven deletions (+196 lines). Its composed-use scan
still needed an audit of imported declaration bindings, and its restored-model
closure needed the separate retained-domain check without the new scenario.
It was discarded under the roughly 150-line limit.
A future proof needs exact ordered reconstruction of the removed guard, fresh
scenario, direct import alias and contract registration across the three
compared modules. It also needs a cross-module registration-use policy for
imported objects and helper bodies, explicit membership and identity agreement,
domain reclosure with the restored guard and retained behaviour, and a
completed unique exact restoration detected first by the new accepting scenario
on a passing, nonempty baseline. Keep the existing gates, historical
observations and independent reversal probe when the gap is eventually closed.

A changed guard threshold with fresh root scenarios also remains open, even
when deletion and restoration are independently detected. `_guard_rewrite`
requires identical predicates; the integer operand proof covers effects.
See the acceptance evidence in `docs/cli.md`.

The MCP server (`analint-mcp`, optional `mcp` extra, `src/analint/mcp_server.py`)
exposes `check`, `show`, `refs`, `impact`, `explore` and `trace`.
Query logic lives in `src/analint/query.py` — plain dict-returning functions
shared by the CLI and MCP.

## What NOT to do

- Do not reintroduce `Transition`/`via=`, `when=`/`Run` on Scenario, or `BusinessRule`/`UseCase`/`StateMachine` — removed public wrappers; the migration map lives in `research/05-universal-dsl.md`
- Do not make effects sequential or let one effect observe another — simultaneity is a semantic guarantee with a test (`test_effects_are_simultaneous`)
- Do not compare collected DSL instances with `==` — use object identity (`id(obj)`)
- Do not add pydantic to `Entity`/`Event` — metaclass conflict
- Do not import `predicate.py` at the top of `entity.py` — circular import
- Do not mutate `scenario.given` instances — effects work on copies
- Do not load spec files with `spec_from_file_location` per file — that resurrects the double-import bug; everything goes through the entry point
- Do not generate model elements with host-language factory functions — that
  is the signal for a missing language abstraction; use `Param`/`params=` for
  families of actions. Named predicates and test-data helpers are fine.
- Do not create `.md` documentation files unless explicitly asked
- Do not add error handling for scenarios that can't happen — let Python raise naturally
