from __future__ import annotations

import sys
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from time import perf_counter
from types import ModuleType
from typing import TYPE_CHECKING

from analint.loader.discovery import discover_files
from analint.loader.python_loader import (
    LoadError,
    _import_standalone,
    collect_from_modules,
    load_path,
    resolve_entry,
)
from analint.models.action import Action
from analint.models.flow import Flow, step_action
from analint.models.invariant import Invariant
from analint.models.query import QUERY_TYPES, DeadActions, Reachable, query_budget
from analint.models.root import Query, Spec
from analint.models.scenario import Scenario
from analint.reporter.base import (
    Code,
    Finding,
    InvariantResult,
    QueryResult,
    QueryStatus,
    Severity,
    ValidationResult,
)
from analint.validator.action_execution import collect_firings, report_action_execution
from analint.validator.engine_routes import StockTimeout, stock_time_limit
from analint.validator.exploration_work import current_work, measure_stage, measure_work
from analint.validator.model_memo import ModelMemo
from analint.validator.run_budget import current_budget
from analint.validator.scenario_runner import run_scenario
from analint.validator.selection import Selection, SelectionError, select_checks
from analint.validator.state_checks import InvariantCoverage
from analint.validator.structural import scenario_lifecycle_findings, validate_structural

if TYPE_CHECKING:
    from analint.backends.fast.check import FastRun
    from analint.example_trials import Trial
    from analint.validator.explorer import Exploration
    from analint.validator.slicing import Slice, SliceAnalysis


def build_spec(path: Path, extra: Path | None = None) -> tuple[Spec | None, list, list[LoadError]]:
    """Load the spec model (naming, what-if merge) without running any checks.

    `extra` is a what-if patch: a standalone .py file whose objects (scenarios,
    invariants, actions, …) are added to the model without touching the spec
    files. It is imported after the spec, so it can import the spec's modules.
    """
    specs, modules, load_errors = load_path(path)
    patch = None
    if extra is not None:
        try:
            with _spec_alias(path, modules):
                # A what-if file is an editable hypothesis, not part of the
                # stable spec import closure. Re-execute it on every validation
                # so repeated MCP checks observe edits at the same path.
                patch = _import_standalone(Path(extra).resolve(), use_cache=False)
            modules = [*modules, patch]
        except Exception as exc:
            load_errors = [*load_errors, LoadError(Path(extra), exc)]

    if not specs:
        return None, modules, load_errors
    if len(specs) == 1:
        return _complete_model(specs[0], modules, patch), modules, load_errors
    try:
        entry = resolve_entry(path)
    except LoadError as exc:
        return None, modules, [*load_errors, exc]
    error = LoadError(
        entry,
        ValueError(
            "multiple Spec objects found in the import graph; declare one root Spec "
            "and compose reusable fragments through Contract + Spec(imports=[...])"
        ),
    )
    return None, modules, [*load_errors, error]


@contextmanager
def _spec_alias(path: Path, modules: list[ModuleType]) -> Generator[None]:
    """Temporarily expose the loaded entry module to a what-if patch.

    A what-if patch is a standalone file imported *after* the spec, so it can
    import the spec's objects. A packaged spec is importable under its real
    package name, but a single-file spec is loaded under a private synthetic name
    a patch cannot know (this is why ``--what-if`` used to fail on single-file
    examples). Expose the entry module under the fixed alias ``analint_spec`` so a
    patch can always do ``from analint_spec import X`` regardless of layout.

    The alias exists only while the patch executes. Leaving it in ``sys.modules``
    would leak one validated spec into later validations in the same MCP process.
    """
    try:
        entry = resolve_entry(path)
    except LoadError:
        yield
        return
    entry_module = next(
        (
            module
            for module in modules
            if (file_name := getattr(module, "__file__", None))
            and Path(file_name).resolve() == entry
        ),
        None,
    )
    if entry_module is None:
        yield
        return

    had_previous = "analint_spec" in sys.modules
    previous = sys.modules.get("analint_spec")
    sys.modules["analint_spec"] = entry_module
    try:
        yield
    finally:
        if not had_previous:
            sys.modules.pop("analint_spec", None)
        elif previous is not None:
            sys.modules["analint_spec"] = previous


@dataclass
class PreparedModel:
    """The loaded, structurally-checked model — shared so that validation and
    exploration always work from an identical prepared Spec."""

    spec: Spec | None
    modules: list
    load_errors: list
    structural_findings: list[Finding]
    memo: ModelMemo = field(default_factory=ModelMemo, repr=False, compare=False)
    never_fired_scope: dict | None = None
    never_fired_scope_note: str | None = None
    change_review: dict | None = None
    review_sources: dict[str, dict] = field(default_factory=dict)
    restoration_trials: dict[str, dict[int, Trial]] = field(default_factory=dict)
    source_rewrite: dict | None = None

    @property
    def has_structural_errors(self) -> bool:
        return any(f.severity.value == "ERROR" for f in self.structural_findings)


def prepare_model(path: Path, *, what_if: Path | None = None) -> PreparedModel:
    """Load the spec (+ optional what-if), warn about unloaded files and run
    structural validation — the single model-preparation path for `validate` and
    the exploration service."""
    spec, modules, load_errors = build_spec(path, extra=what_if)
    prepared = PreparedModel(spec, modules, load_errors, [])
    if spec is not None:
        prepared.structural_findings.extend(_unloaded_file_warnings(path, modules))
        prepared.structural_findings.extend(_orphan_warnings(spec, modules))
        with prepared.memo.activate():
            prepared.structural_findings.extend(validate_structural(spec))
    return prepared


