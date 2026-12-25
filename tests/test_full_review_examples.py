"""Before-change corpus for full review on copies of the real examples.

Baseline at 2be5233 (including #264), measured as insertions minus deletions:
    git diff --shortstat ea579e7 2be5233 -- src    # 4836 - 129 = +4707
    git diff --shortstat ea579e7 2be5233 -- tests  # 7221 - 17  = +7204
The observed verdicts are historical data. Keep them when a gap is fixed.
"""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import pytest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"

Edit = tuple[str, str, str]


@dataclass(frozen=True)
class Case:
    name: str
    example: str
    edits: tuple[Edit, ...]
    observed: tuple[str, str]
    target_full: str
    failed: tuple[str, ...] = ()
    # Each probe independently modifies the edited model and checks ordinary verdicts.
    probes: tuple[tuple[tuple[Edit, ...], tuple[str, ...]], ...] = ()


MOVE_WITH_GUARD = '    name="Move Card to Column",\n    pre=[\n        acting_user_is_active,\n'
MOVE_WITHOUT_GUARD = '    name="Move Card to Column",\n    pre=[\n'
REMOVE_MOVE_GUARD = ("actions.py", MOVE_WITH_GUARD, MOVE_WITHOUT_GUARD)
INACTIVE_MOVE = """
sc_move_inactive = Scenario(
    id="move-card/inactive-user",
    action=move_card,
    given=[
        User(id="u2", email="u2@example.com", is_active=False),
        _active_board(),
        _member_membership("u2", "b1"),
        _active_card("b1", "col-todo", CardStatus.TODO),
        _column("col-inprogress", "b1"),
    ],
    then=[Card.status == CardStatus.IN_PROGRESS, Card.column_id == "col-inprogress"],
    expected=Expect.PASS,
)

"""
STOCK_EFFECT = "        Subtract(Product.stock, 1),\n"
REMOVE_STOCK = ("spec.py", STOCK_EFFECT, "")
REMOVE_BALANCE = ("spec.py", "        Subtract(Wallet.balance, Order.total),\n", "")
DOUBLE_STOCK_EFFECT = "        Subtract(Product.stock, 2),\n"
DOUBLE_STOCK = ("spec.py", STOCK_EFFECT, DOUBLE_STOCK_EFFECT)
CHECKOUT_SCENARIOS = "    scenarios=[sc_happy, sc_no_funds, sc_no_stock, sc_already_paid],"
STOCK_SCENARIO = """
sc_stock = Scenario(
    id="checkout/stock",
    action=checkout,
    given=[
        Order(id="o1", total=50.0, status=OrderStatus.PENDING, customer_id="c1"),
        Wallet(balance=100.0, customer_id="c1"),
        Product(stock=5, price=50.0, name="Widget"),
    ],
    then=[Product.stock {assertion}],
    expected=Expect.PASS,
)

"""


def stock_check(assertion):
    return (
        (
            "spec.py",
            "paid_is_reachable = Reachable(",
            STOCK_SCENARIO.format(assertion=assertion) + "paid_is_reachable = Reachable(",
        ),
        (
            "spec.py",
            CHECKOUT_SCENARIOS,
            CHECKOUT_SCENARIOS.replace("sc_already_paid]", "sc_already_paid, sc_stock]"),
        ),
    )


DISCOUNT = """
discount = Action(
    pre=[Product.price > 10.0],
    effect=[Set(Product.price, 10.0)],
)
sc_discount_ok = Scenario(
    id="discount/happy",
    action=discount,
    given=[Product(stock=5, price=50.0, name="Widget")],
    then=[Product.price == 10.0],
    expected=Expect.PASS,
)
sc_discount_refused = Scenario(
    id="discount/already-discounted",
    action=discount,
    given=[Product(stock=5, price=10.0, name="Widget")],
    expected=Expect.FAIL,
)

"""

