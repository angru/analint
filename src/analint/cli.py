from __future__ import annotations

import json
import sys
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

import typer
from typer.core import TyperGroup

from analint import query as q
from analint.impact import impact as source_impact
from analint.models.root import Spec
from analint.reporter.json_reporter import report_json
from analint.reporter.terminal import report_terminal
from analint.source_refs import source_refs
from analint.validator.engine import build_spec, validate
from analint.validator.run_budget import run_bounded
from analint.validator.selection import SelectionError

if TYPE_CHECKING:
    from types import ModuleType

    from analint.reporter.exploration_artifact import ExplorationArtifact

# Exit codes (stable interface for agents and CI):
#   0 — checks passed (warnings allowed unless --strict)
#   1 — findings: structural errors, failed scenarios, or warnings with --strict
#   2 — usage error (click default)
#   3 — the spec could not be loaded
#   4 — inconclusive: a query exhausted max_states without a verdict (proved nothing)


class OutputFormat(StrEnum):
    terminal = "terminal"
    json = "json"


class _DefaultToCheck(TyperGroup):
    """`analint PATH` keeps working: an unknown first argument routes to `check`.

    Decided by inspecting the argument, not by catching ``UsageError``: modern
    Typer (>=0.26) vendors its own copy of Click as ``typer._click``, so the
    exception it raises is a *different* class from the external
    ``click.exceptions.UsageError`` and would not be caught. We also avoid
    importing the external ``click`` entirely; the ctx/command are an opaque
    pass-through to ``super()`` (see research/29).
    """

    def resolve_command(self, ctx: Any, args: list[str]) -> tuple[str | None, Any, list[str]]:
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            args = ["check", *args]
        return super().resolve_command(ctx, args)


app = typer.Typer(
    cls=_DefaultToCheck,
    add_completion=False,
    help="Spec checker — declare how a system behaves, verify it stays consistent.",
)


def _version_callback(value: bool) -> None:
    if value:
        from analint import __version__

        typer.echo(f"analint {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the analint version and exit.",
    ),
) -> None:
    if ctx.invoked_subcommand is None:
        ctx.invoke(check)


