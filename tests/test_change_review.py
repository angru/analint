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
    code = 4 if edit == "guard" else 0
    for flags in ((), ("--compact",)):
        report = full(path, *flags, code=code)
        review = report["change_review"]
        assert bool(review["open_reasons"]) == bool(code)
        assert "rule_deletions" not in review
        if code:
            assert review["source_locations"]
            assert "model did not change" in review["open_reasons"]["source_edits"]
    assert validate(path, base="HEAD", full=True).is_successful is not bool(code)
    terminal = check(path, "--base", "HEAD", "--full", code=code)
    assert ("model did not change" if code else "Loaded model identity established") in terminal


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
    assert full(path)["verdict"] == "INCONCLUSIVE"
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
    assert not r["change_review"]["unsupported"]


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
    assert complete["change_review"]["source_edits"]


@pytest.mark.parametrize(
    "expression",
    [
        "approve == other",
        "getattr_static(approve, 'description') == 'Other'",
        "getattr_static(obj=approve, attr='description') == 'Other'",
        "partial(getattr_static, approve)('description') == 'Other'",
        "next(map(getattr_static, [approve], ['description'])) == 'Other'",
        "repr(approve) == repr(other)",
        "str(approve) == str(other)",
        "f'{approve}' == f'{other}'",
        "approve.model_dump()['description'] == other.model_dump()['description']",
        "dict(approve)['description'] == dict(other)['description']",
        "attrgetter('description')(approve) == attrgetter('description')(other)",
        "object.__getattribute__(approve, 'description') == 'Other'",
        "TypeAdapter(Action).dump_python(approve)['description'] == 'Other'",
        "Action.__pydantic_serializer__.to_python(approve)['description'] == 'Other'",
        "next(map(object.__getattribute__, [approve], ['description'])) == 'Other'",
        "partial(object.__getattribute__, approve)('description') == 'Other'",
        "BaseModel.__dict__['__dict__'].__get__(approve)['description'] == 'Other'",
    ],
)
def test_metadata_observed_through_record_comparison_stays_open(tmp_path, expression):
    source = (
        (
            "from functools import partial\nfrom inspect import getattr_static\nfrom operator import attrgetter\nfrom pydantic import BaseModel, TypeAdapter\n"
            + MODEL
        )
        .replace("approve = Action(", 'approve = Action(description="First", ')
        .replace(
            "accept = Scenario",
            f'other = Action(id="other")\nsame = {expression}\naccept = Scenario',
        )
        .replace("Applicant(age=18)", "Applicant(age=18, approved=same)")
        .replace("actions=[approve]", "actions=[approve, other]")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace('description="First"', 'description="Second"'))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["source_locations"]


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
    assert full(path)["verdict"] == "INCONCLUSIVE"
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
    assert review["open_reasons"] and bool(review["unsupported"]) is opaque_class
    assert review["trial_scope"] == (
        "all_current_actions" if opaque_class else "loaded_action_changes"
    )
    assert review["affected_actions"] == (["approve", "other"] if opaque_class else ["approve"])
    assert {row["action_id"] for row in review["rule_deletions"]["rows"]} == set(
        review["affected_actions"]
    )


@pytest.mark.parametrize("invalid", [False, True])
def test_example_trials_skip_invalid_or_failed_baseline(tmp_path, invalid):
    path = baseline(tmp_path)
    if invalid:
        source = MODEL.replace(
            "Set(Applicant.approved, True)",
            "Set(Applicant.approved, True), Set(Applicant.approved, False)",
        )
    else:
        source = MODEL.replace("Applicant.approved == True", "Applicant.approved == False")
    path.write_text(source)
    review = full(path, code=1)["change_review"]
    examples = review["example_trials"]
    assert examples["status"] == "skipped" and examples["reason"]
    assert examples["pending"] == examples["total"] == (4 if invalid else 3)
    assert review["property_trials"]["status"] == "skipped"
    assert review["rule_deletions"] == {"status": "incomplete", "rows": []}


def test_example_trials_run_despite_failed_property(tmp_path):
    source = MODEL.replace(
        "from analint import Action,", "from analint import AlwaysHolds, Action,"
    )
    source = source.replace(
        "spec = Spec(",
        "safe = AlwaysHolds(Applicant.approved == True)\nspec = Spec(queries=[safe], ",
    )
    path = baseline(
        tmp_path,
        source.replace("Applicant.approved == True)\nspec", "Applicant.approved == False)\nspec"),
    )
    path.write_text(source)
    report = full(path, code=1)
    assert report["queries"][0]["status"] == "FAIL"
    review = report["change_review"]
    assert review["example_trials"]["status"] == "completed"
    assert review["example_trials"]["pending"] == 0
    properties = review["property_trials"]
    assert properties["status"] == "skipped" and "FAIL" in properties["reason"]
    assert properties["total"] == properties["pending"] == 2
    assert properties["skip_code"] == "baseline_not_passed"
    assert review["rule_deletions"]["status"] == "incomplete"
    assert [(r["status"], r["property_status"]) for r in review["rule_deletions"]["rows"]] == [
        ("unresolved", "skipped"),
        ("unresolved", "skipped"),
        ("detected", "not_needed"),
    ]


