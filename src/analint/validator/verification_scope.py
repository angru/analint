"""Dependency closure and diagnostic ownership for explicit check selections.

Selected queries and invariants explore only their own slices (or the whole
model with ``--no-slice`` or ``DeadActions``). Invariants never prune other
checks, so selected queries never pull in supporting invariants.
"""

from __future__ import annotations

from collections.abc import Iterable

from analint.models.action import Action
from analint.models.root import Query, Spec
from analint.reporter.base import Code, Finding, ValidationResult
from analint.validator.explorer import Exploration, state_key
from analint.validator.selection import Selection
from analint.validator.slicing import Slice, SliceAnalysis


def _locations(name: str, piece: Slice) -> set[str]:
    # Invariants are checks, never constraints or dependencies of other checks.
    return {name} | {f"action:{a.id}" for a in piece.actions}


def _root_key(initials: list[dict]) -> tuple:
    return tuple(dict.fromkeys(state_key(ctx) for ctx in initials))


class VerificationScope:
    def __init__(
        self,
        spec: Spec,
        selection: Selection,
        canonical_initials: list[dict] | None,
        *,
        sliced: bool,
        planner: SliceAnalysis | None,
    ) -> None:
        self.spec = spec
        self.sliced = sliced
        self.selection = selection
        self.planner = planner or SliceAnalysis(spec)
        self.pieces = {
            f"invariant:{inv.id}": self.planner.invariant_slice(
                inv, canonical_initials if sliced else None
            )
            for inv in selection.invariants
        }
        self.invariants = {f"invariant:{inv.id}": inv for inv in selection.invariants}
        self.known = {f"action:{a.id}" for a in spec.actions} | {
            f"invariant:{inv.id}" for inv in spec.invariants
        }
        self.routes: dict[tuple, set[str]] = {}

    def plan_query(self, query: Query, initials: list[dict] | None) -> None:
        self.pieces[f"query:{query.id}"] = self.planner.query_slice(
            query, initials, reduce_modes=self.sliced
        )

    def actions_for(self, checks: Iterable[str]) -> tuple[Action, ...]:
        targets = {id(action) for name in checks for action in self.pieces[name].actions}
        return tuple(action for action in self.spec.actions if id(action) in targets)

    def describe_dependencies(self) -> None:
        selection = self.selection
        scope = selection.scope
        assert scope is not None
        scope["dependencies"] = {
            name: {
                "actions": [a.id for a in piece.actions],
                "invariants": [] if name.startswith("query:") else [i.id for i in piece.invariants],
                "whole_model": piece.vars is None,
            }
            for name, piece in self.pieces.items()
        }

    def register(self, initials: list[dict] | None, checks: list[str]) -> None:
        if initials is None:
            return
        root_key = _root_key(initials)
        # Budgets limit search, not behavior. A real defect found at the same
        # roots also belongs to a selected check with a smaller search budget.
        allowed = self.routes.setdefault(root_key, set())
        for name in checks:
            inv = self.invariants.get(name)
            piece = (
                self.planner.invariant_slice(inv, initials)
                if self.sliced and inv is not None
                else self.pieces[name]
            )
            allowed.update(_locations(name, piece))

    def collect(
        self,
        result: ValidationResult,
        cache: dict,
        analysis: SliceAnalysis | None,
        *,
        checked_invariant_roots: list[list[dict]],
    ) -> None:
        runs = [(key, exp) for key, exp in cache.items()]
        covered = {a.id for a in self.spec.actions} if runs else set()
        if analysis is not None:
            for (roots, budget), entries in (
                *analysis.explored.items(),
                *analysis.symbolic.items(),
                *analysis.reused_diagnostics.items(),
            ):
                for piece, exp in entries:
                    runs.append(((tuple(dict.fromkeys(roots)), budget), exp))
                    covered.update(a.id for a in piece.actions)
        seen: dict[int, Exploration] = {}
        if analysis is not None:
            for proofs in analysis.projected_coverage.values():
                for action in self.spec.actions:
                    proof = proofs.get(id(action))
                    if proof is not None:
                        _, exp = proof
                        covered.add(action.id)
                        seen[id(exp)] = exp
        scoped: dict[tuple, Finding] = {}
        model: dict[tuple, Finding] = {}
        excluded: dict[str, str] = {}
        selected_excluded: dict[str, str] = {}
        checked_roots = {frozenset(_root_key(initials)) for initials in checked_invariant_roots}
        for key, exp in runs:
            seen[id(exp)] = exp
            invariants_reported = frozenset(key[0]) in checked_roots
            allowed = self.routes.get(key[0])
            for finding in exp.findings:
                if invariants_reported and finding.code in (
                    Code.INVARIANT_VIOLATED,
                    Code.INVARIANT_EVALUATION_ERROR,
                ):
                    continue
                identity = (finding.code, finding.severity, finding.location, finding.message)
                target = (
                    model
                    if allowed is not None
                    and finding.location in self.known
                    and finding.location not in allowed
                    else scoped
                )
                target[identity] = finding
            excluded.update(exp.excluded)
            selected_excluded.update(
                {
                    aid: why
                    for aid, why in exp.excluded.items()
                    if allowed is None or f"action:{aid}" in allowed
                }
            )
        # TLC only asserts defects in this check's dependency actions. A found
        # defect blocks the selected run even if TLC could not decide its target.
        for check in [*result.query_results, *result.invariant_results]:
            for finding in check.findings:
                if finding.code == Code.TLC_TRANSITION_DEFECT:
                    scoped[(finding.code, finding.severity, finding.location, finding.message)] = (
                        finding
                    )
        result.exploration_findings.extend(scoped.values())
        result.model_findings = [f for key, f in model.items() if key not in scoped]
        result.model_coverage = {
            "scope": (
                "selected_slices_from_verification_roots"
                if self.sliced
                else "actions_from_verification_roots"
            ),
            "root_sets": len(self.routes),
            "explorations": len(seen),
            "states_explored": sum(exp.state_count for exp in seen.values()),
            "capped_explorations": sum(exp.capped for exp in seen.values()),
            "excluded_actions": excluded,
            "invariant_proofs": "selected_only",
        }
        assert result.selection is not None
        # Excluded event-payload actions were never explored.
        covered.difference_update(excluded)
        result.selection["excluded_actions"] = selected_excluded
        result.selection["covered_actions"] = [a.id for a in self.spec.actions if a.id in covered]
        result.selection["unassessed_actions"] = [
            a.id for a in self.spec.actions if a.id not in covered
        ]
