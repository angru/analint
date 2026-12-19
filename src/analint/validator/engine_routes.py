"""Resolve run-local engine preferences and record the per-check cascade."""

from __future__ import annotations

import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, TypeVar

from analint.models.root import Spec
from analint.reporter.base import (
    Code,
    EngineAttempt,
    Finding,
    InvariantResult,
    QueryResult,
    QueryStatus,
    Severity,
)
from analint.validator.selection import SelectionError, exact_checks

_Result = TypeVar("_Result", QueryResult, InvariantResult)


class StockTimeout(Exception):
    """The stock attempt stopped before finishing its search."""


stock_deadline: ContextVar[float | None] = ContextVar("stock_deadline", default=None)


@contextmanager
def stock_time_limit(route: Route | None, *, elapsed_ms: float = 0.0) -> Generator[None]:
    seconds = route.stock_seconds if route is not None else None
    if seconds is None:
        yield
        return
    token = stock_deadline.set(perf_counter() + seconds - elapsed_ms / 1000)
    try:
        yield
    finally:
        stock_deadline.reset(token)


@dataclass(frozen=True)
class Preference:
    engine: str = "auto"
    strict: bool = False
    timeout_seconds: float | None = None
    max_depth: int | None = None


def _preference(selector: str, value: Any) -> Preference:
    settings = {"engine": value} if isinstance(value, str) else value
    if not isinstance(settings, dict) or settings.keys() - {
        "engine",
        "strict",
        "timeout_seconds",
        "max_depth",
    }:
        raise SelectionError(f"invalid engine settings for '{selector}'")
    engine = settings.get("engine")
    strict = settings.get("strict", False)
    timeout = settings.get("timeout_seconds")
    depth = settings.get("max_depth")
    if engine not in ("auto", "bdd", "stock", "smt-bmc"):
        raise SelectionError(f"unknown engine '{engine}' for '{selector}'")
    if type(strict) is not bool:
        raise SelectionError(f"strict must be a boolean for '{selector}'")
    if timeout is not None and (
        type(timeout) not in (int, float) or not 0 < timeout < float("inf")
    ):
        raise SelectionError(f"timeout_seconds must be finite and positive for '{selector}'")
    if depth is not None and (
        engine not in ("auto", "smt-bmc") or type(depth) is not int or depth < 1
    ):
        raise SelectionError(
            f"max_depth requires auto or smt-bmc and a positive integer for '{selector}'"
        )
    return Preference(engine, strict, float(timeout) if timeout is not None else None, depth)


def _rules(spec: Spec, entries: list[tuple[str, Any]]) -> dict[int, Preference]:
    groups = {"query": spec.queries, "invariant": spec.invariants}
    ranked: dict[tuple[int, bool], Preference] = {}
    for selector, value in entries:
        preference = _preference(selector, value)
        matches = exact_checks(groups, selector)
        exact = bool(matches)
        if len(matches) > 1:
            raise SelectionError(f"ambiguous engine selector '{selector}'; qualify it with KIND:ID")
        kind, _, name = selector.partition(":")
        if not exact:
            if kind == "invariant" and name == "*":
                matches = spec.invariants
            elif kind == "query":
                matches = [query for query in spec.queries if type(query).__name__ == name]
            elif kind == "contract":
                matches = [
                    obj
                    for contract in spec.imports
                    if contract.id == name
                    for obj in [*contract.invariants, *contract.queries]
                ]
        if not matches:
            raise SelectionError(f"engine selector '{selector}' matches no check")
        for obj in matches:
            key = id(obj), exact
            if ranked.setdefault(key, preference) != preference:
                raise SelectionError(f"conflicting engine rules for '{selector}' at '{obj.id}'")
    return {obj_id: ranked.get((obj_id, True), rule) for (obj_id, _), rule in ranked.items()}