def test_property_trials_preserve_concrete_bindings_and_enabled(tmp_path, monkeypatch):
    from analint.example_trials import deletion_trial
    from analint.property_trials import property_outcome
    from analint.validator import engine

    source = """
from analint import Action, AlwaysHolds, Enabled, Entity, Initial, Not, Param, Set, Spec
class Gate(Entity):
    eligible: bool = False
    opened: bool = False
family = Action(params=[Param("n", 1, 2)], pre=[Gate.eligible], effect=[Set(Gate.opened, True)])
first = family.bind(n=1)
check = AlwaysHolds(Not(Enabled(first)))
spec = Spec(id="s", name="S", actions=[family], queries=[check],
            initial=Initial(), explore_states=[Gate.opened == False])
"""
    path = baseline(tmp_path, source.replace("pre=[Gate.eligible]", "pre=[Gate.opened]"))
    path.write_text(source)
    spec = engine.prepare_model(path).spec
    first, second = spec.actions
    declarations = spec._declared_actions
    pre, effect = first.pre, first.effect
    validate_spec = engine.validate_spec
    seen = []

    def replay(model, **kwargs):
        assert model is not spec
        assert model.initial is spec.initial and model.explore_states is spec.explore_states
        assert (
            model.queries is spec.queries
            and model.queries[0].predicate is spec.queries[0].predicate
        )
        assert not model.scenarios and not model.flows
        assert sum(a is b for a, b in zip(model.actions, spec.actions, strict=True)) == 1
        assert any(model._declared_actions[-1] is a for a in (first, second))
        assert all(a is b for a, b in zip(model._declared_actions[:-1], declarations, strict=True))
        assert kwargs == {"max_states": 5, "sliced": True, "fast": False}
        seen.append(model.actions)
        return validate_spec(model, **kwargs)

    monkeypatch.setattr(engine, "validate_spec", replay)
    for action in (first, second):
        for part in ("pre", "effect"):
            outcome = property_outcome(
                spec, deletion_trial(action, part, 0), max_states=5, sliced=True, fast=False
            )
            assert outcome["status"] == "passed"
    assert len(seen) == 4
    assert spec._declared_actions is declarations
    assert spec.actions[0] is first and spec.actions[1] is second
    assert first.pre is pre and first.effect is effect
    report = full(path, "--max-states", "5")
    inventory = report["change_review"]["rule_deletions"]
    assert inventory["status"] == "completed"
    assert [(r["action_id"], r["component"], r["index"]) for r in inventory["rows"]] == [
        ("family(n=1)", "pre", 0),
        ("family(n=1)", "effect", 0),
        ("family(n=2)", "pre", 0),
        ("family(n=2)", "effect", 0),
    ]
    assert all(
        (r["status"], r["property_status"]) == ("missed", "passed") for r in inventory["rows"]
    )
    assert report["queries"][0]["status"] == "PASS"


@pytest.mark.parametrize(
    "mode",
    [
        "json",
        "helper",
        "untracked",
        "subprocess",
        "environment",
        "monkeypatch",
        "rebind",
        "self_read",
    ],
)
def test_review_input_observation(tmp_path, monkeypatch, mode):
    source = MODEL
    files = {"unrelated.txt": "old"}
    if mode in ("json", "helper", "untracked"):
        files["data.json"] = '{"limit":18,"other":0}'
        loader = 'import json\nfrom pathlib import Path\ndef read_limit():\n    return json.loads(Path("data.json").read_text())["limit"]\n'
        if mode == "helper":
            files["helper.py"] = loader
            loader = "from helper import read_limit\n"
        source = loader + MODEL.replace("age >= 18", "age >= read_limit()")
    elif mode == "subprocess":
        source = (
            "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'pass'], check=True)\n"
            + MODEL
        )
    elif mode == "environment":
        source = "import os\nLIMIT = int(os.getenv('REVIEW_LIMIT', '18'))\n" + MODEL.replace(
            "age >= 18", "age >= LIMIT"
        )
    elif mode == "monkeypatch":
        source = (
            MODEL
            + "\nfrom analint.validator import rule_checker\nrule_checker.evaluate = lambda *a, **k: True\n"
        )
    elif mode == "rebind":
        source = MODEL.replace(
            "approve = Action(",
            "def helper(description, **kwargs):\n    return Action(**kwargs)\napprove = helper(description='old', ",
        )
    else:
        source = "from pathlib import Path\nraw = Path(__file__).read_text()\n" + MODEL
    path = baseline(tmp_path, source, files=files)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    if mode == "untracked":
        # An untracked current-only file is opened but does not influence the loaded model.
        path.write_text(
            source.replace(
                'Path("data.json").read_text()',
                '(Path("extra.txt").read_text() if Path("extra.txt").exists() else Path("data.json").read_text())',
            )
        )
        # Commit the conditional read, then add an untracked input.
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-am",
                "conditional read",
                "--no-gpg-sign",
            ],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        (tmp_path / "extra.txt").write_text(files["data.json"])
    elif mode in ("json", "helper"):
        (tmp_path / "data.json").write_text('{"limit":18,"other":1}')
    elif mode == "rebind":
        path.write_text(source.replace("description='old'", "description='new'"))
    elif mode == "self_read":
        path.write_text("# comment\n" + source)
    report = full(path)
    review = report["change_review"]
    if mode in ("json", "helper", "untracked", "self_read"):
        assert review["read_edits"] == [
            {"untracked": "extra.txt", "self_read": "spec.py"}.get(mode, "data.json")
        ]
    elif mode == "rebind":
        assert review["source_locations"]
    else:
        assert review["unsupported"]