@app.command()
def check(
    path: Path = typer.Argument(Path("."), help="Directory with spec.py, or a spec file"),
    format: OutputFormat = typer.Option(
        OutputFormat.terminal, "--format", "-f", help="Output format: terminal or json"
    ),
    base: str | None = typer.Option(
        None, "--base", help="Limit never_fired notes to actions affected since a Git revision."
    ),
    checks: list[str] | None = typer.Option(
        None,
        "--only",
        "--check",
        help="Select a scenario, flow, query or invariant by ID or KIND:ID. Repeat to combine.",
    ),
    scenario: list[str] | None = typer.Option(
        None, "--scenario", "-s", help="Select scenarios by ID. Can be combined with --only."
    ),
    tag: list[str] | None = typer.Option(
        None, "--tag", "-t", help="Filter scenarios by tag (repeatable)"
    ),
    prove: bool = typer.Option(
        False,
        "--prove",
        help="Also try inductive safety proofs without exploration limits (requires analint[smt]).",
    ),
    strict: bool = typer.Option(False, "--strict", help="Treat warnings as errors"),
    what_if: Path | None = typer.Option(
        None,
        "--what-if",
        help="Also load this .py file into the model (hypothesis check, spec files untouched)",
    ),
    deadline: float | None = typer.Option(
        None, "--deadline", help="Wall seconds for the entire check, including coverage (POSIX)."
    ),
    coverage_seconds: float | None = typer.Option(
        None, "--coverage-seconds", help="Shared wall seconds for sliced action coverage (POSIX)."
    ),
    max_states: int | None = typer.Option(
        None,
        "--max-states",
        min=1,
        help="Override every exploration budget (canonical and per query) for this run",
    ),
    fast: bool | None = typer.Option(
        None, "--fast/--no-fast", help="Learn engine routes or force stock"
    ),
    locked: bool = typer.Option(
        False,
        "--locked",
        help="Require current engine routes from analint.lock and keep it read-only",
    ),
    profile: Path | None = typer.Option(
        None, "--profile", help="Use this engine profile with --fast instead of analint.toml"
    ),
    engines: list[str] | None = typer.Option(
        None,
        "--engine",
        help="Override an engine preference with --fast (repeatable SELECTOR=ENGINE)",
    ),
    no_slice: bool = typer.Option(
        False,
        "--no-slice",
        help="Explore the whole model for every check instead of each check's slice",
    ),
    tlc: bool = typer.Option(
        False,
        "--tlc",
        help="Hand every INCONCLUSIVE invariant/query to TLC on its slice (needs Java + TLC)",
    ),
    tlc_timeout: float | None = typer.Option(
        None, "--tlc-timeout", min=1, help="Seconds per TLC run (default: no limit)"
    ),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Reuse explorations of unchanged slices from earlier runs "
        "(~/.cache/analint, or $ANALINT_CACHE_DIR)",
    ),
    explain_invariants: bool = typer.Option(
        False,
        "--explain-invariants",
        help="Show which invariants ran in scenarios and flows and which inputs were missing.",
    ),
    explain_work: bool = typer.Option(
        False,
        "--explain-work",
        help="Report graph sizes, reuse, engine stage timings and change-rule fallbacks.",
    ),
    explain_slice: bool = typer.Option(
        False,
        "--explain-slice",
        help="Explain field and action inclusion in each native property closure.",
    ),
    explain_recovery: bool = typer.Option(
        False,
        "--explain-recovery",
        help="Show NoDeadEnd graph and budget decisions in terminal output (also included in JSON).",
    ),
    compact: bool = typer.Option(
        False, "--compact", help="Group findings and summarize selection inventories in JSON"
    ),
) -> None:
    """Validate the spec: structural checks + scenario runs."""
    if compact and format != OutputFormat.json:
        raise typer.BadParameter("requires --format json", param_hint="--compact")
    try:
        if fast and tlc_timeout is not None:
            raise SelectionError("--fast is incompatible with --tlc-timeout")
        result = run_bounded(
            partial(
                validate,
                path,
                checks=checks,
                base=base,
                scenario_ids=scenario or None,
                tags=tag or None,
                extra=what_if,
                max_states=max_states,
                sliced=not no_slice,
                explain_slice=explain_slice,
                explain_work=explain_work,
                explain_invariants=explain_invariants,
                tlc=tlc,
                tlc_timeout=tlc_timeout,
                cache=cache,
                fast=fast,
                profile=profile,
                engines=engines,
                locked=locked,
                write_lock=True,
                prove=prove,
                explain_recovery=explain_recovery,
            ),
            deadline,
            coverage_seconds,
        )
    except SelectionError as exc:
        if format == OutputFormat.json:
            typer.echo(json.dumps(exc.to_dict()))
            raise typer.Exit(2) from None
        raise typer.BadParameter(str(exc)) from None

    if format == "json":
        report_json(result, strict, compact=compact)
    else:
        report_terminal(result, strict, explain_recovery=explain_recovery)

    if result.load_errors or result.spec_id == "__empty__":
        raise typer.Exit(3)
    verdict = result.effective_verdict(strict)
    if verdict == "FAIL":
        raise typer.Exit(1)
    if verdict == "INCONCLUSIVE":
        raise typer.Exit(4)


