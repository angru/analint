# CLI reference

The examples below use the [tutorial model](getting-started.md). Replace `.`
with a directory containing `spec.py` or the path to an entry-point Python file.
Run `analint --help` or `analint COMMAND --help` for installed-version options.

## check

```bash
analint check .
analint .                         # shorthand
analint check . --format json
analint check . --format json --compact
analint check . --strict
```

Checks loading and structure, scenarios, flows, invariants and queries.
The overall verdict includes all of these stages. Within a check, repeated uses
of the same expressions and actions share preparation across scenarios, flows,
and verification. Each invocation sees the current spec declarations.

| Option | Meaning |
| --- | --- |
| `-f, --format terminal\|json` | Select human-readable or JSON output |
| `--base REV` | Focus `never_fired` notes on actions affected by changes since a local Git commit, retaining other gaps separately |
| `--full` | With `--base REV`, include source change review in the verdict (5-second default deadline) |
| `--compact` | Group findings and count selection inventories (requires `--format json`) |
| `--explain-invariants` | Show applicable invariants and missing inputs at each checked scenario and flow state |
| `--only ID`, `--check ID` | Select a scenario, flow, query or invariant. Repeat to combine. |
| `-s, --scenario ID` | Run only the named scenarios plus any explicit `--only` selections. Repeat for multiple ids. |
| `-t, --tag TAG` | Filter scenarios by tag; repeat for multiple tags |
| `--strict` | Warnings fail the run |
| `--what-if FILE.py` | Merge hypothesis objects for this invocation |
| `--max-states N` | Override canonical, query and change-rule budgets with a positive integer |
| `--no-slice` | Use whole-model exploration instead of property slices |
| `--prove` | Also attempt [inductive safety proofs](#inductive-safety-proofs) with Z3 |
| `--fast` | Use the engine portfolio and learn routes in `analint.lock` |
| `--no-fast` | Force stock exploration, even when a lock exists |
| `--locked` | Require up-to-date learned routes and keep the lock read-only |
| `--tlc` | Hand supported INCONCLUSIVE properties to TLC |
| `--tlc-timeout SECONDS` | Timeout per exported TLC check, at least 1 second; default unlimited |
| `--cache` | Since 0.0.3: persist/reuse explorations of unchanged slices |
| `--deadline SECONDS` | Limit elapsed time across all phases of validation on POSIX |
| `--coverage-seconds SECONDS` | Share one time allowance across sliced action checks on POSIX |
| `--explain-work` | Report graph reuse, engine stage timings and change-rule fallbacks |

A scenario-only selection runs the selected scenarios after structural
validation and skips canonical root expansion, lifecycle fixture warnings,
and separate flow, invariant and query checks. A tag-only filter keeps the
full check and filters scenario execution.

Action `ensures` rules have their own reachability checks. A violation or
evaluation error is reported under `exploration` at `action:<id>`, with the
action path through the offending edge. Use `--fast` to try symbolic rule
checking. Separate rules on an action can share a BDD graph when they retain
the same transitions and differ only in singleton fields that are fixed
throughout exploration and agree across its roots. Witnesses still use each
rule's own slice. If a combined root domain is too wide, the checker can verify each
group of roots that agrees on fields no action can change. If any group remains
undecided, stock checks the full root set and any replayed violations remain
visible. The informational `fast.ensure_fallback` finding gives the rule,
root source and reason.
Incomplete coverage reports `transition.ensure_not_checked` and
prevents an overall PASS. TLC can decide supported state properties while
change-rule coverage remains incomplete.

### Inductive safety proofs

Install `analint[smt]` and run `analint check . --prove -f json`. This experimental
pass checks `Invariant`, `AlwaysHolds` and the negation of each `Unreachable`
target. It leaves the ordinary verdict, exploration limits and exit code intact.

For example, suppose a counter starts at zero and increments up to four.
With `explore_pre=[Counter.n < 2]`, exploration stops at two. An invariant
`Counter.n <= 2` passes that search. Induction considers the step from two to
three and reports the action with the relevant fields before and after the step.

Read `induction.properties` by qualified ID, such as `invariant:small`.

| Status | Meaning |
| --- | --- |
| `proved` | The property holds at every root in its scope and every accepted step preserves it together with its supporting lemmas. |
| `not_proved` | A root fails, a hypothetical step breaks the property, or the solver could not decide in time. |
| `unsupported` | A required translation, initial state or solver was unavailable. |

A hypothetical step can start in an unreachable state. Check its inputs
and try to reproduce it from a declared root before changing a business rule.
If a missing fact rules out that state, try a helper invariant with `--what-if`.
It must itself survive induction. After any failed proof the checker retries
the remaining properties without the failed assumption.

An `AlwaysHolds` or `Unreachable` query starts at its own `given`, `given_any`
or `initial`. Without one it starts at the canonical roots. Adding a separate
query that starts with an open door therefore leaves a closed-door query's
starting conditions unchanged. Invariants still cover the canonical roots
and all supplementary query roots, as in ordinary validation.
`induction.roots` counts the starts collected across the selected scopes.

A selected property can help prove another only if it holds at **every**
root of the target and survives induction there with all its dependencies.
Use repeated `--only` options to include helpers in a focused check.
Scenario and flow fixtures are checked separately.

The step uses mathematical integers subject to declared field constraints,
ignoring `explore_pre`, `explore_states` and state-count budgets. Action
parameters still range over the declared values. The proof covers safety
under accepted transitions. It gives no guarantee of progress, action
availability, absence of transition defects or correctness of the specification
itself. The solver gets up to five seconds per step within a 120-second proof
budget. The overall `--deadline` also applies.

A full `--fast --prove` run records proved IDs in the optional `[proofs]`
section of `analint.lock`. A full `--prove` run with a writable route lock
can add IDs there too. Older versions that reject unknown lock sections
require an upgrade before sharing this file. `--locked --prove` recomputes
proofs read-only. Check `induction.lost` for previously proved IDs that
no longer have a proof, including removed properties on full runs.
An ordinary check preserves this inventory. Remove an obsolete expectation
explicitly after review. Proofs are always recomputed when requested.

### Choosing verification engines

```bash
analint check ./my-spec --fast
analint check ./my-spec
analint check ./my-spec --locked
```

The first command enables the portfolio and creates `analint.lock` beside the
resolved entry point. The portfolio defaults to trying binary decision diagrams
(BDDs), optional SMT-BMC for witness checks, and stock exploration. It records
engine routes for each invariant and query. The BDD engine replays witnesses
through the transition kernel. Scenarios, flows, action defect coverage, and change-rule coverage keep
their own verification rules.

BDD checks with the same slice and projected graph inputs share its graph
within one command. Different slices can reuse action preparation, small
inferred domains, and circuits with matching field encodings. Each check
still uses its own selected roots and reports its own state count.

Change rules on the same action share graph preparation when their slices
match. BDD gives each action and root group one 20-second allowance for its
proof attempts, including retries on immutable root partitions. Rules that
still need stock and have the same slice share one search up to that root
group's state budget. Each rule retains its own result and counterexample.
An unfinished search leaves each undecided rule incomplete.

When independent value sets grow too large for related integer updates, BDD
can infer a small domain from a bounded search of the field's dependency slice.
This handles balances incremented under a shared cash guard and hedge legs
reduced by the matched volume. The BDD validates the encoding against reachable
edges. If the slice search cannot finish within its budget or the encoding
overflows, the portfolio follows its usual fallback rules.

Single-field `explore_states` bounds can keep an assignment's encoded domain
within 1,024 values even when an `If` arm's result is wider. The transition
circuit still uses the full result for business checks before applying the
state filter. Inference also limits ordinary arithmetic pair enumeration to
150,000 operand pairs. It can infer larger integer sums and differences with
an exact bitset when their span is at most 4,096 steps of the common stride.
Arithmetic circuits have their own 150,000 operand-pair limit.

For an invariant whose slice includes event-gated actions, BDD can try a
safety proof with their payload-independent effects enabled regardless of
their event guards. The proof covers transitive effects through other
actions. An unsafe or unsupported proof leaves the check to the usual
fallback. Reported state counts, action coverage and witnesses still come
from concrete exploration, which excludes event-gated actions.

A plain check with a lock runs each check on its learned engine. On a miss it
tries the normal portfolio and updates the lock. A plain check without a lock
uses stock. The digest covers the check's logical slice, root snapshots,
matching profile rule, and effective budget. Moving the checkout preserves
matches. Full runs prune obsolete entries for their entry point. Selected runs
merge their entries. The lock is sorted and can be committed with the spec.

Use `--locked` in CI to require current entries for the requested work.
Missing, stale, and invalid entries are usage errors (exit 2). An engine that
cannot decide reports `INCONCLUSIVE` without a fallback for that obligation.
Mixed results and most inconclusive results record a portfolio entry so verification
reruns the configured engines. When the portfolio ends in stock after SMT exhausts
its budget or declines the model, the lock can retain stock even if its search is
inconclusive. Each rerun still checks the obligation under the same budgets.
An SMT time limit depends on the machine, so a lock learned on a loaded machine
can pin stock where SMT would decide elsewhere; delete that entry and rerun
`check --fast` to retry SMT.
Unavailable engines allow a decisive fallback to be learned. A replay mismatch
prevents learning a new route. Checks without buildable roots report their usual
diagnostics and require no route. A complete search that finds an invariant
never applies can still record its engine.
Invocation overrides (`--profile`, `--engine`, `--max-states`, and `--what-if`)
leave the lock read-only and are incompatible with `--locked`.

An optional `analint.toml` beside the resolved spec entry point sets preferences.
Use `--profile PATH` to replace that file for the run, and repeat
`--engine SELECTOR=ENGINE` to override preferences from the command line.

```toml
[fast.engines]
"invariant:*" = "bdd"
"query:Reachable" = { engine = "auto", max_depth = 24 }
"query:refund_possible" = { engine = "bdd", strict = true, timeout_seconds = 8 }
```

Engine selectors accept bare and qualified query and invariant IDs, plus
`contract:ID`, `invariant:*`, and query-type groups such as `query:Reachable`.
Within each source, an exact ID takes precedence over a group. Command-line
rules take precedence over profile rules. Resolve selectors against the composed
model before applying `--only`. Conflicts at equal specificity and selectors
that match no eligible check are usage errors (exit 2).

`auto` tries BDD, SMT-BMC and stock for `Reachable` and the live portion of
`DeadActions`. A pre-flight puts SMT first on slices whose small additive steps
span a wide integer interval. Other checks try BDD and stock. A concrete
preference starts with the named engine, and `stock` goes directly to stock.

Install `analint[smt]` to enable the optional Z3 solver. SMT-BMC accepts integer,
boolean and enum fields, bounded slot presence, guarded `If`, finite `Lookup`,
finite quantifiers and counts, linear arithmetic, and multiplication and Python
floor division with a small finite operand. It applies the same exploration limits and simultaneous effects
as the stock checker. `Reachable` requires a replayed witness from each distinct
root and a proof that its goal predicate is total. `DeadActions` merges replayed
firings, including self-loops, with exact coverage. A dead verdict requires
complete exact coverage for that action.

SMT-BMC defaults to 24 edges and two seconds per check. Set `max_depth` and
`timeout_seconds` on an `auto` or `smt-bmc` profile rule to adjust those bounds.
An exhausted budget, an unsupported model or a missing solver leaves the
obligation open for the next engine. A concrete rule with `strict = true`
reports `INCONCLUSIVE` if that engine cannot decide. `--strict` continues to
treat warnings as errors.
BDD attempts have a 20-second per-check deadline by default, with tighter
internal limits. Use `timeout_seconds` on a BDD or auto profile rule to adjust
that deadline. Stock exploration uses `--max-states` and can also stop at a
per-check `timeout_seconds` on an explicit stock rule.

Profiles and engine overrides apply in portfolio mode. In that mode,
decided query and invariant results report `backend` as `"bdd"`, `"stock"`, or `"smt-bmc"`.
Their ordered `attempts` list records each engine, rule source, outcome, reason,
elapsed milliseconds, and bounds. A learned route reports `source: "lock"`
on its first attempt. An SMT firing attempt also reports `fired`, mapping
expanded action IDs to replay lengths. Terminal output summarizes engine
fallbacks on one line.

On first use, analint builds its bundled C source with the system compiler on
macOS and Linux. It keeps the library in a private per-user cache. If using the
default cache raises an OS error, analint tries `$TMPDIR/analint-fast-<uid>`
(using the system temp directory when `TMPDIR` is unset). Set
`ANALINT_FAST_CACHE_DIR` to choose an owned, mode-0700 directory. An error in
that directory makes the BDD engine unavailable.

If the native core cannot be built or loaded, analint prints one warning to
stderr when first trying BDD. The warning
includes the first line of any compiler diagnostic. The terminal summary
counts the warning and labels it `fast backend unavailable`. JSON includes
the same warning as `fast.unavailable` in `exploration`.

The symbolic backend reuses completed coverage summaries and keeps recent BDDs
in a memory-bounded cache within each run. Integer domains can retain coarse or
sparse values throughout inference. If inference times out, analint prints one
stderr notice for the run and records `fast.inference_timeout` in JSON. It can
still check smaller slices symbolically. When a root or a single unambiguous
edge supplies a witness, the backend can replay it without restricting all
event relations to the reached states. For longer paths it meets a bounded
forward prefix with backward layers in the reached states, then replays a
shortest path from an admissible root. If the query hits a native BDD limit
after reachability is complete, the engine can transfer the reached states
to a fresh arena and retry the decision once within the same route deadline.
If a native BDD limit forces fallback,
analint prints one stderr notice per run and records a `fast.limit_reached`
finding with the check location and reason. With a lock in use or being
learned, BDD resource limits and inference timeouts are informational so a
learned fallback preserves the `--strict` verdict.
`--no-slice`, `--tlc`, `--tlc-timeout`, `--cache`, `--explain-slice` and
`--explain-recovery` suppress implicit portfolio activation. They are incompatible
with explicit `--fast` and `--locked`. Use `analint trace` for standard checker traces.

### Selecting checks over one model

Use `--only` for any kind of check. Each selection retains all declared
actions, constraints and roots. Try these from a source checkout.

```bash
analint check benchmarks/shared_checks.py --only reserve_example
analint check benchmarks/shared_checks.py --only scenario:reserve_example --only flow:checkout
analint check benchmarks/shared_checks.py --only query:shipment_keeps_reservation
analint check benchmarks/shared_checks.py --only checkout --only can_ship --max-states 100
```

Bare IDs must be unique across all four kinds. Use `scenario:ID`, `flow:ID`,
`query:ID` or `invariant:ID` to disambiguate. Repeats are deduplicated.
`--check` is an alias for `--only`. The existing `--scenario ID` option adds
a scenario to the same selection.

With only scenarios selected, each step still checks applicable invariants
and change rules. The run skips flows, global invariant and query checks,
canonical exploration and engine routes in `analint.lock`.
`--tag` narrows the selected scenarios. If no scenario IDs were supplied,
it selects all scenarios with matching tags. A tag alone keeps the full
check and filters its scenarios. Unknown IDs or tags, ambiguous IDs and
empty intersections fail as usage errors (exit 2).

Structural validation always covers the whole model, including unselected
behavior. Flows keep their own `given`; queries keep their declared roots or the
canonical initial relation. No selection changes roots or mutates budgets.

An explicit `--only` run decides the requested checks and assesses the actions
in their slices. Query-owned roots also receive diagnostic invariant checks,
which can explore additional slices. Their incidental findings go under
`model_findings`. Invariants keep the same transition graph for every check.
`--no-slice` explores the whole model instead of per-property slices.

The verdict and exit code aggregate only the requested checks and transition
defects within their covered action slices. **0.3.0:** sliced selections explore the
selected slices and action-slice defect coverage. For example,
`analint check benchmarks/independent_checks.py --only safe_a` passes and
identifies `bump_b` as unassessed, while the unfiltered check fails on B's
invariant. Flow-only requests check applicable invariants at each step and skip
global exploration.

Findings outside the selected dependencies that are encountered during this
work still go into **`model_findings`**. These findings retain severity, code,
location and trace text and affect neither the selected verdict nor `--strict`.
**`model_coverage`** reports bounded reachability coverage, including root sets,
exploration/state counts, caps and excluded actions. The counts include reused
graphs and successful safety proofs and exclude unsuccessful speculative
attempts. `model_coverage.scope` is `selected_slices_from_verification_roots`
for sliced selections (including whole-model fallbacks) and
`actions_from_verification_roots` with `--no-slice`.

Structural errors and load failures remain blocking. Outside scenario-only
runs, invalid declared initial relations also block the verdict.
Initial states that violate an invariant are still expanded normally
for queries; invariant violations and evaluation errors fail their invariant check
with one shortest witness per root set without blocking unrelated checks. Use
`--compact` to group repeated findings without treating the group count as a
count of unique defects.

#### Exploration limits

Every invariant and query includes a boolean `exploration_limited` in full
and compact JSON. It is true when the model uses `explore_states` or an
action in the checked slice has `explore_pre`. A limit can apply even if
the action fired. The flag does not say whether any transition was cut.

The terminal marks affected checks and reports `PASS within exploration limits`
when any passing property used limits. JSON keeps `verdict: "PASS"` and the
same exit status. The summary counts passing properties under limits
(`limited_passes`), expanded actions with `explore_pre` across the model
(`limited_actions`) and global `explore_states` predicates (`state_limits`).
Use `show` to inspect these predicates. Exercise excluded paths with a flow.

Both `NoDeadEnd` and `DeadActions` evaluate only the transition graph: `NoDeadEnd`
slices to its goal (including terminal locks), and `DeadActions` explores the
whole model. Unknown dependency analysis falls back to the whole model. No action
or invariant is removed from the model.

Full JSON reports for filtered runs include a `selection` object with `requested`,
`supporting`, `not_selected`, `dependencies`, full `model_actions`, `action_coverage`,
selected-scope `excluded_actions`, effective `options` and `budgets`. Explicit
check selections also list `covered_actions` (included in bounded reachability
coverage at one or more verification root sets) and `unassessed_actions`
(outside that coverage). Transition defects and fireability of unassessed
actions are outside the report's reachability scope. Actions excluded within
the covered slices are listed separately in `model_coverage.excluded_actions`.
Dependencies identify actions used by each check, including whole-model
fallback. See [compact findings](#compact-findings) for the corresponding counts.
Caps and exclusions can limit coverage within a slice.
Found witnesses and counterexamples remain conclusive.

Each sliced check spends its budget on its own dependencies. For example, a
safety check with a large budget and a witness check with a small budget can
both pass even if extra exploration would find a defect in an action only
the witness depends on. With `--no-slice`, the safety check's larger
whole-model exploration can discover that defect, which then blocks the
combined verdict when the checks share verification roots.

A selected PASS establishes only its reported scope. `--strict` still applies to
warnings in verdict-bearing sections, including structural warnings about the
whole model.
Run an unfiltered check for full validation. A selection is only as cheap as
its slices: when a selected property's slice spans most of the model (for
example, 32 of 33 actions because every action touches a shared balance), the
selection explores about as much as a full check and is not faster.
`benchmarks/safety_bridge.py` demonstrates a passing local safety query whose
bridge invariant need not pass for `safe_a` to hold. The selected
run passes while the unfiltered run fails; no system actions are removed.

The cache directory defaults to `~/.cache/analint`; set `ANALINT_CACHE_DIR` to
override it. Caching does not change findings or completeness. Timings measure
performed work, so a reused exploration is cheaper than a fresh one.

### JSON reports

`check --format json` returns `analint.check/v1`. Read `verdict` and `passed`
before inspecting individual results. `passed` is true only for an effective
PASS, including the effect of `--strict`.

| Field | Contents |
| --- | --- |
| `spec` | Root id and name |
| `load_errors`, `structural` | Load problems and structural findings |
| `scenarios`, `flows` | Example/journey results and findings |
| `invariants`, `queries` | Per-property status, state count, trace and findings |
| `exploration` | Findings encountered while exploring transitions |
| `summary` | Aggregated counts, including inconclusive and unchecked invariants |

Property results can include `slice`, `elapsed_ms` and a `backend` of `"tlc"` or `"fast"`.
`elapsed_ms` measures incremental work for that property; shared exploration is
charged to its first consumer, and invariant retries are included. Query timing
includes safety attempts (even discarded attempts) and action coverage requested
by that query. Model preparation and invariant-phase shared action coverage are
excluded. Summing these timings does not give total command time.

**0.3.0:** invariant, `Unreachable`, `Reachable`, `DeadActions` and
`NoDeadEnd` results can include a `model` object. Its `relation` describes
the decision:

- `over-approx` means a projected safety proof or a `NoDeadEnd` PASS
  certified by projected recovery ranks.
- `under-approx: replayed` means concrete evidence confirmed a witness.
  A `DeadActions` PASS with projected firing attempts uses this value
  even when some actions were assessed by exact exploration or a bounded
  concrete firing prefix.
- `exact` means exact verification decided the result. A `DeadActions`
  FAIL with projected firing attempts uses this value for the combined
  assessment, even when there was no query-wide exact retry.
- `null` means the attempts left the check inconclusive.

### Actions that never fired

A passing invariant or query can have a `never_fired` object in JSON, for
example `{"canonical": ["refund"], "query:after_close": ["send"]}`. Each list
covers one set of starting states. A flow, scenario or another query that ran
`refund` leaves the canonical gap intact. The terminal previews one group or counts distinct IDs with a gap in at least one group.
These notes have no effect on the verdict or `--strict`.

Stock and BDD report actions in the property's slice that never entered from
any explored state in that group. A shared larger graph does not add unrelated
actions. Exploration limits still apply. The report skips incomplete graphs,
excluded transitions and proofs without exact firing evidence. A missing note
does not guarantee that each input value was tried, or that any action
succeeded. Use a multi-step flow with the relevant inputs to test the change.

For a rule change, run `analint check . --base main -f json`. This still
runs the full requested selection, with the same verdict and lock behavior.
For each property, `never_fired` contains gaps for the selected action IDs
and `never_fired_outside_scope` retains all other gaps. Both full and compact
JSON retain the original root groups and omit empty lists and objects.
Together the two groups contain all the firing evidence from an unfiltered
check. The terminal names short focused lists next to each property and
summarizes longer lists across checks. JSON includes
`never_fired_scope.base` (resolved commit) and `never_fired_scope.actions`
(concrete IDs considered, including parameter bindings).

The comparison follows the same local source declarations as `impact` and
the registered consumers of shared rules as in `refs --actions`. It reads Git
objects without executing the base or running its checks, and ignores
formatting, comments and line shifts. A gap can predate
the change; an unchanged downstream action can also stop firing because an
earlier action or exploration limit changed. Source paths can include
unchanged behavior and miss registration changes, dynamic declarations,
loops, downstream actions or separate `--what-if` files. Compare the scope
with the diff and review both groups. If the comparison detects syntax edits
but selects no registered actions, the terminal and optional JSON
`never_fired_scope_note` report the unresolved selection, even without gaps.
With edits, the terminal previews short outside lists or counts distinct
outside IDs across checks with a JSON pointer. For a comparison with no
detected edits, it only counts outside IDs, if any. These are informational
notes and do not affect the verdict or `--strict`.

### Full change review

```bash
analint check . --base main --full -f json
```

This opt-in mode runs the normal unfiltered check of the current model and
compares source with the resolved Git commit, without executing historical
Python. It requires `--base` and is incompatible with `--only`/`--check`,
`--scenario`, `--tag` and `--what-if`.

Full review shares a five-second wall-clock deadline across loading, Git
comparison, validation and all review trials and solver comparisons. On POSIX,
use `--deadline 60` to allow more time, or any finite positive value to override
the default. If the deadline expires, the partial report retains completed
evidence and identifies unfinished work. Rerun against the same base with a
larger deadline to review it.

Full review follows top-level local imports and package initializers in each
revision. It also compares local Python sources already loaded by the current
check, including imports inside conditionals or functions, against their Git
versions where present. This extra coverage excludes modules in `.venv`,
`site-packages` and `dist-packages`. Full review reports a comparison error if
a loaded local module lacks a readable regular `.py` file. The inventory
covers top-level declarations within the spec directory. Historical imports
hidden behind runtime control flow can still be missed if the current check did
not load those modules.

The `change_review` section in full and compact JSON contains the [impact](#impact)
inventory, changed source modules and `open_reasons`. Both firing-note groups
are retained. Full review also focuses newly explicit current action registrations
by their loaded declaration identity, including their concrete parameter bindings.
The terminal reports affected rules, checks and registrations. Identical Action
declaration rows in the business rule and check inventories appear once under
the check warning when displayed in its preview. Otherwise they stay in the
business rule preview subject to its own limit. Distinct business rule evidence
remains visible. When a restoration matches a source occurrence exactly, its
row includes the source change, replay outcome and comparison together. Other
source evidence remains visible, including
field edits alongside action rule changes, declarations without detailed evidence
and modules with edits outside the inventories. The source inventory can cover
only some edits in a changed declaration or module. Use JSON for the complete
inventory and open reasons.

`change_review.action_execution` lists one row per concrete
`never_fired_scope.actions` ID, including individual parameter bindings,
in both full and compact JSON. Its evidence is collected during the same
check:

- `action_id` identifies the registered action.
- `accepted_scenarios` and `accepted_flows` list passing examples that
  completed the action. `refused_scenarios` and `refused_flows` list passing
  examples that verified rejection using `Expect.FAIL` or `Refused`. A flow
  can appear in both lists. Failed or unfinished examples contribute no evidence.
- `property_firings` and `property_misses` list observations on completed,
  exact graphs for passing property decisions, restricted to the actions
  in that property's model. Each observation has `kind` (`invariant` or
  `query`), `id` and `root_group` (`canonical` or `query:ID`). Firing
  means at least one admitted edge in the root group. A miss means there
  was no firing anywhere in that group. Invariant observations from
  individual root groups are retained when their results are combined.
- `property_evidence` is `exact` when at least one such observation was
  available for the action, and `unavailable` otherwise. This includes
  actions outside the checked property slices, incomplete or excluded
  graphs, and proofs without exact firing data. Coverage work only
  contributes when the property itself reports exact firing statistics.

An accepted example or a firing in one root group cannot erase a miss
in another. These observations describe execution and refusal, without
establishing whether an individual rule, branch or input was tested.
The terminal previews affected actions with neither an accepted example
nor an observed property firing, indicating refusal-only examples, exact
misses and unavailable property evidence. The inventory is informational.

Full review runs individual rule trials on
the same concrete affected actions. After every original scenario and flow has
completed and passed, each current top-level `pre` and `effect` occurrence is
removed from a copy of its action in turn, including unchanged and duplicate
rules. Full review also tries removing each operand of every `And` and `Or`
with at least two operands in `Action.pre`. It descends through `And`, `Or`,
`Not` and both sides of `Implies`, stopping at other node kinds, including
`Enabled` references and conditional value expressions. Each trial starts from
the original guard and keeps the remaining operands in order and the enclosing
operators intact. Operand trials run independently of the whole-guard result.

Full review also tries two replacements for each `If` in an effect value.
One trial replaces its then value with its original else value. The other
replaces its else value with its original then value. Each starts from the
original action, keeps the `If` and its selector, and evaluates only the
selected branch. The traversal starts in `Set.value`, `Add.amount`,
`Subtract.amount` and every explicitly supplied `Create` field value. It
follows nested value branches, both operands of binary arithmetic, and the
value operands of `Sum`, `Min` and `Max`. It stops at other nodes and leaves
predicates, selectors, event payloads and `Enabled` references outside these
trials. Shared expressions are tried at each occurrence, independently of
whole-effect deletion. For example, `fields.fee.else_value.then_value`
identifies the then value of an inner conditional in the fee's else value.
Review runs both trials even when the branches appear equivalent. Detection
establishes only that a check caught the specific replacement.

Only examples directly using that concrete action are replayed, including
all its appearances in a flow and `Refused` steps. All other declarations and
checks retain their original meaning. An empty example set is valid.

The `change_review.example_trials` section contains stage `status`
(`not_run`, `skipped`, `completed` or `interrupted`), `total` and `pending`.
Completed trials appear in `rule_deletions.rows`, in execution order.
Each row identifies the `action_id`, `component`, zero-based `index`,
readable `rule` (the removed expression or the original branch value and
its replacement) and current declaration/group `source` (its key as `id`,
and `line`). Nested rows also have a `path` relative to the top-level item.
For example, `expr.right.exprs.1` identifies the second operand of a group on
the right of an implication inside a negation.
An `example_status` of `detected` includes `first_failure` with the kind and ID
of the first failing example. `missed` means all relevant examples passed,
and `untested` means there were none.
Invalid structure or failed original examples skip the stage with a reason.
Original property verdicts do not gate replay. The trials are informational and run without
new property exploration, solver or witness search.

`change_review.property_trials` follows a completed example stage and checks
only its `missed` and `untested` trials against the current model's invariants,
queries and action change rules (`ensures`). The original validation must
have passed, disregarding the review's own open reasons. Incomplete examples,
a failed or inconclusive baseline, or no property obligations skip this stage
with a reason.

The `baseline` record is filled before example replay, with the original
`verdict` (excluding review open reasons), whether all property result rows
were present (`checks_present`) and `has_obligations`. This also records the
absence of property obligations when example replay is later interrupted.

Each variant removes examples, replaces one concrete executable action and
keeps the original declarations (including `Enabled` references), initial
states, limits and properties. It runs with the selected state budgets and
slicing settings, using stock or the automatic fast portfolio when active.
Variants have fresh preparation and do not read or learn engine lock routes,
inherit engine overrides, or reuse the baseline exploration cache. They share
the command's wall-clock deadline while leaving its validation results and
execution evidence intact.

The section retains stage `status`, `total` and `pending`. Its total counts
survivors of the completed example stage. Each property trial records its
outcome as `property_status` on the existing occurrence row.
A `property_status` of `detected` includes a `first_failure` finding with its code, location and
message for a definite property violation or transition defect. `passed`
means the variant passed validation. `inconclusive` or `invalid` includes a
reason when checks could not decide the variant or it failed without such
evidence. Warnings, missing checks, exhausted budgets and structural errors
alone never establish detection. A passing variant does not prove equivalence.
If the deadline interrupts a trial, completed rows remain visible and the
interruption identifies the active trial. The terminal summarizes the
outcomes.

`change_review.guard_restorations` asks whether current checks distinguish a
removed or replaced action guard or an individual predicate inside it from its
previous version. It also checks retained uses of an edited named guard. For
example, when the minimum age changes from 18 to 16, acceptance at 20 and
refusal at 15 can catch deletion of the current guard. Both examples still
pass with the old guard restored. An acceptance example at 16 distinguishes
the two versions.

Each trial starts from the loaded current action and restores one old predicate
at the matched replacement position or between its retained neighbours. Pure
additions have no restoration trial. Supported guards use unchanged local
singleton entity fields. They include bare boolean fields, comparisons with
boolean or integer literals and equality or inequality with members of a
matching local `Enum` or `StrEnum`. A directly removed or replaced predicate
name must have an unchanged direct definition. When the use is retained,
the definition may change. It must be a direct assignment or annotated
assignment, in the action's module or reachable by an explicit local import,
including an import alias. Each retained occurrence gets its own trial with
the earlier expression from the defining module. Other uses keep their current
behavior. Named guards require an unambiguous binding, unchanged entity and
enum dependencies, and a verified loaded value. A replacement must read the
same field. Both revisions must use direct
`Action` declarations with explicit `pre` lists or an unambiguous omission.
The current action must be registered without parameters, and the loaded
guard list must match the source order. Inside directly written positional
`And`, `Or`, `Not` and `Implies` calls, including in an edited direct named
definition, trials can replace simple leaves on the same field or reinsert
unambiguously removed simple operands in a retained `And` or `Or`. Each trial
copies the enclosing path and keeps the other current predicates in order.
The logical operators must match, resolve to Analint factories in both
revisions, and agree with the loaded current tree. Unsupported shape or
binding changes, opaque inputs, ambiguous matches and reordered predicates
are reported as unavailable. The base source is read from Git and inspected
as syntax without executing it.

The library result, both JSON formats and terminal output show the action
source, before and after expressions, lines and zero-based occurrence indices.
A retained named guard also identifies its definition and shows the definition
lines. Formatting and unrelated definition edits create no trials. The
JSON row also gives the current `target_index` when a trial could be planned.
Nested rows add a `path` to each available expression and a `target_path` for
the current replacement or insertion position. Paths use `exprs.N` for
`And` or `Or`, `expr` for `Not`, and `left` or `right` for `Implies`.
Relevant scenarios and flows run first, followed by property checks for
survivors, using the same baseline gates, budgets and engine isolation as
the deletion trials. A `detected` row identifies the first failing check.
A `missed` row survived every applicable check. The stage statuses distinguish
`untested` examples, `no_obligations` for properties and `pending` work.
Unavailable and unresolved rows give a reason. Deletion and restoration rows
use the same evidence classification. Interrupted runs retain completed
outcomes and recover their row statuses and pending counts, including when a
property outcome has been recorded just before interruption. Detection establishes
that at least one check distinguishes
the variants. The trials leave the current verdict and static review open
reasons as they were.

`change_review.effect_restorations` asks the same question about directly
removed or replaced effects and retained effects whose named integer operand
changed. For example, a check that a fee is positive can
catch deletion of `Set(Account.fee, 7)` while still passing when the old
`Set(Account.fee, 5)` is restored. A check for the exact fee can detect the
restoration.

Each trial restores one old effect on the original current action. A
replacement must write the same field. A removed write is appended only
when its target is no longer written and its entity remains in the current
model. Effects still read the pre-state simultaneously. Retained writes
can change order. Pure additions need no trial, and an ambiguous mix of
removed and newly written targets is reported as unavailable.

Supported edits use directly imported `Set`, `Add` or `Subtract` with integer
literals on unchanged local singleton entity fields. `Set` also supports
boolean literals and members of a matching local `Enum` or `StrEnum`. For an
unchanged direct effect call, an edited integer operand can come from a direct
module-level assignment or annotated assignment, with the same local import
forms as named guards. Explicit positional and keyword operands are supported.
Both definitions must be integer literals (excluding booleans), with unique
bindings established before use and a matching loaded value. Each trial
restores just that occurrence, even when other effects, guards or checks use
the same definition. Its row includes `definition_key`, the old and new
definition lines and values, and the occurrence indices. Both revisions need
direct action declarations with explicit effect lists,
direct singleton effects or omitted effects. The current action must be
registered without parameters, and its loaded effect list must match the
current source. Effects supplied through action argument unpacking are
unavailable. When an edited write cannot be matched by field, its restoration
row leaves the replacement unspecified. The base is inspected as syntax.
Effect restorations use the same evidence, replay order, deadlines and
statuses as guard restorations.

`change_review.rule_deletions.rows` contains one record per completed example
trial, in the library result and both JSON formats. The occurrence identity
is its concrete action, component, index and optional nested path.
The row's overall `status` is:

- `detected` when an example or property catches the trial, with the
  corresponding `first_failure`. Example detections have `property_status`
  of `not_needed`.
- `missed` when the example trial survived and `property_status` is `passed`,
  or `no_obligations` because the baseline passed and has no property
  obligations (even when later example trials were interrupted).
- `unresolved` when evidence is incomplete, invalid or inconclusive. The
  property status distinguishes `invalid`, `inconclusive`, `pending`,
  `missing` and `skipped`, with a recorded `reason` when available.

The inventory's `status` is `completed` when both stages finished (or property
obligations were absent after a passing baseline) and no work remains
unresolved. Otherwise it is `incomplete`. Stage counts and skip reasons
remain in `example_trials` and `property_trials`; the latter's `skip_code`
identifies `examples_incomplete`, `baseline_not_passed`, `baseline_incomplete`
or `no_obligations`. Pending counts include trials left unexecuted by a
skipped stage. Unfinished example trials have no occurrence row.