def test_unread_changed_file_does_not_block_identity(tmp_path, monkeypatch):
    path = baseline(tmp_path, files={"notes.txt": "old"})
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.txt").write_text("new")
    (tmp_path / "untracked.txt").write_text("new")
    path.write_text("# comment\n" + MODEL)
    assert full(path, code=0)["change_review"]["read_edits"] == []


def test_equal_loaded_model_changed_expression_has_locations(tmp_path):
    source = "LIMIT = 17\n" + MODEL
    path = baseline(tmp_path, source)
    path.write_text(source.replace("Applicant.age >= 18", "Applicant.age >= LIMIT + 1"))
    changed_line = next(
        i for i, line in enumerate(path.read_text().splitlines(), 1) if "LIMIT + 1" in line
    )
    reports = [full(path, *flags)["change_review"] for flags in ((), ("--compact",))]
    for review in reports:
        assert review["source_locations"] == [f"spec.py:{changed_line}"]
        assert "model did not change" in review["open_reasons"]["source_edits"]
        assert "tomorrow" in review["open_reasons"]["source_edits"]
        assert "rule_deletions" not in review
    terminal = check(path, "--base", "HEAD", "--full", code=4)
    assert f"spec.py:{changed_line}" in terminal and "model did not change" in terminal


def ordinary_subprocess(path, *flags):
    run = subprocess.run(
        [sys.executable, "-c", "from analint.cli import app; app()", "check", str(path), *flags],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)


@pytest.mark.parametrize("mode", ["conditional", "function", "initializer"])
def test_removed_guard_in_loaded_module(tmp_path, mode):
    file = "__init__.py" if mode == "initializer" else "rules.py"
    entry = {
        "conditional": "if True:\n    from .rules import spec\n",
        "function": "def load():\n    from .rules import spec\n    return spec\nspec = load()\n",
        "initializer": '"""Approval model."""\n',
    }[mode]
    source = MODEL.replace("spec = Spec", "model = Spec") if mode == "initializer" else MODEL
    path = baseline(tmp_path, entry, package=True, files={f"review_book/{file}": source})
    contributor = path.with_name(file)
    contributor.write_text(source.replace("Applicant.age >= 18, ", ""))
    ordinary_subprocess(path, "--no-fast")
    report = full(path)
    (guard,) = changes(report, "Action:approve", "pre")
    assert guard["change"] == "removed" and guard["before_index"] == 0
    assert report["change_review"]["source_edits"] == [f"review_book/{file}"]


def test_weakened_check_in_module_imported_by_function(tmp_path):
    path = baseline(
        tmp_path,
        "def load():\n    from .rules import spec\n    return spec\nspec = load()\n",
        package=True,
        files={"review_book/rules.py": MODEL},
    )
    path.with_name("rules.py").write_text(MODEL.replace(", then=[Applicant.approved == True]", ""))
    ordinary_subprocess(path, "--strict")
    report = full(path, "--strict")
    (row,) = changes(report, "scenarios:accept", "then")
    assert row["change"] == "removed" and row["after"] is None
    assert report["change_review"]["source_edits"] == ["review_book/rules.py"]


@pytest.mark.parametrize("edit", ["unchanged", "formatting", "unrelated"])
def test_conditionally_loaded_module_keeps_review_closed_without_semantic_edits(tmp_path, edit):
    path = baseline(
        tmp_path,
        "try:\n    from .rules import spec\nexcept ImportError:\n    raise\n",
        package=True,
        files={"review_book/rules.py": MODEL, "review_book/unrelated.py": "unused = True\n"},
    )
    if edit == "formatting":
        path.with_name("rules.py").write_text("# comment\n" + MODEL)
    elif edit == "unrelated":
        path.with_name("unrelated.py").write_text("unused = False\n")
    assert not full(path, code=0)["change_review"]["open_reasons"]


def test_loaded_bytecode_without_python_source_keeps_review_open(tmp_path):
    path = baseline(
        tmp_path, "from .rules import spec\n", package=True, files={"review_book/rules.py": MODEL}
    )
    rules = path.with_name("rules.py")
    py_compile.compile(str(rules), cfile=str(rules.with_suffix(".pyc")), doraise=True)
    rules.unlink()
    ordinary_subprocess(path)
    review = full(path)["change_review"]
    assert any("review_book.rules" in reason for reason in review["unsupported"])


def test_source_rewrites_itself(tmp_path):
    source = (
        'from pathlib import Path\npath = Path(__file__)\npath.write_text(path.read_text() + "\\n# self edit\\n")\n'
        + MODEL
    )
    path = baseline(tmp_path, source)
    review = full(path)["change_review"]
    assert any(
        "Source changed" in reason or "Project file written" in reason
        for reason in review["unsupported"]
    )


def test_file_read_during_current_check(tmp_path, monkeypatch):
    source = (
        MODEL
        + """
from pathlib import Path
from analint.validator import scenario_runner
original = scenario_runner.evaluate
def read_during_check(*args, **kwargs):
    Path("fixture.txt").read_text()
    return original(*args, **kwargs)
scenario_runner.evaluate = read_during_check
"""
    )
    path = baseline(tmp_path, source, files={"fixture.txt": "old"})
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fixture.txt").write_text("new")
    review = full(path)["change_review"]
    assert review["read_edits"] == ["fixture.txt"]


