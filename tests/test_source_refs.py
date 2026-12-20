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
        return json.loads(result.content[0].text)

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


def test_actions_follow_shared_rule_into_loaded_families_and_examples(tmp_path):
    package = tmp_path / "ledger"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "rules.py").write_text(
        "from analint import Entity\n"
        "class Box(Entity):\n    count: int = 0\n"
        "CAP = 5\n"
        "def fits():\n    return Box.count < CAP\n"
    )
    (package / "spec.py").write_text(
        "from analint import Action, Expect, Flow, Param, Refused, Scenario, Spec\n"
        "from .rules import fits as allowed, Box\n"
        "guards = [allowed()]\n"
        "unused = Action(id='not_in_spec', pre=guards)\n"
        "size = Param('size', 1, 2)\n"
        "send = Action(id='deliver', params=[size], pre=guards)\n"
        "alias = send\n"
        "other = Action(id='other')\n"
        "ready = Scenario(id='ready', action=send.bind(size=1), given=[Box()])\n"
        "full = Scenario(id='full', action=send.bind(size=2), given=[Box(count=5)], expected=Expect.FAIL)\n"
        "reject = Flow(id='reject', given=[Box(count=5)], steps=[Refused(send.bind(size=2)), Refused(send.bind(size=1))])\n"
        "spec = Spec(id='s', name='S', actions=[alias, other], scenarios=[ready,full], flows=[reject])\n"
    )
    result = cli(package, "--actions", "CAP")
    assert result == refs_target("CAP", str(package), actions=True)
    assert result["schema"] == "analint.action_refs/v1"
    assert result["actions"] == [
        {
            "id": "deliver",
            "kind": "action_family",
            "binding": "direct",
            "chain": [
                {"id": "ledger/rules.py:CAP", "line": 4},
                {"id": "ledger/rules.py:fits", "line": 5},
                {"id": "ledger/spec.py:guards", "line": 3},
                {"id": "ledger/spec.py:send", "line": 6},
            ],
            "scenarios": ["ready", "full"],
            "flows": ["reject"],
        }
    ]
    assert cli(package, "--actions", "ledger/rules.py:CAP")["actions"] == result["actions"]
    assert cli(package, "--actions", "unused")["actions"] == []
    assert "error" in cli(package, "--actions", "unknown", code=1)


def test_actions_distinguish_generated_groups_from_named_siblings(tmp_path):
    (tmp_path / "spec.py").write_text(
        "from analint import Action, Entity, Spec\n"
        "class Box(Entity):\n    n: int = 0\n"
        "CAP = 5\n"
        "guard = Box.n < CAP\n"
        "other = Action(id='unrelated')\n"
        "def make(i):\n    return Action(id=f'a{i}', pre=[guard])\n"
        "group = {i: make(i) for i in range(2)}\n"
        "all_actions = [other, *group.values()]\n"
        "spec = Spec(id='s', name='S', actions=all_actions)\n"
    )
    actions = cli(tmp_path, "CAP", "--actions")["actions"]
    assert [a["id"] for a in actions] == ["a0", "a1"]
    for row in actions:
        assert row["binding"] == "group"
        assert row["scenarios"] == row["flows"] == []
        assert row["chain"][-1]["id"] == "spec.py:group"


def test_actions_never_load_in_static_mode(book):
    for option in (["--source"], ["--to", "LIMIT"]):
        result = CliRunner().invoke(
            app, ["refs", "threshold", "--actions", *option, "-p", str(book)]
        )
        assert result.exit_code == 2
    assert "error" in refs_target("threshold", str(book), source=True, actions=True)
    assert "error" in refs_target("threshold", str(book), to="LIMIT", actions=True)
    assert cli(book, "--actions", "threshold", code=3)["error"] == "no spec found"


def test_action_chain_through_an_accumulated_expression(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        "from analint import Action, Entity, If, Spec\n"
        "class Cart(Entity):\n"
        "    items: int = 0\n"
        "subtotal = Cart.items * 10\n"
        "schedule = {20: 2, 50: 5}\n"
        "threshold = 100\n"
        "fee = 0\n"
        "for threshold, amount in reversed(schedule.items()):\n"
        "    fee = If(subtotal >= threshold, amount, fee)\n"
        "pay = Action(pre=[fee > 0])\n"
        "spec = Spec(id='shop', name='Shop', entities=[Cart], actions=[pay])\n"
    )
    reads = cli(path, "--source", "fee")["reads"]
    assert reads == [
        {"id": "spec.py:schedule", "line": 5, "at": [8]},
        {"id": "spec.py:subtotal", "line": 4, "at": [9]},
    ]
    assert cli(path, "--source", "threshold")["used_by"] == []
    for key in ("subtotal", "schedule"):
        (action,) = cli(path, "--actions", key)["actions"]
        assert action["id"] == "pay"
        assert [node["id"] for node in action["chain"]] == [
            f"spec.py:{key}",
            "spec.py:fee",
            "spec.py:pay",
        ]


def test_loop_does_not_assign_every_read_to_every_name(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        "x = 1\ny = 2\na = b = 0\n"
        "for i in [1]:\n    a = a + x\n    b = b + y\n"
        "for j in [1]:\n    new = x\n"
        "raise RuntimeError('static only')\n"
    )
    assert cli(path, "--source", "x")["used_by"] == []
    assert "error" in cli(path, "--source", "new", code=1)
