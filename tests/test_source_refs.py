"""Navigate named declarations before editing a spec, independently of Git."""

import json

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.mcp_server import refs_target


@pytest.fixture
def book(tmp_path):
    package = tmp_path / "book"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "domain.py").write_text(
        "LIMIT = 5\n"
        "def threshold(amount):\n"
        "    return amount // LIMIT\n"
        "def local(LIMIT):\n"
        "    return LIMIT\n"
    )
    (package / "orders.py").write_text(
        "from .domain import threshold as cap\n"
        "boundary = cap(100)\n"
        "check = (\n"
        "    boundary > 1 and\n"
        "    boundary < 99\n"
        ")\n"
    )
    (package / "other.py").write_text("boundary = 8\n")
    (package / "unused.py").write_text("not valid python !")
    (package / "spec.py").write_text(
        "import book.orders\nfrom . import other\n"
        "result = book.orders.check\n"
        "raise RuntimeError('source lookup must not execute the entry')\n"
    )
    return package


def cli(book, *args, code=0):
    result = CliRunner().invoke(app, ["refs", *args, "-p", str(book)])
    assert result.exit_code == code, result.output
    return json.loads(result.output)


def test_source_refs_follow_aliases_and_report_use_lines(book):
    report = cli(book, "threshold", "--source")
    assert report == refs_target("threshold", str(book), source=True)
    assert report["schema"] == "analint.source_refs/v1"
    assert report["definition"] == {"id": "book/domain.py:threshold", "line": 2}
    assert report["reads"] == [{"id": "book/domain.py:LIMIT", "line": 1, "at": [3]}]
    assert report["used_by"] == [{"id": "book/orders.py:boundary", "line": 2, "at": [2]}]
    assert cli(book, "--source", "LIMIT")["used_by"] == [
        {"id": "book/domain.py:threshold", "line": 2, "at": [3]}
    ]


def test_source_names_must_resolve_uniquely(book):
    ambiguous = cli(book, "--source", "boundary", code=1)
    assert "Ambiguous" in ambiguous["error"]
    assert ambiguous["candidates"] == [
        {"id": "book/orders.py:boundary", "line": 2},
        {"id": "book/other.py:boundary", "line": 1},
    ]
    qualified = cli(book, "--source", ambiguous["candidates"][0]["id"])
    assert qualified["used_by"] == [{"id": "book/orders.py:check", "line": 3, "at": [4, 5]}]
    assert "error" in cli(book, "--source", "../outside.py:boundary", code=1)
    assert cli(book, "check", "--to", "boundary", code=1)["candidates"] == ambiguous["candidates"]


def test_source_chain_is_directional_and_distinguishes_unknown(book):
    report = cli(book / "spec.py", "result", "--to", "LIMIT")
    assert report == refs_target("result", str(book), to="LIMIT")
    assert [item["id"] for item in report["chain"]] == [
        "book/spec.py:result",
        "book/orders.py:check",
        "book/orders.py:boundary",
        "book/domain.py:threshold",
        "book/domain.py:LIMIT",
    ]
    assert cli(book, "LIMIT", "--to", "result")["chain"] == []
    assert "error" in cli(book, "result", "--to", "MISSING", code=1)


def test_standalone_cycles_and_shortest_route(tmp_path):
    (tmp_path / "spec.py").write_text("a = b + c\nb = a + c\nc = 2\n")
    assert [n["id"] for n in cli(tmp_path, "a", "--to", "c")["chain"]] == [
        "spec.py:a",
        "spec.py:c",
    ]
    assert cli(tmp_path, "a", "--to", "a")["chain"] == [{"id": "spec.py:a", "line": 1}]
    (tmp_path / "spec.py").write_text("oops = (")
    assert "spec.py" in cli(tmp_path, "--source", "a", code=1)["error"]


def test_model_first_then_source_for_plain_names(tmp_path):
    (tmp_path / "spec.py").write_text(
        "from analint import Action, Spec\n"
        "LIMIT = 2\n"
        "pay = Action(id='pay')\n"
        "spec = Spec(id='s', name='S', actions=[pay])\n"
    )
    assert cli(tmp_path, "pay")["schema"] == "analint.refs/v1"
    assert cli(tmp_path, "--source", "pay")["schema"] == "analint.source_refs/v1"
    assert cli(tmp_path, "LIMIT") == cli(tmp_path, "--source", "LIMIT")
    assert cli(tmp_path, "LIMIT") == refs_target("LIMIT", str(tmp_path))
    assert "error" in cli(tmp_path, "UNKNOWN", code=1)


def test_mcp_tool_follows_edits_without_executing_the_package(book):
    import asyncio

    pytest.importorskip("mcp")
    from analint.mcp_server import build_server

    server = build_server()

    async def lookup():
        result = await server.call_tool(
            "refs", {"target": "result", "path": str(book), "to": "LIMIT"}
        )
        return json.loads(result[0].text)

    assert asyncio.run(lookup()) == cli(book, "result", "--to", "LIMIT")
    (book / "orders.py").write_text("from .domain import threshold\ncheck = True\n")
    assert asyncio.run(lookup())["chain"] == []
    (book / "orders.py").write_text("check = True\n")
    assert "error" in asyncio.run(lookup())


def test_unregistered_source_declaration_is_not_a_model_action(tmp_path):
    (tmp_path / "spec.py").write_text(
        "from analint import Action, Spec\n"
        "omitted = Action(id='omitted')\n"
        "spec = Spec(id='s', name='S')\n"
    )
    assert cli(tmp_path, "omitted")["schema"] == "analint.source_refs/v1"
    assert "error" in cli(tmp_path, "omitted.bad_field", code=1)