def test_property_trials_keep_equal_rules_by_binding_and_index(tmp_path):
    source = """
from analint import Action, AlwaysHolds, Entity, Param, Set, Spec
class Gate(Entity):
    eligible: bool = False
    opened: int = 0
n = Param("n", 1, 2)
family = Action(params=[n], pre=[Gate.eligible], effect=[Set(Gate.opened, n)])
duplicate = Action(pre=[Gate.eligible, Gate.eligible], effect=[Set(Gate.opened, 2)])
safe = AlwaysHolds(Gate.opened != 1)
spec = Spec(id="s", name="S", actions=[family, duplicate], queries=[safe])
"""
    path = baseline(tmp_path, source.replace("pre=[Gate.eligible", "pre=[Gate.opened == 2"))
    path.write_text(source)
    inventory = full(path)["change_review"]["rule_deletions"]
    assert inventory["status"] == "completed"
    rows = inventory["rows"]
    assert [(r["action_id"], r["component"], r["index"], r["status"]) for r in rows] == [
        ("duplicate", "pre", 0, "missed"),
        ("duplicate", "pre", 1, "missed"),
        ("duplicate", "effect", 0, "missed"),
        ("family(n=1)", "pre", 0, "detected"),
        ("family(n=1)", "effect", 0, "missed"),
        ("family(n=2)", "pre", 0, "missed"),
        ("family(n=2)", "effect", 0, "missed"),
    ]
    assert rows[3]["property_status"] == "detected"
    assert rows[3]["rule"] == rows[0]["rule"] == rows[5]["rule"]


def test_properties_check_nested_and_survivors(tmp_path):
    source = COMPOUND_GUARD_MODEL.replace(
        "spec = Spec",
        "safe = AlwaysHolds(Implies(Gate.opened, Gate.a), given=[Gate(b=True)])\nspec = Spec",
    ).replace("scenarios=[accepted, refused]", "scenarios=[accepted, refused], queries=[safe]")
    path = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[Gate.a]", "pre=[Not(Not(And(Gate.b, Gate.a)))]"))
    report = full(path)
    assert report["queries"][0]["status"] == "PASS"
    review = report["change_review"]
    rows = review["rule_deletions"]["rows"]
    assert [(r.get("path"), r["example_status"], r["property_status"]) for r in rows] == [
        (None, "detected", "not_needed"),
        ("expr.expr.exprs.0", "missed", "passed"),
        ("expr.expr.exprs.1", "missed", "detected"),
        (None, "detected", "not_needed"),
    ]
    assert rows[2]["first_failure"]["location"] == "query:safe"
    assert review["property_trials"]["status"] == review["rule_deletions"]["status"] == "completed"


def replay_loaded_examples(spec, result):
    from analint.example_trials import prepare_example_trials, replay_example_trials
    from analint.property_trials import finish_deletion_trials, record_property_baseline

    ids = sorted(a.id for a in spec.actions)
    result.never_fired_scope = {"actions": ids}
    result.change_review = {
        "open_reasons": {"changes": "Review changed rules."},
        "example_trials": prepare_example_trials(spec, ids),
        "property_trials": {"status": "not_run", "total": 0, "pending": 0},
        "rule_deletions": {"status": "incomplete", "rows": []},
    }
    record_property_baseline(spec, result)
    replay_example_trials(spec, result, valid=True)
    finish_deletion_trials(result.change_review)
    return result.change_review["rule_deletions"]["rows"]


def test_example_trials_reuse_baseline_and_preserve_declarations(tmp_path, monkeypatch):
    from analint.example_trials import first_failure
    from analint.validator import engine

    path = baseline(tmp_path)
    prepared = engine.prepare_model(path)
    spec = prepared.spec
    action = spec.actions[0]
    example = spec.scenarios[0]
    pre, effect, given, then = action.pre, action.effect, example.given, example.then
    baseline_runs, trial_runs = [], []
    run_scenario = engine.run_scenario

    def original(case, model, **kwargs):
        baseline_runs.append(case.id)
        return run_scenario(case, model, **kwargs)

    def replay(model, examples, trial):
        assert model is spec and trial.action is action and trial.variant is not action
        assert examples == spec.scenarios
        trial_runs.append(trial.id)
        return first_failure(model, examples, trial)

    monkeypatch.setattr(engine, "run_scenario", original)
    monkeypatch.setattr("analint.example_trials.first_failure", replay)
    result = engine._validate_prepared(prepared, fast=False)
    rows = replay_loaded_examples(spec, result)
    assert baseline_runs == ["accept", "refuse"]
    assert trial_runs == ["approve.pre.0", "approve.pre.1", "approve.effect.0"]
    assert [(r["component"], r["status"]) for r in rows] == [
        ("pre", "missed"),
        ("pre", "missed"),
        ("effect", "detected"),
    ]
    assert action.pre is pre and action.effect is effect
    assert example.given is given and example.then is then and example.action is action
    assert not given[0].approved and spec.actions[0] is action
    assert all(r.passed for r in result.scenario_results)