def validate(
    path: Path,
    scenario_ids: list[str] | None = None,
    tags: list[str] | None = None,
    extra: Path | None = None,
    max_states: int | None = None,
    sliced: bool = True,
    tlc: bool = False,
    tlc_timeout: float | None = None,
    cache: bool = False,
    checks: list[str] | None = None,
    explain_slice: bool = False,
    explain_work: bool = False,
    fast: bool | None = None,
    profile: Path | None = None,
    engines: list[str] | None = None,
    locked: bool = False,
    write_lock: bool = False,
    explain_recovery: bool = False,
    explain_invariants: bool = False,
    prove: bool = False,
    base: str | None = None,
    *,
    full: bool = False,
) -> ValidationResult:
    """``checks`` selects scenario/flow/query/invariant ids (or KIND:ID).
    An empty list or unknown/ambiguous ids raise SelectionError.
    ``scenario_ids`` alone runs selected scenarios after structural validation.
    With ``checks``, it adds those scenarios to the explicit selection.
    ``base`` scopes never_fired diagnostics to affected actions without changing selection.
    ``full`` requires a base and an unfiltered check, keeping source changes open for review.
    The explain_invariants option reports checks attempted in the executed examples.
    Explicit property selections limit sliced action coverage to their dependencies.

    ``max_states`` overrides every exploration budget for this run — the
    spec's canonical one and each query's — without mutating the model.

    ``sliced`` checks each invariant/query on its cone of influence instead of
    the whole model (research/34 §5); ``False`` keeps the monolithic path for
    differential testing (``check --no-slice``).

    ``tlc`` hands every check analint left INCONCLUSIVE to TLC, on the same
    slice (``validator/tlc_fallback.py``, research/36 R6).

    ``cache`` memoises explorations on disk (``validator/exploration_cache.py``):
    the result is the one a fresh run gives.

    ``fast`` routes each invariant and query through BDD and stock. Use
    ``profile`` to replace the adjacent analint.toml and ``engines`` to supply
    invocation-specific SELECTOR=ENGINE overrides. A neighboring lock enables
    the portfolio by default. Only ``write_lock=True`` permits learning on disk."""
    if full:
        if base is None:
            raise SelectionError("--full requires --base")
        if checks is not None or scenario_ids is not None or tags is not None or extra is not None:
            raise SelectionError(
                "--full is incompatible with --only/--check, --scenario, --tag and --what-if"
            )
    prepared = prepare_model(path, what_if=extra)
    if full and (timer := current_budget.get()) is not None:
        # Source comparison can be expensive. Preserve the completed structural
        # check and known obligations even if the review inventory is unfinished.
        timer.result.structural_findings = prepared.structural_findings
        timer.result.load_errors = [str(error) for error in prepared.load_errors]
        if prepared.spec is not None:
            timer.result.spec_id = prepared.spec.id
            timer.result.spec_name = prepared.spec.name
            if not prepared.load_errors and not prepared.has_structural_errors:
                timer.selection = select_checks(prepared.spec, None, None, None)
        timer.focus("change review preparation")
    entry = resolve_entry(path) if prepared.spec is not None else None
    if (
        base is not None
        and prepared.spec is not None
        and not prepared.load_errors
        and (full or not prepared.has_structural_errors)
    ):
        from analint.source_refs import affected_actions, review_changes

        try:
            if full:
                from analint.example_trials import prepare_example_trials

                (
                    commit,
                    concrete,
                    edited,
                    prepared.change_review,
                    prepared.restoration_trials,
                    prepared.source_rewrite,
                ) = review_changes(base, path, prepared.spec, prepared.modules)
                ids = sorted(concrete)
                prepared.review_sources = {
                    action_id: row["chain"][-1] for action_id, row in concrete.items()
                }
                prepared.change_review["example_trials"] = prepare_example_trials(
                    prepared.spec, ids
                )
                prepared.change_review["property_trials"] = {
                    "status": "not_run",
                    "total": 0,
                    "pending": 0,
                }
                prepared.change_review["rule_deletions"] = {"status": "incomplete", "rows": []}
            else:
                commit, ids, edited = affected_actions(base, path, prepared.spec, prepared.modules)
        except (LoadError, OSError, ValueError, SyntaxError, RecursionError) as exc:
            raise SelectionError(f"--base: {exc}") from exc
        prepared.never_fired_scope = {"base": commit, "actions": ids}
        if edited and not ids:
            prepared.never_fired_scope_note = (
                "The source comparison could not link edits to registered actions."
            )
    return _validate_prepared(
        prepared,
        prove=prove,
        scenario_ids=scenario_ids,
        tags=tags,
        checks=checks,
        max_states=max_states,
        sliced=sliced,
        tlc=tlc,
        tlc_timeout=tlc_timeout,
        cache=cache,
        explain_slice=explain_slice,
        explain_work=explain_work,
        explain_invariants=explain_invariants,
        fast=fast,
        profile=profile,
        lock_entry=entry,
        locked=locked,
        write_lock=write_lock and extra is None,
        what_if=extra is not None,
        explain_recovery=explain_recovery,
        engines=engines,
    )


def validate_spec(
    spec: Spec,
    *,
    checks: list[str] | None = None,
    scenario_ids: list[str] | None = None,
    tags: list[str] | None = None,
    max_states: int | None = None,
    sliced: bool = True,
    tlc: bool = False,
    tlc_timeout: float | None = None,
    cache: bool = False,
    explain_slice: bool = False,
    explain_work: bool = False,
    fast: bool | None = None,
    profile: Path | None = None,
    engines: list[str] | None = None,
    lock_entry: Path | None = None,
    locked: bool = False,
    write_lock: bool = False,
    explain_invariants: bool = False,
    prove: bool = False,
) -> ValidationResult:
    """Verify a reusable Spec with invocation-only selection/settings.

    Explicit ids are required, as for other in-memory APIs. Structural checks
    run each time; no Spec is reconstructed and no declarations are mutated.
    Supply ``lock_entry`` to use an adjacent lock and ``write_lock=True`` to persist routes.
    """
    prepared = PreparedModel(spec, [], [], [])
    with prepared.memo.activate():
        prepared.structural_findings.extend(validate_structural(spec))
    return _validate_prepared(
        prepared,
        prove=prove,
        scenario_ids=scenario_ids,
        tags=tags,
        checks=checks,
        max_states=max_states,
        sliced=sliced,
        tlc=tlc,
        tlc_timeout=tlc_timeout,
        cache=cache,
        explain_slice=explain_slice,
        explain_work=explain_work,
        explain_invariants=explain_invariants,
        fast=fast,
        profile=profile,
        engines=engines,
        lock_entry=lock_entry,
        locked=locked,
        write_lock=write_lock,
    )


