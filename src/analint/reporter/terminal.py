from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator
from itertools import batched, chain, pairwise

from rich.console import Console, Group
from rich.markup import escape

from analint.reporter.base import (
    Code,
    FlowResult,
    InvariantResult,
    QueryResult,
    ScenarioResult,
    Severity,
    ValidationResult,
)

console = Console()


def report_terminal(
    result: ValidationResult, strict: bool = False, *, explain_recovery: bool = False
) -> None:
    from importlib.metadata import version as _ver

    try:
        ver = _ver("analint")
    except Exception:
        ver = "dev"

    console.print(f"\n[bold]analint v{ver}[/bold]  spec: [cyan]{escape(result.spec_name)}[/cyan]\n")

    if stop := result.interruption:
        console.print(
            f"Partial report. {stop['limit']} limit reached after {stop['elapsed_seconds']:.2f}s "
            f"at {stop['location']} ({stop['backend'] or 'check'}, {stop['stage']}).",
            markup=False,
        )
        option = "--deadline" if stop["limit"] == "deadline" else "--coverage-seconds"
        console.print(f"Rerun with a larger {option} on POSIX to finish the pending work.")
        for field in ("pending_checks", "pending_actions", "pending_change_rules"):
            if names := stop[field]:
                console.print(
                    f"  {field.replace('_', ' ')} ({len(names)}): " + ", ".join(names[:5]),
                    markup=False,
                )
    if result.exploration_work is not None:
        _print_work(result.exploration_work)

    if result.selection is not None:
        console.print("[bold]SELECTED CHECKS[/bold] (verdict applies only to this scope)")
        console.print("  " + ", ".join(result.selection["requested"]), markup=False)
        console.print()

    if result.load_errors:
        for err in result.load_errors:
            console.print(f"  [red]LOAD ERROR[/red]  {escape(err)}")
        console.print()
        return

    console.print("[bold]STRUCTURAL[/bold]")
    if result.spec_id == "__partial__" and result.interruption is not None:
        console.print("  [dim]model preparation incomplete[/dim]")
    elif not result.structural_findings:
        console.print("  [green]OK[/green]   no structural issues")
    else:
        errors = [f for f in result.structural_findings if f.severity == Severity.ERROR]
        warnings = [f for f in result.structural_findings if f.severity == Severity.WARNING]
        for f in errors:
            console.print(f"  [red]ERROR[/red]  {escape(f'[{f.location}]')} {escape(f.message)}")
        for f in warnings:
            console.print(
                f"  [yellow]WARN[/yellow]   {escape(f'[{f.location}]')} {escape(f.message)}"
            )
        references = []
        for f in result.structural_findings:
            if f.code == Code.SHARED_EXAMPLE_CONSTANT:
                references.append(f)
            elif f.severity == Severity.INFO:
                console.print(
                    f"  [cyan]REVIEW[/cyan] {escape(f'[{f.location}]')} {escape(f.message)}"
                )
        if len(references) > 1 and result.selection is None:
            console.print(
                f"  [dim]INFO   {len(references)} shared constants without a paired sample. "
                "See -f json for locations.[/dim]"
            )
        else:
            for f in references:
                console.print(
                    f"  [dim]INFO[/dim]   {escape(f'[{f.location}]')} {escape(f.message)}"
                )
        if errors:
            console.print("\n  [red]Structural errors found — scenario validation skipped[/red]")
            _print_summary(result, strict)
            return

    console.print()

    if not result.scenario_results:
        console.print("[bold]SCENARIOS[/bold]")
        console.print(
            "  [dim]no completed scenarios[/dim]"
            if result.interruption
            else "  [dim]no scenarios found[/dim]"
        )
    else:
        console.print("[bold]SCENARIOS[/bold]")
        _print_fixture_rows(chain.from_iterable(map(_scenario_lines, result.scenario_results)))

    if result.invariant_coverage is not None:
        _print_invariant_coverage(result.invariant_coverage)

    if result.exploration_findings:
        console.print()
        console.print("[bold]EXPLORATION[/bold]")
        for f in result.exploration_findings:
            color = "red" if f.severity == Severity.ERROR else "yellow"
            console.print(
                f"  [{color}]{f.severity.value:<5}[/{color}]  {escape(f'[{f.location}]')} {escape(f.message)}"
            )

    if result.model_coverage is not None:
        assert result.selection is not None
        console.print()
        console.print("[bold]MODEL DIAGNOSTICS[/bold] (do not affect selected verdict)")
        for finding in result.model_findings:
            console.print(
                f"  {finding.severity.value} [{finding.location}] {finding.message}", markup=False
            )
        if not result.model_findings:
            console.print("  [dim]no unrelated findings in the assessed coverage[/dim]")
        coverage = result.model_coverage
        console.print(
            f"  Action coverage: {coverage['explorations']} explorations, "
            f"{coverage['capped_explorations']} capped, "
            f"{len(coverage['excluded_actions'])} excluded actions; "
            "unselected invariants are not proved",
            markup=False,
        )
        covered = result.selection["covered_actions"]
        unassessed = result.selection["unassessed_actions"]
        console.print(
            "  Included in bounded exploration or safety proofs: " + (", ".join(covered) or "none"),
            markup=False,
        )
        if unassessed:
            console.print(
                "  Transition defects and fireability not assessed for: " + ", ".join(unassessed),
                markup=False,
            )

    if result.flow_results:
        console.print()
        console.print("[bold]FLOWS[/bold]")
        _print_fixture_rows(chain.from_iterable(map(_flow_lines, result.flow_results)))

    focused = result.never_fired_scope is not None
    if (scope := result.never_fired_scope) is not None:
        console.print(
            f"\nNever fired notes focused on {len(scope['actions'])} actions "
            f"affected since {scope['base'][:12]} (source comparison only).",
            markup=False,
        )
        if result.never_fired_scope_note:
            console.print("  " + result.never_fired_scope_note, markup=False)

        # Large lists collapse to a count on each property. Show the IDs
        # once so repeated gaps do not bury the actions under review.
        missing = {
            name
            for item in (*result.invariant_results, *result.query_results)
            for group in item.never_fired.values()
            for name in group
        }
        if len(missing) > 3:
            console.print(
                "  Never fired in at least one check and root set: " + ", ".join(sorted(missing)),
                markup=False,
            )
        outside = {
            name
            for item in (*result.invariant_results, *result.query_results)
            for group in item.never_fired_outside_scope.values()
            for name in group
        }
        if outside:
            edited = bool(scope["actions"] or result.never_fired_scope_note)
            detail = f"{len(outside)} distinct action IDs"
            if edited and len(outside) <= 3:
                preview = ", ".join(sorted(outside))
                if len(preview) + len("  Never fired outside scope: ") <= console.width:
                    detail = preview
            console.print(
                f"  Never fired outside scope: {detail} in at least one check and root set. "
                "See never_fired_outside_scope in JSON.",
                markup=False,
            )
            if edited:
                console.print("  These gaps can predate the change.", markup=False)

    if result.invariant_results:
        console.print()
        console.print("[bold]INVARIANTS[/bold]")
        for ir in result.invariant_results:
            _print_invariant(ir, focused=focused)

    if result.query_results:
        console.print()
        console.print("[bold]QUERIES[/bold]")
        for qr in result.query_results:
            _print_query(qr, explain_recovery=explain_recovery, focused=focused)

    if result.induction is not None:
        console.print(
            "\n[bold]INDUCTION[/bold] (without exploration limits, separate from verdict)"
        )
        for key, row in result.induction["properties"].items():
            console.print(f"  {row['status']}  {key}  {row.get('reason', '')}", markup=False)
            if "action" in row:
                console.print(f"    Action {row['action']}", markup=False)
            if "before" in row:
                console.print(
                    f"    Hypothetical step {row['before']} → {row['after']}", markup=False
                )
        for key in result.induction.get("lost", []):
            console.print(f"  Previously proved  {key}", markup=False)

    console.print()
    _print_summary(result, strict)