def test_flow_trials_replace_every_use_and_keep_enabled_and_other_bindings(tmp_path, monkeypatch):
    from analint import Assert, Refused
    from analint.example_trials import run_flow
    from analint.validator import engine

    source = """
from analint import Action, Add, Assert, Enabled, Entity, Field, Flow, Param, Refused, Spec
class Counter(Entity):
    value: int = Field(0, ge=0, le=3, saturate=True)
advance = Action(params=[Param("n", 1, 2)], pre=[Counter.value < 3], effect=[Add(Counter.value, 1)])
first = advance.bind(n=1)
second = advance.bind(n=2)
demo = Flow(given=[Counter()], steps=[Assert(Enabled(first)), first, first, Assert(Counter.value > 0)])
mixed = Flow(given=[Counter(value=2)], steps=[second, Refused(first), Assert(Counter.value == 3)])
indirect = Flow(given=[Counter()], steps=[Assert(Enabled(first))])
spec = Spec(id="s", name="S", actions=[advance], flows=[demo, mixed, indirect])
"""
    path = baseline(tmp_path, source)
    prepared = engine.prepare_model(path)
    spec = prepared.spec
    first, second = spec.actions
    demo, mixed, _ = spec.flows
    seen = []

    def replay(flow, model):
        assert model is spec
        seen.append(flow.id)
        if flow.id == "demo":
            assert flow.steps[0] is demo.steps[0] and isinstance(flow.steps[0], Assert)
            assert flow.steps[1] is flow.steps[2] and flow.steps[1] is not first
            assert flow.steps[3] is demo.steps[3]
        else:
            assert flow.id == "mixed"
            if flow.steps[0] is second:
                assert isinstance(flow.steps[1], Refused) and flow.steps[1].action is not first
            else:
                assert flow.steps[1] is mixed.steps[1]
        return run_flow(flow, model)

    monkeypatch.setattr("analint.example_trials.run_flow", replay)
    result = engine._validate_prepared(prepared, fast=False)
    rows = replay_loaded_examples(spec, result)
    assert [(r["status"], r.get("first_failure")) for r in rows] == [
        ("detected", {"kind": "flow", "id": "mixed"}),
        ("detected", {"kind": "flow", "id": "demo"}),
        ("missed", None),
        ("detected", {"kind": "flow", "id": "mixed"}),
    ]
    assert seen == ["demo", "mixed", "demo", "mixed", "mixed"]
    assert demo.steps[1] is demo.steps[2] is first
    assert mixed.steps[0] is second and mixed.steps[1].action is first
    assert all(fr.passed for fr in result.flow_results)
    assert demo.given[0].value == 0 and mixed.given[0].value == 2


def test_current_loading_deadline_is_inconclusive(tmp_path):
    path = baseline(tmp_path)
    path.write_text("import time\ntime.sleep(10)\n" + MODEL)
    report = full(path, "--deadline", "0.7")
    assert report["interruption"]["limit"] == "deadline"
    assert report["verdict"] == "INCONCLUSIVE"
    assert not report["scenarios"]


def test_missing_loaded_source_is_named(tmp_path):
    path = baseline(tmp_path, "from pathlib import Path\nPath(__file__).unlink()\n" + MODEL)
    review = full(path)["change_review"]
    assert any("spec.py" in reason for reason in review["unsupported"])


def test_base_only_initializer_is_compared(tmp_path):
    path = baseline(tmp_path, package=True, files={"review_book/__init__.py": "LIMIT = 3\n"})
    path.with_name("__init__.py").unlink()
    review = full(path)["change_review"]
    assert "review_book/__init__.py:1 (base)" in review["source_locations"]


def test_implicit_intermediate_initializer_with_repeated_and_cyclic_imports(tmp_path):
    path = baseline(
        tmp_path,
        "from .outer.inner.leaf import value\n",
        package=True,
        files={
            "review_book/outer/__init__.py": MODEL,
            "review_book/outer/inner/__init__.py": "",
            "review_book/outer/inner/leaf.py": "from . import sibling\nvalue = 1\n",
            "review_book/outer/inner/sibling.py": "from . import leaf\n",
        },
    )
    initializer = path.parent / "outer/__init__.py"
    initializer.write_text("# comment\n" + MODEL)
    assert full(path, code=0)["verdict"] == "PASS"
    initializer.write_text(MODEL.replace("Applicant.age >= 18, ", ""))
    report = full(path)
    assert changes(report, "Action:approve", "pre")[0]["change"] == "removed"
    assert report["change_review"]["source_edits"] == ["review_book/outer/__init__.py"]


def test_nested_deletions_keep_shared_guards_and_other_bindings_intact(tmp_path):
    from analint.example_trials import deletion_trial
    from analint.validator.engine import prepare_model

    source = """
from analint import Action, And, Entity, Implies, Not, Or, Param, Spec
class Gate(Entity):
    a: bool = False
    b: bool = False
a = Gate.a == True
b = Gate.b == True
shared = Not(Implies(Or(a, a), And(b, a, b)))
other = Action(pre=[shared])
family = Action(params=[Param("n", 1, 2)], pre=[And(shared), a])
spec = Spec(id="s", name="S", actions=[family, other])
"""
    spec = prepare_model(baseline(tmp_path, source)).spec
    first, second, other = spec.actions
    originals = [action.pre for action in spec.actions]
    trial = deletion_trial(first, "pre", 0, "exprs.0.expr.right.exprs.1")
    original = first.pre[0].exprs[0].expr
    edited = trial.variant.pre[0].exprs[0].expr
    assert trial.variant is not first and trial.variant.pre[1] is first.pre[1]
    assert edited is not original and edited.left is original.left
    assert len(edited.right.exprs) == 2
    assert edited.right.exprs[0] is original.right.exprs[0]
    assert edited.right.exprs[1] is original.right.exprs[2]
    assert len(first.pre[0].exprs[0].expr.right.exprs) == 3
    assert len(other.pre[0].expr.right.exprs) == 3
    assert len(second.pre[0].exprs[0].expr.right.exprs) == 3
    assert all(action.pre is pre for action, pre in zip(spec.actions, originals, strict=True))


