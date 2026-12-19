"""Look for examples whose inputs or expectations can move with an action rule.

Use the loader's actual examples and actions to establish membership. Numeric
values alone cannot distinguish two constants, so join their source references
by module and binding, never by Python object identity or equal values.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
from itertools import product
from math import prod
from pathlib import Path
from types import ModuleType

from analint.models.action import Action
from analint.models.entity import Entity
from analint.models.flow import Flow, step_action
from analint.models.scenario import Scenario
from analint.reporter.base import Code, Finding, Severity

type Symbol = tuple[str, str]
type Site = tuple[str, int]


@dataclass
class _Source:
    module: ModuleType
    path: str
    imports: dict[str, Symbol]

    def ref(self, node: ast.AST) -> Symbol | None:
        if isinstance(node, ast.Name):
            return self.imports.get(node.id, (self.module.__name__, node.id))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            obj = vars(self.module).get(node.value.id)
            if isinstance(obj, ModuleType):
                return obj.__name__, node.attr
        return None


@dataclass
class _Binding:
    name: str
    source: _Source
    node: ast.expr | ast.FunctionDef
    value: object


def _index(modules: list[ModuleType], root: Path) -> dict[Symbol, _Binding]:
    result = {}
    for module in modules:
        filename = vars(module).get("__file__")
        if not isinstance(filename, str) or not filename.endswith(".py"):
            continue
        path = Path(filename)
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except (OSError, ValueError, SyntaxError, RecursionError):
            continue  # Source hints must not prevent checking a loaded model.
        source = _Source(
            module, str(path.relative_to(root) if path.is_relative_to(root) else path.name), {}
        )
        for stmt in tree.body:
            match stmt:
                case ast.ImportFrom(module=name, level=level, names=names) if name:
                    package = module.__spec__.parent if module.__spec__ else None
                    if level and not package:
                        continue
                    origin = resolve_name("." * level + name, package)
                    for alias in names:
                        source.imports[alias.asname or alias.name] = origin, alias.name
                    continue
                case ast.Assign(targets=[ast.Name(id=name)], value=value):
                    pass
                case ast.AnnAssign(target=ast.Name(id=name), value=value) if value:
                    pass
                case ast.FunctionDef(name=name):
                    value = stmt
                case _:
                    continue
            source.imports.pop(name, None)
            result[module.__name__, name] = _Binding(name, source, value, vars(module).get(name))
    return result


def _literal_number(node: ast.AST) -> bool:
    """Include arithmetic such as 22 * 60 without evaluating source or folding named inputs."""
    unary = (ast.UnaryOp, ast.UAdd, ast.USub)
    binary = (ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv)
    return all(
        isinstance(part, (unary, binary))
        or (isinstance(part, ast.Constant) and type(part.value) in (int, float))
        for part in ast.walk(node)
    )


def _constant(index: dict[Symbol, _Binding], key: Symbol) -> Symbol | None:
    """Resolve plain aliases to numeric constants, ignoring booleans and model expressions."""
    seen = set()
    while key in index and key not in seen:
        binding = index[key]
        if type(binding.value) not in (int, float):
            break
        node = binding.node
        if _literal_number(node):
            return key
        target = binding.source.ref(node)
        if target is None:
            break
        seen.add(key)
        key = target
    return None


def _references(source: _Source, node: ast.AST) -> Iterator[tuple[Symbol, ast.expr]]:
    # Ignore local parameters and comprehension targets rather than attributing
    # their reads to a module-level constant with the same spelling.
    local = {n.arg for n in ast.walk(node) if isinstance(n, ast.arg)}
    local.update(
        n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    )
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in local:
            continue
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in local:
            continue
        if isinstance(n, (ast.Name, ast.Attribute)) and (symbol := source.ref(n)):
            yield symbol, n


def _rule_operands(node: ast.AST) -> Iterator[ast.expr]:
    """Numeric comparisons and direct values assigned by effects."""
    for term in ast.walk(node):
        if isinstance(term, ast.Compare):
            left = term.left
            for op, right in zip(term.ops, term.comparators, strict=True):
                if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                    yield left
                    yield right
                elif isinstance(op, (ast.Eq, ast.NotEq)):
                    # Match field selectors such as Calendar.day == FRIDAY.
                    # Bare parameter comparisons often select a domain member.
                    if isinstance(left, ast.Attribute):
                        yield right
                    if isinstance(right, ast.Attribute):
                        yield left
                left = right
        if (
            isinstance(term, ast.Call)
            and isinstance(term.func, ast.Name)
            and term.func.id in {"Set", "Add", "Subtract"}
            and len(term.args) == 2
        ):
            yield term.args[1]


def _limits(index: dict[Symbol, _Binding], binding: _Binding) -> dict[Symbol, Site]:
    """Follow predicates and helper calls used in the action's checks."""
    result = {}
    seen = set()
    todo = [binding]
    while todo:
        current = todo.pop()
        source, node = current.source, current.node
        if isinstance(node, ast.Call) and isinstance(current.value, Action):
            # Action helpers can take a predicate or effect expression positionally.
            parts = [
                kw.value
                for kw in node.keywords
                if kw.arg in {"pre", "post", "ensures", "where", "effect"}
            ]
            node = ast.List(elts=[*node.args, *parts], ctx=ast.Load())
        operands = set(_rule_operands(node))
        for sym, ref in _references(source, node):
            dep = index.get(sym)
            if not dep or isinstance(dep.value, (Action, Scenario, Flow)):
                continue
            if constant := _constant(index, sym):
                if ref in operands:
                    result.setdefault(constant, (source.path, ref.lineno))
            elif sym not in seen:
                seen.add(sym)
                todo.append(dep)
    return result