After example, property and restoration replays, each missed deletion row
receives a `comparison` with its solver `status` and any reason, alongside
the occurrence evidence and an `actionable` flag. The optional Z3 solver
compares accepted transitions on complete inputs that satisfy field constraints
and pre-state invariants. It ignores exploration limits and proves no reachability.
After all replays, both comparison stages share a lazy preparation. The solver
loads only if either stage has eligible misses, and when available, canonical
roots are built once with exploration state limits cleared. Both stages reuse
those roots or their construction error.
Diagnostics and results on partial fixtures may differ even when the accepted
transitions are equal.

- `different` identifies an accepted transition that differs, including an
  input the deletion newly accepts. `never_accepted` keeps every miss on an
  action visible when its original transition cannot be accepted on legal
  inputs.
- `same_transition` records a proof of equality. If two or more precondition
  removals on the same bound action are individually equal, the solver also
  compares their simultaneous removal. Each member's `group` links to an entry
  in `rule_deletions.groups` by `action_id`, with the member indices and
  paths. Members stay actionable unless their joint comparison proves equality.
  An individually pending guard also keeps potentially related equal guards
  actionable. A joint difference needs joint coverage review.
  The combined deletion had no example or property replay.
- `unknown` includes a reason, such as a missing solver, unusable roots,
  unsupported inputs, inconsistent assumptions or a solver time limit.
  `pending` marks unfinished comparisons after an interruption. Counts of
  pending individual and joint comparisons are reported as `pending_comparisons`
  and `pending_groups` in the inventory, independent of replay completion.