@pytest.mark.parametrize("detected_by", [None, "flow", "property"])
def test_conditional_fee_branch_review(tmp_path, detected_by):
    source = """
from analint import Action, Assert, Entity, Flow, If, Reachable, Scenario, Set, Spec
class Account(Entity):
    vip: bool = False
    fee: int = 0
charge = Action(effect=[Set(Account.fee, If(Account.vip, 1, 5))])
vip = Scenario(action=charge, given=[Account(vip=True)], then=[Account.fee == 1])
spec = Spec(id="fees", name="Fees", actions=[charge], scenarios=[vip])
"""
    path = baseline(tmp_path, source.replace("If(Account.vip, 1, 5)", "1"))
    if detected_by == "flow":
        source = source.replace(
            "spec = Spec",
            "regular = Flow(given=[Account()], steps=[charge, Assert(Account.fee == 5)])\nspec = Spec",
        ).replace("scenarios=[vip])", "scenarios=[vip], flows=[regular])")
    elif detected_by == "property":
        source = source.replace(
            "spec = Spec", "regular = Reachable(Account.fee == 5)\nspec = Spec"
        ).replace("scenarios=[vip])", "scenarios=[vip], queries=[regular])")
    path.write_text(source)
    review = full(path)["change_review"]
    assert review["example_trials"]["total"] == 3 and review["example_trials"]["pending"] == 0
    whole, then, otherwise = review["rule_deletions"]["rows"]
    assert [(r["index"], r.get("path"), r["status"]) for r in (whole, then)] == [
        (0, None, "detected"),
        (0, "value.then_value", "detected"),
    ]
    assert all(r["first_failure"] == {"kind": "scenario", "id": "vip"} for r in (whole, then))
    assert otherwise["path"] == "value.else_value" and otherwise["index"] == 0
    assert otherwise["rule"] == "Replace 5 with 1"
    assert review["rule_deletions"]["status"] == "completed"
    assert review["property_trials"]["total"] == (0 if detected_by == "flow" else 1)
    if detected_by == "flow":
        assert otherwise["example_status"] == otherwise["status"] == "detected"
        assert otherwise["first_failure"] == {"kind": "flow", "id": "regular"}
    elif detected_by == "property":
        assert otherwise["example_status"] == "missed"
        assert otherwise["property_status"] == otherwise["status"] == "detected"
        assert otherwise["first_failure"]["location"] == "query:regular"
        assert otherwise["first_failure"]["code"] == "query.not_reachable"
    else:
        assert otherwise["example_status"] == otherwise["status"] == "missed"
        assert otherwise["property_status"] == "no_obligations"
    compact = full(path, "--compact")["change_review"]["rule_deletions"]
    assert compact["counts"]["detected"] == (2 if detected_by is None else 3)