def _print_exploration(art: ExplorationArtifact) -> None:
    s, c = art.summary, art.completeness
    src = f"{art.source['kind']}" + (f" ({art.source['query']})" if art.source["query"] else "")
    print(f"analint explore  spec: {art.spec['id']}  source: {src}")
    status = "COMPLETE" if c["complete"] else f"INCOMPLETE ({', '.join(c['reasons'])})"
    print(f"  {status}  max_states={c['max_states']}")
    print(
        f"  roots {s['roots']}  states {s['states']}  edges {s['edges']}  "
        f"max_depth {s['max_depth']}"
    )
    b = s["branching"]
    print(
        f"  dead_ends {s['dead_ends']}  self_loops {s['self_loops']}  "
        f"branching {b['min']}/{b['mean']}/{b['max']}"
    )
    if observed := s.get("observed_values"):
        qualifier = "lower bounds" if observed["count_kind"] == "lower_bound" else "exact counts"
        print(f"  Observed field values ({qualifier}):")
        for label, row in observed["fields"].items():
            declared = f"  declared: {json.dumps(row['declared'])}" if row["declared"] else ""
            print(
                f"    {label}: {row['distinct_count']} distinct {json.dumps(row['values'])}{declared}"
            )
    if s["fired_actions"]:
        print(f"  fired: {', '.join(s['fired_actions'])}")
    for action_id, reason in s["excluded_actions"].items():
        print(f"  excluded {action_id}: {reason}")
    for finding in art.findings:
        print(f"  {finding['severity']} {finding['location']}: {finding['message']}")


@app.command()
def explore(
    path: Path = typer.Argument(Path("."), help="Directory with spec.py, or a spec file"),
    query: str | None = typer.Option(
        None, "--query", help="Explore this query id's state space (default: the canonical initial)"
    ),
    format: OutputFormat = typer.Option(
        OutputFormat.terminal, "--format", "-f", help="Output format: terminal or json"
    ),
    include_graph: bool = typer.Option(
        False, "--include-graph", help="Emit the full node/edge graph in JSON (default: compact)"
    ),
    observed_values: bool = typer.Option(
        False,
        "--observed-values",
        help="Show distinct field and presence values in recorded states",
    ),
    max_states: int | None = typer.Option(
        None, "--max-states", min=1, help="Override the exploration budget"
    ),
    what_if: Path | None = typer.Option(
        None, "--what-if", help="Also load this .py file into the model (spec files untouched)"
    ),
) -> None:
    """Explore the reachable state space (canonical or one query's) and report it."""
    from analint.validator.exploration_service import ExplorationError, explore_path

    try:
        artifact = explore_path(
            path,
            query_id=query,
            what_if=what_if,
            include_graph=include_graph,
            observed_values=observed_values,
            max_states=max_states,
        )
    except ExplorationError as exc:
        if format == "json":
            print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
        else:
            typer.echo(f"EXPLORE ERROR ({exc.kind}): {exc.message}", err=True)
            for detail in exc.details:
                typer.echo(f"  - {detail}", err=True)
        raise typer.Exit(3) from None

    if format == "json":
        print(json.dumps(artifact.to_dict(), indent=2, ensure_ascii=False))
    else:
        _print_exploration(artifact)


def _print_trace(t: dict) -> None:
    kind = "invariant" if "invariant" in t else "query"
    print(f"analint trace  {kind}: {t[kind]}  status: {t['status']}")
    if "verification_verdict" in t:
        print(f"  Selected verification: {t['verification_verdict']}")
    if t.get("model_findings"):
        print("  Model diagnostics (do not affect selected verdict):")
        for finding in t["model_findings"]:
            print(f"    {finding['severity']} [{finding['location']}] {finding['message']}")
    if t.get("backend") == "tlc":
        print(f"  {t['message']}")
        for i, action in enumerate(t["action_trace"] or [], 1):
            print(f"  {i}. {action}")
        return
    if t.get("root") is None:
        print(f"  {t.get('message', 'no witness/counterexample to trace')}")
        return
    if t.get("message"):
        print(f"  {t['message']}")
    print(f"  root: init #{t['root']['index']}  {t['root']['node']}")
    for i, step in enumerate(t["steps"], 1):
        changes = (
            ", ".join(f"{c['field']}: {c['before']} → {c['after']}" for c in step["changes"])
            or "(no field change)"
        )
        print(f"  {i}. {step['action']}")
        print(f"       {changes}")
    print("  final state:")
    for field_label, value in t["final_state"].items():
        print(f"    {field_label} = {value}")


