"""Bounded Reachable witnesses for a single integer counter, using Z3 on PATH."""

from __future__ import annotations

import re
from shutil import which
from subprocess import CalledProcessError, TimeoutExpired, run
from time import monotonic, perf_counter

from analint.models.effect import Add
from analint.models.entity import FieldDescriptor, all_fields
from analint.models.predicate import Predicate, _Eq, _Gt, _Gte, _Lt, _Lte, _Ne
from analint.models.query import Reachable
from analint.models.root import Query
from analint.reporter.base import Code, Finding, QueryResult, Severity
from analint.validator.engine_routes import Route
from analint.validator.exploration_limits import step_explored
from analint.validator.explorer import _trace_str, state_key
from analint.validator.kernel import Outcome
from analint.validator.rule_checker import evaluate
from analint.validator.slicing import SliceAnalysis
from analint.validator.structural import _describe

from .native import Unsupported

_OPERATORS = {_Eq: "=", _Ne: "distinct", _Gt: ">", _Gte: ">=", _Lt: "<", _Lte: "<="}


def _integer(value: int) -> str:
    return str(value) if value >= 0 else f"(- {-value})"


def _comparison(predicate: Predicate, field: FieldDescriptor, variable: str) -> str:
    operator = _OPERATORS.get(type(predicate))
    if operator is None or not isinstance(predicate, tuple(_OPERATORS)):
        raise Unsupported("SMT-BMC requires simple integer comparisons")
    left, right = predicate.left, predicate.right
    if left is field and type(right) is int:
        return f"({operator} {variable} {_integer(right)})"
    if right is field and type(left) is int:
        return f"({operator} {_integer(left)} {variable})"
    raise Unsupported("SMT-BMC comparisons require the counter and an integer literal")