def _validate_prepared(
    prepared: PreparedModel,
    *,
    checks: list[str] | None = None,
    scenario_ids: list[str] | None = None,
    tags: list[str] | None = None,
    max_states: int | None = None,
    sliced: bool = True,
    tlc: bool = False,
    tlc_timeout: float | None = None,
    cache: bool = False,
    explain_slice: bool = False,
    explain_work: bool = False,
    fast: bool | None = None,
    profile: Path | None = None,
    engines: list[str] | None = None,
    lock_entry: Path | None = None,
    locked: bool = False,
    write_lock: bool = False,
    what_if: bool = False,
    explain_invariants: bool = False,
    explain_recovery: bool = False,
    decided: dict[str, Exploration] | None = None,
    prove: bool = False,
) -> ValidationResult:
    from analint.validator.exploration_cache import use_store

    if max_states is not None and (type(max_states) is not int or max_states < 1):
        raise SelectionError("max_states must be a positive integer")
    if tlc_timeout is not None and tlc_timeout <= 0:
        raise SelectionError("tlc_timeout must be positive")
    stock_only = not sliced or tlc or cache or explain_slice or explain_recovery
    if ((fast or locked) and stock_only) or (locked and tlc_timeout is not None):
        raise SelectionError(
            "--fast and --locked are incompatible with --no-slice, --tlc, "
            "--tlc-timeout, --cache, --explain-slice and --explain-recovery"
        )
    if locked and (
        fast is False or profile is not None or engines or max_states is not None or what_if
    ):
        raise SelectionError("--locked is incompatible with --no-fast and invocation overrides")
    fast_run = None
    route_lock = None
    spec = prepared.spec
    if spec is None:
        result = ValidationResult(
            spec_id="__empty__",
            spec_name="(no spec found)",
            load_errors=[str(e) for e in prepared.load_errors],
        )
    else:
        result = ValidationResult(
            spec_id=spec.id,
            spec_name=spec.name,
            never_fired_scope=prepared.never_fired_scope,
            never_fired_scope_note=prepared.never_fired_scope_note,
            change_review=prepared.change_review,
            limited_actions=sum(bool(action.explore_pre) for action in spec.actions),
            state_limits=len(spec.explore_states),
            load_errors=[str(e) for e in prepared.load_errors],
        )

        result.structural_findings.extend(prepared.structural_findings)

    if prepared.change_review is not None and (timer := current_budget.get()) is not None:
        timer.result = result
        timer.poll()
    selection = (
        select_checks(spec, checks, scenario_ids, tags)
        if spec is not None and not prepared.load_errors and not prepared.has_structural_errors
        else None
    )
    can_route = selection is not None and not selection.scenario_only
    implicit_fast = fast is None and tlc_timeout is None
    if (fast or locked or implicit_fast) and not stock_only and can_route:
        from analint.validator.engine_lock import FILENAME, EngineLock

        has_lock = lock_entry is not None and lock_entry.with_name(FILENAME).exists()
        if locked and lock_entry is None:
            raise SelectionError("--locked requires a spec entry point")
        can_write = (
            write_lock and not locked and profile is None and not engines and max_states is None
        )
        if lock_entry is not None and (locked or has_lock or (fast and can_write)):
            route_lock = EngineLock(
                lock_entry,
                locked=locked,
                write=can_write,
                selected=checks is not None or scenario_ids is not None or tags is not None,
            )
        fast = fast or locked or has_lock
    portfolio = bool(fast and can_route and spec is not None)
    with (
        prepared.memo.activate(),
        measure_work(explain_work, portfolio=portfolio) as work,
        use_store(None) if cache else nullcontext(),
        collect_firings(prepared.never_fired_scope if prepared.change_review is not None else None),
    ):
        if (timer := current_budget.get()) is not None and work is not None:
            timer.progress = lambda: work.report(timer.result, spec, max_states, tlc)
        if fast and can_route and spec is not None:
            from analint.backends.fast.check import FastRun
            from analint.validator.engine_routes import resolve_routes

            default_profile = (
                lock_entry.with_name("analint.toml") if lock_entry is not None else None
            )
            routes = resolve_routes(spec, profile, default_profile, engines)
            fast_run = FastRun(spec.id, selected=checks is not None, routes=routes, lock=route_lock)
        result = _run_checks(
            prepared,
            result,
            selection,
            checks is not None,
            max_states,
            sliced,
            tlc,
            tlc_timeout,
            cache,
            decided,
            explain_slice,
            fast_run,
            explain_invariants,
        )
        result.filter_firing_notes()
        report_action_execution(result, selection)
        if selection is not None and lock_entry is not None and not result.load_errors:
            from analint.validator.example_constants import example_findings

            result.structural_findings.extend(
                example_findings(
                    prepared.modules, lock_entry.parent, [*selection.scenarios, *selection.flows]
                )
            )
        if prove and spec is not None and selection is not None:
            from analint.validator.induction import prove_safety

            with measure_stage("induction", "z3", "safety induction"):
                result.induction = prove_safety(spec, selection)
            if route_lock is not None:
                route_lock.compare_proofs(result.induction)
        if work is not None:
            result.exploration_work = work.report(result, prepared.spec, max_states, tlc)
        if route_lock is not None:
            if timer is not None:
                timer.poll()
            route_lock.save()
        if prepared.change_review is not None and spec is not None:
            from analint.example_trials import replay_example_trials
            from analint.property_trials import record_property_baseline

            record_property_baseline(spec, result)
            replay_example_trials(
                spec, result, prepared.review_sources, valid=selection is not None
            )
    # Leave baseline memo, work, firing collection and the exploration store
    # before preparing any synthetic model.
    if prepared.change_review is not None and spec is not None:
        from analint.deletion_comparison import compare_deletions
        from analint.guard_restorations import (
            replay_restoration_examples,
            replay_restoration_properties,
        )
        from analint.property_trials import finish_deletion_trials, replay_property_trials
        from analint.restoration_comparison import compare_restorations, resolve_source_rewrite

        replay_property_trials(spec, result, max_states=max_states, sliced=sliced, fast=portfolio)
        finish_deletion_trials(prepared.change_review)
        for part, trials in prepared.restoration_trials.items():
            replay_restoration_examples(spec, result, part, trials, valid=selection is not None)
            replay_restoration_properties(
                spec, result, part, trials, max_states=max_states, sliced=sliced, fast=portfolio
            )
        compare_deletions(spec, prepared.change_review)
        compare_restorations(spec, prepared.change_review, prepared.restoration_trials)
        if prepared.source_rewrite is not None and (
            resolved := resolve_source_rewrite(prepared.change_review, prepared.source_rewrite)
        ):
            # Keep the open review on the partial result if the outer deadline expires.
            return replace(result, change_review=resolved)
    return result