def _model_note(model: dict | None) -> str:
    if model is None:
        return ""
    system = f"system {model['system_id']}"
    relation = model["relation"]
    if relation == "over-approx":
        return escape(f", {system}, proved via over-approximation")
    if relation == "under-approx: replayed":
        replay = next(a for a in model["attempts"] if a["relation"] == relation)
        return escape(
            f", {system}, under-approx: replayed, init #{replay['root']}, trace may not be shortest"
        )
    if relation is None:
        replay = ", replay failed" if "candidate_trace" in model["attempts"][0] else ""
        return escape(f", {system}{replay}, exact re-check inconclusive")
    return escape(f", {system}, exact")


def _print_work(work: dict) -> None:
    console.print("[bold]EXPLORATION WORK[/bold]")
    console.print(
        f"  Native BFS states built: {work['native_states_built']}; maximum reported per check: {work['max_reported_states_per_check']}"
    )
    if work["tlc_runs"]:
        total = work["total_search_states"]
        console.print(
            f"  Total search states including TLC: {total if total is not None else 'unavailable'}"
        )
    for graph in work["native_graphs"]:
        status = "complete" if graph["complete"] else "partial"
        console.print(
            f"  Graph {graph['id']} ({graph['origin']}, {graph['phase']}): {graph['states']} states, "
            f"{graph['roots']} {graph['root_source']} roots, budget {graph['budget']}, {status}",
            markup=False,
        )
    for prop, row in work["properties"].items():
        number = row["native_graph_id"]
        if number is not None:
            console.print(f"  {prop}: native graph {number}", markup=False)
    for run in work["tlc_runs"]:
        count = run["distinct_states"] if run["distinct_states"] is not None else "unavailable"
        console.print(
            f"  TLC {run['property']}: {run['status']}, distinct states {count}", markup=False
        )
    for row in work.get("stages", ()):
        stage = row["stage"].replace("_", " ")
        root = f", {row['root_source']} roots" if row["root_source"] != "canonical" else ""
        coverage_ms = row.get("coverage_self_ms", 0.0)
        coverage = f" ({coverage_ms:.1f} ms of coverage in {row['phase']})" if coverage_ms else ""
        if row["stage"] == "property_decision" and (nested := row.get("nested_coverage_ms")):
            coverage += f" (includes {nested:.1f} ms of action coverage)"
        console.print(
            f"  {row['backend']} {stage} ({row['location']}{root}): "
            f"{row['elapsed_ms']:.1f} ms across {row['calls']} calls{coverage}",
            markup=False,
        )
    for group in work.get("change_rule_groups", ()):
        rules = ", ".join(f"#{number}" for number in group["rules"])
        console.print(
            f"  {group['backend']} shared change-rule attempt for {group['location']} "
            f"({group['root_source']}): ensures {rules}",
            markup=False,
        )
    for fallback in work.get("change_rule_fallbacks", ()):
        console.print(
            f"  {fallback['location']} ensures #{fallback['rule']} "
            f"({fallback['root_source']}): using stock because {fallback['reason']}",
            markup=False,
        )
    console.print()


