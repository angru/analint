# For AI agents

analint is built for coding agents as first-class users: every command speaks
JSON with a versioned `schema`, and the model is inspectable without reading
source. There are two ways to give an agent that surface.

This page documents the repository's main branch. `cache` is available since
**0.0.3**; the other listed MCP operations are available since 0.0.2. The
[CLI reference](cli.md) covers terminal options, which are not identical to the
MCP argument set.

Before a behavior change or a review, try the [booking desk exercise](reviewing-specs.md).
It shows how a missing guard can survive a full check and how to expose it.

## Agent Skill (recommended)

The repository ships a portable [Agent Skill](https://agentskills.io/) at
[`skills/analint/`](https://github.com/angru/analint/tree/main/skills/analint).
A skill is a plain `SKILL.md` that teaches an agent **when and how** to use
analint: the `show → refs → what-if → apply → check` loop, fail-closed verdict
interpretation, and the DSL's semantic rules (effects are simultaneous facts,
where to put `Field`/`Invariant`/`Lifecycle`, `Scope`/`Param`/presence, the loader
contract). It carries no scripts — the CLI already owns execution.

`SKILL.md` is an open format read natively by **Claude Code**, **Codex**, and
**GitHub Copilot**; **Antigravity** and other agents that scan a `skills/`
directory pick it up the same way.

**Install** — copy the skill into the agent's skills directory:

```bash
# Claude Code: project-local or global
cp -r skills/analint .claude/skills/analint
# or  ~/.claude/skills/analint

# Codex / Antigravity: into that agent's skills directory
```

A copied skill is a snapshot. Refresh it from the desired revision when
upgrading. Installing the Python package does not update that copy.

The agent also needs `analint` on `PATH`:

```bash
pip install analint        # or: uv add analint
```

Then drive it in plain language — *"use analint to check this spec before
editing"* — and the skill supplies the workflow.

## Trace the origin of each input

Before adding a flag to `given`, ask which action can establish or invalidate
that fact. Use `analint refs Entity.field -p PATH` to find writers and readers.
Check that they refer to the same object and time period.

For example, if dispatch requires payment, read the order's payment status.
A separate `payment_confirmed=True` in the shipping fixture can let dispatch
succeed after payment fails. Exercise both paths in a `Flow` from an unpaid
order. A successful payment should allow dispatch. A refused payment should
leave dispatch unavailable when all other requirements are met.

For an external observation, document who supplied it, what it covers and
when it was taken. Test whether a later action makes the observation stale.
An empty list of writers alone cannot establish that an input is external.

## Review each changed action

During iteration, `analint check PATH --base REV -f json` keeps the ordinary
checks and verdict and focuses firing notes on affected actions. Compare
`never_fired_scope.actions` with the diff. The source graph can miss generated
actions and downstream effects. `never_fired_scope_note` flags detected edits
without a link to registered actions.

Write a multi-step flow for each changed action, even after a full PASS.
Start one step earlier. Try closing, archiving or cancelling the surrounding
object in between. Exercise the changed action and check whether the client
can still exit. Keep the normal path too.

Report a broken invariant with its trace **before editing the invariant**.
If the requested behavior replaces the rule, confirm the replacement with
the owner unless it was explicitly authorized. For example, allowing late
refunds could produce this report:

> With the supplied error flag set, `send → close → refund` leaves 10 in a
> closed account. This violates `closed_is_empty`. The original check passed
> with the flag off. Should refunds reopen the account or be refused?
> **Changed checks** — None.

### Finish with evidence

Run `analint check PATH --base REV --full -f json` as the final check. Use the
original local revision from before the change, including across retries.
Full review shares five seconds across the entire command by default. If
`interruption` is present, inspect its pending work and completed evidence.
On POSIX, rerun with a larger `--deadline` (for example `--deadline 60`) to
finish the review. Unfinished work leaves the verdict INCONCLUSIVE unless a
failure already takes precedence.
Follow `change_review.open_reasons` to the evidence that needs review. The
terminal combines matching source occurrences and restoration results, with
separate warnings for independent edits and unfinished work. Follow its JSON
pointer for the complete evidence, including source edits outside the detailed
inventory.

- Compare `changed_checks` with the diff and `membership_review` and
  `action_membership_review` with the loaded IDs. Inspect
  `check_dependency_review` and `unresolved_check_review` for indirect edits,
  including changes behind opaque inputs or registrations.
- Inspect `rule_deletions.rows` for trial removals or replacements with
  `status` of `missed` or `unresolved`. Each row includes the example and
  property outcomes. Read `guard_restorations` and `effect_restorations` to
  see whether current checks catch the previous rule and where restoration
  was unavailable.
  Retained named guards and direct named integer effect operands can have
  restoration rows even when the action expression is unchanged. Check each
  occurrence's definition and failure evidence.
  Use each missed row's `comparison` to prioritize misses, along with
  `rule_deletions.groups` for joint guard evidence. Check
  `pending_comparisons` in each inventory and `rule_deletions.pending_groups`
  independently of replay completion.
- Read `action_execution` for accepted and refused examples and exact
  property firings or misses. Report action IDs and root sets from both
  `never_fired` and `never_fired_outside_scope`, including gaps on unchanged
  downstream actions. Gaps can predate the change.

An open review returns exit `4` (`INCONCLUSIVE`) even when current checks pass.
An isolated addition of fresh passing scenarios to the explicit root scenario
list can resolve as `resolved_scenario_additions`, including expected refusals
and the first scenario. Inspect the retained source evidence and scenario IDs.
The proof requires unchanged existing checks, rules, dependencies and model
domain, explicit identity-matched registrations and simple declarative sources.
Indirect reads, duplicate or opaque registration and uncertain sources leave
review open. Existing deletion coverage is independent.
The same proof can resolve one fresh directly declared Action registered in
the root action list with additive root scenarios in that module. Require
explicit pre/effect lists with at least one rule, no other behavioral
components or parameters, and uses confined to registration and added
Scenario action references. The retained model domain must agree.
Require an accepted execution and exact deletion detection with a first
failure for every rule occurrence, including nested paths. Inspect
`action_execution[].review_resolution` and add acceptance or refusal cases
and effect assertions for missed rules. Registering a previously declared
action, mixed edits and missing or unresolved evidence keep review open.
One direct singleton integer effect operand change, literal or single-use
local constant, can also resolve with optional additive root scenarios in the
same module. Require the same source proof, an accepted action execution and
independent detections of deletion and restoration for that exact effect.
Inspect `effect_restorations.rows[].review_resolution` and the underlying
trials. Add assertions that distinguish both the unchanged field and the
previous operand's result. Changes to existing checks or shared constants
keep this review open.
An edited guard threshold with added boundary scenarios and a removed guard
with an added scenario in another module's contract can still leave full
review open even when both ordinary validation and the relevant trials succeed.
Current failures, including warnings under `--strict`, take precedence with
exit `1`. For an observed firing, identify which branch and inputs it exercised.
A solver difference gives a legal input. Check whether a flow or trace reaches
that input from a relevant root. Use independent boundary cases for each changed
path.
See the [full change review reference](cli.md#full-change-review).

Use standalone [`mutate --base REV --full`](cli.md#mutate) for a separate experiment
on all rules of affected actions, or select an action with `--action ID`. Verify
any suggested witness against the source before adding a check, then rerun the
final review. On older versions, use the available focused check, `impact` and
mutation commands with the source diff. If local history is unavailable, run an
unfiltered check and compare with any saved inventory. Report the missing history.

Report the tested flows, verdict and any unresolved conflicts. End even a short
answer with **Changed checks**. List each weakened, removed or reversed
expectation by ID, with its previous meaning, replacement and reason. Include
approved changes under the same ID, removed flow steps, invariants, queries,
`ensures` and tighter `explore_pre` or `explore_states` limits. Write “None”
if nothing qualifies. A report after an approved exception might end like this.

> **Changed checks**
>
> - `closed_is_empty` previously required zero balance on every closed account.
>   The owner approved an exception for accounts awaiting refund settlement.
>   The original trace still reaches a positive balance.
> - `refund_pending` expected refusal. It now expects acceptance under the
>   same exception. The example still verifies the credited amount.

## MCP server (optional)

For clients that prefer typed tool discovery over a shell, the same core is
exposed as an MCP server with six tools — `check`, `show`, `refs`, `impact`,
`explore` and `trace`.

```bash
pip install "analint[mcp]"   # then configure `analint-mcp` in the client
```

Use MCP when the client benefits from discoverable, typed operations or has no
normal shell; otherwise the CLI plus the skill is the lighter path.

Configure a local stdio server in your client's MCP settings with executable
`analint-mcp` and no arguments. The process must have access to the spec files
and its required Python imports. The exact settings-file format belongs to the
client. Paths are resolved on the machine running the server; use absolute paths
when the client's working directory is uncertain.

### Tool reference

Each model inspection or verification request loads the current sources in a
fresh worker, so edits to entry points and imported modules are visible without
restarting the server. The source-only `impact` tool reads files directly. Python class identities are shared within the request.
The in-process loader still caches imports; use a fresh process for library
calls that must observe edited source files.

All six tools return structured dictionaries. Optional arguments and defaults
below match the server's tool definitions.

| Tool | Required arguments | Optional arguments |
| --- | --- | --- |
| `check` | None | `path="."`, `what_if=null`, `max_states=null`, `slice=true`, `tlc=false`, `cache=false`, `compact=false`, `checks=null`, `scenario_ids=null`, `tags=null`, `tlc_timeout=null`, `explain_slice=false`, `explain_work=false`, `explain_invariants=false` |
| `show` | None | `path="."`, `kind=null`, `name=null` |
| `refs` | `target` | `path="."`, `source=false`, `to=null`, `actions=false` |
| `impact` | `base` | `path="."` |
| `explore` | None | `path="."`, `query=null`, `what_if=null`, `include_graph=false`, `max_graph_states=null`, `observed_values=false`, `max_states=null` |
| `trace` | A property id in `query` for a useful request | `path="."`, `query=""`, `what_if=null`, `slice=true`, `max_states=null`, `cache=false`, `tlc=false`, `tlc_timeout=null` |

`check` runs the full validation pipeline. `max_states` overrides every
exploration budget and must be positive; `slice=false` corresponds to CLI
`--no-slice`. `tlc=true` tries the supported TLC fallback for INCONCLUSIVE
properties. MCP exposes no `strict` parameter; use the CLI when that policy is
needed. `checks` selects scenario/flow/query/invariant ids without removing
system actions. `scenario_ids` selects scenarios only, or adds them to explicit
`checks`. `tags` filters the scenarios in either mode, and `tlc_timeout`
bounds each TLC run. An empty `checks` list or unknown/ambiguous ids return
an `analint.error/v1` usage error. Qualified ids
(`scenario:ID`, `flow:ID`, `query:ID`, `invariant:ID`) resolve collisions. See the
[selection contract](cli.md#selecting-checks-over-one-model), including
dependency-related supporting proofs and the selected-scope JSON metadata.
For explicit selections, `model_findings` contains unrelated diagnostics
encountered during bounded exploration. These are outside the selected verdict.
**0.3.0:** sliced selections limit action exploration to selected checks
and dependencies. Check `selection.unassessed_actions` for actions whose
transition defects and fireability were outside coverage. Trace returns the
same selection metadata. An unfiltered check covers the full model.
For derived-model results, read `model.relation` for the deciding relation
and `model.attempts` for proof graph counts. The optional `slice` describes
exact exploration. Set `explain_slice=true` to include one dependency path per
member of each ordinary native property slice in `slice_dependencies`. Set
`explain_work=true` to identify shared native graphs, fresh BFS states, cache
loads and TLC counts in `exploration_work`.

Set `explain_invariants=true` for [invariant applicability](cli.md#invariants-in-scenarios-and-flows)
in scenarios and flows. Check `invariant_coverage.without_invariants` and the
missing inputs in each group.

Use `compact=true` to receive counts and up to three examples per finding
group. The report keeps each group's check context, severity and expected
rejection marker. Compact v2 summarizes selection inventories in
`selection.counts`. Use `compact=false` to retrieve every finding and action ID. See the
[compact JSON format](cli.md#compact-findings).

`show` returns an overview without a kind, an id list with just a kind, and
details with a kind/name pair. Detailed kinds are entity, event, invariant,
query, action, lifecycle, flow, scenario and contract. `refs` accepts a field,
entity/event name, action id or family id. Field reports distinguish examples
that reference a value in assertions (`scenario_assertions`, `flow_assertions`)
from examples that use a related action (`related_scenarios`, `related_flows`).
Plain names without a model match fall back to source declarations.
Use `refs(source=true, target="board_is_active")` for definition and use
locations, or set `target="create_card", to="board_is_active"` for a dependency
chain. Both options skip model execution. See [source lookup](cli.md#find-a-shared-rule-in-python-source).
From 0.14.0, `refs(actions=true, target="board_is_active")` loads a trusted
model and [traces a rule to registered actions and examples](cli.md#trace-a-rule-to-registered-actions-and-examples).
Use `impact` to compare source references with a Git base.

Reference reports include Create initialization, RHS/payload expressions and
implicit presence/terminal guards. Inspect action `presence_reads` and
`presence_writes` or entity `presence_read_by`/`presence_written_by` for
membership changes; ordinary field reports describe field values. See the
[reference contract](cli.md#refs) for default initialization and static-read semantics.

Since 0.0.6, `show(kind="query", name=ID)` returns the query type,
predicate/goal, declared budget and declarative roots without enumerating states.
`show(kind="action", name=FAMILY_ID)` accepts an unexpanded family name from
a Contract and returns `kind: "action_family"`, parameters, `where`, the shared
contract and concrete variant ids. Use a concrete id for bound action details.
See the [CLI inspection contract](cli.md#show) for fields and root inheritance.
On released 0.0.5, use overview query ids and read declarations for their details;
actions require concrete expanded ids.

A what-if file can import the entry
through `analint_spec`, but objects owned by other package modules need their
original imports, such as `from oauth.protocol import tokens`.

`explore` follows the whole model for canonical or query-specific roots. It
returns a compact artifact by default. To request the graph, supply both
`include_graph=true` and `max_graph_states=N`; the latter caps **output**, not
exploration. Above that graph size, the response retains the summary and explains
why `graph` is null. Read `completeness` separately. Set `observed_values=true`
to receive actual values and counts per field and presence slot in the summary.
An incomplete exploration labels the counts as lower bounds. Use `max_states`
to override the search budget independently of the output limit.

`trace` accepts an invariant id as well as a query id, despite the argument's
name. It follows the same slice and budget decisions as `check`. A property
without a witness returns `witness: null` with an explanation.
Invocation settings do not carry over between calls. 0.1.0: pass the same
`max_states`, `slice`, `cache`, `tlc` and `tlc_timeout` to trace. Both tools share
the selection/execution pipeline. A TLC-decided trace returns the parsed
`action_trace` and explicitly reports unavailable state snapshots; native traces
keep their state changes. See [trace output](cli.md#trace).

For example, send these arguments to `check`:

```json
{
  "path": "/absolute/path/to/ticket_spec",
  "max_states": 10000,
  "slice": true
}
```

Then inspect the witness by passing this to `trace`:

```json
{
  "path": "/absolute/path/to/ticket_spec",
  "query": "can_archive"
}
```

### Workflow and verdicts

1. `show` the inventory, then inspect the relevant action or contract.
2. Use `refs` before changing a field or transition.
3. Test a proposed property through `check(what_if=...)` using the same packaged
   entity imports as the model.
4. Apply the accepted change and list its behaviour on Spec or Contract.
5. Run `check` again and read the overall verdict and per-property findings.
   Use the CLI for [final change review](#finish-with-evidence) against Git.

The check response uses `analint.check/v1`. Treat only `verdict: "PASS"` and
`passed: true` as success; FAIL, INCONCLUSIVE and individual NOT_CHECKED results
require interpretation. Scenarios passing does not establish canonical
invariants. A retrieved trace is diagnostic evidence, not a substitute for the
full report. See [verification concepts](concepts.md).

CLI consumers must read the response, not just the process exit: `trace` exits
zero when it successfully reports a FAIL or INCONCLUSIVE property. For `check`,
an exhausted budget normally gives INCONCLUSIVE/exit 4; `--strict` promotes its
warning to overall FAIL/exit 1 while retaining per-property INCONCLUSIVE status.

### JSON schema identifiers

| Response | Schema |
| --- | --- |
| Validation report | `analint.check/v1` |
| Validation report with grouped findings | `analint.check.compact/v2`, `analint.check.compact/v1` in 0.8.0 |
| Model inventory | `analint.overview/v1` |
| Detailed object or id list | `analint.show/v1` |
| Model references | `analint.refs/v1` |
| Python declarations and paths | `analint.source_refs/v1` |
| Paths to registered actions and examples | `analint.action_refs/v1` |
| Source changes | `analint.impact/v1` |
| Exploration artifact | `analint.exploration/v1` |
| Witness/counterexample | `analint.trace/v1` |
| Operation error, where supported | `analint.error/v1` |

Classify findings by their `code` rather than message text, and skip findings
marked `"expected": true` (the intended rejection in a passing `Expect.FAIL`
scenario) when routing failures; see [finding codes](cli.md#finding-codes).
Finding codes and expected rejection metadata are available since 0.0.6.

Inspect error fields as well as schemas. Some lookup errors retain the
operation's schema. Invariant traces identify the property with `invariant`
instead of `query`; clients should accept both forms.

## Which to use

| Layer | Job |
|---|---|
| `analint` CLI / library | the executable source of truth |
| Agent Skill | teaches an agent *when and how* to use analint |
| MCP server | typed, discoverable operations with structured results |

The skill and the JSON schemas are versioned (`analint.check/v1`,
`analint.show/v1`, `analint.exploration/v1`, …) so an agent can detect stale
instructions. Validation is always mandatory: a skill is prompt text, not a typed
guarantee.
