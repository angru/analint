"""Lazy selection between two values or predicates."""

from dataclasses import dataclass
from typing import Any, overload

from analint.models.boolean import BoolValue
from analint.models.expr import Expr
from analint.models.predicate import Predicate, _Eq, normalize_predicate


@dataclass(eq=False)
class _If(Expr):
    condition: Any
    then_value: Any
    else_value: Any

    @property
    def arms(self) -> tuple[Any, Any]:
        return self.then_value, self.else_value


@overload
def If(condition: Any, then_value: Predicate, else_value: Predicate) -> Predicate: ...


@overload
def If(condition: Any, then_value: Any, else_value: Any) -> Expr: ...


def If(condition: Any, then_value: Any, else_value: Any) -> Expr | Predicate:
    """Evaluate the condition and select one arm, producing a predicate for two predicate arms."""
    if type(condition) is not bool and not isinstance(normalize_predicate(condition), Predicate):
        raise TypeError("If needs a DSL predicate, boolean field reference or boolean literal")
    if isinstance(then_value, Predicate) and isinstance(else_value, Predicate):
        # Reuse lazy operand evaluation, including branch-local definedness.
        return _Eq(left=_If(condition, BoolValue(then_value), BoolValue(else_value)), right=True)
    return _If(condition, then_value, else_value)
