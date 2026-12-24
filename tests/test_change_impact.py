"""Git comparisons inspect source without importing either revision."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.impact import impact


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=repo,
        text=True,
    ).strip()


@pytest.fixture
def spec(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    package = tmp_path / "book"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "spec.py").write_text(
        "from .actions import stop, close\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('executed').touch()\n"
        "model = Spec(actions=[stop, close])\n"
    )
    (package / "domain.py").write_text("LIMIT = 5\nthreshold = margin // LIMIT\n")
    (package / "actions.py").write_text(
        "from .domain import threshold as guard\n"
        "from . import domain as rules\n"
        "stop = Action(pre=guard)\n"
        "close = Action(pre=rules.threshold)\n"
        "old = False\n"
    )
    _git(tmp_path, "add", "book")
    _git(tmp_path, "commit", "-m", "baseline", "--no-gpg-sign")
    return package


def _cli(path, base="main", code=0):
    result = CliRunner().invoke(app, ["impact", "--base", base, "-p", str(path)])
    assert result.exit_code == code, result.output
    return json.loads(result.output)


def test_one_sided_edit_and_unchanged_peer(spec):
    actions = spec / "actions.py"
    source = actions.read_text().replace("pre=guard", "pre=0").replace("old =", "new =")
    actions.write_text(source)
    (spec / "unrelated.py").write_text("invalid(")
    (spec / ".venv").mkdir()
    (spec / ".venv" / "other.py").write_text("invalid(")
    report = _cli(spec)
    assert report["schema"] == "analint.impact/v1"
    assert report["scope"] == "python_source"
    assert report["limitations"]
    assert report["base"] == _git(spec, "rev-parse", "HEAD")
    assert report["entry"] == "book/spec.py"
    assert report["added"] == ["book/actions.py:new"]
    assert report["removed"] == ["book/actions.py:old"]
    assert report["changed"] == ["book/actions.py:stop"]
    edge = {"consumer": "book/actions.py:stop", "target": "book/domain.py:threshold"}
    assert report["lost_references"] == [edge]
    assert report["review"] == [{**edge, "unchanged_peers": ["book/actions.py:close"]}]
    assert actions.read_text() == source
    assert not (spec / "executed").exists()


def test_shared_change_flows_through_relative_aliases(spec):
    (spec / "domain.py").write_text("LIMIT = 4\nthreshold = margin//LIMIT  # same AST\n")
    _git(spec, "add", "domain.py")
    report = _cli(spec / "spec.py")
    assert report["changed"] == ["book/domain.py:LIMIT"]
    assert report["review"] == report["lost_references"] == []
    assert report["affected"] == [
        {"consumer": "book/domain.py:threshold", "via": "book/domain.py:LIMIT"},
        {"consumer": "book/actions.py:close", "via": "book/domain.py:threshold"},
        {"consumer": "book/actions.py:stop", "via": "book/domain.py:threshold"},
        {"consumer": "book/spec.py:model", "via": "book/actions.py:close"},
    ]


def test_field_rule_source_evidence(spec):
    domain = spec / "domain.py"
    source = """\
import analint as model
from analint import Entity as Record, Field as Rule, Lifecycle as Cycle
from .limits import LIMIT as CAP
from . import limits as settings

class Ticket(Record):
    count: int = Rule(0, gt=-1, le=CAP, values=settings.VALUES)
    rate: int = Rule(0, ge=0, lt=6, saturate="low")
    optional: int
    phase: str = Cycle("open", {"open": ["hold", "done"]}, ["done"])
    opaque: int = Rule(**options(1))
    waiting: str = Cycle("open", transitions={**make_edges(1)})
    obsolete: str = ""
    forwarded: int = Rule(le=ALIAS)

ALIAS = CAP
class Notice(model.Event):
    code: int = 0

class Derived(Ticket):
    inherited: int = 1

START: int = 1
OPTIONS = {"le": 2}
class Local(Record):
    amount: int = Rule(START, **OPTIONS)
"""
    domain.write_text(source)
    # Keep the existing spec import closure, but avoid relying on runnable sources.
    (spec / "actions.py").write_text("from .domain import Ticket\nstop = close = Ticket\n")
    limits = spec / "limits.py"
    limits.write_text("LIMIT = 2\nVALUES = [0, 1, 2]\n")
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "field rules", "--no-gpg-sign")
    limits.write_text("LIMIT = 3\nVALUES = [0, 1, 2, 3]\n")
    domain.write_text(
        source.replace("gt=-1, ", "")
        .replace('Rule(0, ge=0, lt=6, saturate="low")', "Rule(default=1, ge=-1, lt=7)")
        .replace("optional: int", "optional: int | None = None")
        .replace(
            'Cycle("open", {"open": ["hold", "done"]}, ["done"])',
            'Cycle("hold", {"open": ["done"], "hold": ["done"]}, [])',
        )
        .replace("options(1)", "options(2)")
        .replace("make_edges(1)", "make_edges(2)")
        .replace('obsolete: str = ""', 'replacement: str = "new"')
        .replace("code: int = 0", "code: int = 1")
        .replace("inherited: int = 1", "inherited: int = 2")
        .replace("START: int = 1", "START: int = 2")
        .replace('OPTIONS = {"le": 2}', 'OPTIONS = {"le": 3}')
    )

    def evidence(expression, line):
        return {"expression": expression, "line": line}

    def row(field, component, classification, before, after, *, cls="Ticket", **definitions):
        return {
            "key": f"book/domain.py:{cls}",
            "field": field,
            "component": component,
            "classification": classification,
            "before": before,
            "after": after,
            **definitions,
        }

    def definition(name, expression, line):
        return {"key": f"book/limits.py:{name}", **evidence(expression, line)}

    report = _cli(spec)
    assert report["changed_field_rules"] == [
        row(
            "amount",
            "unpacking",
            "review",
            evidence("OPTIONS", 26),
            evidence("OPTIONS", 26),
            cls="Local",
            before_definition={"key": "book/domain.py:OPTIONS", **evidence("{'le': 2}", 24)},
            after_definition={"key": "book/domain.py:OPTIONS", **evidence("{'le': 3}", 24)},
        ),
        row(
            "amount",
            "default",
            "changed",
            evidence("START", 26),
            evidence("START", 26),
            cls="Local",
            before_definition={"key": "book/domain.py:START", **evidence("1", 23)},
            after_definition={"key": "book/domain.py:START", **evidence("2", 23)},
        ),
        row("code", "default", "changed", evidence("0", 18), evidence("1", 18), cls="Notice"),
        row("count", "gt", "removed", evidence("-1", 7), None),
        row(
            "count",
            "le",
            "changed",
            evidence("CAP", 7),
            evidence("CAP", 7),
            before_definition=definition("LIMIT", "2", 1),
            after_definition=definition("LIMIT", "3", 1),
        ),
        row(
            "count",
            "values",
            "changed",
            evidence("settings.VALUES", 7),
            evidence("settings.VALUES", 7),
            before_definition=definition("VALUES", "[0, 1, 2]", 2),
            after_definition=definition("VALUES", "[0, 1, 2, 3]", 2),
        ),
        row("obsolete", "field", "removed", evidence("obsolete: str = ''", 13), None),
        row(
            "opaque",
            "default",
            "review",
            evidence("Rule(**options(1))", 11),
            evidence("Rule(**options(2))", 11),
        ),
        row("optional", "annotation", "changed", evidence("int", 9), evidence("int | None", 9)),
        row("optional", "default", "added", None, evidence("None", 9)),
        row("phase", "initial", "changed", evidence("'open'", 10), evidence("'hold'", 10)),
        row("phase", "terminal", "removed", evidence("'done'", 10), None),
        row("phase", "transitions", "added", None, evidence("'hold' -> 'done'", 10)),
        row("phase", "transitions", "removed", evidence("'open' -> 'hold'", 10), None),
        row("rate", "default", "changed", evidence("0", 8), evidence("1", 8)),
        row("rate", "ge", "changed", evidence("0", 8), evidence("-1", 8)),
        row("rate", "lt", "changed", evidence("6", 8), evidence("7", 8)),
        row("rate", "saturate", "removed", evidence("'low'", 8), None),
        row("replacement", "field", "added", None, evidence("replacement: str = 'new'", 13)),
        row(
            "waiting",
            "transitions",
            "review",
            evidence("{**make_edges(1)}", 12),
            evidence("{**make_edges(2)}", 12),
        ),
    ]
    assert "book/domain.py:Ticket" in report["changed"]
    assert not (spec / "executed").exists()


def test_field_inventory_ignores_equivalent_written_rules(spec):
    domain = spec / "domain.py"
    source = """\
from analint import Entity, Field, Lifecycle

EDGES = {"open": ["on hold", "done"], "on hold": ["cancelled"]}
class Ticket(Entity):
    count: int = Field(0, ge=0, le=3, description="old")
    status: str = Lifecycle("open", EDGES, ["cancelled", "done"], "phase", "old")
    unbound: int = Field(**options, description="old")