def _print_slice_dependencies(report: dict | None) -> None:
    if report is None:
        return
    console.print(f"         Property closure ({report['mode'].replace('_', ' ')}):", markup=False)
    for row in report["inclusions"]:
        relation = row["reason"].replace("_", " ")
        console.print(f"           {row['member']} ← {row['from']} ({relation})", markup=False)


def _print_never_fired(groups: dict[str, list[str]], *, focused: bool = False) -> None:
    if not groups:
        return
    root, actions = next(iter(groups.items()))
    names = ", ".join(actions) if len(actions) <= 3 else ""
    extra = f" (+{len(groups) - 1} root sets in JSON)" if len(groups) > 1 else ""
    note = f"         ↳ never fired ({root}): {names}{extra}"
    if not names or len(note) > console.width or (focused and extra):
        ids = sorted({name for group in groups.values() for name in group})
        detail = f"{len(ids)} (IDs in JSON)"
        if focused and len(ids) <= 3:
            detail = f"{', '.join(ids)} (roots in JSON)"
        note = f"         ↳ never fired in at least one root set: {detail}"
    console.print(note, markup=False)


def _print_query(qr: QueryResult, *, explain_recovery: bool = False, focused: bool = False) -> None:
    colors = {"PASS": "green", "FAIL": "red", "INCONCLUSIVE": "yellow"}
    color = colors.get(qr.status, "white")
    meta = (
        f"({qr.kind}, {qr.states_explored} states"
        f"{', exploration limits' if qr.exploration_limited else ''}"
        f"{_slice_note(qr.slice)}{_time_note(qr.elapsed_ms)}{_backend_note(qr.backend)}{_model_note(qr.model)})"
    )
    console.print(f"  [{color}]{qr.status:<4}[/{color}]  {escape(qr.query_id):<40} {meta}")
    _print_never_fired(qr.never_fired, focused=focused)
    _print_slice_dependencies(qr.slice_dependencies)
    if explain_recovery and qr.kind == "NoDeadEnd":
        if qr.model and qr.model["proof_rule"] == "local-recovery":
            _print_recovery(qr.model)
        elif qr.states_explored:
            msg = (
                "         Recovery used the exact closed slice."
                if qr.slice is not None and qr.slice.get("fields") != ["*"]
                else "         Recovery used whole-model exploration."
                if qr.slice is not None
                else "         Recovery used whole-model exploration with slicing disabled."
            )
            console.print(msg, markup=False)
    for f in qr.findings:
        if f.severity == Severity.ERROR:
            console.print(f"         [red]↳[/red] {escape(f.message)}")
        elif f.severity == Severity.WARNING:
            console.print(f"         [yellow]↳[/yellow] {escape(f.message)}")
        else:
            console.print(f"         [dim]↳[/dim] {escape(f.message)}")


