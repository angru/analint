from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from analint.models.initial import Initial
from analint.models.predicate import Predicate, normalize_predicate


@dataclass
class Reachable:
    """The predicate must hold in at least one state reachable from the initial one.

    The initial state is built from entity field defaults; `given` overrides
    or supplies instances (required for entities without full defaults).
    `given_any=[[...], [...]]` declares a finite SET of admissible initial
    states — the verdict then quantifies over every one of them (research/16).
    `initial=Initial(...)` generates that set from finite field domains and
    shared predicate constraints.
    Passing produces a witness trace — the sequence of actions leading there.
    A concrete witness path from every admissible root proves PASS even if
    another reachable state raises a predicate evaluation error (which stays
    visible as a `query.evaluation_error` warning).
    """

    predicate: Predicate
    given: list[Any] = field(default_factory=list)
    given_any: list[list[Any]] = field(default_factory=list)
    id: str = ""
    label: str = ""
    max_states: int | None = None  # inherit Spec.max_states when omitted
    initial: Initial | None = None

    def __post_init__(self) -> None:
        self.predicate = normalize_predicate(self.predicate)


@dataclass
class Unreachable:
    """The system must never be able to reach a state where the predicate holds.

    A regression guard: if a later change makes the state reachable, the query
    fails with a counterexample trace.
    """

    predicate: Predicate
    given: list[Any] = field(default_factory=list)
    given_any: list[list[Any]] = field(default_factory=list)
    id: str = ""
    label: str = ""
    max_states: int | None = None  # inherit Spec.max_states when omitted
    initial: Initial | None = None

    def __post_init__(self) -> None:
        self.predicate = normalize_predicate(self.predicate)


@dataclass
class AlwaysHolds:
    """The predicate must hold in every reachable state (a checked invariant
    over the whole state space, not just over scenario snapshots)."""

    predicate: Predicate
    given: list[Any] = field(default_factory=list)
    given_any: list[list[Any]] = field(default_factory=list)
    id: str = ""
    label: str = ""
    max_states: int | None = None  # inherit Spec.max_states when omitted
    initial: Initial | None = None

    def __post_init__(self) -> None:
        self.predicate = normalize_predicate(self.predicate)


@dataclass
class NoDeadEnd:
    """From every reachable state selected by `where`, `goal` must still be achievable.

    The classic softlock detector: fails with a trace to the first reachable
    selected state from which no path to the goal exists. Omitting `where`
    selects every reachable state.
    """

    goal: Predicate
    given: list[Any] = field(default_factory=list)
    given_any: list[list[Any]] = field(default_factory=list)
    id: str = ""
    label: str = ""
    max_states: int | None = None  # inherit Spec.max_states when omitted
    initial: Initial | None = None
    where: Predicate | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        self.goal = normalize_predicate(self.goal)
        if self.where is not None:
            self.where = normalize_predicate(self.where)


@dataclass
class DeadActions:
    """Report actions that never fire. ``given_any`` adds to the canonical roots."""

    given: list[Any] = field(default_factory=list)
    given_any: list[list[Any]] = field(default_factory=list)
    id: str = ""
    label: str = ""
    max_states: int | None = None  # inherit Spec.max_states when omitted
    initial: Initial | None = None


QUERY_TYPES = (Reachable, Unreachable, AlwaysHolds, NoDeadEnd, DeadActions)


def query_budget(query: Any, spec_budget: int, override: int | None = None) -> int:
    """Resolve a query budget without mutating a reusable declaration."""
    if override is not None:
        return override
    return spec_budget if query.max_states is None else query.max_states