Terminal output lists actionable and unresolved rows with their indexed paths,
expressions and source locations when available. It summarizes cleared
equalities and unfinished work. Completed evidence survives deadline
interruption. Replay evidence, review verdict and open reasons retain their
existing semantics. Standalone `mutate` retains its existing behavior.

After deletion comparison, each missed row in `guard_restorations.rows` or
`effect_restorations.rows` receives its solver outcome under `comparison`.
Both JSON formats and the library retain the replay status on the row.
Each restoration section reports `pending_comparisons` independently of its
replay `pending` count. Terminal output shows each restoration together with
its decision, distinguishing examples that passed from a lack of relevant
examples. Completed empty stages are omitted. Unfinished replay and comparison
work is identified separately.

The optional Z3 solver compares the current action with one restored rule at a
time, using the fields needed by either version and the same legal pre-state
assumptions as deletion comparison. A decision describes legal input/output
pairs. `current_only` or `restored_only` means only that version has an exclusive
pair, `both_directions` means each version has an exclusive pair, and
`same_transition` means the sets of pairs are equal. `never_accepted: true`
identifies an impossible current action, including when both sets are empty.
`unknown` gives a reason when the solver cannot decide. `pending` marks
comparisons unfinished at the global deadline, and completed decisions remain
visible. Each comparison stage has its own time limit per concrete action,
bounded by the global deadline.

These comparisons cover individual accepted transitions. Reachability, joint
changes, diagnostic differences, partial fixtures and revision-wide equivalence
are outside their scope. The restoration evidence, open reasons and verdict
are unchanged.

All source resolutions below require complete coverage of the loaded source
and exactly one edited module. Full review reconstructs that module from the
verified edits and compares its complete syntax, including imports and
statement order, while checking that every other compared module agrees.
The previous revision is inspected as syntax. Resolution requires a passing
current baseline with checks, and any required trial evidence must match the
exact action and occurrence (including nested paths).

Changes limited to formatting, comments or line shifts leave review closed.
Review can also close for one isolated replacement in an action's explicit
`pre` list, such as `Gate.ready` to `Gate.ready == True` or
`Person.age >= 18` to `18 <= Person.age`. Both versions must produce the
identical predicate over the same singleton field. The rest of the compared
source must agree. The current checks must pass, show an accepted execution,
detect deletion of the edited guard, leave no actionable or unresolved
deletions, and complete the restoration without detecting a difference.
This proof can close the review with or without Z3. The library and both JSON
formats report the action, occurrence and reason in `resolved_guard_rewrite`
and retain the original evidence.