def _print_recovery(model: dict) -> None:
    """Explain the decision path separately from supporting action coverage."""
    console.print(f"         Recovery graphs (max_states={model['max_states']}):", markup=False)
    for index, attempt in enumerate(model["attempts"]):
        graph = attempt["graph"].replace("_", " ")
        if graph == "recovery projection" and "budget" not in attempt:
            graph += " (not explored)"
        count = attempt["states_explored"]
        budget = attempt.get("budget")
        size = f", {count} states" if count is not None else ""
        if budget is not None:
            size += f", limit {budget}"
        bound = attempt.get("restored_state_bound")
        if bound is not None:
            size += f", restored bound {count} × 2^{attempt['restorable_flags']} = {bound}"
        reasons = attempt.get("proof_blockers", [])
        reason = "; ".join(reasons[:3])
        if len(reasons) > 3:
            reason += f"; {len(reasons) - 3} further blockers in JSON"
        if index == len(model["attempts"]) - 1:
            graph = f"Selected {graph}"
            if attempt["graph"] == "recovery_projection" and attempt["status"] == "PASS":
                reason = "every projected state has a recovery path through intact actions"
        console.print(
            f"           {graph}: {attempt['status']}{size}" + (f" — {reason}" if reason else ""),
            markup=False,
        )
    coverage = model["action_coverage"]
    peak = coverage["largest_certificate"]
    if peak:
        console.print(
            f"         Largest projected action certificate: {peak['action']}, "
            f"{peak['states_explored']} states (configured projection limit {coverage['projection_limit']})",
            markup=False,
        )
    for row in coverage["capped_fallbacks"]:
        console.print(
            f"         Action coverage for {row['action']}: {row['projection']} projection reached its "
            f"{row['projection_limit']}-state limit ({row['projection_states']} states observed); "
            f"exact coverage used {row['exact_states']} states"
            + (" (incomplete)" if not row["exact_complete"] else ""),
            markup=False,
        )
    omitted = coverage["capped_fallback_count"] - len(coverage["capped_fallbacks"])
    if omitted:
        console.print(
            f"         {omitted} additional actions used coverage after a capped projection.",
            markup=False,
        )


def _print_invariant_coverage(report: dict) -> None:
    console.print("\n[bold]INVARIANTS IN SCENARIOS AND FLOWS[/bold]")
    if not report["fixture_count"]:
        console.print("  No scenarios or flows ran.")
        return
    console.print(
        f"  {report['fixture_count']} examples, "
        f"{len(report['without_invariants'])} with no applicable invariant."
    )
    if report["never_checked"]:
        console.print(
            "  Never checked in these examples: " + ", ".join(report["never_checked"]), markup=False
        )
    for group in report["groups"]:
        examples = group["fixtures"]
        for name, steps in list(examples.items())[:3]:
            labels = ["given" if index == 0 else f"step {index}" for index in steps]
            console.print(f"  {name} ({', '.join(labels)})", markup=False)
        if len(examples) > 3:
            console.print(f"  ... and {len(examples) - 3} others. Use JSON for the complete list.")
        console.print("    Checked: " + (", ".join(group["checked"]) or "none"), markup=False)
        for name, keys in group["skipped"].items():
            console.print(f"    Skipped {name} (missing {', '.join(keys)})", markup=False)
    console.print()


def _print_fixture_rows(lines: Iterable[str]) -> None:
    # Let Rich wrap and style each row independently while rendering and
    # flushing bounded batches. Plain output can skip regex highlighting
    # because Rich discards those styles unless color or recording is enabled.
    highlight = False if console.color_system is None and not console.record else None
    for batch in batched(lines, 128):
        console.print(Group(*(console.render_str(line, highlight=highlight) for line in batch)))


