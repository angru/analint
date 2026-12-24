---
name: analint
description: Model, inspect, validate, and safely modify executable system specifications built with the analint Python DSL. Use when a repository contains an analint `spec.py`, imports from `analint`, or the user asks to describe entities, invariants, actions, lifecycles, scenarios, flows, reachability, impact analysis, counterexample traces, or verified business/game rules with analint.
---

# analint

Use analint's CLI as the source of truth. Do not infer whether a specification is
valid from reading Python alone.

Check the installed command's help for available options. A copied skill
and the project's pinned CLI can be at different revisions.

When authoring or reviewing a spec, use the [review guide](https://angru.github.io/analint/reviewing-specs/)
to check whether a passing example could succeed for the wrong reason.

## Start by orienting

1. Run `analint --version`. If unavailable, report that `analint` must be
   installed; do not recreate its validator in ad-hoc code.
2. Locate the entry point: a `spec.py` file or an explicitly supplied Python
   file.
3. Inspect the model before scanning or editing source:

```bash
analint show -p PATH
analint show action ACTION_ID -p PATH
analint show action FAMILY_ID -p PATH
analint show query QUERY_ID -p PATH
analint show entity ENTITY_NAME -p PATH
```

`show` returns JSON. Use its ids and names instead of guessing them.
For a parameterized family, `show action FAMILY_ID` returns parameters, static
`where`, the shared contract and concrete variant ids (`kind: "action_family"`).
Copy a variant id for bound details (`kind: "action"`). `show query QUERY_ID`
returns the predicate/goal, budget and declarative roots without exploring them.
Use `show query` or `show queries` for query ids.

## Follow the change workflow

For every behavior change:

1. Inspect the relevant object with `show`. Before editing, save the loaded
   inventory with the project's snapshot command when available. Otherwise,
   save `analint show -p PATH` as JSON outside the spec. For generated cases,
   also save the relevant `show scenario ID` and `show flow ID` reports.
   Load only trusted checkouts. Keep the original baseline across retries.
2. Inspect static references before editing.

```bash
analint refs Entity.field -p PATH
analint refs ACTION_ID -p PATH
analint refs FAMILY_ID -p PATH
```

For fields, separate `related_scenarios` and `related_flows` (action use) from
`scenario_assertions`, `flow_assertions` and `queries` (predicate or payload
references). Neither establishes that the checks detect a particular change.
For action reports with `enabled_checks`, distinguish availability probes from
`invocations` and `expected_refusals`. Check `impact.comparison_review` when
available for one-sided edits to similar preconditions. Review each hint in context.

Trace each proposed input to its origin. If an earlier action establishes
the same fact for the same object and period, read its state and test both
success and refusal in flows. For an external snapshot, document its cutoff
and check which later actions can invalidate it.

Before adding a rule, find its existing definition. Start with the Python
binding for the action or a named condition in its source. If
`analint refs --help` lists `--source`, use the source graph.

```bash
analint refs --source NAME -p PATH
analint refs CONSUMER --to DEPENDENCY -p PATH
analint refs --actions NAME -p PATH
```

- In `analint.source_refs/v1`, follow `reads` to the shared calculation,
  then inspect `used_by` for other consumers. Open the reported lines.
  Copy a qualified `id` from `candidates` when names collide.
- If available, use `--actions` on a trusted spec to follow a rule through
  intermediate declarations to registered actions and families. This loads
  the model. Check each `group` member individually. Read the listed scenario
  and flow IDs and confirm fixed examples exercise each relevant boundary.
  Where practical, remove the guard on just one path in a disposable copy
  and verify that the intended example fails. Repeat for each independent path.
- Compare each relevant path, including any that could bypass the rule.
  An empty `chain` means no static path was found. Check generated actions
  and re-exports in the source. Confirm model membership with `show`.
- On older versions, follow the Python definitions and imports manually.
  Prefer editing one shared definition when the consumers have the same
  business meaning. Preserve intentional differences and test both paths.

3. For an additive hypothesis, create a standalone Python file and validate it
   without changing the specification:

```bash
analint check PATH --what-if /tmp/hypothesis.py --format json
```

The hypothesis may add invariants, actions, scenarios, flows or queries.
Select each expected check with `--only` and verify its ID in the results.
For compatibility with 0.11.0, bind each check to a module-level name.
Version 0.11.1 also collects checks with explicit IDs in lists and tuples.
Import the loaded entry module through `analint_spec` when the file needs
existing model objects:

```python
from analint import Invariant
from analint_spec import Order

positive_total = Invariant(Order.total > 0, label="Order total is positive")
```

`analint_spec` aliases only the entry module. In a packaged specification whose
entry imports contracts, import other objects from their owning package module
(for example, `from oauth.protocol import tokens`); they need not be re-exported
by the entry. Reuse those loaded objects rather than recreating their classes.

4. Apply the smallest source change after the result matches the intended
   behavior. A new action, invariant, scenario, flow or query must also be
   **listed** in the root `Spec` or the `Contract` of its process. A defined
   but unlisted object is not part of the model: `check` reports it as a
   `defined in the spec modules but is not part of the model` warning, and it
   silently changes nothing.
   For **each changed action**, write a multi-step flow. Start before it,
   try closing, archiving or cancelling the surrounding object in between,
   then test the action and a way out. A full PASS can miss the whole path.
   Report a broken invariant with its trace **before editing it**. Confirm
   the replacement rule with the owner unless already explicitly approved.
5. Review source changes against the original local Git revision (`REV`).
   Inspect lost references alongside unchanged consumers. Independent copies
   may have no shared reference. Keep boundary examples independent of the
   formula being tested. Run focused checks, then verify the full model.

```bash
analint impact --base REV -p PATH
analint check PATH --only scenario:SCENARIO_ID --only flow:FLOW_ID --format json
analint check PATH --base REV --full -f json
```

Compare the loaded inventory again using the same entry and analint version.
List added and removed IDs by kind for actions, scenarios, flows, queries
and invariants. Equal totals can hide replacements. Inspect `loop_review`
and `statement_review` when present. Their `before` and `after` lines locate
edits to module-level statements outside the declaration graph. An empty impact report cannot establish
membership. Compare generated scenarios by `given`, `action`, `then` and
`expected`, and flows by `given` and `steps`. Flag previously distinct
examples that now match even if both IDs survive. Explain intended changes
and restore lost coverage. Matching descriptions alone do not prove equivalence.

Use the full check above as the final review. It shares a five-second default
deadline across the entire command. If `interruption` is present, inspect
completed evidence and pending work; rerun against the same base with a larger
`--deadline` on POSIX (for example `--deadline 60`). Unfinished work gives
INCONCLUSIVE unless a failure already takes precedence.
Follow `change_review.open_reasons`
to the source inventories. Compare `changed_checks` with the diff and
`membership_review` and `action_membership_review` with the loaded IDs. Inspect
`check_dependency_review` and `unresolved_check_review` for indirect edits,
including changes behind opaque inputs or registrations. Inspect
`rule_deletions.rows` for trials with `status` of `missed` or `unresolved`.
Each row includes the example and property outcomes. Read
`guard_restorations` and `effect_restorations` to see whether checks distinguish
the previous rules, and report unavailable trials. Retained named guards and
direct named integer effect operands can have restoration rows even when the
action expression is unchanged. Check each occurrence's definition and failure
evidence.
Use each missed row's `comparison` to prioritize misses, along with
`rule_deletions.groups` for joint guard evidence. Check
`pending_comparisons` in each inventory and `rule_deletions.pending_groups`
independently of replay completion.
Check `action_execution` for accepted and refused examples and exact property
firings or misses. Identify the branch and inputs exercised by a firing.
A solver difference gives a legal input. Confirm that a flow or trace reaches
it from a relevant root, and test each changed path with independent boundary
examples. See the [full change review reference](https://angru.github.io/analint/cli/#full-change-review).

During iteration, `analint check PATH --base REV -f json` keeps the ordinary
checks and verdict and focuses firing notes. Standalone
`analint mutate --base REV -p PATH -f json` tries changed rules. Add `--full`
to try all rules of affected actions or use `--action ID` for an action missing
from the source graph. Check the fixture and expected outcome before trying
`flow.python` via `--what-if`. Rerun the final review after adding a check.
On older versions, use the available focused
check, `impact` and mutation commands with the diff. If local history is
unavailable, run an unfiltered check and compare with any saved inventory.
Report the missing history.

From 0.10.0, inspect `model.shared_example_boundary` and
`model.shared_example_constant` in full JSON. A check using the rule's own
constant can keep passing when the rule changes. Include a fixed input and
expected result from the source requirement.
For schedules, check both sides of each cutoff and supply explicit weekdays.

When supported, use `--explain-invariants` to inspect missing inputs on
selected scenarios or flows. Compact v2 reports contain `selection.counts`.
Use full JSON to retrieve the IDs of all unassessed actions.

6. Inspect reachability only when the task concerns possible states, dead ends,
   dead actions, or action order:

```bash
analint explore PATH --query QUERY_ID --format json
analint trace QUERY_ID -p PATH --format json
analint trace INVARIANT_ID -p PATH --format json
```

Traces decide the property exactly as `check` does: same budgets, on the
property's slice (`--no-slice` for the whole model), so a witness or
counterexample found on a slice is traceable even when the whole model exceeds
the budget. `explore` stays whole-model. A failed invariant's result has
an `invariant` key, the originating root, state changes and the final state.
A budget supplied only to an earlier `check` does not carry over: repeat
`--max-states N` on `trace` to reproduce that invocation. Without an override,
canonical invariants use `Spec.max_states`; queries use an explicit query budget
or inherit `Spec.max_states` when omitted.

Use terminal output for humans and JSON for decisions or automation.

## Interpret results fail-closed

For `check`:

- Exit `0`: effective `PASS`.
- Exit `1`: findings or failed checks.
- Exit `2`: invalid command usage.
- Exit `3`: specification load failure.
- Exit `4`: `INCONCLUSIVE` because verification is incomplete or full review
  remains open despite passing current checks. Current failures, including
  warnings under `--strict`, take precedence with exit `1`.

When `exploration_limited` is true, report the scope of the PASS. It gives
no guarantee about transitions excluded by `explore_pre` or `explore_states`.
Inspect the limits with `show`. Exercise each affected changed action in a
flow beyond the limit, even if it fired elsewhere in the graph.

When available, try `analint check PATH --prove -f json` with `analint[smt]`.
Review `induction.properties` and `induction.lost` separately from the verdict.
Safety queries use their own starts or the canonical defaults. Invariants
also cover other queries’ starts. Include needed helpers with `--only`.
Reproduce a hypothetical step from a declared root before reporting a bug.
Try a missing helper invariant with `--what-if` and check its own proof.
The [CLI guide](https://angru.github.io/analint/cli/#inductive-safety-proofs)
explains the proof scope and lock inventory.

In full review and focused `--base` reports, inspect the `never_fired` and
`never_fired_outside_scope` groups for each property and root set. Gaps can
predate the change or affect unchanged downstream actions. Check
`never_fired_scope.actions` against the diff, including shared rules,
registrations and generated actions that the source graph can miss.
`never_fired_scope_note` discloses detected edits without a link to registered
actions. When the option is unavailable, inspect the unfiltered report. For
each gap, name the action and root set, then try a multi-step flow with the
relevant inputs. A missing note cannot prove the changed branch ran.

Full review can resolve one exact extraction into a fresh, single-use name
immediately before a registered action. This covers simple guards in an explicit
`pre` list and integer literal operands of `Set`, `Add` or `Subtract`. Inspect
`resolved_name_extraction` for the occurrence and source evidence. All compared
syntax must agree after substitution. Each compared module must use direct local
or supported Analint, enum and future imports, scalar builtins, plain entity,
event and enum classes, and simple single-return helpers. Module bindings must
be unique and cannot shadow builtins. Calls must directly
name supported constructors or helpers, and attributes must name known module
declarations or class members. Reflective reads, dynamic calls and unsupported
syntax leave review open even in unchanged modules. Current validation must pass
and complete. Existing missed deletions remain visible.

The same proof can resolve an isolated edit between two explicit literal
strings in a directly registered, non-parameterized Action's `description`.
Inspect `resolved_description_edit` for the action, reason and source evidence.
It requires matching loaded description and otherwise identical compared
syntax in simple declarative sources. Action uses must be direct registration
or Scenario action references, and scenario and contract uses must be direct
registration. Aliases, helpers, reflective reads, unsupported imports or
syntax, opaque registration and supplemental sources leave review open.

Full review can resolve fresh passing Scenario additions to the explicit root
`Spec.scenarios` list, including refusals and the first scenario. Inspect
`resolved_scenario_additions` and the retained source evidence. Removing those
declarations and registrations must reproduce the base syntax and preserve the
model domain after reference closure. Require simple declarative sources,
unique bindings, explicit identity-matched registrations and existing directly
declared non-parameterized actions. Changes to existing checks or rules,
indirect reads, opaque or duplicate registrations and supplemental source
uncertainty keep review open. Existing deletion coverage is independent.

A single fresh directly declared Action with added root scenarios in the
same module can resolve through that source proof. Register it explicitly
in the root action list; restrict uses to registration and the new Scenario
action references. Require unchanged model domains, at least one rule in
explicit pre/effect lists, and no other behavioral components or parameters.
Current validation must complete and pass, with an accepted execution and
existing deletion detections with first failures for every rule occurrence,
including nested paths. Inspect `action_execution[].review_resolution` for
missed rules. Test each guard with an acceptance or refusal and distinguish
each deleted effect or branch with assertions. Registering a previously declared action,
mixed edits, ambiguous or incomplete evidence keep review open.

Full review can resolve one changed integer operand of a direct `Set`, `Add`
or `Subtract` on the same singleton field, with optional fresh root scenarios
in the same module. The operand must be literal or an existing single-use
local constant. The same source and registration proof applies, and current
validation must pass with an accepted action execution. Require independent
detections of deletion and restoration for that exact effect. Inspect
`review_resolution` on the effect restoration row and retain the trial
evidence. Assert a result that differs both from leaving the field unchanged
and from restoring the old operand. Changes to existing checks or constants
shared with them keep the review open.
Changed guard thresholds with added boundary scenarios and guard removals with
new scenarios registered in a contract across modules can remain INCONCLUSIVE
despite passing ordinary checks and successful trial detections.

On POSIX, bound long runs with `check --deadline 50 --explain-work -f json`.
Use `--coverage-seconds N` to cap time shared by sliced action checks. If
`interruption` is present, inspect its location, attempts and pending work.
A root decision alone cannot establish a global invariant. Keep the last
complete lock and rerun after diagnosing the slow stage.

With `--strict`, budget warnings produce overall `FAIL`/exit `1`; the individual
property statuses still explain that the result is INCONCLUSIVE. Other commands
use exits for operation success: `trace` can exit `0` with status `FAIL` or
`INCONCLUSIVE`. Read its JSON `status`, and inspect lookup responses for `error`.

Classify JSON findings by `code`, not message text. A finding with
`"expected": true` is the intended rejection inside a passing `Expect.FAIL`
scenario (since `0.0.6`).

By default, verification uses property-local models. In 0.3.0, read
`model.relation` for a derived-model decision and `model.attempts` for proof
graph counts. The optional `slice` describes exact exploration.
`states_explored` can count a smaller proof graph. If a check is
`INCONCLUSIVE`, raise the budget for one run with
`--max-states N`. While iterating on a large spec, pass `--cache` (MCP
`cache=true`): unchanged slices are reused, and the report is the same as a
fresh run's. If it is still INCONCLUSIVE and Java is available, `--tlc`
lets TLC decide it on the same slice (`"backend": "tlc"` in JSON). An export
refusal leaves it INCONCLUSIVE. Use `--no-slice` only to compare against the
whole model.

Never describe `INCONCLUSIVE` or `NOT_CHECKED` as success. Report excluded
actions, vacuous predicates, capped exploration, and evaluation errors when
present. Machine-facing results identify their contract through `schema`, such
as `analint.check/v1`, `analint.show/v1`, or `analint.exploration/v1`.

`NoDeadEnd(goal)` proves recoverability: a goal remains reachable from every
reachable state. It does not prove eventual completion or liveness.

## Preserve analint semantics

- Treat effects as simultaneous facts. Resolve every right-hand side against the
  pre-state; never make one effect observe another effect from the same action.
- Put one-field domains and ranges in `Field(...)`, relational world rules in
  `Invariant(...)`, and state transitions in inline `Lifecycle(...)`.
- Treat terminal lifecycle state as freezing the whole entity against effects.
- Use plain predicates in `pre`, `post`, and assertions. Do not introduce removed
  wrappers such as `Transition`, `BusinessRule`, `UseCase`, `StateMachine`,
  `via=`, or scenario `when=`/`Run`.
- Use `Param` and `params=` for action families. Do not generate model elements
  with host-language factory functions.
- Use `Scope` for bounded multiplicity. Class-level fields of scoped entities are
  ambiguous; use instance references, bound fields, or params.
- Treat absent scoped slots as unreadable and unmodifiable. Use `Present`,
  `Create`, `Delete`, and `Absent` explicitly.
- Keep effects from conflicting: one field target once per action; do not combine
  `Create`/`Delete` with field updates on the same slot.
- Use only one query start form: `given`, `given_any`, or `initial`.
- Treat `Expect.FAIL` as a successful pre-execution rejection only. Effect,
  postcondition, assertion, or evaluation defects still fail the scenario.

## Respect loader rules

- Use one entry point for all commands. In a multi-file package, add
  `__init__.py` and use ordinary relative imports in `spec.py`. For example,
  `from .orders import orders` supplies the contract object for
  `Spec(id="shop", name="Shop", imports=[orders])`.
- Keep each process's checks with its contract. Avoid file manifests,
  directory scans and dynamic imports. They can hide dependencies from
  `impact`. Version 0.10.0 only follows relative imports in that report.
- Run `analint show -p PATH` to confirm the expected checks are present.
  Run `analint check PATH --strict` on the package directory to catch
  forgotten files and unregistered behaviour. For a subset use `--only`
  on the same entry point.
- Use one root `Spec`; compose reusable public fragments with `Contract`.
- The model is exactly what the `Spec` and its imported `Contract`s list
  (actions, invariants, scenarios, flows, queries). Entities, events, scopes
  and lifecycles follow from what that behaviour references; listing them is
  optional. A `Spec` that lists no behaviour is an `empty model` error.
- Let module-level variable names supply optional ids. When constructing DSL
  objects directly outside the loader, pass explicit ids where required.
- Never compare collected DSL objects with `==`; overloaded predicate operators
  make equality semantic. Use object identity.

## Finish with evidence

Summarize:

- what model behavior changed;
- which declaration changed, where it is used and which paths were checked;
- added or removed IDs and any previously distinct examples that now match;
- the final `check` verdict and any open review reasons;
- relevant query completeness and trace;
- any remaining `INCONCLUSIVE`, excluded, or unassessed behavior.

End even a short answer with **Changed checks**. Compare `impact --base`
and the diff. List each check you weakened, removed or reversed by ID, with
its old expectation, new expectation and reason. Include approved changes,
especially refusal → acceptance under an unchanged scenario ID, removed flow
steps, invariants, queries, `ensures` and tighter exploration limits. State
“None” if there were none.

When changing analint itself, do not regenerate characterization snapshots
mechanically. Review every graph or verdict delta first.

## Go deeper

For the full DSL reference and worked example specs (these links are absolute, so
they work without cloning the repository):

- Documentation and DSL reference: <https://angru.github.io/analint/>
- Canonical example specs to study patterns from:
  <https://github.com/angru/analint/tree/main/examples>

`analint show -p PATH` on any existing spec is the fastest way to learn its
shape; prefer it over reading source.
