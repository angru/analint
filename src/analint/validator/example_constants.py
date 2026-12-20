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
from analint.models.entity import Entity, Field, FieldDescriptor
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


type Defaults = dict[tuple[Symbol, str], tuple[Symbol, Site]]


def _index(modules: list[ModuleType], root: Path) -> tuple[dict[Symbol, _Binding], Defaults]:
    classes = []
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
                case ast.ClassDef(name=name):
                    source.imports.pop(name, None)
                    cls = vars(module).get(name)
                    if isinstance(cls, type) and issubclass(cls, Entity):
                        classes.append((source, stmt, cls))
                    continue
                case ast.FunctionDef(name=name):
                    value = stmt
                case _:
                    continue
            source.imports.pop(name, None)
            result[module.__name__, name] = _Binding(name, source, value, vars(module).get(name))
    defaults: Defaults = {}
    for source, declaration, cls in classes:
        entity = source.module.__name__, declaration.name
        for name, expr in _field_defaults(source, declaration, cls):
            if (key := source.ref(expr)) and (symbol := _constant(result, key)):
                defaults[entity, name] = symbol, (source.path, expr.lineno)
    return result, defaults


def _field_defaults(
    source: _Source, declaration: ast.ClassDef, cls: type
) -> Iterator[tuple[str, ast.expr]]:
    """Read annotated defaults without guessing what a custom field factory does."""
    for field in declaration.body:
        if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
            continue
        name, expr = field.target.id, field.value
        desc = vars(cls).get(name)
        if not isinstance(desc, FieldDescriptor) or type(desc.default) not in (int, float):
            continue
        if isinstance(expr, ast.Call):
            if (
                not isinstance(expr.func, ast.Name)
                or vars(source.module).get(expr.func.id) is not Field
            ):
                continue
            expr = (
                expr.args[0]
                if expr.args
                else next((k.value for k in expr.keywords if k.arg == "default"), None)
            )
        if isinstance(expr, ast.Name) and expr.id in vars(cls):
            continue  # A class-local name can shadow the module constant.
        if expr:
            yield name, expr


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


def _rule_operands(node: ast.AST) -> Iterator[tuple[ast.expr, ast.expr | None]]:
    """Numeric comparisons and direct values assigned by effects."""
    for term in ast.walk(node):
        if isinstance(term, ast.Compare):
            left = term.left
            for op, right in zip(term.ops, term.comparators, strict=True):
                if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                    yield left, right
                    yield right, left
                elif isinstance(op, (ast.Eq, ast.NotEq)):
                    # Match field selectors such as Calendar.day == FRIDAY.
                    # Bare parameter comparisons often select a domain member.
                    if isinstance(left, ast.Attribute):
                        yield right, left
                    if isinstance(right, ast.Attribute):
                        yield left, right
                left = right
        if (
            isinstance(term, ast.Call)
            and isinstance(term.func, ast.Name)
            and term.func.id in {"Set", "Add", "Subtract"}
            and len(term.args) == 2
        ):
            yield term.args[1], None


@dataclass(frozen=True, order=True)
class _Comparison:
    entity: Symbol
    field: str
    threshold: str
    default_site: Site


def _limits(
    index: dict[Symbol, _Binding], binding: _Binding, defaults: Defaults
) -> dict[tuple[Symbol, _Comparison | None], Site]:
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
                if kw.arg in {"pre", "post", "ensures", "where", "effect", "emits"}
            ]
            node = ast.List(elts=[*node.args, *parts], ctx=ast.Load())
        operands = dict(_rule_operands(node))
        references = {ref: sym for sym, ref in _references(source, node)}
        for ref, other in operands.items():
            if (
                isinstance(ref, ast.Attribute)
                and isinstance(other, ast.Attribute)
                and (entity := references.get(ref.value))
                and (entity, ref.attr) in defaults
                and references.get(other.value) == entity
                and ref.attr != other.attr
            ):
                symbol, site = defaults[entity, ref.attr]
                comparison = _Comparison(entity, other.attr, ref.attr, site)
                result.setdefault((symbol, comparison), (source.path, ref.lineno))
        for ref, sym in references.items():
            dep = index.get(sym)
            if not dep or isinstance(dep.value, (Action, Scenario, Flow)):
                continue
            if constant := _constant(index, sym):
                if ref in operands:
                    result.setdefault((constant, None), (source.path, ref.lineno))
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


