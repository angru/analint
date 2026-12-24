"""Wall-clock limits for the CLI. Keep partial results out of the route lock."""

from __future__ import annotations

import math
import signal
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from threading import current_thread, main_thread
from time import monotonic
from typing import TYPE_CHECKING

from analint.reporter.base import Finding, ValidationResult
from analint.validator.action_execution import report_action_execution
from analint.validator.selection import SelectionError

if TYPE_CHECKING:
    from analint.validator.engine_routes import Route
    from analint.validator.selection import Selection


class _Expired(BaseException):
    """Must escape backend fallbacks and user-module load error handling."""


class RunBudget:
    def __init__(
        self, seconds: float | None, coverage: float | None, *, use_timer: bool = True
    ) -> None:
        self.started = monotonic()
        self.end = self.started + seconds if seconds is not None else math.inf
        self.remaining = coverage
        self.expired = False
        self.covering = False
        self.until = self.end
        self.use_timer = use_timer
        self.result = ValidationResult("__partial__", "loading model")
        self.selection: Selection | None = None
        self.location = "model preparation"
        self.obligation = self.location
        self.root_source = "canonical"
        self.stage = "prepare"
        self.backend: str | None = None
        self.route: Route | None = None
        self.progress: Callable[[], dict] | None = None
        self.pending_actions: list[str] = []
        self.pending_rules: list[str] = []
        self.partial_findings: list[Finding] = []
        self.invariants_pending = True
        self.decisions: list[dict] = []

    def focus(self, location: str, route: Route | None = None) -> None:
        self.obligation = self.location = location
        self.route = route
        self.poll()

    def _arm(self, until: float) -> None:
        self.until = until
        if not self.use_timer:
            self.poll()
            return
        if until == math.inf:
            signal.setitimer(signal.ITIMER_REAL, 0)
        else:
            delay = until - monotonic()
            if delay <= 0:
                raise _Expired
            # Native engines stop cooperatively first. Interrupt only if a
            # blocking operation does not return to a checkpoint promptly.
            try:
                signal.setitimer(signal.ITIMER_REAL, delay + 0.05)
            except (OverflowError, OSError) as exc:
                raise SelectionError("time limit exceeds platform capacity") from exc

    def poll(self) -> None:
        if self.expired or monotonic() >= self.until:
            self.expired = True
            raise _Expired

    @contextmanager
    def measure(self, stage: str, backend: str, location: str | None) -> Generator[None]:
        # Only the outer coverage call spends the shared allowance. A BDD
        # coverage pass can itself call stock coverage for the missing actions.
        self.poll()
        outer = stage == "action_coverage" and not self.covering
        previous = self.stage, self.backend, self.location
        self.stage, self.backend = stage, backend
        start = 0.0
        if location:
            self.location = location
        if outer:
            self.covering = True
            start = monotonic()
            if self.remaining is not None:
                self._arm(min(self.end, start + self.remaining))
        try:
            yield
            self.poll()
        except _Expired:
            self.expired = True  # retain the innermost stage for the partial report
            raise
        finally:
            if not self.expired:
                self._restore(outer, previous, start)

    def _restore(self, outer: bool, previous: tuple[str, str | None, str], start: float) -> None:
        if outer:
            if self.remaining is not None:
                self.remaining -= monotonic() - start
                self._arm(self.end)
            self.covering = False
            self.pending_actions = []
        self.stage, self.backend, self.location = previous

    def partial(self) -> ValidationResult:
        result = self.result
        pending = []
        if self.invariants_pending:
            # Canonical passes are provisional until all supplementary roots finish.
            result.invariant_results = [r for r in result.invariant_results if r.status == "FAIL"]
        if self.selection is not None:
            for kind, selected, done in (
                ("scenario", self.selection.scenarios, result.scenario_results),
                ("flow", self.selection.flows, result.flow_results),
                ("invariant", self.selection.invariants, result.invariant_results),
                ("query", self.selection.queries, result.query_results),
            ):
                completed = {getattr(item, f"{kind}_id") for item in done}
                pending.extend(f"{kind}:{item.id}" for item in selected if item.id not in completed)
        result.filter_firing_notes()
        report_action_execution(result, self.selection)
        if result.change_review is not None:
            from analint.deletion_comparison import finish_deletion_comparison
            from analint.guard_restorations import RESTORATION_SECTIONS, finish_restorations
            from analint.reporter.rule_deletions import report_rule_deletions
            from analint.restoration_comparison import finish_restoration_comparison

            for name in ("example_trials", "property_trials"):
                trials = result.change_review[name]
                # The alarm can arrive between appending a completed row and
                # decrementing the counter. The completed rows are authoritative.
                trials["pending"] = trials["total"] - len(trials["rows"])
                if trials["status"] == "running":
                    trials["status"] = "interrupted"
            properties = result.change_review["property_trials"]
            if properties["status"] == "not_run":
                examples = result.change_review["example_trials"]
                if examples["status"] != "completed":
                    properties.update(
                        status="skipped",
                        skip_code="examples_incomplete",
                        reason="Example trials did not complete.",
                    )
                else:
                    total = sum(r["status"] in ("missed", "untested") for r in examples["rows"])
                    properties.update(
                        total=total, pending=total, reason="Property trials did not start."
                    )
            if "rule_deletions" not in result.change_review:
                report_rule_deletions(result.change_review)
            for section in RESTORATION_SECTIONS.values():
                finish_restorations(result.change_review[section])
            finish_deletion_comparison(result.change_review)
            finish_restoration_comparison(result.change_review)
        result.exploration_findings.extend(self.partial_findings)
        if self.progress is not None:
            result.exploration_work = self.progress()
        result.interruption = {
            "limit": "coverage" if self.until < self.end else "deadline",
            "elapsed_seconds": monotonic() - self.started,
            "stage": self.stage,
            "backend": self.backend,
            "location": self.location,
            "obligation": self.obligation,
            "pending_checks": pending,
            "pending_actions": self.pending_actions,
            "pending_change_rules": self.pending_rules,
            "attempts": [asdict(a) for a in self.route.attempts] if self.route else [],
            "root_decisions": self.decisions if self.invariants_pending else [],
        }
        return result