"""
    domain.write_text(source)
    (spec / "actions.py").write_text("from .domain import Ticket\nstop = close = Ticket\n")
    _git(spec, "commit", "-am", "field metadata", "--no-gpg-sign")
    domain.write_text(
        "# Formatting, metadata and collection order\n"
        + source.replace(
            '{"open": ["on hold", "done"], "on hold": ["cancelled"]}',
            '{"on hold": ["cancelled"], "open": ["done", "on hold"]}',
        )
        .replace(
            'Field(0, ge=0, le=3, description="old")',
            'Field(le=3, default=0, ge=0, description="new")',
        )
        .replace(
            'Lifecycle("open", EDGES, ["cancelled", "done"], "phase", "old")',
            'Lifecycle(terminal=["done", "cancelled"], initial="open", '
            'transitions=EDGES, id="phase", description="new")',
        )
        .replace('Field(**options, description="old")', 'Field(description="new", **options)')
    )
    report = _cli(spec)
    assert report["changed_field_rules"] == []
    assert report["changed"] == ["book/domain.py:EDGES", "book/domain.py:Ticket"]
    assert not (spec / "executed").exists()


def test_unpacked_records_propagate_changes_to_both_consumers(spec):
    domain = spec / "domain.py"
    domain.write_text(
        "records = load(5)\n"
        "first, [_, second, *rest, _] = records\n"
        "threshold = first.share + second.share\n"
    )
    _git(spec, "commit", "-am", "share reward records", "--no-gpg-sign")
    domain.write_text(domain.read_text().replace("load(5)", "load(6)"))
    report = impact("HEAD", spec)
    via = {entry["consumer"]: entry["via"] for entry in report["affected"]}
    assert via["book/domain.py:first"] == via["book/domain.py:second"] == "book/domain.py:records"
    assert via["book/domain.py:rest"] == "book/domain.py:records"
    assert via["book/domain.py:threshold"] in {"book/domain.py:first", "book/domain.py:second"}
    assert "book/spec.py:model" in via


def test_rebinding_import_and_reachable_new_module(spec):
    (spec / "other.py").write_text("threshold = 4\n")
    actions = spec / "actions.py"
    actions.write_text(actions.read_text().replace("from .domain", "from .other"))
    report = impact("HEAD", spec)
    assert report["changed"] == ["book/actions.py:stop"]
    assert report["added"] == ["book/other.py:threshold"]
    assert report["review"][0]["target"] == "book/domain.py:threshold"


def test_extracting_a_shared_guard_keeps_the_dependency(spec):
    actions = spec / "actions.py"
    actions.write_text(
        actions.read_text().replace(
            "stop = Action(pre=guard)", "common = [guard]\nstop = Action(pre=common)"
        )
    )
    report = impact("HEAD", spec)
    assert report["lost_references"] == [
        {"consumer": "book/actions.py:stop", "target": "book/domain.py:threshold"}
    ]
    assert report["review"] == []


@pytest.mark.parametrize("already_indirect", [False, True])
def test_review_distinguishes_moved_guards_from_existing_indirect_reads(spec, already_indirect):
    actions = spec / "actions.py"
    prior = "guard" if already_indirect else "True"
    actions.write_text(
        f"from .domain import threshold as guard\ncommon = [{prior}]\n"
        "stop = Action(pre=[*common, guard])\nclose = Action(pre=guard)\n"
    )
    _git(spec, "commit", "-am", "existing helper", "--no-gpg-sign")
    actions.write_text(
        "from .domain import threshold as guard\ncommon = [guard]\n"
        "stop = Action(pre=[*common])\nclose = Action(pre=guard)\n"
    )
    report = impact("HEAD", spec)
    assert len(report["lost_references"]) == 1
    assert bool(report["review"]) is already_indirect


def test_invalid_inputs_do_not_report_empty_success(spec):
    for base in ["no-such-commit", "--help", ""]:
        assert _cli(spec, base, code=1)["error"]
    assert _cli(spec / "missing", code=1)["error"]
    assert _cli(spec.parent, code=1)["error"]
    (spec / "domain.py").write_text("LIMIT = (")
    assert "domain.py" in _cli(spec, code=1)["error"]
    (spec / "domain.py").unlink()
    assert "Missing" in _cli(spec, code=1)["error"]


def test_mcp_matches_cli(spec):
    pytest.importorskip("mcp")
    from analint.mcp_server import build_server

    actions = spec / "actions.py"
    actions.write_text(
        "from analint import Reachable as Goal\n"
        + actions.read_text()
        + "case = Scenario(action=stop, then=[guard])\n"
        + "safe = Invariant(guard)\n"
        + "indirect = guard\nindirect_safe = Invariant(indirect)\n"
        + "goal = Goal(guard)\n"
    )
    _git(spec, "commit", "-am", "scenario", "--no-gpg-sign")
    actions.write_text(
        actions.read_text()
        .replace("then=[guard]", "then=[]")
        .replace("Reachable as", "Unreachable as")
    )
    domain = spec / "domain.py"
    domain.write_text(domain.read_text().replace("margin // LIMIT", "margin // (LIMIT + 1)"))
    response = asyncio.run(build_server().call_tool("impact", {"base": "main", "path": str(spec)}))
    assert json.loads(response.content[0].text) == _cli(spec)


def test_standalone_entry_and_bad_historical_source(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    entry = tmp_path / "spec.py"
    entry.write_text("LIMIT = 5\n")
    _git(tmp_path, "add", "spec.py")
    _git(tmp_path, "commit", "-m", "baseline", "--no-gpg-sign")
    entry.write_text("LIMIT=5  # same value\n")
    assert _cli(tmp_path)["changed"] == []
    entry.write_text("return 5\n")
    _git(tmp_path, "commit", "-am", "broken", "--no-gpg-sign")
    entry.write_text("LIMIT=4\n")
    assert "spec.py" in _cli(tmp_path, code=1)["error"]


@pytest.mark.parametrize(
    ("statement", "usage"),
    [
        ("from book.actions import stop as halt", "halt"),
        ("from book import actions", "actions.stop"),
        ("import book.actions as actions", "actions.stop"),
        ("import book.actions", "book.actions.stop"),
    ],
)
def test_package_imports_reach_the_root_without_running_code(spec, statement, usage):
    entry = spec / "spec.py"
    entry.write_text(f"{statement}\nmodel = [{usage}]\nraise RuntimeError('must never run')\n")
    _git(spec, "commit", "-am", "package imports", "--no-gpg-sign")
    (spec / "domain.py").write_text("LIMIT = 4\nthreshold = margin // LIMIT\n")
    report = _cli(spec)
    assert report["changed"] == ["book/domain.py:LIMIT"]
    assert {"consumer": "book/spec.py:model", "via": "book/actions.py:stop"} in report["affected"]


def test_missing_package_module_reports_its_import(spec):
    (spec / "spec.py").write_text("import book.missing\n")
    assert "Missing local import book.missing in book/spec.py:1" in _cli(spec, code=1)["error"]


def test_switching_import_style_preserves_references(spec):
    entry = spec / "spec.py"
    entry.write_text(entry.read_text().replace("from .actions", "from book.actions"))
    report = _cli(spec)
    assert not any(report[key] for key in ("added", "removed", "changed", "lost_references"))


def test_project_package_prefix_and_external_imports(spec):
    (spec.parent / "shop").mkdir()
    (spec.parent / "shop/__init__.py").touch()
    spec = spec.rename(spec.parent / "shop/book")
    (spec / "spec.py").write_text(
        "import pathlib, shop.book.actions\nmodel = shop.book.actions.stop\n"
    )
    (spec / "pathlib.py").write_text("not valid python !")
    _git(spec, "add", "-A", "../..")
    _git(spec, "commit", "-m", "nested package", "--no-gpg-sign")
    (spec / "domain.py").write_text("LIMIT = 4\nthreshold = margin // LIMIT\n")
    report = _cli(spec)
    assert report["changed"] == ["shop/book/domain.py:LIMIT"]
    assert report["affected"][-1]["consumer"] == "shop/book/spec.py:model"


def test_standalone_entry_imports_sibling_modules(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    (tmp_path / "spec.py").write_text(
        "import rules\nfrom rules import LIMIT\nmodel = rules.LIMIT + LIMIT\n"
    )
    rules = tmp_path / "rules.py"
    rules.write_text("LIMIT = 5\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "baseline", "--no-gpg-sign")
    rules.write_text("LIMIT = 4\n")
    report = _cli(tmp_path)
    assert report["changed"] == ["rules.py:LIMIT"]
    assert report["affected"] == [{"consumer": "spec.py:model", "via": "rules.py:LIMIT"}]


def test_nested_relative_module_aliases(spec):
    (spec / "nested").mkdir()
    (spec / "nested/__init__.py").touch()
    (spec / "nested/use.py").write_text("from ..domain import LIMIT as n\ncount = n\n")
    (spec / "spec.py").write_text("from .nested import use as u\nmodel = u.count\n")
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "nested", "--no-gpg-sign")
    (spec / "domain.py").write_text("LIMIT = 4\n")
    affected = _cli(spec)["affected"]
    assert {"consumer": "book/spec.py:model", "via": "book/nested/use.py:count"} in affected


def _guards(spec, before, after):
    actions = spec / "actions.py"
    actions.write_text(before)
    _git(spec, "commit", "-am", "base comparisons", "--no-gpg-sign")
    actions.write_text(after)
    return _cli(spec)


def _check_row(name, kind, component, classification, before, after, *, check_id=None):
    return {
        "kind": kind,
        "key": f"book/actions.py:{name}",
        "id": check_id or name,
        "component": component,
        "classification": classification,
        "before": before,
        "after": after,
    }


def _at(expression, line, index=None):
    evidence = {"expression": expression, "line": line}
    if index is not None:
        evidence["index"] = index
    return evidence


def _chain(*keys):
    return [{"before": key, "after": key} for key in keys]


def test_direct_check_dependency_review_shared_values(spec):
    source = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "p = Box.n > 0\n"
        "LIMIT: int = 5\n"
        "act = Action()\n"
        "case = Scenario(id='case/id', action=act, "
        "then=[p, p, Box.n >= LIMIT, Emitted(Signal, code=LIMIT)])\n"
        "journey = Flow([], (act, Assert(p), Refused(act)))\n"
        "safe = Invariant(p)\n"
        "goal = Reachable(p)\n"
        "recover = NoDeadEnd(p, where=p)\n"
    )
    updated = (
        source.replace("before-executed", "after-executed")
        .replace("Box.n > 0", "Box.n > 1")
        .replace("LIMIT: int = 5", "LIMIT: int = 6")
    )
    report = _guards(spec, source, updated)
    predicate = (
        {"key": "book/actions.py:p", **_at("Box.n > 0", 3)},
        {"key": "book/actions.py:p", **_at("Box.n > 1", 3)},
    )
    constant = (
        {"key": "book/actions.py:LIMIT", **_at("5", 4)},
        {"key": "book/actions.py:LIMIT", **_at("6", 4)},
    )
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        _check_row("case", "scenario", "then", "review", *constant, check_id="case/id"),
        _check_row("case", "scenario", "then", "review", *predicate, check_id="case/id"),
        _check_row("goal", "reachable", "predicate", "review", *predicate),
        _check_row("journey", "flow", "steps", "review", *predicate),
        _check_row("recover", "nodeadend", "goal", "review", *predicate),
        _check_row("recover", "nodeadend", "where", "review", *predicate),
        _check_row("safe", "invariant", "expression", "review", *predicate),
    ]
    assert report == impact("HEAD", spec)
    assert not (spec / "before-executed").exists()
    assert not (spec / "after-executed").exists()
    assert not (spec / "executed").exists()


def test_direct_check_dependency_imports_and_rebinding(spec):
    source = (
        "from .domain import LIMIT as limit\n"
        "from . import domain as rules\n"
        "import book.domain\n"
        "case = Scenario(then=[Box.n >= limit, Box.n >= rules.LIMIT, "
        "Box.n >= book.domain.LIMIT])\n"
    )
    (spec / "actions.py").write_text(source)
    _git(spec, "commit", "-am", "base checks", "--no-gpg-sign")
    (spec / "domain.py").write_text("LIMIT = 6\n")
    (spec / "other.py").write_text("LIMIT = 5\n")
    (spec / "actions.py").write_text(
        source.replace("from .domain", "from .other").replace(
            "from . import domain", "from . import other"
        )
    )
    report = _cli(spec)
    old = {"key": "book/domain.py:LIMIT", **_at("5", 1)}
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        _check_row(
            "case",
            "scenario",
            "then",
            "review",
            old,
            {"key": "book/domain.py:LIMIT", **_at("6", 1)},
        ),
        _check_row(
            "case",
            "scenario",
            "then",
            "review",
            old,
            {"key": "book/other.py:LIMIT", **_at("5", 1)},
        ),
    ]


@pytest.mark.parametrize("edit_predicate", [False, True])
def test_dependency_review_follows_cross_module_values(spec, edit_predicate):
    (spec / "domain.py").write_text("LIMIT: int = 5\n")
    predicates = spec / "predicates.py"
    predicates.write_text(
        "from .domain import LIMIT as cap\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "p = Box.n >= cap\n"
    )
    (spec / "checks.py").write_text(
        "from . import predicates as rules\n"
        "checks: list = [Not(rules.p)]\n"
        "forwarded = checks\n"
        "predicate = rules.p\n"
    )
    (spec / "actions.py").write_text(
        "from .checks import forwarded as checks, predicate as check\n"
        "LIMIT = 99\n"
        "case = Scenario(then=checks)\n"
        "safe = Invariant(Not(check))\n"
    )
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "value chains", "--no-gpg-sign")
    (spec / "domain.py").write_text("LIMIT: int = 6\n")
    if edit_predicate:
        predicates.write_text(
            predicates.read_text()
            .replace("before-executed", "after-executed")
            .replace("as cap", "as ceiling")
            .replace(">= cap", "> ceiling")
        )
    report = _cli(spec)
    expected = []
    for name, kind, component in (
        ("case", "scenario", "then"),
        ("safe", "invariant", "expression"),
    ):
        chain = (
            _chain("book/checks.py:forwarded", "book/checks.py:checks")
            if name == "case"
            else _chain("book/checks.py:predicate")
        )
        if edit_predicate:
            expected.append(
                {
                    **_check_row(
                        name,
                        kind,
                        component,
                        "review",
                        {"key": "book/predicates.py:p", **_at("Box.n >= cap", 4)},
                        {"key": "book/predicates.py:p", **_at("Box.n > ceiling", 4)},
                    ),
                    "chain": chain,
                }
            )
        expected.append(
            {
                **_check_row(
                    name,
                    kind,
                    component,
                    "review",
                    {"key": "book/domain.py:LIMIT", **_at("5", 1)},
                    {"key": "book/domain.py:LIMIT", **_at("6", 1)},
                ),
                "chain": [*chain, *_chain("book/predicates.py:p")],
            }
        )
    assert report["check_dependency_review"] == expected
    assert report["changed_checks"] == []
    assert report == impact("HEAD", spec)
    for marker in ("before-executed", "after-executed", "executed"):
        assert not (spec / marker).exists()


def test_dependency_review_resolves_deep_rebinding_in_each_module(spec):
    (spec / "domain.py").write_text("LIMIT = 5\n")
    (spec / "other.py").write_text("LIMIT = 5\n")
    (spec / "left.py").write_text("from .domain import LIMIT as cap\np = Box.n >= cap\n")
    (spec / "right.py").write_text("from .other import LIMIT as cap\np = Box.n >= cap\n")
    bridge = spec / "bridge.py"
    bridge.write_text("from .left import p as check\nforwarded = check\n")
    (spec / "actions.py").write_text(
        "from . import bridge\nindirect = bridge.forwarded\nsafe = Invariant(indirect)\n"
    )
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "value binding", "--no-gpg-sign")
    bridge.write_text(bridge.read_text().replace(".left", ".right"))
    report = _cli(spec)
    chain = _chain("book/actions.py:indirect", "book/bridge.py:forwarded")
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        {
            **_check_row(
                "safe",
                "invariant",
                "expression",
                "review",
                {"key": "book/left.py:p", **_at("Box.n >= cap", 2)},
                {"key": "book/right.py:p", **_at("Box.n >= cap", 2)},
            ),
            "chain": chain,
        },
        {
            **_check_row(
                "safe",
                "invariant",
                "expression",
                "review",
                {"key": "book/domain.py:LIMIT", **_at("5", 1)},
                {"key": "book/other.py:LIMIT", **_at("5", 1)},
            ),
            "chain": [*chain, {"before": "book/left.py:p", "after": "book/right.py:p"}],
        },
    ]


def test_dependency_review_shortest_chains_and_cycles(spec):
    source = (
        "leaf = 1\n"
        "left = leaf\n"
        "right = leaf\n"
        "head = And(right, left)\n"
        "longer = head\n"
        "loop_a = And(loop_b, leaf)\n"
        "loop_b = loop_a\n"
        "cycle = Invariant(loop_b)\n"
        "diamond = Invariant(And(longer, head))\n"
        "duplicate = Scenario(then=[head, leaf, leaf])\n"
    )
    report = _guards(spec, source, source.replace("leaf = 1", "leaf = 2"))
    old = {"key": "book/actions.py:leaf", **_at("1", 1)}
    new = {"key": "book/actions.py:leaf", **_at("2", 1)}
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        {
            **_check_row("cycle", "invariant", "expression", "review", old, new),
            "chain": _chain("book/actions.py:loop_b", "book/actions.py:loop_a"),
        },
        {
            **_check_row("diamond", "invariant", "expression", "review", old, new),
            "chain": _chain("book/actions.py:head", "book/actions.py:left"),
        },
        _check_row("duplicate", "scenario", "then", "review", old, new),
    ]
    assert report == _cli(spec)


@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize(
    "kind,component,old,new,expected",
    [
        ("Scenario", "then", "[p]", "[p, q]", []),
        ("Scenario", "then", "[p, q]", "[q]", ["removed"]),
        ("Scenario", "then", "[p, p]", "[p]", ["removed"]),
        ("Scenario", "then", "[p, q]", "[q, p]", []),
        ("Flow", "steps", "[act]", "[act, Assert(p)]", []),
        ("Flow", "steps", "[act, other]", "[other, act]", ["review"]),
        ("Flow", "steps", "[act]", "[Refused(act)]", ["reversed"]),
        ("Action", "post", "[p]", "[p, q]", []),
        ("Action", "ensures", "[p, q]", "[q, p, r]", []),
        ("Action", "ensures", "[p, p]", "[p]", ["removed"]),
        ("Action", "explore_pre", "[p]", "[p, q]", ["review"]),
        ("Spec", "explore_states", "[]", "[p]", ["review"]),
        ("Scenario", "expected", "Expect.FAIL", "Expect.PASS", ["reversed"]),
    ],
)
def test_named_whole_argument_uses_inline_loss_rules(
    spec, kind, component, old, new, expected, forwarded
):
    def source(value):
        return (
            f"checks = {value}\n"
            + ("first: object = checks\nsecond = first\n" if forwarded else "")
            + f"shared = {kind}({component}={'second' if forwarded else 'checks'})\n"
            f"inline = {kind}({component}={value})\n"
        )

    report = _guards(spec, source(old), source(new))
    direct, indirect = report["changed_checks"], report["check_dependency_review"]
    assert [row["classification"] for row in direct] == expected
    assert [row["classification"] for row in indirect] == expected
    for row, inline in zip(indirect, direct, strict=True):
        assert row["key"] == "book/actions.py:shared"
        assert row["component"] == component
        if forwarded:
            assert row["chain"] == _chain("book/actions.py:second", "book/actions.py:first")
        else:
            assert "chain" not in row
        for side, value in (("before", old), ("after", new)):
            evidence = row[side]
            assert evidence["key"] == "book/actions.py:checks"
            assert evidence["expression"] == value
            assert evidence["line"] == 1
            if inline[side] is None or "index" not in inline[side]:
                assert "item" not in evidence
            else:
                assert evidence["item"] == {**inline[side], "line": 1}


@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("literal_edit", [False, True])
def test_named_list_with_tracked_in_place_edit_requires_review(spec, literal_edit, forwarded):
    source = "checks = [p]\nchecks.append(q)\n" + (
        "alias = checks\ncase = Scenario(then=alias)\n"
        if forwarded
        else "case = Scenario(then=checks)\n"
    )
    updated = (
        source.replace("[p]", "[p, r]") if literal_edit else source.replace("append(q)", "pop()")
    )
    report = _guards(spec, source, updated)
    row = _check_row(
        "case",
        "scenario",
        "then",
        "review",
        {"key": "book/actions.py:checks", **_at("[p]", 1), "edits": [_at("checks.append(q)", 2)]},
        {
            "key": "book/actions.py:checks",
            **_at("[p, r]" if literal_edit else "[p]", 1),
            "edits": [_at("checks.append(q)" if literal_edit else "checks.pop()", 2)],
        },
    )
    assert report["changed_checks"] == []
    row["reason"] = "tracked_edits"
    if forwarded:
        row["chain"] = _chain("book/actions.py:alias")
    assert report["check_dependency_review"] == [row]


def test_dependency_review_reports_indirect_predicate_consumers(spec):
    source = (
        "p = Box.n > 0\n"
        "indirect = p\n"
        "act = Action(pre=[p])\n"
        "case = Scenario(action=act, then=[indirect])\n"
        "journey = Flow([], [act, Refused(act), Assert(indirect)])\n"
        "safe = Invariant(indirect)\n"
        "action_only = Scenario(action=act)\n"
        "flow_only = Flow([], [act, Refused(act)])\n"
        "action_alias = act\n"
        "aliased_action = Scenario(action=action_alias)\n"
        "def make_rule(rule): return rule\n"
        "generated = make_rule(p)\n"
        "dynamic = [p for n in range(1)]\n"
        "first, second = p, p\n"
        "unpacked = [*p]\n"
        "opaque = Scenario(then=[generated, dynamic, first, *unpacked])\n"
        "opaque_call = Scenario(**p)\n"
    )
    report = _guards(spec, source, source.replace("Box.n > 0", "Box.n > 1"))
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        {
            **_check_row(
                name,
                kind,
                component,
                "review",
                {"key": "book/actions.py:p", **_at("Box.n > 0", 1)},
                {"key": "book/actions.py:p", **_at("Box.n > 1", 1)},
            ),
            "chain": _chain("book/actions.py:indirect"),
        }
        for name, kind, component in (
            ("case", "scenario", "then"),
            ("journey", "flow", "steps"),
            ("safe", "invariant", "expression"),
        )
    ]


def test_direct_check_dependency_review_ignores_out_of_scope_edits(spec):
    source = (
        "import analint as a\n"
        "from analint import Action as MakeAction, Invariant as Inv\n"
        "class Box(Entity):\n"
        "    n: int = 0\n"
        "unused = 1\n"
        "p = Box.n > 0\n"
        "indirect = p\n"
        "fixed = Box.n <= 5\n"
        "def make_rule(): return Box.n > 0\n"
        "generated = make_rule()\n"
        "dynamic = [Box.n >= n for n in range(1)]\n"
        "act = Action(pre=[p], effect=[Set(Box.n, 0)])\n"
        "alias = MakeAction(pre=[p])\n"
        "qualified = a.Action(pre=[p])\n"
        "other = Inv(p)\n"
        "label = 'old'\n"
        "case = Scenario(action=act, name=label, then=[indirect, generated, *dynamic, fixed])\n"
        "opaque = Scenario(then=dynamic)\n"
        "journey = Flow([], [act, alias, qualified, Refused(act), Assert(indirect)])\n"
        "safe = Invariant(indirect, label=label)\n"
    )
    updated = "# comment\n" + source.replace("n: int = 0", "n: int = 1").replace(
        "unused = 1", "unused = 2"
    ).replace("return Box.n > 0", "return Box.n > 1").replace(
        "Box.n <= 5", "Box.n<=5  # same predicate"
    ).replace("make_rule()\ndynamic", "make_rule(1)\ndynamic").replace(
        "range(1)", "range(2)"
    ).replace("pre=[p]", "pre=[indirect]").replace("Set(Box.n, 0)", "Set(Box.n, 1)").replace(
        "other = Inv(p)", "other = Inv(fixed)"
    ).replace("'old'", "'new'")
    report = _guards(spec, source, updated)
    assert report["check_dependency_review"] == []
    assert report["changed_checks"] == [
        _check_row("other", "invariant", "expression", "review", _at("p", 15), _at("fixed", 16))
    ]


def test_changed_checks_with_rule_edit_and_no_source_execution(spec):
    source = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "stop = Action(pre=Box.n >= 1, emits=[Signal(code=1, region='x')])\n"
        "close = Action()\n"
        "case = Scenario(id='case/denied', action=stop, given=[Box(n=0)], expected=Expect.FAIL, "
        "then=[Box.n == 0, Box.n >= 0, Emitted(Signal, code=1, region='x')])\n"
        "journey: Flow = Flow([Box(n=0)], "
        "[stop, Assert(Box.n == 1), Refused(close), Emitted(Signal, code=1)], 'journey/id')\n"
    )
    updated = (
        source.replace("before-executed", "after-executed")
        .replace("Box.n >= 1", "Box.n >= 0")
        .replace("expected=Expect.FAIL, ", "")
        .replace("Box.n >= 0, Emitted", "Emitted")
        .replace("Emitted(Signal, code=1, region='x')", "Emitted(Signal, code=1)")
        .replace("Assert(Box.n == 1), Refused(close)", "close")
        .replace("Emitted(Signal, code=1)], 'journey/id'", "Emitted(Signal, code=2)], 'journey/id'")
    )
    report = _guards(spec, source, updated)
    assert "book/actions.py:stop" in report["changed"]
    assert report["changed_checks"] == [
        _check_row(
            "case",
            "scenario",
            "expected",
            "reversed",
            _at("Expect.FAIL", 5),
            {"expression": "Expect.PASS"},
            check_id="case/denied",
        ),
        _check_row(
            "case",
            "scenario",
            "then",
            "removed",
            _at("Emitted(Signal, code=1, region='x')", 5, 2),
            _at("Emitted(Signal, code=1)", 5, 1),
            check_id="case/denied",
        ),
        _check_row(
            "case",
            "scenario",
            "then",
            "removed",
            _at("Box.n >= 0", 5, 1),
            None,
            check_id="case/denied",
        ),
        _check_row(
            "journey",
            "flow",
            "steps",
            "reversed",
            _at("Refused(close)", 6, 2),
            _at("close", 6, 1),
            check_id="journey/id",
        ),
        _check_row(
            "journey",
            "flow",
            "steps",
            "review",
            _at("Emitted(Signal, code=1)", 6, 3),
            _at("Emitted(Signal, code=2)", 6, 2),
            check_id="journey/id",
        ),
        _check_row(
            "journey",
            "flow",
            "steps",
            "removed",
            _at("Assert(Box.n == 1)", 6, 1),
            None,
            check_id="journey/id",
        ),
    ]
    assert report == impact("HEAD", spec)
    assert not (spec / "before-executed").exists()
    assert not (spec / "after-executed").exists()
    assert not (spec / "executed").exists()


def test_changed_check_inputs_predicates_and_reverse_direction(spec):
    before = (
        "case: Scenario = Scenario(action=stop, given=[Box(n=0)], then=Box.n == 1)\n"
        "journey = Flow(given=fixtures(1), steps=[stop, close])\n"
    )
    after = (
        "# shifted\n"
        "case: Scenario = Scenario(action=close, given=[Box(n=1)], "
        "then=[Box.n == 2], expected=Expect.FAIL)\n"
        "journey = Flow(given=fixtures(2), steps=[stop, Assert(Box.n == 0), Refused(close)])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "case",
            "scenario",
            "expected",
            "reversed",
            {"expression": "Expect.PASS"},
            _at("Expect.FAIL", 2),
        ),
        _check_row(
            "case", "scenario", "then", "review", _at("Box.n == 1", 1, 0), _at("Box.n == 2", 2, 0)
        ),
        _check_row("case", "scenario", "action", "review", _at("stop", 1), _at("close", 2)),
        _check_row(
            "case", "scenario", "given", "review", _at("[Box(n=0)]", 1), _at("[Box(n=1)]", 2)
        ),
        _check_row(
            "journey", "flow", "given", "review", _at("fixtures(1)", 2), _at("fixtures(2)", 3)
        ),
        _check_row(
            "journey", "flow", "steps", "reversed", _at("close", 2, 1), _at("Refused(close)", 3, 2)
        ),
    ]


def test_changed_check_order_and_duplicate_occurrences(spec):
    before = (
        "journey = Flow([], [stop, Assert(p), close, Assert(p), stop])\n"
        "shorter = Flow([], [stop, Assert(p), Assert(p), close])\n"
        "case = Scenario(action=stop, then=[p, p, q])\n"
    )
    after = (
        "journey = Flow([], [stop, close, Assert(p), Assert(p), stop])\n"
        "shorter = Flow([], [stop, Assert(p), close])\n"
        "case = Scenario(action=stop, then=[p, q])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row("case", "scenario", "then", "removed", _at("p", 3, 1), None),
        _check_row(
            "journey", "flow", "steps", "review", _at("Assert(p)", 1, 1), _at("Assert(p)", 1, 3)
        ),
        _check_row("shorter", "flow", "steps", "removed", _at("Assert(p)", 2, 2), None),
    ]


def test_changed_repeated_payloads_and_actions(spec):
    before = (
        "journey = Flow([], [stop, Assert(p), Emitted(Signal, code=1), "
        "Emitted(Signal, region='x'), close])\n"
        "extended = Flow([], [stop, close])\n"
        "single = Scenario(action=stop, then=[p, q])\n"
    )
    after = (
        "journey = Flow([], [stop, Assert(q), Emitted(Signal, region='y'), "
        "Emitted(Signal, code=2), close])\n"
        "extended = Flow([], [stop, inspect, close])\n"
        "single = Scenario(action=stop, then=p)\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row("extended", "flow", "steps", "review", None, _at("inspect", 2, 1)),
        _check_row(
            "journey",
            "flow",
            "steps",
            "review",
            _at("Emitted(Signal, code=1)", 1, 2),
            _at("Emitted(Signal, code=2)", 1, 3),
        ),
        _check_row(
            "journey",
            "flow",
            "steps",
            "review",
            _at("Emitted(Signal, region='x')", 1, 3),
            _at("Emitted(Signal, region='y')", 1, 2),
        ),
        _check_row(
            "journey", "flow", "steps", "review", _at("Assert(p)", 1, 1), _at("Assert(q)", 1, 1)
        ),
        _check_row("single", "scenario", "then", "removed", _at("q", 3, 1), None),
    ]


def test_deleted_and_opaque_checks(spec):
    before = (
        "deleted = Scenario(action=stop, id='deleted/id')\n"
        "generated = Flow(given=[], steps=[stop])\n"
        "opaque = Scenario(action=stop, expected=outcome(1), then=checks(1))\n"
        "starred = Flow([], [stop, *checkpoints(1)])\n"
        "single = Scenario(action=stop, then=Box.n == 1)\n"
    )
    after = (
        "generated = build_flow()\n"
        "opaque = Scenario(action=stop, expected=outcome(2), then=checks(2))\n"
        "starred = Flow([], [stop, *checkpoints(2)])\n"
        "single = Scenario(action=stop)\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "deleted",
            "scenario",
            "declaration",
            "removed",
            _at("deleted = Scenario(action=stop, id='deleted/id')", 1),
            None,
            check_id="deleted/id",
        ),
        _check_row(
            "generated",
            "flow",
            "declaration",
            "review",
            _at("generated = Flow(given=[], steps=[stop])", 2),
            _at("generated = build_flow()", 1),
        ),
        _check_row(
            "opaque", "scenario", "expected", "review", _at("outcome(1)", 3), _at("outcome(2)", 2)
        ),
        _check_row(
            "opaque", "scenario", "then", "review", _at("checks(1)", 3), _at("checks(2)", 2)
        ),
        _check_row("single", "scenario", "then", "removed", _at("Box.n == 1", 5, 0), None),
        _check_row(
            "starred",
            "flow",
            "steps",
            "review",
            _at("[stop, *checkpoints(1)]", 4),
            _at("[stop, *checkpoints(2)]", 3),
        ),
    ]


@pytest.mark.parametrize("reference", ["rules.checks", "CHECKS[:2]", "CHECKS"])
@pytest.mark.parametrize("extract", [True, False])
def test_changed_then_list_reference_is_opaque(spec, reference, extract):
    (spec / "domain.py").write_text("checks = [p, q]\n")
    prefix = "from . import domain as rules\nCHECKS = [p, q]\n"
    old, new = ("[p, q]", reference) if extract else (reference, "[p, q]")
    before = prefix + f"case = Scenario(action=stop, then={old})\n"
    after = prefix + f"case = Scenario(action=stop, then={new})\n"
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row("case", "scenario", "then", "review", _at(old, 3), _at(new, 3))
    ]


def test_changed_checks_ignore_benign_edits(spec):
    before = (
        "case = Scenario(action=stop, expected=Expect.PASS, then=Box.n == 1, name='old')\n"
        "journey = Flow([], [stop, Assert(p), close, Assert(p)], 'old-id')\n"
        "other = Scenario(action=stop, then=[p, q, p])\n"
        "opaque = Scenario(action=stop, **options, name='old')\n"
        "named = Scenario(action=stop, then=p)\n"
        "field = Scenario(action=stop, then=Box.flag)\n"
        "indexed = Scenario(action=stop, then=predicates[0])\n"
        "helper = Box.n > 0\n"
        "unchanged = Scenario(action=stop, then=[helper])\n"
        "model = Spec(scenarios=[case, other, unchanged])\n"
        "for item in items: save(Scenario(action=stop, then=[p]))\n"
    )
    after = (
        "# leading comment\n"
        "case: Scenario = Scenario(action=stop, then=[Box.n == 1, p], name='new')\n"
        "journey = Flow([], [Assert(p), stop, Assert(p), close, Assert(p)], 'new-id')\n"
        "other = Scenario(action=stop, then=[p, p, q, p])\n"
        "opaque = Scenario(action=stop, **options, name='new')\n"
        "named = Scenario(action=stop, then=[p, q])\n"
        "field = Scenario(action=stop, then=[Box.flag, p])\n"
        "indexed = Scenario(action=stop, then=[p, predicates[0]])\n"
        "helper = Box.n > 1\n"
        "unchanged = Scenario(action=stop, then=[helper])\n"
        "model = Spec(scenarios=[other, unchanged])\n"
        "for item in items: save(Scenario(action=stop, then=[q]))\n"
        "new = Scenario(action=stop, then=[p])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == []


def test_changed_property_checks_and_no_source_execution(spec):
    before = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "safe: Invariant = analint.Invariant(Box.n >= 0, 'Safety', 'safe/id')\n"
        "reachable = Reachable(Box.n == 1, [Box(n=0)], [], 'reach/id')\n"
        "unreachable = Unreachable(Box.n < 0, id='unreach/id')\n"
        "holds = AlwaysHolds(predicate=Box.n >= 0)\n"
        "recover = NoDeadEnd(goal=Box.n == 0)\n"
        "coverage = DeadActions([], [[Box(n=0)], [Box(n=1)]], 'coverage/id')\n"
    )
    after = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('after-executed').touch()\n"
        "safe: Invariant = Invariant(expression=True, id='new-id')\n"
        "reachable = Reachable(predicate=Box.n == 2, given=[Box(n=1)])\n"
        "holds = analint.AlwaysHolds(True)\n"
        "recover = NoDeadEnd(Box.n == 1, where=Box.n > 0)\n"
        "coverage = DeadActions(given_any=[[Box(n=0)]])\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_checks"] == [
        _check_row(
            "coverage",
            "deadactions",
            "given_any",
            "review",
            _at("[[Box(n=0)], [Box(n=1)]]", 8),
            _at("[[Box(n=0)]]", 7),
            check_id="coverage/id",
        ),
        _check_row(
            "holds", "alwaysholds", "predicate", "review", _at("Box.n >= 0", 6), _at("True", 5)
        ),
        _check_row(
            "reachable",
            "reachable",
            "predicate",
            "review",
            _at("Box.n == 1", 4),
            _at("Box.n == 2", 4),
            check_id="reach/id",
        ),
        _check_row(
            "reachable",
            "reachable",
            "given",
            "review",
            _at("[Box(n=0)]", 4),
            _at("[Box(n=1)]", 4),
            check_id="reach/id",
        ),
        _check_row(
            "recover", "nodeadend", "goal", "review", _at("Box.n == 0", 7), _at("Box.n == 1", 6)
        ),
        _check_row(
            "recover", "nodeadend", "where", "review", {"expression": "None"}, _at("Box.n > 0", 6)
        ),
        _check_row(
            "safe",
            "invariant",
            "expression",
            "review",
            _at("Box.n >= 0", 3),
            _at("True", 3),
            check_id="safe/id",
        ),
        _check_row(
            "unreachable",
            "unreachable",
            "declaration",
            "removed",
            _at("unreachable = Unreachable(Box.n < 0, id='unreach/id')", 5),
            None,
            check_id="unreach/id",
        ),
    ]
    assert report == impact("HEAD", spec)
    assert not (spec / "before-executed").exists()
    assert not (spec / "after-executed").exists()
    assert not (spec / "executed").exists()


@pytest.mark.parametrize(
    "kind", ["Invariant", "Reachable", "Unreachable", "AlwaysHolds", "NoDeadEnd", "DeadActions"]
)
def test_removed_property_check(spec, kind):
    args = "id='old/id'" if kind == "DeadActions" else "p, id='old/id'"
    declaration = f"check = {kind}({args})"
    assert _guards(spec, declaration + "\n", "")["changed_checks"] == [
        _check_row(
            "check",
            kind.lower(),
            "declaration",
            "removed",
            _at(declaration, 1),
            None,
            check_id="old/id",
        ),
    ]


@pytest.mark.parametrize(
    "old_kind,new_kind", [("Reachable", "Unreachable"), ("Unreachable", "Reachable")]
)
@pytest.mark.parametrize("alias", ["Goal", "Reachable"])
@pytest.mark.parametrize("changed_predicate", [False, True])
@pytest.mark.parametrize("module", ["analint", "analint.models.query"])
def test_imported_query_constructor_switch(
    spec, old_kind, new_kind, alias, changed_predicate, module
):
    declaration = f"goal = {alias}(Box.done == True, [], [], 'goal/id')"
    replacement = declaration.replace("== True", "== False") if changed_predicate else declaration
    before = (
        f"from {module} import {old_kind} as {alias}\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        f"{declaration}\n"
    )
    after = (
        before.replace(f"import {old_kind} as", f"import {new_kind} as")
        .replace("before-executed", "after-executed")
        .replace(declaration, replacement)
    )
    report = _guards(spec, before, after)
    assert report["changed_checks"] == [
        _check_row(
            "goal",
            old_kind.lower(),
            "declaration",
            "review" if changed_predicate else "reversed",
            {**_at(declaration, 4), "constructor": old_kind},
            {**_at(replacement, 4), "constructor": new_kind},
            check_id="goal/id",
        )
    ]
    assert report["check_dependency_review"] == report["unresolved_check_review"] == []
    assert report == impact("HEAD", spec)
    assert (spec / "actions.py").read_text() == after
    for marker in ("before-executed", "after-executed", "executed"):
        assert not (spec / marker).exists()


@pytest.mark.parametrize(
    "kind", ["Invariant", "Reachable", "Unreachable", "AlwaysHolds", "NoDeadEnd"]
)
@pytest.mark.parametrize("qualified", [False, True])
def test_aliased_property_edit_and_deletion(spec, kind, qualified):
    imports = "import analint as a" if qualified else f"from analint import {kind} as Check"
    constructor = f"a.{kind}" if qualified else "Check"
    args = "p, 'label', 'old/id'" if kind == "Invariant" else "p, [], [], 'old/id'"
    declaration = f"check = {constructor}({args})"
    source = f"{imports}\n{declaration}\n"
    replacement = declaration.replace("(p,", "(q,")
    report = _guards(spec, source, source.replace(declaration, replacement))
    component = {"Invariant": "expression", "NoDeadEnd": "goal"}.get(kind, "predicate")
    assert report["changed_checks"] == [
        _check_row(
            "check",
            kind.lower(),
            component,
            "review",
            _at("p", 2),
            _at("q", 2),
            check_id="old/id",
        )
    ]
    (spec / "actions.py").write_text(imports + "\n")
    assert _cli(spec)["changed_checks"] == [
        _check_row(
            "check",
            kind.lower(),
            "declaration",
            "removed",
            _at(declaration, 2),
            None,
            check_id="old/id",
        )
    ]


def test_aliased_scenario_flow_action_spec_and_coverage(spec):
    source = (
        "import analint as a\n"
        "from analint import Scenario as Case, Action as Move, DeadActions as Coverage\n"
        "act = Move(post=[p], id='move')\n"
        "case = Case(expected=Expect.FAIL)\n"
        "journey = a.Flow([], [Assert(p)], 'journey/id')\n"
        "coverage = Coverage([], [[Box(n=0)]], 'coverage/id')\n"
        "root = a.Spec(max_states=100)\n"
    )
    after = (
        source.replace("post=[p]", "post=[]")
        .replace("expected=Expect.FAIL", "")
        .replace("[Assert(p)]", "[]")
        .replace("[[Box(n=0)]]", "[]")
        .replace("max_states=100", "")
    )
    assert _guards(spec, source, after)["changed_checks"] == [
        _check_row("act", "action", "post", "removed", _at("p", 3, 0), None, check_id="move"),
        _check_row(
            "case",
            "scenario",
            "expected",
            "reversed",
            _at("Expect.FAIL", 4),
            {"expression": "Expect.PASS"},
        ),
        _check_row(
            "coverage",
            "deadactions",
            "given_any",
            "review",
            _at("[[Box(n=0)]]", 6),
            _at("[]", 6),
            check_id="coverage/id",
        ),
        _check_row(
            "journey",
            "flow",
            "steps",
            "removed",
            _at("Assert(p)", 5, 0),
            None,
            check_id="journey/id",
        ),
        _check_row("root", "spec", "max_states", "review", _at("100", 7), {"expression": "10000"}),
    ]


@pytest.mark.parametrize(
    "import_line,constructor",
    [
        ("from unrelated import Reachable", "Reachable"),
        ("from analint_extra.models.query import Reachable", "Reachable"),
        ("from unrelated import Other as Reachable", "Reachable"),
        ("import unrelated as analint", "analint.Reachable"),
        ("import unrelated as a", "a.Reachable"),
        ("from .domain import threshold as Reachable", "Reachable"),
    ],
)
def test_unrelated_constructor_imports_are_ignored(spec, import_line, constructor):
    source = f"{import_line}\ncheck = {constructor}(p)\n"
    report = _guards(spec, source, source.replace("(p)", "(q)"))
    assert report["changed_checks"] == report["check_dependency_review"] == []
    assert report["unresolved_check_review"] == report["membership_review"] == []


def test_constructor_becomes_unrecognizable_through_import(spec):
    declaration = "goal = Reachable(p)"
    source = f"from analint import Reachable\n{declaration}\n"
    report = _guards(spec, source, source.replace("from analint", "from unrelated"))
    assert report["changed_checks"] == [
        _check_row(
            "goal",
            "reachable",
            "declaration",
            "review",
            {**_at(declaration, 2), "constructor": "Reachable"},
            {**_at(declaration, 2), "constructor": None},
        )
    ]


@pytest.mark.parametrize(
    "old_kind,new_kind", [("Reachable", "Unreachable"), ("Unreachable", "Reachable")]
)
@pytest.mark.parametrize(
    "new_args,classification",
    [
        ("predicate=p, given=[], max_states=None, initial=None", "reversed"),
        ("predicate=q", "review"),
        ("p, given=[Box(n=1)]", "review"),
        ("p, given_any=[[Box(n=1)]]", "review"),
        ("p, initial=Initial()", "review"),
        ("p, max_states=5", "review"),
        ("p, **options", "review"),
    ],
)
def test_query_constructor_switch(spec, old_kind, new_kind, new_args, classification):
    before = f"check = {old_kind}(p, [], [], 'old/id')"
    after = f"check = analint.{new_kind}({new_args})"
    assert _guards(spec, before + "\n", after + "\n")["changed_checks"] == [
        _check_row(
            "check",
            old_kind.lower(),
            "declaration",
            classification,
            _at(before, 1),
            _at(after, 1),
            check_id="old/id",
        ),
    ]


def test_query_reversal_with_unchanged_multiple_roots(spec):
    before = "check = Reachable(p, [], [[Box(n=0)], [Box(n=1)]], 'old-id', 'label', 10)"
    after = "check = Unreachable(predicate=p, max_states=10, given_any=[[Box(n=0)], [Box(n=1)]])"
    assert _guards(spec, before + "\n", after + "\n")["changed_checks"] == [
        _check_row(
            "check",
            "reachable",
            "declaration",
            "reversed",
            _at(before, 1),
            _at(after, 1),
            check_id="old-id",
        ),
    ]


def test_changed_query_defaults_and_search_inputs(spec):
    before = (
        "coverage = DeadActions(given_any=[[Box(n=1)]], max_states=100)\n"
        "holds = AlwaysHolds(p)\n"
        "reach = Reachable(p, initial=Initial(vary=[Box.n]), max_states=100)\n"
        "recover = NoDeadEnd(p, where=q, given=[Box(n=1)])\n"
        "unreach = Unreachable(p, initial=Initial())\n"
    )
    after = (
        "coverage = DeadActions()\n"
        "holds = AlwaysHolds(p, given_any=[[Box(n=1)]], max_states=50)\n"
        "reach = Reachable(p, initial=Initial(vary=[Box.n], where=[q]), max_states=10)\n"
        "recover = NoDeadEnd(p)\n"
        "unreach = Unreachable(p, given=[Box(n=1)])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "coverage",
            "deadactions",
            "given_any",
            "review",
            _at("[[Box(n=1)]]", 1),
            {"expression": "[]"},
        ),
        _check_row(
            "coverage", "deadactions", "max_states", "review", _at("100", 1), {"expression": "None"}
        ),
        _check_row(
            "holds",
            "alwaysholds",
            "given_any",
            "review",
            {"expression": "[]"},
            _at("[[Box(n=1)]]", 2),
        ),
        _check_row(
            "holds", "alwaysholds", "max_states", "review", {"expression": "None"}, _at("50", 2)
        ),
        _check_row(
            "reach",
            "reachable",
            "initial",
            "review",
            _at("Initial(vary=[Box.n])", 3),
            _at("Initial(vary=[Box.n], where=[q])", 3),
        ),
        _check_row("reach", "reachable", "max_states", "review", _at("100", 3), _at("10", 3)),
        _check_row("recover", "nodeadend", "where", "review", _at("q", 4), {"expression": "None"}),
        _check_row(
            "recover", "nodeadend", "given", "review", _at("[Box(n=1)]", 4), {"expression": "[]"}
        ),
        _check_row(
            "unreach", "unreachable", "given", "review", {"expression": "[]"}, _at("[Box(n=1)]", 5)
        ),
        _check_row(
            "unreach",
            "unreachable",
            "initial",
            "review",
            _at("Initial()", 5),
            {"expression": "None"},
        ),
    ]


def test_opaque_property_replacements(spec):
    before = (
        "factory = Invariant(p)\n"
        "other = Unreachable(p)\n"
        "starred = AlwaysHolds(*args)\n"
        "expanded = DeadActions([], [], 'coverage/id', **options)\n"
        "invalid = NoDeadEnd(p, [], [], '', '', None, None, q)\n"
    )
    after = (
        "factory = build_invariant()\n"
        "other = AlwaysHolds(p)\n"
        "starred = AlwaysHolds(*new_args)\n"
        "expanded = DeadActions([], [], 'new-id', **new_options)\n"
        "invalid = NoDeadEnd(p, [], [], '', '', None, None, r)\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "expanded",
            "deadactions",
            "declaration",
            "review",
            _at("DeadActions([], [], 'coverage/id', **options)", 4),
            _at("DeadActions([], [], 'new-id', **new_options)", 4),
            check_id="coverage/id",
        ),
        _check_row(
            "factory",
            "invariant",
            "declaration",
            "review",
            _at("factory = Invariant(p)", 1),
            _at("factory = build_invariant()", 1),
        ),
        _check_row(
            "invalid",
            "nodeadend",
            "declaration",
            "review",
            _at("NoDeadEnd(p, [], [], '', '', None, None, q)", 5),
            _at("NoDeadEnd(p, [], [], '', '', None, None, r)", 5),
        ),
        _check_row(
            "other",
            "unreachable",
            "declaration",
            "review",
            _at("other = Unreachable(p)", 2),
            _at("other = AlwaysHolds(p)", 2),
        ),
        _check_row(
            "starred",
            "alwaysholds",
            "declaration",
            "review",
            _at("AlwaysHolds(*args)", 3),
            _at("AlwaysHolds(*new_args)", 3),
        ),
    ]


def test_changed_properties_ignore_benign_edits(spec):
    before = (
        "safe = Invariant(p, 'label', 'id', 'description', ['tag'])\n"
        "reach = Reachable(p, [], [], 'id', 'label', None, None)\n"
        "unreach = Unreachable(p)\n"
        "holds = AlwaysHolds(p, [], [[Box(n=1)]], 'id', 'label', 10, None)\n"
        "recover = NoDeadEnd(p, where=None)\n"
        "coverage = DeadActions([], [], 'id', 'label', 10, None)\n"
        "opaque = Invariant(p, 'old', **options)\n"
        "helper = Box.n > 0\n"
        "unchanged = Invariant(helper)\n"
        "model = Spec(invariants=[safe, unchanged], queries=[reach])\n"
    )
    after = (
        "# shifted\n"
        "safe: Invariant = analint.Invariant(expression=p, label='new', tags=[])\n"
        "reach = analint.Reachable(predicate=p)\n"
        "unreach = Unreachable(predicate=p, given=[], given_any=[], initial=None, max_states=None)\n"
        "holds = AlwaysHolds(given_any=[[Box(n=1)]], max_states=10, predicate=p)\n"
        "recover = NoDeadEnd(goal=p)\n"
        "coverage = DeadActions(max_states=10)\n"
        "opaque = Invariant(expression=p, label='new', **options)\n"
        "helper = Box.n > 1\n"
        "unchanged = Invariant(helper)\n"
        "model = Spec(invariants=[safe], queries=[])\n"
        "added = Reachable(q)\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == []


def test_changed_action_and_spec_checks_without_source_execution(spec):
    before = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "pay = Action(id='pay/id', pre=[p], effect=[Set(Box.n, 1)], emits=[Signal],\n"
        "    post=[Box.n > 0, Box.n <= 9], ensures=[Box.n > Old(Box.n)], explore_pre=[p])\n"
        "root = Spec(id='orders', name='Orders', actions=[pay], explore_states=[p],\n"
        "    initial=Initial(vary=[Box.n]), max_states=50)\n"
    )
    after = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('after-executed').touch()\n"
        "pay: Action = analint.Action(id='new-id', pre=[q], effect=[Set(Box.n, 2)], emits=[],\n"
        "    post=[Box.n <= 9], ensures=[Box.n > Old(Box.n + 1)], explore_pre=[q, r])\n"
        "root: Spec = analint.Spec(id='new-orders', name='Orders', actions=[pay],\n"
        "    initial=Initial(vary=[Box.n], where=[q]))\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_checks"] == [
        _check_row(
            "pay",
            "action",
            "post",
            "removed",
            _at("Box.n > 0", 4, 0),
            None,
            check_id="pay/id",
        ),
        _check_row(
            "pay",
            "action",
            "ensures",
            "review",
            _at("Box.n > Old(Box.n)", 4, 0),
            _at("Box.n > Old(Box.n + 1)", 4, 0),
            check_id="pay/id",
        ),
        _check_row(
            "pay",
            "action",
            "explore_pre",
            "review",
            _at("p", 4, 0),
            _at("q", 4, 0),
            check_id="pay/id",
        ),
        _check_row(
            "pay",
            "action",
            "explore_pre",
            "review",
            None,
            _at("r", 4, 1),
            check_id="pay/id",
        ),
        _check_row(
            "root",
            "spec",
            "explore_states",
            "removed",
            _at("p", 5, 0),
            None,
            check_id="orders",
        ),
        _check_row(
            "root",
            "spec",
            "initial",
            "review",
            _at("Initial(vary=[Box.n])", 6),
            _at("Initial(vary=[Box.n], where=[q])", 6),
            check_id="orders",
        ),
        _check_row(
            "root",
            "spec",
            "max_states",
            "review",
            _at("50", 6),
            {"expression": "10000"},
            check_id="orders",
        ),
    ]
    assert report == impact("HEAD", spec)
    assert not (spec / "before-executed").exists()
    assert not (spec / "after-executed").exists()
    assert not (spec / "executed").exists()


def test_order_exploration_limit_is_reported_without_action_edits(spec):
    # The state restriction from test_never_fired excludes approved orders
    # and thus the payment path, although every action declaration survives.
    before = (
        "from analint import Action, Entity, Not, Set, Spec\n"
        "class Order(Entity):\n"
        "    open: bool = False\n"
        "    approved: bool = False\n"
        "    paid: bool = False\n"
        "start = Action(pre=[Not(Order.open)], effect=[Set(Order.open, True)])\n"
        "approve = Action(pre=[Order.open], effect=[Set(Order.approved, True)])\n"
        "pay = Action(pre=[Order.approved, Not(Order.paid)], effect=[Set(Order.paid, True)])\n"
        "spec = Spec(id='orders', name='Orders', actions=[start, approve, pay])\n"
    )
    entry = spec / "spec.py"
    entry.write_text(before)
    _git(spec, "commit", "-am", "orders", "--no-gpg-sign")
    entry.write_text(before.replace("actions=[", "explore_states=[Not(Order.approved)], actions=["))
    report = _cli(spec)
    assert report["changed"] == ["book/spec.py:spec"]
    assert report["changed_checks"] == [
        {
            "kind": "spec",
            "key": "book/spec.py:spec",
            "id": "orders",
            "component": "explore_states",
            "classification": "review",
            "before": None,
            "after": _at("Not(Order.approved)", 9, 0),
        }
    ]
    assert report == impact("HEAD", spec)


@pytest.mark.parametrize(
    "kind,component",
    [
        ("Action", "post"),
        ("Action", "ensures"),
        ("Action", "explore_pre"),
        ("Spec", "explore_states"),
    ],
)
def test_action_and_spec_predicate_occurrences(spec, kind, component):
    before = (
        f"changed = {kind}({component}=[p, p, q, r, s])\n"
        f"extended = {kind}({component}=[p, p, q])\n"
        f"reordered = {kind}({component}=[p, q, p])\n"
    )
    after = (
        f"changed = {kind}({component}=[s, q, p, r])\n"
        f"extended = {kind}({component}=[q, p, p, r])\n"
        f"reordered = {kind}({component}=[p, p, q])\n"
    )
    expected = [
        _check_row("changed", kind.lower(), component, "removed", _at("p", 1, 1), None),
    ]
    if component.startswith("explore_"):
        expected.append(
            _check_row("extended", kind.lower(), component, "review", None, _at("r", 2, 3))
        )
    assert _guards(spec, before, after)["changed_checks"] == expected


@pytest.mark.parametrize("kind,component", [("Action", "explore_pre"), ("Spec", "explore_states")])
@pytest.mark.parametrize("empty", ["", "None", "[]"])
def test_new_exploration_limits_from_empty_or_default(spec, kind, component, empty):
    old_arg = f"{component}={empty}" if empty else ""
    before = f"limited = {kind}({old_arg})\n"
    after = f"limited = {kind}({component}=Not(Box.flag))\n"
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row("limited", kind.lower(), component, "review", None, _at("Not(Box.flag)", 1, 0))
    ]


def test_new_actions_with_explicit_exploration_limits(spec):
    before = "existing = Action()\nreplaced = factory()\nswitched = Spec()\n"
    after = (
        "existing = Action()\n"
        "added = analint.Action(id='new/id', post=[p], ensures=[q], explore_pre=[r, r])\n"
        "replaced: Action = Action(explore_pre=limits(), **options)\n"
        "unrestricted = Action(post=[p], ensures=[q], explore_pre=None)\n"
        "switched = Action(explore_pre=[p])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "added", "action", "explore_pre", "review", None, _at("r", 2, 0), check_id="new/id"
        ),
        _check_row(
            "added", "action", "explore_pre", "review", None, _at("r", 2, 1), check_id="new/id"
        ),
        _check_row(
            "replaced", "action", "explore_pre", "review", {"expression": "[]"}, _at("limits()", 3)
        ),
        _check_row("switched", "action", "explore_pre", "review", None, _at("p", 5, 0)),
    ]


def test_scalar_old_change_rules(spec):
    before = (
        "changed = Action(ensures=Old(Box.flag))\n"
        "deleted = Action(ensures=Old(Box.flag))\n"
        "same = Action(ensures=Old(Box.flag))\n"
    )
    after = (
        "changed = Action(ensures=Old(Not(Box.flag)))\n"
        "deleted = Action(ensures=None)\n"
        "same = Action(ensures=[Old(Box.flag)])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "changed",
            "action",
            "ensures",
            "review",
            _at("Old(Box.flag)", 1, 0),
            _at("Old(Not(Box.flag))", 1, 0),
        ),
        _check_row("deleted", "action", "ensures", "removed", _at("Old(Box.flag)", 2, 0), None),
    ]


@pytest.mark.parametrize("restore", [False, True])
def test_spec_initial_and_budget_defaults(spec, restore):
    default = "root = Spec()\n"
    custom = "root = Spec(initial=Initial(), max_states=250)\n"
    expected = [
        _check_row(
            "root", "spec", "initial", "review", {"expression": "None"}, _at("Initial()", 1)
        ),
        _check_row("root", "spec", "max_states", "review", {"expression": "10000"}, _at("250", 1)),
    ]
    if restore:
        default, custom = custom, default
        for row in expected:
            row["before"], row["after"] = row["after"], row["before"]
    assert _guards(spec, default, custom)["changed_checks"] == expected


def test_removed_and_replaced_action_and_spec_declarations(spec):
    before = (
        "deleted = Action(id='rule/id', post=[p])\n"
        "generated = Action(ensures=[q])\n"
        "limit = Action(explore_pre=[p])\n"
        "plain = Action(pre=[p], post=None, ensures=[], explore_pre=None)\n"
        "root = Spec(id='root/id', initial=Initial())\n"
        "empty = Spec(initial=None, max_states=10000, explore_states=[])\n"
    )
    after = "generated = make_action()\nroot = make_spec()\n"
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row(
            "deleted",
            "action",
            "declaration",
            "removed",
            _at("deleted = Action(id='rule/id', post=[p])", 1),
            None,
            check_id="rule/id",
        ),
        _check_row(
            "generated",
            "action",
            "declaration",
            "review",
            _at("generated = Action(ensures=[q])", 2),
            _at("generated = make_action()", 1),
        ),
        _check_row(
            "limit",
            "action",
            "declaration",
            "removed",
            _at("limit = Action(explore_pre=[p])", 3),
            None,
        ),
        _check_row(
            "root",
            "spec",
            "declaration",
            "review",
            _at("root = Spec(id='root/id', initial=Initial())", 5),
            _at("root = make_spec()", 2),
            check_id="root/id",
        ),
    ]


def test_opaque_action_and_spec_check_edits(spec):
    before = (
        "action = Action(post=checks, ensures=[p, *rules], explore_pre=limits(1))\n"
        "root = Spec(explore_states=[p, *limits], initial=roots(1), max_states=budget)\n"
        "unpacked = Action(id='old/id', **options)\n"
        "unpacked_root = Spec(**options)\n"
        "explicit = Action(post=[p], **options)\n"
    )
    after = (
        "action = Action(post=[p, q], ensures=[p], explore_pre=None)\n"
        "root = Spec(explore_states=[p], initial=roots(2), max_states=other_budget)\n"
        "unpacked = Action(id='new-id', **new_options)\n"
        "unpacked_root = Spec(explore_states=[q])\n"
        "explicit = Action(post=[q], **options)\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == [
        _check_row("action", "action", "post", "review", _at("checks", 1), _at("[p, q]", 1)),
        _check_row("action", "action", "ensures", "review", _at("[p, *rules]", 1), _at("[p]", 1)),
        _check_row(
            "action", "action", "explore_pre", "review", _at("limits(1)", 1), _at("None", 1)
        ),
        _check_row("explicit", "action", "post", "review", _at("p", 5, 0), _at("q", 5, 0)),
        _check_row(
            "root", "spec", "explore_states", "review", _at("[p, *limits]", 2), _at("[p]", 2)
        ),
        _check_row("root", "spec", "initial", "review", _at("roots(1)", 2), _at("roots(2)", 2)),
        _check_row(
            "root", "spec", "max_states", "review", _at("budget", 2), _at("other_budget", 2)
        ),
        _check_row(
            "unpacked",
            "action",
            "declaration",
            "review",
            _at("Action(id='old/id', **options)", 3),
            _at("Action(id='new-id', **new_options)", 3),
            check_id="old/id",
        ),
        _check_row(
            "unpacked_root",
            "spec",
            "declaration",
            "review",
            _at("Spec(**options)", 4),
            _at("Spec(explore_states=[q])", 4),
        ),
    ]


def test_action_and_spec_checks_ignore_benign_edits(spec):
    before = (
        "action = Action(id='old', name='old', description='old', tags=['old'], "
        "params=[param], where=[p], family='old', pre=[p], effect=[e], emits=[E], "
        "post=Box.n > 0, ensures=rule, explore_pre=Not(Box.flag))\n"
        "root = Spec(id='old', name='old', version='1', description='old', imports=[contract], "
        "entities=[Box], scopes=[scope], events=[E], invariants=[inv], actions=[action], "
        "lifecycles=[lc], flows=[flow], scenarios=[case], queries=[query], explore_states=limit)\n"
        "empty = Action(post=None, ensures=[], explore_pre=None)\n"
        "defaults = Spec()\n"
        "opaque = Action(**options, pre=[p], effect=[e], emits=[E], name='old', post=[q, p])\n"
        "opaque_root = Spec(**options, actions=[action], name='old', explore_states=[p, q])\n"
        "rule = Box.n > 0\n"
    )
    after = (
        "# shifted\n"
        "action: Action = analint.Action(explore_pre=[Not(Box.flag)], ensures=[p, rule], "
        "post=[Box.n > 0, q], emits=[F], effect=[f], pre=[q], family='new', where=[q], "
        "params=[other], tags=[], description='new', name='new', id='new')\n"
        "root: Spec = analint.Spec(explore_states=[limit], queries=[], scenarios=[], flows=[], "
        "lifecycles=[], actions=[], invariants=[], events=[], scopes=[], entities=[], imports=[], "
        "description='new', version='2', name='new', id='new')\n"
        "empty = Action()\n"
        "defaults = Spec(initial=None, max_states=10_000, explore_states=None)\n"
        "opaque = Action(emits=[F], effect=[f], pre=[q], name='new', post=[p, q, r], **options)\n"
        "opaque_root = Spec(name='new', actions=[], explore_states=[q, p], **options)\n"
        "rule = Box.n > 1\n"
        "new = Action(post=[q], ensures=[q])\n"
    )
    assert _guards(spec, before, after)["changed_checks"] == []


@pytest.mark.parametrize("replacement", ["cash == requested", "cash >= 1"])
def test_one_sided_guard_edit_keeps_refs_but_flags_the_other_path(spec, replacement):
    original = (
        "cash = Account.balance\n"
        "amount = Param('amount', 1)\n"
        "requested = Quote.requested\n"
        "def gates(value): raise RuntimeError('must never execute')\n"
        "stop = Action(pre=[*gates(amount), cash >= amount])\n"
        "close = Action(pre=[*gates(requested), Implies(Quote.external, cash >= requested)])\n"
    )
    worktree = "# line numbers moved\n" + original.replace("cash >= requested", replacement)
    report = _guards(spec, original, worktree)
    assert report["changed"] == ["book/actions.py:close"]
    assert report["review"] == report["lost_references"] == []
    assert report["comparison_review"] == [
        {
            "consumer": "book/actions.py:close",
            "before": {"line": 6, "expression": "cash >= requested"},
            "after": {"line": 7, "expression": replacement},
            "unchanged_peers": [
                {
                    "consumer": "book/actions.py:stop",
                    "line": 6,
                    "expression": "cash >= amount",
                    "shared_helpers": ["gates"],
                }
            ],
        }
    ]
    assert report == impact("HEAD", spec)
    assert not (spec / "executed").exists()


def test_literal_boundary_uses_exact_old_value_and_stable_peer_order(spec):
    original = (
        "stop = Action(pre=And(active, Account.cash >= 5))\n"
        "close = Action(pre=[Account.cash >= 5])\n"
        "another = Action(pre=[Account.cash >= 5])\n"
        "high = Action(pre=[Account.cash >= 50])\n"
    )
    report = _guards(spec, original, original.replace(">= 5", ">= 6", 1))
    [hint] = report["comparison_review"]
    assert hint["before"]["expression"] == "Account.cash >= 5"
    assert hint["after"]["expression"] == "Account.cash >= 6"
    assert [peer["consumer"] for peer in hint["unchanged_peers"]] == [
        "book/actions.py:another",
        "book/actions.py:close",
    ]
    assert all(not peer["shared_helpers"] for peer in hint["unchanged_peers"])


@pytest.mark.parametrize(
    "peer",
    [
        "Action(pre=[cash >= fee])",  # common left operand alone is too weak
        "Action(pre=[*other(fee), cash >= fee])",
        "Action(pre=[bonus >= amount])",
        "Action(pre=[cash > amount])",
        "Action(pre=[Not(cash >= amount)])",
        "Action(pre=[Or(active, cash >= amount)])",
        "Action(pre=[Implies(cash >= amount, active)])",
        "Action(pre=[cash >= amount, cash < cap])",  # ambiguous pairing
        "Action(explore_pre=[cash >= amount])",
        "Scenario(then=[cash >= amount])",
    ],
)
def test_guard_hint_excludes_unrelated_peers(spec, peer):
    original = f"stop = Action(pre=[*gates(amount), cash >= amount])\nclose = {peer}\n"
    report = _guards(spec, original, original.replace("cash >= amount", "cash == amount", 1))
    assert report["comparison_review"] == []


@pytest.mark.parametrize(
    "worktree",
    [
        "stop = Action(pre=[cash >= amount], name='new label')\nclose = Action(pre=[cash >= amount])\n",
        "stop = Action(pre=[cash == amount])\nclose = Action(pre=[cash == amount])\n",
        "stop = Action(pre=[cash == 0])\nclose = Action(pre=[cash >= amount])\n",
        "stop = Action(pre=[cash >= amount, cash < cap])\nclose = Action(pre=[cash >= amount])\n",
        "stop = Action(pre=[cash >= amount])\nclose = Action(pre=[cash >= amount])\n",
    ],
)
def test_guard_hint_requires_an_isolated_one_sided_edit(spec, worktree):
    original = "stop = Action(pre=[cash >= amount])\nclose = Action(pre=[cash >= amount])\n"
    report = _guards(spec, original, worktree)
    assert report["comparison_review"] == []


def test_same_names_in_different_modules_do_not_imply_a_match(spec):
    (spec / "domain.py").write_text("peer = Action(pre=[cash >= amount])\n")
    _git(spec, "add", "domain.py")
    original = "from .domain import peer\nstop = Action(pre=[cash >= amount])\nclose = peer\n"
    report = _guards(spec, original, original.replace(">=", "=="))
    assert report["comparison_review"] == []


def test_moving_a_reference_to_another_line_is_not_an_edit(spec):
    actions = spec / "actions.py"
    actions.write_text(actions.read_text().replace("pre=guard", "pre=\n    guard"))
    report = _cli(spec)
    assert report["changed"] == report["lost_references"] == report["affected"] == []


@pytest.mark.parametrize("move", [True, False])
def test_review_tracks_new_guard_through_existing_helpers(spec, move):
    actions = spec / "actions.py"
    source = (
        "from .domain import threshold as guard\n"
        "other = [guard]\n"
        "inner = [other, outer]\n"
        "outer = [inner]\n"
        "stop = Action(pre=[*outer, guard])\n"
        "close = Action(pre=guard)\n"
    )
    actions.write_text(source)
    _git(spec, "commit", "-am", "nested helpers", "--no-gpg-sign")
    updated = source.replace("*outer, guard", "*outer")
    updated = updated.replace("[other, outer]", "[other, outer, new_guard]")
    updated += "new_guard = [guard]\n" if move else "new_guard = [other]\n"
    actions.write_text(updated)
    report = impact("HEAD", spec)
    assert report["lost_references"] == [
        {"consumer": "book/actions.py:stop", "target": "book/domain.py:threshold"}
    ]
    assert bool(report["review"]) is not move


@pytest.mark.parametrize("new_field", ["blocked", "name"])
def test_new_indirect_attribute_must_preserve_the_dropped_field(spec, new_field):
    actions = spec / "actions.py"
    source = (
        "class Client: pass\n"
        "common = []\n"
        "stop = Action(pre=[*common, Client.blocked])\n"
        "close = Action(pre=Client.blocked)\n"
    )
    actions.write_text(source)
    _git(spec, "commit", "-am", "client field", "--no-gpg-sign")
    actions.write_text(
        source.replace("common = []", f"check = Client.{new_field}\ncommon = [check]").replace(
            "*common, Client.blocked", "*common"
        )
    )
    report = impact("HEAD", spec)
    assert len(report["lost_references"]) == 1
    assert bool(report["review"]) == (new_field != "blocked")


def test_fields_moved_to_separate_helpers_still_account_for_the_original_read(spec):
    actions = spec / "actions.py"
    source = (
        "class Account: pass\n"
        "stop = Action(pre=Account.active, effect=Account.balance)\n"
        "close = Action(pre=Account.active)\n"
    )
    actions.write_text(source)
    _git(spec, "commit", "-am", "account fields", "--no-gpg-sign")
    actions.write_text(
        source.replace(
            "stop = Action(pre=Account.active, effect=Account.balance)",
            "gate = Account.active\npost = Account.balance\nstop = Action(pre=gate, effect=post)",
        )
    )
    report = impact("HEAD", spec)
    assert len(report["lost_references"]) == 1
    assert report["review"] == []


def test_changed_top_level_loop_is_visible_without_loading_examples(spec):
    actions = spec / "actions.py"
    source = (
        "cases = []\n"
        "for side, sell in [('buy', False), ('sell', True)]:\n"
        "    cases.append(example(side, sell))\n"
    )
    actions.write_text(source)
    _git(spec, "commit", "-am", "generated examples", "--no-gpg-sign")
    actions.write_text("\n" + source.replace("'sell', True", "'sell', False"))
    report = _cli(spec)
    assert report["changed"] == report["added"] == report["removed"] == []
    assert report["loop_review"] == [{"path": "book/actions.py", "before": [2], "after": [3]}]
    assert not (spec / "executed").exists()


def test_loop_review_isolates_insertions_and_deletions(spec):
    actions = spec / "actions.py"
    actions.write_text("while ready:\n    add()\nfor x in items: emit(x)\n")
    _git(spec, "commit", "-am", "two loops", "--no-gpg-sign")
    actions.write_text("for x in items:\n    emit(x)  # moved\nwhile ready: remove()\n")
    assert impact("HEAD", spec)["loop_review"] == [
        {"path": "book/actions.py", "before": [1], "after": []},
        {"path": "book/actions.py", "before": [], "after": [3]},
    ]


def test_loop_review_ignores_formatting_and_loops_already_in_declarations(spec):
    actions = spec / "actions.py"
    source = "for x in items: add(x)\ndef run():\n    while ready: send()\n"
    actions.write_text(source)
    _git(spec, "commit", "-am", "loops", "--no-gpg-sign")
    actions.write_text(
        "\n# comment\n" + source.replace("add(x)", "add( x )").replace("send", "log")
    )
    report = impact("HEAD", spec)
    assert report["changed"] == ["book/actions.py:run"]
    assert report["loop_review"] == []


def test_changed_accumulator_links_existing_consumers_and_preserves_loop_review(spec):
    actions = spec / "actions.py"
    source = (
        "from .domain import threshold\n"
        "fee = 0\n"
        "for rate in (2, 5):\n"
        "    fee = If(threshold > rate, rate, fee)\n"
        "stop = Action(pre=fee)\n"
        "close = Action(pre=threshold)\n"
    )
    actions.write_text(source)
    _git(spec, "commit", "-am", "computed fee", "--no-gpg-sign")
    actions.write_text(source.replace("threshold > rate", "10 > rate"))
    report = impact("HEAD", spec)
    assert report["changed"] == ["book/actions.py:fee"]
    assert report["lost_references"] == [
        {"consumer": "book/actions.py:fee", "target": "book/domain.py:threshold"}
    ]
    assert {"consumer": "book/actions.py:stop", "via": "book/actions.py:fee"} in report["affected"]
    assert report["loop_review"] == [{"path": "book/actions.py", "before": [3], "after": [3]}]
    assert not (spec / "executed").exists()


@pytest.fixture
def membership_spec(spec):
    (spec / "checks.py").write_text(
        "import analint\n"
        "from analint import Action, Scenario, Flow, Invariant, Reachable\n"
        "act = Action()\n"
        "case: Scenario = Scenario(action=act, id='example')\n"
        "extra = Scenario(action=act)\n"
        "journey = analint.Flow(given=[], steps=[act])\n"
        "safe = Invariant(True, 'safe', 'safety')\n"
        "goal = Reachable(True, id='goal-id')\n"
    )
    (spec / "contracts.py").write_text(
        "import analint\n"
        "from analint import Contract\n"
        "from .checks import case as example, extra, journey, safe, goal\n"
        "public: Contract = analint.Contract(id='public', scenarios=[example], "
        "flows=[journey], invariants=(safe,), queries=[goal])\n"
        "retained = Contract(id='retained', scenarios=[example])\n"
        "unused = Contract(id='unused', queries=[goal], scenarios=[extra])\n"
    )
    return spec


def _membership_base(spec, source):
    (spec / "spec.py").write_text(source)
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "explicit membership", "--no-gpg-sign")
    return spec / "spec.py"


def _membership_row(category, name, check_id, owner, line, expression):
    return {
        "category": category,
        "key": f"book/checks.py:{name}",
        "id": check_id,
        "classification": "removed",
        "before": {
            "owner": f"book/{owner}",
            "path": f"book/{owner.split(':')[0]}",
            "line": line,
            "expression": expression,
        },
        "after": None,
    }


def test_membership_drops_unchanged_checks_without_executing_either_revision(membership_spec):
    spec = membership_spec
    source = (
        "import analint\n"
        "from .checks import act, case as example, safe\n"
        "from . import checks as c\n"
        "import book.checks\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "root: analint.Spec = analint.Spec(id='book', name='Book', actions=[act],\n"
        "    scenarios=[example, example], flows=(c.journey,),\n"
        "    invariants=[safe], queries=[book.checks.goal])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(
        source.replace("before-executed", "after-executed").replace(
            "scenarios=[example, example], flows=(c.journey,),\n    invariants=[safe], "
            "queries=[book.checks.goal]",
            "scenarios=[], flows=[], invariants=[], queries=[]",
        )
    )
    report = _cli(spec)
    assert report == impact("HEAD", entry) == impact("HEAD", spec)
    assert report["changed_checks"] == []
    assert report["membership_review"] == [
        _membership_row("flows", "journey", "journey", "spec.py:root", 8, "c.journey"),
        _membership_row("invariants", "safe", "safety", "spec.py:root", 9, "safe"),
        _membership_row("queries", "goal", "goal-id", "spec.py:root", 9, "book.checks.goal"),
        _membership_row("scenarios", "case", "example", "spec.py:root", 8, "example"),
    ]
    assert not (spec / "before-executed").exists()
    assert not (spec / "after-executed").exists()


_CONTRACT_ROOT = (
    "from analint import Spec\n"
    "from .checks import act, case, extra, journey, safe, goal\n"
    "from .contracts import public as api, retained, unused\n"
    "root = Spec(id='book', name='Book', actions=[act], imports=[api, retained])\n"
)


@pytest.mark.parametrize("remove_import", [True, False])
def test_membership_losses_from_contract_removal_or_edit(membership_spec, remove_import):
    spec = membership_spec
    entry = _membership_base(spec, _CONTRACT_ROOT)
    if remove_import:
        entry.write_text(_CONTRACT_ROOT.replace("[api, retained]", "[retained]"))
    else:
        contracts = spec / "contracts.py"
        contracts.write_text(
            contracts.read_text().replace(
                "flows=[journey], invariants=(safe,), queries=[goal]",
                "flows=[], invariants=(), queries=[]",
            )
        )
    report = _cli(spec)
    assert report["changed_checks"] == []
    assert report["membership_review"] == [
        _membership_row("flows", "journey", "journey", "contracts.py:public", 4, "journey"),
        _membership_row("invariants", "safe", "safety", "contracts.py:public", 4, "safe"),
        _membership_row("queries", "goal", "goal-id", "contracts.py:public", 4, "goal"),
    ]


def test_aliased_membership_and_harmless_constructor_renames(spec):
    checks = spec / "checks.py"
    checks.write_text(
        "from analint import Invariant as Decl, Reachable as Goal\n"
        "import analint as a\n"
        "safe = Decl(True, 'label', 'safety')\n"
        "goal = Goal(True, [], [], 'goal-id')\n"
        "case = a.Scenario()\n"
        "opaque = Goal(True, **options)\n"
    )
    contracts = spec / "contracts.py"
    contracts.write_text(
        "from analint import Contract as Decl\n"
        "from .checks import safe, goal, opaque\n"
        "public = Decl(invariants=[safe], queries=[goal, opaque])\n"
    )
    source = (
        "from analint import Spec as Decl\n"
        "from .contracts import public\n"
        "from .checks import case\n"
        "root = Decl(imports=[public], scenarios=[case])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(source.replace("as Decl", "as Root").replace("Decl(", "Root("))
    contracts.write_text(
        contracts.read_text()
        .replace("from analint import Contract as Decl", "import analint as a")
        .replace("Decl(", "a.Contract(")
    )
    checks.write_text(
        checks.read_text()
        .replace("Invariant as Decl", "Invariant as Safe")
        .replace("Decl(", "Safe(")
        .replace("Goal(", "a.Reachable(")
    )
    report = _cli(spec)
    assert report["membership_review"] == report["changed_checks"] == []
    assert report["check_dependency_review"] == report["unresolved_check_review"] == []
    entry.write_text(entry.read_text().replace("scenarios=[case]", "scenarios=[]"))
    contracts.write_text(
        contracts.read_text()
        .replace("invariants=[safe]", "invariants=[]")
        .replace("queries=[goal, opaque]", "queries=[]")
    )
    report = _cli(spec)
    assert report["changed_checks"] == []
    assert report["membership_review"] == [
        _membership_row("invariants", "safe", "safety", "contracts.py:public", 3, "safe"),
        _membership_row("queries", "goal", "goal-id", "contracts.py:public", 3, "goal"),
        _membership_row("queries", "opaque", None, "contracts.py:public", 3, "opaque"),
        _membership_row("scenarios", "case", "case", "spec.py:root", 4, "case"),
    ]


def test_bare_submodule_constructor_imports_preserve_check_and_membership_inventory(spec):
    checks = spec / "checks.py"
    source = (
        "from analint.models.query import Reachable\ngoal = Reachable(True, [], [], 'goal-id')\n"
    )
    checks.write_text(source)
    contracts = spec / "contracts.py"
    contract_source = (
        "from analint.models.contract import Contract\n"
        "from .checks import goal\n"
        "public = Contract(queries=[goal])\n"
    )
    contracts.write_text(contract_source)
    _membership_base(
        spec,
        "from analint.models.root import Spec\n"
        "from .contracts import public\n"
        "root = Spec(imports=[public])\n",
    )
    checks.write_text(source.replace("True", "False"))
    contracts.write_text(contract_source.replace("queries=[goal]", "queries=[]"))
    report = _cli(spec)
    assert report["changed_checks"] == [
        {
            **_check_row(
                "goal",
                "reachable",
                "predicate",
                "review",
                _at("True", 2),
                _at("False", 2),
                check_id="goal-id",
            ),
            "key": "book/checks.py:goal",
        }
    ]
    assert report["membership_review"] == [
        _membership_row("queries", "goal", "goal-id", "contracts.py:public", 3, "goal"),
    ]
    assert report["check_dependency_review"] == report["unresolved_check_review"] == []


def test_opaque_membership_uses_resolved_named_constructor(spec):
    source = (
        "from analint import Reachable as Goal, Spec\n"
        "goal: Goal = Goal(True)\n"
        "root = Spec(queries=choose(goal))\n"
    )
    entry = _membership_base(spec, source)
    equivalent = (
        "import analint as a\n"
        "goal: a.Reachable = a.Reachable(True)\n"
        "root = a.Spec(queries=choose(goal))\n"
    )
    entry.write_text(equivalent)
    report = _cli(spec)
    assert report["changed_checks"] == report["membership_review"] == []
    entry.write_text(source.replace("Reachable as Goal", "AlwaysHolds as Goal"))
    report = _cli(spec)
    [change] = report["changed_checks"]
    assert change["classification"] == "review"
    assert change["before"]["constructor"] == "Reachable"
    assert change["after"]["constructor"] == "AlwaysHolds"
    [registration] = report["membership_review"]
    assert registration["category"] == "queries"
    assert registration["classification"] == "review"


def test_membership_retained_by_other_registration_and_benign_moves(membership_spec):
    spec = membership_spec
    source = _CONTRACT_ROOT.replace("[api, retained]", "[api, retained, api], scenarios=[case]")
    entry = _membership_base(spec, source)
    entry.write_text(
        _CONTRACT_ROOT.replace(
            "[api, retained]", "[retained, api], scenarios=[extra, case], flows=[journey]"
        )
    )
    contracts = spec / "contracts.py"
    contracts.write_text(
        contracts.read_text()
        .replace("flows=[journey]", "flows=[]")
        .replace("queries=[goal], scenarios=[extra]", "queries=[], scenarios=[]")
    )
    assert _cli(spec)["membership_review"] == []


def test_membership_resolves_rebound_imports_by_key_not_id(membership_spec):
    spec = membership_spec
    (spec / "alternate.py").write_text(
        "from analint import Scenario, Contract\n"
        "from .checks import act\n"
        "case = Scenario(action=act, id='example')\n"
        "public = Contract(id='public', scenarios=[case])\n"
    )
    source = (
        "from analint import Spec\n"
        "from .checks import act, case as example\n"
        "from .contracts import public as api\n"
        "root = Spec(id='book', name='Book', actions=[act], scenarios=[example], imports=[api])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(
        source.replace("act, case as example", "act").replace(
            "from .contracts import public as api",
            "from .alternate import case as example, public as api",
        )
    )
    report = _cli(spec)
    assert [(row["category"], row["key"]) for row in report["membership_review"]] == [
        ("flows", "book/checks.py:journey"),
        ("invariants", "book/checks.py:safe"),
        ("queries", "book/checks.py:goal"),
        ("scenarios", "book/checks.py:case"),
    ]
    assert all(row["classification"] == "removed" for row in report["membership_review"])


@pytest.mark.parametrize("replacement", ["make_cases()", "[*generated]", "[missing]"])
def test_membership_changed_opaque_list_keeps_uncertainty_local(membership_spec, replacement):
    spec = membership_spec
    source = (
        "from analint import Spec\n"
        "from .checks import act, case, goal\n"
        "root = Spec(id='book', name='Book', actions=[act], scenarios=[case], queries=[goal])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(source.replace("[case]", replacement).replace("queries=[goal]", "queries=[]"))
    rows = _cli(spec)["membership_review"]
    assert rows[0] == _membership_row("queries", "goal", "goal-id", "spec.py:root", 3, "goal")
    assert rows[1]["classification"] == "review"
    assert rows[1]["key"] == "book/checks.py:case"
    assert rows[1]["after"]["expression"] == replacement
    assert rows[2]["classification"] == "review"
    assert rows[2]["before"]["expression"] == "[case]"
    assert rows[2]["after"]["expression"] == replacement


@pytest.mark.parametrize("replacement", ["imports=[unknown]", "**options"])
def test_membership_opaque_imports_prevent_definite_losses(membership_spec, replacement):
    spec = membership_spec
    entry = _membership_base(spec, _CONTRACT_ROOT)
    entry.write_text(_CONTRACT_ROOT.replace("imports=[api, retained]", replacement))
    rows = _cli(spec)["membership_review"]
    assert rows and all(row["classification"] == "review" for row in rows)
    assert {row["category"] for row in rows if "key" in row} == {
        "scenarios",
        "flows",
        "invariants",
        "queries",
    }
    assert any(row["category"] == "imports" and "key" not in row for row in rows)


def test_membership_unchanged_opaque_registration_and_pure_additions(membership_spec):
    spec = membership_spec
    source = _CONTRACT_ROOT.replace(
        "imports=[api, retained]", "imports=[api, retained], scenarios=[case, *generated]"
    )
    entry = _membership_base(spec, source)
    entry.write_text(
        source.replace("case, *generated", "*generated, extra, case").replace("root =", "model =")
    )
    assert _cli(spec)["membership_review"] == []
    entry.write_text(
        source.replace(
            "from .checks import", "from another_module import generated\nfrom .checks import"
        )
    )
    rows = _cli(spec)["membership_review"]
    assert len(rows) == 1
    assert rows[0]["category"] == "scenarios"
    assert rows[0]["classification"] == "review"
    assert rows[0]["after"]["unresolved"][0]["references"]["generated"]["target"] == (
        "external:another_module.generated"
    )


def test_membership_chained_assignments_share_declaration_identity(membership_spec):
    spec = membership_spec
    checks = spec / "checks.py"
    checks.write_text(checks.read_text().replace("case: Scenario = ", "case = alias = "))
    source = (
        "from analint import Spec\n"
        "from .checks import act, case, alias\n"
        "root = model = Spec(id='book', name='Book', actions=[act], scenarios=[case, alias])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(source.replace("[case, alias]", "[alias]"))
    assert _cli(spec)["membership_review"] == []
    entry.write_text(source.replace("[case, alias]", "[]"))
    assert _cli(spec)["membership_review"] == [
        _membership_row("scenarios", "case", "example", "spec.py:root", 3, "case")
    ]


def test_membership_opaque_contract_list_and_direct_list_source_edit(membership_spec):
    spec = membership_spec
    contracts = spec / "contracts.py"
    contracts.write_text(
        contracts.read_text()
        .replace("public: Contract", "generated = make_cases()\npublic: Contract")
        .replace("scenarios=[example]", "scenarios=generated", 1)
    )
    entry = _membership_base(
        spec, _CONTRACT_ROOT.replace("[api, retained]", "[api], scenarios=[case]")
    )
    entry.write_text(entry.read_text().replace(", scenarios=[case]", ""))
    rows = _cli(spec)["membership_review"]
    assert len(rows) == 1
    assert rows[0]["key"] == "book/checks.py:case"
    assert rows[0]["classification"] == "review"
    assert rows[0]["after"]["owner"] == "book/contracts.py:public"
    contracts.write_text(contracts.read_text().replace("make_cases()", "make_cases(2)"))
    rows = _cli(spec)["membership_review"]
    assert len(rows) == 2
    assert rows[1]["classification"] == "review"
    assert rows[1]["before"]["expression"] == rows[1]["after"]["expression"] == "generated"
    assert (
        rows[1]["after"]["unresolved"][0]["references"]["generated"]["declaration"]["expression"]
        == "generated = make_cases(2)"
    )


def test_membership_deleted_declaration_has_independent_change_row(membership_spec):
    spec = membership_spec
    source = _CONTRACT_ROOT.replace("imports=[api, retained]", "imports=[], scenarios=[extra]")
    entry = _membership_base(
        spec, source.replace("from .contracts import public as api, retained, unused\n", "")
    )
    entry.write_text(
        entry.read_text().replace(", extra,", ",").replace("scenarios=[extra]", "scenarios=[]")
    )
    checks = spec / "checks.py"
    checks.write_text(checks.read_text().replace("extra = Scenario(action=act)\n", ""))
    report = _cli(spec)
    assert report["changed_checks"][0]["component"] == "declaration"
    assert report["changed_checks"][0]["key"] == "book/checks.py:extra"
    assert report["membership_review"] == [
        _membership_row("scenarios", "extra", "extra", "spec.py:root", 3, "extra")
    ]


@pytest.mark.parametrize("adding", [True, False])
def test_action_membership_resolves_named_actions_in_both_directions(membership_spec, adding):
    spec = membership_spec
    checks = spec / "checks.py"
    checks.write_text(checks.read_text() + "approve = alias = analint.Action(id='approval')\n")
    source = (
        "from analint import Spec\n"
        "from .checks import act, alias as approval\n"
        "import book.checks\n"
        "root = Spec(actions=[act, approval, book.checks.approve])\n"
    )
    unregistered = source.replace("act, approval, book.checks.approve", "act")
    entry = _membership_base(spec, unregistered if adding else source)
    entry.write_text(source if adding else unregistered)
    report = _cli(spec)
    row = _membership_row("actions", "approve", "approval", "spec.py:root", 4, "approval")
    if adding:
        row.update(classification="added", before=None, after=row["before"])
    assert report["action_membership_review"] == [row]
    assert report["changed_action_rules"] == report["membership_review"] == []


@pytest.mark.parametrize("adding", [True, False])
def test_action_membership_from_contract_import(membership_spec, adding):
    spec = membership_spec
    contracts = spec / "contracts.py"
    contracts.write_text(
        contracts.read_text().replace("import case as example", "import act, case as example")
        + "payments = Contract(actions=[act])\n"
    )
    source = (
        "from analint import Spec\n"
        "from .contracts import payments as api, unused\n"
        "root = Spec(imports=[api])\n"
    )
    unregistered = source.replace("[api]", "[]")
    entry = _membership_base(spec, unregistered if adding else source)
    entry.write_text(source if adding else unregistered)
    report = _cli(spec)
    row = _membership_row("actions", "act", "act", "contracts.py:payments", 7, "act")
    if adding:
        row.update(classification="added", before=None, after=row["before"])
    assert report["action_membership_review"] == [row]
    assert report["changed_action_rules"] == report["membership_review"] == []


def test_action_membership_ignores_moves_duplicates_and_unused_contracts(membership_spec):
    spec = membership_spec
    contracts = spec / "contracts.py"
    contracts.write_text(
        "from analint import Action, Contract\n"
        "from .checks import act\n"
        "other = Action()\n"
        "private = Action()\n"
        "public = Contract(actions=[act])\n"
        "unused = Contract(actions=[])\n"
    )
    source = (
        "from analint import Spec\n"
        "from .checks import act\n"
        "from .contracts import public, unused, other\n"
        "root = Spec(actions=[act, other, act], imports=[public, public])\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(source.replace("actions=[act, other, act]", "actions=[other]"))
    contracts.write_text(contracts.read_text().replace("actions=[]", "actions=[private]"))
    assert _cli(spec)["action_membership_review"] == []
    entry.write_text(
        source.replace("actions=[act, other, act]", "actions=[other, act]").replace(
            "imports=[public, public]", "imports=[]"
        )
    )
    assert _cli(spec)["action_membership_review"] == []


@pytest.mark.parametrize("adding", [True, False])
@pytest.mark.parametrize("opaque", ["actions=generated", "imports=[unknown]"])
def test_action_membership_opposite_opaque_registration(membership_spec, adding, opaque):
    spec = membership_spec
    source = "from analint import Spec\nfrom .checks import act\nroot = Spec(actions=[act])\n"
    uncertain = source.replace("actions=[act]", opaque)
    entry = _membership_base(spec, uncertain if adding else source)
    entry.write_text(source if adding else uncertain)
    rows = _cli(spec)["action_membership_review"]
    named, unresolved = rows
    assert named["key"] == "book/checks.py:act"
    assert named["classification"] == unresolved["classification"] == "review"
    explicit, opaque_side = ("after", "before") if adding else ("before", "after")
    assert named[explicit]["expression"] == "act"
    assert named[opaque_side]["expression"] == opaque.split("=", 1)[1]
    assert named[opaque_side]["unresolved"]
    assert unresolved["category"] == opaque.split("=", 1)[0]


def test_action_membership_changed_opaque_list_with_unchanged_registration(membership_spec):
    spec = membership_spec
    source = (
        "from analint import Spec\nfrom .checks import act\n"
        "generated = make_actions()\n"
        "root = Spec(actions=generated)\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text("# Comment\n" + source)
    assert _cli(spec)["action_membership_review"] == []
    entry.write_text(source.replace("make_actions()", "make_actions(2)"))
    (row,) = _cli(spec)["action_membership_review"]
    assert row["classification"] == "review" and row["category"] == "actions"
    assert "key" not in row
    assert row["before"]["expression"] == row["after"]["expression"] == "generated"
    assert (
        row["after"]["unresolved"][0]["references"]["generated"]["declaration"]["expression"]
        == "generated = make_actions(2)"
    )


def test_action_membership_addition_with_unchanged_opaque_list(membership_spec):
    source = (
        "from analint import Spec\nfrom .checks import act\n"
        "root = Spec(actions=[*generated], queries=make_queries())\n"
    )
    entry = _membership_base(membership_spec, source)
    entry.write_text(source.replace("[*generated]", "[*generated, act]"))
    report = _cli(membership_spec)
    (row,) = report["action_membership_review"]
    assert row["classification"] == "review" and row["key"] == "book/checks.py:act"
    assert row["before"]["expression"] == "[*generated]"
    assert row["after"]["expression"] == "act"
    assert report["membership_review"] == []


@pytest.mark.parametrize(
    "expression,chain",
    [
        ("make_rule()", []),
        ("p", ["p"]),
        ("forwarded", ["forwarded", "p"]),
    ],
)
def test_unresolved_check_helper_body(spec, expression, chain):
    source = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "def make_rule():\n"
        "    return Box.n > 0\n"
        "p = make_rule()\n"
        "forwarded = p\n"
        f"safe = Invariant({expression}, id='safety')\n"
    )
    report = _guards(
        spec, source, source.replace("before-executed", "after-executed").replace("> 0", ">= 0")
    )
    assert report["changed_checks"] == report["check_dependency_review"] == []
    assert report["unresolved_check_review"] == [
        {
            **_check_row(
                "safe",
                "invariant",
                "expression",
                "review",
                {
                    "key": "book/actions.py:make_rule",
                    **_at("def make_rule():\n    return Box.n > 0", 3),
                },
                {
                    "key": "book/actions.py:make_rule",
                    **_at("def make_rule():\n    return Box.n >= 0", 3),
                },
                check_id="safety",
            ),
            "reason": "opaque_dependency",
            "chain": _chain(*(f"book/actions.py:{name}" for name in chain)),
        }
    ]
    assert report == impact("HEAD", spec)
    for marker in ("before-executed", "after-executed", "executed"):
        assert not (spec / marker).exists()


@pytest.mark.parametrize("contract", [False, True])
@pytest.mark.parametrize("aliased", [False, True])
def test_unresolved_generated_registrations(spec, contract, aliased):
    (spec / "actions.py").write_text(
        "from analint import Scenario\n"
        "def make_cases():\n"
        "    return [Scenario(expected=Expect.FAIL)]\n"
        "cases = make_cases()\n"
    )
    (spec / "contracts.py").write_text(
        "from .actions import cases\n"
        "public = Contract(scenarios=cases)\n"
        "unused = Contract(scenarios=cases)\n"
    )
    source = (
        "from .contracts import public\nmodel = Spec(imports=[public])\n"
        if contract
        else "from .actions import cases\nmodel = Spec(scenarios=cases)\n"
    )
    if aliased:
        contracts = spec / "contracts.py"
        contracts.write_text(
            "from analint import Contract as Fragment\n"
            + contracts.read_text().replace("Contract(", "Fragment(")
        )
        source = "import analint as a\n" + source.replace("Spec(", "a.Spec(")
    entry = _membership_base(spec, source)
    actions = spec / "actions.py"
    actions.write_text(actions.read_text().replace("Expect.FAIL", "Expect.PASS"))
    report = _cli(spec)
    assert report["changed_checks"] == report["check_dependency_review"] == []
    assert report["membership_review"] == []
    [row] = report["unresolved_check_review"]
    assert row["key"] == ("book/contracts.py:public" if contract else "book/spec.py:model")
    assert row["component"] == "scenarios"
    assert row["classification"] == "review"
    assert row["chain"] == _chain("book/actions.py:cases")
    assert row["before"] == {
        "key": "book/actions.py:make_cases",
        **_at("def make_cases():\n    return [Scenario(expected=Expect.FAIL)]", 2),
    }
    assert row["after"] == {
        "key": "book/actions.py:make_cases",
        **_at("def make_cases():\n    return [Scenario(expected=Expect.PASS)]", 2),
    }
    assert report == impact("HEAD", entry)


def test_aliased_checks_follow_static_and_opaque_dependencies(spec):
    source = (
        "from analint import Invariant as Check\n"
        "import analint as a\n"
        "p = Box.n > 0\n"
        "def rule(): return Box.n < 2\n"
        "safe = Check(p, 'label', 'safety')\n"
        "goal = a.Reachable(rule(), [], [], 'goal/id')\n"
    )
    report = _guards(spec, source, source.replace("> 0", ">= 0").replace("< 2", "< 3"))
    assert report["changed_checks"] == []
    assert report["check_dependency_review"] == [
        _check_row(
            "safe",
            "invariant",
            "expression",
            "review",
            {"key": "book/actions.py:p", **_at("Box.n > 0", 3)},
            {"key": "book/actions.py:p", **_at("Box.n >= 0", 3)},
            check_id="safety",
        )
    ]
    assert report["unresolved_check_review"] == [
        {
            **_check_row(
                "goal",
                "reachable",
                "predicate",
                "review",
                {"key": "book/actions.py:rule", **_at("def rule():\n    return Box.n < 2", 4)},
                {"key": "book/actions.py:rule", **_at("def rule():\n    return Box.n < 3", 4)},
                check_id="goal/id",
            ),
            "reason": "opaque_dependency",
            "chain": [],
        }
    ]


def test_unresolved_imported_inputs_cycles_and_generated_assertions(spec):
    (spec / "domain.py").write_text("LIMIT = 5\n")
    (spec / "helpers.py").write_text(
        "from . import domain as rules\n"
        "def make_rule(): return Box.n >= rules.LIMIT\n"
        "def other(): return make_rule()\n"
        "def cycle(): return [cycle(), other(), make_rule()]\n"
    )
    (spec / "actions.py").write_text(
        "from .helpers import cycle, make_rule\n"
        "LIMIT = 100\n"
        "generated = [make_rule() for LIMIT in range(2)]\n"
        "case = Scenario(then=[*generated, *cycle(), make_rule(), make_rule()])\n"
        "safe = Invariant(make_rule())\n"
    )
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "generated assertions", "--no-gpg-sign")
    (spec / "domain.py").write_text("# moved\nLIMIT = 4\n")
    report = _cli(spec)
    assert report["changed_checks"] == report["check_dependency_review"] == []
    rows = report["unresolved_check_review"]
    assert [(row["id"], row["component"]) for row in rows] == [
        ("case", "then"),
        ("safe", "expression"),
    ]
    for row in rows:
        assert row["chain"] == _chain("book/helpers.py:make_rule")
        assert row["before"] == {"key": "book/domain.py:LIMIT", **_at("LIMIT = 5", 1)}
        assert row["after"] == {"key": "book/domain.py:LIMIT", **_at("LIMIT = 4", 2)}
        assert row["classification"] == "review"
    assert report == impact("HEAD", spec)


def test_unresolved_generated_assertion_list_inputs(spec):
    source = (
        "limits = [1, 2]\n"
        "generated = [Box.n >= limit for limit in limits]\n"
        "case = Scenario(then=generated)\n"
    )
    report = _guards(spec, source, source.replace("[1, 2]", "[1]"))
    [row] = report["unresolved_check_review"]
    assert row["component"] == "then"
    assert row["chain"] == _chain("book/actions.py:generated")
    assert row["before"] == {"key": "book/actions.py:limits", **_at("limits = [1, 2]", 1)}
    assert row["after"] == {"key": "book/actions.py:limits", **_at("limits = [1]", 1)}
    assert row["classification"] == "review"


def test_unresolved_helper_input_rebinding(spec):
    (spec / "domain.py").write_text("LIMIT = 5\n")
    (spec / "other.py").write_text("LIMIT = 5\n")
    helpers = spec / "helpers.py"
    helpers.write_text("from .domain import LIMIT as limit\ndef rule(): return Box.n > limit\n")
    (spec / "actions.py").write_text("from .helpers import rule\nsafe = Invariant(rule())\n")
    _git(spec, "add", ".")
    _git(spec, "commit", "-m", "helper import", "--no-gpg-sign")
    helpers.write_text(helpers.read_text().replace(".domain", ".other"))
    [row] = _cli(spec)["unresolved_check_review"]
    assert row["chain"] == _chain("book/helpers.py:rule")
    assert row["before"] == {"key": "book/domain.py:LIMIT", **_at("LIMIT = 5", 1)}
    assert row["after"] == {"key": "book/other.py:LIMIT", **_at("LIMIT = 5", 1)}


def test_unresolved_starred_list_tracked_edit(spec):
    source = (
        "assertions = [Box.n > 0]\n"
        "assertions.append(Box.n < 2)\n"
        "case = Scenario(then=[*assertions])\n"
    )
    [row] = _guards(spec, source, source.replace("append(Box.n < 2)", "pop()"))[
        "unresolved_check_review"
    ]
    assert row["component"] == "then"
    assert row["classification"] == "review"
    assert row["before"]["edits"] == [_at("assertions.append(Box.n < 2)", 2)]
    assert row["after"]["edits"] == [_at("assertions.pop()", 2)]


def test_unresolved_explicit_action_checks_are_independent(spec):
    source = (
        "def rule(): return Box.n > 0\n"
        "def other(): return Box.n < 2\n"
        "options = {}\n"
        "act = Action(post=[rule()], ensures=[other()], pre=[other()], **options)\n"
        "case = Scenario(action=act)\n"
        "journey = Flow([], [Refused(act)])\n"
    )
    rows = _guards(spec, source, source.replace("return Box.n > 0", "return Box.n >= 0"))[
        "unresolved_check_review"
    ]
    assert [(row["id"], row["component"]) for row in rows] == [("act", "post")]


def test_unresolved_unpacking_and_explicit_components(spec):
    source = (
        "class Box(Entity): n: int\n"
        "defaults = {'n': 1}\n"
        "def make_options(): return {'expected': Expect.FAIL}\n"
        "options = make_options()\n"
        "fixtures = [Box(**defaults)]\n"
        "case = Scenario(given=[Box(**defaults)], **options)\n"
        "query = Reachable(True, given=fixtures)\n"
        "assertions = [Box.n > 0]\n"
        "safe = Invariant(*assertions)\n"
    )
    report = _guards(
        spec,
        source,
        source.replace("'n': 1", "'n': 2")
        .replace("Expect.FAIL", "Expect.PASS")
        .replace("Box.n > 0", "Box.n >= 0"),
    )
    rows = report["unresolved_check_review"]
    assert [(row["id"], row["component"], row["after"]["key"]) for row in rows] == [
        ("case", "declaration", "book/actions.py:make_options"),
        ("case", "given", "book/actions.py:defaults"),
        ("query", "given", "book/actions.py:defaults"),
        ("safe", "declaration", "book/actions.py:assertions"),
    ]
    assert rows[0]["chain"] == _chain("book/actions.py:options")
    assert rows[2]["chain"] == _chain("book/actions.py:fixtures")
    assert all(row["classification"] == "review" for row in rows)


def test_unresolved_registration_options_review_once(spec):
    source = (
        "def options(): return {'scenarios': []}\n"
        "api = Contract(**options())\n"
        "model = Spec(imports=[api], **options())\n"
    )
    entry = _membership_base(spec, source)
    entry.write_text(source.replace("'scenarios': []", "'scenarios': [example]"))
    rows = _cli(spec)["unresolved_check_review"]
    assert [(row["key"], row["component"]) for row in rows] == [
        ("book/spec.py:model", "declaration"),
        ("book/spec.py:api", "declaration"),
    ]


def test_unresolved_review_ignores_static_additions_and_unrelated_edits(spec):
    source = (
        "from analint import Action as MakeAction\n"
        "def unused(): return 1\n"
        "def label(): return 'old'\n"
        "def make_rule(): return Box.n > 0\n"
        "p = Box.n > 0\n"
        "q = Box.n > 1\n"
        "checks = [p, make_rule()]\n"
        "act = MakeAction(pre=[p])\n"
        "act_alias = act\n"
        "case = Scenario(action=act_alias, then=checks, name=label())\n"
        "steps = [act_alias, Refused(act)]\n"
        "journey = Flow([], [*steps, Assert(p)])\n"
        "safe = Invariant(make_rule(), label=label())\n"
    )
    report = _guards(
        spec,
        source,
        "# moved\n"
        + source.replace("return 1", "return 2")
        .replace("'old'", "'new'")
        .replace("return Box.n > 0", "return ( Box.n > 0 )")
        .replace("checks = [p, make_rule()]", "checks = [q, make_rule(), p]")
        .replace("pre=[p]", "pre=[q]"),
    )
    assert report["unresolved_check_review"] == []


def test_action_rules_record_last_guard_and_effect_without_execution(spec):
    before = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('before-executed').touch()\n"
        "stop = Action(id='payment/capture',\n"
        "    pre=Payment.reviewed == True,\n"
        "    effect=Set(Payment.paid, True),\n"
        "    post=[Payment.paid == True], ensures=[Old(Payment.reviewed)],\n"
        "    explore_pre=[Payment.open == True])\n"
    )
    after = (
        "from pathlib import Path\n"
        "Path(__file__).with_name('after-executed').touch()\n"
        "stop = Action(id='payment/capture', effect=None, post=[])\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_action_rules"] == [
        _check_row(
            "stop",
            "action",
            "pre",
            "removed",
            _at("Payment.reviewed == True", 4, 0),
            None,
            check_id="payment/capture",
        ),
        _check_row(
            "stop",
            "action",
            "effect",
            "removed",
            _at("Set(Payment.paid, True)", 5, 0),
            None,
            check_id="payment/capture",
        ),
    ]
    assert report["changed_checks"] == [
        _check_row(
            "stop",
            "action",
            "post",
            "removed",
            _at("Payment.paid == True", 6, 0),
            None,
            check_id="payment/capture",
        ),
        _check_row(
            "stop",
            "action",
            "ensures",
            "removed",
            _at("Old(Payment.reviewed)", 6, 0),
            None,
            check_id="payment/capture",
        ),
        _check_row(
            "stop",
            "action",
            "explore_pre",
            "removed",
            _at("Payment.open == True", 7, 0),
            None,
            check_id="payment/capture",
        ),
    ]
    assert report["changed"] == ["book/actions.py:stop"]
    assert report == impact("HEAD", spec)
    for marker in ("before-executed", "after-executed", "executed"):
        assert not (spec / marker).exists()


def test_action_rule_occurrences_and_replacements(spec):
    before = "stop = Action(pre=[Box.n >= 1, p, p, q], effect=[e, e, f])\nclose = Action()\n"
    after = (
        "# shifted\n"
        "stop = Action(pre=[Box.n >= 2, p, q, r, r], effect=[f, e])\n"
        "close = Action(pre=True, effect=Add(Box.n, 1))\n"
    )
    assert _guards(spec, before, after)["changed_action_rules"] == [
        _check_row("close", "action", "pre", "added", None, _at("True", 3, 0)),
        _check_row("close", "action", "effect", "added", None, _at("Add(Box.n, 1)", 3, 0)),
        _check_row(
            "stop", "action", "pre", "review", _at("Box.n >= 1", 1, 0), _at("Box.n >= 2", 2, 0)
        ),
        _check_row("stop", "action", "pre", "review", _at("p", 1, 2), _at("r", 2, 3)),
        _check_row("stop", "action", "pre", "added", None, _at("r", 2, 4)),
        _check_row("stop", "action", "effect", "removed", _at("e", 1, 1), None),
    ]


def test_action_rule_order_tracks_relative_guard_order_only(spec):
    before = (
        "stop = Action(pre=[p, q, p], effect=[e, f, e])\n"
        "close = Action(pre=[q, p])\n"
        "shrink = Action(pre=[p, q, p])\n"
    )
    after = (
        "stop = Action(pre=[q, p, p], effect=[f, e, e])\n"
        "close = Action(pre=[p, q, p])\n"
        "shrink = Action(pre=[q, p])\n"
    )
    assert _guards(spec, before, after)["changed_action_rules"] == [
        _check_row("close", "action", "pre", "added", None, _at("p", 2, 0)),
        _check_row("shrink", "action", "pre", "removed", _at("p", 3, 0), None),
        _check_row("stop", "action", "pre", "review", _at("p", 1, 0), _at("p", 1, 1)),
        _check_row("stop", "action", "pre", "review", _at("q", 1, 1), _at("q", 1, 0)),
    ]


def test_action_rule_declaration_changes(spec):
    before = (
        "deleted = Action()\n"
        "factory = Action(id='direct/id', pre=[p], effect=[e])\n"
        "direct = make_action(1)\n"
        "opaque = make_action(1)\n"
        "left, right = Action(), Action()\n"
        "for i in items: save(Action(pre=[p]))\n"
    )
    after = (
        "added: Action = analint.Action(id='added/id', pre=[p], effect=[e])\n"
        "empty = Action()\n"
        "factory = make_action()\n"
        "direct = Action(id='new/id')\n"
        "opaque = make_action(2)\n"
        "left, right = Action(pre=[q]), Action(effect=[e])\n"
        "for i in items: save(Action(pre=[q]))\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_action_rules"] == [
        _check_row(
            "added",
            "action",
            "declaration",
            "added",
            None,
            _at(after.splitlines()[0], 1),
            check_id="added/id",
        ),
        _check_row(
            "deleted", "action", "declaration", "removed", _at(before.splitlines()[0], 1), None
        ),
        _check_row(
            "direct",
            "action",
            "declaration",
            "review",
            _at(before.splitlines()[2], 3),
            _at(after.splitlines()[3], 4),
            check_id="new/id",
        ),
        _check_row("empty", "action", "declaration", "added", None, _at("empty = Action()", 2)),
        _check_row(
            "factory",
            "action",
            "declaration",
            "review",
            _at(before.splitlines()[1], 2),
            _at(after.splitlines()[2], 3),
            check_id="direct/id",
        ),
    ]
    assert report["changed_checks"] == []
    assert report["loop_review"] == [{"path": "book/actions.py", "before": [6], "after": [7]}]


def test_action_rule_emissions_parameters_and_binding_filters(spec):
    before = "stop = Action(emits=[Signal(code=1)], params=[src], where=src != dst)\n"
    after = "stop = Action(emits=[Signal(code=2)], params=[src, dst], where=src == dst)\n"
    assert _guards(spec, before, after)["changed_action_rules"] == [
        _check_row(
            "stop",
            "action",
            "emits",
            "review",
            _at("[Signal(code=1)]", 1),
            _at("[Signal(code=2)]", 1),
        ),
        _check_row("stop", "action", "params", "review", _at("[src]", 1), _at("[src, dst]", 1)),
        _check_row("stop", "action", "where", "review", _at("src != dst", 1), _at("src == dst", 1)),
    ]


def test_action_rule_opaque_inputs_and_independent_components(spec):
    before = (
        "stop = Action(pre=guards, effect=[*writes], emits=signals(1))\n"
        "close = Action(pre=[p], effect=[e], **options)\n"
        "unknown = Action(pre=make_rule(1), **options)\n"
        "unpacked = Action(**options, pre=[p], effect=[e])\n"
        "wrapped = Action(pre=make_rule())\n"
    )
    after = (
        "stop = Action(pre=[], effect=[], emits=signals(2))\n"
        "close = Action(effect=[f], **options)\n"
        "unknown = Action(pre=make_rule(2), effect=[e], **options)\n"
        "unpacked = Action(**new_options, pre=[q], effect=[])\n"
        "wrapped = Action(pre=[make_rule()])\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_action_rules"] == [
        _check_row("close", "action", "pre", "review", _at("[p]", 2), None),
        _check_row("close", "action", "effect", "review", _at("e", 2, 0), _at("f", 2, 0)),
        _check_row("stop", "action", "pre", "review", _at("guards", 1), _at("[]", 1)),
        _check_row("stop", "action", "effect", "review", _at("[*writes]", 1), _at("[]", 1)),
        _check_row("stop", "action", "emits", "review", _at("signals(1)", 1), _at("signals(2)", 1)),
        _check_row(
            "unknown", "action", "pre", "review", _at("make_rule(1)", 3), _at("make_rule(2)", 3)
        ),
        _check_row("unknown", "action", "effect", "review", None, _at("[e]", 3)),
        _check_row(
            "unpacked",
            "action",
            "declaration",
            "review",
            _at(before.splitlines()[3].partition(" = ")[2], 4),
            _at(after.splitlines()[3].partition(" = ")[2], 4),
        ),
        _check_row("unpacked", "action", "pre", "review", _at("p", 4, 0), _at("q", 4, 0)),
        _check_row("unpacked", "action", "effect", "removed", _at("e", 4, 0), None),
        _check_row(
            "wrapped", "action", "pre", "review", _at("make_rule()", 5), _at("[make_rule()]", 5)
        ),
    ]
    assert report["changed_checks"] == [
        _check_row(
            "unpacked",
            "action",
            "declaration",
            "review",
            _at(before.splitlines()[3].partition(" = ")[2], 4),
            _at(after.splitlines()[3].partition(" = ")[2], 4),
        ),
    ]


def test_action_rule_constructor_aliases_resolve_per_revision(spec):
    before = (
        "from analint.models.action import Action as Make\n"
        "from analint import Delete as Drop\n"
        "from elsewhere import Action as Other\n"
        "stop: Make = Make(pre=Box.n >= 1, effect=Drop(slot))\n"
        "close = Other()\n"
    )
    after = (
        "import analint as a\n"
        "from analint import Action as Other\n"
        "stop: a.Action = a.Action(pre=Box.n >= 2, effect=None)\n"
        "close = Other()\n"
    )
    assert _guards(spec, before, after)["changed_action_rules"] == [
        _check_row(
            "close",
            "action",
            "declaration",
            "review",
            {**_at("close = Other()", 5), "constructor": None},
            {**_at("close = Other()", 4), "constructor": "Action"},
        ),
        _check_row(
            "stop", "action", "pre", "review", _at("Box.n >= 1", 4, 0), _at("Box.n >= 2", 3, 0)
        ),
        _check_row("stop", "action", "effect", "removed", _at("Drop(slot)", 4, 0), None),
    ]


def test_action_rule_benign_edits(spec):
    before = (
        "from analint import Action as Make\n"
        "p = Box.n > 0\n"
        "class Signal(Event): pass\n"
        "stop: Make = Make(id='old', name='old', description='old', tags=['old'], family='old', "
        "pre=Not(Box.flag), effect=Set(Box.n, 0), emits=Signal(), params=src, where=src != dst)\n"
        "close = Make(pre=None, effect=[], emits=None, params=[], where=None)\n"
        "opaque = Make(**options, pre=rules, effect=[e, f], post=[p])\n"
        "shared = Make(pre=[p])\n"
        "model = Spec(actions=[stop, close])\n"
    )
    after = (
        "import analint as a\n"
        "# shifted\n"
        "p = Box.n > 1\n"
        "class Signal(Event): pass\n"
        "stop = a.Action(where=[src != dst], params=[src], emits=[Signal()], effect=[Set(Box.n,0)], "
        "pre=[Not(Box.flag)], id='new', name='new', description='new', tags=[], family='new')\n"
        "close = a.Action()\n"
        "opaque = a.Action(effect=[f,e], pre=rules, post=[p, q], **options)\n"
        "shared = a.Action(pre=[p])\n"
        "model = Spec(actions=[close])\n"
    )
    report = _guards(spec, before, after)
    assert report["changed_action_rules"] == report["changed_checks"] == []
