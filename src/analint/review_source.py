"""Compare complete syntax, allowing literal display metadata on DSL constructors."""

from __future__ import annotations

import ast
from difflib import SequenceMatcher
from pathlib import Path
from types import ModuleType
from typing import Any


def normalize(tree: ast.Module, calls: dict, observed: set[str]) -> ast.Module:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            site = (node.lineno, node.end_lineno, node.col_offset, node.end_col_offset)
            fields = {arg for arg, name in calls.get(site, ()) if name not in observed}
            if not any(isinstance(arg, ast.Starred) for arg in node.args):
                for i, arg in enumerate(node.args):
                    if i in fields and isinstance(arg, ast.Constant) and type(arg.value) is str:
                        arg.value = ""
            node.keywords = [
                kw
                for kw in node.keywords
                if not (
                    kw.arg in fields
                    and isinstance(kw.value, ast.Constant)
                    and type(kw.value.value) is str
                )
            ]
    return tree


def sources(
    root: Path,
    modules: list[ModuleType],
    loaded: dict[Path, bytes],
    calls: dict,
) -> tuple[dict, list[str]]:
    reasons = []
    trees = {}
    verified = set()
    for module in modules:
        source = Path(module.__file__ or "")
        if (
            source.suffix != ".py"
            or not source.is_relative_to(root)
            or source.resolve() != source
            or source not in loaded
            or getattr(getattr(module, "__spec__", None), "origin", None) != str(source)
        ):
            reasons.append(f"Unverified origin: {module.__name__}")
            continue
        path = str(source.relative_to(root))
        if source in verified:
            reasons.append(f"Multiple module identities for {path}")
        verified.add(source)
        try:
            if source.read_bytes() != loaded[source]:
                reasons.append(f"Source changed during loading or checking: {path}")
            name = module.__name__ if not module.__name__.startswith("_analint_entry_") else path
            trees[path] = (name, ast.parse(loaded[source]), calls.get(str(source), {}))
        except (OSError, SyntaxError, UnicodeError) as exc:
            reasons.append(f"Cannot inspect {path}: {exc}")
    for source in loaded.keys() - verified:
        reasons.append(f"Unverified loaded module: {source.relative_to(root)}")
    # Display text the project itself reads by attribute stays part of the comparison.
    observed = {
        node.attr
        for _, tree, _ in trees.values()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
    }
    result = {
        path: (name, normalize(tree, sites, observed))
        for path, (name, tree, sites) in trees.items()
    }
    return result, sorted(reasons)


def changed_lines(before: tuple | None, after: tuple | None) -> list[str]:
    """Report original line numbers for changed syntax (base for removals)."""
    if before is None or after is None or before[0] != after[0]:
        return ["1 (base)" if after is None else "1"]
    lines = set()

    def compare(a: Any, b: Any, line: int = 1) -> None:
        if isinstance(a, ast.AST) and isinstance(b, ast.AST):
            if ast.dump(a) == ast.dump(b):
                return
            line = getattr(b, "lineno", line)
            if type(a) is type(b):
                for field in a._fields:
                    compare(getattr(a, field), getattr(b, field), line)
                return
        elif isinstance(a, list) and isinstance(b, list):

            def key(item: Any) -> str:
                return ast.dump(item) if isinstance(item, ast.AST) else repr(item)

            for op, i, j, k, end in SequenceMatcher(
                None, list(map(key, a)), list(map(key, b)), autojunk=False
            ).get_opcodes():
                if op != "equal":
                    for x, y in zip(a[i:j], b[k:end], strict=False):
                        compare(x, y, line)
                    paired = min(j - i, end - k)
                    for items, base in ((a[i + paired : j], True), (b[k + paired : end], False)):
                        for item in items:
                            lines.add((getattr(item, "lineno", line), base))
            return
        elif type(a) is type(b) and a == b:
            return
        lines.add((getattr(b or a, "lineno", line), False))

    compare(before[1], after[1])
    return [f"{line} (base)" if base else str(line) for line, base in sorted(lines)]
