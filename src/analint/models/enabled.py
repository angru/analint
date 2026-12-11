"""Finite action-enabledness predicates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from analint.models.predicate import Predicate

if TYPE_CHECKING:
    from analint.models.action import Action


@dataclass(eq=False)
class _Enabled(Predicate):
    action: Action
    bindings: dict[str, Any]


def Enabled(action: Action, /, **params: Any) -> Predicate:
    """Whether a registered action accepts a transition from the current state."""
    return _Enabled(action, params)
