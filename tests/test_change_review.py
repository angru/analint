"""Fresh Git pairs exercise loaded identity, independent checks and deletion evidence."""

import json
import os
import py_compile
import subprocess
import sys
import tempfile
import time

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.impact import impact
from analint.reporter.json_reporter import result_to_dict
from analint.validator.engine import validate
from analint.validator.selection import SelectionError

MODEL = """
from analint import Action, Entity, Expect, Scenario, Set, Spec
class Applicant(Entity):
    age: int = 18
    approved: bool = False
approve = Action(pre=[Applicant.age >= 18, Applicant.age >= 16], effect=[Set(Applicant.approved, True)])
accept = Scenario(action=approve, given=[Applicant(age=18)], then=[Applicant.approved == True])
refuse = Scenario(action=approve, given=[Applicant(age=15)], expected=Expect.FAIL)
spec = Spec(id="approval", name="Approval", actions=[approve], scenarios=[accept, refuse])
"""


def baseline(tmp_path, source=MODEL, *, files=None, package=False):
    path = tmp_path / "spec.py"
    if package:
        path = tmp_path / "review_book" / "spec.py"
        path.parent.mkdir()
        (path.parent / "__init__.py").touch()
    path.write_text(source)
    for name, value in (files or {}).items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value)
    for args in [
        ("init", "-b", "main"),
        ("add", "."),
        ("commit", "-m", "baseline", "--no-gpg-sign"),
    ]:
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    return path


def check(path, *args, code=0):
    result = CliRunner().invoke(app, ["check", str(path), *args])
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def full(path, *args, code=4):
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--no-fast", "-f", "json", *args, code=code)
    )
    assert report["passed"] is (code == 0) if code not in (2, 3) else True
    return report


def changes(report, key, component):
    return [
        row
        for row in report["change_review"]["changes"]
        if row["id"] == key and row["component"] == component
    ]


def trials(report):
    return {
        (r["action_id"], r["component"], r["index"], r.get("path", "")): r
        for r in report["change_review"]["rule_deletions"]["rows"]
    }


@pytest.mark.parametrize("edit", ["comment", "display", "guard"])
@pytest.mark.parametrize("package", [False, True])
def test_supported_identity(tmp_path, edit, package):
    path = baseline(tmp_path, package=package)
    source = MODEL
    if edit == "comment":
        source = "# comment\n" + source.replace("pre=[", "pre = [")
    elif edit == "display":
        source = source.replace("approve = Action(", 'approve = Action(description="New words", ')
    else:
        source = source.replace(
            "approve = Action", "adult = Applicant.age >= 18\napprove = Action"
        ).replace("pre=[Applicant.age >= 18,", "pre=[adult,")
    path.write_text(source)
    for flags in ((), ("--compact",)):
        report = full(path, *flags, code=0)
        assert report["verdict"] == "PASS" and not report["change_review"]["open_reasons"]
        assert "rule_deletions" not in report["change_review"]
    assert validate(path, base="HEAD", full=True).is_successful
    assert "Loaded model identity established" in check(path, "--base", "HEAD", "--full")


def test_package_contributors_and_initializer(tmp_path):
    path = baseline(
        tmp_path,
        "from .domain import Applicant\n"
        + MODEL.replace(
            "class Applicant(Entity):\n    age: int = 18\n    approved: bool = False\n", ""
        ),
        package=True,
        files={
            "review_book/domain.py": "from analint import Entity\nclass Applicant(Entity):\n    age: int = 18\n    approved: bool = False\n"
        },
    )
    path.write_text(
        path.read_text()
        .replace("approve = Action", "adult = Applicant.age >= 18\napprove = Action")
        .replace("pre=[Applicant.age >= 18,", "pre=[adult,")
    )
    assert full(path, code=0)["verdict"] == "PASS"
    (path.parent / "__init__.py").write_text("external = 3\n")
    r = full(path)
    assert "review_book/__init__.py" in r["change_review"]["source_edits"]


def test_symlinked_temporary_directory(tmp_path, monkeypatch):
    repo = tmp_path / "model"
    repo.mkdir()
    path = baseline(
        repo,
        "from limits import LIMIT\n" + MODEL.replace("age >= 18", "age >= LIMIT"),
        files={"limits.py": "LIMIT = 18\n"},
        package=True,
    )
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(temporary, target_is_directory=True)
    monkeypatch.setenv("TMPDIR", str(alias))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.chdir(repo)
    path.write_text("# comment\n" + path.read_text())
    assert full(path, code=0)["verdict"] == "PASS"
    (repo / "limits.py").write_text("LIMIT = 16\n")
    report = full(path)
    (change,) = changes(report, "Action:approve", "pre")
    assert change["before_index"] == change["after_index"] == 0
    assert "limits.py" in report["change_review"]["source_edits"]
    assert not list(temporary.iterdir())


@pytest.mark.parametrize("remove", [False, True])
def test_threshold_and_masked_unchanged_guard(tmp_path, remove):
    path = baseline(tmp_path)
    current = (
        MODEL.replace("Applicant.age >= 18, ", "")
        if remove
        else MODEL.replace("Applicant.age >= 18", "Applicant.age >= 16")
    )
    current = current.replace(
        "spec = Spec",
        "younger = Scenario(action=approve, given=[Applicant(age=16)], then=[Applicant.approved == True])\nspec = Spec",
    ).replace("scenarios=[accept, refuse]", "scenarios=[accept, refuse, younger]")
    path.write_text(current)
    report = full(path)
    r = changes(report, "Action:approve", "pre")
    assert len(r) == 1 and r[0]["change"] == ("removed" if remove else "changed")
    assert r[0]["before_index"] == 0
    rows = trials(report)
    assert rows["approve", "pre", 0, ""]["status"] == ("detected" if remove else "missed")
    if not remove:
        assert rows["approve", "pre", 1, ""]["status"] == "missed"
    assert rows["approve", "effect", 0, ""]["status"] == "detected"
    assert changes(report, "scenarios:younger", "declaration")[0]["change"] == "added"
    assert "INCONCLUSIVE" in check(path, "--base", "HEAD", "--full", code=4)


