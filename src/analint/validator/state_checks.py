"""State-level legality checks shared by the scenario and flow runners.

The transition kernel decides whether an action can fire and what the next state
is; it deliberately does not decide whether a *state* is legal. Invariants are a
predicate over a state, so every caller that produces states (a scenario's pre/
post, each accepted step of a flow) must check them — here, once, instead of
copying the logic per runner.

Applicability is presence-aware and recomputed per state: an invariant whose
referenced entity is absent (a Scope slot stores ``Absent(ref)`` under its key,
so a key in the context does not mean the entity is present) is not applicable.
``Create`` makes such an invariant applicable; ``Delete`` makes it inapplicable
again — so callers must re-evaluate against each state, not a precomputed list.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from analint.models.event import Event
from analint.models.flow import Emitted
from analint.models.invariant import Invariant
from analint.models.root import Spec
from analint.models.scope import (
    Absent,
    InstanceRef,
    field_context_key,
    instance_context_key,
    is_present,
)
from analint.reporter.base import Code, Finding, Severity
from analint.validator.model_memo import memoized
from analint.validator.rule_checker import compile_predicate
from analint.validator.structural import _collect_field_refs, _describe


def emitted_mismatch(assertion: Emitted, events: Iterable[Event | type[Event]]) -> str | None:
    """Return a diagnostic if no single emission satisfies the checkpoint."""
    seen = []
    for event in events:
        event_cls = event if isinstance(event, type) else type(event)
        if event_cls is not assertion.event_cls:
            continue
        if not assertion.payload:
            return None
        if not isinstance(event, type) and all(
            isinstance(actual := getattr(event, field), bool) is isinstance(expected, bool)
            and actual == expected
            for field, expected in assertion.payload.items()
        ):
            return None
        seen.append(
            f"{event_cls.__name__} (no payload)" if isinstance(event, type) else repr(event)
        )
    observed = ", ".join(seen) or "none"
    return (
        f"expected emitted event {assertion.event_label()}, actual same-type emissions: {observed}"
    )


def build_snapshot_context(spec: Spec, given: list) -> dict:
    """The shared initial context for a scenario or flow: the ``given`` snapshots
    keyed by instance, with every unspecified Scope slot absent. A partial
    snapshot — an action precondition that needs a missing singleton reports
    an evaluation error. This is NOT the canonical
    defaults-built world (which makes default-constructible Scope slots present);
    scenario and flow share exactly this builder so their worlds match."""
    context = {instance_context_key(inst): inst for inst in given}
    for scope in spec.scopes:
        for ref in scope:
            context.setdefault(ref, Absent(ref))
    return context


class InvariantPlan:
    """Derived checks owned by one synchronous exploration or invariant scan.

    Declarations, including nested expressions and lists, remain editable
    between runs. Never attach compiled closures or reference sets to them:
    expression identity cannot detect nested edits, and deepcopy retains the
    original closure's captured objects. Callers reuse a plan only while the
    model is unchanged within their scan.
    """

    def __init__(self, inv: Invariant) -> None:
        self.expression = inv.expression
        self._compiled: Callable[[dict], bool] | None = None
        self._keys = frozenset(
            field_context_key(ref) for ref in _collect_field_refs(self.expression, {})
        )
        none_present = {key: Absent(key) for key in self._keys if isinstance(key, InstanceRef)}
        free = frozenset(
            field_context_key(ref) for ref in _collect_field_refs(self.expression, none_present)
        )
        self._presence_dependent = self._keys != free
        self._present_keys: tuple[tuple[frozenset, frozenset], frozenset] | None = None

    def holds(self, context: dict) -> bool:
        # Compile lazily inside the caller's evaluation-error boundary, and
        # only if the invariant applies to at least one state.
        if self._compiled is None:
            self._compiled = compile_predicate(self.expression)
        return self._compiled(context)

    def is_applicable(self, context: dict) -> bool:
        keys = self._required_keys(context)
        if any(key not in context for key in keys):
            return False
        return not any(
            isinstance(key, InstanceRef) and not is_present(context, key) for key in keys
        )

    def missing_inputs(self, context: dict) -> tuple[str, ...]:
        """Explain a skipped check for the current layout of present slots."""
        return tuple(
            sorted(
                repr(key) if isinstance(key, InstanceRef) else key.__name__
                for key in self._required_keys(context)
                if key not in context
                or (isinstance(key, InstanceRef) and not is_present(context, key))
            )
        )

    def _required_keys(self, context: dict) -> frozenset:
        if not self._presence_dependent:
            return self._keys
        # Quantified/aggregate members depend on presence. Reuse only the last
        # layout, without retaining an unbounded cache of all slot subsets.
        signature = (
            frozenset(
                key for key in context if isinstance(key, InstanceRef) and is_present(context, key)
            ),
            frozenset(self._keys - context.keys()),
        )
        if self._present_keys is None or self._present_keys[0] != signature:
            keys = frozenset(
                field_context_key(ref) for ref in _collect_field_refs(self.expression, context)
            )
            self._present_keys = (signature, keys)
        return self._present_keys[1]


@memoized
def _fixture_invariant_plan(inv: Invariant) -> InvariantPlan:
    return InvariantPlan(inv)


def invariant_is_applicable(inv: Invariant, context: dict) -> bool:
    """An invariant is applicable in this state only when every referenced entity
    is present — its key is in the context and (for a Scope slot) not absent.

    The single source of truth for presence-aware applicability, shared by the
    scenario/flow state checks, the explorer's per-state check and the canonical
    invariant scanner, so they can never diverge (review 8cca900)."""
    return _fixture_invariant_plan(inv).is_applicable(context)


def applicable_invariants(spec: Spec, context: dict) -> list:
    """The invariants that can be meaningfully evaluated against this state."""
    return [inv for inv in spec.invariants if invariant_is_applicable(inv, context)]


class InvariantCoverage:
    """Group states with identical applicability within one validation run."""

    def __init__(self, spec: Spec) -> None:
        self.ids = [inv.id for inv in spec.invariants]
        self.groups: dict[tuple, dict] = {}
        self.fixtures: dict[str, bool] = {}
        self.checked: set[str] = set()

    def record(self, fixture: str, step: int, skipped: dict[str, tuple[str, ...]]) -> None:
        signature = tuple(skipped.items())
        if signature not in self.groups:
            checked = [name for name in self.ids if name not in skipped]
            self.checked.update(checked)
            self.groups[signature] = {
                "checked": checked,
                "skipped": {name: list(missing) for name, missing in skipped.items()},
                "fixtures": {},
            }
        group = self.groups[signature]
        group["fixtures"].setdefault(fixture, []).append(step)
        self.fixtures[fixture] = self.fixtures.get(fixture, False) or bool(group["checked"])

    def report(self) -> dict:
        return {
            "fixture_count": len(self.fixtures),
            "without_invariants": [name for name, checked in self.fixtures.items() if not checked],
            "never_checked": [name for name in self.ids if name not in self.checked],
            "groups": list(self.groups.values()),
        }


def check_invariants(
    spec: Spec,
    context: dict,
    label: str,
    *,
    coverage: InvariantCoverage | None = None,
    fixture: str = "",
    step: int = 0,
) -> list[Finding]:
    """Evaluate every applicable world invariant over one state; an empty result
    means all hold. A violation or an evaluation error is a model defect."""
    findings: list[Finding] = []
    skipped = {} if coverage is not None else None
    for inv in spec.invariants:
        plan = _fixture_invariant_plan(inv)
        if not plan.is_applicable(context):
            if skipped is not None:
                skipped[inv.id] = plan.missing_inputs(context)
            continue
        loc = f"invariant:{inv.id}"
        try:
            holds = plan.holds(context)
        except Exception as exc:
            findings.append(
                Finding(
                    Severity.ERROR, loc, f"evaluation error: {exc}", Code.INVARIANT_EVALUATION_ERROR
                )
            )
        else:
            if not holds:
                text = inv.label or _describe(inv.expression)
                findings.append(
                    Finding(Severity.ERROR, loc, f"{label} failed: {text}", Code.INVARIANT_VIOLATED)
                )
    if coverage is not None and skipped is not None:
        coverage.record(fixture, step, skipped)
    return findings