def _flow_lines(fr: FlowResult) -> Iterator[str]:
    status = "[green]PASS[/green]" if fr.passed else "[red]FAIL[/red]"
    meta = f"({fr.actions_run} actions run)"
    label = f"{fr.flow_id} — {fr.flow_name}" if fr.flow_name else fr.flow_id
    yield f"  {status}  {escape(label):<40} {meta}"
    if fr.trace:
        yield f"         [dim]↳ {escape(' → '.join(fr.trace))}[/dim]"
    for f in fr.findings:
        fcolor = "green" if f.expected else "red" if f.severity == Severity.ERROR else "yellow"
        message = f"Expected refusal — {f.message}" if f.expected else f.message
        yield f"         [{fcolor}]↳[/{fcolor}] {escape(message)}"


def _print_invariant(ir: InvariantResult, *, focused: bool = False) -> None:
    colors = {"PASS": "green", "FAIL": "red", "INCONCLUSIVE": "yellow", "NOT_CHECKED": "yellow"}
    color = colors.get(ir.status, "white")
    meta = (
        f"({ir.states_explored} states{_slice_note(ir.slice)}"
        f"{', exploration limits' if ir.exploration_limited else ''}"
        f"{_time_note(ir.elapsed_ms)}{_backend_note(ir.backend)}{_model_note(ir.model)})"
    )
    console.print(f"  [{color}]{ir.status:<11}[/{color}] {escape(ir.label):<40} {meta}")
    _print_never_fired(ir.never_fired, focused=focused)
    _print_slice_dependencies(ir.slice_dependencies)
    for f in ir.findings:
        fcolor = "red" if f.severity == Severity.ERROR else "yellow"
        console.print(f"         [{fcolor}]↳[/{fcolor}] {escape(f.message)}")


def _scenario_lines(sr: ScenarioResult) -> Iterator[str]:
    status = "[green]PASS[/green]" if sr.passed else "[red]FAIL[/red]"
    meta = f"({sr.rules_count} rules)"
    yield f"  {status}  {escape(sr.scenario_id):<40} {meta}"
    for f in sr.findings:
        if f.severity == Severity.ERROR:
            yield f"         [red]↳[/red] {escape(f'[{f.location}]')} {escape(f.message)}"
        elif f.severity == Severity.WARNING:
            yield f"         [yellow]↳[/yellow] {escape(f'[{f.location}]')} {escape(f.message)}"
        elif f.severity == Severity.INFO:
            yield f"         [dim]↳[/dim] {escape(f'[{f.location}]')} {escape(f.message)}"


def _time_note(elapsed_ms: float | None) -> str:
    return "" if elapsed_ms is None else f", {elapsed_ms:.1f} ms"


def _backend_note(backend: str | None) -> str:
    return f", decided by {backend.upper()}" if backend else ""


def _slice_note(piece: dict | None) -> str:
    """How much of the model a check explored (research/34 §5)."""
    if piece is None:
        return ""
    if piece.get("per_action"):
        return f", {piece['slices']} action slices"
    if piece.get("per_action") is False or piece.get("fields") == ["*"]:
        return ", whole model"
    if piece.get("restorable_flags"):
        return f", slice of {piece['actions']} actions with reversible disablers omitted"
    return f", slice of {piece['actions']} actions"


def _deletion_location(row: dict) -> str:
    location = f"{row['action_id']} {row['component']}[{row['index']}]"
    return f"{location}.{row['path']}" if "path" in row else location


def _print_restorations(report: dict, label: str, component: str) -> None:
    console.print(
        f"  {label} restorations ({len(report['rows'])}, {report['pending']} pending)", markup=False
    )
    for row in report["rows"]:
        before, after = row["before"], row["after"]
        sides = [
            f"{item['expression']} (line {item['line']}"
            + (f", {component}[{item['index']}]" if "index" in item else "")
            + (f".{item['path']}" if "path" in item else "")
            + ")"
            if item
            else "absent"
            for item in (before, after)
        ]
        if after is None and (path := row.get("target_path")):
            sides[1] += f" (insert at {component}[{row['target_index']}].{path})"
        if component == "effect" and row["status"] == "unavailable":
            if before is None:
                sides[0] = "unknown"
            if after is None:
                sides[1] = "unmatched"
        source = row["source"]["id"]
        if definition := row.get("definition_key"):
            source += f", line {row['source']['line']}, {label.lower()} {definition}"
        detail = f"{row['action_id']} ({source}) {' → '.join(sides)}: {row['status']}"
        if failure := row.get("first_failure"):
            check = (
                f"{failure['kind']} {failure['id']}"
                if "kind" in failure
                else f"{failure['location']} ({failure['code']})"
            )
            detail += f" by {check}"
        if row.get("example_status") == "untested":
            detail += "; no relevant examples"
        if row.get("reason"):
            detail += f"; {row['reason']}"
        if row.get("review_resolution"):
            detail += f"; {row['review_resolution']}"
        console.print(f"    {detail}", markup=False)


