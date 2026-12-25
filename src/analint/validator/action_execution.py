"""Execution observations on complete property graphs."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from analint.reporter.base import InvariantResult, QueryResult


def report_exact_firings(
    result: InvariantResult | QueryResult, action_ids: Iterable[str], fired: set[str]
) -> None:
    """Record the property's own actions on a complete, exact passing graph."""
    missing = sorted(action_id for action_id in action_ids if action_id not in fired)
    if missing:
        result.never_fired["canonical"] = missing