@app.command()
def trace(
    query: str = typer.Argument(..., help="The query or invariant id to trace"),
    path: Path = typer.Option(
        Path("."), "--path", "-p", help="Directory with spec.py, or a spec file"
    ),
    format: OutputFormat = typer.Option(
        OutputFormat.terminal, "--format", "-f", help="Output format: terminal or json"
    ),
    what_if: Path | None = typer.Option(
        None, "--what-if", help="Also load this .py file into the model (spec files untouched)"
    ),
    no_slice: bool = typer.Option(
        False,
        "--no-slice",
        help="Trace on the whole model instead of the property's slice (as check --no-slice)",
    ),
    max_states: int | None = typer.Option(
        None, "--max-states", min=1, help="Use the check budget override"
    ),
    cache: bool = typer.Option(False, "--cache", help="Reuse the check's exploration cache"),
    tlc: bool = typer.Option(
        False, "--tlc", help="Use TLC fallback; return its action trace when decided there"
    ),
    tlc_timeout: float | None = typer.Option(
        None, "--tlc-timeout", min=1, help="Seconds per TLC run"
    ),
) -> None:
    """Show a query or invariant's witness/counterexample as states and changes."""
    from analint.validator.exploration_service import ExplorationError, trace_query

    try:
        result = trace_query(
            path,
            query,
            what_if=what_if,
            sliced=not no_slice,
            max_states=max_states,
            cache=cache,
            tlc=tlc,
            tlc_timeout=tlc_timeout,
        )
    except ExplorationError as exc:
        if format == "json":
            print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
        else:
            typer.echo(f"TRACE ERROR ({exc.kind}): {exc.message}", err=True)
        raise typer.Exit(2 if exc.kind == "usage" else 3) from None

    if format == "json":
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_trace(result)


@app.command()
def impact(
    base: str = typer.Option(..., "--base", help="Local Git revision to compare against"),
    path: Path = typer.Option(
        Path("."), "--path", "-p", help="Directory with spec.py, or a spec file"
    ),
) -> None:
    """Compare Python declarations and flag lost shared references for review (JSON)."""
    payload = source_impact(base, path)
    if "error" in payload:
        _emit_error(payload)
    _emit(payload)


@app.command()
def mutate(
    base: str | None = typer.Option(None, "--base", help="Compare against a local Git revision"),
    action: list[str] | None = typer.Option(
        None, "--action", help="Action or family ID (repeatable)"
    ),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    what_if: Path | None = typer.Option(None, "--what-if"),
    depth: int = typer.Option(3, "--depth", min=0, help="Steps before the target action"),
    max_states: int = typer.Option(20000, "--max-states", min=1),
    property_timeout: float = typer.Option(
        60.0, "--property-timeout", min=0.001, help="Seconds per property run, including baseline"
    ),
    full: bool = typer.Option(False, "--full", help="Try all rules of actions affected by --base"),
    properties: bool = typer.Option(
        False, "--properties", help="Also run property checks on survivors (slow)"
    ),
    format: OutputFormat = typer.Option(OutputFormat.terminal, "--format", "-f"),
) -> None:
    """Experimental: remove one guard or effect at a time and look for missing examples."""
    from analint.mutation import mutate as run_mutations
    from analint.validator.engine import prepare_model

    if (base is None) == (not action):
        raise typer.BadParameter("Choose --base REV or one or more --action IDs")
    if full and base is None:
        raise typer.BadParameter("--full requires --base")
    prepared = prepare_model(path, what_if=what_if)
    if prepared.load_errors or prepared.spec is None:
        _emit(
            {"error": "could not load spec", "load_errors": [str(e) for e in prepared.load_errors]}
        )
        raise typer.Exit(3)
    if prepared.has_structural_errors:
        _emit_error(
            {
                "error": "invalid spec",
                "findings": [f.to_dict() for f in prepared.structural_findings],
            }
        )
    try:
        report = run_mutations(
            prepared,
            path,
            base,
            action or [],
            depth,
            max_states,
            properties,
            full,
            property_timeout,
        )
    except SelectionError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if "error" in report:
        _emit_error(report)
    if format == OutputFormat.json:
        _emit(report)
        return
    typer.echo(
        f"{report['total']} removals, {len(report['detected'])} detected, "
        f"{report['same_transition']} same accepted transition, {len(report['review'])} to review"
    )
    if not properties:
        typer.echo("Examples only. Use --properties to check surviving variants.")
    if not report["smt_available"]:
        typer.echo("Install analint[smt] to compare accepted transitions.")
    if report.get("statement_review"):
        typer.echo("Changed statements may affect selection. Inspect impact and use --action.")
    if report.get("loop_review"):
        typer.echo("Changed loops may affect selection. Inspect impact and use --action.")
    groups: dict[str, list[dict]] = {}
    for row in report["review"]:
        groups.setdefault(row["rule"], []).append(row)
    for rule, rows in groups.items():
        typer.echo(rule)
        for row in rows:
            source = row["source"]
            location = f"{source['id']}:{source['line']}" if source else "source unknown"
            detail = row["status"] + ", no chain found within limits"
            if flow := row.get("flow"):
                detail = f"from {flow['given_kind']} {flow['given_from']}: {' -> '.join(flow['actions'])} ({flow['expected']})"
            if "property_timeout" in row:
                detail += f" [properties inconclusive after {row['property_timeout']:g}s]"
            elif row.get("properties") == "INCONCLUSIVE":
                detail += " [properties inconclusive]"
            typer.echo(f"  {row['id']} {location} — {detail}")


