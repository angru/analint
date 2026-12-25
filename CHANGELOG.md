# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is
`0.x` the public API may change between minor releases.

## [Unreleased]

## [0.19.1] — 2026-12-25

### Fixed

- `check --base REV --full` finishes on large specifications. Input tracking no
  longer slows model loading and the native engine, which made it fall back to
  the slow engine.
- A class whose instances were copied while loading no longer blocks PASS.

### Changed

- The default deadline of full review is 60 seconds instead of five.
- Deletion trials cover changed actions and actions in changed or removed
  examples. An edited invariant or query no longer starts trials of every rule.
- Previews of long changed values start near the first difference instead of
  cutting it off.
- Property trials that cannot fit the remaining deadline are skipped with a reason.
- The agent guide and skill explain how to act on an open review: explain the
  change and add independent examples instead of aiming for PASS.

## [0.19.0] — 2026-12-25

### Added

- `check --base REV --full` validates the current model, compares loaded models
  and probes individual current rule deletions when the comparison remains open.
  It executes trusted historical Python from a disposable Git tree in a fresh
  process. Process separation does not sandbox side effects. PASS requires
  completed passing current validation, equal supported loaded models, no new
  diagnostics and equal syntax across loaded project modules. Comments,
  formatting and verified literal display metadata can pass even in generated
  specs, unless project code accesses a display attribute of that name.
  Route locks are read-only during full review.
  Changed read files or unverified inputs keep review open. Equal models
  with other syntax edits report INCONCLUSIVE with file and line locations,
  marking removed syntax with `(base)`. Compact output bounds read-file previews.
  The review shares a five-second default
  deadline across validation and review work; `--deadline` overrides it.

### Changed

- `check --base REV` lists actions outside the affected set that never fired in
  `never_fired_outside_scope`, and says when edits could not be linked to a
  registered action.
- `impact` and `check --base` follow implicit package initializers.
- The agent guide and skill recommend `check --base REV --full` for final
  change review against the original local revision.

## [0.18.0] — 2026-12-23

### Added