def _examples(
    binding: _Binding, selected: set[int], index: dict[Symbol, _Binding]
) -> Iterator[tuple[ast.expr, Scenario | Flow]]:
    value, node = binding.value, binding.node
    if isinstance(node, ast.FunctionDef):
        return
    if isinstance(value, (Scenario, Flow)) and id(value) in selected:
        yield node, value
    elif type(value) is list or type(value) is tuple:
        if isinstance(node, (ast.List, ast.Tuple)) and len(value) == len(node.elts):
            for expr, example in zip(node.elts, value, strict=True):
                if isinstance(example, (Scenario, Flow)) and id(example) in selected:
                    yield expr, example
        elif isinstance(node, ast.ListComp) and value:
            # Match rows only when the literal tables describe the entire
            # product in execution order. Skip filters and dynamic iterables.
            tables = []
            for gen in node.generators:
                table = gen.iter
                if isinstance(table, ast.Name):
                    dep = index.get((binding.source.module.__name__, table.id))
                    if dep and isinstance(dep.node, (ast.List, ast.Tuple)):
                        table = dep.node
                if (
                    gen.ifs
                    or not isinstance(table, (ast.List, ast.Tuple))
                    or any(isinstance(row, ast.Starred) for row in table.elts)
                ):
                    return
                tables.append(table.elts)
            if prod(map(len, tables)) != len(value):
                return
            for rows, item in zip(product(*tables), value, strict=True):
                if isinstance(item, (Scenario, Flow)) and id(item) in selected:
                    generators = [
                        ast.comprehension(target=gen.target, iter=row, ifs=[], is_async=0)
                        for gen, row in zip(node.generators, rows, strict=True)
                    ]
                    yield ast.ListComp(elt=node.elt, generators=generators), item


def _example_data(node: ast.expr) -> ast.expr:
    if isinstance(node, ast.ListComp):
        return ast.ListComp(elt=_example_data(node.elt), generators=node.generators)
    if isinstance(node, ast.Call) and any(
        k.arg in {"given", "then", "steps"} for k in node.keywords
    ):
        return ast.List(
            elts=[k.value for k in node.keywords if k.arg in {"given", "steps", "action", "then"}],
            ctx=ast.Load(),
        )
    return node


# A sample carries its common expression and a unit step, if recognizable.
# An unknown base still counts as a reference, but cannot form a pair.
type Sample = tuple[str, int, Site]


def _sample(origin: _Source, ref: ast.expr, parents: dict[ast.AST, ast.AST]) -> Sample:
    """Pair X with X +/- 1, including (X - reserve) and (X - reserve) - 1."""
    site = (origin.path, ref.lineno)
    expr = ref
    while isinstance(parent := parents.get(expr), ast.BinOp):
        if parent.left is not expr or not isinstance(parent.op, (ast.Add, ast.Sub)):
            return "", 0, site
        expr = parent
    offset = 0
    if (
        isinstance(expr, ast.BinOp)
        and isinstance(expr.right, ast.Constant)
        and type(expr.right.value) is int
        and expr.right.value == 1
    ):
        offset = 1 if isinstance(expr.op, ast.Add) else -1
        expr = expr.left
    # Match simple aliases by resolved symbol. For compound bases also require
    # the same local expression, so unrelated operands do not match across modules.
    base = "X" if expr is ref else f"{origin.module.__name__}:{ast.dump(expr)}"
    return base, offset, site