# Observed (ordinary, full) and intended full verdict are separate columns.
CASES = [
    Case(
        "format-comment",
        "ecommerce",
        (
            (
                "spec.py",
                "        Product.stock > 0,",
                "        Product.stock > 0,  # Stock available",
            ),
        ),
        ("PASS", "PASS"),
        "PASS",
    ),
    Case(
        "description",
        "ecommerce",
        (
            (
                "spec.py",
                'description="Customer places an order; all preconditions must hold"',
                'description="Purchase an item using the customer wallet"',
            ),
        ),
        ("PASS", "INCONCLUSIVE"),
        "PASS",
    ),
    Case(
        "named-guard",
        "ecommerce",
        (
            ("spec.py", "checkout = Action(", "in_stock = Product.stock > 0\n\ncheckout = Action("),
            ("spec.py", "        Product.stock > 0,", "        in_stock,"),
        ),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "named-constant",
        "ecommerce",
        (
            ("spec.py", "checkout = Action(", "ITEMS_PER_ORDER = 1\n\ncheckout = Action("),
            ("spec.py", STOCK_EFFECT, "        Subtract(Product.stock, ITEMS_PER_ORDER),\n"),
        ),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "named-card-count",
        "taskboard",
        (
            (
                "actions.py",
                "create_card = Action(",
                "CARDS_PER_CREATION = 1\ncreate_card = Action(",
            ),
            ("actions.py", "Add(Board.card_count, 1)", "Add(Board.card_count, CARDS_PER_CREATION)"),
        ),
        ("PASS", "PASS"),
        "INCONCLUSIVE",
    ),
    Case(
        "remove-move-guard",
        "taskboard",
        (REMOVE_MOVE_GUARD,),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "allow-inactive-move",
        "taskboard",
        (
            REMOVE_MOVE_GUARD,
            (
                "scenarios.py",
                "sc_assign_ok = Scenario(",
                INACTIVE_MOVE + "sc_assign_ok = Scenario(",
            ),
            (
                "spec.py",
                "    sc_move_archived_card,\n    sc_move_card_ok,\n",
                "    sc_move_archived_card,\n    sc_move_card_ok,\n    sc_move_inactive,\n",
            ),
            (
                "spec.py",
                "        sc_move_card_ok,\n",
                "        sc_move_card_ok,\n        sc_move_inactive,\n",
            ),
        ),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(
            ((("actions.py", MOVE_WITHOUT_GUARD, MOVE_WITH_GUARD),), ("move-card/inactive-user",)),
        ),
    ),
    Case(
        "remove-stock-effect",
        "ecommerce",
        (REMOVE_STOCK,),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=((stock_check("== 4"), ("checkout/stock",)),),
    ),
    Case(
        "remove-check-registration",
        "ecommerce",
        (("spec.py", CHECKOUT_SCENARIOS, CHECKOUT_SCENARIOS.replace("sc_no_stock, ", "")),),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "weaken-assertion",
        "ecommerce",
        (("spec.py", "        Wallet.balance == 50.0,", "        Wallet.balance >= 0.0,"),),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(((REMOVE_BALANCE,), ()),),
    ),
    Case(
        "reverse-expectation",
        "taskboard",
        (
            (
                "actions.py",
                '    name="Invite Member to Board",\n    pre=[\n        acting_user_is_active,\n',
                '    name="Invite Member to Board",\n    pre=[\n',
            ),
            (
                "scenarios.py",
                '        Membership(user_id="u99", board_id="b1", role=MemberRole.OWNER),\n'
                "    ],\n    expected=Expect.FAIL,",
                '        Membership(user_id="u99", board_id="b1", role=MemberRole.OWNER),\n'
                "    ],\n    expected=Expect.PASS,",
            ),
            (
                "scenarios.py",
                'name="Inactive user cannot perform any action"',
                'name="Inactive owner can invite a member"',
            ),
        ),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "double-stock-uncovered",
        "ecommerce",
        (DOUBLE_STOCK,),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
    ),
    Case(
        "double-stock-exact-check",
        "ecommerce",
        (DOUBLE_STOCK, *stock_check("== 3")),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(
            ((("spec.py", DOUBLE_STOCK_EFFECT, ""),), ("checkout/stock",)),
            ((("spec.py", DOUBLE_STOCK_EFFECT, STOCK_EFFECT),), ("checkout/stock",)),
        ),
    ),
    Case(
        "double-stock-weak-check",
        "ecommerce",
        (DOUBLE_STOCK, *stock_check("< 5")),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(
            ((("spec.py", DOUBLE_STOCK_EFFECT, ""),), ("checkout/stock",)),
            ((("spec.py", DOUBLE_STOCK_EFFECT, STOCK_EFFECT),), ()),
        ),
    ),
    Case(
        "double-stock-missed-deletion",
        "ecommerce",
        (DOUBLE_STOCK, *stock_check("!= 4")),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(
            ((("spec.py", DOUBLE_STOCK_EFFECT, ""),), ()),
            ((("spec.py", DOUBLE_STOCK_EFFECT, STOCK_EFFECT),), ("checkout/stock",)),
        ),
    ),
    Case(
        "real-failure",
        "ecommerce",
        (REMOVE_BALANCE,),
        ("FAIL", "FAIL"),
        "FAIL",
        failed=("checkout/happy",),
    ),
    Case(
        "add-scenario",
        "ecommerce",
        stock_check("== 4"),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(((REMOVE_STOCK,), ("checkout/stock",)),),
    ),
    Case(
        "add-action-and-scenarios",
        "ecommerce",
        (
            (
                "spec.py",
                "paid_is_reachable = Reachable(",
                DISCOUNT + "paid_is_reachable = Reachable(",
            ),
            ("spec.py", "    actions=[checkout],", "    actions=[checkout, discount],"),
            (
                "spec.py",
                CHECKOUT_SCENARIOS,
                CHECKOUT_SCENARIOS.replace(
                    "sc_already_paid]", "sc_already_paid, sc_discount_ok, sc_discount_refused]"
                ),
            ),
        ),
        ("PASS", "INCONCLUSIVE"),
        "INCONCLUSIVE",
        probes=(
            (
                (("spec.py", "    pre=[Product.price > 10.0],\n", ""),),
                ("discount/already-discounted",),
            ),
            ((("spec.py", "    effect=[Set(Product.price, 10.0)],\n", ""),), ("discount/happy",)),
        ),
    ),
]
# Observed wall time on the same edit: ordinary 0.477s, full 28.779s.
OAUTH = Case(
    "remove-code-id",
    "oauth",
    (("protocol.py", "        Set(code.code_id, Key(code)),\n", ""),),
    ("PASS", "INCONCLUSIVE"),
    "INCONCLUSIVE",
)


