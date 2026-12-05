"""Read an operand in the pre-state of an action's change rule."""

from dataclasses import dataclass
from typing import Any

from analint.models.boolean import BoolValue
from analint.models.expr import Expr
from analint.models.predicate import Predicate


@dataclass(eq=False)
class _Old(Expr):
    operand: Any


def Old(operand: Any) -> Expr:
    """Evaluate the entire operand in the pre-state. Use only in ensures."""
    return _Old(BoolValue(operand) if isinstance(operand, Predicate) else operand)