- `check --base REV` filters `never_fired` notes by affected action ID, including
  consumers of shared rules. The requested checks and verdict stay the same (#246).
- The agent guide and skill now end change reports with an explicit inventory
  of weakened, removed and reversed checks, including approved changes (#245).

### Fixed

- Text reports show whole-model coverage for `DeadActions` when all actions
  already fired from canonical starts under `--fast` (#262).
- `mutate --base` resolves individually registered parameter bindings and
  keeps unrelated actions that share a family name out of the selection.

## [0.17.3] — 2026-12-23

### Fixed

- A query can reuse its own completed BDD reachability graph when temporary
  nodes leave too little room to decide the property. This avoids unnecessary
  action enumeration in focused checks ([#259](https://github.com/angru/analint/issues/259)).
- Focused `DeadActions` checks with supplementary starts now keep violations
  of unselected invariants in `model_findings` even when the fast engine
  checks canonical starts separately ([#260](https://github.com/angru/analint/issues/260)).
- The fast engine checks actions for defects from supplementary starts even
  if they already fired from a canonical start. This fixes a false PASS
  when a postcondition failed only on a supplementary path.

## [0.17.2] — 2026-12-23

### Fixed

- Induction now checks safety queries from their declared starts and only
  shares lemmas valid for the target starts. Invariants retain their full
  scope ([#257](https://github.com/angru/analint/issues/257)).
- Focused `DeadActions` checks reuse complete change-rule proofs for
  canonical starts. This avoids unnecessary state enumeration when the
  combined graph exceeds the symbolic budget
  ([#258](https://github.com/angru/analint/issues/258)).

## [0.17.1] — 2026-12-23

### Changed

- The native BDD engine returns large tables directly to macOS when an
  arena grows or expires. State counting now allocates scratch space only
  up to the requested root and initializes entries on demand.

## [0.17.0] — 2026-12-23

### Added

- Experimental `check --prove` uses optional Z3 to check safety properties
  beyond exploration limits. Reports include hypothetical steps and lost
  proofs when an engine lock records prior successes (#250).

### Fixed

- `mutate --base` now compares individual guards and effects unpacked from
  literal lists and tuples. Adding a field with a new enum type no longer
  selects every rule using the entity (#255).
- `mutate --base` reviews the affected part of an action when a shared list
  can be reordered indirectly. Both `impact` and `mutate` flag changed
  module-level statements outside the declaration graph (#256).

## [0.16.0] — 2026-12-22

### Added

- Experimental `analint mutate` reviews individual guard and effect removals
  on selected actions and searches for replayable flows (#251).
  Use `--base REV` for changed rules, `--full` for all rules in affected
  actions or `--action ID` for explicit selection. Optional property checks
  have a separate time limit for each variant.
  Shared lists and new enum types can select extra rules (#255).

### Fixed

- `check --only` reports a broken `--what-if` import before resolving the
  requested check IDs (#254).

## [0.15.1] — 2026-12-22

### Fixed

- Safety checks retain terminal locks that differ between initial states.
  A closed first root could previously hide a violation from an open root (#247).
- Invariants honor explicit presence guards. Deleting a required slot now
  violates `And(Present(slot), ...)` even when the next term reads it (#248).
- All invariant and query results report exploration limits. The terminal
  qualifies a passing verdict and JSON includes summary counts. Exit codes
  and the three JSON verdicts are unchanged (#249).

## [0.15.0] — 2026-12-20

### Added

- Passing invariants and queries now show which actions in their slice never
  fired, grouped by starting states in JSON. These notes leave verdicts and
  `--strict` unchanged (#244).
- The agent guide covers multi-step flows per changed action and reporting
  weakened checks (#245).

### Fixed

- `refs` and `impact` now follow dependencies of a top-level declaration
  updated by a single assignment in a module-level `for` loop.

## [0.14.1] — 2026-12-20

### Added

- Shared example hints now follow comparisons in emitted events and flag
  samples that use the same named number as the default of the field they
  are compared against. Both hints remain informational under `--strict`.

### Changed

- The optional `mcp` extra now requires MCP SDK 2.x (`mcp>=2,<3`). Projects
  pinned to MCP SDK 1.x need to update their dependency constraints.

### Security

- Updated the locked versions of AnyIO, certifi, cryptography, PyJWT and
  urllib3 for the MCP and documentation environments.

## [0.14.0] — 2026-12-19

### Added

- `refs --actions NAME` and MCP `refs(actions=true)` follow a source declaration
  through intermediate bindings to registered actions, families and their
  scenario and flow IDs. Group paths are marked for review.

### Fixed

- Sliced checks keep flag transitions when a re-enabler can encounter a third
  value in a root or a write. They also retain transitions that can expose an
  evaluation error in a short-circuited guard.

## [0.13.0] — 2026-12-19

### Added

- `impact` reports edits to module-level `for` and `while` loops in
  `loop_review`, with line numbers from both revisions. The comparison
  reads Python source without importing either revision.

### Fixed

- Shared example hints now follow literal arithmetic such as `22 * 60`,
  field equality and inequality checks, and positional expressions supplied
  to action helpers. The findings remain informational under `--strict`.

## [0.12.0] — 2026-12-19

### Added

- `check --deadline` and `--coverage-seconds` return partial reports on POSIX.
  The first fallback to stock reports its location and reason on stderr (#216).

### Changed

- Reuse complete `ensures` proofs when a later check combines previously
  verified initial states. Keep large conditional calculations symbolic
  when their operand guards rule out enough pairs to fit the existing limit.
- Reuse complete symbolic and exact stock action diagnostics across matching projections
  during fallback. Retain firing, defect and change-rule checks (#217).

## [0.11.1] — 2026-12-18

### Fixed

- A standalone `--what-if` file now runs scenarios, flows, invariants and
  queries grouped in lists or tuples. A group could previously disappear
  from a passing report. Normal specification membership remains explicit.
- `impact` keeps lost direct references visible while reducing review noise
  when a new declaration carries a check through existing shared helpers.

## [0.11.0] — 2026-12-18

### Added

- CLI and MCP `refs` can locate named Python calculations, constants and helpers,
  list their direct dependencies and consumers with line numbers, and follow
  a source path between two declarations. Existing model targets keep priority.

### Fixed

- `impact` now follows explicit package-qualified imports inside the spec
  directory and direct sibling imports from standalone entries. These edits
  could previously be missing from the change report.
- A flow can check calculations on its initial snapshot with only `Assert`
  steps. Only flows with no steps trigger `structural.empty_flow`.

## [0.10.0] — 2026-12-18

### Added

- `check` points out numeric constants shared by rules and examples in
  Python sources. It highlights adjacent samples that move together and
  summarizes other references. These hints leave the verdict unchanged.

## [0.9.0] — 2026-12-18

### Added

- Inspect the invariants checked or skipped in scenarios and flows with
  `check --explain-invariants` or `explain_invariants=True` in Python and MCP.
- Separate expected successes, expected refusals and direct `Enabled` probes
  in action and family `refs` reports.
- Report one-sided changes to similar action preconditions under
  `impact.comparison_review`, including source lines and expressions.

### Changed

- Track unpacked declarations in `impact` and recognize direct references
  moved into an existing helper.
- Compact check reports use `analint.check.compact/v2`. Find inventory sizes
  under `selection.counts`. Omit `--compact` for the full selection lists.

## [0.8.0] — 2026-12-17

### Added

- Select scenarios, flows, queries and invariants together with repeatable
  `analint check --only [KIND:]ID`. The existing `--check` and `--scenario`
  options remain available. MCP and Python `checks` also accept scenarios.
- Compare Python declarations against a local Git revision with
  `analint impact --base REV -p PATH` or MCP `impact`. Review lost references
  and unchanged consumers without executing either revision.

### Changed

- Replace `affects` with `refs` in the CLI and MCP. Update callers to read
  `analint.refs/v1`. Field reports distinguish examples that use related
  actions from explicit assertions. Unknown fields now produce an error.

## [0.7.6] — 2026-12-12

### Added

- Add `Enabled(action, **params)` to relate sibling actions using business
  acceptance and finite parameter bindings. (#227)

### Fixed

- Include the field reads of probed actions in `Enabled` applicability.
  Invariants skip partial fixtures that omit those inputs. (#229)

## [0.7.5] — 2026-12-10

### Changed

- Share BDD preparation and bounded stock exploration for compatible action
  change rules. Report the shared work and retain independent findings. (#218)
- Extend BDD frontier inference to integer self-updates, including conditional
  assignments and updates with multiple inputs. (#222)
- Reuse compiled expressions, field references and transition plans within a
  check, and batch scenario and flow output to reduce terminal rendering
  overhead. (#213)
- Infer bounded integer grids for BDD in one pass over newly discovered values.
  Encode up to 1,024 atoms per field and report the field or expression and
  exceeded limit when inference declines. (#215)

### Fixed

- BDD domain inference applies local exploration bounds to the result of a
  conditional assignment, allowing wider arithmetic results in its arms.
  Transition defects remain visible before state filtering. (#214)

## [0.7.4] — 2026-12-10

### Changed

- FAST action coverage reuses finite-domain inference and forward saturation
  across compatible BDD slices. `--explain-work` attributes coverage time
  to its stages without double-counting nested work. (#210)

## [0.7.3] — 2026-12-09

### Added

- `check --explain-work` supports FAST and locked checks and reports graph
  construction and reuse, coverage, change-rule fallbacks, property decisions,
  solver work and witness replay. (#177)

- `If(condition, predicate, predicate)` can be used in action guards and other
  predicate positions. It evaluates only the selected arm. (#181)
- `Refused(action)` checks that an action is refused in the state reached by
  earlier flow steps. A satisfied refusal leaves the flow state intact. (#173)
- `Emitted(EventClass, field=value)` checks materialized payload fields in
  scenarios and flows and reports observed payloads on a mismatch. (#187)

### Fixed

- Scenario assertions, postconditions, and change rules identify the field
  read from a missing input. Fixture validation and `show scenario` warn when
  the read can be determined from the supplied snapshots. (#180)

- Parameterized action bindings retain their family ID and arguments in
  scenario coverage, reachability traces, diagnostics, and `show` when the
  family ID is inferred and the binding has a Python alias. (#176)

- Missing-ID errors identify generated scenarios by display name and list
  position and explain how to supply an explicit ID. (#174)
- Scenario lifecycle warnings follow declared paths from admitted canonical
  root values for each entity or scope slot. (#172)
- Safety checks can omit standalone enum mode switches when each root is
  already neutral and switching modes can only disable relevant actions.
  The shared slice planner applies this reduction to stock, BDD and TLC. (#171)
- FAST can replay unambiguous one-edge witnesses before building
  reached-state event restrictions and check action coverage without building
  intersection diagrams. This reduces native limit fallbacks for equivalent
  reachability guards. (#188)
- FAST shares BDD reachability work for compatible change rules on the same
  action and preserves individual rule diagnostics and witnesses. (#178)
- FAST can prove invariants on slices with event-gated actions when their
  payload-independent effects preserve safety. Concrete reachability still
  excludes those actions. (#185)
- FAST retries wide change-rule domains on separate root groups when their
  distinguishing fields are immutable. Stock fallback reports the affected
  action, rule, root source and reason. (#183)
- BDD can infer finite domains for related integer updates, including guarded
  deposits and matched hedge closes, by completing a bounded search of the
  affected field's dependency slice. (#179)
- BDD effect inference uses only the selected `If` arm when its condition is
  fixed across the exploration roots and no model action can change it. (#186)
- `Emitted` matches payload fields by type and value. Expectations that conflict
  with event field annotations fail structural validation. (#192)
- `And`, `Or`, `Not` and `Implies` accept Boolean literal operands and
  preserve short-circuit evaluation. (#182)
- `check --scenario` runs only the selected scenarios after structural validation.
  Pair it with `--check` to include named flows, queries or invariants. (#175)
- `Flow.given` accepts event payload snapshots with the same input validation
  as `Scenario.given`. Supplied payloads remain available across steps and are
  listed by `show flow`. (#184)

## [0.7.2] — 2026-12-09

### Changed

- BDD checks share compatible graph inputs, domain inference work and
  transition circuits within a run. Engine lock keys are unchanged. (#168)

## [0.7.1] — 2026-12-07

### Fixed

- `DeadActions(given_any=...)` includes canonical firings and reuses canonical
  BDD coverage before exploring supplementary roots for remaining actions.
  Its reported state count now includes the canonical graph once. Committed
  locks stay valid; only `DeadActions` entries with `given_any` are relearned.
  (#164)

## [0.7.0] — 2026-12-06

### Added

- `check --fast` routes each query and invariant using `auto`, `bdd`, `smt-bmc`,
  or `stock`. Configure `[fast.engines]` in `analint.toml`, choose a file with
  `--profile`, or override routes with repeatable `--engine SELECTOR=ENGINE`.
  A `strict` profile rule stops fallback after an inconclusive attempt. (#135)
- `check --fast` learns per-check engine routes in `analint.lock`. Plain checks
  reuse matching routes across checkout moves, and `--locked` requires current
  routes for read-only CI runs. (#135)
- The optional `analint[smt]` extra installs `z3-solver` for SMT-BMC.
  Eligible `Reachable` checks and live `DeadActions` firings use bounded
  witnesses replayed through the transition kernel. (#135)

### Changed

- Portfolio JSON reports the deciding `backend` as `"bdd"`, `"smt-bmc"`,
  or `"stock"` and lists engine attempts in order in `attempts`. (#135)

### Fixed

- BDD checks skip graph construction when projected root values already exceed
  the finite-domain limit, so the portfolio can move on to another engine.
  (#155)

## [0.6.1] — 2026-12-06

### Fixed

- `--fast` extracts long reachability witnesses by meeting a bounded forward
  prefix with backward layers in the reached set. Native BDD limits that force
  stock fallback add `fast.limit_reached` and one stderr notice per run. (#150)

## [0.6.0] — 2026-12-06

### Added

- Boolean action parameters can be used as predicates. (#140)

### Changed

- `--fast` checks wide integer domains faster with cheaper domain inference and
  smaller BDDs. Inference timeouts report `fast.inference_timeout`. (#146)
- Stock checks with exploration limits run faster by narrowing property slices
  and rechecking only limits a transition can affect. (#136)

### Fixed

- When the native core is unavailable, `--fast` warns on stderr before falling
  back to stock checks and records `fast.unavailable` in the report. (#137, #141)
- Missing entity inputs to preconditions fail scenarios and flows with an
  evaluation error, including scenarios that expect a refusal. (#144)
- Structural validation rejects custom entity copy and state hooks, including
  inherited hooks. (#139)
- Sliced `Reachable` checks report the original root number in diagnostics.
  (#142)

## [0.5.0] — 2026-12-05

### Added

- `analint check --fast` and `validate(..., fast=True)` enable exact symbolic
  verification for finite slices. The native backend replays witnesses through
  the transition kernel and falls back to the standard checker per check. (#122)
- `NoDeadEnd(goal, where=...)` selects the starting states that must reach the
  goal. Recovery paths can pass through any reachable state. (#117)
- `Action.ensures` and `Old(expr)` check rules about a change using values from
  before and after the action. Violations include an edge trace. (#118)
- `If(condition, then_value, else_value)` adds lazy conditional value expressions.
  (#120)
- `Action.explore_pre` and `Spec.explore_states` bound exploration independently
  of the business rules exercised by scenarios and flows. (#121)

### Changed

- World invariants report violations and evaluation errors on reachable states.
  Exploration continues through violating states, including roots. (#115)
- `Reachable` passes once every admissible root has a witness. Observed goal
  evaluation errors remain warnings and fail `--strict`. (#116)
- Positive top-level `Present(slot)` conjuncts and `Set`, `Add`, `Subtract`, and
  `Delete` targets guard scoped reads throughout `Action.pre` regardless of
  order. An absent guarded slot rejects the action before execution. (#119)
- Parameterized action `where=` filters reject state-dependent field reads.
  Express runtime conditions in `pre=`. (#120)

### Removed

- Invariant state pruning, the `query.invalid_root` and `query.invalid_state`
  diagnostics, inert-root legality tracking, constrained/unconstrained slicing
  phases and TLA+ `Legal` constraints. The exploration disk cache format is now
  v5. (#115)

### Fixed

- `Reachable` keeps separate witness obligations for roots that differ in a
  relevant terminal lock, including scoped slots, and reports blocked roots
  across the standard, symbolic, and TLC checkers. (#130)

## [0.4.0] — 2026-12-04

### Added

- `explore --observed-values` reports field and presence values found during
  exploration and labels counts from incomplete graphs as lower bounds. The
  CLI and MCP accept a per-run exploration budget. (#68)

- `check --explain-recovery` and JSON evidence distinguish the deciding
  NoDeadEnd graph, its rejected alternatives and action-coverage budget
  fallbacks. (#68)
- `check --explain-slice` and MCP `explain_slice=true` show why each field,
  action and pruning invariant entered a property’s dependency closure. (#68)
- `check --explain-work` and MCP `explain_work=true` report native graph sizes,
  fresh search states, cache loads, per-check maxima and TLC statistics. (#68)

### Fixed

- Reject known boolean/integer conflicts in effect writes and emitted payloads
  before exploration. Untyped and unresolved values retain ordinary validation.
  (#77)
- Prefer a legal dead-end trace in `NoDeadEnd` when one exists. If the goal
  occurs nowhere and every root was invalid or inert, report
  `query.invalid_root` and retain the initial state in the trace. (#78)

## [0.3.0] — 2026-11-22

`analint.check/v1` is not fully backward-compatible with 0.2.0. Required
keys and field types are unchanged, but consumers relying on the previous
sliced-report behavior need to adapt:

- Projection-decided results may omit `slice`.
- `states_explored` can count a smaller proof graph.
- Sliced selections report the new `model_coverage.scope` value
  `selected_slices_from_verification_roots`.
- Sliced selections omit transition defects of unrelated actions from
  `model_findings`.

Invariant and query results can now include `model` with the deciding
`relation` and proof attempts. Selected reports add
`selection.covered_actions` and `selection.unassessed_actions`.
See the [report migration notes](docs/dsl.md#migrating-to-030).

### Added

- Sliced invariant and `Unreachable` checks can prove safety on projected
  models and replay candidate violations on the concrete system. The
  `analint.check/v1` report records the deciding relation and attempted graphs.
  Transition diagnostics have their own action coverage obligations. (#83)

- `BoolValue(predicate)` supplies boolean operands for effects, including
  parameter-dependent flags, scoped/quantified predicates and presence checks.
  Effect values read the pre-state; binding, compiler, impact/slicing and cache
  traversal preserve the predicate. TLC exports supported boolean domains and
  refuses numeric coercions instead of approximating them. (#67)

### Changed

- Reachability and recovery scans compile predicates once, reuse decoded
  contexts and applicability checks, and retain the deciding trace and late
  evaluation errors. (#90)

- Full and selected runs can use clean projected safety proofs with the
  required invariant support. Projected defect coverage keeps each target
  action intact. Reachable and DeadActions can use concrete witness replay.
  Failed replay or projected defects can trigger bounded refinement that
  restores omitted guard reads. Exact graphs are built on demand and reused
  when a planned recovery check already needs one. (#92 step 1)

- NoDeadEnd can prove recovery with projected ranks backed by intact actions
  leading to the goal. Uncertified cases and dead-end findings use the exact
  path. DeadActions can establish firing with a bounded concrete prefix after
  diagnostic coverage. (#92 step 2)

- Parameterized variants with the same retained fields can share a complete
  projected coverage graph, while checking each variant's own obligations.
  Query-owned projections get an aggregate allowance of `max_states`;
  per-graph caps and the full exact fallback budget are preserved. (#95)

- Exploration compiles effect operands and reuses parent state codes for
  untouched slots. The transition kernel uses copy-on-write snapshots and
  skips constraint checks that cannot apply to the action. (#82)

- Validation uses less exploration memory by keeping edges for graph readers,
  compacting the BFS frontier and reverse reachability index, and releasing
  state storage after its last check. Reports, traces and graph artifacts
  retain the same results. (#80)

- Sliced `check --check` limits action exploration to selected checks and their
  dependencies. Each sliced check spends its budget on its own dependencies, so
  a sliced selection can pass where one check's larger budget used to expose a
  defect in another check's action, and defects of unrelated actions no longer
  appear in `model_findings`, which remains outside the selected verdict.
  Reports add `selection.covered_actions` and `selection.unassessed_actions`,
  and `model_coverage.scope` becomes
  `selected_slices_from_verification_roots` for sliced selections (previously
  always `actions_from_verification_roots`). `DeadActions` and `NoDeadEnd`
  retain all-action coverage. A selection whose slice spans most of the model
  explores about as much as a full check. (#81)

- Reuse smaller `NoDeadEnd` slices when every omitted disabler has an always
  available local boolean re-enabler. Reports identify the reduced graph used
  for a clean proof. Other outcomes use the full slice to preserve diagnostics
  and shortest counterexamples. (#79)

- Reduce action-coverage work for local boolean enablers starting off: reuse a
  complete narrow firing proof only when all guard/effect inputs are local and
  no postcondition, emitted event or invariant can introduce a later defect.
  Incomplete or unsuccessful probes widen; other actions retain full coverage.
  Broker's maximum reported states fall from 38,518 to 27,228. (#53)

- TLC reachability fallback reuses full-model root-legality provenance and
  assesses inert roots locally instead of launching a JVM. Only actual TLC runs
  produce backend state-count notes; mixed checks include locally assessed roots
  in their total. Predicate errors and later backend/transition defects remain
  visible. (#66)

### Fixed

- `NoDeadEnd` explains when its chosen witness is invariant-invalid and was
  not expanded (`query.invalid_state`), using exact finding-to-state provenance.
  Violations and invariant evaluation errors stay separate; ordinary dead ends,
  verdicts, witnesses and exploration graphs are unchanged. The explanation is
  retained by native traces and warm-cache reports. (#71)

- `Reachable` no longer reports a positive witness from a retained invariant-invalid
  initial state that already matches its goal. Complete checks fail with the
  invalid-root explanation; legal missing paths retain priority. Overall root
  legality, partial-proof handling, projection and `Unreachable` are unchanged. (#65)

## [0.2.0] — 2026-11-19

Author finite models with enum lookup, floor division and one-sided saturation;
use the correctness and diagnostic repairs below. Review the
[migration notes](docs/dsl.md#migrating-to-020) for inherited query budgets,
stricter saturation and multi-root reachability.

### Added

- `Lookup(selector, mapping)` provides an exhaustive enum-to-integer expression
  with copied tables, parameter/quantifier binding, slicing and cache support.
  Unmatched selectors fail; scalar enums retain Python equality. TLC exports
  proven enum domains and explicitly refuses unsupported selectors. (#49, #59)

- Integer `//` expressions, including reflected forms and parameter/quantifier
  binding, floor toward negative infinity. Zero divisors and non-numeric
  operands fail explicitly; native numeric equality follows Python. TLC supports nonzero constant integer divisors
  and refuses dynamic divisors without approximating them. (#49, #58)

- `Flow(name=...)` supplies a display label in terminal/JSON reports and `show flow`.
  Stable ids, selection and existing positional arguments are unchanged. (#47)

- `Field(saturate="low" / "high")` clamps only the selected inclusive bound.
  The opposite bound and other constraints remain hard, including for `Create`.
  Native transitions and TLC apply constraints after clamping; initial values
  and event payloads are never clamped. (#50)

### Changed

- `saturate=True` now checks `values` and exclusive `gt`/`lt` constraints after
  clamping, just like one-sided saturation. Existing models that relied on those
  constraints being skipped can now report transition defects. (#50)

- Queries with an omitted or `None` budget inherit `Spec.max_states`, including
  queries with their own roots. Explicit query budgets and invocation overrides
  retain priority. `show`, `check`, `explore` and `trace` use the same effective
  budget without mutating declarations. Set `max_states=10_000` on a query to
  preserve the old independent default. (#48)

### Fixed

- Numeric `Param` operands support multiplication and ordered comparisons directly,
  including literal/parameter and reflected forms. Parameter fields also support
  multiplication; binding uses the existing expression semantics. (#46)

- `Reachable` explains when an initial state is invalid under model invariants
  and was not expanded, instead of presenting it as an ordinary missing path.
  Root legality remains a blocking failure; mixed-root failures still identify
  a legal root without a path. Native/TLC traces and cached checks retain the
  explanation. (#54)

- Terminal reports count structural errors and preserve literal finding locations
  and messages. Load failures show the source file/line when available and stop
  before sections for checks that never ran. Exit codes are unchanged. (#43–#45)

- `DeadActions` preserves disable-only flag writers when the assessed action's
  guard needs the off state. Previously slicing could omit its enabling path
  and falsely report the action dead, depending on action order and budget.
  Ordinary antitone action/property slices retain the optimization. (#41)

- Multi-root `Reachable` now requires a path from every admissible initial
  state, matching the documented contract. Previously one root's witness could
  produce a false PASS. Converging paths are checked on the graph, not assigned
  to their BFS discovery root. Failures identify a root without a path; partial
  exploration stays INCONCLUSIVE unless all roots have witnesses. TLC checks
  roots separately and retains one representative action trace. Existing models
  relying on existential choice among roots can now fail. (#42)

- Repeated checks and traces now observe nested invariant edits and copies of
  previously checked models. Compiled predicates and presence-dependent
  applicability plans belong to one exploration or verification scan, rather
  than the editable invariant. This prevents false PASS results after changing
  a bound, a nested list, or the referenced instance. (#11)

## [0.1.0] — 2026-11-18

Select checks over a shared model, inspect scoped diagnostics, and use the
verification-boundary fixes below. See the [migration notes](docs/dsl.md#migrating-to-010)
for incompatible literal and truthiness changes and the
[selection contract](docs/cli.md#selecting-checks-over-one-model) for verdict scope.

### Added

- Reproducible fulfillment requirement-change trial over one shared model:
  44 full/selected and sliced/whole cases, including an off-flow cancellation
  without refund. CI compares verdicts, per-query state counts, flow outcomes and
  action counts with the committed record; timing and size observations are not
  gates. The source archive includes the record and runs this check against the
  built wheel. (#37)

- Selected `AlwaysHolds` and `Unreachable` queries can discharge supporting
  invariant proofs after a complete, applicable unconstrained PASS, natively or
  through TLC. Counterexamples and unsuccessful attempts return to constrained
  verification. Root legality, relevant transition defects, explicit invariant
  requests and all-action diagnostics remain enforced; own-root attempts never
  borrow canonical trust. (#28)

- Executable AST coverage inventory and bounded fixed-seed conformance probes
  for slicing, compiled evaluation and disk cache parity, including constrained
  emitted payloads. The source-archive release gate runs both suites. (#14)

- TLC exports supported emitted payload constraints, including optional values,
  instead of refusing every constrained template. It checks the post-state and
  reports invalid payloads without clamping. (#24)
- Select flows, queries and invariant checks through repeatable CLI `--check`,
  MCP `checks`, or Python `validate(..., checks=...)`. `validate_spec` reuses an
  existing Spec without reconstructing or filtering the system's behavior.
  Reports distinguish selected, supporting and unselected checks; canonical
  invariant proofs are selected by dependency; action-defect coverage is retained.
  Unknown/ambiguous selections and empty scenario matches are usage errors.
- Trace accepts matching budget, slicing, cache and TLC settings through the
  shared verification pipeline. TLC traces expose their parsed action sequence
  with unavailable state snapshots explicitly marked, without a native rerun.

- Explicit selections now report unrelated invariant/action defects in
  `model_findings` with bounded `model_coverage`, outside verdict and strict-mode
  aggregation. Requested checks, supporting proofs, relevant defects, structural
  validation and root legality still gate the selected result. Unfiltered checks
  retain their original behavior. This can change a selected check from FAIL/exit 1
  to PASS/exit 0 even while unrelated ERROR diagnostics remain visible.
- Trace exposes the same scoped diagnostics. TLC preserves the transition system
  while selecting defect assertions belonging to the requested proof's dependencies.

### Changed

- Clarified the TLC reporting contract: a transition defect remains in both
  its property's findings and aggregate exploration findings so attribution and
  FAIL/exit 1 are preserved. Section/group counts are not unique-defect counts;
  the property may remain INCONCLUSIVE. This documents existing behavior. (#32)

- **Breaking:** native operand literals are now limited to `None`, `bool`, `int`,
  `float`, `str`, `Enum`, and `InstanceRef`. Declared `Entity` classes remain
  supported identities for parameter filters. Other Python objects, including
  `decimal.Decimal` and `datetime.date` literals that previously worked in native
  checks, now produce `structural.invalid_entry` errors. Specs using these types
  must convert their literals and corresponding modeled field values to supported
  representations. This explicit domain also rejects opaque objects wrapping
  field references, preventing false PASS results. (#14)

### Fixed

- TLC transition defects attempted directly from a root now show
  `(initial state) → action` instead of only the attempted action. Non-empty
  paths, property status and aggregate verdict behavior are unchanged. (#32)

- Selected checks no longer repeat an illegal root as an unrelated model
  diagnostic when a blocking root finding already represents it. Internal
  state provenance survives the exploration cache; later violations, other
  roots and findings without matching provenance are preserved. Verdicts and
  public finding schemas are unchanged. (#29)

- `affects` and dependency-bearing `show` requests return structured errors for
  unsupported nodes/effects through Python, CLI and MCP, with guidance to run
  `analint check`; the CLI exits 1 without a private-exception traceback. (#14)

- Reject unknown symbolic operands and predicate subclasses during structural
  validation instead of accepting them as constants or empty trees. Interpreted
  and compiled evaluation reject unknown symbolic operands, slicing falls back
  to the whole model, and impact analysis refuses unknown effects. Cache encoding
  accepts only audited dataclass schemas; TLA export rejects unknown effects
  instead of silently dropping them. (#14)

- Parameter-family bindings refresh guards, effects, postconditions and payloads
  from the current declaration on each bind/expansion, preserving bound-action
  identity for scenarios and flows. Family-owned memos replace the process-global
  registry; copied families cannot reuse another family's bound instances.
  Existing Specs are not automatically re-expanded after template edits. (#11)
- Transition defects discovered only by TLC now make unfiltered runs FAIL
  (exit 1), matching explicit check selections, instead of leaving the aggregate
  INCONCLUSIVE (exit 4). The target property can remain undecided; diagnostics
  include the attempted action. Custom event constructors and literal strings
  colliding with TLC's null sentinel are explicitly refused.
- Symbolic DSL expressions now reject Python boolean conversion (`and`/`or`,
  `if`, chained comparisons) with explicit guidance instead of silently dropping
  conditions. Constrained symbolic event templates still load, with value
  validation deferred until materialization. ([#15](https://github.com/angru/analint/pull/15))
- Persistent MCP tools read current model sources in a fresh worker per request,
  including same-size/same-timestamp edits. Unexpected worker failures retain
  bounded error diagnostics. ([#16](https://github.com/angru/analint/pull/16))
- Explore and trace return load errors when a what-if hypothesis fails to load,
  instead of returning an artifact of the unpatched model. ([#17](https://github.com/angru/analint/pull/17))
- Compiled action plans are scoped to an exploration and rebuilt for later runs,
  so declaration edits cannot reuse stale guards or effects.
  ([#18](https://github.com/angru/analint/pull/18))
- Previously passing `AlwaysHolds`, `Unreachable` and `NoDeadEnd` checks now
  return `INCONCLUSIVE` (CLI exit **4**) when an event-payload subscriber is
  excluded from the explored slice (or the whole model with `--no-slice`).
  CI scripts must handle this exit code rather than treating those checks as
  proved. A `Reachable` search without a witness and `NoDeadEnd` failures also
  remain inconclusive when missing transitions could change the answer.
  Already found reachability witnesses and safety counterexamples remain
  conclusive.
- Invalid materialized event payloads now produce `transition.field_constraint`
  findings and failing scenarios/flows instead of escaping as exceptions.
  Payloads retain non-clamping event-construction semantics; unexpected
  constructor errors are evaluation findings. TLC checks supported payload bounds
  and explicitly refuses unsupported exports. ([#20](https://github.com/angru/analint/issues/20))
- Concurrent TLC runs now isolate Java's extracted standard-module files per
  invocation, preventing shared temporary-file races between agents or MCP
  workers. ([#23](https://github.com/angru/analint/issues/23))

## [0.0.7] — 2026-11-10

### Added

- Compact check JSON via `--format json --compact` or MCP `compact=true`.
  Findings are grouped by code, severity and expected disposition within each
  check result, with full counts and up to three examples per group.
  The Kubernetes admission regression produces 98.69% less JSON in compact
  mode. ([#6](https://github.com/angru/analint/pull/6))

## [0.0.6] — 2026-11-10

Inspect queries and parameterized action families and classify findings by stable
diagnostic code. This release includes the automated artifact checks and Python
3.15 CI coverage.

### Added

- Stable diagnostic codes on every JSON finding (`code`, e.g.
  `structural.no_scenarios`, `transition.pre_failed`) in `check` reports and
  exploration artifacts, documented in the CLI reference. Rejection reasons in a
  passing `Expect.FAIL` scenario carry `"expected": true`. Verdicts are
  unchanged. The `check --cache` format is bumped, so old entries are ignored.
  Existing Python calls to `analint.reporter.Finding` can omit the code.
  ([#5](https://github.com/angru/analint/issues/5))
- Query inspection with `show query ID`: type, predicate/goal, declared budget
  and effective declarative roots, without enumeration or verification.
  Singular `show query` and `show entity` list the same ids as their plurals.
- `show action FAMILY_ID` resolves declared parameterized action families,
  including those with no variants. It shows domains, static `where`, the shared
  contract, existing concrete variant ids and related scenarios/flows. Concrete
  action lookup retains its format and takes precedence. Both inspection
  features share the existing v1 JSON contract through CLI and MCP.
- One release-acceptance entry point, `scripts/check_release.py`, shared by
  Quality CI and the publishing workflow on Python 3.12–3.15. It checks clean
  CLI installs, verdict/exit-code agreement, cache/what-if parity, real MCP stdio
  calls and focused tests executed from the source archive against the wheel.
  Strict metadata/tag checks reject mixed or stale artifacts. Registry jobs
  require verification of the exact uploaded build artifacts; manual Publish
  runs can use `verify_only=true` to exercise the gate without an upload.
- Dedicated TLC conformance CI job with Temurin Java 17 and the official TLA+
  1.7.4 JAR pinned by SHA-256. Missing tools fail the preflight; the existing
  backend, fixed-root, scoped-key and initial-presence tests run against TLC.
- Python 3.15 in the test and clean-install CI matrices and package classifiers.
  The minimum supported Python version remains 3.12.

### Changed

- Refresh the locked Pydantic/core and required typing dependencies so the
  Python 3.15 development install uses a native wheel instead of building core
  from source.

## [0.0.5] — 2026-11-06

Complete impact-analysis output for initialization, expressions and scoped
presence without changing transition semantics or inspection schema versions.

### Fixed

- Impact analysis includes explicit and default field initialization by `Create`,
  preserving writer-to-scenario links and entity writer summaries (issue #4).
  Create field entries identify `explicit` or `default` initialization; deletion
  is reported as a presence change rather than a field assignment.
- `affects` and entity descriptions include reads from effect RHS expressions,
  old Add/Subtract targets, emitted payload expressions and lifecycle guards.
  Nested arithmetic, finite quantifiers and aggregates contribute dependencies;
  expression-based event bindings and payload-only scenarios are no longer omitted.

### Added

- Additive presence metadata in the existing v1 inspection schemas: action
  `presence_reads`/`presence_writes` and entity
  `presence_read_by`/`presence_written_by`. Membership-only invariants now name
  their entity in inspection output. Key literals remain independent of state.

## [0.0.4] — 2026-10-30

Declare fixed initial worlds, use scope keys as domain values, and make empty
initial scopes explicit. Existing scope defaults and transition semantics stay
unchanged. The OAuth and Kubernetes examples use the new APIs; their instance
labels and expanded action IDs change, with equivalent reachable behavior.

### Added

- Fixed initial relations: `Initial(given=[...])` or `Initial(vary=[], ...)`
  builds one candidate from defaults plus the supplied snapshots, with the
  usual `where` filtering and fail-closed errors. `Initial()` uses defaults.
  Non-empty `vary` retains its existing multi-root semantics.
- `Key(ref_or_param_or_bound)` exposes the declared scope key as a
  state-independent value expression, including for absent slots. It supports
  parameter filters, finite quantifiers/aggregates, effects and event payloads,
  compiled predicates, property slicing, persistent cache and exact TLC export
  (or explicit refusal for values TLC cannot encode).
- `Scope(..., initially_present=False)` opts into absent canonical/query defaults.
  Explicit snapshots override the policy; the default remains present and
  scenario/flow partial worlds retain their existing behavior. Read-only scope
  metadata includes `initially_present` as an additive JSON field.

### Changed

- OAuth and Kubernetes use domain Enum values as scope keys and `Key(...)` in
  place of parallel identity parameters. Kubernetes declares its Pod scope
  initially absent. Their complete graphs are unchanged up to the documented
  key/action-id renaming: OAuth 1,169 states / 2,256 edges, Kubernetes 1,792
  states / 13,008 edges. Scoped labels and expanded action IDs change; the
  exploration/trace schema versions and scalar encodings stay the same.

### Fixed

- TLC preserves Python scalar equality for string-based Enum and IntEnum
  values, including `Key(...)` expressions compared with their underlying
  strings or integers. The previous symbolic encoding could incorrectly prove
  an unreachable query after Python exhausted its state budget. Regression
  checks pin the same failing verdict and trace through the fallback. Floating
  Enum subclasses are explicitly refused by TLC, like ordinary float values.

## [0.0.3] — 2026-10-30
Adds persistent exploration caching and incremental exploration without changing
the declared DSL semantics or the versioned JSON contracts.

### Added

- Dedicated documentation pages for the first-spec tutorial, verification
  concepts, DSL and CLI references, MCP tool arguments and examples gallery.
  Documentation CI now validates pull requests with a strict site build and
  executes the tutorial, its planted-defect counterexample and its hypothesis.
  Source distributions include those documentation sources so the shipped
  tutorial tests can also run from an extracted archive.
- `check --cache` (MCP `cache`): explorations are stored on disk
  (`~/.cache/analint`, `$ANALINT_CACHE_DIR`), keyed by a digest of their
  slice, roots, budget and the engine source. A repeated check explores only
  the slices an edit touched, and reports exactly what a fresh run reports.
  On the broker benchmark a warm run takes 0.6–1.0 s instead of 2.7–5.3 s.

### Changed

- Exploration skips work that cannot change the result. An action a guard
  rejected stays rejected in a successor whose transition wrote nothing the
  guard reads, and a successor re-checks only the invariants that read what
  the transition wrote. Graphs and findings are identical; `check` is
  1.2–1.55× faster on the broker benchmark.

### Fixed

- The optional MCP extra is constrained to SDK 1.x, whose `FastMCP` API the
  server uses. A fresh install previously selected incompatible SDK 2.x and
  failed to start; clean-install CI now checks server tool discovery.
- Source distributions include the benchmark models and scripts required by
  their shipped tests. CI now collects the archive's tests against a clean
  wheel installation, catching missing test inputs before release.

## [0.0.2] — 2026-10-11

Scaling release: each check runs on its own slice of the model, states take
far less memory, and checks the budget cannot finish can be handed to TLC.
One breaking change: the model is exactly what `Spec` lists.

### Added

- **Property slicing** (research/34 §5): `check` verifies every invariant and
  query on its cone of influence instead of the whole model. Specs with
  independent processes no longer pay for the product of all of them. The
  result is exact: a conformance test pins it against the whole-model path on
  every example. JSON reports each check's `slice`; `check --no-slice` (MCP
  `slice=false`) restores whole-model exploration.
- Slices skip writers that only switch a flag off (a spent one-time code, a
  closed profile): processes that share such a flag no longer join each
  other's slices. Exact; NoDeadEnd and properties reading the flag keep them.
- `check --tlc` (MCP `tlc`, research/36 R6): invariants and
  Reachable/Unreachable/AlwaysHolds queries that the budget left INCONCLUSIVE
  are exported, on their slice, to TLA+ and decided by TLC (`backend: "tlc"`).
  The export mirrors the kernel exactly and refuses what it cannot mirror; a
  TLC-gated test pins state counts and verdicts against analint.
- An INCONCLUSIVE result names the numeric fields in its slice that actions
  change with no Field bound in that direction (the usual reason a state
  space never closes). If there are none, it suggests raising `max_states`
  or `--tlc`.
- `check --max-states N` (MCP `max_states`) overrides every exploration budget
  for one run.
- `analint trace` accepts a failing invariant: a canonical counterexample with
  state diffs (`analint.trace/v1`, with `invariant` in place of `query`).
  Traces follow the slice `check` decided on; `--no-slice` traces the whole
  model.
- Per-check timing: `elapsed_ms` in JSON, elapsed time in terminal output.
- Warning for a behaviour object defined in a spec module but not part of the
  model.
- `examples/broker`: a generic retail broker (verification, trading accounts,
  payments) as one `Contract` per process — the scaling benchmark.

### Changed

- **Breaking (research/35 step 4):** the model is exactly what `Spec` and its
  imported `Contract`s list. Module globals are no longer scanned for
  membership, and there is no per-field mixed mode; entities, events, scopes
  and inline lifecycles are derived from the behaviour that references them.
  A `Spec` that lists no behaviour is an "empty model" error, and a defined
  but unlisted action, invariant, scenario, flow or query is reported as an
  orphan. Migrate with `Spec(..., actions=[...], scenarios=[...], ...)` or one
  `Contract` per process. `--what-if` still merges its file's objects.

- The summary separates budget-exhausted invariants (`inconclusive`) from
  invariants that could not be checked at all (`not checked`). JSON adds
  `invariants_inconclusive` and `invariants_not_checked`;
  `invariants_unchecked` remains their sum.
- Quantified and aggregate invariants are evaluated over the present members
  of a Scope; an absent member no longer makes them inapplicable. A direct
  read of an absent slot still skips the invariant, as does a member missing
  from a scenario `given`.
- Explored states take 8–15× less memory: a state is a compact key, and its
  context is rebuilt on demand (research/36 R4).
- Exploration is about 5× faster on whole-model runs (shared canonical
  exploration, copy-on-write effects, cached guard plans and state layout).
  Guards and invariants are also compiled into closures, which mirror the
  interpreter (another ~1.8×).

### Fixed

- An invariant never applicable in a *capped* exploration was reported
  NOT_CHECKED ("never evaluable") instead of INCONCLUSIVE.
- A parameterized action without an explicit `id` composed through
  `Contract` + `Spec(imports=...)` kept empty instance ids.
- A long-lived process (MCP, repeated `--what-if` loads) could bind a
  parameterized action from a collected one whose memory address was reused.

## [0.0.1] — 2026-06-21

First public release. The engine and CLI are mature and covered by an extensive
test suite; this release makes them installable and documents their scope.

### Added

- **DSL** for declaring system behaviour in Python: `Entity` with field
  constraints, `Invariant`, `Action` (`pre` / `effect` / `post` / `emits`),
  `Event`, `Lifecycle`, `Scenario`, `Flow`, parameterized actions
  (`Param`), finite quantifiers/aggregates, `Scope` multiplicity, and `Spec` as
  the top-level aggregate.
- **Validator** with a single transition kernel shared by scenarios, flows, and
  the explorer; structural validation; scenario execution; executable multi-step
  flows.
- **Bounded reachability engine**: BFS over a finite state graph with reachability
  queries (`Reachable`, `Unreachable`, `AlwaysHolds`, `NoDeadEnd`, `DeadActions`),
  state-diff witness/counterexample traces, and a deterministic
  `analint.exploration/v1` artifact.
- **CLI** `analint`: `check`, `show`, `affects`, `explore`, `trace`, with
  `--what-if` hypothesis testing, terminal and JSON output, and meaningful exit
  codes.
- **MCP server** (`analint-mcp`, optional `mcp` extra) exposing the same surface
  to AI agents.
- **Examples** spanning business analytics, game/narrative rules, and two external
  evidence models (GitHub branch protection, OAuth 2.0 auth-code + PKCE), plus a
  project-sized Kubernetes ReplicaSet dogfood.

### Scope and honesty

- Verification is **bounded reachability** over a finite state space: it checks
  safety and reachability and reports a three-valued verdict
  (`PASS` / `FAIL` / `INCONCLUSIVE`), preferring `INCONCLUSIVE` / `NOT_CHECKED`
  over a silent pass.
- It deliberately does **not** model liveness or temporal "eventually"
  properties. This is a scope boundary, not a defect.

[0.0.4]: https://github.com/angru/analint/releases/tag/v0.0.4
[0.0.3]: https://github.com/angru/analint/releases/tag/v0.0.3
[0.0.2]: https://github.com/angru/analint/releases/tag/v0.0.2
[0.0.1]: https://github.com/angru/analint/releases/tag/v0.0.1