def _run_checks(
    prepared: PreparedModel,
    result: ValidationResult,
    selection: Selection | None,
    explicit_checks: bool,
    max_states: int | None,
    sliced: bool,
    tlc: bool,
    tlc_timeout: float | None,
    cache: bool,
    decided: dict[str, Exploration] | None,
    explain_slice: bool,
    fast_run: FastRun | None,
    explain_invariants: bool,
) -> ValidationResult:
    spec = prepared.spec
    if spec is None:
        return result

    if selection is None:
        return result

    timer = current_budget.get()
    if timer is not None:
        timer.result, timer.selection = result, selection
        timer.stage = "examples"
    result.selection = selection.scope
    if result.selection is not None:
        result.selection["options"] = {
            "max_states": max_states,
            "sliced": sliced,
            "tlc": tlc,
            "tlc_timeout": tlc_timeout,
            "cache": cache,
        }
        if fast_run is not None:
            result.selection["options"]["fast"] = True
        result.selection["budgets"] = {
            "canonical": max_states or spec.max_states,
            "queries": {
                q.id: query_budget(q, spec.max_states, max_states) for q in selection.queries
            },
        }
    coverage = InvariantCoverage(spec) if explain_invariants else None
    for scenario in selection.scenarios:
        if timer is not None:
            timer.focus(f"scenario:{scenario.id}")
        result.scenario_results.append(run_scenario(scenario, spec, coverage=coverage))

    if selection.flows:
        from analint.validator.flow_runner import run_flow

        for flow in selection.flows:
            if timer is not None:
                timer.focus(f"flow:{flow.id}")
            result.flow_results.append(run_flow(flow, spec, coverage=coverage))

    if coverage is not None:
        result.invariant_coverage = coverage.report()
    if selection.scenario_only:
        return result

    work = current_work.get()
    rule_actions = tuple(action for action in spec.actions if action.ensures)
    if timer is not None:
        timer.stage = "planning"
        timer.focus("canonical roots")
        timer.pending_rules = [f"action:{action.id}" for action in rule_actions]

    # Findings from different explorations of the same state space overlap, so
    # deduplicate across them — but by their full identity, not message alone:
    # two actions excluded for the same reason carry the same message at
    # different locations and must both survive.
    seen_findings: set[tuple[str, str, str]] = set()

    def _merge_exploration_findings(exploration: Exploration) -> None:
        for finding in exploration.findings:
            key = (finding.severity.value, finding.location, finding.message)
            if key not in seen_findings:
                seen_findings.add(key)
                result.exploration_findings.append(finding)

    # The canonical initial is part of the model: build it once (reused below)
    # and validate that it builds even when nothing consumes it.
    from analint.validator.explorer import (
        ExplorationStorage,
        build_canonical_initials,
        cover_actions,
        query_has_limits,
        resolve_query_initials,
        run_query,
        verify_invariants,
    )

    canonical_initials: list | None = None
    canonical_error: str | None = None
    if (
        spec.initial is not None
        or spec.explore_states
        or (spec.scenarios and spec.lifecycles)
        or selection.invariants
        or rule_actions
        or any(isinstance(query, DeadActions) and query.given_any for query in selection.queries)
    ):
        canonical_initials, canonical_error = build_canonical_initials(spec)
    if (spec.initial is not None or spec.explore_states) and canonical_initials is None:
        result.exploration_findings.append(
            Finding(
                Severity.ERROR,
                f"spec:{spec.id}",
                f"canonical initial cannot be built: {canonical_error}",
                Code.CANONICAL_INITIAL_ERROR,
            )
        )

    if canonical_initials is not None and spec.scenarios and spec.lifecycles:
        result.structural_findings.extend(scenario_lifecycle_findings(spec, canonical_initials))

    # Shared by the canonical invariant check and the queries: a default-source
    # query with the same roots and budget reuses the canonical exploration.
    analysis = None
    if sliced and (selection.invariants or selection.queries):
        from analint.validator.slicing import SliceAnalysis

        analysis = SliceAnalysis(spec, explain_slice=explain_slice)
        analysis.retain_derived_graphs = decided is not None
    verification_scope = None
    if explicit_checks:
        from analint.validator.verification_scope import VerificationScope

        verification_scope = VerificationScope(
            spec, selection, canonical_initials, sliced=sliced, planner=analysis
        )
    explorations = ExplorationStorage(analysis)
    canonical_group = explorations.register(canonical_initials, max_states or spec.max_states)
    query_runs = []
    own_roots = {}
    supplementary_groups = {}
    canonical_key = (
        frozenset(canonical_group[0])
        if canonical_group is not None and selection.invariants
        else None
    )
    selected_queries = {id(query) for query in selection.queries}
    for query in spec.queries if selection.invariants else selection.queries:
        started = perf_counter()
        own = bool(query.given or query.given_any or query.initial is not None)
        selected = id(query) in selected_queries
        if not selected and not own:
            continue
        initial_state = (
            (canonical_initials, canonical_error)
            if not own and canonical_initials is not None
            else resolve_query_initials(
                query, spec, intern=False, canonical=(canonical_initials, canonical_error)
            )
        )
        initials, _ = initial_state
        supplementary = (
            initials[: len(query.given_any)]
            if initials is not None and isinstance(query, DeadActions) and query.given_any
            else None
        )
        budget = query_budget(query, spec.max_states, max_states)
        group = explorations.plan_query(query, initials, budget) if selected else None
        if selected:
            if verification_scope is not None:
                verification_scope.plan_query(query, initials)
            if fast_run is not None and supplementary is not None:
                # A mixed BDD/stock run can retain graphs for the extra roots alone.
                supplementary_groups[id(query)] = explorations.register(supplementary, budget)
                # DeadActions can check each part of the combined roots separately.
                # Both passes belong to the query's actions and selected checks.
                if verification_scope is not None:
                    verification_scope.register(canonical_initials, [f"query:{query.id}"])
                    verification_scope.register(supplementary, [f"query:{query.id}"])
            query_runs.append((query, initial_state, group, (perf_counter() - started) * 1000))
        if own and initials is not None and spec.invariants:
            # The canonical invariant pass already checks the canonical roots.
            if supplementary is not None:
                initials = supplementary
            root_key = frozenset(explorations.group(initials, budget)[0])
            if root_key != canonical_key:
                previous = own_roots.get(root_key)
                if previous is None or budget > previous[2]:
                    own_roots[root_key] = (query, initials, budget)

    if verification_scope is not None:
        verification_scope.describe_dependencies()
    invariant_locations = {f"invariant:{inv.id}" for inv in selection.invariants}
    invariant_codes = (Code.INVARIANT_VIOLATED, Code.INVARIANT_EVALUATION_ERROR)
    incidental = []

    def check_invariant_roots(
        initials: list[dict] | None,
        budget: int,
        targets: list[Invariant],
        graphs: dict[str, Exploration] | None,
        *,
        canonical: bool = False,
    ) -> list[InvariantResult]:
        if timer is not None:
            timer.stage = "canonical_invariants" if canonical else "supplementary_invariants"
        checked, _ = verify_invariants(
            spec,
            initials,
            build_error=canonical_error if canonical else None,
            invariants=targets,
            max_states=budget,
            cache=explorations,
            analysis=analysis,
            explorations=graphs,
            all_actions=canonical and verification_scope is None,
            fast_run=fast_run,
            own_roots=not canonical,
            lock_targets=invariant_locations if verification_scope is not None else None,
        )
        if tlc and initials is not None:
            from analint.validator.tlc_fallback import decide_invariants_with_tlc

            decide_invariants_with_tlc(
                spec,
                result,
                checked,
                analysis,
                initials,
                timeout=tlc_timeout,
                selected=verification_scope is not None,
            )
        return checked

    if selection.invariants:
        from analint.validator.explorer import _retain_exact_statistics

        if work is not None:
            work.phase = "canonical_invariants_and_coverage"
            work.root_source = "canonical"
        native_graphs = decided if decided is not None or work is None else {}
        result.invariant_results = check_invariant_roots(
            canonical_initials,
            max_states or spec.max_states,
            selection.invariants,
            native_graphs,
            canonical=True,
        )
        if work is not None and native_graphs is not None:
            for checked in result.invariant_results:
                work.link(
                    f"invariant:{checked.invariant_id}", native_graphs.get(checked.invariant_id)
                )
        del native_graphs
        if verification_scope is not None:
            verification_scope.register(
                canonical_initials,
                [f"invariant:{inv.id}" for inv in selection.invariants],
            )

            if analysis is not None and canonical_initials is not None:
                cover = (
                    fast_run.cover
                    if fast_run is not None
                    and any(
                        fast_run.route(inv).preference.engine != "stock"
                        for inv in selection.invariants
                    )
                    else cover_actions
                )
                cover(
                    analysis,
                    canonical_initials,
                    max_states or spec.max_states,
                    explorations,
                    actions=verification_scope.actions_for(
                        f"invariant:{inv.id}" for inv in selection.invariants
                    ),
                )
                for inv, checked in zip(
                    selection.invariants, result.invariant_results, strict=True
                ):
                    if checked.model is not None and checked.model["relation"] == "over-approx":
                        _retain_exact_statistics(
                            checked,
                            analysis,
                            analysis.invariant_slice(inv, canonical_initials),
                            canonical_initials,
                            max_states or spec.max_states,
                        )

    # Keep an already planned query graph alive until the invariant pass over
    # these roots. For multiple query budgets, use the largest search allowance.
    pending_roots = {
        explorations.register(initials, budget): (query, initials, budget)
        for query, initials, budget in own_roots.values()
    }
    last_query = {
        group: i for i, (_, _, group, _) in enumerate(query_runs) if group in pending_roots
    }

    def check_own_roots(query: Query, initials: list[dict], budget: int) -> None:
        from analint.validator.derived_proof import root_source

        targets = spec.invariants if verification_scope is not None else selection.invariants
        graphs = {} if decided is not None or work is not None else None
        if work is not None:
            work.query_phase(query)
        if verification_scope is not None and invariant_locations:
            verification_scope.register(initials, sorted(invariant_locations))
        if timer is not None:
            timer.root_source = f"query:{query.id}"
        checked = check_invariant_roots(initials, budget, targets, graphs)
        by_id = {item.invariant_id: item for item in checked}
        source = f"query:{query.id} ({root_source(query)})"
        for item in checked:
            item.root_query_id = query.id
            if missing := item.never_fired.pop("canonical", None):
                item.never_fired[f"query:{query.id}"] = missing
            if observed := item.exact_firings.pop("canonical", None):
                item.exact_firings[f"query:{query.id}"] = observed
            item.findings = [replace(f, message=f"{source}: {f.message}") for f in item.findings]
            if f"invariant:{item.invariant_id}" not in invariant_locations:
                incidental.extend(f for f in item.findings if f.code in invariant_codes)
        for i, previous in enumerate(result.invariant_results):
            item = by_id[previous.invariant_id]
            combined = _combine_invariant_roots(previous, item)
            result.invariant_results[i] = combined
            if combined is not item or graphs is None:
                continue
            graph = graphs.get(item.invariant_id)
            if decided is not None:
                if graph is None:
                    decided.pop(item.invariant_id, None)
                else:
                    decided[item.invariant_id] = graph
            if work is not None:
                work.link(f"invariant:{item.invariant_id}", graph)

    explorations.finish(canonical_group, decided)

    if timer is not None:
        timer.invariants_pending = bool(pending_roots)
    if query_runs:
        for i, (query, initial_state, group, setup_ms) in enumerate(query_runs):
            if timer is not None:
                timer.stage = "query"
                timer.focus(f"query:{query.id}")
            if verification_scope is not None:
                initials, _ = initial_state
                verification_scope.register(
                    initials,
                    [f"query:{query.id}"],
                )
            if work is not None:
                work.query_phase(query)
            native_graphs = decided if decided is not None or work is None else {}
            actions = (
                verification_scope.actions_for([f"query:{query.id}"])
                if verification_scope is not None
                else None
            )
            query_result = None
            route = None
            assessed = {}
            fired: dict[str, int] = {}
            budget = query_budget(query, spec.max_states, max_states)
            initials = initial_state[0]
            if fast_run is not None and analysis is not None and initials is not None:
                from analint.backends.fast import smt_bmc
                from analint.backends.fast.check import run_query_fast

                started = perf_counter()
                piece = analysis.query_slice(query, initials, reasons=analysis.explain(query))
                route = fast_run.obligation(query, analysis, piece, initials, budget)
                if timer is not None:
                    timer.focus(f"query:{query.id}", route)
                eligible = isinstance(query, (Reachable, DeadActions))
                try_smt = partial(
                    smt_bmc.attempt,
                    route,
                    query,
                    analysis,
                    initials,
                    piece=piece,
                    coverage=assessed,
                    fired=fired,
                )
                smt_first = route.engine == "smt-bmc" or (
                    eligible
                    and route.engine == "auto"
                    and not (isinstance(query, DeadActions) and query.given_any)
                    and fast_run.prefers_smt(analysis, piece)
                )
                if smt_first:
                    query_result = try_smt()
                if query_result is None:
                    query_result = fast_run.decide(
                        route,
                        partial(
                            run_query_fast,
                            fast_run,
                            query,
                            analysis,
                            piece,
                            initials,
                            budget,
                            explorations,
                            **(
                                {
                                    "assessed": assessed,
                                    "fired": fired,
                                    "canonical_initials": canonical_initials,
                                }
                                if isinstance(query, DeadActions)
                                else {}
                            ),
                        ),
                        location=f"query:{query.id}",
                    )
                if (
                    eligible
                    and not smt_first
                    and not route.strict
                    and route.engine != "stock"
                    and (query_result is None or query_result.backend is None)
                ):
                    query_result = try_smt() or query_result
                if (
                    route.strict
                    and route.attempts
                    and (query_result is None or query_result.backend is None)
                ):
                    if query_result is None:
                        query_result = QueryResult(query.id, type(query).__name__)
                    route.stop(query_result, f"query:{query.id}")
                elif query_result is not None and query_result.backend is None:
                    query_result = None
                if query_result is not None:
                    canonical = not (query.given or query.given_any or query.initial is not None)
                    if not isinstance(query, DeadActions):
                        fast_run.cover(
                            analysis,
                            initials,
                            budget,
                            explorations,
                            canonical=canonical,
                            actions=actions,
                            limit_projection_work=not canonical and actions is None,
                        )
                    elif query_result.backend == "smt-bmc":
                        fast_run.cover(
                            analysis,
                            initials,
                            budget,
                            explorations,
                            canonical=canonical,
                            actions=actions,
                        )
                    elif query_result.backend is None:
                        cover_actions(analysis, initials, budget, explorations, actions=actions)
                    query_result.exploration_limited = query_has_limits(
                        query, spec, analysis, initials
                    )
                setup_ms += (perf_counter() - started) * 1000
            if query_result is None:
                if route is not None and fast_run is not None:
                    fast_run.notice_stock(route, f"query:{query.id}")
                stock_started = perf_counter()
                try:
                    with (
                        measure_stage("property_decision", "stock", f"query:{query.id}"),
                        stock_time_limit(route),
                    ):
                        if (
                            isinstance(query, DeadActions)
                            and fast_run is not None
                            and route is not None
                            and (route.bdd_ran or fired)
                            and analysis is not None
                            and initials is not None
                        ):
                            query_result = fast_run.dead_actions(
                                query,
                                analysis,
                                initials,
                                budget,
                                explorations,
                                fired=fired,
                                canonical_initials=canonical_initials,
                            )
                            query_result.exploration_limited = query_has_limits(
                                query, spec, analysis
                            )
                            query_result.elapsed_ms = (perf_counter() - stock_started) * 1000
                        else:
                            query_result = run_query(
                                query,
                                spec,
                                explorations,
                                max_states=max_states,
                                analysis=analysis,
                                explorations=native_graphs,
                                initial_state=initial_state,
                                coverage_actions=actions,
                                fallback=fast_run if route is not None and route.bdd_ran else None,
                            )
                except StockTimeout:
                    assert route is not None and analysis is not None and initials is not None
                    elapsed_ms = (perf_counter() - stock_started) * 1000
                    query_result = route.stock_timed_out(
                        QueryResult(
                            query.id,
                            type(query).__name__,
                            elapsed_ms=elapsed_ms,
                            exploration_limited=query_has_limits(query, spec, analysis, initials),
                        ),
                        f"query:{query.id}",
                        stock_ms=elapsed_ms,
                        budget=budget,
                    )
                    cover_actions(analysis, initials, budget, explorations, actions=actions)
                else:
                    if route is not None:
                        route.finish(
                            query_result, stock_ms=query_result.elapsed_ms or 0.0, budget=budget
                        )
                    elif fast_run is not None:
                        query_result.attempts = []
            # A mixed DeadActions result can rely on BDD firings alongside stock coverage.
            if route is not None and fast_run is not None:
                mixed_firings = bool(fired) and (
                    query_result.backend != "smt-bmc"
                    or any(exp.fired - fired.keys() for exp in assessed.values())
                )
                fast_run.record_route(
                    route,
                    mixed=isinstance(query, DeadActions)
                    and ((route.bdd_ran and query_result.backend == "stock") or mixed_firings),
                )
            if work is not None and native_graphs is not None:
                work.link(f"query:{query.id}", native_graphs.get(query.id))
            del native_graphs
            query_result.elapsed_ms = (query_result.elapsed_ms or 0.0) + setup_ms
            if query.given or query.given_any or query.initial is not None:
                if missing := query_result.never_fired.pop("canonical", None):
                    query_result.never_fired[f"query:{query.id}"] = missing
                if observed := query_result.exact_firings.pop("canonical", None):
                    query_result.exact_firings[f"query:{query.id}"] = observed
            result.query_results.append(query_result)
            if group in pending_roots and last_query[group] == i:
                check_own_roots(*pending_roots.pop(group))
                if timer is not None:
                    timer.invariants_pending = bool(pending_roots)
                explorations.finish(group, decided)
            explorations.finish(group, decided)
            explorations.finish(supplementary_groups.get(id(query)), decided)

    for group, plan in pending_roots.items():
        check_own_roots(*plan)
        explorations.finish(group, decided)

    if timer is not None:
        timer.invariants_pending = False
        timer.stage = "finalize"
        timer.focus("model coverage")

    if explain_slice:
        for prop, checked in [
            *zip(selection.invariants, result.invariant_results, strict=True),
            *zip(selection.queries, result.query_results, strict=True),
        ]:
            if checked.slice_dependencies is not None:
                continue  # selected safety proof from the isolated analysis
            reasons = (
                analysis.reasons.get(id(prop))
                if analysis and analysis.reasons is not None
                else None
            )
            if reasons is not None:
                checked.slice_dependencies = reasons.report()
            else:
                mode = "slicing_disabled" if not sliced else "no_property_closure"
                checked.slice_dependencies = {
                    "scope": "property_closure",
                    "mode": mode,
                    "inclusions": [],
                }

    if tlc:
        from analint.validator.tlc_fallback import decide_with_tlc

        decide_with_tlc(
            spec,
            result,
            analysis,
            {query.id: state[0] for query, state, _, _ in query_runs},
            timeout=tlc_timeout,
            defect_actions=(
                {
                    name: {a.id for a in piece.actions}
                    for name, piece in verification_scope.pieces.items()
                }
                if verification_scope is not None
                else None
            ),
        )

    if rule_actions:
        from analint.validator.slicing import SliceAnalysis

        rule_analysis = analysis if analysis is not None else SliceAnalysis(spec)
        # Each (action, root set) gets the largest applicable budget. Scope the
        # action under test, then close its slice over all needed dependencies.
        all_rules = {id(action) for action in rule_actions}
        canonical_actions = all_rules
        if verification_scope is not None:
            canonical_actions = {
                id(a) for a in verification_scope.actions_for(verification_scope.pieces)
            }
            canonical_actions.update(id(scenario.action) for scenario in selection.scenarios)
            canonical_actions.update(
                id(action)
                for flow in selection.flows
                for entry in flow.steps
                if (action := step_action(entry)) is not None
            )
        root_runs = [
            (
                "canonical roots",
                canonical_initials,
                max_states or spec.max_states,
                canonical_actions,
            )
        ]
        for query, (initials, _), _, _ in query_runs:
            actions = (
                {id(a) for a in verification_scope.actions_for([f"query:{query.id}"])}
                if verification_scope is not None
                else all_rules
            )
            root_runs.append(
                (
                    f"query:{query.id}",
                    initials,
                    query_budget(query, spec.max_states, max_states),
                    actions,
                )
            )
        invariant_actions = (
            {
                id(a)
                for a in verification_scope.actions_for(
                    f"invariant:{inv.id}" for inv in selection.invariants
                )
            }
            if verification_scope is not None
            else all_rules
        )
        for query, initials, budget in own_roots.values():
            root_runs.append((f"query:{query.id}", initials, budget, invariant_actions))

        if timer is not None:
            timer.stage = "change_rules"
        result.exploration_findings.extend(
            _check_change_rules(
                rule_actions, rule_analysis, root_runs, sliced=sliced, fast_run=fast_run
            )
        )

        if timer is not None:
            timer.partial_findings.clear()
            timer.focus("model coverage")
            timer.stage = "finalize"
    if fast_run is not None:
        result.exploration_findings.extend(fast_run.warnings)

    if verification_scope is not None:
        verification_scope.collect(
            result,
            explorations,
            analysis,
            checked_invariant_roots=[initials for _, initials, _ in own_roots.values()],
        )
        result.model_findings.extend(incidental)
    else:
        used = analysis.explorations() if analysis is not None else []
        # Surface the transition defects every exploration found — a broken action
        # must fail the run, not hide behind a green invariant.
        for exp in [*explorations.values(), *used]:
            _merge_exploration_findings(exp)
            if result.selection is not None:
                result.selection["excluded_actions"].update(exp.excluded)

        # A backend-discovered transition defect is a hard model failure even if
        # TLC stopped before deciding the requested predicate. Explicit selections
        # already collect these through VerificationScope above.
        for check in [*result.query_results, *result.invariant_results]:
            result.exploration_findings.extend(
                f for f in check.findings if f.code == Code.TLC_TRANSITION_DEFECT
            )

    result.exploration_findings = [
        f
        for f in result.exploration_findings
        if f.code not in invariant_codes or f.location not in invariant_locations
    ]
    result.exploration_findings.extend(
        f for ir in result.invariant_results for f in ir.findings if f.code in invariant_codes
    )

    return result