def _print_restoration_comparison(review: dict) -> None:
    from analint.guard_restorations import RESTORATION_SECTIONS

    comparison = review["restoration_comparison"]
    rows = comparison["rows"]
    if not rows:
        return
    console.print(
        f"  Missed restoration comparisons ({len(rows)}, {comparison['pending']} pending)"
    )
    for row in rows:
        component = row["component"]
        rule = review[RESTORATION_SECTIONS[component]]["rows"][row["row_index"]]
        before = rule["before"]
        location = f"{row['action_id']} {component}[{before['index']}]"
        if path := before.get("path"):
            location += f".{path}"
        status = row["status"].replace("_", " ")
        if row.get("never_accepted"):
            status += ", current action never accepted"
        if reason := row.get("reason"):
            status += f" ({reason})"
        source = rule.get("definition_key", rule["source"]["id"])
        console.print(
            f"    {location} ({source}, base line {before['line']}) — {status}",
            markup=False,
        )
    console.print("    Directions refer to legal input/output pairs for one restoration at a time.")


def _print_change_review(review: dict) -> None:
    console.print(f"[bold]CHANGE REVIEW[/bold]  base {review['base'][:12]}")
    if extraction := review.get("resolved_name_extraction"):
        console.print(
            f"  Exact name extraction for {extraction['action_id']} "
            f"{extraction['component']}[{extraction['index']}]. "
            f"{extraction['before']['expression']} → {extraction['after']['expression']}. "
            f"{extraction['reason']}",
            markup=False,
        )
    elif description := review.get("resolved_description_edit"):
        console.print(
            f"  Literal description edit for {description['action_id']}. {description['reason']}",
            markup=False,
        )
    elif additions := review.get("resolved_scenario_additions"):
        console.print(
            f"  Added scenarios: {', '.join(additions['scenario_ids'])}. {additions['reason']}",
            markup=False,
        )
    elif rewrite := review.get("resolved_guard_rewrite"):
        row = review["guard_restorations"]["rows"][rewrite["restoration_row_index"]]
        console.print(
            f"  Equivalent guard rewrite for {rewrite['action_id']} pre[{rewrite['index']}]. "
            f"{row['before']['expression']} → {row['after']['expression']}. {rewrite['reason']}",
            markup=False,
        )
    elif not review["open_reasons"]:
        if any(row.get("review_resolution") for row in review["effect_restorations"]["rows"]):
            console.print("  Covered integer effect edit.")
        elif not any(row.get("review_resolution") for row in review.get("action_execution", ())):
            console.print("  No source changes detected within the comparison scope.")
    else:
        console.print("  [yellow]OPEN[/yellow]  Current checks cannot yet discharge this review.")
    inventoried = {
        row["key"]
        for section in ("changed_action_rules", "changed_checks")
        for row in review[section]
    }
    for section, reason in review["open_reasons"].items():
        rows = review[section]
        console.print(f"  {reason} ({len(rows)})", markup=False)
        for row in rows[:5]:
            if isinstance(row, str):
                detail = row
                if section in ("added", "removed", "changed") and row not in inventoried:
                    detail += " (no direct rule or check inventory row)"
            elif "classification" in row:
                identity = (
                    row.get("id")
                    or row.get("key")
                    or ((row.get("before") or row.get("after") or {}).get("owner", ""))
                )
                if field_name := row.get("field"):
                    identity += f".{field_name}"
                component = row.get("component", row.get("category", ""))
                detail = f"{identity} {component}: {row['classification']}"
                for side in ("before", "after"):
                    evidence = row.get(side) or {}
                    if expression := evidence.get("expression"):
                        detail += f"  {side}: {expression}"
                        if constructor := evidence.get("constructor"):
                            detail += f" ({constructor})"
                    if definition := row.get(f"{side}_definition"):
                        detail += f"  {side} definition: {definition['expression']}"
            elif "path" in row:
                detail = f"{row['path']}  before lines {row['before']}, after lines {row['after']}"
            else:
                detail = row["consumer"]
                if "target" in row:
                    detail += f" → {row['target']}"
            console.print("    " + detail, markup=False)
        if len(rows) > 5:
            console.print(f"    … {len(rows) - 5} more in JSON.")
    for row in review.get("action_execution", ()):
        if resolution := row.get("review_resolution"):
            console.print(f"  {row['action_id']}: {resolution}", markup=False)
    gaps = [
        row
        for row in review.get("action_execution", ())
        if not (row["accepted_scenarios"] or row["accepted_flows"] or row["property_firings"])
    ]
    if gaps:
        console.print(f"  No accepted example or observed property firing ({len(gaps)} actions)")
        for row in gaps[:5]:
            refusal = (
                "refusal-only examples; "
                if row["refused_scenarios"] or row["refused_flows"]
                else ""
            )
            evidence = (
                "exact property miss" if row["property_misses"] else "no exact property evidence"
            )
            console.print(f"    {row['action_id']}: {refusal}{evidence}", markup=False)
        if len(gaps) > 5:
            console.print(f"    … {len(gaps) - 5} more in JSON.")
    trials = review["example_trials"]
    console.print(
        f"  Example trials: {trials['status']} "
        f"({len(trials['rows'])} completed, {trials['pending']} pending)",
        markup=False,
    )
    if reason := trials.get("reason"):
        console.print(f"    {reason}", markup=False)
    console.print(
        "    Trials delete preconditions, nested And/Or operands and whole effects, "
        "and replace conditional effect branches individually."
    )
    for status, label in (
        ("missed", "Missed by relevant examples"),
        ("untested", "No relevant example"),
    ):
        rows = [row for row in trials["rows"] if row["status"] == status]
        if rows:
            console.print(f"    {label} ({len(rows)})")
            for row in rows[:5]:
                console.print(
                    f"      {_deletion_location(row)}: {row['rule']}",
                    markup=False,
                )
            if len(rows) > 5:
                console.print(f"      … {len(rows) - 5} more in JSON.")
    properties = review["property_trials"]
    counts = ", ".join(
        f"{sum(row['status'] == status for row in properties['rows'])} {status}"
        for status in ("detected", "passed", "inconclusive", "invalid")
    )
    console.print(
        f"  Property trials: {properties['status']} ({counts}, {properties['pending']} pending)",
        markup=False,
    )
    if reason := properties.get("reason"):
        console.print(f"    {reason}", markup=False)
    inventory = review["rule_deletions"]
    comparison = review["deletion_comparison"]
    console.print(f"  Rule deletion inventory: {inventory['status']}", markup=False)
    console.print(
        f"    {len(inventory['missed'])} individual deletions missed by all applicable checks"
    )
    groups = {group["action_id"]: group for group in comparison["groups"]}
    actionable = [row for row in comparison["rows"] if row["actionable"]]
    for rows, label in (
        (actionable, "Actionable deletions"),
        (inventory["unresolved"], "Unresolved deletions"),
    ):
        console.print(f"    {label} ({len(rows)})")
        for row in rows:
            detail = f"{_deletion_location(row)}: {row['rule']}"
            if source := row["source"]:
                detail += f" ({source['id']}"
                if source.get("line") is not None:
                    detail += f", line {source['line']}"
                detail += ")"
            example_note = (
                "examples passed" if row["example_status"] == "missed" else "no relevant examples"
            )
            property_note = (
                "no property obligations"
                if row["property_status"] == "no_obligations"
                else f"properties {row['property_status']}"
            )
            status = row.get("status")
            notes = [example_note, property_note]
            if status:
                status_note = status.replace("_", " ")
                if reason := row.get("reason"):
                    status_note += f": {reason}"
                notes.insert(0, status_note)
            if group := groups.get(row.get("group")):
                joint_status = group["status"]
                if joint_status == "different":
                    notes.append("joint deletion differs; needs joint coverage review")
                elif joint_status in ("pending", "unknown"):
                    joint_note = f"joint comparison {joint_status}"
                    if reason := group.get("reason"):
                        joint_note += f": {reason}"
                    notes.append(joint_note)
            elif status == "same_transition":
                notes.append("joint comparison awaiting individual results")
            console.print(f"      {detail} — {', '.join(notes)}", markup=False)
    if inventory["pending_examples"]:
        console.print(
            f"    {inventory['pending_examples']} unfinished example trials (rows unavailable)"
        )
    console.print(
        f"    Proven equal and cleared from the actionable list: "
        f"{len(comparison['rows']) - len(actionable)}"
    )
    if comparison["pending"] or comparison["pending_groups"]:
        console.print(
            f"    Unfinished comparisons: {comparison['pending']} individual, "
            f"{comparison['pending_groups']} joint"
        )
    console.print(
        "    Equality covers accepted transitions on complete legal inputs. "
        "Reachability is outside the proof. Diagnostics and partial fixtures may differ."
    )
    _print_restorations(review["guard_restorations"], "Guard", "pre")
    _print_restorations(review["effect_restorations"], "Effect", "effect")
    _print_restoration_comparison(review)
    console.print("  See change_review in -f json for all review evidence.")


