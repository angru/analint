"""One-step mutual induction over accepted transitions, independently of exploration."""

from __future__ import annotations

from contextlib import suppress
from copyreg import dispatch_table
from enum import Enum, Flag
from time import monotonic
from typing import TYPE_CHECKING, Any

from analint.backends.fast.native import Unsupported
from analint.models.predicate import Not, Predicate
from analint.models.query import AlwaysHolds, Unreachable
from analint.models.root import Spec
from analint.models.scope import is_present
from analint.validator.explorer import build_canonical_initials, resolve_query_initials
from analint.validator.kernel import _has_plain_copy
from analint.validator.rule_checker import evaluate
from analint.validator.run_budget import bounded_deadline
from analint.validator.selection import Selection
from analint.validator.slicing import (
    PRESENT,
    Slice,
    SliceAnalysis,
    Var,
    _action_writes,
    _field_label,
    _pred_vars,
    _Unsliceable,
)

if TYPE_CHECKING:
    from analint.backends.fast.smt_relation import Frame, Relation

_STEP_MS = 5000
_TOTAL_SECONDS = 120


def _roots(spec: Spec, selection: Selection) -> tuple[list[dict], list[str], dict[str, range]]:
    canonical, error = build_canonical_initials(spec)
    if not canonical:
        raise Unsupported(error or "empty initial relation")
    roots = list(canonical)
    sources = [f"canonical root {n + 1}" for n in range(len(roots))]
    scopes: dict[str, range] = {}
    selected = {id(query) for query in selection.queries}
    for query in spec.queries:
        safety = id(query) in selected and isinstance(query, (AlwaysHolds, Unreachable))
        if not selection.invariants and not safety:
            continue
        indices = range(len(canonical))
        if query.given or query.given_any or query.initial is not None:
            extra, error = resolve_query_initials(
                query, spec, intern=False, canonical=(canonical, None)
            )
            if not extra:
                raise Unsupported(error or f"no roots for {query.id}")
            indices = range(len(roots), len(roots) + len(extra))
            roots.extend(extra)
            sources.extend(f"query:{query.id} root {n + 1}" for n in range(len(extra)))
        if safety:
            scopes[f"query:{query.id}"] = indices
    # Ordinary invariant checks include supplementary query starts.
    for inv in selection.invariants:
        scopes[f"invariant:{inv.id}"] = range(len(roots))
    return roots, sources, scopes


def _base_cases(
    goals: dict[str, Predicate],
    roots: list[dict],
    sources: list[str],
    scopes: dict[str, range],
    rows: dict[str, dict],
) -> dict[frozenset[str], list[str]]:
    """Group obligations by the lemmas true at every root in their scope."""
    excluded: list[set[str]] = [set() for _ in roots]
    for key, predicate in goals.items():
        for i, context in enumerate(roots):
            try:
                if evaluate(predicate, context):
                    continue
            except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as exc:
                if i in scopes[key]:
                    rows.setdefault(key, {"status": "unsupported", "reason": str(exc)})
            else:
                if i in scopes[key]:
                    rows.setdefault(
                        key,
                        {
                            "status": "not_proved",
                            "reason": f"false at {sources[i]}",
                            "root": sources[i],
                        },
                    )
            excluded[i].add(key)

    groups: dict[frozenset[str], list[str]] = {}
    eligible: dict[range, frozenset[str]] = {}
    for key, indices in scopes.items():
        if key in rows:
            continue
        if indices not in eligible:
            eligible[indices] = frozenset(goals).difference(*(excluded[i] for i in indices))
        groups.setdefault(eligible[indices], []).append(key)
    return groups