def test_native_database_input_cannot_establish_identity(tmp_path, monkeypatch):
    import sqlite3

    with sqlite3.connect(tmp_path / "data.db") as connection:
        connection.execute("CREATE TABLE limits (value INTEGER, unused INTEGER)")
        connection.execute("INSERT INTO limits VALUES (18, 0)")
    source = (
        'import sqlite3\nwith sqlite3.connect("data.db") as db:\n    LIMIT = db.execute("SELECT value FROM limits").fetchone()[0]\n'
        + MODEL.replace("age >= 18", "age >= LIMIT")
    )
    path = baseline(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    with sqlite3.connect(tmp_path / "data.db") as connection:
        connection.execute("UPDATE limits SET unused=1")
    review = full(path)["change_review"]
    assert not review["changes"]
    assert any(
        "Cannot track all file reads" in reason and "data.db" in reason
        for reason in review["unsupported"]
    )


def test_import_only_reversal_without_action_or_declaration_deltas(tmp_path):
    source = MODEL.replace(
        "from analint import Action,", "from analint import Unreachable as Check, Action,"
    ).replace(
        "spec = Spec(",
        "goal = Check(Applicant.approved == True, given=[Applicant(age=18)])\nspec = Spec(queries=[goal], ",
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace("Unreachable as Check", "Reachable as Check"))
    check(path, "--base", "HEAD")
    report = full(path)
    (row,) = changes(report, "queries:goal", "type")
    assert row["before"].endswith(":Unreachable") and row["after"].endswith(":Reachable")
    assert not any(row["id"].startswith("Action:") for row in report["change_review"]["changes"])
    assert report["queries"][0]["status"] == "PASS"


def test_removed_check_and_membership_are_retained(tmp_path):
    source = MODEL.replace(
        "from analint import Action,", "from analint import Reachable, Action,"
    ).replace(
        "spec = Spec(", "goal = Reachable(Applicant.approved == True)\nspec = Spec(queries=[goal], "
    )
    path = baseline(tmp_path, source)
    path.write_text(MODEL)
    review = full(path)["change_review"]
    assert any(
        r["id"] == "queries:goal" and r["change"] == "removed" and r["component"] == "declaration"
        for r in review["changes"]
    )
    assert any(
        r["id"] == "spec" and r["component"] == "queries" and r["change"] == "removed"
        for r in review["changes"]
    )


def test_new_action_that_fires_keeps_registration_review_open(tmp_path):
    source = MODEL.replace(
        "from analint import Action,", "from analint import Reachable, Action,"
    ).replace(
        "spec = Spec(",
        "permit = Action(effect=[Set(Applicant.age, 18)])\ngoal = Reachable(Applicant.approved == True)\nspec = Spec(queries=[goal], ",
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace("actions=[approve]", "actions=[approve, permit]"))
    check(path)
    report = full(path)
    assert any(
        r["id"] == "Action:permit" and r["change"] == "added"
        for r in report["change_review"]["changes"]
    )
    assert report["queries"][0]["status"] == "PASS"
    assert all("permit" not in ids for ids in report["queries"][0].get("never_fired", {}).values())


def test_full_review_keeps_bound_and_terminal_changes_open(tmp_path):
    source = """
from analint import Action, Entity, Field, Lifecycle, Reachable, Scenario, Set, Spec
class Ticket(Entity):
    status: str = Lifecycle("open", {"open": ["closed"]}, ["closed"])
    attempts: int = Field(0, ge=0, le=1)
    approved: bool = False
close = Action(pre=[Ticket.status == "open"], effect=[Set(Ticket.status, "closed")])
approve = Action(pre=[Ticket.approved == False], effect=[Set(Ticket.approved, True)])
example = Scenario(action=approve, given=[Ticket()], then=[Ticket.approved == True])
goal = Reachable(Ticket.approved == True)
spec = Spec(id="ticket", name="Ticket", actions=[close, approve], scenarios=[example], queries=[goal])
"""
    path = baseline(tmp_path, source)
    path.write_text(
        source.replace('}, ["closed"])', "}, [])")
        .replace("le=1", "le=2")
        .replace("pre=[Ticket.approved == False], ", "")
    )
    check(path)
    check(path, "--base", "HEAD")
    report = full(path)
    assert changes(report, "Action:approve", "pre")[0]["change"] == "removed"
    (terminal,) = changes(report, "lifecycles:Ticket.status", "terminal")
    assert terminal["before"] == ["str", "closed"] and terminal["after"] is None
    assert any(
        r.get("field") == "attempts" and r.get("field_component") == "spec"
        for r in changes(report, "class:spec.py:Ticket", "fields")
    )
    assert full(path, "--compact")["verdict"] == "INCONCLUSIVE"


def test_module_first_imported_during_check_is_a_read_file(tmp_path):
    source = (
        MODEL
        + """
from analint.validator import scenario_runner
original = scenario_runner.evaluate
def read_during_check(*args, **kwargs):
    from late import value
    return original(*args, **kwargs)
scenario_runner.evaluate = read_during_check
"""
    )
    path = baseline(tmp_path, source, files={"late.py": "value = 18\n"})
    path.with_name("late.py").write_text("# comment\nvalue = 18\n")
    review = full(path)["change_review"]
    assert review["read_edits"] == ["late.py"]


@pytest.mark.parametrize(
    "declaration",
    [
        "from dataclasses import dataclass\n@dataclass\nclass Row:\n    age: int = 18",
        "from collections import namedtuple\nRow = namedtuple('Row', 'age', defaults=[18])",
        "from typing import NamedTuple\nclass Row(NamedTuple):\n    age: int = 18",
    ],
)
@pytest.mark.parametrize("edit", ["comment", "description"])
def test_unchanged_standard_generated_methods(tmp_path, declaration, edit):
    source = declaration + "\n" + MODEL.replace("age >= 18", "age >= Row().age")
    path = baseline(tmp_path, source)
    if edit == "comment":
        path.write_text("# comment\n" + source)
    else:
        path.write_text(
            source.replace("approve = Action(", 'approve = Action(description="New words", ')
        )
    full(path, code=0)


def test_full_fast_comparison_keeps_routes_read_only(tmp_path):
    path = baseline(
        tmp_path,
        MODEL
        + "\nfrom analint import AlwaysHolds\nspec.queries.append(AlwaysHolds(Applicant.age >= 16, id='adult'))\n",
    )
    lock = path.with_name("analint.lock")
    path.write_text("# comment\n" + path.read_text())
    args = ("--base", "HEAD", "--full", "--fast", "-f", "json")
    for _ in range(2):
        check(path, *args)
        assert not lock.exists()
    check(path, "--fast")
    assert lock.is_file()
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "add", "."],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "routes",
            "--no-gpg-sign",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    check(path, *args)
    lock.write_text(lock.read_text() + "\n# changed by user\n")
    before = lock.read_bytes()
    report = json.loads(check(path, *args, code=4))["change_review"]
    assert report["read_edits"] == ["analint.lock"]
    assert lock.read_bytes() == before


def test_description_used_as_numeric_input(tmp_path):
    source = (
        ("from operator import attrgetter\n" + MODEL)
        .replace("approve = Action(", 'approve = Action(description="18", ')
        .replace(
            "accept = Scenario",
            'LIMIT = int(attrgetter("description")(approve))\naccept = Scenario',
        )
        .replace("Applicant(age=15)", "Applicant(age=min(LIMIT, 16) - 1)")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace('description="18"', 'description="17"'))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["source_locations"]