def _check_change_rules(
    actions: tuple[Action, ...],
    analysis: SliceAnalysis,
    root_runs: list[tuple[str, list[dict] | None, int, set[int]]],
    *,
    sliced: bool,
    fast_run: FastRun | None,
) -> list[Finding]:
    from analint.validator.explorer import explore_ensures
    from analint.validator.kernel import EnsurePlan

    work = current_work.get()
    timer = current_budget.get()
    runs_by_action = []
    symbolic_jobs: dict[tuple, list[tuple[list[tuple[EnsurePlan, Slice]], list[dict], str]]] = {}
    for action in actions:
        runs: dict[tuple, tuple[str, list[dict] | None, int]] = {}
        for source, initials, budget, scope in root_runs:
            if id(action) not in scope:
                continue
            key = analysis.roots_key(initials) if initials is not None else (source,)
            if key not in runs or runs[key][2] < budget:
                runs[key] = (source, initials, budget)
        entries = [
            (
                EnsurePlan(action, index),
                analysis.ensure_slice(action, predicate) if sliced else analysis.whole,
            )
            for index, predicate in enumerate(action.ensures)
        ]
        runs_by_action.append((action, entries, runs))
        if fast_run is not None:
            for key, (source, initials, _) in runs.items():
                if initials is not None:
                    symbolic_jobs.setdefault(key, []).append((entries, initials, source))

    def report_phase(source: str) -> None:
        if work is not None:
            work.phase = "change_rules"
            work.root_source = (
                "canonical" if work.portfolio and source == "canonical roots" else source
            )

    if timer is not None:
        timer.pending_rules = [
            f"action:{action.id} ({source}, ensures #{plan.index + 1})"
            for action, entries, runs in runs_by_action
            for source, _, _ in runs.values()
            for plan, _ in entries
        ]
    # Keep graphs for a root set warm across actions. Finish symbolic work
    # before any large stock fallback can occupy the checker.
    symbolic = {}
    if fast_run is not None:
        # A change rule holds on a union of roots if it holds on each
        # component: every reachable edge starts on a path from one root.
        # Only transfer complete proofs. Recheck all failures in their own
        # root order to preserve witnesses and independent rule findings.
        proved_roots: dict[EnsurePlan, set[bytes]] = {}
        for key in sorted(symbolic_jobs, key=len):
            roots = frozenset(key)
            prefixes: dict[int, list[dict]] = {}
            for entries, initials, source in symbolic_jobs[key]:
                report_phase(source)
                action = entries[0][0].action
                if timer is not None:
                    timer.focus(f"action:{action.id} ({source})")
                pending = []
                decisions: dict[int, tuple[list[Finding], bool]] = {}
                for plan, piece in entries:
                    known = proved_roots.get(plan)
                    if roots and known is not None and roots <= known:
                        with measure_stage("change_rule_cache_hit", "bdd", f"action:{action.id}"):
                            decisions[plan.index] = ([], True)
                    else:
                        pending.append((plan, piece))
                if pending:
                    # DeadActions appends canonical starts to its declared roots.
                    # Drop only a suffix proved for every pending rule, keeping
                    # the original root numbers for witnesses and the entire
                    # input for stock fallback.
                    end = len(initials)
                    while end and all(
                        key[end - 1] in proved_roots.get(plan, ()) for plan, _ in pending
                    ):
                        end -= 1
                    if end < len(initials) and end not in prefixes:
                        prefixes[end] = initials[:end]
                    decisions.update(
                        fast_run.ensure_rules(
                            pending,
                            analysis,
                            prefixes.get(end, initials),
                            source,
                            trimmed=end < len(initials),
                        )
                    )
                    for plan, _ in pending:
                        errors, complete = decisions.get(plan.index, ([], False))
                        if complete and not errors:
                            proved_roots.setdefault(plan, set()).update(roots)
                symbolic[id(action), key] = decisions
                if timer is not None:
                    for index, (errors, complete) in symbolic[id(action), key].items():
                        timer.partial_findings.extend(errors)
                        if complete:
                            timer.pending_rules.remove(
                                f"action:{action.id} ({source}, ensures #{index + 1})"
                            )

    findings = []
    for action, entries, runs in runs_by_action:
        location = f"action:{action.id}"
        reported_by_rule: list[dict[Code, Finding]] = [{} for _ in entries]
        for key, (source, initials, budget) in runs.items():
            report_phase(source)
            if timer is not None:
                timer.focus(f"{location} ({source})")
            checked_by_rule = symbolic.pop((id(action), key), {})
            stock_by_rule: dict[int, tuple[dict[Code, Finding], bool]] = {}
            if initials is not None:
                groups: dict[tuple, tuple[Slice, list[EnsurePlan]]] = {}
                for plan, piece in entries:
                    if not checked_by_rule.get(plan.index, ([], False))[1]:
                        groups.setdefault(piece.key, (piece, []))[1].append(plan)
                for piece, plans in groups.values():
                    if work is not None:
                        work.shared_rules("stock", location, [plan.index for plan in plans])
                    with measure_stage("change_rule", "stock", location):
                        stock, complete = explore_ensures(
                            analysis, piece, initials, budget, tuple(plans)
                        )
                    stock_by_rule.update(
                        (index, (found, complete)) for index, found in stock.items()
                    )
            for plan, _ in entries:
                index = plan.index
                reported = reported_by_rule[index]
                checked, complete = checked_by_rule.get(index, ([], False))
                if index in stock_by_rule:
                    stock_findings, complete = stock_by_rule[index]
                    checked = [*stock_findings.values(), *checked]
                    if timer is not None:
                        timer.partial_findings.extend(stock_findings.values())
                        if complete:
                            timer.pending_rules.remove(
                                f"{location} ({source}, ensures #{index + 1})"
                            )
                for finding in checked:
                    if finding.code not in reported:
                        reported[finding.code] = replace(
                            finding, message=f"{source}: {finding.message}"
                        )
                if not complete and Code.ENSURE_NOT_CHECKED not in reported:
                    reported[Code.ENSURE_NOT_CHECKED] = Finding(
                        Severity.WARNING,
                        location,
                        f"{source}: ensures #{index + 1} coverage is incomplete",
                        Code.ENSURE_NOT_CHECKED,
                    )
        for reported in reported_by_rule:
            findings.extend(reported.values())
    return findings


