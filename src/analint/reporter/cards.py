"""Markdown action cards built from the same model and expressions as show."""

from collections import defaultdict
from pathlib import Path
from types import ModuleType
from typing import Any

from analint.models.action import Action
from analint.models.expr import Expr
from analint.models.param import _binding_owners
from analint.models.predicate import Predicate
from analint.models.root import Spec
from analint.models.scenario import Expect
from analint.query import _action_contract, _flows_for
from analint.validator.structural import ExpressionRenderer


def _names(modules: list[ModuleType]) -> dict[int, str]:
    """Qualify homonyms and choose one stable spelling for imported aliases."""
    bindings: dict[str, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    for module in modules:
        prefix = module.__name__
        if prefix.startswith("_analint_entry_") and module.__file__:
            prefix = Path(module.__file__).stem
        for key, value in vars(module).items():
            if isinstance(value, (Predicate, Expr)):
                bindings[key][id(value)].append(prefix)
    aliases: dict[int, list[str]] = defaultdict(list)
    for key, objects in bindings.items():
        for identity, sources in objects.items():
            aliases[identity].append(key if len(objects) == 1 else f"{min(sources)}.{key}")
    return {
        i: min(names, key=lambda n: ("." in n, n.startswith("_"), n))
        for i, names in aliases.items()
    }


class _CardRenderer(ExpressionRenderer):
    def __init__(self, modules: list[ModuleType], expand: set[str]) -> None:
        self.names = _names(modules)
        self.expand = expand
        self.opened: set[str] = set()
        self.references: dict[str, Predicate | Expr] = {}

    def _reference(self, value: Any) -> str | None:
        name = self.names.get(id(value))
        if not name:
            return None
        if name in self.expand:
            self.opened.add(name)
            return None
        self.references[name] = value
        label = getattr(value, "label", None)
        return f"{name} ({label})" if isinstance(label, str) and label else name

    def operand(self, op: Any) -> str:
        return self._reference(op) or super().operand(op)

    def predicate(self, pred: Predicate) -> str:
        return self._reference(pred) or super().predicate(pred)

    def definitions(self) -> list[str]:
        # Open each reference once. Rendering its body can discover further names.
        bodies: dict[str, str] = {}
        while self.references:
            name, expr = self.references.popitem()
            if name not in bodies:
                bodies[name] = (
                    super().predicate(expr)
                    if isinstance(expr, Predicate)
                    else super().operand(expr)
                )
        return [f"{name} = {body}" for name, body in sorted(bodies.items())]


def _code(text: str) -> str:
    text = " ".join(text.splitlines())
    fence = "`"
    while fence in text:
        fence += "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _card(spec: Spec, action: Action, variants: list[str], renderer: _CardRenderer) -> str:
    data = _action_contract(action, renderer)
    ids = set(variants) if action.params else {action.id}
    lines = [f"## {_code(action.id)}"]
    for text in (action.name, action.description):
        if text:
            lines.extend(["", " ".join(text.splitlines())])

    def section(title: str, items: list[str]) -> None:
        if items:
            lines.extend(["", f"**{title}**", ""])
            lines.extend(f"- {_code(item)}" for item in items)

    if action.params:
        params = []
        for param in action.params:
            domain = [
                v.__name__ if isinstance(v, type) else renderer.operand(v) for v in param.domain
            ]
            params.append(f"{param.name} in [{', '.join(domain)}]")
        section("Parameters", params)
        section("Where", [renderer.predicate(p) for p in action.where])
        section("Variants", sorted(variants))
    section("Allowed when", data["pre"])
    section("Exploration only", data["explore_pre"])
    section("Simultaneous effects", data["effect"])
    section("Postconditions", data["post"])
    section("Ensures", data["ensures"])
    section("Emits", data["emits"])
    section("Tags", data["tags"])
    for expected, title in ((Expect.PASS, "Expect acceptance"), (Expect.FAIL, "Expect refusal")):
        section(
            title,
            sorted(s.id for s in spec.scenarios if s.action.id in ids and s.expected == expected),
        )
    section("Flows", sorted(_flows_for(spec, ids)))
    return "\n".join(lines)


def action_cards(spec: Spec, modules: list[ModuleType], name: str | None, expand: list[str]) -> str:
    renderer = _CardRenderer(modules, set(expand))
    actions = spec._declared_actions
    if name is not None:
        actions = [a for a in spec.actions if a.id == name] or [a for a in actions if a.id == name]
        if not actions:
            raise ValueError(f"Unknown action or family '{name}'")
    owners = _binding_owners(spec._declared_actions)
    variants: dict[int, list[str]] = defaultdict(list)
    for action in spec.actions:
        if (owner := owners.get(id(action))) is not None:
            variants[id(owner)].append(action.id)
    blocks = [
        _card(spec, action, variants[id(action)], renderer)
        for action in sorted(actions, key=lambda a: a.id)
    ]
    if missing := renderer.expand - renderer.opened:
        raise ValueError("No visible expression to expand: " + ", ".join(sorted(missing)))
    if name is None and renderer.references:
        blocks.append(
            "## Named expressions\n\n" + "\n".join(f"- {_code(d)}" for d in renderer.definitions())
        )
    return "\n\n".join(blocks)