def _print_summary(result: ValidationResult, strict: bool = False) -> None:
    if result.change_review is not None:
        _print_change_review(result.change_review)
        console.print()
    fallbacks: Counter[str] = Counter()
    for checked in [*result.query_results, *result.invariant_results]:
        attempts = checked.attempts or []
        fallbacks.update(
            {
                attempt.engine
                for previous, attempt in pairwise(attempts)
                if attempt.source == "auto"
                and previous.outcome != "decided"
                and previous.engine != attempt.engine
            }
        )
    if fallbacks:
        summary = ", ".join(
            f"{engine} for {count} check(s)" for engine, count in sorted(fallbacks.items())
        )
        console.print(f"  Engine fallback to {summary}")
    passed = result.passed_count
    failed = result.failed_count
    warnings = result.warning_count
    q_passed = sum(1 for q in result.query_results if q.status == "PASS")
    q_failed = sum(1 for q in result.query_results if q.status == "FAIL")
    q_open = sum(1 for q in result.query_results if q.status == "INCONCLUSIVE")
    i_passed = sum(1 for i in result.invariant_results if i.status == "PASS")
    i_failed = sum(1 for i in result.invariant_results if i.status == "FAIL")
    # "budget ran out" and "could not be checked at all" need different fixes,
    # so they are never merged into one "unchecked" count (research/34 §2.4)
    i_open = sum(1 for i in result.invariant_results if i.status == "INCONCLUSIVE")
    i_skipped = sum(1 for i in result.invariant_results if i.status == "NOT_CHECKED")
    f_passed = sum(1 for fr in result.flow_results if fr.passed)
    f_failed = sum(1 for fr in result.flow_results if not fr.passed)

    parts = []
    if passed:
        parts.append(f"[green]{passed} passed[/green]")
    if failed:
        parts.append(f"[red]{failed} failed[/red]")
    if q_passed or q_failed or q_open:
        q_parts = [f"[green]{q_passed} ok[/green]"]
        if q_failed:
            q_parts.append(f"[red]{q_failed} failed[/red]")
        if q_open:
            q_parts.append(f"[yellow]{q_open} inconclusive[/yellow]")
        parts.append(f"queries: {', '.join(q_parts)}")
    if i_passed or i_failed or i_open or i_skipped:
        i_parts = [f"[green]{i_passed} ok[/green]"]
        if i_failed:
            i_parts.append(f"[red]{i_failed} failed[/red]")
        if i_open:
            i_parts.append(f"[yellow]{i_open} inconclusive[/yellow]")
        if i_skipped:
            i_parts.append(f"[yellow]{i_skipped} not checked[/yellow]")
        parts.append(f"invariants: {', '.join(i_parts)}")
    if f_passed or f_failed:
        f_parts = [f"[green]{f_passed} ok[/green]"]
        if f_failed:
            f_parts.append(f"[red]{f_failed} failed[/red]")
        parts.append(f"flows: {', '.join(f_parts)}")
    errors = sum(f.severity == Severity.ERROR for f in result.structural_findings)
    if errors:
        parts.append(f"[red]{errors} structural error{'s' if errors != 1 else ''}[/red]")
    if warnings:
        parts.append(f"[yellow]{warnings} warning{'s' if warnings != 1 else ''}[/yellow]")
    if any(f.code == Code.FAST_UNAVAILABLE for f in result.exploration_findings):
        parts.append("[yellow]fast backend unavailable[/yellow]")
    if not parts:
        parts.append("[dim]0 scenarios[/dim]")

    verdict = result.effective_verdict(strict)
    vcolor = {"PASS": "green", "FAIL": "red", "INCONCLUSIVE": "yellow"}[verdict]
    if result.limited_passes:
        console.print(
            f"  Limited PASS: {result.limited_passes}  |  explore_pre actions: "
            f"{result.limited_actions}  |  explore_states: {result.state_limits}"
        )
        if verdict == "PASS":
            verdict = "PASS within exploration limits"
    console.print(f"Results: {', '.join(parts)}  →  [{vcolor}]{verdict}[/{vcolor}]\n")