def _combine_invariant_roots(first: InvariantResult, other: InvariantResult) -> InvariantResult:
    priority: dict[str, int] = {
        QueryStatus.PASS: 0,
        QueryStatus.NOT_CHECKED: 1,  # a query's roots can't stand in for the canonical ones
        QueryStatus.INCONCLUSIVE: 2,
        QueryStatus.FAIL: 3,
    }

    # Keep the canonical witness when it already failed. The remaining root
    # sets each contribute their own findings, even when their traces are shorter.
    primary, secondary = (
        (other, first) if priority[other.status] > priority[first.status] else (first, other)
    )
    primary.exploration_limited |= secondary.exploration_limited
    if primary.status == QueryStatus.PASS:
        primary.never_fired.update(secondary.never_fired)
    else:
        primary.never_fired.clear()
    primary.exact_firings.update(secondary.exact_firings)
    primary.elapsed_ms = (first.elapsed_ms or 0.0) + (other.elapsed_ms or 0.0)
    if first.attempts is not None or other.attempts is not None:
        primary.attempts = [*(first.attempts or ()), *(other.attempts or ())]
        if primary.status == QueryStatus.PASS and other.backend == "stock":
            primary.backend = "stock"
    primary.findings.extend(
        f
        for f in secondary.findings
        if f.severity is Severity.ERROR
        or (primary.status == QueryStatus.INCONCLUSIVE and secondary.status == primary.status)
    )
    return primary