Review can also close when one fresh module-level name extracts a simple
singleton-field guard from an explicit `Action.pre` list or an integer literal
from a direct `Set`, `Add` or `Subtract` operand. The assignment must appear
immediately before the registered action and have exactly one use. Substituting
its expression back and removing the assignment must reproduce the complete
base module syntax, and all other compared sources must agree. Bindings and
the loaded occurrence must match, with explicit registration and no supplemental
source uncertainty. All compared modules must use a restricted declarative
subset: direct imports of local declarations or modules, the public Analint
API, plain enums and future annotations, scalar builtins, plain entity, event
and enum classes, and simple single-return helpers. Module bindings must be
unique and cannot shadow builtins. Calls must name supported
constructors or helpers directly, and attribute reads must name known module
declarations or class members. Reflective namespace reads, dynamic calls and
unsupported imports or syntax leave review open, even in unchanged modules.
The current validation must pass and complete. This identity
proof needs no solver or deletion coverage, and existing missed deletions remain
visible. Terminal and both JSON formats report the extraction, with the original
source evidence retained in `resolved_name_extraction`.

The same identity proof covers one edit to an explicit literal string
`Action(description=...)` on a directly declared, registered non-parameterized
action. The loaded description must match and substituting the old string
must reproduce the base syntax. The supported sources are simple declarative
modules with direct Analint imports, plain entity, event and enum classes,
and explicit constructor calls. Action references may appear directly in
`Scenario.action` and `Spec` or `Contract` action lists. Scenario and contract
references must stay in their explicit registration lists. Aliases, helper
code, reflective reads, unsupported imports or syntax, and opaque registrations
leave the review open. Terminal and both JSON formats report the reason and
retain the source evidence in `resolved_description_edit` (JSON).

Full review can also resolve one or more fresh, passing `Scenario` declarations,
including expected refusals, registered by name in the root `Spec.scenarios`
list. The first scenario may introduce the list. Removing exactly the added
assignments and registrations must reproduce the complete base syntax, including
the order of existing registrations. The same simple declarative restrictions
apply, with unique bindings and no builtin shadowing. Registrations must be
explicit and match the loaded objects by identity, and actions must already be
registered, directly declared and non-parameterized. The model domain after
reference closure must agree without the new fixtures, including entities,
events, scopes and lifecycles. Changes to existing checks, rules or dependencies,
opaque or duplicate registrations, indirect reads and supplemental source
uncertainty leave review open. Successful and complete current validation is
required. Existing deletion coverage is independent. Terminal and both JSON
formats explain the addition, with `resolved_scenario_additions` recording its
scenario IDs alongside the original source evidence.

The additive proof also covers a single fresh, directly declared Action and
its new root scenarios in the same module. Register it by name in an explicit
root `Spec.actions` list. The action must have at least one rule in explicit
`pre` or `effect` lists; postconditions, change rules, emissions, exploration
guards and parameterization are outside this proof. Its uses must be confined
to registration and the added Scenario action references. Removing the new
action, scenarios and registrations must reproduce the complete base syntax
and preserve the model domain. Registering a previously declared action
or combining the addition with other edits keeps review open.

Current validation must pass and complete, with an accepted execution of the
new action. Existing example or property trials must detect deletion of
every rule occurrence, including nested paths, with a recorded first failure.
Missing, ambiguous, missed or unresolved evidence leaves review open.
Inspect `review_resolution` in the existing `action_execution` row in both
JSON formats and terminal output. Exercise acceptance or refusal cases specific to each guard
and assert effects or branch results that distinguish the deletion variant.
No additional solver or replay is required.

Full review can also resolve a single changed integer operand of a direct
`Set`, `Add` or `Subtract` on the same singleton field of an existing explicitly
registered non-parameterized action. The operand must be a literal or a
previously declared local integer constant used only in that effect. Restoring
the old operand or definition and removing any fresh root scenarios added in
the same module must reproduce the complete base syntax. The scenario addition
proof's registration, loaded identity, domain and source restrictions apply.
Changes to existing checks or their dependencies, including a constant shared
with a check, leave the review open.

Current validation must pass and complete, with an accepted execution of the
affected action. The existing example or property trials must independently
detect deletion of the exact current effect and restoration of its old value.
Missed or unresolved evidence for either keeps the review open. Misses on
unrelated unchanged rules remain visible. Inspect `review_resolution` on the
existing `effect_restorations` row in both JSON formats and its explanation in
terminal output. For a missed deletion, assert a result distinct from leaving
the field unchanged. For a missed restoration, assert a result distinct from
the previous operand's result.

Other business rule changes, changes to existing checks or registration, and
additional syntax edits keep the review open even when current checks pass.

In particular, removing a named top-level guard and adding an acceptance
scenario in another module, registered by direct import into an existing
`Contract`, remains open. The taskboard inactive-user move example passes
ordinary validation. Full review detects restoration of the removed guard,
with `move-card/inactive-user` as its first failure. Independently restoring
the guard fails exactly that scenario. Full review still reports INCONCLUSIVE
because proving this combined edit requires reconstructing all three modules
and checking that the new scenario and its import and registration are the
only other changes, that membership and the model domain agree, and that
retained checks cannot indirectly observe the removed guard through action
references or helpers. An unchanged helper returning `Enabled(action)`, for
example, can pass the namespace inspection while depending on the edited rule.
The existing additive proof covers root scenarios in a single edited module
under stricter declarative-use restrictions. Successful restoration evidence
alone does not close this review.

An edited guard threshold with added boundary scenarios also remains open,
even when both deletion and restoration are detected. The guard rewrite proof
requires identical predicates, and the changed integer operand proof applies
to effects.

PASS requires a passing current check, no interruption and an empty
`change_review.open_reasons`. An open review makes the verdict INCONCLUSIVE
(exit 4), unless the current check fails or `--strict` finds warnings (exit 1).
Engine selection and locks work as in the ordinary check.

#### Final acceptance measurements (2026-12-24)

Measured on macOS 27.2.1 (arm64), Python 3.14.10 and pytest 9.2.0, using the
provisioned `.venv` without uv, Z3 or MCP. From the checkout root:

```bash
export PYTHONPATH="$PWD/src"
python -m pytest -m '' -q -s -rx tests/test_full_review_examples.py
python -m pytest -q tests/test_characterization.py
```

The 18 main corpus cases gave the following ordinary and default full verdicts.
The corpus's original observations are retained separately in its case data.

| Case | Ordinary | Full |
| --- | --- | --- |
| format-comment | PASS | PASS |
| description | PASS | PASS |
| named-guard | PASS | PASS |
| named-constant | PASS | PASS |
| named-card-count | PASS | PASS |
| remove-move-guard | PASS | INCONCLUSIVE |
| allow-inactive-move | PASS | INCONCLUSIVE |
| remove-stock-effect | PASS | INCONCLUSIVE |
| remove-check-registration | PASS | INCONCLUSIVE |
| weaken-assertion | PASS | INCONCLUSIVE |
| reverse-expectation | PASS | INCONCLUSIVE |
| double-stock-uncovered | PASS | INCONCLUSIVE |
| double-stock-exact-check | PASS | PASS |
| double-stock-weak-check | PASS | INCONCLUSIVE |
| double-stock-missed-deletion | PASS | INCONCLUSIVE |
| real-failure | FAIL | FAIL |
| add-scenario | PASS | PASS |
| add-action-and-scenarios | PASS | PASS |
| **Totals (PASS / INCONCLUSIVE / FAIL)** | **17 / 0 / 1** | **8 / 9 / 1** |

All reversal probes matched their expected verdicts and failed IDs, including
the exact stock assertions, the deliberately insufficient assertions and the
new discount action's guard and effect probes. No broken edit unexpectedly
passed full review. The only strict xfail is `allow-inactive-move`: restoring
the guard fails exactly `move-card/inactive-user`. The five named-integer
variants separately returned ordinary PASS in all cases. Full review returned
PASS for the exact stock assertion only, and INCONCLUSIVE for `< 5`, `!= 4`,
the weakened retained assertion and the shared constant. All five tests
verified their deletion and restoration evidence. Pytest reported 23 passed,
1 xfailed in 47.58 s, including the separate OAuth benchmark.

OAuth's `remove-code-id` (the 19th example) took 0.477 s for ordinary PASS,
5.178 s for default full INCONCLUSIVE and 28.930 s for uninterrupted full
INCONCLUSIVE with `--deadline 120`. A default JSON rerun took 5.179 s wall
time and reported `interruption.limit=deadline`, elapsed 5.002 s,
`stage=property_trials`, `backend=stock`, during an `issue_code` effect trial.
The five-second shared budget excludes CLI startup and final reporting.

An independent threshold experiment used a temporary Git repository copied
from `examples/ecommerce`, with the original committed at HEAD. Change only
`Product.stock > 0` to `Product.stock > 1` in checkout's `pre`, and add two
registered scenarios with pending orders and the happy-path wallet, one
refusing stock 1 (`checkout/stock-one-refused`) and one accepting stock 2
(`checkout/stock-two-accepted`, asserting stock 1, paid status, balance 50
and the emitted event). Preserve the four original scenarios and query.
Run ordinary `check -f json` and `check --base HEAD --full -f json` on this
copy. Ordinary returned PASS (0.189 s); full returned INCONCLUSIVE (0.235 s)
without interruption, with all six scenarios passing. The deletion row for
`checkout`, `pre`, index 1 was `detected` first by `checkout/out-of-stock`;
the completed restoration at index 1 was `detected` first by
`checkout/stock-one-refused`. Both had `property_status=not_needed`.
Open reasons were `changed_action_rules`, `added`, `changed`, `source_edits`;
`resolved_guard_rewrite` was absent. From separate copies of the edited state,
deleting the threshold guard failed `checkout/out-of-stock` (stock constraint)
and `checkout/stock-one-refused` (unexpected acceptance). Restoring `> 0`
failed only `checkout/stock-one-refused`. Both ordinary runs returned FAIL
with both new scenarios still registered. This confirms the threshold gap
above, independently of the taskboard gap.

For ordinary CLI performance, extract `git archive 2be5233 src` into a
temporary directory and use the same interpreter and unchanged examples for
both versions. Set absolute `PYTHONPATH` to each version's `src`; verify
`analint.__file__` and `analint.cli.__file__` there. Run
`python -B -c 'from analint.cli import app; app()' check PATH -f json` with
absolute example paths, measuring subprocess wall time with `perf_counter`.
Four repetitions per version alternated the order (before/current, then
current/before). All runs returned PASS. Medians in seconds:

| Example | Before (2be5233) | Current |
| --- | ---: | ---: |
| ecommerce | 0.196 | 0.189 |
| taskboard | 0.196 | 0.188 |
| oauth | 0.492 | 0.484 |

No reproducible ordinary CLI slowdown was observed. Characterization and its
snapshots are unchanged since 2be5233 (13 passed, 1 snapshot-update test skipped).
Timings are observations specific to this machine.

Offline repository checks used the provisioned `ruff check .`,
`ruff format --check --exclude '*.md' .`, `ty check`, `python -m pytest -q`
and `git diff --check`. All lint, format, type and whitespace checks passed.
Pytest reported 3,536 passed, 202 skipped, 36 deselected, 1 xfailed and 1 failed
in 173.48 s. The failure was `scripts/agent/test_review_commit.py` at line 60:
the check wrapper returned `passed: false` because macOS `mktemp` attempted
to write outside the sandbox (Operation not permitted). Retrying that test
with an untracked PATH wrapper invoking `/usr/bin/mktemp` with an explicit
template inside the checkout passed (1 passed in 0.70 s). The test and check
scripts are unchanged. TLC was unavailable (`no working Java found`).

Tracked line counts include non-Python files (`git ls-files src | xargs wc -l`
and the same command for `tests`). Before the series (ea579e7), source/tests
were 29,430/35,913 lines. Before this work (2be5233), 34,137/43,117; entering
final acceptance, 35,052/44,536; final, 35,052/44,536. The
`git diff --shortstat` comparisons for `src` and `tests` respectively were:

| Revisions | Source insertions / deletions | Test insertions / deletions |
| --- | ---: | ---: |
| ea579e7 to 2be5233 | 4,836 / 129 | 7,221 / 17 |
| 2be5233 to final | 1,914 / 999 | 2,763 / 1,344 |
| ea579e7 to final | 5,766 / 144 | 8,642 / 19 |

`guard_restorations.py` grew from 1,245 lines before this work to 2,069.
Both simplification goals remain unmet. The historical feasibility probe
retains its 1,245-line baseline. Historical execution would still require
matching and rebinding the historical rules to loaded current objects. The
subprocess does not sandbox Python side effects. Full review inspects history
statically.

### Limit elapsed time

```bash
analint check ./my-spec --fast --deadline 50 --coverage-seconds 10 --explain-work -f json
```