def _search(
    query: Query, analysis: SliceAnalysis, initials: list[dict], max_depth: int, deadline: float
) -> tuple[QueryResult | None, str, str | None]:
    if not isinstance(query, Reachable) or type(query.predicate) is not _Eq or len(initials) != 1:
        raise Unsupported("SMT-BMC requires one Reachable root and an equality goal")
    goal = query.predicate
    field = goal.left if isinstance(goal.left, FieldDescriptor) else goal.right
    if not isinstance(field, FieldDescriptor):
        raise Unsupported("SMT-BMC requires a singleton integer field")
    root = initials[0]
    piece = analysis.query_slice(query, initials, reasons=analysis.explain(query))
    spec = analysis.sliced_spec(piece)
    variables = piece.vars
    if variables is None:
        variables = frozenset((cls, name) for cls in spec.entities for name in all_fields(cls))
    bounds = field.spec
    value = getattr(root.get(field.entity_cls), field.field_name, None)
    if (
        variables != {(field.entity_cls, field.field_name)}
        or type(value) is not int
        or bounds is None
        or type(bounds.ge) is not int
        or type(bounds.le) is not int
        or bounds.gt is not None
        or bounds.lt is not None
        or bounds.saturate
        or bounds.values is not None
        or field.lifecycle is not None
        or spec.explore_states
        or spec.scopes
    ):
        raise Unsupported("SMT-BMC requires a single integer counter with hard bounds")

    increments = []
    for action in spec.actions:
        if action.post or action.ensures or action.emits or action.explore_pre:
            raise Unsupported(
                f"SMT-BMC does not support additional checks or events on {action.id}"
            )
        if len(action.effect) != 1 or not isinstance(action.effect[0], Add):
            raise Unsupported(f"SMT-BMC requires one constant addition on {action.id}")
        effect = action.effect[0]
        if effect.field is not field or type(effect.amount) is not int:
            raise Unsupported(f"SMT-BMC requires one constant addition on {action.id}")
        increments.append(_integer(effect.amount))
        for predicate in action.pre:
            _comparison(predicate, field, "b0")

    solver = which("z3")
    if solver is None:
        return None, "unavailable", "Z3 executable not found on PATH"

    def ask(formula: str) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return run(
            [solver, "-in", "-smt2"],
            input=formula,
            text=True,
            capture_output=True,
            timeout=remaining,
            check=True,
        ).stdout.strip()

    lines = ["(set-logic QF_LIA)", "(set-option :produce-models true)"]
    for depth in range(max_depth + 1):
        variable = f"b{depth}"
        lines.append(f"(declare-const {variable} Int)")
        lines.append(f"(assert (<= {_integer(bounds.ge)} {variable} {_integer(bounds.le)}))")
        if depth == 0:
            lines.append(f"(assert (= b0 {_integer(value)}))")
        else:
            previous = f"b{depth - 1}"
            choice = f"a{depth - 1}"
            lines.append(f"(declare-const {choice} Int)")
            edges = []
            for index, (action, amount) in enumerate(zip(spec.actions, increments, strict=True)):
                guards = [_comparison(p, field, previous) for p in action.pre]
                terms = [
                    f"(= {choice} {index})",
                    *guards,
                    f"(= {variable} (+ {previous} {amount}))",
                ]
                edges.append(f"(and {' '.join(terms)})")
            lines.append(f"(assert (or {' '.join(edges)}))")
        formula = "\n".join(
            [*lines, f"(assert {_comparison(goal, field, variable)})", "(check-sat)\n"]
        )
        answer = ask(formula)
        if answer == "unsat":
            if not spec.actions:
                break
            continue
        if answer != "sat":
            return None, "inconclusive", "Z3 returned no satisfiability decision"

        choices = {}
        if depth:
            names = " ".join(f"a{i}" for i in range(depth))
            model = ask(formula + f"(get-value ({names}))\n")
            pairs = re.findall(r"\(a(\d+)\s+(\d+)\)", model)
            choices = {int(index): int(choice) for index, choice in pairs}
            if (
                not model.startswith("sat\n")
                or len(pairs) != depth
                or choices.keys() != set(range(depth))
                or any(choice >= len(spec.actions) for choice in choices.values())
            ):
                return None, "inconclusive", "Z3 did not return a valid action sequence"

        context = root
        trace = []
        visited = {state_key(root)}
        for index in range(depth):
            if monotonic() >= deadline:
                raise TimeoutError
            action = spec.actions[choices[index]]
            edge = step_explored(spec, action, context)
            if edge.outcome is not Outcome.ACCEPTED or edge.post_context is None or edge.findings:
                return None, "replay_failed", f"kernel did not accept {action.id}"
            context = edge.post_context
            trace.append(action.id)
            visited.add(state_key(context))
        if not evaluate(goal, context):
            return None, "replay_failed", "replayed path did not reach the goal"

        label = query.label or _describe(goal)
        finding = Finding(
            Severity.INFO,
            f"query:{query.id}",
            f"'{label}' reachable: {_trace_str(trace)}",
            Code.WITNESS,
        )
        result = QueryResult(
            query.id,
            "Reachable",
            findings=[finding],
            states_explored=len(visited),
            trace=trace,
            witness_key=state_key(context),
            slice=piece.summary(),
        )
        return result, "decided", None

    return None, "limit_reached", "no witness within the SMT-BMC depth limit"


def attempt(
    route: Route,
    query: Query | None,
    analysis: SliceAnalysis | None,
    initials: list[dict] | None,
) -> QueryResult | None:
    started = perf_counter()
    timeout = 0.5 if route.preference.engine == "auto" else route.preference.timeout_seconds or 2.0
    max_depth = route.preference.max_depth or 24
    deadline = monotonic() + timeout
    result = None
    try:
        if query is None or analysis is None or initials is None:
            raise Unsupported("SMT-BMC supports only Reachable queries")
        result, outcome, reason = _search(query, analysis, initials, max_depth, deadline)
    except Unsupported as exc:
        outcome, reason = "unsupported", str(exc)
    except (TimeoutError, TimeoutExpired):
        outcome, reason = "limit_reached", "SMT-BMC search timed out"
    except OSError as exc:
        outcome, reason = "unavailable", f"could not run Z3: {exc}"
    except CalledProcessError:
        outcome, reason = "inconclusive", "Z3 exited with an error"
    route.record(
        "smt-bmc",
        outcome,
        reason,
        (perf_counter() - started) * 1000,
        {"timeout_seconds": timeout, "max_depth": max_depth},
    )
    if result is not None:
        route.finish(result)
    return result