def _unloaded_file_warnings(path: Path, modules: list) -> list[Finding]:
    """Warn about .py files in the spec directory not reachable from the entry point.

    The import graph of the entry point defines the spec; a file nobody imports
    is silently absent from the model — that is almost always a forgotten import.
    """
    if not path.is_dir():
        return []
    loaded = {Path(m.__file__).resolve() for m in modules if getattr(m, "__file__", None)}
    findings: list[Finding] = []
    for f in discover_files(path):
        rf = f.resolve()
        if rf not in loaded and rf.name != "__init__.py":
            findings.append(
                Finding(
                    Severity.WARNING,
                    f"loader:{f.name}",
                    f"'{f}' is not imported from the spec entry point and was ignored",
                    Code.UNLOADED_FILE,
                )
            )
    return findings


def _orphan_warnings(spec: Spec, modules: list) -> list[Finding]:
    """Warn about behaviour defined in the spec modules but absent from the model.

    Explicit membership trades silent inclusion for possible silent omission: a
    forgotten action is behaviour nobody explores, which can turn a check green.
    Surfacing it keeps the omission visible (research/35 R4).
    """
    collected = collect_from_modules(modules)
    members = {
        id(obj)
        for obj in (
            *spec._declared_actions,
            *spec.actions,
            *spec.invariants,
            *spec.scenarios,
            *spec.flows,
            *spec.queries,
        )
    }
    return [
        Finding(
            Severity.WARNING,
            f"{kind}:{obj.id}",
            f"'{obj.id}' is defined in the spec modules but is not part of the model "
            f"— list it in the Spec or a Contract, or delete it",
            Code.ORPHAN,
        )
        for kind, key in (
            ("action", "actions"),
            ("invariant", "invariants"),
            ("scenario", "scenarios"),
            ("flow", "flows"),
            ("query", "queries"),
        )
        for obj in collected[key]
        if id(obj) not in members
    ]