DEDUCT = """
from analint import Action, Entity, Scenario, Spec, Subtract
class Wallet(Entity):
    balance: int = 5
spend = Action(pre=[Wallet.balance >= 2], effect=[Subtract(Wallet.balance, 1)])
case = Scenario(action=spend, given=[Wallet()], then=[Wallet.balance < 5])
spec = Spec(id="wallet", name="Wallet", actions=[spend], scenarios=[case])
"""


@pytest.mark.parametrize("assertion", ["< 5", "== 3", "!= 4"])
def test_deduction_not_authorized_by_detection(tmp_path, assertion):
    path = baseline(tmp_path, DEDUCT)
    current = DEDUCT.replace("balance, 1", "balance, 2").replace(
        "balance < 5", f"balance {assertion}"
    )
    path.write_text(current)
    r = full(path)
    (row,) = changes(r, "Action:spend", "effect")
    assert row["before_index"] == row["after_index"] == 0
    assert row["before"][-1]["amount"] == ["int", 1]
    assert row["after"][-1]["amount"] == ["int", 2]
    effect = trials(r)["spend", "effect", 0, ""]
    assert effect["status"] == ("missed" if assertion == "!= 4" else "detected")
    if assertion != "!= 4":
        assert effect["first_failure"] == {"kind": "scenario", "id": "case"}
        assert effect["edited_check"] is (assertion != "< 5")
    # Independently restore the old operand. Deletion success alone does not distinguish it.
    path.write_text(current.replace("balance, 2", "balance, 1"))
    assert json.loads(check(path, "-f", "json", code=0 if assertion == "< 5" else 1))["passed"] is (
        assertion == "< 5"
    )


@pytest.mark.parametrize(
    "old,new,key,component",
    [
        (
            "effect=[Set(Applicant.approved, True)]",
            "effect=[Set(Applicant.approved, True)], ensures=[Applicant.approved == True]",
            "Action:approve",
            "ensures",
        ),
        (
            "then=[Applicant.approved == True]",
            "then=[Applicant.age >= 0]",
            "scenarios:accept",
            "then",
        ),
        ("age: int = 18", "age: int = 19", "class:spec.py:Applicant", "fields"),
        ("age: int = 18", "age: float = 18", "class:spec.py:Applicant", "fields"),
        ("scenarios=[accept, refuse]", "scenarios=[accept]", "scenarios:refuse", "declaration"),
        ("actions=[approve]", "actions=[approve], max_states=20", "spec", "max_states"),
        (
            "actions=[approve]",
            "actions=[approve], explore_states=[Applicant.age >= 0]",
            "spec",
            "explore_states",
        ),
    ],
)
def test_loaded_rule_check_and_domain_rows(tmp_path, old, new, key, component):
    path = baseline(tmp_path, MODEL.replace(old, new))
    path.write_text(MODEL)
    r = full(path)
    # Check loss reverses placement for the membership example.
    assert changes(r, key, component)


@pytest.mark.parametrize("mode", ["json", "sibling", "fixed", "generated"])
def test_dependencies_and_dynamic_membership(tmp_path, monkeypatch, mode):
    source = MODEL.replace("Applicant.age >= 18", "Applicant.age >= LIMIT")
    files = {}
    if mode == "json":
        source = (
            'import json\nfrom pathlib import Path\nLIMIT=json.loads(Path("data.json").read_text())["limit"]\n'
            + source
        )
        files["data.json"] = '{"limit":18}'
    elif mode == "sibling":
        source = "from limits import LIMIT\n" + source
        files["limits.py"] = "LIMIT = 18\n"
    elif mode == "fixed":
        source = "LIMIT=18\n" + source
    else:
        source = MODEL.replace(
            "scenarios=[accept, refuse]", "scenarios=[s for s in [accept, refuse]]"
        )
    path = baseline(tmp_path, source, files=files, package=mode == "sibling")
    monkeypatch.chdir(tmp_path)
    if mode == "json":
        (tmp_path / "data.json").write_text('{"limit":16}')
    elif mode == "sibling":
        (tmp_path / "limits.py").write_text("LIMIT = 16\n")
    elif mode == "fixed":
        path.write_text(source.replace(">= LIMIT", ">= LIMIT+1-1"))
    else:
        path.write_text(
            source.replace("for s in [accept, refuse]", "for s in [accept, refuse] if s is accept")
        )
    r = full(path)
    if mode in ("json", "sibling"):
        assert changes(r, "Action:approve", "pre")
    elif mode == "fixed":
        assert not r["change_review"]["changes"] and r["change_review"]["source_edits"]
    else:
        assert changes(r, "scenarios:refuse", "declaration")[0]["change"] == "removed"


def test_repeat_library_load_and_stale_bytecode(tmp_path):
    path = baseline(tmp_path)
    assert validate(path, base="HEAD", full=True).is_successful
    py_compile.compile(str(path))
    st = path.stat()
    path.write_text(MODEL.replace("age >= 18", "age >= 16"))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    r = result_to_dict(validate(path, base="HEAD", full=True))
    assert r["verdict"] == "INCONCLUSIVE" and changes(r, "Action:approve", "pre")


def test_current_failures_and_strict(tmp_path):
    path = baseline(tmp_path)
    path.write_text(MODEL.replace("approved == True", "approved == False"))
    r = full(path, code=1)
    assert r["verdict"] == "FAIL" and not r["scenarios"][0]["passed"]
    path.write_text(MODEL + "\norphan = Action()\n")
    assert full(path, "--strict", code=1)["verdict"] == "FAIL"
    assert full(path)["verdict"] == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "flags",
    [
        (),
        ("--base", "HEAD", "--only", "accept"),
        ("--base", "HEAD", "--scenario", "accept"),
        ("--base", "HEAD", "--tag", "tag"),
        ("--base", "HEAD", "--what-if", "extra.py"),
        ("--base", "missing"),
    ],
)
def test_usage(tmp_path, flags):
    path = baseline(tmp_path)
    report = json.loads(check(path, "--full", *flags, "-f", "json", code=2))
    assert report["kind"] == "usage"
    with pytest.raises(SelectionError):
        validate(path, base="HEAD", full=True, checks=["accept"])


