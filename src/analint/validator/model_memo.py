"""Identity-based preparation shared by the phases of one model check."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any


class ModelMemo:
    def __init__(self) -> None:
        self.entries: dict[Callable, dict[int | tuple[int, ...], tuple[tuple, Any]]] = {}

    @contextmanager
    def activate(self) -> Generator[None]:
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)


_active: ContextVar[ModelMemo | None] = ContextVar("model_memo", default=None)


def memoized[**P, T](function: Callable[P, T]) -> Callable[P, T]:
    """Reuse work on positional inputs only while a prepared model is in use."""

    @wraps(function)
    def lookup(*args: Any, **kwargs: Any) -> T:
        memo = _active.get()
        if memo is None or kwargs:
            return function(*args, **kwargs)
        entries = memo.entries.get(function)
        if entries is None:
            entries = memo.entries[function] = {}
        key = id(args[0]) if len(args) == 1 else tuple(map(id, args))
        if (entry := entries.get(key)) is not None:
            return entry[1]
        answer = function(*args, **kwargs)
        # Keep inputs alive so that Python cannot recycle a cached identity.
        entries[key] = (args, answer)
        return answer

    return lookup