@app.command()
def show(
    kind: str | None = typer.Argument(
        None,
        help="entity | event | invariant | query | action | lifecycle | flow | scenario | contract",
    ),
    name: str | None = typer.Argument(None, help="id, action family, or class name"),
    path: Path = typer.Option(
        Path("."), "--path", "-p", help="Directory with spec.py, or a spec file"
    ),
    card: bool = typer.Option(False, "--card", help="Render one or all actions as Markdown."),
    expand: list[str] | None = typer.Option(
        None, "--expand", help="Open a named expression on a card. Repeat for nested names."
    ),
) -> None:
    """Inspect the model as JSON or read an action card."""
    if card and kind != "action":
        raise typer.BadParameter("--card requires show action")
    if expand and not card:
        raise typer.BadParameter("--expand requires --card")
    spec, modules = _load_model_or_exit(path)
    payload = q.show(spec, kind, None if card else name)
    if "error" in payload:
        _emit_error(payload)
    if card:
        from analint.reporter.cards import action_cards

        try:
            typer.echo(action_cards(spec, modules, name, expand or []))
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        return
    _emit(payload)


@app.command()
def refs(
    target: str = typer.Argument(..., help="Model target, Python name or file.py:name"),
    path: Path = typer.Option(
        Path("."), "--path", "-p", help="Directory with spec.py, or a spec file"
    ),
    actions: bool = typer.Option(
        False, "--actions", help="Load the model and trace a source rule to actions and examples."
    ),
    source: bool = typer.Option(
        False, "--source", help="Inspect Python declarations without loading the model."
    ),
    to: str | None = typer.Option(
        None, "--to", help="Follow source dependencies from TARGET to this name. Implies --source."
    ),
) -> None:
    """List model references or locate a Python declaration and its uses (JSON)."""
    if actions and (source or to is not None):
        raise typer.BadParameter(
            "--actions loads the model and cannot be used with --source or --to"
        )
    if source or to is not None:
        payload = source_refs(path, target, to)
    else:
        spec, modules = _load_model_or_exit(path)
        payload = (
            source_refs(path, target, model=(spec, modules))
            if actions
            else q.refs(spec, target, source_path=path)
        )
    if "error" in payload:
        _emit_error(payload)
    _emit(payload)


def _load_model_or_exit(path: Path) -> tuple[Spec, list[ModuleType]]:
    spec, modules, load_errors = build_spec(path)
    if spec is None:
        _emit({"error": "no spec found", "load_errors": [str(e) for e in load_errors]})
        raise typer.Exit(3)
    return spec, modules


def _emit(payload: dict) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _emit_error(payload: dict) -> Never:
    _emit(payload)
    raise typer.Exit(1)