def isolated_example(tmp_path, example, *, base_edits=()):
    path = tmp_path / example
    shutil.copytree(EXAMPLES / example, path, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    apply_edits(path, base_edits)
    # Hooks may provide Git variables pointing to the caller's repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "Pristine example")):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "core.hooksPath=.git/no-hooks",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
    return path, env


def apply_edits(path, edits):
    originals = {}
    for filename, before, after in edits:
        file = path / filename
        source = file.read_text(encoding="utf-8")
        assert source.count(before) == 1, (filename, before)
        originals.setdefault(file, source)
        file.write_text(source.replace(before, after), encoding="utf-8")
    return originals


def check(path, env, *args, allow_interruption=False):
    start = perf_counter()
    run = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from analint.cli import app; app()",
            "check",
            str(path),
            *args,
            "-f",
            "json",
        ],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed = perf_counter() - start
    assert run.returncode in (0, 1, 4), (run.returncode, run.stdout, run.stderr)
    report = json.loads(run.stdout)
    assert report["schema"] == "analint.check/v1"
    assert not report["load_errors"]
    if not allow_interruption:
        assert "interruption" not in report
    assert not any(row["severity"] == "ERROR" for row in report["structural"])
    verdict = report["verdict"]
    assert run.returncode == {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 4}[verdict]
    assert report["passed"] is (verdict == "PASS")
    return report, elapsed


def assert_failed_scenarios(report, failed):
    assert {row["id"] for row in report["scenarios"] if not row["passed"]} == set(failed)


