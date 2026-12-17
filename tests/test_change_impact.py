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

    response = asyncio.run(build_server().call_tool("impact", {"base": "main", "path": str(spec)}))
    assert json.loads(response[0].text) == _cli(spec)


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