@pytest.mark.parametrize("limit", ["deadline", "coverage_seconds"])
def test_library_review_limits_require_full(tmp_path, limit):
    path = baseline(tmp_path)
    with pytest.raises(SelectionError, match="require full=True"):
        validate(path, **{limit: 1})


def test_current_and_historical_load_errors(tmp_path):
    path = baseline(tmp_path, "invalid ?\n")
    path.write_text(MODEL)
    assert (
        json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))["kind"] == "usage"
    )
    path.write_text("invalid ?")
    assert full(path, code=3)["load_errors"]


def test_history_runs_only_for_full(tmp_path):
    path = baseline(
        tmp_path, 'from pathlib import Path\nPath(__file__).with_name("marker").touch()\n' + MODEL
    )
    path.write_text(MODEL)
    assert not impact("HEAD", path).get("error")
    check(path, "--base", "HEAD")
    assert not (tmp_path / "marker").exists()
    r = full(path)
    assert r["change_review"]["unsupported"]
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("failure", [False, True])
def test_timeout_preserves_current_result(tmp_path, failure):
    path = baseline(tmp_path, "import time\ntime.sleep(10)\n" + MODEL)
    path.write_text(MODEL.replace("approved == True", "approved == False") if failure else MODEL)
    start = time.monotonic()
    r = full(path, "--deadline", "1.5", code=1 if failure else 4)
    assert time.monotonic() - start < 2.5
    assert r["interruption"] and r["scenarios"][0]["passed"] is (not failure)
    assert r["verdict"] == ("FAIL" if failure else "INCONCLUSIVE")


def test_scope_keys_and_presence(tmp_path):
    source = """
from analint import Action, Absent, Create, Entity, Scope, Scenario, Spec
class Seat(Entity):
    name: str = "desk"
seats = Scope(Seat, keys=["desk", "web"], initially_present=False)
desk = seats["desk"]
open_desk = Action(effect=[Create(desk, name="open")])
case = Scenario(given=[Absent(desk)], action=open_desk, then=[desk.name == "open"])
spec = Spec(id="seats", name="Seats", actions=[open_desk], scenarios=[case])
"""
    path = baseline(tmp_path, source)
    path.write_text(
        source.replace('"desk", "web"', '"desk", "mobile"').replace(
            "initially_present=False", "initially_present=True"
        )
    )
    r = full(path)
    assert changes(r, "Scope:seats", "_refs")
    assert changes(r, "Scope:seats", "initially_present")
    assert r["change_review"]["unsupported"]


def test_enum_base_and_name_field(tmp_path):
    source = """
from enum import Enum, StrEnum
from analint import Action, Entity, Scenario, Set, Spec
class Status(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
class Item(Entity):
    name: str = "first"
    status: Status = Status.OPEN
close = Action(effect=[Set(Item.status, Status.CLOSED)])
case = Scenario(given=[Item()], action=close, then=[Item.status == Status.CLOSED])
spec = Spec(id="items", name="Items", actions=[close], scenarios=[case])
"""
    path = baseline(tmp_path, source)
    path.write_text(
        source.replace("class Status(StrEnum)", "class Status(Enum)").replace('"first"', '"second"')
    )
    r = full(path)
    assert changes(r, "class:spec.py:Status", "bases")
    assert changes(r, "class:spec.py:Item", "fields")
    assert changes(r, "scenarios:case", "given")


def test_enabled_target_and_initial_and_limits(tmp_path):
    source = """
from analint import Action, Enabled, Entity, Initial, Scenario, Set, Spec
class Gate(Entity):
    opened: bool = False
    ready: bool = True
first = Action(pre=[Gate.ready], effect=[Set(Gate.opened, True)])
second = Action(pre=[Gate.ready], effect=[Set(Gate.opened, True)])
probe = Action(pre=[Enabled(first)], explore_pre=[Gate.ready])
case = Scenario(action=probe, given=[Gate()])
spec = Spec(id="gate", name="Gate", actions=[first, second, probe], scenarios=[case], initial=Initial(given=[Gate(ready=True)]))
"""
    path = baseline(tmp_path, source)
    path.write_text(
        source.replace("Enabled(first)", "Enabled(second)")
        .replace("explore_pre=[Gate.ready]", "explore_pre=[Gate.opened == False]")
        .replace("Initial(given=[Gate(ready=True)])", "Initial(given=[Gate(ready=False)])")
    )
    r = full(path)
    (row,) = changes(r, "Action:probe", "pre")
    assert "Action:first" in json.dumps(row["before"]) and "Action:second" in json.dumps(
        row["after"]
    )
    assert changes(r, "Action:probe", "explore_pre") and changes(r, "spec", "initial")


