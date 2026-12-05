"""Lazy, typed selection between two value expressions."""

from dataclasses import dataclass
from typing import Any

from analint.models.expr import Expr
from analint.models.predicate import Predicate, normalize_predicate


@dataclass(eq=False)
class _If(Expr):
    condition: Any
    then_value: Any
    else_value: Any

    @property
    def arms(self) -> tuple[Any, Any]:
        return self.then_value, self.else_value


def If(condition: Any, then_value: Any, else_value: Any) -> Expr:
    """Evaluate the condition and return only the selected value."""
    if type(condition) is not bool and not isinstance(normalize_predicate(condition), Predicate):
        raise TypeError("If needs a DSL predicate, boolean field reference or boolean literal")
    return _If(condition, then_value, else_value)