def _relation(
    analysis: SliceAnalysis, variables: set[Var], roots: list[dict], deadline: float
) -> Relation:
    from analint.backends.fast.smt_relation import Relation

    # Transitive writer closure only. Bounded exploration's frozen-field and
    # disable-only reductions do not apply to arbitrary induction states.
    needed: set[int] = set()
    pending = list(variables)
    while pending:
        for action in analysis.writers.get(pending.pop(), ()):
            if id(action) in needed:
                continue
            needed.add(id(action))
            reads = analysis.action_vars[id(action)] | analysis.lock_vars[id(action)]
            pending.extend(reads - variables)
            variables.update(reads)
    actions = tuple(a for a in analysis.spec.actions if id(a) in needed)
    piece = Slice(frozenset(variables), actions, ())
    relation = Relation(analysis, piece, roots, deadline, nonlinear=True)
    if len(relation.actions) != len(actions):
        raise Unsupported("a writer depends on inputs outside the state model")
    if any(issubclass(kind, Flag) for kind in relation.types.values()):
        # Iterating Flag omits zero and combined values, so ordinal bounds
        # would silently exclude valid states.
        raise Unsupported("SMT ordinal domains cannot represent flag combinations")
    # The induction domain must contain every root, including supplied values
    # whose Python type may differ from the field annotation.
    for root in roots:
        relation.check()
        for var, kind in relation.types.items():
            key, name = var
            if name == PRESENT or not is_present(root, key):
                continue
            value = getattr(root[key], name)
            field = relation.constraints[var]
            if type(value) is not kind or (field and field.violation(value)):
                raise Unsupported(f"initial value outside SMT domain for {_field_label(var)}")
    return relation


def _values(model: Any, frame: Frame, variables: set[Var]) -> dict:
    import z3

    result = {}
    for var in sorted(variables, key=_field_label):
        key, name = var
        if (
            name != PRESENT
            and (key, PRESENT) in frame.fields
            and not z3.is_true(model.eval(frame.present(key), model_completion=True))
        ):
            continue
        term = frame.fields[var]
        value = model.eval(term.value, model_completion=True)
        if term.kind is bool:
            decoded = z3.is_true(value)
        elif issubclass(term.kind, Enum):
            index = value.as_long()
            decoded = list(term.kind)[index].name if 0 <= index < len(term.kind) else None
        else:
            decoded = value.as_long()
        result[_field_label(var)] = decoded
    return result


def _prove(
    analysis: SliceAnalysis,
    roots: list[dict],
    goals: dict[str, Predicate],
    deadline: float,
    groups: dict[frozenset[str], list[str]],
    rows: dict[str, dict],
) -> None:
    needed = frozenset().union(*groups)
    properties = {k: p for k, p in goals.items() if k in needed}
    reads: dict[str, set[Var]] = {}
    for key, predicate in properties.items():
        reads[key] = set()
        _pred_vars(predicate, reads[key])
    rel = _relation(analysis, set().union(*reads.values()), roots, deadline)
    candidates = {
        key: (rel.pre.term(p).holds(), rel.post.term(p).holds()) for key, p in properties.items()
    }
    # The transition relation is independent of root values. Reuse a proof
    # only as a whole inductive conjunction whose entire base holds here.
    proofs: list[set[str]] = []
    for eligible in sorted(groups, key=len):
        known = set().union(*(proof for proof in proofs if proof <= eligible))
        local = {k: v for k, v in candidates.items() if k in eligible}
        result = _induct(analysis, rel, reads, local, known, deadline)
        proofs.append({k for k, row in result.items() if row["status"] == "proved"})
        for key in groups[eligible]:
            rows[key] = result[key]


def _isolate_unsupported(
    analysis: SliceAnalysis,
    roots: list[dict],
    goals: dict[str, Predicate],
    deadline: float,
    groups: dict[frozenset[str], list[str]],
    rows: dict[str, dict],
    scopes: dict[str, range],
) -> None:
    # Isolate unsupported fragments and foreign root layouts.
    for key in goals:
        if key in rows:
            continue
        own = [roots[i] for i in scopes[key]]
        try:
            _prove(analysis, own, goals, deadline, {frozenset([key]): [key]}, rows)
        except (Unsupported, _Unsliceable) as exc:
            rows[key] = {"status": "unsupported", "reason": str(exc)}

    # Proving alone can lose a necessary lemma. Retry unresolved goals
    # together with helpers whose translations succeeded.
    unsupported = {key for key, row in rows.items() if row["status"] == "unsupported"}
    for eligible, keys in groups.items():
        local = eligible - unsupported
        pending = [k for k in keys if rows[k]["status"] == "not_proved"]
        if not pending or len(local) < 2:
            continue
        indices = sorted({i for k in pending for i in scopes[k]})
        # Keep individual results if the layouts still prevent a shared translation.
        with suppress(Unsupported, _Unsliceable):
            _prove(analysis, [roots[i] for i in indices], goals, deadline, {local: pending}, rows)