@pytest.mark.parametrize("parameterized", [False, True])
def test_probe_scope_includes_enabled_dependents(tmp_path, parameterized):
    source = MODEL.replace("from analint import ", "from analint import Enabled, Param, ")
    source = (
        source.replace(
            "accept = Scenario",
            "probe = Action(pre=[Enabled(approve), Applicant.age >= 16])\n"
            "indirect = Action(pre=[Enabled(probe)])\n"
            "unrelated = Action(pre=[Applicant.approved == False])\n"
            "probe_refusal = Scenario(action=probe, given=[Applicant(age=15)], expected=Expect.FAIL)\n"
            "accept = Scenario",
        )
        .replace("actions=[approve]", "actions=[approve, probe, indirect, unrelated]")
        .replace("scenarios=[accept, refuse]", "scenarios=[accept, refuse, probe_refusal]")
    )
    if parameterized:
        source = source.replace("probe = Action(", 'probe = Action(params=[Param("n", 1, 2)], ')
        source = source.replace("Enabled(probe)", "Enabled(probe, n=1)")
        source = source.replace("action=probe,", "action=probe.bind(n=1),")
    path = baseline(tmp_path, source)
    path.write_text(source.replace("age >= 18", "age >= 16"))
    review = full(path)["change_review"]
    assert {row["id"] for row in review["changes"]} == {"Action:approve"}
    expected = [
        "approve",
        "indirect",
        *(["probe(n=1)", "probe(n=2)"] if parameterized else ["probe"]),
    ]
    assert review["affected_actions"] == expected
    assert review["trial_scope"] == "loaded_action_changes"
    rows = review["rule_deletions"]["rows"]
    assert {row["action_id"] for row in rows} == set(expected)
    for action_id in expected[2:]:
        assert [
            (row["component"], row["index"]) for row in rows if row["action_id"] == action_id
        ] == [("pre", 0), ("pre", 1)]
    assert [row["status"] for row in rows if row["action_id"] == expected[2]] == [
        "missed",
        "missed",
    ]


def test_custom_init_is_opaque_even_when_values_match(tmp_path):
    path = baseline(tmp_path)
    path.write_text(
        MODEL.replace(
            "    approved: bool = False",
            "    approved: bool = False\n    def __init__(self, **values):\n        super().__init__(**values)",
        )
    )
    r = full(path)
    assert r["change_review"]["unsupported"]
    assert r["verdict"] == "INCONCLUSIVE"


def test_fixture_dependency_same_value_but_source_changes(tmp_path):
    source = MODEL.replace("accept = Scenario", "LIMIT = 3\naccept = Scenario").replace(
        "Applicant(age=18)", "Applicant(age=2)"
    )
    source = source.replace("Applicant.age >= 18, Applicant.age >= 16", "Applicant.age >= 2")
    source = source.replace("Applicant(age=15)", "Applicant(age=1)")
    path = baseline(tmp_path, source)
    path.write_text(source.replace("Applicant(age=2)", "Applicant(age=LIMIT-1)"))
    r = full(path)
    assert r["change_review"]["changes"] == []
    assert r["change_review"]["source_edits"] == ["spec.py"]


def test_new_unloaded_file_preserves_ordinary_warning(tmp_path):
    path = baseline(tmp_path)
    (tmp_path / "unused.py").write_text("from analint import Action\nunregistered = Action()\n")
    assert full(path)["change_review"]["new_diagnostics"]
    r = full(tmp_path, "--strict", code=1)
    assert any(f["code"] == "model.unloaded_file" for f in r["structural"])


@pytest.mark.parametrize("path_form", ["symlink_parent", "dotdot"])
def test_existing_unloaded_file_with_alternate_entry_path(tmp_path, path_form):
    parent = tmp_path / "projects"
    repo = parent / "model"
    repo.mkdir(parents=True)
    path = baseline(repo, files={"unused.py": "UNUSED = 1\n"})
    if path_form == "symlink_parent":
        alias = tmp_path / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        requested = alias / repo.name
    else:
        sibling = parent / "sibling"
        sibling.mkdir()
        requested = sibling / ".." / repo.name
    path.write_text("# comment\n" + path.read_text())
    report = full(requested, code=0)
    assert report["change_review"]["new_diagnostics"] == []
    assert "rule_deletions" not in report["change_review"]
    assert any(f["code"] == "model.unloaded_file" for f in report["structural"])
    ordinary = json.loads(check(requested, "--no-fast", "-f", "json"))
    assert report["structural"] == ordinary["structural"]
    assert full(requested, "--compact", code=0)["verdict"] == "PASS"
    assert validate(requested, base="HEAD", full=True).is_successful
    assert full(requested, "--strict", code=1)["change_review"]["new_diagnostics"] == []
    (repo / "new_unused.py").write_text("UNUSED = 2\n")
    report = full(requested)
    [(code, location, message)] = report["change_review"]["new_diagnostics"]
    assert code == "model.unloaded_file"
    assert location == "loader:new_unused.py"
    assert "'new_unused.py'" in message