Explicit limits take finite positive seconds. Full change review with
`--base REV --full` has a five-second default deadline; ordinary checks have no overall
deadline by default. An explicit `--deadline` overrides the default in either
direction. The shared deadline runs from model loading and Git comparison
through validation, deletion and restoration trials, nested property checks
and solver comparisons.
The coverage allowance counts only sliced action coverage and counts nested
fallback time once. When both apply, the first exhausted limit stops validation. Reserve extra time for
startup, printing the report and cleanup. The CLI uses the POSIX real-time
interval timer and rejects explicit time-limit options if the timer is
unavailable or in use. In that case the implicit full-review deadline uses
cooperative polling, so blocking operations can extend elapsed time until the
next checkpoint.

On interruption, JSON includes `interruption` with the limit, active stage,
location, engine attempts, pending work and provisional decisions for individual
invariant root sets. A partial report cannot pass. It returns exit 4 unless a
failure already takes precedence. An interrupted obligation cannot create a
decisive route. Full-review example trials start after normal exploration work
reporting and route-lock saving. An interruption during replay identifies the
active trial and retains completed rows and the pending count. Earlier
interruptions leave the example stage as `not_run` once the review inventory
is prepared. If preparation is unfinished, `change_review` may be absent.
The trials do not write routes or charge exploration work. The first fallback notice goes to stderr,
leaving JSON on stdout.

### Account for exploration work

Run `analint check PATH --explain-work` with stock, `--fast`, or `--locked`.
The flag preserves engine selection, including routes learned in an existing
lock. Add `--only ID` to focus on specific properties. Full and compact JSON
include an `exploration_work` object.

| Field | Meaning |
| --- | --- |
| `native_graphs` | One row per native breadth-first search or successful disk-cache load. Each row records the phase that requested it, root source, distinct root count, effective budget, projected status, recorded states and completeness. Graph IDs are local to this invocation. |
| `native_states_built` | Sum of recorded states across searches actually run, including discarded proof attempts and action coverage. In-memory reuse and disk-cache loads add zero. The same state reached in two fresh searches counts twice. |
| `properties` | Reported state count, configured budget, root source, backend and associated native graph per query or invariant. Properties can reference the same graph. A replay or a check across many action graphs may have no single native BFS graph. TLC can supersede a native attempt. |
| `max_reported_states_per_check` | Largest existing `states_explored` value among returned properties, or `null` for an empty selection of properties. |
| `tlc_runs` | One entry per executed TLC process, including failures, with the property, input root count, timeout, outcome and reported distinct states when available. A requested backend that could not run has no entry. See the accompanying findings. |
| `total_search_states` | Fresh native BFS states plus distinct states reported by each TLC run. A missing TLC count makes the total `null`. |
| `stages` | Portfolio call counts and elapsed milliseconds grouped by stage, backend, location, phase and root source. BDD reports graph build attempts, graph and coverage cache hits, action coverage, change rules, property decisions, saturation and witness extraction and replay. SMT-BMC reports property decisions, solver calls and replay. |
| `change_rule_groups` | Shared BDD or stock work, identified by action, root source, backend and one-based rule numbers. Each shared partition attempt has its own row. |
| `change_rule_fallbacks` | In a portfolio run, one row per change rule and root set handed to stock, with its action location, one-based rule number, symbolic outcome and reason. The checker prints a progress notice on stderr when it hands off each rule. |

Stage times include any nested stages. Subtract `nested_coverage_ms` from
`elapsed_ms` on a property decision to isolate time outside action coverage. For example, a BDD graph build
includes its domain inference and forward saturation, and witness extraction
includes kernel replay. Each stage also reports `coverage_self_ms`, the time
spent directly in that stage during action coverage, excluding its nested
stages. Sum this column within a phase to account for its coverage time.
For change rules, each `change_rule_cache_hit` counts one `ensures` clause
already proved for every initial state in the current group. A new initial
state, a failed rule or an incomplete proof still requires verification.
BDD coverage can reuse forward saturation when the encoded roots and
state-changing transitions match. Each slice still checks its own action
firings and transition defects. State counts describe recorded states. A graph
can be partial because the budget ran out or actions were excluded.

BDD inference follows newly discovered values for integer assignments that
read their own target, including conditional updates. It preserves gaps between
grid points and revisits the assignment when another input grows. It encodes up
to 1,024 distinct values per state field and limits inferred arithmetic
intermediates to the same size. When a state limit can narrow an update's
final result, inference filters it before applying the field cap. Inference has
1.5 seconds per graph build. Tabular arithmetic can enumerate at most 150,000
operand pairs. JSON engine attempts report domain or pair counts and time limits
when these budgets are exceeded.

### Explain slice dependencies

Run `analint check PATH --only QUERY_OR_INVARIANT --explain-slice` to see why a
field or action entered that property's ordinary native slice.
For example, an order query reads the order count. An action that increments it
joins as a writer. If that action requires a positive payment count, the payment
field and the actions that write it join as well.

In JSON, each property has a `slice_dependencies` object. Follow an inclusion's
`from` links back to `property` to recover one shortest dependency path.
`mode` identifies the ordinary slice closure (`whole_model` denotes a fallback,
`slicing_disabled` denotes a monolithic run and `no_property_closure` covers
checks such as per-action fireability or a check without usable roots). These modes
have no inclusion paths. The closure is the input to proof planning. Read
`model.attempts` for subsequent projections, reduced graphs, and backend
decisions. A capped run can still explain its dependencies because closure
construction does not require a completed search.