def _inputs(
    index: dict[Symbol, _Binding], source: _Source, node: ast.expr
) -> dict[Symbol, set[Sample]]:
    """Follow fixture data, without treating the internals of predicates as inputs."""
    result: dict[Symbol, set[Sample]] = defaultdict(set)
    todo = [(source, _example_data(node))]
    seen = set()
    while todo:
        origin, expr = todo.pop()
        parents = {
            child: parent for parent in ast.walk(expr) for child in ast.iter_child_nodes(parent)
        }
        for key, ref in _references(origin, expr):
            parent = parents.get(ref)
            if (
                key in seen
                or key not in index
                or (isinstance(parent, ast.BinOp) and not isinstance(parent.op, (ast.Add, ast.Sub)))
            ):
                continue
            dep = index[key]
            if constant := _constant(index, key):
                result[constant].add(_sample(origin, ref, parents))
            elif isinstance(dep.node, (ast.List, ast.Tuple, ast.Dict, ast.Name, ast.BinOp)) or (
                isinstance(dep.node, ast.Call)
                and isinstance(dep.value, (Entity, list, tuple, dict))
            ):
                seen.add(key)
                todo.append((dep.source, dep.node))
    return result


def _owners(
    node: ast.expr,
    binding: _Binding,
    item: Scenario | Flow,
    rules: dict[str, _Binding],
    index: dict[Symbol, _Binding],
) -> Iterator[_Binding]:
    actions = set()
    steps = [item.action] if isinstance(item, Scenario) else item.steps
    for step in steps:
        action = step_action(step)
        if action is not None:
            actions.add(action.family or action.id)
    for name in actions & rules.keys():
        yield rules[name]
    # Some boundaries are evaluated only in derived observations in then/Assert.
    for term in ast.walk(node):
        if isinstance(term, ast.keyword) and term.arg == "then":
            assertions = term.value
        elif (
            isinstance(term, ast.Call)
            and isinstance(term.func, ast.Name)
            and term.func.id == "Assert"
        ):
            assertions = term
        else:
            continue
        for call in ast.walk(assertions):
            if (
                isinstance(call, ast.Call)
                and (ref := binding.source.ref(call.func))
                and ref in index
                and isinstance(index[ref].node, ast.FunctionDef)
            ):
                yield index[ref]


def example_findings(
    modules: list[ModuleType], root: Path, examples: Iterable[Scenario | Flow]
) -> list[Finding]:
    selected = {id(example) for example in examples}
    if not selected or not modules:
        return []
    index = _index(modules, root)
    rules = {
        b.value.id: b
        for b in index.values()
        if isinstance(b.value, Action) and not b.value.family and isinstance(b.node, ast.Call)
    }
    limits: dict[Symbol, dict[Symbol, Site]] = {}
    matches: dict[Symbol, set[tuple[Symbol, str, int, Site, str]]] = defaultdict(set)
    for binding in index.values():
        for node, item in _examples(binding, selected, index):
            inputs = _inputs(index, binding.source, node)
            if not inputs:
                continue
            for owner in _owners(node, binding, item, rules, index):
                key = (owner.source.module.__name__, owner.name)
                if key not in limits:
                    limits[key] = _limits(index, owner)
                for symbol in inputs.keys() & limits[key].keys():
                    for base, offset, site in inputs[symbol]:
                        matches[symbol].add((key, base, offset, site, item.id))

    findings = []
    for symbol in sorted(matches):
        # The same constant may guard multiple actions. Only pair samples
        # belonging to the same action family or derived observation.
        uses = sorted(matches[symbol])
        anchors = {}
        for owner, base, offset, site, example in uses:
            if base and offset == 0:
                anchors.setdefault((owner, base), (site, example))
        code = Code.SHARED_EXAMPLE_CONSTANT
        owner, _, _, (path, line), example = uses[0]
        advice = "Check for an independent example with a fixed value."
        for key, base, offset, (other_path, other_line), other in uses:
            if offset and (key, base) in anchors:
                owner = key
                (path, line), example = anchors[key, base]
                code = Code.SHARED_EXAMPLE_BOUNDARY
                neighbor = other if other != example else "the same example"
                advice = (
                    f"The sample at {offset:+d} in {neighbor} ({other_path}:{other_line}) "
                    "moves with it. Check both against fixed values."
                )
                break
        rule_path, rule_line = limits[owner][symbol]
        findings.append(
            Finding(
                Severity.INFO,
                f"{path}:{line}",
                f"{symbol[1]} is shared by {example} and {owner[1]} ({rule_path}:{rule_line}). "
                + advice,
                code,
            )
        )
    return findings