def test_no_historical_fallback_to_untracked_module(tmp_path, monkeypatch):
    path = baseline(
        tmp_path, "from missing import LIMIT\n" + MODEL.replace("age >= 18", "age >= LIMIT")
    )
    (tmp_path / "missing.py").write_text("LIMIT = 18\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert full(path, code=2)["kind"] == "usage"


def test_historical_symlink_rejected(tmp_path):
    path = baseline(tmp_path)
    (tmp_path / "link").symlink_to("spec.py")
    subprocess.run(["git", "add", "link"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "link",
            "--no-gpg-sign",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert full(path, code=2)["kind"] == "usage"


def test_history_executes_once_with_separate_channel(tmp_path):
    repo = tmp_path / "model"
    repo.mkdir()
    marker = tmp_path / "executions"
    source = (
        f'from pathlib import Path\nwith Path({str(marker)!r}).open("a") as out:\n    out.write("old\\n")\nprint("historical stdout")\n'
        + MODEL
    )
    path = baseline(repo, source)
    path.write_text(MODEL)
    check(path, "--base", "HEAD")
    assert not marker.exists()
    assert not impact("HEAD", path).get("error") and not marker.exists()
    assert full(path)["change_review"]["unsupported"]
    assert marker.read_text() == "old\n"


def test_unavailable_historical_working_directory_input(tmp_path, monkeypatch):
    repo = tmp_path / "model"
    repo.mkdir()
    (tmp_path / "data.json").write_text('{"limit":18}')
    source = (
        'import json\nfrom pathlib import Path\nLIMIT=json.loads(Path("data.json").read_text())["limit"]\n'
        + MODEL.replace("age >= 18", "age >= LIMIT")
    )
    path = baseline(repo, source)
    monkeypatch.chdir(tmp_path)
    assert full(path, code=2)["kind"] == "usage"


def with_status(inventory, status):
    return [row for row in inventory["rows"] if row["status"] == status]


def test_property_trials_respect_budget_and_skip_inconclusive_baseline(tmp_path):
    source = """
from analint import Action, Add, Entity, Invariant, Spec
class Counter(Entity):
    value: int = 0
advance = Action(pre=[Counter.value < 1], effect=[Add(Counter.value, 1)])
nonnegative = Invariant(Counter.value >= 0)
spec = Spec(id="s", name="S", actions=[advance], invariants=[nonnegative])
"""
    path = baseline(tmp_path, source.replace("Counter.value < 1", "Counter.value < 2"))
    path.write_text(source)
    report = validate(path, base="HEAD", full=True, sliced=False, max_states=3)
    assert report.invariant_results[0].status == "PASS"
    trials = report.change_review["property_trials"]
    assert trials["status"] == "completed" and trials["pending"] == 0
    inventory = report.change_review["rule_deletions"]
    assert inventory["status"] == "incomplete"
    (miss,) = with_status(inventory, "missed")
    assert miss["component"] == "effect" and miss["example_status"] == "untested"
    (unresolved,) = with_status(inventory, "unresolved")
    assert unresolved["component"] == "pre" and unresolved["property_status"] == "inconclusive"
    assert unresolved["reason"] and "first_failure" not in unresolved
    assert miss["property_status"] == "passed"
    report = validate(path, base="HEAD", full=True, sliced=False, max_states=1)
    trials = report.change_review["property_trials"]
    assert trials["status"] == "skipped" and "INCONCLUSIVE" in trials["reason"]
    assert trials["total"] == trials["pending"] == 2
    inventory = report.change_review["rule_deletions"]
    assert inventory["status"] == "incomplete"
    assert trials["skip_code"] == "baseline_not_passed"
    assert [(r["status"], r["property_status"]) for r in inventory["rows"]] == [
        ("unresolved", "skipped")
    ] * 2


def test_property_trials_include_action_ensures(tmp_path):
    source = """
from analint import Action, Entity, Set, Spec
class Gate(Entity):
    opened: bool = False
open_gate = Action(effect=[Set(Gate.opened, True)], ensures=[Gate.opened])
spec = Spec(id="s", name="S", actions=[open_gate])
"""
    path = baseline(tmp_path, source.replace("Set(Gate.opened, True)", "Set(Gate.opened, False)"))
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    (row,) = result.change_review["rule_deletions"]["rows"]
    assert row["status"] == row["property_status"] == "detected"
    assert row["first_failure"]["code"] == "transition.ensure_violated"
    assert row["first_failure"]["location"] == "action:open_gate"
    assert not result.exploration_findings
    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "completed"


def test_property_trials_do_not_credit_vacuous_queries(tmp_path):
    source = """
from analint import Action, Entity, NoDeadEnd, Set, Spec
class Gate(Entity):
    opened: bool = False
open_gate = Action(effect=[Set(Gate.opened, True)])
recovery = NoDeadEnd(Gate.opened, where=Gate.opened)
spec = Spec(id="s", name="S", actions=[open_gate], queries=[recovery])
"""
    path = baseline(tmp_path, source.replace("Set(Gate.opened, True)", "Set(Gate.opened, False)"))
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    assert result.query_results[0].status == "PASS"
    (row,) = result.change_review["rule_deletions"]["rows"]
    assert (
        row["status"] == "unresolved"
        and row["property_status"] == "invalid"
        and "query.vacuous" in row["reason"]
    )
    assert "first_failure" not in row
    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "incomplete"
    assert "comparison" not in row


def test_conditional_effect_occurrences_copy_only_the_selected_path(tmp_path):
    from analint.example_trials import deletion_trial
    from analint.validator.engine import prepare_model

    source = """
from analint import Action, Add, BoolValue, Bound, Create, Entity, Event, If, Max, Min
from analint import Scope, Set, Spec, Subtract, Sum

class Account(Entity):
    vip: bool = False
    fee: int = 0
    credit: int = 0
    debit: int = 0

class Invoice(Entity):
    fee: int = 0
    mirror: int = 0
    flag: bool = False

class Charged(Event):
    fee: int

invoices = Scope(Invoice, keys=["new"])
invoice = Bound("invoice", invoices)
shared = If(Account.vip, Account.credit, 5)
nested = If(If(Account.vip, True, False) == True, shared, shared)
aggregate = If(invoice.fee > 0, 1, 2)
charge = Action(
    effect=[
        Set(Account.fee, nested),
        Add(Account.credit, shared + shared),
        Subtract(Account.debit, Sum(invoice, aggregate) + Min(invoice, aggregate)
                 + Max(invoice, aggregate)),
        Create(invoices["new"], fee=nested, mirror=shared, flag=BoolValue(shared > 0)),
    ],
    emits=[Charged(fee=shared)],
)
spec = Spec(id="fees", name="Fees", actions=[charge])
"""
    path = baseline(tmp_path, source.replace("Account.credit, 5)", "Account.credit, 6)"))
    path.write_text(source)
    prepared = prepare_model(path)
    (action,) = prepared.spec.actions
    effects = action.effect
    set_fee, add_credit, _, create = effects
    nested = set_fee.value
    shared = nested.then_value
    fields = create.fields
    result = validate(path, base="HEAD", full=True)
    rows = result.change_review["rule_deletions"]["rows"]
    prefixes = {
        0: ("value", "value.then_value", "value.else_value"),
        1: ("amount.left", "amount.right"),
        2: ("amount.left.left.operand", "amount.left.right.operand", "amount.right.operand"),
        3: ("fields.fee", "fields.fee.then_value", "fields.fee.else_value", "fields.mirror"),
    }
    assert [(r["index"], r.get("path")) for r in rows] == [
        (index, occurrence)
        for index, paths in prefixes.items()
        for occurrence in (
            None,
            *(f"{p}.{arm}" for p in paths for arm in ("then_value", "else_value")),
        )
    ]
    assert all(r["example_status"] == "untested" for r in rows)
    assert rows[1]["rule"] == rows[2]["rule"]  # Equal arms still get separate rows.

    trial = deletion_trial(action, "effect", 3, "fields.fee.else_value.then_value")
    assert all(a is b for a, b in zip(trial.variant.effect[:3], effects[:3], strict=True))
    changed = trial.variant.effect[3]
    assert changed.target is create.target and changed.fields is not fields
    assert changed.fields["mirror"] is shared and changed.fields["flag"] is fields["flag"]
    updated = changed.fields["fee"]
    assert updated.condition is nested.condition and updated.then_value is shared
    assert updated.else_value.condition is shared.condition
    assert updated.else_value.arms == (5, 5)
    arithmetic = deletion_trial(action, "effect", 1, "amount.left.else_value").variant
    assert arithmetic.effect[1].amount.left.else_value is shared.then_value
    assert arithmetic.effect[1].amount.right is shared
    assert prepared.spec.actions[0] is action and action.effect is effects
    assert set_fee.value is nested and nested.else_value is shared
    assert add_credit.amount.left is add_credit.amount.right is shared
    assert create.fields is fields and fields["fee"] is nested and fields["mirror"] is shared
    assert shared.then_value is add_credit.field and shared.else_value == 5


def test_conditional_trials_preserve_bindings_and_lazy_selection(tmp_path):
    from analint.validator.engine import prepare_model

    source = """
from analint import Action, Entity, If, Param, Scenario, Set, Spec

class Account(Entity):
    vip: bool = True
    fee: int = 0

n = Param("n", 1, 2)
charge = Action(params=[n], effect=[Set(Account.fee, If(Account.vip, n, 1 // Account.fee))])
first = Scenario(action=charge.bind(n=1), given=[Account()], then=[Account.fee == 1])
second = Scenario(action=charge.bind(n=2), given=[Account()], then=[Account.fee == 2])
spec = Spec(id="fees", name="Fees", actions=[charge], scenarios=[first, second])
"""
    path = baseline(tmp_path, source.replace("If(Account.vip, n, 1 // Account.fee)", "n"))
    path.write_text(source)
    prepared = prepare_model(path)
    first, second = prepared.spec.actions
    declaration = prepared.spec._declared_actions[0]
    declared_value = declaration.effect[0].value
    result = validate(path, base="HEAD", full=True)
    assert all(r.passed for r in result.scenario_results)
    rows = result.change_review["rule_deletions"]["rows"]
    assert [(r["action_id"], r.get("path"), r["example_status"]) for r in rows] == [
        (f"charge(n={n})", occurrence, status)
        for n in (1, 2)
        for occurrence, status in (
            (None, "detected"),
            ("value.then_value", "detected"),
            ("value.else_value", "missed"),
        )
    ]
    assert [rows[i]["rule"] for i in (2, 5)] == [
        "Replace (1 // Account.fee) with 1",
        "Replace (1 // Account.fee) with 2",
    ]
    assert [rows[i]["first_failure"]["id"] for i in (1, 4)] == ["first", "second"]
    assert first._bindings == {"n": 1} and second._bindings == {"n": 2}
    assert first.effect[0].value.then_value == 1 and second.effect[0].value.then_value == 2
    assert declaration.effect[0].value is declared_value


@pytest.mark.parametrize("stage", ["example_trials", "property_trials"])
def test_partial_deletions_keep_completed_rows(tmp_path, stage):
    common = """
import time
from analint import Action, Entity, Scenario, Set, Spec, Invariant
class Slow(int):
    def __eq__(self, value):
        if value == 0:
            time.sleep(10)
        return super().__eq__(value)
class Box(Entity):
    value: int = 0
"""
    if stage == "example_trials":
        source = (
            common
            + """
set_value=Action(pre=[Box.value == 0],effect=[Set(Box.value,1)])
case=Scenario(action=set_value,given=[Box()],then=[Box.value == Slow(1)])
spec=Spec(id="box",name="Box",actions=[set_value],scenarios=[case])
"""
        )
        base_source = source.replace("Box.value == 0", "Box.value >= 0")
    else:
        source = (
            common
            + """
set_value=Action(pre=[Box.value >= 0, Box.value < 0, Box.value == Slow(1)],effect=[Set(Box.value,1)])
safe = Invariant(Box.value >= 0)
spec=Spec(id="box",name="Box",actions=[set_value],invariants=[safe])
"""
        )
        base_source = source.replace(
            "Box.value >= 0, Box.value < 0", "Box.value > 0, Box.value < 0"
        )
    path = baseline(tmp_path, base_source)
    path.write_text(source)
    report = full(path, "--deadline", "2.5")
    assert report["interruption"]["stage"] == stage
    review = report["change_review"]
    assert review[stage]["status"] == "interrupted" and review[stage]["pending"] > 0
    rows = review["rule_deletions"]["rows"]
    assert rows[0]["component"] == "pre" and rows[0]["index"] == 0
    assert rows[0]["status"] == "missed"
    if stage == "property_trials":
        assert rows[0]["property_status"] == "passed"
        assert rows[1]["status"] == "interrupted"
    else:
        assert len(rows) == 1 and report["scenarios"][0]["passed"]


def test_example_trials_separate_bindings_and_duplicate_occurrences(tmp_path):
    source = """
from analint import Action, Assert, Entity, Expect, Flow, Param, Refused, Scenario, Set, Spec
class Gate(Entity):
    eligible: bool = False
    opened: bool = False
family = Action(params=[Param("n", 1, 2, 3)], pre=[Gate.eligible], effect=[Set(Gate.opened, True)])
duplicate = Action(pre=[Gate.eligible, Gate.eligible])
denied = Scenario(action=family.bind(n=1), given=[Gate()], expected=Expect.FAIL)
happy = Scenario(action=family.bind(n=1), given=[Gate(eligible=True)], then=[Gate.opened])
refused = Flow(given=[Gate()], steps=[Refused(family.bind(n=2))])
accepting = Flow(given=[Gate(eligible=True)], steps=[family.bind(n=2)])
dup_denied = Flow(given=[Gate()], steps=[Refused(duplicate)])
spec = Spec(id="s", name="S", actions=[family, duplicate],
            scenarios=[denied, happy], flows=[refused, accepting, dup_denied])
"""
    path = baseline(tmp_path, source.replace("pre=[Gate.eligible", "pre=[Gate.opened"))
    path.write_text(source)
    result = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    rows = result["change_review"]["rule_deletions"]["rows"]
    assert [(r["action_id"], r["component"], r["index"], r["example_status"]) for r in rows] == [
        ("duplicate", "pre", 0, "missed"),
        ("duplicate", "pre", 1, "missed"),
        ("family(n=1)", "pre", 0, "detected"),
        ("family(n=1)", "effect", 0, "detected"),
        ("family(n=2)", "pre", 0, "detected"),
        ("family(n=2)", "effect", 0, "missed"),
        ("family(n=3)", "pre", 0, "untested"),
        ("family(n=3)", "effect", 0, "untested"),
    ]
    assert [r["first_failure"] for r in rows if r["status"] == "detected"] == [
        {"kind": "scenario", "id": "denied"},
        {"kind": "scenario", "id": "happy"},
        {"kind": "flow", "id": "refused"},
    ]
    assert rows[0]["rule"] == rows[1]["rule"] == "Gate.eligible == True"
    inventory = result["change_review"]["rule_deletions"]
    assert inventory["status"] == "completed" and not with_status(inventory, "unresolved")
    assert result["change_review"]["property_trials"]["skip_code"] == "no_obligations"
    for row in rows:
        detected = row["example_status"] == "detected"
        assert row["status"] == row["example_status"]
        assert row["property_status"] == ("not_needed" if detected else "no_obligations")
    compact = full(path, "--compact")
    assert compact["change_review"]["rule_deletions"]["counts"]["untested"] == 2


COMPOUND_GUARD_MODEL = """
from analint import Action, And, AlwaysHolds, Entity, Expect, Implies, Not, Or, Scenario, Set, Spec
class Gate(Entity):
    a: bool = False
    b: bool = False
    opened: bool = False
open_gate = Action(pre=[Gate.a], effect=[Set(Gate.opened, True)])
accepted = Scenario(action=open_gate, given=[Gate(a=True, b=True)], then=[Gate.opened])
refused = Scenario(action=open_gate, given=[Gate()], expected=Expect.FAIL)
spec = Spec(id="s", name="S", actions=[open_gate], scenarios=[accepted, refused])
"""


@pytest.mark.parametrize("b_only", [False, True])
def test_full_review_checks_each_or_alternative(tmp_path, b_only):
    source = COMPOUND_GUARD_MODEL.replace("b=True", "b=False")
    path = baseline(tmp_path, source)
    alternative = source.replace("pre=[Gate.a]", "pre=[Or(Gate.a, Gate.b)]")
    if b_only:
        alternative = alternative.replace(
            "spec = Spec",
            "b_only = Scenario(action=open_gate, given=[Gate(b=True)])\nspec = Spec",
        ).replace("scenarios=[accepted, refused]", "scenarios=[accepted, refused, b_only]")
    path.write_text(alternative)
    assert json.loads(check(path, "-f", "json"))["verdict"] == "PASS"
    args = ("--base", "HEAD", "--full")
    review = json.loads(check(path, *args, "-f", "json", code=4))["change_review"]
    trials = review["example_trials"]
    assert trials["status"] == "completed" and trials["total"] == 4 and trials["pending"] == 0
    whole, first, second, effect = review["rule_deletions"]["rows"]
    assert "path" not in whole and whole["status"] == "detected"
    assert whole["first_failure"] == {"kind": "scenario", "id": "refused"}
    assert (first["path"], first["status"], effect["status"]) == ("exprs.0", "detected", "detected")
    expected = {
        "action_id": "open_gate",
        "component": "pre",
        "index": 0,
        "path": "exprs.1",
        "rule": "Gate.b == True",
        "example_status": "detected" if b_only else "missed",
        "status": "detected" if b_only else "missed",
        "property_status": "not_needed" if b_only else "no_obligations",
    }
    assert {k: second[k] for k in expected} == expected
    if b_only:
        assert second["first_failure"] == {"kind": "scenario", "id": "b_only"}
        assert second["edited_check"]


PROPERTY_MODEL = """
from analint import Action, Entity, Implies, Invariant, Reachable, Scenario, Set, Spec
class Gate(Entity):
    eligible: bool = False
    opened: bool = False
    done: bool = False
approve = Action(pre=[Gate.eligible, Gate.opened == False],
                 effect=[Set(Gate.opened, True), Set(Gate.done, True)])
example = Scenario(action=approve, given=[Gate(eligible=True)], then=[Gate.opened])
safe = Invariant(Implies(Gate.opened, Gate.eligible))
goal = Reachable(Gate.done == True, given=[Gate(eligible=True)])
spec = Spec(id="s", name="S", actions=[approve], scenarios=[example],
            invariants=[safe], queries=[goal])
"""


def test_property_trials_check_only_example_survivors(tmp_path):
    from analint.property_trials import finish_deletion_trials

    path = baseline(tmp_path, PROPERTY_MODEL.replace("Gate.opened == False", "Gate.done == False"))
    path.write_text(PROPERTY_MODEL)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert report["scenarios"][0]["passed"]
    assert report["invariants"][0]["status"] == report["queries"][0]["status"] == "PASS"
    assert review["open_reasons"]
    rows = review["rule_deletions"]["rows"]
    trials = review["property_trials"]
    assert trials == {
        "status": "completed",
        "total": 3,
        "pending": 0,
        "baseline": {"verdict": "PASS", "checks_present": True, "has_obligations": True},
    }
    assert [
        (r["component"], r["index"], r["example_status"], r["property_status"], r["status"])
        for r in rows
    ] == [
        ("pre", 0, "missed", "detected", "detected"),
        ("pre", 1, "missed", "passed", "missed"),
        ("effect", 0, "detected", "not_needed", "detected"),
        ("effect", 1, "missed", "detected", "detected"),
    ]
    guard, miss, example, effect = rows
    assert example["first_failure"] == {"kind": "scenario", "id": "example"}
    assert guard["first_failure"]["location"] == "invariant:safe"
    assert guard["first_failure"]["code"] == "invariant.violated"
    assert effect["first_failure"]["location"] == "query:goal"
    assert effect["first_failure"]["code"] == "query.not_reachable"
    inventory = review["rule_deletions"]
    assert inventory["status"] == "completed" and not with_status(inventory, "unresolved")
    assert (miss["component"], miss["index"], miss["rule"]) == ("pre", 1, "Gate.opened == False")
    # Missing evidence remains visible even if a stage claimed completion.
    del miss["property_status"]
    finish_deletion_trials(review)
    assert inventory["status"] == "incomplete" and trials["pending"] == 1
    assert miss["status"] == "unresolved"


def test_ordinary_and_base_do_not_import_review(tmp_path):
    path = baseline(tmp_path)
    script = """
import sys
from pathlib import Path
from analint.validator.engine import validate
path = Path(sys.argv[1])
for base in (None, "HEAD"):
    assert validate(path, base=base).is_successful
    assert not {"analint.full_review", "analint.review_loader", "analint.review_snapshot", "analint.review_source"} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-c", script, str(path)], check=True, capture_output=True)


def test_current_and_history_load_once_in_distinct_processes(tmp_path):
    repo = tmp_path / "model"
    repo.mkdir()
    marker = tmp_path / "pids"
    source = (
        f'import os\nfrom pathlib import Path\nwith Path({str(marker)!r}).open("a") as out:\n    out.write(str(os.getpid()) + "\\n")\n'
        + MODEL
    )
    path = baseline(repo, source)
    assert full(path)["change_review"]["unsupported"]
    pids = list(map(int, marker.read_text().splitlines()))
    assert len(pids) == len(set(pids)) == 2 and os.getpid() not in pids


def test_default_shared_deadline_and_longer_override(tmp_path):
    path = baseline(tmp_path, "import time\ntime.sleep(5.1)\n" + MODEL)
    path.write_text(MODEL)
    start = time.monotonic()
    partial = full(path)
    assert partial["interruption"]["stage"] == "history"
    assert 5 <= partial["interruption"]["elapsed_seconds"] < 6.5
    assert time.monotonic() - start < 6.5
    assert partial["scenarios"][0]["passed"]
    complete = full(path, "--deadline", "9")
    assert not complete.get("interruption")
    assert complete["change_review"]["unsupported"]


def test_metadata_observed_through_record_comparison_stays_open(tmp_path):
    source = (
        MODEL.replace("approve = Action(", 'approve = Action(description="First", ')
        .replace(
            "accept = Scenario",
            'other = Action(id="other")\nsame = approve == other\naccept = Scenario',
        )
        .replace("Applicant(age=18)", "Applicant(age=18, approved=same)")
        .replace("actions=[approve]", "actions=[approve, other]")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace('description="First"', 'description="Second"'))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["unsupported"]


def test_git_root_is_itself_a_package(tmp_path):
    root = tmp_path / "root_package"
    root.mkdir()
    model = MODEL.replace(
        "class Applicant(Entity):\n    age: int = 18\n    approved: bool = False\n",
        "from root_package.domain import Applicant\n",
    )
    path = baseline(
        root,
        model,
        files={
            "__init__.py": "",
            "domain.py": "from analint import Entity\nclass Applicant(Entity):\n    age: int = 18\n    approved: bool = False\n",
        },
    )
    path.write_text(
        model.replace("approve = Action", "adult = Applicant.age >= 18\napprove = Action").replace(
            "pre=[Applicant.age >= 18,", "pre=[adult,"
        )
    )
    assert full(path, code=0)["verdict"] == "PASS"
    (root / "domain.py").write_text(
        "from analint import Entity\nclass Applicant(Entity):\n    age: int = 19\n    approved: bool = False\n"
    )
    assert changes(full(path), "class:root_package.domain:Applicant", "fields")


@pytest.mark.parametrize("opaque_class", [False, True])
def test_probe_scope_follows_complete_loaded_deltas(tmp_path, opaque_class):
    source = MODEL.replace(
        "accept = Scenario",
        "other = Action(effect=[Set(Applicant.approved, False)])\naccept = Scenario",
    ).replace("actions=[approve]", "actions=[approve, other]")
    if opaque_class:
        source = source.replace(
            "    approved: bool = False",
            "    approved: bool = False\n    def __init__(self, **values):\n        super().__init__(**values)",
        )
    else:
        source = source.replace(
            "class Applicant(Entity):",
            "def default_age():\n    return 18\nclass Applicant(Entity):",
        ).replace("age: int = 18", "age: int = default_age()")
    path = baseline(tmp_path, source)
    path.write_text(source.replace("age >= 18", "age >= 16"))
    review = full(path)["change_review"]
    assert review["open_reasons"] and review["unsupported"]
    assert review["trial_scope"] == (
        "all_current_actions" if opaque_class else "loaded_action_changes"
    )
    assert review["affected_actions"] == (["approve", "other"] if opaque_class else ["approve"])
    assert {row["action_id"] for row in review["rule_deletions"]["rows"]} == set(
        review["affected_actions"]
    )
