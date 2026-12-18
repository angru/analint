from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

from analint.models.action import Action
from analint.models.event import Event
from analint.models.predicate import Predicate, normalize_predicate


@dataclass
class Assert:
    """Check the current state, including the initial snapshot before any action."""

    predicate: Predicate

    def __post_init__(self) -> None:
        self.predicate = normalize_predicate(self.predicate)


@dataclass
class Emitted:
    """Require one emitted event of this exact class to match all supplied fields."""

    event_cls: type[Event]
    payload: dict[str, Any]

    def __init__(self, event_cls: type[Event], /, **payload: Any) -> None:
        self.event_cls = event_cls
        self.payload = payload

    def event_label(self) -> str:
        name = self.event_cls.__name__
        if not self.payload:
            return name
        fields = ", ".join(f"{key}={value!r}" for key, value in self.payload.items())
        return f"{name}({fields})"


@dataclass
class Refused:
    """Require an action to be rejected in the current flow state."""

    action: Action


FlowEntry = Action | Refused | Assert | Emitted


def step_action(entry: FlowEntry) -> Action | None:
    action = entry.action if isinstance(entry, Refused) else entry
    return action if isinstance(action, Action) else None


@dataclass
class Flow:
    """An executable user journey: an initial state, then a sequence of actions
    and checkpoints run through the shared transition kernel.

    ``steps`` mixes actions, ``Refused(action)`` and checkpoints (``Assert`` /
    ``Emitted``). A plain action must be accepted and its post-state becomes the
    next step's pre-state. A ``Refused`` step requires a guard rejection and
    leaves the current state intact. A transition defect fails either step.

    ``given`` is the required initial state — a *partial snapshot* (the same builder a
    scenario uses): only the listed snapshots are present and unspecified Scope
    slots are absent. Supplied event payloads remain available across steps.
    An empty ``given=[]`` starts with an empty world.
    """

    given: list[Any]  # required partial snapshot; [] means no unscoped entities
    steps: list[FlowEntry] = dc_field(default_factory=list)
    id: str = ""  # filled from the variable name by the loader when empty
    description: str = ""
    name: str = ""  # display label; id remains the stable check selector

    def __post_init__(self) -> None:
        if self.given is None:
            raise TypeError("Flow.given must be a list, not None")