def test_project_exec_remains_unverified(tmp_path):
    source = 'exec("VALUE = 18")\n' + MODEL.replace("age >= 18", "age >= VALUE")
    path = baseline(tmp_path, source)
    path.write_text("# comment\n" + source)
    assert any(
        "Unverified executed code" in reason
        for reason in full(path)["change_review"]["unsupported"]
    )


@pytest.mark.parametrize("attribute", ["model_fields_set", "__pydantic_fields_set__"])
def test_display_keyword_presence_observed_through_supplied_fields(tmp_path, attribute):
    source = MODEL.replace(
        "accept = Scenario",
        f"same = 'description' in approve.{attribute} and False\naccept = Scenario",
    ).replace("Applicant(age=18)", "Applicant(age=18, approved=same)")
    path = baseline(tmp_path, source)
    path.write_text(source.replace("approve = Action(", 'approve = Action(description="First", '))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["source_locations"]


def test_temporarily_replaced_field_access_keeps_metadata_edit_open(tmp_path):
    source = (
        MODEL.replace("approve = Action(", 'approve = Action(description="First", ')
        .replace(
            "accept = Scenario",
            "original = Action.__getattribute__\n"
            "Action.__getattribute__ = object.__getattribute__\n"
            "same = approve.description == 'Other'\n"
            "Action.__getattribute__ = original\n"
            "accept = Scenario",
        )
        .replace("Applicant(age=18)", "Applicant(age=18, approved=same)")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace('description="First"', 'description="Second"'))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["source_locations"]


@pytest.mark.parametrize("patch", ["init", "validator"])
@pytest.mark.parametrize("restore", [False, True])
def test_added_constructor_binding_keeps_metadata_edit_open(tmp_path, patch, restore):
    if patch == "init":
        setup = (
            "texts = []\noriginal = Action.__init__\n"
            "def recording(self, **values):\n"
            "    texts.append(values.get('description'))\n"
            "    original(self, **values)\n"
            "Action.__init__ = recording\n"
        )
        reset = "del Action.__init__\n"
    else:
        setup = (
            "texts = []\noriginal = Action.__pydantic_validator__\n"
            "class Recording:\n"
            "    def validate_python(self, values, **kwargs):\n"
            "        texts.append(values.get('description'))\n"
            "        return original.validate_python(values, **kwargs)\n"
            "Action.__pydantic_validator__ = Recording()\n"
        )
        reset = "Action.__pydantic_validator__ = original\n"
    source = (
        MODEL.replace("approve = Action(", setup + "approve = Action(description='18', ")
        .replace(
            "accept = Scenario",
            (reset if restore else "") + "LIMIT = int(texts[0])\naccept = Scenario",
        )
        .replace("Applicant(age=15)", "Applicant(age=min(LIMIT, 16) - 1)")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace("description='18'", "description='17'"))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert any("Runtime constructor changed" in reason for reason in review["unsupported"])


def test_added_runtime_method_without_metadata_change(tmp_path):
    source = MODEL + "\nAction.custom_method = lambda self: None\n"
    path = baseline(tmp_path, source)
    path.write_text("# comment\n" + source)
    review = full(path)["change_review"]
    assert any(
        "Runtime binding changed" in reason and "custom_method" in reason
        for reason in review["unsupported"]
    )


def test_removed_source_location_marks_base(tmp_path):
    path = baseline(tmp_path, "unused = 3\n" + MODEL)
    path.write_text(MODEL)
    for flags in ((), ("--compact",)):
        review = full(path, *flags)["change_review"]
        assert review["source_locations"] == ["spec.py:1 (base)"]
    assert "spec.py:1 (base)" in check(path, "--base", "HEAD", "--full", code=4)


def test_read_edits_compact_and_terminal_are_bounded(tmp_path):
    names = [f"input-{i}.txt" for i in range(8)]
    source = (
        "from pathlib import Path\n"
        "for name in " + repr(names) + ":\n"
        "    Path(__file__).with_name(name).read_text()\n" + MODEL
    )
    path = baseline(tmp_path, source, files=dict.fromkeys(names, "old"))
    for name in names:
        (tmp_path / name).write_text("new")
    assert full(path)["change_review"]["read_edits"] == names
    group = full(path, "--compact")["change_review"]["read_edits"]
    assert group["count"] == 8 and group["omitted"] == 5
    assert len(group["examples"]) == 3
    terminal = check(path, "--base", "HEAD", "--full", code=4)
    assert "input-0.txt" in terminal and "input-7.txt" not in terminal


def test_temporary_runtime_factory_replacement_keeps_metadata_edit_open(tmp_path):
    source = (
        MODEL.replace(
            "class Applicant(Entity):\n    age: int = 18",
            "from analint import Field\n"
            "from analint.models import entity\n"
            "texts = []\noriginal = entity.FieldSpec\n"
            "def recording(**values):\n"
            "    texts.append(values.get('description'))\n"
            "    return original(**values)\n"
            "entity.FieldSpec = recording\n"
            "age_field = Field(18, description='18')\n"
            "entity.FieldSpec = original\n"
            "class Applicant(Entity):\n    age: int = age_field",
        )
        .replace(
            "approve = Action",
            "LIMIT = int(texts[0])\napprove = Action",
        )
        .replace("Applicant(age=15)", "Applicant(age=min(LIMIT, 16) - 1)")
    )
    path = baseline(tmp_path, source)
    path.write_text(source.replace("description='18'", "description='17'"))
    review = full(path)["change_review"]
    assert review["changes"] == []
    assert review["source_locations"] or review["unsupported"]