current_budget: ContextVar[RunBudget | None] = ContextVar("check_budget", default=None)


@contextmanager
def isolated_budget() -> Generator[None]:
    """Keep nested validation's progress private while respecting the armed deadline."""
    outer = current_budget.get()
    if outer is None:
        yield
        return
    outer.poll()
    # No separate coverage allowance or alarm: the enclosing run owns the
    # timer. Cooperative backend deadlines still use the same absolute limit.
    nested = RunBudget(None, None, use_timer=False)
    nested.end = nested.until = outer.until
    token = current_budget.set(nested)
    try:
        yield
        nested.poll()
    finally:
        current_budget.reset(token)


def bounded_deadline(deadline: float | None) -> float | None:
    budget = current_budget.get()
    if budget is not None and math.isfinite(budget.until):
        return min(deadline, budget.until) if deadline is not None else budget.until
    return deadline


def run_bounded(
    check: Callable[[], ValidationResult],
    seconds: float | None,
    coverage: float | None,
    *,
    default_seconds: float | None = None,
) -> ValidationResult:
    explicit = seconds is not None or coverage is not None
    if seconds is None:
        seconds = default_seconds
    if seconds is None and coverage is None:
        return check()
    for value in (seconds, coverage):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise SelectionError("time limits must be finite positive seconds")
    use_timer = hasattr(signal, "setitimer") and current_thread() is main_thread()
    if not use_timer:
        if explicit:
            raise SelectionError("check time limits require a POSIX main thread")
    elif signal.getitimer(signal.ITIMER_REAL)[0]:
        if explicit:
            raise SelectionError("another real-time interval timer is already active")
        use_timer = False

    def expire(*_: object) -> None:
        # A finalizer can swallow exceptions. Latch expiry and retry until
        # validation has unwound to the CLI.
        budget.expired = True
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        raise _Expired

    budget = RunBudget(seconds, coverage, use_timer=use_timer)
    token = current_budget.set(budget)
    previous = signal.signal(signal.SIGALRM, expire) if use_timer else None
    try:
        budget._arm(budget.end)
        result = check()
        budget.poll()
        return result
    except _Expired:
        if use_timer:
            signal.setitimer(signal.ITIMER_REAL, 0)
        return budget.partial()
    finally:
        if use_timer:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        current_budget.reset(token)