def resolve_routes(
    spec: Spec, profile: Path | None, default_profile: Path | None, overrides: list[str] | None
) -> dict[int, tuple[Preference, str]]:
    entries = {}
    path = profile if profile is not None else default_profile
    if path is not None:
        try:
            with path.open("rb") as stream:
                config = tomllib.load(stream)
        except FileNotFoundError as exc:
            if profile is not None:
                raise SelectionError(f"engine profile '{path}': {exc}") from exc
        except (OSError, ValueError) as exc:
            raise SelectionError(f"engine profile '{path}': {exc}") from exc
        else:
            fast = config.get("fast", {})
            if not isinstance(fast, dict) or not isinstance(fast.get("engines", {}), dict):
                raise SelectionError(f"engine profile '{path}' requires a [fast.engines] table")
            entries = fast.get("engines", {})

    cli: list[tuple[str, str]] = []
    for override in overrides or ():
        selector, separator, engine = override.partition("=")
        if not separator or not selector.strip() or not engine.strip():
            raise SelectionError("--engine requires SELECTOR=ENGINE")
        cli.append((selector.strip(), engine.strip()))

    return {
        **{key: (rule, "profile") for key, rule in _rules(spec, list(entries.items())).items()},
        **{key: (rule, "cli") for key, rule in _rules(spec, cli).items()},
    }


@dataclass
class Route:
    preference: Preference
    source: str
    attempts: list[EngineAttempt] = field(default_factory=list)
    bdd_ran: bool = field(default=False, init=False)
    lock_key: str | None = None
    lock_engine: str | None = None
    lock_strict: bool = False

    @property
    def engine(self) -> str:
        return self.lock_engine or self.preference.engine

    @property
    def bdd_seconds(self) -> float:
        if self.preference.engine == "smt-bmc":
            return 20.0
        return self.preference.timeout_seconds or 20.0

    @property
    def stock_seconds(self) -> float | None:
        return self.preference.timeout_seconds if self.preference.engine == "stock" else None

    @property
    def strict(self) -> bool:
        return self.lock_strict or (self.preference.strict and self.preference.engine != "auto")

    def wants_bdd(self) -> bool:
        engine = self.engine
        return engine != "stock" and (engine != "smt-bmc" or not self.strict)

    def record(
        self,
        engine: str,
        outcome: str,
        reason: str | None,
        elapsed_ms: float,
        bounds: dict[str, int | float],
    ) -> None:
        source = self.source if not self.attempts else "auto"
        self.attempts.append(EngineAttempt(engine, source, outcome, reason, elapsed_ms, bounds))

    def finish(
        self,
        result: QueryResult | InvariantResult,
        *,
        stock_ms: float | None = None,
        budget: int = 0,
        timed_out: bool = False,
    ) -> None:
        if stock_ms is not None:
            # A complete search can establish that an invariant never applies.
            decided = result.status in (QueryStatus.PASS, QueryStatus.FAIL, QueryStatus.NOT_CHECKED)
            bounds: dict[str, int | float] = {"max_states": budget}
            if self.stock_seconds is not None:
                bounds["timeout_seconds"] = self.stock_seconds
            self.record(
                "stock",
                "limit_reached" if timed_out else "decided" if decided else "inconclusive",
                "stock exploration timed out"
                if timed_out
                else None
                if decided
                else "stock did not decide the check",
                stock_ms,
                bounds,
            )
        result.attempts = self.attempts
        if result.status in (QueryStatus.PASS, QueryStatus.FAIL):
            result.backend = self.attempts[-1].engine
        else:
            result.backend = None

    def stock_timed_out(
        self, result: _Result, location: str, *, stock_ms: float, budget: int
    ) -> _Result:
        self.finish(result, stock_ms=stock_ms, budget=budget, timed_out=True)
        self.stop(result, location, strict=False)
        return result

    def stop(
        self, result: QueryResult | InvariantResult, location: str, *, strict: bool = True
    ) -> None:
        last = self.attempts[-1]
        detail = (
            " (locked engine)" if self.lock_strict else " (strict engine rule)" if strict else ""
        )
        result.status = QueryStatus.INCONCLUSIVE
        result.findings.append(
            Finding(
                Severity.INFO,
                location,
                f"{last.engine} could not decide: {last.reason or last.outcome}{detail}",
                Code.ENGINE_INCONCLUSIVE,
            )
        )
        self.finish(result)