def _induct(
    analysis: SliceAnalysis,
    rel: Relation,
    reads: dict[str, set[Var]],
    candidates: dict[str, tuple[Any, Any]],
    known: set[str],
    deadline: float,
) -> dict:
    import z3

    writers = [(_action_writes(a), a, edge) for a, edge in zip(rel.actions, rel.edges, strict=True)]
    result = {}
    # Houdini: a failed lemma may have hidden a counterexample to another.
    # Recheck the survivors until every conjunct is preserved by every writer.
    while candidates:
        solver = z3.Solver()
        solver.add(rel.domain, *(before for before, _ in candidates.values()))
        removed = set()
        for key, (_, after) in candidates.items():
            if key in known:
                continue
            for writes, action, edge in writers:
                if reads[key].isdisjoint(writes):
                    continue
                rel.check()
                solver.set(timeout=max(1, min(_STEP_MS, int(1000 * (deadline - monotonic())))))
                answer = solver.check(edge, z3.Not(after))
                if answer == z3.unsat:
                    continue
                removed.add(key)
                row = {"status": "not_proved", "action": action.id}
                if answer == z3.sat:
                    model = solver.model()
                    fields = (
                        reads[key]
                        | analysis.action_vars[id(action)]
                        | analysis.lock_vars[id(action)]
                    )
                    row.update(
                        reason="step may violate the property (reachability unknown)",
                        before=_values(model, rel.pre, fields),
                        after=_values(model, rel.post, fields),
                    )
                else:
                    row["reason"] = solver.reason_unknown()
                result[key] = row
                break
        if not removed:
            result.update({k: {"status": "proved"} for k in candidates})
            break
        for key in removed:
            del candidates[key]
    return result


def prove_safety(spec: Spec, selection: Selection) -> dict:
    goals = {f"invariant:{inv.id}": inv.expression for inv in selection.invariants}
    for query in selection.queries:
        if isinstance(query, (AlwaysHolds, Unreachable)):
            goals[f"query:{query.id}"] = (
                Not(query.predicate) if isinstance(query, Unreachable) else query.predicate
            )
    rows: dict[str, dict] = {}
    report = {"properties": rows}
    if not goals:
        return report
    deadline = bounded_deadline(monotonic() + _TOTAL_SECONDS)
    assert deadline is not None
    try:
        # Never change the caller's actions or the model used by ordinary checks.
        unbounded = spec.model_copy(
            update={
                "explore_states": [],
                "actions": [a.model_copy(update={"explore_pre": []}) for a in spec.actions],
            }
        )
        if any(not _has_plain_copy(cls) or cls in dispatch_table for cls in spec.entities):
            raise Unsupported("custom entity snapshot behaviour")
        roots, sources, scopes = _roots(unbounded, selection)
        report["roots"] = len(roots)
        analysis = SliceAnalysis(unbounded)
        if not analysis.sliceable:
            raise Unsupported("cannot establish the full writer set")
        groups = _base_cases(goals, roots, sources, scopes, rows)
        if groups:
            try:
                _prove(analysis, roots, goals, deadline, groups, rows)
            except (Unsupported, _Unsliceable):
                _isolate_unsupported(analysis, roots, goals, deadline, groups, rows, scopes)
    except (ImportError, Unsupported, TimeoutError) as exc:
        reason = "install analint[smt] to use Z3" if isinstance(exc, ImportError) else str(exc)
        for key in goals:
            if key in rows:
                continue
            rows[key] = (
                {"status": "not_proved", "reason": "induction time limit"}
                if isinstance(exc, TimeoutError)
                else {"status": "unsupported", "reason": reason}
            )
    return report