**0.4.0 (#68, recovery diagnostics).** Use
`analint check PATH --only QUERY --explain-recovery` for a terminal explanation
of a sliced `NoDeadEnd` check. JSON includes these details in `queries[].model`.
The final entry of `attempts` identifies the native deciding graph. Earlier
entries give the reason a projection or refinement could not decide the query.
A projection rejected before exploration has zero observed states and no graph
budget. An exact comparison with `--no-slice` explores the whole model.

For a reduced graph with restorable Boolean flags, `restored_state_bound`
is the complete reduced state count multiplied by `2 ** restorable_flags`.
This upper bound must be strictly smaller than `max_states`; it is not a
measured count of reachable full states. A capped or excluded exploration
reports no bound.

`action_coverage` reports the separate work needed to certify the actions. The
configured projection limit is `max(1, min(max_states // 4, 32 * isqrt(max_states)))`.
An individual trial can receive a smaller remaining allowance. The report
names the largest accepted coverage certificate, and up to three actions
whose capped projections were followed by exact coverage. The latter records
show the actual cap, partial observed count and the exact coverage graph used,
including whether it was capped. These graphs may be shared or reused. Their
sizes cannot be added to measure total work; a capped graph's full size is
unknown.

Safety projections can decide both full and selected checks. An
exclusion can be ignored for a safety proof if the excluded action leaves
every retained field and slot's presence unchanged. Transition coverage
still assesses that action using its own obligation.

The object records the system ID, root source, original root numbers and
ordered attempts. Predicate projections also list retained fields, dropped
elements and any exact `recheck`. Projected attempts are local to their graph.
Their blockers describe transition defects, predicate evaluation errors,
exclusions or the state budget. After a projected defect or failed replay,
the validator can restore fields from omitted guards along the candidate
path and retry up to three times. Each round lists its retained and newly
added fields. For a projected safety PASS with transition-only blockers,
independent clean action coverage can clear the blockers. The attempt
lists those actions in `covered_transition_actions`.
A `Reachable` proof requires a concrete witness from each admissible root.
When roots disagree on an omitted terminal-lock field used by a retained
action, the checker includes lock fields and their dependencies before
projecting the roots. This applies to singleton entities and scoped slots,
including when a query inherits `Spec.initial`. Stock, fast and TLC use the
same dependency plan. A failing multi-root check identifies the blocked
initial state by its original root number and values.
Speculative predicate errors on a projected graph trigger an exact-slice retry
so only real reachable errors are reported as query warnings. The check's trace
is concrete. `DeadActions` can use replayed action-entry witnesses alongside
exact results for other actions. Transition defects require independent
coverage after a firing witness. Each action has its own coverage obligation.
A supporting writer's speculative defect stays in that projection, and the
writer's own obligation decides whether there is a system diagnostic. The
validator uses exact action slices when it cannot certify coverage. DeadActions
can also establish a firing with a bounded concrete search prefix. NoDeadEnd
can prove recovery on a projection when every state has a rank leading to the
goal through intact actions. Uncertified results and dead-end witnesses use the
exact recovery path.

`slice` describes an exact slice and may be absent for a projection-decided
check. `states_explored` is always present and can count the smaller proof graph
or an exact graph already explored for diagnostic coverage. Attempt counts
describe the graphs used by the proof itself. For
`DeadActions`, `states_explored` sums the distinct graphs used to assess
actions. With `given_any`, the BDD engine uses clean whole-model canonical
coverage first. A canonical firing suffices to show that an action is live.
The engine still checks all actions for defects from supplementary roots.
The query count reflects the graphs used to decide liveness. For a selected
run, `model_coverage` also counts diagnostic explorations.
If clean canonical coverage is unavailable, the query uses slices rooted in
both sets. A smaller proof can complete within the state budget when the exact
slice would cap, provided the required coverage also completes in a full run. `--no-slice`
uses the whole model. TLC checks exact graphs.

**0.1.0:** a `tlc.transition_defect` finding is retained in the affected
query or invariant's `findings` and repeated in `exploration`. The first occurrence
attributes the defect to that check; the second makes the aggregate run FAIL
(exit 1), even if the target itself stays INCONCLUSIVE because TLC stopped at the
transition defect. This applies to both full and selected checks. These are two
report locations for the same defect, not evidence of two distinct bugs.
Concatenating sections or adding compact group counts does not produce a unique
defect count; the report does not provide global diagnostic identities.

An empty reachable prefix is rendered as `(initial state) → paint`, including
the attempted action. Non-empty prefixes keep their action sequence. The defect
path is diagnostic text, not a proved witness or counterexample for the target:
`trace` retains the blocking finding and aggregate FAIL while the target can
remain INCONCLUSIVE with no property witness or state trace.

#### Invariants in scenarios and flows

Use the `--explain-invariants` option to inspect what ran on a
specific example. It works with `--only`, the full suite and both JSON formats.

```bash
analint check benchmarks/shared_checks.py --only checkout --explain-invariants
```

`invariant_coverage` reports the concrete examples selected for this run.
It is absent when the option is off or validation stops before execution.
Each group has the same `checked` invariant IDs and `skipped` mapping from
invariant ID to missing entities or absent slots. Its `fixtures` maps each
qualified example ID to the positions checked. Position 0 is the supplied
`given`. A positive position is the one-based step of an accepted action
whose resulting state was checked. Assertions and expected refusals do not
create new states. An invariant that fails still counts as checked.

`without_invariants` lists examples where no invariant applied to any checked
state. `never_checked` lists invariants that never applied across these examples.
Both lists concern fixture execution only. The separate `invariants` section
reports global verification from exploration roots. A check can apply without
exercising both branches of a rule. The terminal samples three examples per
group. JSON includes every example.

#### Compact findings

The `check --format json --compact` report uses
`analint.check.compact/v2`. Version 0.8.0 uses `analint.check.compact/v1`.
In v2, `selection.requested` still lists all requested IDs. The inventories
`not_selected`, `model_actions`, `covered_actions` and `unassessed_actions`
become counts under `selection.counts` when present. Exclusion reasons, options,
budgets and findings remain available. Omit `--compact` for the individual IDs.

Within each finding list, entries are grouped by `code`, `severity` and `expected`.
Each group reports its full `count` and up to three `examples` in report order.
Each example contains the original `location` and `message`. An `expected: true`
group represents intended rejections in a passing negative scenario.

Both formats include the validation verdict, summary and individual check
results, and use the same exit codes. Use `check --format json` for every
individual finding in `analint.check/v1`.

#### Finding codes

Since 0.0.6, every finding is
`{"severity", "code", "location", "message"}`. Classify findings by `code`,
not by `message`: wording may change, but within `analint.check/v1` a code is
never renamed or reused for another kind. New codes may be added, so treat an
unknown code by its `severity`. Exploration artifacts (`analint.exploration/v1`)
carry the same codes.

A finding inside a **passing** `Expect.FAIL` scenario that gives the rejection
reason has `"expected": true`. Its `ERROR` severity is preserved, but it is the
intended outcome, not an actionable failure. The key is absent everywhere else,
and it never appears in a failed scenario. Verdicts and statuses are unchanged.

A missing entity input to a precondition produces a `transition.evaluation_error`
with severity `ERROR` and fails the scenario or flow.

| Prefix | Codes |
| --- | --- |
| `finding.` | `finding.unclassified` (the default for findings constructed without a code via `analint.reporter.Finding`) |
| `structural.` | `structural.empty_model`, `structural.missing_id`, `structural.duplicate_id`, `structural.duplicate_class`, `structural.unregistered`, `structural.stale_reference`, `structural.invalid_entry`, `structural.entity_state_hook`, `structural.scope_misuse`, `structural.unbound_variable`, `structural.effect_conflict`, `structural.type_conflict`, `structural.unknown_field`, `structural.lifecycle_unattached`, `structural.terminal_transition`, `structural.unreachable_lifecycle_state`, `structural.no_scenarios`, `structural.missing_given`, `structural.duplicate_given`, `structural.empty_flow`, `structural.payload_binding`, `structural.payload_type_mismatch`, `structural.conflicting_roots`, `structural.invalid_initial` |
| `model.` | `model.unloaded_file`, `model.orphan`, `model.canonical_initial_error`, `model.shared_example_constant`, `model.shared_example_boundary` |
| `exploration.` | `exploration.limit_evaluation_error` |
| `transition.` (rejections) | `transition.pre_failed`, `transition.presence_rejected`, `transition.terminal_locked` |
| `transition.` (model defects) | `transition.evaluation_error`, `transition.field_constraint`, `transition.undeclared_lifecycle_edge`, `transition.postcondition_violated` |
| `transition.` (change rules) | `transition.ensure_violated`, `transition.ensure_evaluation_error`, `transition.ensure_not_checked` |
| `exploration.` | `exploration.action_excluded`, `exploration.unsupported_value` |
| `invariant.` | `invariant.violated`, `invariant.evaluation_error`, `invariant.not_checked` |
| `scenario.` | `scenario.expected_rejection`, `scenario.not_rejected`, `scenario.then_failed`, `scenario.then_evaluation_error`, `scenario.event_not_emitted` |
| `flow.` | `flow.step_not_run`, `flow.not_rejected`, `flow.invariant_violated`, `flow.checkpoint_failed`, `flow.checkpoint_evaluation_error`, `flow.event_not_emitted` |
| `query.` | `query.invalid`, `query.evaluation_error`, `query.vacuous`, `query.witness`, `query.holds`, `query.reached_forbidden`, `query.not_reachable`, `query.property_violated`, `query.dead_end`, `query.goal_unreachable`, `query.dead_actions`, `query.not_assessed`, `query.undecided`, `query.initial_state` |
| `check.` | `check.budget_exhausted`, `check.excluded_actions` |
| `engine.` | `engine.inconclusive` |
| `fast.` | `fast.unavailable`, `fast.inference_timeout`, `fast.replay_failed`, `fast.limit_reached`, `fast.ensure_fallback` |
| `tlc.` | `tlc.unavailable`, `tlc.no_invariant_form`, `tlc.not_exported`, `tlc.failed`, `tlc.transition_defect`, `tlc.decided` |

### Shared constants in examples

When a scenario uses `days=LIMIT` to test `Account.days >= LIMIT`, changing
`LIMIT` moves both sides of the test. Keep the rule shared. Add a separate
example using the documented number, ideally with another just across the
boundary.

For Python files, `check` reports one `INFO` finding per shared numeric
constant in the selected scenarios and flows. Both codes leave the verdict
unchanged even with `--strict`.

- `model.shared_example_boundary` appears as `REVIEW` when the same action
  family or derived check uses examples based on both an expression and
  its neighbor, such as `LIMIT` and `LIMIT - 1`. The two samples can occur
  in one flow. The report points to both samples and the rule.
- `model.shared_example_constant` covers other matches. A full terminal
  check summarizes multiple such findings in one line. Use `-f json` for
  all locations, or select examples with `--only` to see their details.

This priority is a heuristic. A single shared sample can still hide a change,
and an independent check can protect a paired boundary. Selecting only one
side of a pair may change its code. Use both codes to find all references.

The scan follows module-level numbers, including arithmetic on literals such
as `CUTOFF = 22 * 60`. It matches references to the same declaration in ordered
comparisons, field comparisons like `Calendar.day == FRIDAY` or
`Calendar.day != FRIDAY`, and values of Set, Add and Subtract. Comparing two
bare names for equality, such as a parameter and a domain member, does not
trigger a hint.

The scan also follows comparisons in `emits` and checks numeric defaults when
two fields on the same entity are compared. For example, suppose a rule tests
`Parcel.weight <= Parcel.capacity` and `capacity` defaults to `CAP`. The inputs
`Parcel(weight=CAP)` and `Parcel(weight=CAP + 1)` move with that default.
If the requirement specifies a capacity of 12, use `Parcel(weight=12)` and
`Parcel(weight=13)` to check it. Leave `capacity` unset so the examples exercise
the default. Check a custom capacity in a separate example.

This default check looks for the constructor in `given`, including literal
table rows. It skips explicit threshold arguments and unknown `**` mappings.
It reports a source dependency even if a later step replaces the field before
the action reads it.

Named predicates, positional expressions passed to action helpers, common
fixtures and literal example tables are supported. Dynamic Python, function
results and indirect references can still be missed. An in-memory Spec has
no source scan.

## show

```bash
analint show -p .
analint show action -p .
analint show action resolve -p .
analint show query -p .
analint show query can_archive -p .
analint show entity Ticket -p .
analint show flow ticket_journey -p .
analint show lifecycle Ticket.status -p .
analint show action redeem_code -p examples/oauth/
```

`show [KIND] [NAME] --path PATH` always returns JSON. Without arguments it
returns the `analint.overview/v1` model inventory. With a kind it lists ids;
with a kind and name it returns details using `analint.show/v1`. Action details
include the declared `ensures` expressions. Custom entity copy or state hooks
produce exit code 1 and a JSON `findings` list with the structural errors.

Detailed kinds are `entity`, `event`, `invariant`, `query`, `action`, `lifecycle`,
`flow`, `scenario` and `contract`. Singular and plural kinds work for id lists,
including `show query` / `show queries` and `show entity` / `show entities`.

`show lifecycle ID` reports paths through declared transitions. Its
`reachability_source` is `declaration_default` for both the `reachable` and
`unreachable` lists.

`show flow ID` lists the flow's starting snapshots in `given`, including
supplied event payloads, and its ordered `steps`.

Since 0.0.6, `show query ID` returns `kind: "query"`, the query
`type`, `label`, effective `max_states` (query override or inherited Spec budget), `predicate`, `goal`, and `where`. The predicate is
null for NoDeadEnd/DeadActions; `goal` is populated for NoDeadEnd, and `where` is populated for scoped NoDeadEnd queries. This
describes the check without running it; use `check` for a verdict and `trace`
for a witness or counterexample.

The `roots` object describes the query's starting relation. Its `source` is
`canonical` when the query inherits `Spec.initial` or entity defaults, and
`query` when it declares its own `given`, `given_any` or `initial`.
`DeadActions(given_any=...)` reports `canonical+given_any`. It includes
rendered `given` / `given_any` snapshots (`Absent(ref)` preserves absence) and
the effective `initial` relation: `vary`, `where`, `given`, `max_candidates`.
A null `initial` means defaults plus any given snapshots. For `Reachable`,
`show query ID` previews the `slice` from the declaration. If there could be
multiple roots, the preview conservatively includes terminal locks and their
dependencies. Use `check --explain-slice` to see the dependencies selected
after resolving the roots.

`show query ID` also previews the slice for `Unreachable` and `AlwaysHolds`.
`show invariant ID` previews the canonical slice. These safety previews
resolve roots when needed to check whether enum modes can stay neutral.

Since 0.0.6, `show action FAMILY_ID` accepts an unexpanded
parameterized family name, such as `redeem_code` from `oauth-protocol`. It
returns `kind: "action_family"`, the declaration's shared
`pre`/`effect`/`post`/`emits`, parameter `params` with rendered domain values,
`where`, `variant_count`, concrete `variants` ids and related scenario/flow ids.
Only variants already in the model are listed, after static `where` filtering;
an empty family remains inspectable with zero variants. This does not expand
or execute the family again. A concrete action id keeps `kind: "action"` and
its existing detail format, taking precedence over a family name if both match.

## refs

```bash
analint refs Queue.open_tickets -p .
analint refs Ticket -p .
analint refs resolve -p .
```

`refs TARGET --path PATH` returns `analint.refs/v1` for a field
(`Entity.field` or `Event.field`), entity/event name, action id or parameterized
action family id. Copy exact variant ids from `show action FAMILY_ID` and quote
them in the shell. Dots in ids are supported. Unknown and ambiguous targets
return an error (CLI exit 1), including misspelled field names.

Field reports separate several kinds of evidence.

- `field` gives the declaration and bounds. `invariants` and `lifecycles` list
  constraints involving this field.
- `written_by` shows assignments. `read_by` lists actions and `read_roles`
  explains each read (`pre`, `explore_pre`, `effect`, `post`, `ensures`, `emits`,
  `implicit_guard`). `event_bindings` identifies the payloads using this value.
  For an event field, `emitted_by` lists producers.
- `related_scenarios` and `related_flows` use one of those actions, including
  refused steps. They may never check the value.
- `scenario_assertions` and `flow_assertions` reference the field in `then`,
  `Assert` or `Emitted`, even when the action itself never touches the field.
  `queries` gives each query id and matching roles (`predicate`, `goal`, `where`).

These are static dependencies of the loaded model. Predicate analysis expands
`Enabled`. The report excludes initial roots, `given` snapshots and Python
constant names. A reference does not establish that a check would catch a
change. Run `check` to verify the specification.

Field writers include `Create` initialization, including omitted
fields taking their defaults. Such entries carry `initialization: "explicit"` or `"default"`
and render the `Create(...)` operation. `Delete` changes presence rather than
assigning field values. Entity `written_by` includes both creation and deletion.

Reads cover pre/post predicates, effect right-hand sides, old Add/Subtract
targets, emitted payload expressions, lifecycle transition source states and
terminal locks. Payload/post references
describe next-state dependencies; they need not read the old value of a field
the same action assigns. World invariants are listed separately from action reads.

Family reports list `variants` and aggregate reads, writes, emissions, flows and
scenarios across the expanded actions. Look up a single variant for its exact
effects. For actions and families, `scenarios` and `flows` still list direct
uses, including expected refusals. Version 0.9.0 adds three lists that distinguish the uses.

- `invocations` lists scenarios and plain flow steps expecting acceptance.
- `expected_refusals` lists `Expect.FAIL` scenarios and `Refused(action)` steps.
- `enabled_checks` lists direct `Enabled(...)` probes in action clauses,
  scenario `then`, flow `Assert`, invariants and query predicates. Each entry
  gives the owner kind, id, role and probe expression. A negated probe still
  checks availability. A scenario running an action with a probe only appears
  as a direct check if its own assertions contain that probe.

Flow steps are numbered from 1. For example, a flow starting with
`Assert(Enabled(send, amount=Quote.amount))` followed by `convert` appears in
`refs send` under `enabled_checks` at step 1 and in `refs convert` under
`invocations` at step 2.

Probe `match` describes binding precision. `exact` identifies a concrete action
or a fully literal binding. `possible` covers omitted or expression-valued
parameters. Variant reports exclude conflicting literals. Family reports mark
a probe `filtered` when its literals match no variant admitted by `where`.
None of these entries proves that a step ran or that a probe evaluated to true.

Action reports add `presence_reads` (instance labels) and `presence_writes`
(`{"instance": "Item['a']", "present": true|false}`). Singleton presence
checks from `Enabled` use the class name. These cover explicit
Present predicates, scoped field reads, finite quantifier/aggregate membership
and the implicit guards for modifying/creating/deleting a slot. Entity reports
add `presence_read_by` and `presence_written_by`; their ordinary reader/writer
lists also include presence dependencies. Field reports remain about field
values. `Key(ref)` alone reads neither fields nor presence; quantification over
keys still reads domain membership.

**0.1.0:** if a `--what-if` file cannot be loaded, both `explore` and
`trace` return a load error (exit 3), just as `check` rejects that preparation.
They do not return an artifact for the unchanged base model.

### Find a shared rule in Python source

Model targets take precedence. If a plain name has no model match, the CLI
and MCP also look for a top-level Python declaration. Use `--source` to
skip model loading, including when a Python name is also an action id.
Use `--to` for a dependency path. Both options read files without executing
the specification or requiring Git.

```bash
analint refs board_is_active -p examples/taskboard
analint refs --source create_card -p examples/taskboard
analint refs create_card --to board_is_active -p examples/taskboard
```

Source results have schema `analint.source_refs/v1`. A declaration's `id`
uses `file.py:name` relative to the Python import root (the parent of the
outermost package, or the standalone entry's directory). Use the exact id
from `candidates` to disambiguate duplicate names. Line numbers start at 1.

- `definition` locates the requested declaration. Under `reads`, each
  dependency's `line` locates its definition and `at` lists the lines in
  the requested declaration that read it.
- `used_by` lists direct consumers. Each `line` locates the consumer and
  `at` lists the lines in that consumer that refer to the target.
- `refs A --to B` returns `chain` with one shortest path from consumer A to
  dependency B, including both endpoints. An empty list means no path in
  the source graph. Missing or ambiguous names return an error (exit 1).

For a module-level `for` loop with a single assignment to an existing name
and no `else`, references include the iterable and the assigned expression.
For example, `fee = If(total >= threshold, amount, fee)` inside such a loop
links `total` to `fee` and its users. More complex loops, mutations and names
created inside the loop can still lack a path.

The [impact](#impact) import and declaration limits apply. Source results
can include declarations omitted from the model. Check membership with
`show` and verify behavior with `check`. A generated action id may have
no matching Python name. Start from the declaration that builds the family.

### Trace a rule to registered actions and examples

```bash
analint refs --actions board_is_active -p examples/taskboard
```

`--actions` loads the trusted specification. It cannot be combined with
`--source` or `--to`. In MCP use `actions=true`. The response
(`analint.action_refs/v1`) lists registered actions and action families
reachable from the named Python declaration along reverse source references.
Each `chain` runs from the rule to a consumer along one shortest path.
The final Python binding can have a different name from the model `id`.

A `direct` binding names the action itself. A `group` binding reaches a
top-level list, tuple or dictionary containing an otherwise unnamed action.
Check the relevant member, since other members may use different rules.
Dynamic bindings and re-exports may have no static path.

`scenarios` and `flows` are IDs of examples using that action, including
expected refusals and all admitted variants of a family. Inspect individual
bindings with `refs ACTION_ID`. A reference alone cannot show whether a
particular guard is exercised. Check fixed examples around the boundary for
each path and verify them with `check --only`.

## trace

```bash
analint trace can_archive -p .
analint trace can_archive -p . --format json
analint trace resolved_leaves_no_open_ticket -p .
```

`trace PROPERTY_ID --path PATH` returns a query witness or invariant
counterexample with state changes. Options are `--format terminal|json`,
`--what-if FILE.py` and `--no-slice`. 0.1.0: `--max-states`, `--cache`,
`--tlc` and `--tlc-timeout` accept the same invocation settings as check.

JSON uses `analint.trace/v1`, with `query` or `invariant` identifying the property,
its `status`, the root, `steps` and `final_state`. A property without a witness
returns `witness: null` and an explanation. The command follows `check`'s slice
and budget decisions; use `--no-slice` for the whole model. 0.1.0: pass the
same budget/cache/TLC options used for the selected check. A trace call selects
that one property and applies the supplied options for this invocation. `query:ID` and `invariant:ID` disambiguate.
`trace` accepts only queries and invariants: a `flow:ID` selector copied from
`--only` is not a valid trace target and returns an unknown-property error.
Run that flow with `check --only flow:ID` instead.

0.1.0 trace metadata includes `selection`, `verification_verdict` and
exploration `findings`. Unrelated findings and their bounded coverage appear in
`model_findings` and `model_coverage`, with the same verdict separation as check.
A property's status never suppresses transition defects found in its slice.
TLC checks defect assertions for the selected check's slice actions while
keeping all exported transitions in the system. When TLC decides the property,
`backend: "tlc"` and `action_trace` retain its parsed witness (null means no
witness; [] can mean the initial state). TLC state snapshots are not available:
`state_trace_available` is false, `root` is null, `steps` is empty and
`final_state` is empty. The tool does not substitute a native rerun or invent
state changes. Native traces retain the existing state-diff representation.

`NoDeadEnd` evaluates only the transition graph, its goal, and any `where`
selector, reporting the first reachable state (in BFS order, within `where` when
given) that can no longer reach the goal as `query.dead_end`,
`query.goal_unreachable` when the goal occurs nowhere, or `query.vacuous` when
a complete `where` scope selects no reachable states.
Witness selection uses the deciding graph ([slicing semantics](concepts.md#slices-budgets-and-repeated-checks)).

Successful trace retrieval is an inspection operation. Its process exit code
does not replace the property's `status` or a `check` verdict.

## explore

```bash
analint explore .
analint explore . --format json
analint explore . --observed-values --max-states 1000
analint explore . --query can_archive --format json --include-graph
```

`explore [PATH]` explores the **whole model**, starting from canonical roots or
the roots of `--query ID`. It accepts `--what-if FILE.py` and
`--format terminal|json`. `--include-graph` includes the nodes and edges in JSON;
the default is a compact summary.

Use `--observed-values` to inspect the distinct values recorded for each field
in this native, whole-model exploration. JSON puts the report in
`summary.observed_values`. Each row lists the values in discovery order, their
count, and any explicit `Field` bounds or allowed values under `declared`.
A scoped slot has a separate boolean `@present` row. Its fields contribute
values only in states where the slot is present.

The report includes roots and discovered frontier nodes. With an incomplete
graph, `count_kind: "lower_bound"` means additional values may exist.
`--max-states N` overrides the spec or query budget. The engine checks this
budget between expansions, so the last expansion can record several successors.
Counts for individual fields cannot tell you which combinations occurred.
For example, two counters ranging from 0 to 2 can visit nine pairs when they
move independently, or just three when they move together.

The `analint.exploration/v1` artifact includes `source`, `completeness`, `summary`,
`findings` and `graph`. `graph: null` can mean output was intentionally omitted;
it does not by itself mean the exploration was incomplete. Read `completeness`
separately. The artifact's content-derived node/edge ids are stable across
equivalent runs.

Like trace, explore is an inspection operation; use `check` as the CI verdict
gate. Explore does not have the check command's `--cache`,
`--tlc` or `--no-slice` switches.

## Hypothesis workflow

Use the same shared entity classes in your hypothesis and spec. Packaged models
use qualified imports, as shown in the [tutorial](getting-started.md#test-a-proposed-rule-without-changing-the-model).

```bash
analint show -p path/to/spec
analint refs Entity.field -p path/to/spec
analint check path/to/spec --what-if hypothesis.py --format json
# Apply the accepted change to the spec, then check again.
analint check path/to/spec --strict
```

`--what-if` merges objects without editing the entry point or permanently
changing its cached root. Standalone hypotheses can group scenarios, flows,
invariants and queries in module-level lists or tuples, including nested groups.
Give each check an explicit `id=` unless it also has a module-level name.
Repeating an object executes it once. Actions still need direct bindings
because lists can also represent flow steps. Use `--only` to confirm each ID.
After applying a hypothesis, list new behaviour on
Spec or an imported Contract; normal module imports do not register it.

## Exit codes

The following table applies to **check**:

| Code | Meaning |
| --- | --- |
| `0` | Effective PASS |
| `1` | FAIL: findings, failed scenarios/flows/properties, or strict warnings |
| `2` | CLI usage error, such as an invalid option or format |
| `3` | Spec failed to load or no root spec was found |
| `4` | INCONCLUSIVE, including an unchecked invariant or action change rule, or open full change review |

For show, refs, impact, mutate, trace and explore, a successful response means the inspection
operation ran; inspect the returned data to interpret verification results.
Machine-readable operation errors use `analint.error/v1` where supported.

## CI and local development

For an installed release, gate your spec with:

```bash
analint check path/to/spec --strict --format json
```

Pin the analint version and retain both the exit code and report. Do not turn
code `4` into success without an explicit policy for unresolved properties.

From a repository checkout, the documentation is checked with:

```bash
uv run --frozen pytest tests/test_documentation.py \
  tests/test_fixed_initial.py::test_fixed_roots_across_check_explore_and_trace \
  tests/test_keys.py::test_key_verdicts_traces_artifacts_and_cache_agree
uv run --frozen --group docs mkdocs build --strict
```

The docs workflow performs these checks for pull requests and main-branch
pushes before its main-branch-only deployment.

## mutate

Experimental CLI for reviewing a rule change. Run the normal checks first.

```bash
analint mutate --base main -p . -f json
analint mutate --base main --full -p .
analint mutate --action approve --action cancel -p . --depth 3 --max-states 20000
analint mutate --action approve -p . --what-if probe.py --properties --property-timeout 60
```

Choose one selection method. `--base REV` uses the [impact](#impact) source graph
to follow added and changed declarations to registered actions. It selects
current guards and effects whose source expressions or dependencies changed.
The comparison uses Python syntax trees and preserves repeated items. It can
follow simple local expression helpers and unpack named lists and tuples on
both sides of the comparison. For example, adding one guard to a literal
`gates` list selects that guard in each action using `pre=[*gates, ...]`.
If an unpack cannot be resolved, the whole affected part is reviewed.
A new enum used only by a new field does not invalidate unrelated rules.

This is a static estimate. Dynamic code can hide dependencies. An ambiguous
match can include extra items. Passing a shared list to a helper or assigning
an alias can allow reordering, so the selector reviews the affected part as
a whole. Inspect `actions`, `loop_review` and `statement_review` in JSON.
Use `--base REV --full` to try every item of every affected action, including
unchanged items. Both modes inherit the source graph's import and generation
limits. Use repeatable `--action ID` to select individual actions or families
directly. Only the current spec and optional hypothesis execute, so use trusted
files. The Git base is read as source.

Each trial removes one `pre` or `effect` item from one concrete action, even
when several actions share the same predicate. Indices start at zero. Other
references, including `Enabled` predicates, retain their original definitions.
The report locates the action declaration or enclosing group when known.

The default run checks only scenarios and flows that invoke the action,
including expected refusals. It stops on a failing original example. The
optional `--properties` runs fast validation without examples on the original
model and each surviving candidate that needs review. Each run has an independent
60-second deadline by default, configurable with `--property-timeout SECONDS`.
This requires POSIX timers. If the original run cannot pass, the comparison
stops. If a variant times out, its row reports `properties: INCONCLUSIVE` and
`property_timeout` in seconds. The command continues with the next variant.
Neither mode writes a lock or edits files.

In `-f json`, `detected` records a first failing example or property detection.
Each `review` entry has one of three statuses.

- `witness` gives a flow that passes before the removal and fails afterwards.
  Start from the scenario or flow named by `flow.given_kind` and `flow.given_from`,
  then follow `flow.actions` to `flow.expected`.
  When names can be imported, try the optional `flow.python` as a standalone
  `--what-if` file. Check the expected result against the requirement first.
- `different` means Z3 found a difference in accepted transitions on a complete
  input satisfying the field constraints and invariants. No chain was found
  within the search limits.
- `unknown` keeps unsupported or timed-out comparisons visible. Install
  `analint[smt]` to enable Z3. The prototype skips symbolic comparison for scopes.

Search starts from the given snapshots of flows using any selected action.
A second pass tries unresolved removals from the corresponding scenarios and
the other registered flows. The defaults allow three accepted steps before
the target and 20,000 distinct states per pass. JSON reports `search.states`
and `search.additional_states` separately. Search follows flow semantics including applicable
invariants, independently of exploration filters. A witness establishes a path
from that fixture only. Missing chains cannot prove unreachability.

`same_transition` counts omitted trials where Z3 found no difference in the
accepted transition relation on complete legal inputs. `same_transition_ids`
lists those trials. This comparison does not cover diagnostics on invalid
transitions or every partial fixture. Terminal output groups matching rule
labels for readability. Each occurrence keeps its own ID and outcome.
A successful command means the experiment ran. Keep `check` as the CI gate.

## impact

```bash
analint impact --base main -p .
```

Compare a local Git revision with files currently on disk, including staged and
unstaged edits. Both versions must have an entry at the same path. The command
reads Git objects and Python source without checking out files or importing
either version. MCP exposes the same report via `impact(base, path=".")`.

The `analint.impact/v1` JSON report identifies the resolved commit in `base`.
Declaration IDs use repository-relative paths such as `book/domain.py:limit`.

| Field | What to inspect |
| --- | --- |
| `added`, `removed`, `changed` | Declarations entering or leaving the import graph, or changing their syntax tree or resolved references. Formatting and comments are ignored. |
| `lost_references` | A changed declaration dropped a direct reference to a target it used in the base revision. |
| `review` | A declaration dropped a direct reference and an unchanged peer still uses that target. Check for a rule that was removed from just one path. |
| `comparison_review` | One action changed a comparison while a peer kept a similar precondition. Inspect the expressions and line numbers in `before` (base), `after` and `unchanged_peers` (working tree). |
| `changed_checks` | Changes to scenario, flow, invariant and query checks, action postconditions and change rules, and action/model exploration restrictions. |
| `changed_action_rules` | Added, removed or edited action declarations, business guards, effects, emissions, parameters and binding filters. |
| `changed_field_rules` | Field additions and removals, annotation and default edits, constraints, and inline lifecycle edits. |
| `action_membership_review` | Actions added to or removed from explicit Spec and imported Contract membership, and opaque registrations needing review. |
| `check_dependency_review` | Review candidates for edits to named values retained in the checked components of matched declarations, including chains of value definitions. |
| `membership_review` | Checks lost from explicit Spec and imported Contract membership, and edits to registrations whose contents cannot be compared statically. |
| `unresolved_check_review` | Changed local source dependencies behind opaque check inputs or registrations, including helper bodies and generated values. |
| `loop_review` | Module-level `for` or `while` loops changed, including loops outside the declaration graph. Review the generated checks and rules in `path`. |
| `statement_review` | Other module-level statements outside the declaration graph changed. Check for indirect edits such as reordering rules inside an `if`. |
| `affected` | Unchanged consumers reachable from edits. Follow `via` for one shortest dependency path. |

Each `loop_review` or `statement_review` item gives the repository-relative `path` and lists of
starting lines in `before` and `after`. An empty `before` indicates an insertion.
An empty `after` indicates a removal. The comparison uses the syntax of the
statements in source order. Comments, formatting and line shifts alone produce
no hint. Loops inside functions or classes belong to those declarations.
Changing only a value read by an unchanged loop can still change its output.

For example, dropping a direction from a loop over buy and sell cases can
leave `changed` empty. Compare the IDs from `analint show -p PATH` saved before
editing with a fresh overview afterwards. Even with identical IDs, inspect
the inputs, actions and expectations of generated scenarios and flows.
Run `show` only on trusted specifications. It imports the current entry.

A refactor can move a reference into a new helper or an existing chain of
helpers. When new references account for the original reads, the edge stays in
`lost_references` and drops out of `review`. For attribute reads the replacement
paths must cover all previously read fields. A pre-existing indirect reference
alone leaves the hint visible. This checks source references. It cannot prove
that a moved rule still enforces the same condition.

For example, changing `cash >= requested` to `cash == requested` preserves
both references. If another action still checks `cash >= amount` and the
two actions originally included `*gates(requested)` and `*gates(amount)`,
`comparison_review` shows the other action with `shared_helpers: ["gates"]`.
Check whether the two paths should agree for requests below the available cash.

The hint compares top-level `Action(pre=...)` declarations in the same file.
It looks through lists, tuples, `And` and the consequence of `Implies`.
The left operand (a name or a single field access) must appear in only one
such comparison per action. The original operators must match. Right operands
must match exactly (a name, field or literal) or be names supplied to the
same unpacked single-argument helper. Only an edit to the operator alone or
the right operand alone qualifies. These hints can miss related conditions
and can also flag deliberate differences. They never affect a check verdict.

Each `changed_checks` row identifies the `kind` (the base constructor name in
lowercase), the repository-relative declaration `key`, its base `id` (literal ID
or inferred name), and the changed `component`. The `classification` is `removed` for
deleted declarations, dropped literal list items or dropped emitted payload
fields, `reversed` for explicit PASS/FAIL or accepted/refused switches
(including default PASS) and direct `Reachable`/`Unreachable` switches with
unchanged predicates and search inputs, and `review` for other edits, including
reordered flow steps. Evidence in `before` and `after` contains a rendered Python
expression, its source line when present and a zero-based list `index` for
individual assertions, steps and exploration predicates. A missing side is
null. An implicit default has no source line. A new declaration uses its new
ID and source key.

The inventory compares top-level assignments and annotated assignments to named variables using
`Scenario`, `Flow`, `Invariant`, `Reachable`, `Unreachable`, `AlwaysHolds`,
`NoDeadEnd`, `DeadActions`, `Action` and `Spec` calls. Constructors can be bare,
`analint.`-qualified, or explicitly imported as `from analint import Reachable as Goal`
or `import analint as a` followed by `a.Reachable(...)`. Direct imports from
Analint submodules also work, with or without aliases. They resolve in the
declaring module of each revision. Declarations through arbitrary Python aliases
or local re-exports are outside the inventory. The inventory inspects
scenario expectations, assertions, actions and starting snapshots, and flow
snapshots and ordered steps.
It also inspects invariant expressions, query predicates and goals,
`NoDeadEnd.where`, and query search inputs (`given`, `given_any`, `initial`,
`max_states`). Changes to these components receive `review`, including newly
supplied inputs and arguments removed to restore their defaults. Equivalent
positional and keyword arguments, explicit defaults and metadata edits are
ignored. A constructor switch includes the old and new declarations as evidence,
with a resolved `constructor` name when aliases obscure the switch.
The `reversed` classification describes the source switch between reachability
requirements. Logical negation across multiple roots requires separate analysis.
Adding assertions alone produces no loss hint. Adding an action or a refusal
step to a flow produces a review hint.

For actions, the inventory compares `post`, `ensures` (including `Old`
expressions) and `explore_pre`. For the root spec, it compares
`explore_states`, `initial` and `max_states` (default 10000).
Dropped predicate occurrences receive `removed` and replacements receive
`review`. Reordering identical predicates and adding postconditions or change
rules alone are ignored. Added exploration predicates receive `review`, including
explicit limits on newly declared actions. Changes to initial relations and
budgets receive `review`, including restoration of defaults. For example,
adding `explore_states=[Not(Order.approved)]` is visible even if the payment
action itself is unchanged. Omitted, None and empty predicate lists are
equivalent, as are unambiguous scalar predicates and singleton lists.

Dynamic expressions, shared list references and
unpacked arguments are compared as source where their contents are unknown.
These are syntactic review candidates. The comparison cannot decide semantic
weakening or evaluate changed function helpers inside otherwise unchanged declarations.
Generated checks require separate review. The inventory does not affect
validation verdicts.

`changed_action_rules` uses the same declaration identity and constructor
resolution as `changed_checks`. It compares directly written named
`Action` declarations, including those without guards or effects. Added and
deleted actions receive a single `declaration` row with source evidence.
Replacing a direct declaration with a factory expression at the same key,
or the reverse, receives `review`.

For matched actions, each added or removed `pre` or `effect` occurrence
receives `added` or `removed`, respectively. Replacements receive `review`.
Evidence includes the rendered expression, line and zero-based index
(null evidence on a missing side). Identical occurrences are matched first,
preserving duplicates. Remaining replacements are paired in source order.
Changes to the relative order of retained guards receive `review` because
early rejection can hide evaluation errors. Pure effect reorderings are
ignored because effects are simultaneous. Changes to `emits`, `params` and
`where` receive component-level `review`, with the written expressions as
evidence. The comparison normalizes omitted, None and empty list arguments
and unambiguous scalar and singleton list forms.

Changed opaque source, including named lists, starred items, helper results
and keyword unpackings, receives `review` without uncertain item indices.
Explicit components remain comparable alongside unpacked arguments.
Formatting, comments, metadata, keyword order and equivalent Action
constructor spellings are ignored. Changes confined to shared definitions or
registration are outside this inventory, as are actions produced by tuple
unpacking, loops or factories in both revisions. The rows provide source
evidence and cannot prove registration, reachability or semantic weakening.

`changed_field_rules` compares directly annotated fields of top-level classes
that directly inherit from an explicitly imported Analint `Entity` or `Event`.
It resolves explicit import aliases for these bases and for inline `Field`
and `Lifecycle` calls. Each row gives the owning declaration `key`, `field`,
`component`, `classification`, and rendered `before` and `after` evidence
with source lines. A missing side has null evidence, distinct from an explicit
`None` expression.

The inventory covers annotations, inline defaults, the `Field` bounds
(`ge`, `gt`, `le`, `lt`), `values` and `saturate`, and lifecycle
`initial`, `transitions` and `terminal`. Literal lifecycle collections yield
individual added or removed edges and terminal members. Reordering those
members or edges, changing descriptions, and switching between equivalent
positional and keyword forms produce no field rows. Changes to opaque
expressions or unpacked calls receive `review` with their source expressions.
If a retained argument refers directly to a changed module-level literal
assignment, in the same module or through an explicit local import,
`before_definition` and `after_definition` show its key, value and line.
The comparison follows one hop and uses names and enum member spellings as
written. It does not evaluate helpers, generated fields, inheritance chains,
runtime mutations or arbitrary Python. Generic declaration and source notices
still apply, and these rows alone cannot establish that behavior changed.

`check_dependency_review` supplements this inventory for named declarations
of the same constructor kind present in both revisions, using the same
constructor and argument-binding scope for the consumers. It resolves names
and explicit local import aliases and module attributes independently in
each snapshot. It follows retained reads of simple module-level
assignments and annotated assignments, including whole checked arguments,
items in literal lists or tuples, and names inside expressions such as
`Assert(p)`, `Box.n >= LIMIT` and `Emitted(Signal, code=LIMIT)`.
Each definition's own module and imports determine the next reads. The
comparison continues through unchanged definitions and retained reads of
edited definitions.
Binding changes to another identifiable value declaration receive `review`.
Repeated references to the same dependency pair within a component are
deduplicated, using the shortest chain with ties resolved in declaration-key
order. Cycles terminate at previously visited pairs.

Whole named arguments, including those forwarded through pure aliases, use
the same component comparison as inline expressions where supported.
Assertion additions, additions to postconditions
or change rules, and predicate reorderings alone produce no loss hint.
Removals, duplicate occurrences, flow order and refusal changes, and added
exploration restrictions follow the inline rules above. Other value
edits receive `review`.

Rows use the same check identity, component and classification as
`changed_checks`. Both `before` and `after` identify the dependency's
`key`, value `expression` and source `line`. For list or step changes,
the affected occurrence has additional `item` evidence with its expression,
line and index. When the source graph tracks later edits to a dependency,
changed values or edits receive `review` with `reason: "tracked_edits"`
and the recorded statements in `edits`; literal indices are uncertain.
Indirect rows also have a `chain` array, ordered from the check's immediate
dependency towards the edited value. Each entry contains `before` and `after`
declaration keys for one intermediate definition. The check and the edited
leaf are excluded from this array. Direct rows omit `chain`.

This comparison is limited to static value definitions. Standalone calls supplying a
named value must be known DSL value constructors or directly written
instances of identifiable local classes. The review stops at model
declarations (including imported constructor aliases), functions,
comprehensions, generated declarations and opaque argument unpackings.
These candidates describe source edits. Semantic weakening
requires analysis of the model.

`unresolved_check_review` follows retained local source reads through helper
functions, assignments, comprehensions and unpacked values. For example
`safe = Invariant(make_rule())`, or an invariant referring to a named value
returned by that helper, receives a review candidate when the helper body or
a local constant it reads changes. The same applies to generated assertions,
fixtures such as `Box(**defaults)`, and constructor argument unpackings.
Each checked component is inspected independently, including explicit
arguments alongside unpacked arguments. The consumer scope is the same
matched named declarations as in `check_dependency_review`.

The array also covers opaque inputs to the explicit registration fields
described below, including `Spec.imports` and the lists on directly imported
contracts. Each row gives the consumer's declaration `key`, `kind`, `id`,
and `component` (registration field or checked input, or `declaration`
when argument unpacking obscures the field). The classification is always
`review`, with `reason: "opaque_dependency"`. The `before` and `after`
evidence gives the edited source declaration's key, expression and line
where available. A `chain` lists intermediate declaration keys in both
revisions from the consumer towards the edited source. Repeated reads and
cycles are deduplicated within each component.

The traversal resolves explicit local imports in each defining module. It
ignores explicitly supplied metadata and stops at named model declarations,
including action references in scenarios and flows. Unchanged opaque inputs
and formatting changes alone produce no candidate. Helper results, arbitrary
runtime membership, general constructor alias resolution and top-level loop
analysis remain outside the scope of this inventory.

`membership_review` compares explicit registration when each snapshot contains
one identifiable top-level `Spec` declaration. It joins the root's
`scenarios`, `flows`, `invariants` and `queries` with the corresponding
lists on the named `Contract` declarations in `Spec.imports`. It supports
top-level assignments and annotated assignments using the same constructor
import forms (including for `Spec` and `Contract`), literal lists and tuples of named checks,
and explicit local imports, including aliases and module attributes. Each
revision's references resolve independently to repository-relative declaration
keys. A chained assignment uses its first named target as the declaration key.
Duplicate registrations, reorderings, additions of known checks,
and moves between the root and imported contracts preserve existing membership.
Unused contracts are ignored.

A `removed` row identifies the `category` (registration field name),
base declaration `key`, and base `id` (literal or inferred name when known,
otherwise null). Its `before` evidence identifies an old registration by
`owner` declaration key, repository-relative `path`, source `line` and
`expression`. Its `after` is null. A deletion can also appear independently
in `changed_checks`.

Dynamic lists, inline/generated checks, unpacked arguments and references to
unresolved contracts or checks are opaque. A changed opaque registration
produces a `review` row for the relevant field (including `imports`),
with before/after source evidence and no check key or ID. Evidence can include
`unresolved` expressions and their directly named `references` to explain
an import or declaration edit. When a formerly explicit check is no longer
listed but an opaque registration could still contain it, the check's row
has classification `review` and `after` points to that uncertain registration.
Unknown contract imports affect all categories. Unknown check lists affect
only their own category. An unchanged opaque expression alone produces no
row. The comparison does not evaluate helpers, generated checks, mutations
of lists after construction, or runtime membership. It does not gate
validation verdicts.

`action_membership_review` uses the same explicit registration scope and evidence
as `membership_review`, comparing `actions` on the single Spec and its directly
imported contracts in both directions. The inventory compares the union of named
action declarations by declaration key, including families with the same display
ID. Duplicate entries, reorderings, moves between participating owners and unused
contracts do not change this union. A known addition has classification `added`
with current registration evidence in `after` and null `before`. A removal has
classification `removed` with base registration evidence in `before` and null
`after`. Action declaration and rule edits remain in their own inventories.

Changed opaque action lists or imports produce `review` rows. An opaque list or
import on the opposite side of an apparent addition or removal also changes that
row to `review`, with evidence of the uncertain registration. Unchanged opaque
lists alone produce no row. The comparison does not evaluate generated actions,
helper results or runtime list mutations. Full change review uses the resolved
current named registrations to focus firing notes, and keeps registration
changes open even when those actions have fired. Ordinary `check --base` and
`mutate --base` keep their existing selection.

The comparison covers simple top-level assignments, classes and functions in the
entry, its explicit local imports and the implicit package initializers
(`__init__.py`) at or below the entry directory. It includes intermediate
packages in dotted imports and follows the initializers' own local imports.
Reachability and file existence are determined separately in the Git revision
and working tree. Each name unpacked from a tuple or list tracks the entire
right-hand side. The comparison follows aliases and can include newly imported
untracked modules.

For a package with `book/__init__.py` and `book/spec.py`, use
`from .orders import orders`. Version 0.11.0 also follows
`from book.orders import orders`, `import book.orders` and
`import book.orders as orders`. A standalone entry can import sibling
modules directly. Version 0.10.0 only follows relative imports.
The comparison reads source without searching the Python environment.
External modules, re-exports, dynamic imports and runtime model membership
are outside its scope. Two independently written copies of a rule may share no named
reference and produce no review candidate.

Exit code `0` means the comparison ran, even if it found candidates. Run
`analint check` to verify behaviour. An invalid revision, missing entry or
relative module, unsupported relative wildcard import, repeated declaration
or syntax error returns JSON with `error` and exit code `1`.