def run_case(tmp_path, case, *, extended=False):
    path, env = isolated_example(tmp_path, case.example)
    apply_edits(path, case.edits)
    ordinary, ordinary_seconds = check(path, env)
    full_args = ("--base", "HEAD", "--full")
    if extended:
        default, default_seconds = check(path, env, *full_args, allow_interruption=True)
        print(f"{case.name}: default full {default['verdict']} ({default_seconds:.3f}s)")
        if "interruption" in default:
            assert default["verdict"] == case.target_full
            assert default["interruption"]["limit"] == "deadline"
            assert default["interruption"]["elapsed_seconds"] >= 5
        else:
            assert default["verdict"] == case.target_full
            assert_failed_scenarios(default, case.failed)
            assert "change_review" in default
        full_args += ("--deadline", "120")
    full, full_seconds = check(path, env, *full_args)
    print(
        f"{case.name}: ordinary {ordinary['verdict']} ({ordinary_seconds:.3f}s), "
        f"{'extended-budget ' if extended else ''}full {full['verdict']} ({full_seconds:.3f}s)"
    )
    assert ordinary["verdict"] == case.observed[0], ordinary
    assert_failed_scenarios(ordinary, case.failed)
    assert "change_review" in full
    assert_failed_scenarios(full, case.failed)
    scenario_ids = {row["id"] for row in ordinary["scenarios"]}
    assert {row["id"] for row in full["scenarios"]} == scenario_ids
    for edits, failed in case.probes:
        originals = apply_edits(path, edits)
        try:
            probe, _ = check(path, env)
            assert probe["verdict"] == ("FAIL" if failed else "PASS"), probe
            assert_failed_scenarios(probe, failed)
            assert scenario_ids <= {row["id"] for row in probe["scenarios"]}
        finally:
            for file, source in originals.items():
                file.write_text(source, encoding="utf-8")
    assert full["verdict"] == case.target_full, full["verdict"]
    if case.target_full == "INCONCLUSIVE":
        assert full["change_review"]["open_reasons"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_full_review_examples(tmp_path, case):
    run_case(tmp_path, case)


@pytest.mark.benchmark
def test_full_review_oauth(tmp_path):
    run_case(tmp_path, OAUTH, extended=True)


@pytest.mark.parametrize(
    ("assertion", "restored_status", "deletion_status", "other_edit"),
    [
        ("== 3", "detected", "detected", None),
        ("< 5", "missed", "detected", None),
        ("!= 4", "detected", "missed", None),
        ("== 3", "detected", "detected", "weaken"),
        ("== 3", "detected", "detected", "shared"),
    ],
)
def test_named_stock_constant_change(
    tmp_path, assertion, restored_status, deletion_status, other_edit
):
    named_base = next(case.edits for case in CASES if case.name == "named-constant")
    if other_edit == "shared":
        named_base += (
            (
                "spec.py",
                "Wallet.balance == 50.0,",
                "Wallet.balance == 50.0, Product.stock >= ITEMS_PER_ORDER,",
            ),
        )
    path, env = isolated_example(tmp_path, "ecommerce", base_edits=named_base)
    apply_edits(
        path, (("spec.py", "ITEMS_PER_ORDER = 1", "ITEMS_PER_ORDER = 2"), *stock_check(assertion))
    )
    if other_edit == "weaken":
        apply_edits(path, (("spec.py", "Wallet.balance == 50.0,", "Wallet.balance >= 0.0,"),))
    ordinary, _ = check(path, env)
    full, _ = check(path, env, "--base", "HEAD", "--full")
    expected = "INCONCLUSIVE"
    assert ordinary["verdict"] == "PASS" and full["verdict"] == expected
    assert_failed_scenarios(full, ())
    review = full["change_review"]
    deletion = next(
        row
        for row in review["rule_deletions"]["rows"]
        if row["action_id"] == "checkout" and row["component"] == "effect" and row["index"] == 2
    )
    failure = {"kind": "scenario", "id": "checkout/stock"}
    assert deletion["example_status"] == deletion_status
    if deletion_status == "detected":
        assert deletion["first_failure"] == failure
    else:
        assert "first_failure" not in deletion
    changes = [
        r for r in review["changes"] if r["id"] == "Action:checkout" and r["component"] == "effect"
    ]
    (row,) = changes
    assert row["before_index"] == row["after_index"] == 2
    assert row["before"][-1]["amount"] == ["int", 1]
    assert row["after"][-1]["amount"] == ["int", 2]
    assert review["open_reasons"]
    # The independent reversal remains separate evidence about the previous value.
    apply_edits(path, (("spec.py", "ITEMS_PER_ORDER = 2", "ITEMS_PER_ORDER = 1"),))
    restored, _ = check(path, env)
    assert restored["verdict"] == ("FAIL" if restored_status == "detected" else "PASS")
    assert_failed_scenarios(restored, ("checkout/stock",) if restored_status == "detected" else ())


def test_restock_breaks_distant_compensations(tmp_path):
    path, env = isolated_example(tmp_path, "fulfillment")
    apply_edits(path, (("actions.py", "Warehouse.stock < 1", "Warehouse.stock < 2"),))
    ordinary, _ = check(path, env, "--no-fast")
    full, _ = check(path, env, "--no-fast", "--base", "HEAD", "--full")
    for report in (ordinary, full):
        assert report["verdict"] == "FAIL"
        for action in ("compensate_failed_payment", "release_after_cancel"):
            findings = [f for f in report["exploration"] if f["location"] == f"action:{action}"]
            assert findings and any(
                all(
                    step in f["message"]
                    for step in ("supplier_restock →", "reserve_stock →", f"→ {action}")
                )
                for f in findings
            )
        query = next(q for q in report["queries"] if q["id"] == "settlement_always_reachable")
        assert query["status"] == "FAIL" and "supplier_restock" in query["trace"]
    (guard,) = [
        row
        for row in full["change_review"]["changes"]
        if row["id"] == "Action:supplier_restock" and row["component"] == "pre"
    ]
    assert guard["before"][-1]["right"] == ["int", 1]
    assert guard["after"][-1]["right"] == ["int", 2]


def test_removed_stock_effect_has_no_current_failure(tmp_path):
    path, env = isolated_example(tmp_path, "ecommerce")
    apply_edits(path, (REMOVE_STOCK,))
    ordinary, _ = check(path, env)
    full, _ = check(path, env, "--base", "HEAD", "--full")
    assert ordinary["verdict"] == "PASS" and full["verdict"] == "INCONCLUSIVE"
    review = full["change_review"]
    assert review["current_checks"] == "No current check failed because of these changes."
    (effect,) = [
        row
        for row in review["changes"]
        if row["id"] == "Action:checkout"
        and row["component"] == "effect"
        and row["change"] == "removed"
    ]
    assert effect["before"][-1]["field"][-1] == "stock"


@pytest.mark.parametrize(
    "example", ["ecommerce", "taskboard", "fulfillment", "mafia", "k8s_replicaset", "oauth"]
)
@pytest.mark.parametrize("edit", ["comment", "description"])
def test_example_display_identity(tmp_path, example, edit):
    path, env = isolated_example(tmp_path, example)
    contributor = {
        "taskboard": "flows.py",
        "oauth": "protocol.py",
        "fulfillment": "actions.py" if edit == "comment" else "spec.py",
    }
    file = path / contributor.get(example, "spec.py")
    source = file.read_text()
    if edit == "comment":
        source = "# A review comment\n" + source
    else:
        assert 'description="' in source
        source = source.replace('description="', 'description="Updated: ', 1)
    file.write_text(source)
    report, _ = check(path, env, "--no-fast", "--base", "HEAD", "--full")
    assert report["verdict"] == "PASS", report["change_review"]


@pytest.mark.parametrize("dependency", ["json", "module"])
def test_example_external_limit_and_unread_file(tmp_path, dependency):
    path = tmp_path / "shop"
    shutil.copytree(
        EXAMPLES / "ecommerce", path, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    file = path / "spec.py"
    if dependency == "json":
        input_file = tmp_path / "limits.json"
        input_file.write_text('{"limit": 0}')
        prefix = 'import json\nfrom pathlib import Path\nLIMIT = json.loads((Path(__file__).parent.parent / "limits.json").read_text())["limit"]\n'
        changed = '{"limit": 1}'
    else:
        input_file = tmp_path / "limits.py"
        input_file.write_text("LIMIT = 0\n")
        prefix = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent.parent))\nfrom limits import LIMIT\n"
        changed = "LIMIT = 1\n"
    file.write_text(
        prefix + file.read_text().replace("Product.stock > 0,", "Product.stock > LIMIT,")
    )
    notes = tmp_path / "unrelated.txt"
    notes.write_text("old")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "Parameterized stock limit")):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
        )
    notes.write_text("unrelated edit")
    file.write_text("# comment\n" + file.read_text())
    report, _ = check(path, env, "--base", "HEAD", "--full", "--no-fast")
    assert report["verdict"] == "PASS"
    input_file.write_text(changed)
    report, _ = check(path, env, "--base", "HEAD", "--full", "--no-fast")
    assert report["verdict"] == "INCONCLUSIVE"
    review = report["change_review"]
    assert any(r["id"] == "Action:checkout" and r["component"] == "pre" for r in review["changes"])
    if dependency == "json":
        assert review["read_edits"] == ["limits.json"]
    else:
        assert "limits.py:1" in review["source_locations"]