def _default_samples(
    index: dict[Symbol, _Binding], source: _Source, node: ast.expr, symbol: Symbol, cmp: _Comparison
) -> set[Sample]:
    """Match only the other side of a field comparison in the same given instance."""
    row = {}
    if isinstance(node, ast.ListComp):
        for gen in node.generators:
            if isinstance(gen.target, ast.Name):
                row[gen.target.id] = gen.iter
            elif isinstance(gen.target, ast.Tuple) and isinstance(gen.iter, (ast.List, ast.Tuple)):
                for key, value in zip(gen.target.elts, gen.iter.elts, strict=False):
                    if isinstance(key, ast.Name):
                        row[key.id] = value
        node = node.elt
    if not isinstance(node, ast.Call):
        return set()
    given = next((kw.value for kw in node.keywords if kw.arg == "given"), None)
    if given is None:
        return set()

    def resolve(expr: ast.expr) -> ast.expr:
        return row.get(expr.id, expr) if isinstance(expr, ast.Name) else expr

    def preserves_default(expr: ast.expr) -> bool:
        # A conditional **mapping is safe only when both branches omit the
        # threshold or pass the very same binding. Never execute the condition.
        if isinstance(expr, ast.IfExp):
            return preserves_default(expr.body) and preserves_default(expr.orelse)
        if not isinstance(expr, ast.Dict):
            return False
        for key, value in zip(expr.keys, expr.values, strict=True):
            if not isinstance(key, ast.Constant):
                return False
            if key.value == cmp.threshold:
                ref = source.ref(resolve(value))
                if not ref or _constant(index, ref) != symbol:
                    return False
        return True

    samples: set[Sample] = set()
    for call in ast.walk(given):
        if not isinstance(call, ast.Call) or source.ref(call.func) != cmp.entity:
            continue
        if any(
            kw.arg == cmp.threshold or (kw.arg is None and not preserves_default(resolve(kw.value)))
            for kw in call.keywords
        ):
            continue
        for kw in call.keywords:
            if kw.arg == cmp.field:
                samples.update(_inputs(index, source, resolve(kw.value)).get(symbol, set()))
    return samples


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
    index, defaults = _index(modules, root)
    rules = {
        b.value.id: b
        for b in index.values()
        if isinstance(b.value, Action) and not b.value.family and isinstance(b.node, ast.Call)
    }
    limits: dict[Symbol, dict[tuple[Symbol, _Comparison | None], Site]] = {}
    matches: dict[Symbol, set[tuple[Symbol, str, int, Site, str, _Comparison | None]]] = (
        defaultdict(set)
    )
    for binding in index.values():
        for node, item in _examples(binding, selected, index):
            inputs = _inputs(index, binding.source, node)
            if not inputs:
                continue
            for owner in _owners(node, binding, item, rules, index):
                key = (owner.source.module.__name__, owner.name)
                if key not in limits:
                    limits[key] = _limits(index, owner, defaults)
                for symbol, comparison in limits[key]:
                    if symbol not in inputs:
                        continue
                    samples = (
                        inputs[symbol]
                        if comparison is None
                        else _default_samples(index, binding.source, node, symbol, comparison)
                    )
                    for base, offset, site in samples:
                        matches[symbol].add((key, base, offset, site, item.id, comparison))

    findings = []
    for symbol in sorted(matches):
        # The same constant may guard multiple actions. Only pair samples
        # belonging to the same action family or derived observation.
        uses = sorted(matches[symbol], key=lambda x: (x[:-1], x[-1] is not None, x[-1]))
        anchors = {}
        for owner, base, offset, site, example, comparison in uses:
            if base and offset == 0:
                anchors.setdefault((owner, base, comparison), (site, example))
        code = Code.SHARED_EXAMPLE_CONSTANT
        owner, _, _, (path, line), example, comparison = uses[0]
        advice = "Check for an independent example with a fixed value."
        for key, base, offset, (other_path, other_line), other, pair in uses:
            if offset and (key, base, pair) in anchors:
                owner, comparison = key, pair
                (path, line), example = anchors[key, base, pair]
                code = Code.SHARED_EXAMPLE_BOUNDARY
                neighbor = other if other != example else "the same example"
                advice = (
                    f"The sample at {offset:+d} in {neighbor} ({other_path}:{other_line}) "
                    "moves with it. Check both against fixed values."
                )
                break
        rule_path, rule_line = limits[owner][symbol, comparison]
        if comparison:
            path_default, line_default = comparison.default_site
            advice = (
                f"{comparison.entity[1]}.{comparison.threshold} defaults to {symbol[1]} "
                f"({path_default}:{line_default}) and is compared with {comparison.field}. "
                + advice
            )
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