def _complete_model(spec: Spec, modules: list, patch: ModuleType | None = None) -> Spec:
    """Name the loaded objects and merge the what-if module (research/35 R3, R6).

    Membership is exactly what the Spec and its imported contracts list, plus
    the entities, events, scopes and lifecycles that behaviour references
    (R1, R2). Nothing is collected from module globals: a defined but unlisted
    behaviour object is reported as an orphan instead (R4).
    """
    collect_from_modules(modules)  # ids from variable names; never membership
    if patch is not None:
        # the root is cached with its import closure: merge into a copy, or
        # the hypothesis would stay in the model for every later load
        spec = spec.model_copy()
        _extend_composed_spec(spec, _hypothesis_objects(patch))
    return spec


def _hypothesis_objects(patch: ModuleType) -> dict:
    """Include checks grouped in lists/tuples only in standalone hypotheses.

    Name direct bindings first. Anonymous group members need an explicit ID,
    just like generated checks in a Contract. Do not register actions from
    step lists or traverse arbitrary user iterables. The merge deduplicates
    checks by identity, including those also bound to a module-level name.
    """
    collected = collect_from_modules([patch])
    pending = [obj for obj in reversed(vars(patch).values()) if type(obj) in (list, tuple)]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if type(item) in (list, tuple):
            if id(item) not in seen:
                seen.add(id(item))
                pending.extend(reversed(item))
        elif isinstance(item, Flow):
            collected["flows"].append(item)
        elif isinstance(item, Scenario):
            collected["scenarios"].append(item)
        elif isinstance(item, Invariant):
            collected["invariants"].append(item)
        elif isinstance(item, QUERY_TYPES):
            collected["queries"].append(item)
    return collected


def _extend_composed_spec(spec: Spec, collected: dict) -> None:
    """Add a what-if module's objects to the model (research/35 R6)."""
    from analint.models.param import expand_action

    for field_name in (
        "entities",
        "scopes",
        "events",
        "lifecycles",
        "flows",
        "invariants",
        "scenarios",
        "queries",
    ):
        setattr(
            spec,
            field_name,
            _deduplicate_by_identity([*getattr(spec, field_name), *collected[field_name]]),
        )

    added_actions = [bound for action in collected["actions"] for bound in expand_action(action)]
    spec.actions = _deduplicate_by_identity([*spec.actions, *added_actions])
    spec._declared_actions = _deduplicate_by_identity(
        [*spec._declared_actions, *collected["actions"]]
    )
    spec.close_references()


def _deduplicate_by_identity(objects: list) -> list:
    seen: set[int] = set()
    result: list = []
    for obj in objects:
        marker = id(obj)
        if marker not in seen:
            seen.add(marker)
            result.append(obj)
    return result
