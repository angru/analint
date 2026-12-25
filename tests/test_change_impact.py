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


def _execution_marker(revision):
    return f"from pathlib import Path\nPath(__file__).with_name('{revision}-executed').touch()\n"


def _assert_not_executed(spec):
    for marker in ("before-executed", "after-executed", "executed"):
        assert not (spec / marker).exists()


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
