"""Full change checks combine the current verdict with source-only review."""

import json
import py_compile
import signal
import subprocess
import sys
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from analint.cli import app
from analint.impact import impact
from analint.validator.engine import validate
from analint.validator.selection import SelectionError

MODEL = """
from analint import Action, Entity, Reachable, Scenario, Set, Spec

class Approval(Entity):
    eligible: bool = False
    approved: bool = False

approve = Action(id="approve", pre=[Approval.eligible], effect=[Set(Approval.approved, True)])
example = Scenario(action=approve, given=[Approval(eligible=True)], then=[Approval.approved == True])
goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])
spec = Spec(id="approval", name="Approval", actions=[approve], scenarios=[example], queries=[goal])
"""
NO_GUARD = MODEL.replace("pre=[Approval.eligible], ", "")


def baseline(tmp_path, source=MODEL, *, package_files=None):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-b", "main")
    path = tmp_path / "spec.py"
    if package_files is not None:
        path = tmp_path / f"book_{uuid4().hex}" / "spec.py"
        for name, content in package_files.items():
            file = path.parent / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
    path.write_text(source)
    git("add", ".")
    git("commit", "-m", "baseline", "--no-gpg-sign")
    return path, git("rev-parse", "HEAD")


def check(path, *args, code=0):
    result = CliRunner().invoke(app, ["check", str(path), *args])
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


@pytest.mark.parametrize("format_args", [("-f", "json"), ("-f", "json", "--compact"), ()])
@pytest.mark.parametrize("stage", ["load", "comparison"])
def test_default_deadline_before_review_prepared(tmp_path, monkeypatch, format_args, stage):
    from analint import source_refs
    from analint.validator import engine, run_budget

    path, _ = baseline(tmp_path)
    clock = 0.0
    monkeypatch.setattr(run_budget, "monotonic", lambda: clock)
    # Simulate platforms without the POSIX timer. Explicit timer options still
    # require it, but the default must poll cooperatively.
    monkeypatch.delattr(signal, "setitimer", raising=False)
    prepare = engine.prepare_model
    compare = source_refs.review_changes

    def load(*args, **kwargs):
        nonlocal clock
        clock += 5 if stage == "load" else 2
        return prepare(*args, **kwargs)

    def review(*args, **kwargs):
        nonlocal clock
        assert clock == 2
        clock += 3
        return compare(*args, **kwargs)

    monkeypatch.setattr(engine, "prepare_model", load)
    monkeypatch.setattr(source_refs, "review_changes", review)
    args = ("--base", "HEAD", "--full")
    output = check(path, *args, *format_args, code=4)
    if format_args:
        report = json.loads(output)
        assert report["verdict"] == "INCONCLUSIVE" and not report["passed"]
        assert report["interruption"]["limit"] == "deadline"
        assert report["interruption"]["elapsed_seconds"] == 5
        assert report["interruption"]["pending_checks"] == ["scenario:example", "query:goal"]
        assert not report["scenarios"] and not report["queries"]
    else:
        assert "Partial report" in output and "--deadline" in output
        assert "INCONCLUSIVE" in output
    for option in ("--deadline", "--coverage-seconds"):
        error = json.loads(check(path, *args, option, "10", "-f", "json", code=2))
        assert "POSIX main thread" in error["error"]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
@pytest.mark.parametrize("format_args", [("-f", "json"), ("-f", "json", "--compact"), ()])
def test_default_alarm_during_loading(tmp_path, monkeypatch, format_args):
    path, _ = baseline(tmp_path)

    def interrupt(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr("analint.validator.engine.prepare_model", interrupt)
    output = check(path, "--base", "HEAD", "--full", *format_args, code=4)
    if format_args:
        report = json.loads(output)
        assert report["verdict"] == "INCONCLUSIVE" and not report["passed"]
        assert report["interruption"]["location"] == "model preparation"
        assert "change_review" not in report
    else:
        assert "model preparation incomplete" in output
        assert "--deadline" in output and "INCONCLUSIVE" in output


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_default_deadline_keeps_structural_failure_during_source_comparison(tmp_path, monkeypatch):
    path, _ = baseline(tmp_path)
    path.write_text(MODEL.replace("actions=[approve]", "actions=[approve, approve.model_copy()]"))

    def interrupt(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr("analint.source_refs.review_changes", interrupt)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=1))
    assert report["verdict"] == "FAIL"
    assert any(row["severity"] == "ERROR" for row in report["structural"])
    assert report["interruption"]["location"] == "change review preparation"


@pytest.mark.parametrize(
    "historical_tripwire", ["", '\nraise RuntimeError("Historical source executed")\n']
)
def test_removed_guard_in_conditionally_loaded_module(tmp_path, historical_tripwire):
    path, commit = baseline(
        tmp_path,
        "if True:\n    from .rules import spec\n",
        package_files={
            "__init__.py": "",
            "rules.py": MODEL + historical_tripwire,
        },
    )
    rules = path.with_name("rules.py")
    rules.write_text(NO_GUARD)
    key = f"{rules.relative_to(tmp_path)}:approve"
    plain = json.loads(check(path, "-f", "json"))
    assert plain["verdict"] == "PASS" and plain["passed"] is True
    focused = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert focused["never_fired_scope"] == {"base": commit, "actions": []}
    assert impact("HEAD", path)["changed_action_rules"] == []

    args = ("--base", "HEAD", "--full")
    for compact in ((), ("--compact",)):
        report = json.loads(check(path, *args, "-f", "json", *compact, code=4))
        assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
        assert report["never_fired_scope"] == {"base": commit, "actions": ["approve"]}
        review = report["change_review"]
        (rule,) = review["changed_action_rules"]
        assert (rule["key"], rule["id"], rule["component"], rule["classification"]) == (
            key,
            "approve",
            "pre",
            "removed",
        )
        assert rule["before"] == {"expression": "Approval.eligible", "line": 8, "index": 0}
        assert rule["after"] is None
        (restoration,) = review["guard_restorations"]["rows"]
        assert restoration["action_id"] == "approve"
        assert restoration["source"] == {"id": key, "line": 8}
        assert restoration["before"] == rule["before"]
        assert restoration["after"] is None and restoration["status"] == "missed"
    terminal = " ".join(check(path, *args, code=4).split())
    assert "approve pre: removed" in terminal and "INCONCLUSIVE" in terminal
    restoration = terminal.split("Guard restorations", 1)[1]
    assert key in restoration and "Approval.eligible" in restoration and "missed" in restoration


def test_weakened_check_in_module_imported_by_function(tmp_path):
    path, _ = baseline(
        tmp_path,
        "def load():\n    from .rules import spec\n    return spec\n\nspec = load()\n",
        package_files={"__init__.py": "", "rules.py": MODEL},
    )
    rules = path.with_name("rules.py")
    rules.write_text(MODEL.replace(", then=[Approval.approved == True]", ""))
    plain = json.loads(check(path, "--strict", "-f", "json"))
    assert plain["verdict"] == "PASS" and plain["scenarios"][0]["passed"]
    args = ("--base", "HEAD", "--full", "--strict")
    report = json.loads(check(path, *args, "-f", "json", code=4))
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
    review = report["change_review"]
    assert review["open_reasons"]["changed_checks"] and not review["changed_action_rules"]
    (example,) = review["changed_checks"]
    assert example["key"] == f"{rules.relative_to(tmp_path)}:example"
    assert (example["id"], example["component"], example["classification"]) == (
        "example",
        "then",
        "removed",
    )
    assert example["before"]["expression"] == "Approval.approved == True"
    assert example["after"] is None
    terminal = " ".join(check(path, *args, code=4).split())
    assert "example then: removed" in terminal


@pytest.mark.parametrize("edit", ["unchanged", "formatting", "unrelated"])
def test_conditionally_loaded_module_keeps_review_closed_without_semantic_edits(tmp_path, edit):
    path, _ = baseline(
        tmp_path,
        "try:\n    from .rules import spec\nexcept ImportError:\n    raise\n",
        package_files={"__init__.py": "", "rules.py": MODEL, "unrelated.py": "unused = True\n"},
    )
    if edit == "formatting":
        path.with_name("rules.py").write_text("# Comment\n" + MODEL.replace(" = ", "="))
    elif edit == "unrelated":
        path.with_name("unrelated.py").write_text("unused = False\n")

    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json"))
    assert report["verdict"] == "PASS" and report["passed"] is True
    assert not report["change_review"]["open_reasons"]
    assert not report["change_review"]["source_edits"]


def test_missing_loaded_source_is_a_comparison_error(tmp_path):
    path, _ = baseline(
        tmp_path,
        "if True:\n    from .rules import spec\n",
        package_files={"__init__.py": "", "rules.py": MODEL},
    )
    check(path)  # Keep the already loaded modules in the in-process loader cache.
    rules = path.with_name("rules.py")
    rules.unlink()
    error = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))
    assert error["kind"] == "usage"
    assert f"Missing loaded source {rules.relative_to(tmp_path)}" in error["error"]


@pytest.mark.parametrize(
    "install_dir",
    [".venv/lib/python3.14/site-packages", ".venv/lib", "site-packages", "dist-packages"],
)
def test_full_review_ignores_loaded_environment_modules(tmp_path, monkeypatch, install_dir):
    package_name = f"installed_{uuid4().hex}"
    path, _ = baseline(tmp_path, f"import {package_name}\n" + MODEL)
    install = tmp_path / install_dir
    package = install / package_name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from .constants import *\n")
    (package / "constants.py").write_text("limit = 1\n")
    monkeypatch.syspath_prepend(str(install))

    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json"))
    assert report["verdict"] == "PASS" and report["passed"] is True
    assert not report["change_review"]["open_reasons"]
    assert not report["change_review"]["source_edits"]


def test_loaded_bytecode_without_python_source_is_a_comparison_error(tmp_path):
    path, _ = baseline(
        tmp_path,
        "if True:\n    from .rules import spec\n",
        package_files={"__init__.py": "", "rules.py": MODEL},
    )
    rules = path.with_name("rules.py")
    bytecode = rules.with_suffix(".pyc")
    py_compile.compile(str(rules), cfile=str(bytecode), doraise=True)
    rules.unlink()

    check(path)
    error = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))
    assert error["kind"] == "usage"
    assert f"Cannot compare loaded source {bytecode.relative_to(tmp_path)}" in error["error"]


def test_loaded_source_through_external_alias_is_a_comparison_error(tmp_path):
    alias = f"linked_{uuid4().hex}"
    path, _ = baseline(
        tmp_path,
        f"if True:\n    from {alias} import spec\n",
        package_files={"__init__.py": "", "rules.py": MODEL},
    )
    (tmp_path / f"{alias}.py").symlink_to(path.with_name("rules.py"))

    check(path)
    error = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))
    assert error["kind"] == "usage"
    assert "Cannot inspect symbolic link" in error["error"]
    assert error["error"].endswith(f"/{alias}.py")


@pytest.mark.parametrize("rule_file", ["__init__.py", "rules.py"])
def test_removed_guard_in_implicit_entry_initializer(tmp_path, rule_file):
    # Importing spec.py binds the submodule as package.spec, so name the root model separately.
    source = MODEL.replace("spec = Spec", "model = Spec")
    files = {rule_file: source}
    if rule_file == "rules.py":
        files["__init__.py"] = "from .rules import model\n"
    path, commit = baseline(tmp_path, '"""Approval model."""\n', package_files=files)
    rules = path.with_name(rule_file)
    rules.write_text(source.replace("pre=[Approval.eligible], ", ""))

    plain = json.loads(check(path, "-f", "json"))
    focused = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert plain["verdict"] == focused["verdict"] == "PASS"
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["verdict"] == "INCONCLUSIVE"
    assert (
        report["never_fired_scope"]
        == focused["never_fired_scope"]
        == {"base": commit, "actions": ["approve"]}
    )
    review = report["change_review"]
    key = f"{rules.relative_to(tmp_path)}:approve"
    (row,) = review["changed_action_rules"]
    assert (row["key"], row["id"], row["component"], row["classification"]) == (
        key,
        "approve",
        "pre",
        "removed",
    )
    assert row["before"] == {"expression": "Approval.eligible", "line": 8, "index": 0}
    assert row["after"] is None
    assert review["source_edits"] == [str(rules.relative_to(tmp_path))]
    assert review["open_reasons"]["changed_action_rules"]
    assert impact("HEAD", path)["changed_action_rules"] == [row]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "approve pre: removed" in terminal and "Approval.eligible" in terminal


def test_implicit_intermediate_initializer_with_repeated_and_cyclic_imports(tmp_path):
    source = MODEL.replace("given=[Approval(eligible=True)])", "given=[Approval(eligible=False)])")
    source += "\nfrom .inner import leaf\nfrom pathlib import Path\n"
    old = source.replace("Reachable", "Unreachable")
    path, _ = baseline(
        tmp_path,
        "from .outer.inner.leaf import value\n",
        package_files={
            "__init__.py": "",
            "outer/__init__.py": old + "Path(__file__).with_name('historical-executed').touch()\n",
            "outer/inner/__init__.py": "",
            "outer/inner/leaf.py": "from . import sibling\nvalue = 1\n",
            "outer/inner/sibling.py": "from . import leaf\n",
        },
    )
    initializer = path.parent / "outer/__init__.py"
    initializer.write_text(
        source.replace("pre=[Approval.eligible], ", "")
        + "Path(__file__).with_name('current-executed').touch()\n"
    )
    historical = initializer.with_name("historical-executed")
    current = initializer.with_name("current-executed")

    static = impact("HEAD", path)
    assert not historical.exists() and not current.exists()
    (guard,) = static["changed_action_rules"]
    (goal,) = static["changed_checks"]
    key = str(initializer.relative_to(tmp_path))
    assert (guard["key"], guard["classification"]) == (f"{key}:approve", "removed")
    assert (goal["key"], goal["classification"]) == (f"{key}:goal", "reversed")
    assert goal["before"] == {
        "expression": "goal = Unreachable(Approval.approved == True, given=[Approval(eligible=False)])",
        "line": 10,
    }
    assert goal["after"] == {
        "expression": "goal = Reachable(Approval.approved == True, given=[Approval(eligible=False)])",
        "line": 10,
    }

    plain = json.loads(check(path, "-f", "json"))
    assert plain["verdict"] == "PASS" and plain["queries"][0]["status"] == "PASS"
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["never_fired_scope"]["actions"] == ["approve"]
    review = report["change_review"]
    assert review["changed_action_rules"] == [guard]
    assert review["changed_checks"] == [goal]
    assert review["source_edits"] == [key]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "approve pre: removed" in terminal and "goal declaration: reversed" in terminal
    assert not historical.exists() and current.exists()


def test_base_only_initializer_is_compared(tmp_path):
    path, _ = baseline(
        tmp_path,
        package_files={
            "__init__.py": (
                "from analint import Reachable\nfrom .spec import Approval\n"
                "retired = Reachable(Approval.approved == False)\n"
            )
        },
    )
    initializer = path.with_name("__init__.py")
    initializer.unlink()
    assert json.loads(check(path, "-f", "json"))["verdict"] == "PASS"
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    key = str(initializer.relative_to(tmp_path))
    assert review["source_edits"] == [key]
    (row,) = review["changed_checks"]
    assert (row["key"], row["classification"]) == (f"{key}:retired", "removed")
    assert row["before"]["line"] == 3 and row["after"] is None
    assert "retired declaration: removed" in " ".join(
        check(path, "--base", "HEAD", "--full", code=4).split()
    )


@pytest.mark.parametrize("formatting", [False, True])
def test_unchanged_initializers_and_unrelated_packages_keep_review_closed(tmp_path, formatting):
    path, _ = baseline(
        tmp_path,
        "from .nested.leaf import value\n" + MODEL,
        package_files={
            "__init__.py": "root_value = 1\n",
            "nested/__init__.py": "nested_value = 2\n",
            "nested/leaf.py": "value = 3\n",
            "unrelated/__init__.py": "unused = True\n",
        },
    )
    if formatting:
        for name in ("__init__.py", "nested/__init__.py"):
            file = path.parent / name
            file.write_text("# Comment\n" + file.read_text().replace(" = ", "="))
    (path.parent / "unrelated/__init__.py").write_text("unused = False\n")
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json"))
    assert report["verdict"] == "PASS"
    assert not report["change_review"]["open_reasons"]
    assert not report["change_review"]["source_edits"]


@pytest.mark.parametrize("compact", [(), ("--compact",)])
def test_removed_last_guard_keeps_review_open(tmp_path, compact):
    path, commit = baseline(tmp_path)
    path.write_text(NO_GUARD)
    args = ("-f", "json", *compact)
    plain = json.loads(check(path, *args))
    focused = json.loads(check(path, *args, "--base", "HEAD"))
    assert plain["verdict"] == focused["verdict"] == "PASS"
    assert "change_review" not in plain and "change_review" not in focused
    assert "CHANGE REVIEW" not in check(path, "--base", "HEAD")

    report = json.loads(check(path, *args, "--base", "HEAD", "--full", "--strict", code=4))
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False
    assert report["scenarios"][0]["passed"]
    assert report["queries"][0]["status"] == "PASS"
    assert (
        report["never_fired_scope"]
        == focused["never_fired_scope"]
        == {"base": commit, "actions": ["approve"]}
    )
    review = report["change_review"]
    assert review["base"] == commit
    assert review["open_reasons"]["changed_action_rules"]
    (row,) = review["changed_action_rules"]
    assert (row["id"], row["component"], row["classification"]) == ("approve", "pre", "removed")
    assert row["before"]["expression"] == "Approval.eligible" and row["after"] is None
    trials = review["example_trials"]
    assert trials["status"] == "completed" and trials["pending"] == 0
    assert [(r["component"], r["status"]) for r in trials["rows"]] == [("effect", "detected")]
    # All static evidence has the same row shapes and contents as standalone impact.
    for key, value in impact("HEAD", path).items():
        assert review[key] == value
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "approve pre: removed" in terminal and "Approval.eligible" in terminal
    assert "INCONCLUSIVE" in terminal and "change_review in -f json" in terminal


def test_import_only_reversal_without_action_or_declaration_deltas(tmp_path):
    source = MODEL.replace("Reachable,", "Unreachable as Check,").replace(
        "goal = Reachable", "goal = Check"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("Unreachable as Check", "Reachable as Check"))
    check(path, "--base", "HEAD")
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["never_fired_scope"]["actions"] == []
    assert "never_fired_scope_note" in report
    review = report["change_review"]
    assert review["added"] == review["removed"] == review["changed"] == []
    (row,) = review["changed_checks"]
    assert (row["id"], row["component"], row["classification"]) == (
        "goal",
        "declaration",
        "reversed",
    )
    assert row["before"]["constructor"] == "Unreachable"
    assert row["after"]["constructor"] == "Reachable"
    assert review["open_reasons"]["changed_checks"]


def test_source_fallback_without_inventory_or_declaration_deltas(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(MODEL.replace("Action, Entity,", "Action, Entity, Field,"))
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert review["open_reasons"].keys() == {"source_edits"}
    assert review["source_edits"] == ["spec.py"]
    assert report["never_fired_scope"]["actions"] == []


def test_removed_check_and_membership_are_retained(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(
        MODEL.replace(
            "goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])\n", ""
        ).replace(", queries=[goal]", "")
    )
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert review["changed_checks"][0]["id"] == "goal"
    assert review["changed_checks"][0]["classification"] == "removed"
    assert review["membership_review"][0]["id"] == "goal"
    assert review["open_reasons"]["membership_review"]
    assert "goal declaration: removed" in " ".join(
        check(path, "--base", "HEAD", "--full", code=4).split()
    )


@pytest.mark.parametrize("adding", [True, False])
def test_action_registration_review_uses_declaration_identity(tmp_path, adding):
    source = """
from analint import Action, AlwaysHolds, Entity, Not, Param, Set, Spec
class Gate(Entity):
    locked: bool = True
    open: bool = False
first = Action(id="fire", params=[Param("n", 1, 2)], pre=[Not(Gate.locked)], effect=[Set(Gate.open, True)])
second = Action(id="fire", params=[Param("n", 3, 4)], pre=[Not(Gate.locked)], effect=[Set(Gate.open, True)])
q = AlwaysHolds(Not(Gate.open))
spec = Spec(id="s", name="S", actions=[first, second], queries=[q])
"""
    unregistered = source.replace("actions=[first, second]", "actions=[first]")
    marker = tmp_path / "historical-executed"
    path, _ = baseline(
        tmp_path,
        (unregistered if adding else source)
        + f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n",
    )
    path.write_text(source if adding else unregistered)
    static = impact("HEAD", path)
    (row,) = static["action_membership_review"]
    assert (row["key"], row["id"], row["classification"]) == (
        "spec.py:second",
        "fire",
        "added" if adding else "removed",
    )
    focused = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert focused["never_fired_scope"]["actions"] == []
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    expected = ["fire(n=3)", "fire(n=4)"] if adding else []
    assert report["never_fired_scope"]["actions"] == expected
    assert report["queries"][0].get("never_fired", {}) == (
        {"canonical": expected} if adding else {}
    )
    assert report["queries"][0]["never_fired_outside_scope"] == {
        "canonical": ["fire(n=1)", "fire(n=2)"]
    }
    for key, value in static.items():
        assert report["change_review"][key] == value
    assert report["change_review"]["open_reasons"]["action_membership_review"]
    trials = report["change_review"]["example_trials"]
    assert trials["status"] == "completed" and trials["pending"] == 0
    assert [row["action_id"] for row in trials["rows"]] == [
        action_id for action_id in expected for _ in range(2)
    ]
    assert all(
        row["status"] == "untested" and row["source"] == {"id": "spec.py:second", "line": 7}
        for row in trials["rows"]
    )
    assert not marker.exists()
    result = CliRunner().invoke(
        app, ["mutate", "-p", str(path), "--base", "HEAD", "--full", "-f", "json"]
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["actions"] == []


def test_new_action_that_fires_keeps_registration_review_open(tmp_path):
    source = MODEL.replace(
        "spec = Spec", "permit = Action(effect=[Set(Approval.eligible, True)])\nspec = Spec"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("actions=[approve]", "actions=[approve, permit]"))
    plain = json.loads(check(path, "-f", "json"))
    assert plain["verdict"] == "PASS"
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["never_fired_scope"]["actions"] == ["permit"]
    assert "never_fired" not in report["queries"][0]
    assert report["change_review"]["open_reasons"]["action_membership_review"]


ADDITION_MODEL = (
    MODEL.replace("Entity, Reachable", "Entity, Expect, Reachable")
    .replace(
        "goal = Reachable",
        "second = Scenario(action=approve, given=[Approval(eligible=True)])\ngoal = Reachable",
    )
    .replace("scenarios=[example]", "scenarios=[example, second]")
)
NEW_SCENARIO = 'added = Scenario(id="added", action=approve, given=[Approval(eligible=True)], then=[Approval.approved == True])\n'
REFUSAL = "refusal = Scenario(action=approve, given=[Approval()], expected=Expect.FAIL)\n"


@pytest.mark.parametrize(
    "case", ["multiple", "empty", "omitted", "contract", "explicit_domain", "alias"]
)
def test_pure_scenario_additions(tmp_path, case):
    source = ADDITION_MODEL
    declaration = NEW_SCENARIO
    if case in ("empty", "omitted"):
        source = (
            source[: source.index("example = Scenario")]
            + source[source.index("goal = Reachable") :]
        )
        source = source.replace(
            "scenarios=[example, second], ", "scenarios=[], " if case == "empty" else ""
        )
        current = source.replace("spec = Spec", declaration + "spec = Spec")
        current = (
            current.replace("queries=[goal]", "scenarios=[added], queries=[goal]")
            if case == "omitted"
            else current.replace("scenarios=[]", "scenarios=[added]")
        )
    else:
        if case == "alias":
            source = source.replace("Scenario,", "Scenario as Example,").replace(
                "Scenario(", "Example("
            )
            declaration = declaration.replace("added = Scenario(", "added: Example = Example(")
        if case == "contract":
            source = (
                source.replace("import Action", "import Contract, Action")
                .replace(
                    "spec = Spec",
                    "fragment = Contract(id='fragment', actions=[approve])\nspec = Spec",
                )
                .replace("actions=[approve], scenarios", "imports=[fragment], scenarios")
            )
        if case == "explicit_domain":
            source = source.replace(
                "class Approval", "class Note(Entity):\n    value: int = 0\n\nclass Approval"
            ).replace("actions=[approve]", "entities=[Note], actions=[approve]")
            declaration = declaration.replace(
                "Approval(eligible=True)", "Approval(eligible=True), Note()"
            )
        current = source.replace(
            "example =",
            declaration
            + (REFUSAL.replace("Scenario(", "Example(") if case == "alias" else REFUSAL)
            + "example =",
        ).replace("scenarios=[example, second]", "scenarios=[added, example, refusal, second]")
    path, _ = baseline(tmp_path, source)
    path.write_text(current)
    args = ("--base", "HEAD", "--full")
    report = json.loads(check(path, *args, "-f", "json"))
    review = report["change_review"]
    assert not review["open_reasons"]
    assert review["added"] and review["changed"] and review["source_edits"]
    for key, value in impact("HEAD", path).items():
        assert review[key] == value
    resolution = review["resolved_scenario_additions"]
    assert resolution["scenario_ids"] == (
        ["added"] if case in ("empty", "omitted") else ["added", "refusal"]
    )
    assert all(row["passed"] for row in report["scenarios"])
    assert "Only checks were added" in check(path, *args)
    compact = json.loads(check(path, *args, "-f", "json", "--compact"))
    assert compact["change_review"]["resolved_scenario_additions"] == resolution


@pytest.mark.parametrize(
    ("case", "code"),
    [
        (case, 4)
        for case in (
            "removal",
            "replacement",
            "reorder",
            "duplicate",
            "assertion",
            "dependency",
            "rule",
            "namespace",
            "root_read",
            "opaque",
            "domain",
            "event",
            "lifecycle",
            "inverted_expectation",
        )
    ]
    + [("expectation", 1), ("failure", 1)],
)
def test_scenario_addition_near_misses(tmp_path, case, code):
    source = ADDITION_MODEL
    declaration = NEW_SCENARIO
    if case == "dependency":
        source = source.replace(
            "example = Scenario", "required = Approval.approved == True\nexample = Scenario"
        ).replace("then=[Approval.approved == True]", "then=[required]")
    elif case == "namespace":
        source = source.replace(
            "then=[Approval.approved == True]",
            "then=[] if 'add' + 'ed' in globals() else [Approval.approved == True]",
        )
    elif case == "root_read":
        source += "\nobserved = spec.scenarios\n"
    elif case == "replacement":
        source = source.replace(
            "spec = Spec",
            "alternate = Scenario(action=approve, given=[Approval(eligible=True)])\nspec = Spec",
        )
    elif case == "opaque":
        source = source.replace(
            "spec = Spec", "registered = [example, second]\nspec = Spec"
        ).replace("scenarios=[example, second]", "scenarios=registered")
    elif case in ("domain", "event", "lifecycle"):
        extra = {
            "domain": "class Note(Entity):\n    value: int = 0",
            "event": "class Note(Event):\n    value: int = 0",
            "lifecycle": "class Note(Entity):\n    value: int = Lifecycle(initial=0, transitions={0: [1]})",
        }[case]
        source = source.replace("import Action", "import Event, Lifecycle, Action").replace(
            "class Approval", extra + "\n\nclass Approval"
        )
        declaration = declaration.replace(
            "Approval(eligible=True)", "Approval(eligible=True), Note()"
        )
    elif case == "failure":
        declaration = declaration.replace("== True", "== False")
    current = source.replace("example = Scenario", declaration + "example = Scenario").replace(
        "scenarios=[example, second]", "scenarios=[example, second, added]"
    )
    edits = {
        "removal": ("scenarios=[example, second, added]", "scenarios=[example, added]"),
        "replacement": (
            "scenarios=[example, second, added]",
            "scenarios=[example, alternate, added]",
        ),
        "reorder": ("scenarios=[example, second, added]", "scenarios=[second, example, added]"),
        "duplicate": (
            "scenarios=[example, second, added]",
            "scenarios=[example, second, added, added]",
        ),
        "assertion": ("then=[Approval.approved == True])\nsecond", "then=[])\nsecond"),
        "dependency": (
            "required = Approval.approved == True",
            "required = Approval.eligible == True",
        ),
        "rule": ("pre=[Approval.eligible]", "pre=[]"),
        "expectation": (
            "second = Scenario(action=approve,",
            "second = Scenario(expected=Expect.FAIL, action=approve,",
        ),
        "inverted_expectation": (
            "second = Scenario(action=approve, given=[Approval(eligible=True)])",
            "second = Scenario(action=approve, given=[Approval()], expected=Expect.FAIL)",
        ),
        "opaque": ("registered = [example, second]", "registered = [example, second, added]"),
    }
    if case in edits:
        old, new = edits[case]
        assert old in current
        current = current.replace(old, new)
    path, _ = baseline(tmp_path, source)
    path.write_text(current)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=code))
    review = report["change_review"]
    assert review["open_reasons"] and "resolved_scenario_additions" not in review
    assert review["property_trials"]["baseline"]["verdict"] == ("PASS" if code == 4 else "FAIL")


@pytest.mark.parametrize(
    ("case", "missed"),
    [
        ("covered", None),
        ("no_refusal", "permit.pre.0"),
        ("no_assertion", "permit.effect.0"),
        ("second", "permit.pre.1"),
        ("nested", "permit.pre.0.exprs.1"),
        ("weaken", None),
        ("domain", None),
        ("post", None),
    ],
)
def test_action_and_scenario_additions(tmp_path, case, missed):
    source = ADDITION_MODEL.replace("import Action", "import And, Action")
    if case == "domain":
        source = source.replace(
            "class Approval", "class Note(Entity):\n    allowed: bool = True\n\nclass Approval"
        )
    action = "permit = Action(pre=[Approval.approved], effect=[Set(Approval.eligible, True)])\n"
    happy = "happy = Scenario(action=permit, given=[Approval(approved=True)], then=[Approval.eligible == True])\n"
    refusal = "blocked = Scenario(action=permit, given=[Approval()], expected=Expect.FAIL)\n"
    if case == "no_refusal":
        refusal = ""
    if case == "no_assertion":
        happy = happy.replace(", then=[Approval.eligible == True]", "")
    if case in ("second", "nested"):
        guard = (
            "Approval.approved, Approval.eligible == False"
            if case == "second"
            else "And(Approval.approved, Approval.eligible == False)"
        )
        action = action.replace("pre=[Approval.approved]", f"pre=[{guard}]")
    if case == "post":
        action = action.replace("effect=[", "post=[Approval.eligible], effect=[")
    scenarios = ["happy"] + (["blocked"] if refusal else [])
    if case == "domain":
        action = action.replace("pre=[Approval.approved]", "pre=[Approval.approved, Note.allowed]")
        happy = happy.replace("Approval(approved=True)]", "Approval(approved=True), Note()]")
        refusal = refusal.replace("Approval()]", "Approval(), Note()]")
        refusal += "note_blocked = Scenario(action=permit, given=[Approval(approved=True), Note(allowed=False)], expected=Expect.FAIL)\n"
        scenarios.append("note_blocked")
    current = (
        source.replace("spec = Spec", action + happy + refusal + "spec = Spec")
        .replace("actions=[approve]", "actions=[approve, permit]")
        .replace(
            "scenarios=[example, second]", f"scenarios=[example, second, {', '.join(scenarios)}]"
        )
    )
    if case == "weaken":
        current = current.replace("then=[Approval.approved == True])\nsecond", "then=[])\nsecond")
    path, _ = baseline(tmp_path, source)
    path.write_text(current)
    code = 0 if case == "covered" else 4
    args = ("--base", "HEAD", "--full")
    report = json.loads(check(path, *args, "-f", "json", code=code))
    review = report["change_review"]
    assert review["property_trials"]["baseline"]["verdict"] == "PASS"
    assert bool(review["open_reasons"]) == (code == 4)
    execution = next(row for row in review["action_execution"] if row["action_id"] == "permit")
    assert execution["accepted_scenarios"] == ["happy"]
    rows = [row for row in review["example_trials"]["rows"] if row["action_id"] == "permit"]
    assert any(row["status"] == "detected" for row in rows)
    if missed:
        assert missed in execution["review_resolution"]
        assert "missed" in execution["review_resolution"]
        assert execution["review_resolution"] in " ".join(check(path, *args, code=code).split())
    elif code == 0:
        assert "All rule deletions detected" in execution["review_resolution"]
    else:
        assert "review_resolution" not in execution
        if case in ("weaken", "domain"):
            assert all(row["status"] == "detected" and row["first_failure"] for row in rows)


@pytest.mark.parametrize("source", [MODEL, NO_GUARD])
def test_field_edit_has_independent_review_evidence(tmp_path, source):
    path, _ = baseline(tmp_path)
    path.write_text(source.replace("eligible: bool = False", "eligible: bool = True"))
    check(path, "--base", "HEAD")
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert "spec.py:Approval" in review["changed"]
    assert bool(review["changed_action_rules"]) == (source == NO_GUARD)
    assert review["open_reasons"]["changed"]
    assert review["open_reasons"]["changed_field_rules"]
    assert review["changed_field_rules"] == [
        {
            "key": "spec.py:Approval",
            "field": "eligible",
            "component": "default",
            "classification": "changed",
            "before": {"expression": "False", "line": 5},
            "after": {"expression": "True", "line": 5},
        }
    ]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "spec.py:Approval (no direct rule or check inventory row)" in terminal
    assert "spec.py:Approval.eligible default: changed before: False after: True" in terminal


def test_full_review_keeps_bound_and_terminal_changes_open(tmp_path):
    source = """\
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
    path, _ = baseline(tmp_path, source)
    # The existing open-ticket example still passes. Approval can now also
    # follow close, a sequence that the example does not exercise.
    path.write_text(
        source.replace('}, ["closed"])', "}, [])")
        .replace("le=1", "le=2")
        .replace("pre=[Ticket.approved == False], ", "")
    )
    plain = json.loads(check(path, "-f", "json"))
    focused = json.loads(check(path, "--base", "HEAD", "-f", "json"))
    assert plain["verdict"] == focused["verdict"] == "PASS"
    args = ("--base", "HEAD", "--full", "-f", "json")
    report = json.loads(check(path, *args, code=4))
    compact = json.loads(check(path, *args, "--compact", code=4))
    assert report["verdict"] == compact["verdict"] == "INCONCLUSIVE"
    review = report["change_review"]
    assert review["open_reasons"]["changed_field_rules"]
    assert review["changed_action_rules"]
    assert review["changed_field_rules"] == [
        {
            "key": "spec.py:Ticket",
            "field": "attempts",
            "component": "le",
            "classification": "changed",
            "before": {"expression": "1", "line": 5},
            "after": {"expression": "2", "line": 5},
        },
        {
            "key": "spec.py:Ticket",
            "field": "status",
            "component": "terminal",
            "classification": "removed",
            "before": {"expression": "'closed'", "line": 4},
            "after": None,
        },
    ]
    assert (
        compact["change_review"]["changed_field_rules"]
        == impact("HEAD", path)["changed_field_rules"]
        == review["changed_field_rules"]
    )


@pytest.mark.parametrize("source", [MODEL, "# Comment\n\n" + MODEL.replace("pre=[", "pre = [")])
def test_identical_source_or_formatting_only_is_pass(tmp_path, source):
    path, _ = baseline(tmp_path)
    path.write_text(source)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json"))
    assert report["verdict"] == "PASS" and report["passed"] is True
    assert not report["change_review"]["open_reasons"]
    assert not report["change_review"]["source_edits"]
    assert "never_fired_scope_note" not in report
    assert report["change_review"]["example_trials"] == {
        "status": "completed",
        "total": 0,
        "pending": 0,
        "rows": [],
    }
    assert report["change_review"]["rule_deletions"] == {
        "status": "completed",
        "example_stage": "completed",
        "property_stage": "completed",
        "missed": [],
        "unresolved": [],
        "pending_examples": 0,
    }
    assert validate(path, base="HEAD", full=True).is_successful


def test_base_is_not_executed_and_source_statements_are_reported(tmp_path):
    marker = tmp_path / "base-executed"
    path, _ = baseline(
        tmp_path,
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "raise RuntimeError('historical code')\n" + MODEL,
    )
    path.write_text(MODEL)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    assert report["change_review"]["statement_review"]
    assert not marker.exists()


@pytest.mark.parametrize("strict", [False, True])
def test_current_failures_take_precedence(tmp_path, strict):
    path, _ = baseline(tmp_path)
    if strict:
        path.write_text(NO_GUARD + "\norphan = Action()\n")
        flags = ("--strict",)
    else:
        path.write_text(NO_GUARD.replace("Approval.approved == True", "Approval.approved == False"))
        flags = ()
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *flags, code=1))
    assert report["verdict"] == "FAIL" and report["passed"] is False
    assert report["change_review"]["changed_action_rules"]
    assert "FAIL" in check(path, "--base", "HEAD", "--full", *flags, code=1)


@pytest.mark.parametrize(
    "flags",
    [
        (),
        ("--base", "HEAD", "--only", "goal"),
        ("--base", "HEAD", "--check", "goal"),
        ("--base", "HEAD", "--scenario", "example"),
        ("--base", "HEAD", "--tag", "example"),
        ("--base", "HEAD", "--what-if", "extra.py"),
        ("--base", "no-such-ref"),
    ],
)
def test_full_usage_errors(tmp_path, flags):
    path, _ = baseline(tmp_path)
    error = json.loads(check(path, "--full", *flags, "-f", "json", code=2))
    assert error["kind"] == "usage"
    assert "--full" in error["error"] or "--base" in error["error"]


def test_comparison_error_and_current_load_error(tmp_path):
    path, _ = baseline(tmp_path, "return\n" + MODEL)
    path.write_text(MODEL)
    error = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=2))
    assert error["kind"] == "usage" and "--base" in error["error"]
    broken = tmp_path / "broken.py"
    broken.write_text("invalid ?")
    report = json.loads(check(broken, "--base", "HEAD", "--full", "-f", "json", code=3))
    assert report["load_errors"]


def test_library_rejects_partial_selection(tmp_path):
    path, _ = baseline(tmp_path)
    with pytest.raises(SelectionError, match="--full"):
        validate(path, base="HEAD", full=True, checks=["goal"])


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_interrupted_check_retains_prepared_review(tmp_path, monkeypatch):
    from analint.validator import engine

    path, _ = baseline(tmp_path)
    path.write_text(NO_GUARD)

    def interrupt(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(engine, "run_scenario", interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    assert report["interruption"]["pending_checks"]
    assert report["change_review"]["changed_action_rules"][0]["classification"] == "removed"
    assert report["change_review"]["example_trials"] == {
        "status": "not_run",
        "total": 1,
        "pending": 1,
        "rows": [],
    }
    assert report["change_review"]["property_trials"]["status"] == "skipped"
    assert report["change_review"]["rule_deletions"] == {
        "status": "incomplete",
        "example_stage": "not_run",
        "property_stage": "skipped",
        "property_skip_code": "examples_incomplete",
        "missed": [],
        "unresolved": [],
        "pending_examples": 1,
    }
    (execution,) = report["change_review"]["action_execution"]
    assert execution["action_id"] == "approve"
    assert not execution["accepted_scenarios"] and not execution["refused_scenarios"]
    assert execution["property_evidence"] == "unavailable"
    assert report["verdict"] == "INCONCLUSIVE" and report["passed"] is False


@pytest.mark.parametrize(
    "flags, excluded",
    [(["--no-slice", "--max-states", "1"], False), (["--no-slice"], True), (["--fast"], True)],
)
def test_full_execution_ignores_failed_examples_and_incomplete_graphs(tmp_path, flags, excluded):
    source = (
        NO_GUARD.replace(
            "from analint import Action, Entity, Reachable, Scenario, Set, Spec",
            "from analint import Action, Assert, Entity, Event, Expect, Flow, Reachable, Scenario, Set, Spec",
        )
        .replace(
            "goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])",
            "goal = Reachable(Approval.approved == False, given=[Approval(eligible=True)])",
        )
        .replace(
            "spec = Spec",
            """
bad = Scenario(action=approve, given=[Approval()], then=[Approval.approved == False])
bad_refusal = Scenario(action=approve, given=[Approval()], expected=Expect.FAIL)
bad_flow = Flow(given=[Approval()], steps=[approve, Assert(Approval.approved == False)])
spec = Spec""",
        )
        .replace("scenarios=[example]", "scenarios=[bad, bad_refusal], flows=[bad_flow]")
    )
    if excluded:
        source = source.replace(
            "spec = Spec",
            """
class Signal(Event):
    ready: bool

event_action = Action(pre=[Signal.ready], effect=[Set(Approval.approved, True)])
spec = Spec""",
        ).replace("actions=[approve]", "actions=[approve, event_action]")
    path, _ = baseline(tmp_path)
    path.write_text(source)
    result = validate(
        path,
        base="HEAD",
        full=True,
        fast="--fast" in flags,
        sliced="--fast" in flags,
        max_states=None if excluded else 1,
    )
    report = json.loads(check(path, *flags, "--base", "HEAD", "--full", "-f", "json", code=1))
    assert report["queries"][0]["status"] == "PASS"
    assert "never_fired" not in report["queries"][0]
    assert all(not item["passed"] for item in report["scenarios"] + report["flows"])
    inventory = report["change_review"]["action_execution"]
    assert [row["action_id"] for row in inventory] == (
        ["approve", "event_action"] if excluded else ["approve"]
    )
    assert result.change_review["action_execution"] == inventory
    assert report["change_review"]["example_trials"]["status"] == "skipped"
    assert not report["change_review"]["example_trials"]["rows"]
    for row in inventory:
        assert row["property_evidence"] == "unavailable"
        assert not row["property_firings"] and not row["property_misses"]
        assert not row["accepted_scenarios"] and not row["refused_scenarios"]
        assert not row["accepted_flows"] and not row["refused_flows"]


def test_example_trials_reuse_baseline_and_preserve_declarations(tmp_path, monkeypatch):
    from analint.example_trials import first_failure
    from analint.reporter.json_reporter import result_to_dict
    from analint.validator import engine

    path, _ = baseline(
        tmp_path,
        MODEL.replace("pre=[Approval.eligible]", "pre=[Approval.eligible == Approval.eligible]"),
    )
    path.write_text(MODEL)
    prepared = engine.prepare_model(path)
    spec = prepared.spec
    action = spec.actions[0]
    example = spec.scenarios[0]
    pre, effect, given, then = action.pre, action.effect, example.given, example.then

    baseline_runs = []
    trial_runs = []
    run_scenario = engine.run_scenario

    def original(case, model, **kwargs):
        baseline_runs.append(case)
        return run_scenario(case, model, **kwargs)

    def replay(model, examples, trial=None):
        assert model is spec and trial is not None
        assert trial.action is action and trial.variant is not action
        assert len(examples) == 1 and examples[0] is example
        trial_runs.append(trial.id)
        return first_failure(model, examples, trial)

    monkeypatch.setattr(engine, "prepare_model", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(engine, "run_scenario", original)
    monkeypatch.setattr("analint.example_trials.first_failure", replay)
    report = validate(path, base="HEAD", full=True, fast=False)
    assert len(baseline_runs) == 1 and baseline_runs[0] is example
    assert trial_runs == ["approve.pre.0", "approve.effect.0"]
    assert report.change_review["example_trials"] == {
        "status": "completed",
        "total": 2,
        "pending": 0,
        "rows": [
            {
                "action_id": "approve",
                "component": "pre",
                "index": 0,
                "rule": "Approval.eligible == True",
                "source": {"id": "spec.py:approve", "line": 8},
                "status": "missed",
            },
            {
                "action_id": "approve",
                "component": "effect",
                "index": 0,
                "rule": "Approval.approved = True",
                "source": {"id": "spec.py:approve", "line": 8},
                "status": "detected",
                "first_failure": {"kind": "scenario", "id": "example"},
            },
        ],
    }
    assert action.pre is pre and action.effect is effect
    assert example.given is given and example.then is then and example.action is action
    assert given[0].eligible and not given[0].approved
    assert spec.actions[0] is action
    assert report.scenario_results[0].passed and report.query_results[0].status == "PASS"

    expected = report.change_review["example_trials"]
    assert result_to_dict(report, compact=True)["change_review"]["example_trials"] == expected
    inventory = report.change_review["rule_deletions"]
    assert inventory == {
        "status": "completed",
        "example_stage": "completed",
        "property_stage": "completed",
        "missed": [
            {
                "action_id": "approve",
                "component": "pre",
                "index": 0,
                "rule": "Approval.eligible == True",
                "source": {"id": "spec.py:approve", "line": 8},
                "example_status": "missed",
                "property_status": "passed",
            }
        ],
        "unresolved": [],
        "pending_examples": 0,
    }
    for compact in (False, True):
        assert (
            result_to_dict(report, compact=compact)["change_review"]["rule_deletions"] == inventory
        )
    # Fresh preparations share the same loaded declarations but no replay state.
    monkeypatch.undo()
    for compact in ((), ("--compact",)):
        result = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *compact, code=4))
        assert result["change_review"]["example_trials"] == expected
        assert result["change_review"]["rule_deletions"] == inventory
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "Missed by relevant examples (1)" in terminal
    assert "approve pre[0]: Approval.eligible" in terminal
    assert "Equality covers accepted transitions on complete legal inputs" in terminal
    assert "Actionable deletions (1)" in terminal
    assert "approve pre[0]: Approval.eligible == True (spec.py:approve, line 8)" in terminal
    ordinary = validate(path, fast=False)
    assert ordinary.change_review is None and ordinary.is_successful
    assert ordinary.scenario_results == report.scenario_results
    assert ordinary.query_results[0].status == report.query_results[0].status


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
    path, _ = baseline(tmp_path, source.replace("pre=[Gate.eligible", "pre=[Gate.opened"))
    path.write_text(source)
    result = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    rows = result["change_review"]["example_trials"]["rows"]
    assert [(r["action_id"], r["component"], r["index"], r["status"]) for r in rows] == [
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
    assert all(r["source"] == {"id": "spec.py:family", "line": 6} for r in rows[2:])
    inventory = result["change_review"]["rule_deletions"]
    assert inventory["status"] == "completed" and not inventory["unresolved"]
    assert inventory["property_skip_code"] == "no_obligations"
    assert [
        (r["action_id"], r["component"], r["index"], r["example_status"], r["property_status"])
        for r in inventory["missed"]
    ] == [
        ("duplicate", "pre", 0, "missed", "no_obligations"),
        ("duplicate", "pre", 1, "missed", "no_obligations"),
        ("family(n=2)", "effect", 0, "missed", "no_obligations"),
        ("family(n=3)", "pre", 0, "untested", "no_obligations"),
        ("family(n=3)", "effect", 0, "untested", "no_obligations"),
    ]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "No relevant example (2)" in terminal and "family(n=3) effect[0]" in terminal


def test_flow_trials_replace_every_use_and_keep_enabled_and_other_bindings(tmp_path, monkeypatch):
    from analint import Assert, Refused
    from analint.example_trials import run_flow
    from analint.validator.engine import prepare_model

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
    path, _ = baseline(tmp_path, source.replace("Counter.value < 3", "Counter.value <= 3"))
    path.write_text(source)
    spec = prepare_model(path).spec
    first, second = spec.actions
    demo, mixed, _indirect = spec.flows
    seen = []

    def replay(flow, model):
        assert model is spec
        seen.append(flow.id)
        if flow.id == "demo":
            assert flow.steps[0] is demo.steps[0]
            assert isinstance(flow.steps[0], Assert)
            assert flow.steps[1] is flow.steps[2] and flow.steps[1] is not first
            assert flow.steps[3] is demo.steps[3]
        elif flow.id == "mixed":
            if flow.steps[0] is second:
                assert isinstance(flow.steps[1], Refused)
                assert flow.steps[1].action is not first
            else:
                assert flow.steps[1] is mixed.steps[1]
        else:
            pytest.fail("A flow using only Enabled should not be replayed")
        return run_flow(flow, model)

    monkeypatch.setattr("analint.example_trials.run_flow", replay)
    report = validate(path, base="HEAD", full=True)
    rows = report.change_review["example_trials"]["rows"]
    assert [(r["status"], r.get("first_failure")) for r in rows] == [
        ("detected", {"kind": "flow", "id": "mixed"}),
        ("detected", {"kind": "flow", "id": "demo"}),
        ("missed", None),
        ("detected", {"kind": "flow", "id": "mixed"}),
    ]
    assert seen == ["demo", "mixed", "demo", "mixed", "mixed"]
    assert demo.steps[1] is demo.steps[2] is first
    assert mixed.steps[0] is second and mixed.steps[1].action is first
    assert all(fr.passed for fr in report.flow_results)
    assert demo.given[0].value == 0 and mixed.given[0].value == 2


@pytest.mark.parametrize("invalid", [False, True])
def test_example_trials_skip_invalid_or_failed_baseline(tmp_path, invalid):
    path, _ = baseline(tmp_path)
    if invalid:
        path.write_text(
            MODEL.replace(
                "Set(Approval.approved, True)",
                "Set(Approval.approved, True), Set(Approval.approved, False)",
            )
        )
    else:
        path.write_text(
            MODEL.replace(
                "then=[Approval.approved == True]", "then=[Approval.approved == False]"
            ).replace("pre=[Approval.eligible]", "pre=[Approval.eligible == Approval.eligible]")
        )
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=1))
    trials = report["change_review"]["example_trials"]
    assert trials["status"] == "skipped"
    assert trials["reason"]
    assert trials["pending"] == trials["total"] == (3 if invalid else 2)
    assert not trials["rows"]
    assert report["change_review"]["property_trials"]["status"] == "skipped"
    inventory = report["change_review"]["rule_deletions"]
    assert inventory["status"] == "incomplete" and inventory["example_stage"] == "skipped"
    assert inventory["pending_examples"] == trials["total"]
    assert not inventory["missed"] and not inventory["unresolved"]


def test_example_trials_run_despite_failed_property(tmp_path):
    path, _ = baseline(tmp_path)
    path.write_text(
        MODEL.replace(
            "pre=[Approval.eligible]", "pre=[Approval.eligible, Approval.eligible]"
        ).replace("given=[Approval(eligible=True)])", "given=[Approval(eligible=False)])")
    )
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=1))
    assert report["queries"][0]["status"] == "FAIL"
    assert report["change_review"]["example_trials"]["status"] == "completed"
    assert report["change_review"]["example_trials"]["pending"] == 0
    properties = report["change_review"]["property_trials"]
    assert properties["status"] == "skipped" and "FAIL" in properties["reason"]
    assert properties["total"] == properties["pending"] == 2
    assert not properties["rows"]
    inventory = report["change_review"]["rule_deletions"]
    assert inventory["status"] == "incomplete" and not inventory["missed"]
    assert inventory["property_skip_code"] == "baseline_not_passed"
    assert [r["property_status"] for r in inventory["unresolved"]] == ["skipped", "skipped"]
    assert inventory["pending_examples"] == 0


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_deadline_during_example_trials_retains_completed_rows_and_lock(tmp_path, monkeypatch):
    from analint.example_trials import run_scenario
    from analint.validator.run_budget import current_budget

    path, _ = baseline(
        tmp_path,
        MODEL.replace("pre=[Approval.eligible]", "pre=[Approval.eligible == Approval.eligible]"),
    )
    path.write_text(MODEL)
    calls = []

    def interrupt(case, spec):
        calls.append(case.action)
        budget = current_budget.get()
        assert budget.result.exploration_work is not None
        assert (path.parent / "analint.lock").exists()
        if len(calls) == 2:
            signal.raise_signal(signal.SIGALRM)
        return run_scenario(case, spec)

    monkeypatch.setattr("analint.example_trials.run_scenario", interrupt)
    report = json.loads(
        check(
            path,
            "--base",
            "HEAD",
            "--full",
            "--deadline",
            "10",
            "--fast",
            "--explain-work",
            "-f",
            "json",
            "--compact",
            code=4,
        )
    )
    trials = report["change_review"]["example_trials"]
    assert trials["status"] == "interrupted" and trials["pending"] == 1
    assert len(trials["rows"]) == 1 and trials["rows"][0]["status"] == "missed"
    inventory = report["change_review"]["rule_deletions"]
    assert inventory["status"] == "incomplete" and not inventory["missed"]
    assert inventory["example_stage"] == "interrupted" and inventory["pending_examples"] == 1
    (unresolved,) = inventory["unresolved"]
    assert unresolved["component"] == "pre" and unresolved["property_status"] == "skipped"
    assert report["interruption"]["stage"] == "example_trials"
    assert report["interruption"]["location"] == "action:approve.effect.0"
    assert report["interruption"]["pending_checks"] == []
    assert report["scenarios"][0]["passed"] and report["queries"][0]["status"] == "PASS"
    assert report["change_review"]["action_execution"][0]["accepted_scenarios"] == ["example"]
    lock = (path.parent / "analint.lock").read_bytes()
    monkeypatch.undo()
    complete = json.loads(check(path, "--base", "HEAD", "--full", "--locked", "-f", "json", code=4))
    assert complete["change_review"]["example_trials"]["rows"][:1] == trials["rows"]
    assert complete["change_review"]["example_trials"]["pending"] == 0
    assert (path.parent / "analint.lock").read_bytes() == lock


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_interrupted_examples_without_property_obligations(tmp_path, monkeypatch):
    from analint.example_trials import first_failure

    source = MODEL.replace(
        "goal = Reachable(Approval.approved == True, given=[Approval(eligible=True)])\n", ""
    ).replace(", queries=[goal]", "")
    path, _ = baseline(tmp_path, source.replace("pre=[Approval.eligible]", "pre=[]"))
    path.write_text(source)

    def interrupt(spec, examples, trial):
        if trial.part == "effect":
            signal.raise_signal(signal.SIGALRM)
        return first_failure(spec, examples, trial)

    monkeypatch.setattr("analint.example_trials.first_failure", interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    review = report["change_review"]
    assert review["property_trials"]["baseline"] == {
        "verdict": "PASS",
        "checks_present": True,
        "has_obligations": False,
    }
    inventory = review["rule_deletions"]
    assert inventory["status"] == "incomplete" and inventory["pending_examples"] == 1
    assert not inventory["unresolved"]
    (miss,) = inventory["missed"]
    assert miss["component"] == "pre" and miss["property_status"] == "no_obligations"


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


@pytest.mark.parametrize("compact", [(), ("--compact",)])
@pytest.mark.parametrize("b_only", [False, True])
def test_full_review_checks_each_or_alternative(tmp_path, compact, b_only):
    source = COMPOUND_GUARD_MODEL.replace("b=True", "b=False")
    path, _ = baseline(tmp_path, source)
    alternative = source.replace("pre=[Gate.a]", "pre=[Or(Gate.a, Gate.b)]")
    if b_only:
        alternative = alternative.replace(
            "spec = Spec",
            "b_only = Scenario(action=open_gate, given=[Gate(b=True)])\nspec = Spec",
        ).replace("scenarios=[accepted, refused]", "scenarios=[accepted, refused, b_only]")
    path.write_text(alternative)
    assert json.loads(check(path, "-f", "json"))["verdict"] == "PASS"
    args = ("--base", "HEAD", "--full")
    review = json.loads(check(path, *args, "-f", "json", *compact, code=4))["change_review"]
    trials = review["example_trials"]
    assert trials["status"] == "completed" and trials["total"] == 4 and trials["pending"] == 0
    whole, first, second, effect = trials["rows"]
    assert "path" not in whole and whole["status"] == "detected"
    assert whole["first_failure"] == {"kind": "scenario", "id": "refused"}
    assert (first["path"], first["status"], effect["status"]) == ("exprs.0", "detected", "detected")
    expected = {
        "action_id": "open_gate",
        "component": "pre",
        "index": 0,
        "path": "exprs.1",
        "rule": "Gate.b == True",
        "source": whole["source"],
        "status": "missed",
    }
    inventory = review["rule_deletions"]
    assert not inventory["unresolved"]
    if b_only:
        assert second == {
            **expected,
            "status": "detected",
            "first_failure": {"kind": "scenario", "id": "b_only"},
        }
        assert not inventory["missed"]
        return
    assert second == expected
    (miss,) = inventory["missed"]
    assert (miss["path"], miss["property_status"]) == ("exprs.1", "no_obligations")
    terminal = " ".join(check(path, *args, code=4).split())
    assert "open_gate pre[0].exprs.1: Gate.b == True (spec.py:open_gate, line 7)" in terminal


@pytest.mark.parametrize("interrupted", [False, True])
def test_properties_check_nested_and_survivors(tmp_path, monkeypatch, interrupted):
    from analint.validator import engine

    if interrupted and not hasattr(signal, "setitimer"):
        pytest.skip("POSIX timers")
    source = COMPOUND_GUARD_MODEL.replace(
        "spec = Spec",
        "safe = AlwaysHolds(Implies(Gate.opened, Gate.a), given=[Gate(b=True)])\nspec = Spec",
    ).replace("scenarios=[accepted, refused]", "scenarios=[accepted, refused], queries=[safe]")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[Gate.a]", "pre=[Not(Not(And(Gate.b, Gate.a)))]"))
    validate_spec = engine.validate_spec
    calls = []

    def replay(model, **kwargs):
        calls.append(model)
        if interrupted and len(calls) == 2:
            signal.raise_signal(signal.SIGALRM)
        return validate_spec(model, **kwargs)

    monkeypatch.setattr(engine, "validate_spec", replay)
    args = ("--base", "HEAD", "--full", *(("--deadline", "10") if interrupted else ()))
    report = json.loads(check(path, *args, "-f", "json", "--compact", code=4))
    assert report["queries"][0]["status"] == "PASS"
    review = report["change_review"]
    examples = review["example_trials"]["rows"]
    assert [(r.get("path"), r["status"]) for r in examples] == [
        (None, "detected"),
        ("expr.expr.exprs.0", "missed"),
        ("expr.expr.exprs.1", "missed"),
        (None, "detected"),
    ]
    assert len(calls) == 2
    properties = review["property_trials"]
    assert properties["total"] == 2 and properties["pending"] == int(interrupted)
    first, *rest = properties["rows"]
    assert first == {**examples[1], "status": "passed"}
    inventory = review["rule_deletions"]
    (miss,) = inventory["missed"]
    assert (miss["path"], miss["property_status"]) == ("expr.expr.exprs.0", "passed")
    if interrupted:
        assert not rest and properties["status"] == "interrupted"
        assert inventory["status"] == "incomplete" and inventory["pending_examples"] == 0
        (unresolved,) = inventory["unresolved"]
        assert (unresolved["path"], unresolved["property_status"]) == (
            "expr.expr.exprs.1",
            "pending",
        )
        assert report["interruption"]["stage"] == "property_trials"
        assert report["interruption"]["location"] == "action:open_gate.pre.0.expr.expr.exprs.1"
        calls.clear()
        terminal = " ".join(check(path, *args, code=4).split())
        assert "Actionable deletions (1)" in terminal
        assert "Unresolved deletions (1)" in terminal
        assert "open_gate pre[0].expr.expr.exprs.1: Gate.a == True" in terminal
    else:
        (second,) = rest
        assert properties["status"] == "completed"
        assert second["path"] == examples[2]["path"] and second["status"] == "detected"
        assert second["first_failure"]["location"] == "query:safe"
        assert inventory["status"] == "completed" and not inventory["unresolved"]


def test_nested_deletions_keep_shared_guards_and_other_bindings_intact(tmp_path, monkeypatch):
    from analint.example_trials import first_failure
    from analint.validator import engine

    source = """
from analint import Action, And, Enabled, Entity, If, Implies, Not, Or, Param, Spec
class Gate(Entity):
    a: bool = False
    b: bool = False
a = Gate.a == True
b = Gate.b == True
shared = Not(Implies(Or(a, a), And(b, a, b)))
other = Action(pre=[shared])
probe = Action(pre=[Or(a, b)])
family = Action(params=[Param("n", 1, 2)], pre=[a, If(a, Or(a, b), And(a, b)), Enabled(probe)])
spec = Spec(id="s", name="S", actions=[family, other, probe])
"""
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[a, If", "pre=[And(shared), If"))
    prepared = engine.prepare_model(path)
    spec = prepared.spec
    originals = {a.id: a.pre for a in spec.actions}
    family, other, _ = spec._declared_actions
    shared = other.pre[0]
    assert family.pre[0].exprs[0] is shared
    seen = []

    def replay(model, examples, trial):
        if trial.path:
            seen.append((trial.action.id, trial.path))
            pre = originals[trial.action.id]
            assert trial.variant is not trial.action and trial.variant.pre is not pre
            assert trial.variant.pre[1] is pre[1] and trial.variant.pre[2] is pre[2]
            original = pre[0].exprs[0].expr
            edited = trial.variant.pre[0].exprs[0].expr
            assert edited is not original
            if trial.path == "exprs.0.expr.right.exprs.1":
                assert edited.left is original.left
                assert len(edited.right.exprs) == 2
                assert edited.right.exprs[0] is original.right.exprs[0]
                assert edited.right.exprs[1] is original.right.exprs[2]
        assert all(a.pre is originals[a.id] for a in spec.actions)
        return first_failure(model, examples, trial)

    monkeypatch.setattr(engine, "prepare_model", lambda *args, **kwargs: prepared)
    monkeypatch.setattr("analint.example_trials.first_failure", replay)
    result = validate(path, base="HEAD", full=True, fast=False)
    trials = result.change_review["example_trials"]
    assert trials["status"] == "completed" and trials["total"] == 16
    paths = [
        *(f"exprs.0.expr.left.exprs.{i}" for i in range(2)),
        *(f"exprs.0.expr.right.exprs.{i}" for i in range(3)),
    ]
    assert seen == [(f"family(n={n})", p) for n in (1, 2) for p in paths]
    nested = [r for r in trials["rows"] if "path" in r]
    rules = ["Gate.a == True"] * 2 + ["Gate.b == True", "Gate.a == True", "Gate.b == True"]
    assert [r["rule"] for r in nested] == rules * 2
    assert all(r["source"]["id"] == "spec.py:family" and r["status"] == "untested" for r in nested)
    assert all(a.pre is originals[a.id] for a in spec.actions)
    assert family.pre[0].exprs[0] is shared is other.pre[0]
    assert len(shared.expr.left.exprs) == 2 and len(shared.expr.right.exprs) == 3


def test_group_source_for_current_deletion_trials(tmp_path):
    source = """
from analint import Action, Entity, Spec
class Gate(Entity):
    locked: bool = True
actions = [Action(id="open", pre=[Gate.locked])]
spec = Spec(id="s", name="S", actions=actions)
"""
    path, _ = baseline(tmp_path, source.replace("Gate.locked]", "Gate.locked == False]"))
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    (row,) = result.change_review["example_trials"]["rows"]
    assert row["action_id"] == "open" and row["status"] == "untested"
    assert row["source"] == {"id": "spec.py:actions", "line": 5}
    properties = result.change_review["property_trials"]
    assert properties["status"] == "skipped" and "No property" in properties["reason"]
    assert properties["total"] == properties["pending"] == 1
    assert not properties["rows"]
    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "completed" and not inventory["unresolved"]
    assert inventory["pending_examples"] == 0
    assert inventory["missed"] == [
        {
            **{k: row[k] for k in ("action_id", "component", "index", "rule", "source")},
            "example_status": "untested",
            "property_status": "no_obligations",
        }
    ]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "open pre[0]: Gate.locked == True (spec.py:actions, line 5)" in terminal
    assert "no relevant examples, no property obligations" in terminal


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


@pytest.mark.parametrize("compact", [(), ("--compact",)])
def test_property_trials_check_only_example_survivors(tmp_path, compact):
    from analint.reporter.rule_deletions import report_rule_deletions

    path, _ = baseline(
        tmp_path, PROPERTY_MODEL.replace("Gate.opened == False", "Gate.done == False")
    )
    path.write_text(PROPERTY_MODEL)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *compact, code=4))
    review = report["change_review"]
    assert report["scenarios"][0]["passed"]
    assert report["invariants"][0]["status"] == report["queries"][0]["status"] == "PASS"
    assert review["open_reasons"]
    examples = review["example_trials"]["rows"]
    assert [r["status"] for r in examples] == ["missed", "missed", "detected", "missed"]
    trials = review["property_trials"]
    assert trials["status"] == "completed" and trials["total"] == 3 and trials["pending"] == 0
    assert [(r["component"], r["index"], r["status"]) for r in trials["rows"]] == [
        ("pre", 0, "detected"),
        ("pre", 1, "passed"),
        ("effect", 1, "detected"),
    ]
    for row, example in zip(trials["rows"], [examples[0], examples[1], examples[3]], strict=True):
        assert {k: row[k] for k in ("action_id", "component", "index", "rule", "source")} == {
            k: example[k] for k in ("action_id", "component", "index", "rule", "source")
        }
    guard, _, effect = trials["rows"]
    assert guard["first_failure"]["location"] == "invariant:safe"
    assert guard["first_failure"]["code"] == "invariant.violated"
    assert effect["first_failure"]["location"] == "query:goal"
    assert effect["first_failure"]["code"] == "query.not_reachable"
    inventory = review["rule_deletions"]
    assert inventory["status"] == "completed" and not inventory["unresolved"]
    (miss,) = inventory["missed"]
    assert (miss["component"], miss["index"], miss["rule"]) == ("pre", 1, "Gate.opened == False")
    assert miss["example_status"] == "missed" and miss["property_status"] == "passed"
    # The join is by occurrence identity, even when the recorded order differs.
    trials["rows"].reverse()
    report_rule_deletions(review)
    assert review["rule_deletions"] == inventory
    # Missing evidence must stay open even when the stage claims completion.
    trials["rows"].remove(next(r for r in trials["rows"] if r["status"] == "passed"))
    report_rule_deletions(review)
    assert review["rule_deletions"]["status"] == "incomplete"
    assert not review["rule_deletions"]["missed"]
    assert review["rule_deletions"]["unresolved"] == [{**miss, "property_status": "missing"}]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert (
        "Property trials: completed (2 detected, 1 passed, 0 inconclusive, 0 invalid, 0 pending)"
        in terminal
    )
    actionable = terminal.split("Rule deletion inventory:", 1)[1]
    assert "Actionable deletions (1)" in actionable
    assert "approve pre[1]: Gate.opened == False (spec.py:approve, line 7)" in actionable
    assert "approve pre[0]" not in actionable and "approve effect[1]" not in actionable


def test_rule_deletions_join_equal_rules_by_binding_and_index(tmp_path, monkeypatch):
    from analint.validator import engine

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
    path, _ = baseline(tmp_path, source.replace("pre=[Gate.eligible", "pre=[Gate.opened == 2"))
    path.write_text(source)
    original = engine._run_checks
    runs = []

    def checked(prepared, result, *args, **kwargs):
        runs.append(result.change_review is not None)
        return original(prepared, result, *args, **kwargs)

    monkeypatch.setattr(engine, "_run_checks", checked)
    result = validate(path, base="HEAD", full=True, fast=False)
    review = result.change_review
    inventory = review["rule_deletions"]
    assert runs == [True] + [False] * 7
    assert inventory["status"] == "completed" and not inventory["unresolved"]
    assert [(r["action_id"], r["component"], r["index"]) for r in inventory["missed"]] == [
        ("duplicate", "pre", 0),
        ("duplicate", "pre", 1),
        ("duplicate", "effect", 0),
        ("family(n=1)", "effect", 0),
        ("family(n=2)", "pre", 0),
        ("family(n=2)", "effect", 0),
    ]
    (detected,) = [r for r in review["property_trials"]["rows"] if r["status"] == "detected"]
    assert detected["action_id"] == "family(n=1)"
    assert detected["rule"] == inventory["missed"][0]["rule"] == inventory["missed"][4]["rule"]


def test_property_trials_respect_budget_and_skip_inconclusive_baseline(tmp_path):
    source = """
from analint import Action, Add, Entity, Invariant, Spec
class Counter(Entity):
    value: int = 0
advance = Action(pre=[Counter.value < 1], effect=[Add(Counter.value, 1)])
nonnegative = Invariant(Counter.value >= 0)
spec = Spec(id="s", name="S", actions=[advance], invariants=[nonnegative])
"""
    path, _ = baseline(tmp_path, source.replace("Counter.value < 1", "Counter.value < 2"))
    path.write_text(source)
    report = validate(path, base="HEAD", full=True, sliced=False, max_states=3)
    assert report.invariant_results[0].status == "PASS"
    trials = report.change_review["property_trials"]
    assert trials["status"] == "completed" and trials["pending"] == 0
    assert [r["status"] for r in trials["rows"]] == ["inconclusive", "passed"]
    assert trials["rows"][0]["reason"] and "first_failure" not in trials["rows"][0]
    inventory = report.change_review["rule_deletions"]
    assert inventory["status"] == "incomplete" and inventory["pending_examples"] == 0
    (miss,) = inventory["missed"]
    assert miss["component"] == "effect" and miss["example_status"] == "untested"
    (unresolved,) = inventory["unresolved"]
    assert unresolved["component"] == "pre" and unresolved["property_status"] == "inconclusive"
    assert unresolved["property_reason"] == trials["rows"][0]["reason"]
    report = validate(path, base="HEAD", full=True, sliced=False, max_states=1)
    trials = report.change_review["property_trials"]
    assert trials["status"] == "skipped" and "INCONCLUSIVE" in trials["reason"]
    assert trials["total"] == trials["pending"] == 2 and not trials["rows"]
    inventory = report.change_review["rule_deletions"]
    assert not inventory["missed"] and inventory["status"] == "incomplete"
    assert inventory["property_skip_code"] == "baseline_not_passed"
    assert [r["property_status"] for r in inventory["unresolved"]] == ["skipped", "skipped"]


def test_property_trials_include_action_ensures(tmp_path):
    source = """
from analint import Action, Entity, Set, Spec
class Gate(Entity):
    opened: bool = False
open_gate = Action(effect=[Set(Gate.opened, True)], ensures=[Gate.opened])
spec = Spec(id="s", name="S", actions=[open_gate])
"""
    path, _ = baseline(
        tmp_path, source.replace("Set(Gate.opened, True)", "Set(Gate.opened, False)")
    )
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    (row,) = result.change_review["property_trials"]["rows"]
    assert row["status"] == "detected"
    assert row["first_failure"]["code"] == "transition.ensure_violated"
    assert row["first_failure"]["location"] == "action:open_gate"
    assert not result.exploration_findings
    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "completed"
    assert not inventory["missed"] and not inventory["unresolved"]


def test_property_trials_do_not_credit_vacuous_queries(tmp_path):
    source = """
from analint import Action, Entity, NoDeadEnd, Set, Spec
class Gate(Entity):
    opened: bool = False
open_gate = Action(effect=[Set(Gate.opened, True)])
recovery = NoDeadEnd(Gate.opened, where=Gate.opened)
spec = Spec(id="s", name="S", actions=[open_gate], queries=[recovery])
"""
    path, _ = baseline(
        tmp_path, source.replace("Set(Gate.opened, True)", "Set(Gate.opened, False)")
    )
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    assert result.query_results[0].status == "PASS"
    (row,) = result.change_review["property_trials"]["rows"]
    assert row["status"] == "invalid" and "query.vacuous" in row["reason"]
    assert "first_failure" not in row
    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "incomplete" and not inventory["missed"]
    (unresolved,) = inventory["unresolved"]
    assert (
        unresolved["property_status"] == "invalid"
        and unresolved["property_reason"] == row["reason"]
    )
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "Unresolved deletions (1)" in terminal and "properties invalid" in terminal
    assert not result.change_review["deletion_comparison"]["rows"]


def test_property_trials_preserve_concrete_bindings_and_enabled(tmp_path, monkeypatch):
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
    path, _ = baseline(tmp_path, source.replace("pre=[Gate.eligible]", "pre=[Gate.opened]"))
    path.write_text(source)
    prepared = engine.prepare_model(path)
    spec = prepared.spec
    first, second = spec.actions
    declarations = spec._declared_actions
    pre, effect = first.pre, first.effect
    validate_spec = engine.validate_spec
    seen = []

    def trial(model, **kwargs):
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

    monkeypatch.setattr(engine, "prepare_model", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(engine, "validate_spec", trial)
    result = validate(path, base="HEAD", full=True, max_states=5, fast=False)
    assert len(seen) == 4
    assert all(r["status"] == "passed" for r in result.change_review["property_trials"]["rows"])
    from analint.reporter.json_reporter import result_to_dict

    inventory = result.change_review["rule_deletions"]
    assert inventory["status"] == "completed"
    assert [(r["action_id"], r["component"], r["index"]) for r in inventory["missed"]] == [
        ("family(n=1)", "pre", 0),
        ("family(n=1)", "effect", 0),
        ("family(n=2)", "pre", 0),
        ("family(n=2)", "effect", 0),
    ]
    for compact in (False, True):
        assert (
            result_to_dict(result, compact=compact)["change_review"]["rule_deletions"] == inventory
        )
    assert len(seen) == 4
    assert spec._declared_actions is declarations
    assert spec.actions[0] is first and spec.actions[1] is second
    assert first.pre is pre and first.effect is effect
    assert result.query_results[0].status == "PASS"


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
@pytest.mark.parametrize("stop_at", [2, 3])
def test_deadline_during_later_property_trial_preserves_baseline(tmp_path, monkeypatch, stop_at):
    from analint import source_refs
    from analint.reporter.json_reporter import result_to_dict
    from analint.validator import engine, run_budget
    from analint.validator.run_budget import current_budget

    path, _ = baseline(
        tmp_path, PROPERTY_MODEL.replace("Gate.opened == False", "Gate.done == False")
    )
    path.write_text(PROPERTY_MODEL)
    lock = path.with_name("analint.lock")
    check(path, "--fast", "-f", "json")
    original_lock = lock.read_bytes()
    started = clock = run_budget.monotonic()
    monkeypatch.setattr(run_budget, "monotonic", lambda: clock)
    prepare = engine.prepare_model
    compare = source_refs.review_changes
    run_checks = engine._run_checks
    outer = None
    calls = 0
    before_trial = None

    def load(*args, **kwargs):
        nonlocal clock
        clock += 1
        return prepare(*args, **kwargs)

    def review(*args, **kwargs):
        nonlocal clock
        assert current_budget.get().end == started + 5
        clock += 1
        return compare(*args, **kwargs)

    def interrupt(prepared, result, *args, **kwargs):
        nonlocal outer, calls, before_trial, clock
        timer = current_budget.get()
        assert timer.until == started + 5
        if result.change_review is not None:
            outer = timer
            clock += 1
            return run_checks(prepared, result, *args, **kwargs)
        calls += 1
        assert timer is not outer and timer.until == outer.until
        assert outer.result.change_review is not None
        assert outer.result.exploration_work is not None
        assert outer.result.query_results[0].status == "PASS"
        assert lock.read_bytes() == original_lock
        assert prepared.spec.scenarios == []
        fast_run = args[-2]
        assert fast_run is not None and fast_run.lock is None and not fast_run.routes
        if calls == 1:
            before_trial = json.loads(json.dumps(result_to_dict(outer.result, compact=True)))
        checked = run_checks(prepared, result, *args, **kwargs)
        assert timer.result is checked and outer.result is not checked
        if calls == stop_at:
            clock = started + 5
        else:
            clock += 0.25
        return checked

    monkeypatch.setattr(engine, "prepare_model", load)
    monkeypatch.setattr(source_refs, "review_changes", review)
    monkeypatch.setattr(engine, "_run_checks", interrupt)
    report = json.loads(
        check(
            path,
            "--base",
            "HEAD",
            "--full",
            "--locked",
            "--explain-work",
            "-f",
            "json",
            "--compact",
            code=4,
        )
    )
    trials = report["change_review"]["property_trials"]
    assert trials["status"] == "interrupted" and trials["pending"] == 4 - stop_at
    assert len(trials["rows"]) == stop_at - 1 and trials["rows"][0]["status"] == "detected"
    inventory = report["change_review"]["rule_deletions"]
    assert inventory["status"] == "incomplete" and inventory["pending_examples"] == 0
    assert inventory["property_stage"] == "interrupted"
    assert [(r["component"], r["index"]) for r in inventory["missed"]] == (
        [] if stop_at == 2 else [("pre", 1)]
    )
    assert [
        (r["component"], r["index"], r["property_status"]) for r in inventory["unresolved"]
    ] == (
        [("pre", 1, "pending"), ("effect", 1, "pending")]
        if stop_at == 2
        else [("effect", 1, "pending")]
    )
    assert report["interruption"]["stage"] == "property_trials"
    assert report["interruption"]["elapsed_seconds"] == pytest.approx(5)
    assert report["interruption"]["location"] == (
        "action:approve.pre.1" if stop_at == 2 else "action:approve.effect.1"
    )
    assert report["interruption"]["pending_checks"] == []
    assert report["invariants"][0]["status"] == report["queries"][0]["status"] == "PASS"
    assert report["scenarios"][0]["passed"]
    assert report["change_review"]["action_execution"][0]["accepted_scenarios"] == ["example"]
    assert (
        report["change_review"]["action_execution"]
        == before_trial["change_review"]["action_execution"]
    )
    assert {k: v for k, v in report.items() if k not in ("change_review", "interruption")} == {
        k: v for k, v in before_trial.items() if k != "change_review"
    }
    assert lock.read_bytes() == original_lock and current_budget.get() is None


FEE_MODEL = """
from analint import Action, Assert, Entity, Flow, If, Reachable, Scenario, Set, Spec

class Account(Entity):
    vip: bool = False
    fee: int = 0

charge = Action(effect=[Set(Account.fee, If(Account.vip, 1, 5))])
vip = Scenario(action=charge, given=[Account(vip=True)], then=[Account.fee == 1])
spec = Spec(id="fees", name="Fees", actions=[charge], scenarios=[vip])
"""


@pytest.mark.parametrize("detected_by", [None, "flow", "property"])
def test_conditional_fee_branch_review(tmp_path, detected_by):
    path, _ = baseline(tmp_path, FEE_MODEL.replace("If(Account.vip, 1, 5)", "1"))
    source = FEE_MODEL
    if detected_by == "flow":
        source = source.replace(
            "spec = Spec",
            "regular = Flow(given=[Account()], steps=[charge, Assert(Account.fee == 5)])"
            "\nspec = Spec",
        ).replace("scenarios=[vip])", "scenarios=[vip], flows=[regular])")
    elif detected_by == "property":
        source = source.replace(
            "spec = Spec", "regular = Reachable(Account.fee == 5)\nspec = Spec"
        ).replace("scenarios=[vip])", "scenarios=[vip], queries=[regular])")
    path.write_text(source)
    args = ("--base", "HEAD", "--full")
    for compact in ((), ("--compact",)):
        report = json.loads(check(path, *args, "-f", "json", *compact, code=4))
        review = report["change_review"]
        examples = review["example_trials"]
        assert examples["total"] == 3 and examples["pending"] == 0
        whole, then, otherwise = examples["rows"]
        assert [(r["index"], r.get("path"), r["status"]) for r in (whole, then)] == [
            (0, None, "detected"),
            (0, "value.then_value", "detected"),
        ]
        assert all(r["first_failure"] == {"kind": "scenario", "id": "vip"} for r in (whole, then))
        assert otherwise["path"] == "value.else_value" and otherwise["index"] == 0
        assert otherwise["rule"] == "Replace 5 with 1"
        assert otherwise["source"] == whole["source"]
        inventory = review["rule_deletions"]
        assert inventory["status"] == "completed" and not inventory["unresolved"]
        properties = review["property_trials"]
        if detected_by == "flow":
            assert otherwise["status"] == "detected"
            assert otherwise["first_failure"] == {"kind": "flow", "id": "regular"}
            assert properties["total"] == 0 and not inventory["missed"]
        else:
            assert otherwise["status"] == "missed"
            if detected_by == "property":
                (trial,) = properties["rows"]
                assert trial["path"] == otherwise["path"] and trial["status"] == "detected"
                assert trial["first_failure"]["location"] == "query:regular"
                assert trial["first_failure"]["code"] == "query.not_reachable"
                assert not inventory["missed"]
            else:
                (miss,) = inventory["missed"]
                assert miss["path"] == otherwise["path"]
                assert miss["example_status"] == "missed"
                assert miss["property_status"] == "no_obligations"

    if detected_by is None:
        terminal = " ".join(check(path, *args, code=4).split())
        actionable = terminal.split("Rule deletion inventory:", 1)[1]
        assert "Actionable deletions (1)" in actionable
        assert "charge effect[0].value.else_value: Replace 5 with 1" in actionable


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
    path, _ = baseline(tmp_path, source.replace("Account.credit, 5)", "Account.credit, 6)"))
    path.write_text(source)
    prepared = prepare_model(path)
    (action,) = prepared.spec.actions
    effects = action.effect
    set_fee, add_credit, _, create = effects
    nested = set_fee.value
    shared = nested.then_value
    fields = create.fields
    result = validate(path, base="HEAD", full=True)
    rows = result.change_review["example_trials"]["rows"]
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
    assert all(r["status"] == "untested" for r in rows)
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
    path, _ = baseline(tmp_path, source.replace("If(Account.vip, n, 1 // Account.fee)", "n"))
    path.write_text(source)
    prepared = prepare_model(path)
    first, second = prepared.spec.actions
    declaration = prepared.spec._declared_actions[0]
    declared_value = declaration.effect[0].value
    result = validate(path, base="HEAD", full=True)
    assert all(r.passed for r in result.scenario_results)
    rows = result.change_review["example_trials"]["rows"]
    assert [(r["action_id"], r.get("path"), r["status"]) for r in rows] == [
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


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_interrupted_conditional_example_trial_retains_branch_path(tmp_path, monkeypatch):
    from analint import example_trials

    path, _ = baseline(tmp_path, FEE_MODEL.replace("If(Account.vip, 1, 5)", "1"))
    path.write_text(FEE_MODEL)
    first_failure = example_trials.first_failure

    def interrupt(spec, examples, trial):
        if trial.path == "value.else_value":
            signal.raise_signal(signal.SIGALRM)
        return first_failure(spec, examples, trial)

    monkeypatch.setattr(example_trials, "first_failure", interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    assert report["interruption"]["stage"] == "example_trials"
    assert report["interruption"]["location"] == "action:charge.effect.0.value.else_value"
    review = report["change_review"]
    examples = review["example_trials"]
    assert (examples["status"], examples["total"], examples["pending"]) == ("interrupted", 3, 1)
    assert [(r.get("path"), r["status"]) for r in examples["rows"]] == [
        (None, "detected"),
        ("value.then_value", "detected"),
    ]
    assert examples["rows"][1]["first_failure"] == {"kind": "scenario", "id": "vip"}
    assert review["rule_deletions"]["pending_examples"] == 1
    assert report["scenarios"][0]["passed"]


AGE_MODEL = """
from analint import Action, And, Entity, Expect, Flow, Not, Reachable, Scenario, Set, Spec

class Person(Entity):
    age: int = 20
    score: int = 10
    allowed: bool = True
    banned: bool = False
    approved: bool = False

approve = Action(pre=[Person.age >= 18], effect=[Set(Person.approved, True)])
adult = Scenario(action=approve, given=[Person(age=20)])
child = Scenario(action=approve, given=[Person(age=15)], expected=Expect.FAIL)
spec = Spec(id="age", name="Age", actions=[approve], scenarios=[adult, child])
"""

NAMED_AGE_MODEL = AGE_MODEL.replace(
    "approve = Action(pre=[Person.age >= 18]",
    "eligible = Person.age >= 18\napprove = Action(pre=[eligible]",
)


COVERED_AGE_MODEL = AGE_MODEL.replace(
    "given=[Person(age=20)])", "given=[Person(age=20)], then=[Person.approved])"
)
COVERED_BOOLEAN_MODEL = (
    MODEL.replace("Entity, Reachable", "Entity, Expect, Reachable")
    .replace(
        "spec = Spec",
        "refused = Scenario(action=approve, given=[Approval()], expected=Expect.FAIL)\nspec = Spec",
    )
    .replace("scenarios=[example]", "scenarios=[example, refused]")
)


@pytest.mark.parametrize("with_solver", [False, True])
@pytest.mark.parametrize(
    ("source", "old", "new", "accepted", "refused"),
    [
        (
            COVERED_BOOLEAN_MODEL,
            "Approval.eligible",
            "Approval.eligible == True",
            "example",
            "refused",
        ),
        (COVERED_AGE_MODEL, "Person.age >= 18", "18 <= Person.age", "adult", "child"),
    ],
)
def test_covered_identical_guard_rewrite(
    tmp_path, monkeypatch, with_solver, source, old, new, accepted, refused
):
    from analint import restoration_comparison

    if with_solver:
        pytest.importorskip("z3")
    else:
        monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: None)
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace(f"pre=[{old}]", f"pre=[{new}]"))

    result = validate(path, base="HEAD", full=True, fast=False)
    assert result.verdict == "PASS"
    review = result.change_review
    assert not review["open_reasons"]
    assert review["changed"] == ["spec.py:approve"]
    assert review["source_edits"] == ["spec.py"]
    assert review["changed_action_rules"] == impact("HEAD", path)["changed_action_rules"]
    resolution = review["resolved_guard_rewrite"]
    (restored,) = review["guard_restorations"]["rows"]
    assert resolution == {
        "action_id": "approve",
        "component": "pre",
        "index": 0,
        "source": restored["source"],
        "restoration_row_index": 0,
        "reason": "The isolated replacement produces the identical runtime predicate.",
    }
    assert restored["status"] == "missed"
    (decision,) = review["restoration_comparison"]["rows"]
    if with_solver:
        assert decision["status"] == "same_transition" and decision["never_accepted"] is False
    else:
        assert decision["status"] == "unknown" and "unavailable" in decision["reason"]
    assert review["rule_deletions"]["status"] == "completed"
    assert not review["rule_deletions"]["missed"]
    guard, effect = review["example_trials"]["rows"]
    assert guard["component"] == "pre" and guard["first_failure"]["id"] == refused
    assert effect["component"] == "effect" and effect["first_failure"]["id"] == accepted
    (execution,) = review["action_execution"]
    assert execution["accepted_scenarios"] == [accepted]
    assert execution["refused_scenarios"] == [refused]
    for args in ((), ("--compact",)):
        report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *args))
        assert report["verdict"] == "PASS" and report["passed"]
        assert report["change_review"] == review
    terminal = " ".join(check(path, "--base", "HEAD", "--full").split())
    assert "Equivalent guard rewrite for approve pre[0]" in terminal
    assert f"{old} → {new}" in terminal
    assert "No source changes detected" not in terminal


def test_identical_guard_rewrite_uses_exact_firing_and_preserves_strict(tmp_path, monkeypatch):
    from analint import restoration_comparison

    monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: None)
    # Leave the successful example unregistered. Reachability verifies the effect.
    source = COVERED_BOOLEAN_MODEL.replace("scenarios=[example, refused]", "scenarios=[refused]")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[Approval.eligible]", "pre=[Approval.eligible == True]"))
    args = ("--base", "HEAD", "--full", "-f", "json")
    report = json.loads(check(path, *args))
    review = report["change_review"]
    (execution,) = review["action_execution"]
    assert not execution["accepted_scenarios"]
    assert execution["property_firings"] == [
        {"kind": "query", "id": "goal", "root_group": "query:goal"}
    ]
    (effect,) = review["property_trials"]["rows"]
    assert effect["component"] == "effect" and effect["status"] == "detected"
    assert review["resolved_guard_rewrite"] and report["verdict"] == "PASS"
    strict = json.loads(check(path, *args, "--strict", code=1))
    assert strict["verdict"] == "FAIL" and strict["change_review"] == review


@pytest.mark.parametrize(
    "gap",
    [
        "threshold",
        "literal_type",
        "refusal",
        "effect",
        "impossible",
        "import",
        "conditional_import",
        "check",
        "named",
        "opaque",
    ],
)
def test_equivalent_guard_rewrite_review_stays_open(tmp_path, monkeypatch, gap):
    from analint import deletion_comparison, restoration_comparison

    monkeypatch.setattr(deletion_comparison, "_load_solver", lambda: None)
    monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: None)
    source = COVERED_AGE_MODEL
    files = None
    if gap == "refusal":
        source = source.replace("scenarios=[adult, child]", "scenarios=[adult]").replace(
            "child = Scenario(action=approve, given=[Person(age=15)], expected=Expect.FAIL)", ""
        )
    elif gap == "effect":
        source = AGE_MODEL
    elif gap == "literal_type":
        source = COVERED_BOOLEAN_MODEL
    elif gap == "impossible":
        source = (
            source.replace(
                "Person.age >= 18], effect=[Set(Person.approved, True)]",
                "Person.age >= 18, Person.age < 0]",
            )
            .replace(
                "given=[Person(age=20)], then=[Person.approved]",
                "given=[Person(age=-1)], expected=Expect.FAIL",
            )
            .replace("Person(age=15)", "Person(age=20)")
        )
    elif gap == "named":
        source = source.replace(
            "approve = Action(pre=[Person.age >= 18]",
            "eligible = Person.age >= 18\napprove = Action(pre=[eligible]",
        )
    elif gap == "opaque":
        source = source.replace("spec = Spec", "actions = [approve]\nspec = Spec").replace(
            "actions=[approve]", "actions=actions"
        )
    elif gap == "conditional_import":
        source = "if True:\n    from . import settings\n" + source
        files = {"__init__.py": "", "settings.py": "limit = 1\n"}
    path, _ = baseline(tmp_path, source, package_files=files)
    current = source.replace(
        "Person.age >= 18", "Person.age >= 16" if gap == "threshold" else "18 <= Person.age"
    )
    if gap == "import":
        current += "\nfrom math import ceil\n"
    elif gap == "check":
        current = current.replace("Person(age=15)", "Person(age=16)")
    elif gap == "literal_type":
        current = current.replace("pre=[Approval.eligible]", "pre=[Approval.eligible == 1]")
    path.write_text(current)

    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert "resolved_guard_rewrite" not in review
    assert review["property_trials"]["baseline"]["verdict"] == "PASS"
    assert review["open_reasons"]["source_edits"]
    (restored,) = review["guard_restorations"]["rows"]
    assert restored["status"] == "missed"
    if gap in ("refusal", "effect"):
        (miss,) = review["deletion_comparison"]["rows"]
        assert miss["actionable"] and miss["component"] == ("pre" if gap == "refusal" else "effect")
    if gap == "impossible":
        (execution,) = review["action_execution"]
        assert not execution["accepted_scenarios"] and not execution["property_firings"]
        assert execution["refused_scenarios"] == ["adult", "child"]
        assert not review["rule_deletions"]["missed"]
    if gap == "import":
        assert review["open_reasons"].keys() == {"changed", "source_edits", "changed_action_rules"}
        assert len(review["changed_action_rules"]) == 1
    if gap == "check":
        assert review["open_reasons"]["changed_checks"]


EXTRACTION_MODEL = """
from analint import Action, Add, And, Entity, Reachable, Scenario, Set, Spec, Subtract

class Item(Entity):
    ready: bool = True
    stock: int = 10
    other: int = 10

consume = Action(pre=[Item.ready, Item.stock > 0], effect=[Subtract(Item.stock, 1)])
example = Scenario(action=consume, given=[Item()], then=[Item.stock >= 0])
spec = Spec(id="items", name="Items", actions=[consume], scenarios=[example])
"""


def extract_name(source, expression, value=None):
    prefix, action = source.split("consume = Action", 1)
    return (
        prefix
        + f"extracted = {value or expression}\nconsume = Action"
        + action.replace(expression, "extracted", 1)
    )


@pytest.mark.parametrize("with_solver", [False, True])
@pytest.mark.parametrize(
    ("constructor", "expression", "component", "index"),
    [
        ("Subtract", "Item.ready", "pre", 0),
        ("Subtract", "Item.stock > 0", "pre", 1),
        ("Subtract", "1", "effect", 0),
        ("Set", "1", "effect", 0),
        ("Add", "1", "effect", 0),
    ],
)
def test_exact_name_extraction(
    tmp_path, monkeypatch, with_solver, constructor, expression, component, index
):
    from analint import deletion_comparison, restoration_comparison

    if with_solver:
        pytest.importorskip("z3")
    else:
        for module in (deletion_comparison, restoration_comparison):
            monkeypatch.setattr(module, "_load_solver", lambda: None)
    source = EXTRACTION_MODEL.replace("Subtract(Item.stock, 1)", f"{constructor}(Item.stock, 1)")
    path, _ = baseline(tmp_path, source)
    path.write_text(extract_name(source, expression))
    args = ("--base", "HEAD", "--full")
    result = validate(path, base="HEAD", full=True, fast=False)
    assert result.verdict == "PASS"
    review = result.change_review
    assert review["rule_deletions"]["missed"]  # Existing gaps do not invalidate identity.
    assert not review["open_reasons"]
    resolution = review["resolved_name_extraction"]
    assert (resolution["action_id"], resolution["component"], resolution["index"]) == (
        "consume",
        component,
        index,
    )
    assert resolution["definition"]["expression"] == f"extracted = {expression}"
    assert "extracted" in resolution["after"]["expression"]
    assert expression in resolution["before"]["expression"]
    assert review["changed_action_rules"] == impact("HEAD", path)["changed_action_rules"]
    for options in ((), ("--compact",)):
        report = json.loads(check(path, *args, "-f", "json", *options))
        assert (
            report["verdict"] == "PASS"
            and report["change_review"]["resolved_name_extraction"] == resolution
        )
    terminal = " ".join(check(path, *args).split())
    assert f"Exact name extraction for consume {component}[{index}]" in terminal
    assert "No source changes detected" not in terminal


def test_exact_name_extraction_keyword_operand(tmp_path):
    source = EXTRACTION_MODEL.replace("Subtract(Item.stock, 1)", "Add(field=Item.stock, amount=-1)")
    path, _ = baseline(tmp_path, source)
    path.write_text(extract_name(source, "-1").replace("extracted", "amount"))
    review = validate(path, base="HEAD", full=True).change_review
    assert (
        review["resolved_name_extraction"]["after"]["expression"]
        == "Add(field=Item.stock, amount=amount)"
    )
    assert not review["open_reasons"]


@pytest.mark.parametrize("expression", ["1", "Item.stock > 0"])
@pytest.mark.parametrize(
    ("helper", "condition", "suffix", "files"),
    [
        ("", "'extr' + 'acted' in globals()", "", None),
        ("def seen():\n    return 'extr' + 'acted' in globals()\n", "seen()", "", None),
        ("namespace = globals\n", "'extr' + 'acted' in namespace()", "", None),
        (
            "def seen():\n    return 'extr' + 'acted' in '{0.__globals__}'.format(seen)\n",
            "seen()",
            "",
            None,
        ),
        ("", "'extr' + 'acted' in globals()", "\ndef globals():\n    return {}\n", None),
        (
            "from .checks import seen\n",
            "seen()",
            "",
            {
                "__init__.py": "",
                "checks.py": "import sys\ndef seen():\n"
                "    return 'extr' + 'acted' in vars(sys.modules[__package__ + '.spec'])\n",
            },
        ),
    ],
    ids=["direct", "helper", "alias", "format", "late-shadow", "imported-helper"],
)
def test_name_extraction_indirect_namespace_read(
    tmp_path, expression, helper, condition, suffix, files
):
    source = EXTRACTION_MODEL.replace("example = Scenario", helper + "example = Scenario").replace(
        "then=[Item.stock >= 0]", f"then=[Item.stock >= 0] if {condition} else [Item.stock == 9]"
    )
    source += suffix
    path, _ = baseline(tmp_path, source, package_files=files)
    current = extract_name(source, expression)
    # Both original models pass, but removing the deduction exposes a lost check.
    for model, code in ((source, 1), (current, 0)):
        mutant = model.replace("effect=[Subtract(Item.stock, 1)]", "effect=[]").replace(
            "effect=[Subtract(Item.stock, extracted)]", "effect=[]"
        )
        assert mutant != model
        for text, expected in ((model, 0), (mutant, code)):
            path.write_text(text)
            run = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from analint.cli import app; app()",
                    "check",
                    str(path),
                    "-f",
                    "json",
                ],
                capture_output=True,
                text=True,
            )
            assert run.returncode == expected, (run.stdout, run.stderr)
            ordinary = json.loads(run.stdout)
            assert ordinary["verdict"] == ("FAIL" if expected else "PASS")
            assert ordinary["scenarios"][0]["passed"] is (expected == 0)
    path.write_text(current)
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=4))
    review = report["change_review"]
    assert report["verdict"] == "INCONCLUSIVE"
    assert review["property_trials"]["baseline"]["verdict"] == "PASS"
    assert review["open_reasons"]["source_edits"]
    assert not any(key.startswith("resolved_") for key in review)


DESCRIPTION_MODEL = EXTRACTION_MODEL.replace(
    "consume = Action(", 'consume = Action(description="old", '
)


@pytest.mark.parametrize(
    "case",
    [
        "literal",
        "dependent",
        "alias",
        "reflection",
        "helper",
        "scenario_read",
        "rule",
        "check",
        "nonliteral",
        "opaque",
    ],
)
def test_literal_description_edit(tmp_path, case):
    source = DESCRIPTION_MODEL
    reads = {
        "dependent": "consume.description",
        "alias": "alias.description",
        "reflection": 'getattr(consume, "description")',
        "helper": "read_description()",
    }
    if case == "alias":
        source = source.replace("example = Scenario", "alias = consume\nexample = Scenario")
    elif case == "helper":
        source = source.replace(
            "example = Scenario",
            "def read_description():\n    return consume.description\nexample = Scenario",
        )
    elif case == "opaque":
        source = source.replace("spec = Spec", "actions = [consume]\nspec = Spec").replace(
            "actions=[consume]", "actions=actions"
        )
    if case in reads:
        source = source.replace(
            "then=[Item.stock >= 0]",
            f'then=[Item.stock >= (0 if {reads[case]} == "old" else 1)]',
        )
    if case == "scenario_read":
        source = source.replace(
            "spec = Spec",
            'goal = Reachable(Item.stock >= (0 if example.action.description == "old" else 1))\n'
            "spec = Spec",
        ).replace("scenarios=[example]", "scenarios=[example], queries=[goal]")
    path, _ = baseline(tmp_path, source)
    current = source.replace('description="old"', 'description="new"')
    if case == "rule":
        current = current.replace("Item.stock > 0", "Item.stock > 1")
    elif case == "check":
        current = current.replace("then=[Item.stock >= 0]", "then=[Item.stock >= 1]")
    elif case == "nonliteral":
        current = current.replace('description="new"', 'description="n" + "ew"')
    path.write_text(current)
    check(path)  # Current behaviour and checks still pass in every case.
    args = ("--base", "HEAD", "--full")
    code = 0 if case == "literal" else 4
    report = json.loads(check(path, *args, "-f", "json", code=code))
    review = report["change_review"]
    assert review["property_trials"]["baseline"]["verdict"] == "PASS"
    if case != "literal":
        assert review["open_reasons"]["source_edits"]
        assert "resolved_description_edit" not in review
        return
    assert review["rule_deletions"]["missed"]
    assert not review["open_reasons"]
    assert review["changed"] == ["spec.py:consume"] and review["source_edits"] == ["spec.py"]
    resolution = review["resolved_description_edit"]
    assert resolution["action_id"] == "consume"
    assert resolution["before"]["expression"] == "'old'"
    assert resolution["after"]["expression"] == "'new'"
    compact = json.loads(check(path, *args, "-f", "json", "--compact"))
    assert compact["change_review"]["resolved_description_edit"] == resolution
    terminal = " ".join(check(path, *args).split())
    assert "Literal description edit for consume" in terminal
    assert resolution["reason"] in terminal


@pytest.mark.parametrize("with_solver", [False, True])
@pytest.mark.parametrize(
    "gap",
    [
        "amount",
        "literal_type",
        "predicate",
        "field",
        "constructor",
        "check",
        "import",
        "dependency",
        "additional_use",
        "loaded_value",
        "imported_name",
        "rebound",
        "shadowed",
        "unsupported",
        "nested",
        "opaque",
        "opaque_checks",
        "supplemented",
        "other_source",
        "position",
    ],
)
def test_name_extraction_near_misses(tmp_path, monkeypatch, with_solver, gap):
    from analint import deletion_comparison, restoration_comparison

    if with_solver:
        pytest.importorskip("z3")
    else:
        for module in (deletion_comparison, restoration_comparison):
            monkeypatch.setattr(module, "_load_solver", lambda: None)
    source = EXTRACTION_MODEL
    files = None
    expression, value = "1", None
    if gap == "imported_name":
        source = "from math import tau as extracted\n" + source
    elif gap == "rebound":
        source = "if True:\n    extracted = 1\n" + source
    elif gap == "shadowed":
        source = "def unused(extracted):\n    return extracted\n" + source
    elif gap == "additional_use":
        source += "\ndef unused():\n    return extracted\n"
    elif gap == "loaded_value":
        source = source.replace(
            "example = Scenario",
            "def modify(effect):\n    effect.amount = 2\nmodify(consume.effect[0])\nexample = Scenario",
        )
    elif gap == "opaque":
        source = source.replace("spec = Spec", "actions = [consume]\nspec = Spec").replace(
            "actions=[consume]", "actions=actions"
        )
    elif gap == "opaque_checks":
        source = source.replace("spec = Spec", "examples = [example]\nspec = Spec").replace(
            "scenarios=[example]", "scenarios=examples"
        )
    elif gap in ("supplemented", "other_source"):
        files = {"__init__.py": "", "settings.py": "limit = 1\n"}
        source = (
            "if True:\n    from . import settings\n"
            if gap == "supplemented"
            else "from . import settings\n"
        ) + source
    elif gap == "unsupported":
        expression = "1 + 0"
        source = source.replace("Item.stock, 1)", f"Item.stock, {expression})")
    elif gap == "nested":
        expression = "Item.stock > 0"
        source = source.replace("Item.ready, Item.stock > 0", "And(Item.ready, Item.stock > 0)")
    elif gap in ("amount", "literal_type", "predicate"):
        if gap == "predicate":
            expression, value = "Item.stock > 0", "Item.stock >= 0"
        else:
            value = "2" if gap == "amount" else "True"
    path, _ = baseline(tmp_path, source, package_files=files)
    current = extract_name(source, expression, value)
    if gap == "field":
        current = current.replace(
            "Subtract(Item.stock, extracted)", "Subtract(Item.other, extracted)"
        )
    elif gap == "constructor":
        current = current.replace("Subtract(Item.stock, extracted)", "Add(Item.stock, extracted)")
    elif gap == "check":
        current = current.replace("then=[Item.stock >= 0]", "then=[Item.stock >= -1]")
    elif gap == "dependency":
        current = current.replace("stock: int = 10", "stock: int = 11")
    elif gap == "import":
        current += "\nfrom math import ceil\n"
    elif gap == "other_source":
        (path.parent / "settings.py").write_text("limit = 2\n")
    elif gap == "position":
        current = current.replace("extracted = 1\n", "").replace(
            "class Item", "extracted = 1\n\nclass Item"
        )
    path.write_text(current)
    code = 1 if gap == "literal_type" else 4
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", code=code))
    review = report["change_review"]
    assert report["verdict"] == ("FAIL" if code == 1 else "INCONCLUSIVE")
    assert review["property_trials"]["baseline"]["verdict"] == ("FAIL" if code == 1 else "PASS")
    assert review["open_reasons"]["source_edits"]
    assert "resolved_name_extraction" not in review and "resolved_guard_rewrite" not in review
    if gap == "check":
        assert review["open_reasons"]["changed_checks"]


@pytest.mark.parametrize("case", ["failure", "incomplete", "strict", "interrupted"])
@pytest.mark.parametrize("rewrite", ["extraction", "description", "scenario"])
def test_identity_rewrite_preserves_baseline_precedence(tmp_path, monkeypatch, case, rewrite):
    from analint import deletion_comparison, restoration_comparison

    for module in (deletion_comparison, restoration_comparison):
        monkeypatch.setattr(module, "_load_solver", lambda: None)
    source = EXTRACTION_MODEL if rewrite == "extraction" else DESCRIPTION_MODEL
    args = ("--base", "HEAD", "--full", "-f", "json")
    if case == "failure":
        source = source.replace("Item.stock >= 0", "Item.stock == 99")
    elif case == "incomplete":
        source = source.replace(
            "spec = Spec", "goal = Reachable(Item.stock == 0)\nspec = Spec"
        ).replace("scenarios=[example]", "scenarios=[example], queries=[goal]")
        args += ("--max-states", "1")
    elif case == "strict":
        source += "\norphan = Action()\n"
        args += ("--strict",)
    else:
        if not hasattr(signal, "setitimer"):
            pytest.skip("POSIX timers")
        compare = restoration_comparison.compare_restorations

        def interrupt(*args):
            compare(*args)
            signal.raise_signal(signal.SIGALRM)

        monkeypatch.setattr(restoration_comparison, "compare_restorations", interrupt)
    path, _ = baseline(tmp_path, source)
    if rewrite == "extraction":
        current = extract_name(source, "1")
        resolution = "resolved_name_extraction"
    elif rewrite == "description":
        current = source.replace('description="old"', 'description="new"')
        resolution = "resolved_description_edit"
    else:
        current = source.replace(
            "spec = Spec", "extra = Scenario(action=consume, given=[Item()])\nspec = Spec"
        ).replace("scenarios=[example]", "scenarios=[example, extra]")
        resolution = "resolved_scenario_additions"
    path.write_text(current)
    code = 1 if case in ("failure", "strict") else 4
    report = json.loads(check(path, *args, code=code))
    review = report["change_review"]
    assert report["verdict"] == ("FAIL" if code == 1 else "INCONCLUSIVE")
    if case == "strict":
        assert review[resolution] and not review["open_reasons"]
    else:
        assert resolution not in review and review["open_reasons"]["source_edits"]
    if case == "interrupted":
        assert report["interruption"]["limit"] == "deadline"


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
def test_interrupted_identical_guard_review_keeps_reasons(tmp_path, monkeypatch):
    from analint import restoration_comparison

    path, _ = baseline(tmp_path, COVERED_AGE_MODEL)
    path.write_text(COVERED_AGE_MODEL.replace("Person.age >= 18", "18 <= Person.age"))
    monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: None)
    compare = restoration_comparison.compare_restorations

    def interrupt(*args):
        compare(*args)
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(restoration_comparison, "compare_restorations", interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    review = report["change_review"]
    assert report["interruption"]["stage"] == "restoration_comparison"
    assert review["restoration_comparison"]["status"] == "completed"
    assert review["open_reasons"].keys() == {"changed", "source_edits", "changed_action_rules"}
    assert "resolved_guard_rewrite" not in review


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("detected_by", [None, "scenario", "flow", "property"])
def test_restore_previous_age_threshold(tmp_path, detected_by, named):
    original = NAMED_AGE_MODEL if named else AGE_MODEL
    path, _ = baseline(tmp_path, original)
    source = original.replace("Person.age >= 18", "Person.age >= 16")
    if detected_by == "scenario":
        source = source.replace(
            "spec = Spec",
            """
newly_eligible = Scenario(action=approve, given=[Person(age=16)])
spec = Spec""",
        ).replace("scenarios=[adult, child]", "scenarios=[adult, child, newly_eligible]")
    elif detected_by == "flow":
        source = source.replace(
            "spec = Spec",
            """
newly_eligible = Flow(given=[Person(age=16)], steps=[approve])
spec = Spec""",
        ).replace("scenarios=[adult, child]", "scenarios=[adult, child], flows=[newly_eligible]")
    elif detected_by == "property":
        source = source.replace(
            "spec = Spec",
            """
newly_eligible = Reachable(Person.approved, given=[Person(age=16)])
spec = Spec""",
        ).replace("scenarios=[adult, child]", "scenarios=[adult, child], queries=[newly_eligible]")
    path.write_text(source)
    if named:
        assert validate(path).verdict == validate(path, base="HEAD").verdict == "PASS"
        assert "guard_restorations" not in impact("HEAD", path)
        assert impact("HEAD", path)["changed_action_rules"] == []
    result = validate(path, base="HEAD", full=True)
    review = result.change_review
    assert result.verdict == "INCONCLUSIVE"
    assert review["example_trials"]["rows"][0]["first_failure"] == {
        "kind": "scenario",
        "id": "child",
    }
    inventory = review["guard_restorations"]
    assert inventory["status"] == "completed" and inventory["pending"] == 0
    (row,) = inventory["rows"]
    assert row["action_id"] == "approve"
    assert row["source"] == {"id": "spec.py:approve", "line": 12 if named else 11}
    if named:
        assert row["definition_key"] == "spec.py:eligible"
    assert row["before"] == {"expression": "Person.age >= 18", "index": 0, "line": 11}
    assert row["after"] == {"expression": "Person.age >= 16", "index": 0, "line": 11}
    assert row["target_index"] == 0
    if detected_by is None:
        assert row["status"] == "missed"
        assert (row["example_status"], row["property_status"]) == ("missed", "no_obligations")
        assert "first_failure" not in row
    elif detected_by == "property":
        assert row["status"] == "detected" and row["example_status"] == "missed"
        assert row["property_status"] == "detected"
        assert row["first_failure"]["location"] == "query:newly_eligible"
        assert row["first_failure"]["code"] == "query.not_reachable"
    else:
        assert row["status"] == "detected" and row["property_status"] == "not_needed"
        assert row["first_failure"] == {"kind": detected_by, "id": "newly_eligible"}

    if detected_by in (None, "scenario"):
        args = ("--base", "HEAD", "--full")
        for compact in ((), ("--compact",)):
            report = json.loads(check(path, *args, "-f", "json", *compact, code=4))
            assert report["change_review"]["guard_restorations"] == inventory
        terminal = " ".join(check(path, *args, code=4).split()).split("Guard restorations", 1)[1]
        if named:
            assert "spec.py:approve, line 12, guard spec.py:eligible" in terminal
        assert "Person.age >= 18 (line 11, pre[0])" in terminal
        assert "Person.age >= 16 (line 11, pre[0])" in terminal
        assert (
            "missed" if detected_by is None else "detected by scenario newly_eligible"
        ) in terminal


@pytest.mark.parametrize("module_alias", [False, True])
def test_restore_shared_guard_in_each_importing_action(tmp_path, module_alias):
    imports, classes = AGE_MODEL.split("class Person", 1)
    entity, actions = classes.split("approve = Action", 1)
    guard_source = (
        "from analint import Entity, Predicate\n\nclass Person"
        + entity
        + "eligible: Predicate = Person.age >= 18\n"
    )
    statement, use = (
        ("from . import guards as rules\nfrom .guards import Person", "rules.eligible")
        if module_alias
        else ("from .guards import Person, eligible as admitted", "admitted")
    )
    source = imports + statement + "\n\napprove = Action" + actions
    source = (
        source.replace("Person.age >= 18", use)
        .replace(
            "spec = Spec",
            f"review = Action(pre=[{use}])\n"
            "review_adult = Scenario(action=review, given=[Person(age=20)])\n"
            "spec = Spec",
        )
        .replace(
            "actions=[approve], scenarios=[adult, child]",
            "actions=[approve, review], scenarios=[adult, child, review_adult]",
        )
    )
    trap = '\nraise RuntimeError("Historical source executed")\n'
    path, _ = baseline(
        tmp_path, source, package_files={"__init__.py": "", "guards.py": guard_source + trap}
    )
    path.with_name("guards.py").write_text(guard_source.replace(">= 18", ">= 16"))
    path.write_text(source.replace("Person(age=20)", "Person(age=16)", 1))
    approve, review = validate(path, base="HEAD", full=True).change_review["guard_restorations"][
        "rows"
    ]
    assert (approve["action_id"], approve["status"]) == ("approve", "detected")
    assert approve["first_failure"] == {"kind": "scenario", "id": "adult"}
    assert (review["action_id"], review["status"]) == ("review", "missed")
    assert (
        approve["definition_key"]
        == review["definition_key"]
        == f"{path.parent.name}/guards.py:eligible"
    )


def test_restore_each_retained_occurrence_with_a_direct_edit(tmp_path, monkeypatch):
    from analint import guard_restorations

    source = NAMED_AGE_MODEL.replace(
        "pre=[eligible]", "pre=[eligible, Person.score >= 4, eligible]"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace(">= 18", ">= 16").replace("Person.score >= 4", "Person.score >= 5")
    )
    replay = guard_restorations.example_outcome
    seen = []

    def observe(spec, examples, trial):
        if trial and trial.rule == "Person.age >= 18":
            before, after = trial.action.pre, trial.variant.pre
            assert before[0] is before[2]
            assert [i for i in range(len(before)) if before[i] is not after[i]] == [trial.index]
            seen.append(trial.index)
        return replay(spec, examples, trial)

    monkeypatch.setattr(guard_restorations, "example_outcome", observe)
    rows = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    direct, first, last = rows
    assert "definition_key" not in direct and direct["status"] == "missed"
    assert [(row["target_index"], row["status"]) for row in (first, last)] == [
        (0, "missed"),
        (2, "missed"),
    ]
    assert set(seen) == {0, 2}


@pytest.mark.parametrize(
    ("old", "new", "tail", "reason"),
    [
        ("eligible", "eligible", "", "whitelist"),
        ("eligible, eligible", "eligible", "", "ambiguous"),
        ("eligible, Person.allowed", "Person.allowed, eligible", "", "reordered"),
        (
            "eligible",
            "eligible",
            "\napprove.pre.clear()\napprove.pre.append(Person.age >= 16)\n",
            "loaded value",
        ),
        ("eligible", "eligible", "\nif True:\n    eligible = Person.age >= 16\n", "binding"),
    ],
)
def test_unavailable_retained_named_guard(tmp_path, old, new, tail, reason):
    previous = NAMED_AGE_MODEL.replace("pre=[eligible]", f"pre=[{old}]")
    current = NAMED_AGE_MODEL.replace("pre=[eligible]", f"pre=[{new}]").replace(">= 18", ">= 16")
    if reason == "whitelist":
        previous = previous.replace("Person.age >= 18", "historical()")
    path, _ = baseline(tmp_path, previous)
    path.write_text(current + tail)
    rows = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    (row,) = [row for row in rows if "definition_key" in row]
    assert row["status"] == "unavailable" and reason in row["reason"]
    if reason == "reordered":
        assert len(rows) == 2  # No extra direct reorder row for the named occurrence.


def test_retained_named_guard_with_changed_import_binding(tmp_path):
    guards = "from analint import Entity\n\n"
    imports, rest = NAMED_AGE_MODEL.split("class Person", 1)
    entity, actions = rest.split("approve = Action", 1)
    guards += "class Person" + entity + "alternate = Person.age >= 16\n"
    source = imports + "from .guards import Person, eligible\n\napprove = Action" + actions
    path, _ = baseline(tmp_path, source, package_files={"__init__.py": "", "guards.py": guards})
    path.write_text(source.replace("Person, eligible", "Person, alternate as eligible"))
    (row,) = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    assert row["status"] == "unavailable" and "binding changed" in row["reason"]


def test_retained_named_guard_ignores_formatting_and_unrelated_edits(tmp_path):
    original = NAMED_AGE_MODEL + "\nunrelated = Person.score >= 10\n"
    path, _ = baseline(tmp_path, original)
    path.write_text(
        original.replace(
            "eligible = Person.age >= 18", "eligible = (\n    Person.age >= 18\n)"
        ).replace("Person.score >= 10", "Person.score >= 5")
    )
    result = validate(path, base="HEAD", full=True)
    assert result.change_review["guard_restorations"]["rows"] == []


def test_final_guard_removal_without_relevant_examples(tmp_path):
    source = MODEL.replace("scenarios=[example], ", "").replace(
        "given=[Approval(eligible=True)])", "given=[Approval(eligible=False)])"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[Approval.eligible], ", ""))
    review = validate(path, base="HEAD", full=True).change_review
    (row,) = review["guard_restorations"]["rows"]
    assert row["after"] is None and row["target_index"] == 0
    assert row["before"]["expression"] == "Approval.eligible"
    assert row["example_status"] == "untested" and row["status"] == "detected"
    assert row["first_failure"]["location"] == "query:goal"


def test_guard_deletions_insert_relative_to_retained_neighbours(tmp_path, monkeypatch):
    from analint import guard_restorations
    from analint.validator.engine import prepare_model

    source = AGE_MODEL.replace(
        "Person.age >= 18",
        (
            "Person.allowed, And(Not(Person.banned), Person.age >= 16), "
            "Person.age >= 18, Person.score >= 5, Person.age < 21"
        ),
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace("Person.allowed, ", "")
        .replace("Person.age >= 18, ", "")
        .replace(", Person.age < 21", "")
    )
    (original,) = prepare_model(path).spec.actions
    pre = original.pre
    replayed = []
    example_outcome = guard_restorations.example_outcome

    def observe(spec, examples, trial):
        assert trial.action is original and original.pre is pre
        start = 0 if trial.index == 0 else 1 if trial.index == 2 else 2
        variant = trial.variant.pre
        assert variant is not pre and len(variant) == len(pre) + 1
        assert all(a is b for a, b in zip(pre, variant[:start] + variant[start + 1 :], strict=True))
        replayed.append(trial.index)
        return example_outcome(spec, examples, trial)

    monkeypatch.setattr(guard_restorations, "example_outcome", observe)
    rows = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    assert replayed == [0, 2, 4]
    assert [(r["before"]["index"], r["target_index"], r["status"]) for r in rows] == [
        (0, 0, "missed"),
        (2, 1, "missed"),
        (4, 2, "missed"),
    ]


def _two_replacements(tmp_path):
    source = AGE_MODEL.replace("Person.age >= 18", "Person.age >= 18, Person.score >= 10")
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace("Person.age >= 18", "Person.age >= 16")
        .replace("Person.score >= 10", "Person.score >= 8")
        .replace(
            "spec = Spec",
            """
younger = Scenario(action=approve, given=[Person(age=16)])
lower_score = Scenario(action=approve, given=[Person(score=8)])
spec = Spec""",
        )
        .replace("scenarios=[adult, child]", "scenarios=[adult, child, younger, lower_score]")
    )
    return path


def test_guard_replacements_are_independent(tmp_path):
    path = _two_replacements(tmp_path)
    rows = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    assert [(r["target_index"], r["first_failure"]["id"]) for r in rows] == [
        (0, "younger"),
        (1, "lower_score"),
    ]


@pytest.mark.parametrize("detected_by", [None, "scenario", "property"])
def test_restore_threshold_inside_compound_guard(tmp_path, detected_by):
    source = (
        AGE_MODEL.replace(
            "pre=[Person.age >= 18]", "pre=[And(\n    Person.allowed,\n    Person.age >= 18,\n)]"
        )
        .replace(
            "spec = Spec",
            "disallowed = Scenario(action=approve, given=[Person(allowed=False)], "
            "expected=Expect.FAIL)\nspec = Spec",
        )
        .replace("scenarios=[adult, child]", "scenarios=[adult, child, disallowed]")
    )
    path, _ = baseline(tmp_path, source)
    line = source.splitlines().index("    Person.age >= 18,") + 1
    source = source.replace(">= 18", ">= 16")
    if detected_by == "scenario":
        source = source.replace(
            "spec = Spec",
            "younger = Scenario(action=approve, given=[Person(age=16)])\nspec = Spec",
        ).replace("child, disallowed]", "child, disallowed, younger]")
    elif detected_by == "property":
        source = source.replace(
            "spec = Spec",
            "younger = Reachable(Person.approved, given=[Person(age=16)])\nspec = Spec",
        ).replace("child, disallowed]", "child, disallowed], queries=[younger]")
    path.write_text(source)
    assert validate(path).verdict == validate(path, base="HEAD").verdict == "PASS"
    review = validate(path, base="HEAD", full=True).change_review
    assert {
        r.get("path"): r["status"]
        for r in review["example_trials"]["rows"]
        if r["component"] == "pre"
    } == {None: "detected", "exprs.0": "detected", "exprs.1": "detected"}
    inventory = review["guard_restorations"]
    (row,) = inventory["rows"]
    for side, age in (("before", 18), ("after", 16)):
        assert row[side] == {
            "expression": f"Person.age >= {age}",
            "index": 0,
            "line": line,
            "path": "exprs.1",
        }
    assert (row["target_index"], row["target_path"]) == (0, "exprs.1")
    if detected_by == "property":
        assert (row["example_status"], row["property_status"]) == ("missed", "detected")
        assert row["first_failure"]["location"] == "query:younger"
    elif detected_by == "scenario":
        assert row["first_failure"] == {"kind": "scenario", "id": "younger"}
    else:
        assert (row["status"], row["example_status"]) == ("missed", "missed")
        args = ("--base", "HEAD", "--full")
        for compact in ((), ("--compact",)):
            report = json.loads(check(path, *args, "-f", "json", *compact, code=4))
            assert report["change_review"]["guard_restorations"] == inventory
        terminal = " ".join(check(path, *args, code=4).split()).split("Guard restorations", 1)[1]
        for age in (18, 16):
            assert f"Person.age >= {age} (line {line}, pre[0].exprs.1)" in terminal


@pytest.mark.parametrize("interrupted", [False, True])
def test_independent_nested_restorations(tmp_path, monkeypatch, interrupted):
    from analint import guard_restorations
    from analint.validator.engine import prepare_model

    if interrupted and not hasattr(signal, "setitimer"):
        pytest.skip("POSIX timers")
    source = (
        AGE_MODEL.replace(
            "from analint import Action, And", "from analint import Action, And, Implies, Or"
        )
        .replace(
            "Person.age >= 18",
            "Implies(Person.age >= 18, Not(Or(Person.banned, Person.score < 10)))",
        )
        .replace("Person(age=15)", "Person(age=16, score=7)")
        .replace("Person(age=20)", "Person(age=20, score=8)")
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace(">= 18", ">= 16").replace("< 10", "< 8"))
    (action,) = prepare_model(path).spec.actions
    pre = action.pre
    (guard,) = pre
    original_left, original_right = guard.left, guard.right
    original_children = original_right.expr.exprs
    replay = guard_restorations.example_outcome

    def observe(spec, examples, trial):
        assert trial.action is action and action.pre is pre and action.pre[0] is guard
        (variant,) = trial.variant.pre
        if trial.path == "left":
            assert variant.left is not original_left and variant.right is original_right
        else:
            assert trial.path == "right.expr.exprs.1"
            assert variant.left is original_left and variant.right is not original_right
            assert variant.right.expr.exprs[0] is original_children[0]
            assert variant.right.expr.exprs[1] is not original_children[1]
            if interrupted:
                signal.raise_signal(signal.SIGALRM)
        return replay(spec, examples, trial)

    monkeypatch.setattr(guard_restorations, "example_outcome", observe)
    args = ("--deadline", "10") if interrupted else ()
    report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *args, code=4))
    first, second = report["change_review"]["guard_restorations"]["rows"]
    assert first["first_failure"] == {"kind": "scenario", "id": "child"}
    assert first["target_path"] == "left"
    assert second["target_path"] == "right.expr.exprs.1"
    if interrupted:
        assert second["example_status"] == "pending"
        assert report["interruption"]["stage"] == "guard_restoration_examples"
        assert report["interruption"]["location"] == "action:approve.pre.0.right.expr.exprs.1"
    else:
        assert second["first_failure"] == {"kind": "scenario", "id": "adult"}
    assert (guard.left.right, guard.right.expr.exprs[1].right) == (16, 8)


def test_restore_removed_conjunct_at_current_position(tmp_path):
    source = AGE_MODEL.replace(
        "Person.age >= 18", "And(Person.allowed, Person.age >= 18, Person.score >= 5)"
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace("Person.allowed, Person.age >= 18, ", "")
        .replace("scenarios=[adult, child]", "scenarios=[adult]")
        .replace("Person(age=20)", "Person(age=16)")
    )
    args = ("--base", "HEAD", "--full")
    report = json.loads(check(path, *args, "-f", "json", "--compact", code=4))
    allowed, age = report["change_review"]["guard_restorations"]["rows"]
    assert allowed["status"] == "missed"
    assert age["classification"] == "removed" and age["after"] is None
    assert age["before"]["path"] == "exprs.1" and age["target_path"] == "exprs.0"
    assert age["first_failure"] == {"kind": "scenario", "id": "adult"}
    terminal = " ".join(check(path, *args, code=4).split())
    assert "pre[0].exprs.1) → absent (insert at pre[0].exprs.0)" in terminal


def test_restore_named_compound_at_each_action_use(tmp_path):
    source = (
        NAMED_AGE_MODEL.replace(
            "eligible = Person.age >= 18", "eligible = And(Person.allowed, Person.age >= 18)"
        )
        .replace(
            "spec = Spec",
            "review = Action(pre=[eligible])\n"
            "other = Scenario(action=review, given=[Person(age=16)])\nspec = Spec",
        )
        .replace(
            "actions=[approve], scenarios=[adult, child]",
            "actions=[approve, review], scenarios=[adult, child, other]",
        )
    )
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace(">= 18", ">= 16"))
    approve, review = validate(path, base="HEAD", full=True).change_review["guard_restorations"][
        "rows"
    ]
    assert (approve["action_id"], approve["status"]) == ("approve", "missed")
    assert (review["action_id"], review["status"]) == ("review", "detected")
    assert review["first_failure"] == {"kind": "scenario", "id": "other"}
    for row in (approve, review):
        assert row["definition_key"] == "spec.py:eligible"
        assert row["before"]["path"] == row["after"]["path"] == "exprs.1"


@pytest.mark.parametrize(
    ("old", "new", "tail", "reason"),
    [
        ("And(Person.allowed, Person.allowed)", "And(Person.allowed)", "", "ambiguous"),
        (
            "And(Person.allowed, Person.banned)",
            "And(Person.banned, Person.allowed)",
            "",
            "reordered",
        ),
        (
            "And(Person.allowed, Person.age >= 18)",
            "Or(Person.allowed, Person.age >= 16)",
            "",
            "operator",
        ),
        (
            "opaque(Person.allowed, Person.age >= 18)",
            "And(Person.allowed, Person.age >= 16)",
            "",
            "binding",
        ),
        (
            "And(Person.allowed, Person.age >= 18)",
            "And(Person.allowed, Person.age >= 16)",
            "\napprove.pre[0].exprs.reverse()\n",
            "runtime",
        ),
        (
            "And(Person.allowed, Person.age >= 18)",
            "And(Person.allowed, Person.age >= 16)",
            "\nAnd = Or\n",
            "runtime",
        ),
        (
            "And(Person.allowed, Person.age >= 18)",
            "And(Person.allowed, Person.score >= 8)",
            "",
            "same field",
        ),
        (
            "And(Person.allowed, Person.age >= 18)",
            "And(Person.allowed,\n Person.age >= 18,)",
            "",
            None,
        ),
        ("And(Person.allowed)", "And(Person.allowed, Person.age >= 16)", "", None),
    ],
)
def test_compound_restoration_limits(tmp_path, old, new, tail, reason):
    source = AGE_MODEL.replace(
        "from analint import Action, And", "from analint import Action, And, Or"
    )
    path, _ = baseline(tmp_path, source.replace("Person.age >= 18", old))
    path.write_text(source.replace("Person.age >= 18", new) + tail)
    inventory = validate(path, base="HEAD", full=True).change_review["guard_restorations"]
    if reason is None:
        assert inventory["rows"] == []
    else:
        (row,) = inventory["rows"]
        assert row["status"] == "unavailable" and reason in row["reason"]


def test_compound_restoration_keeps_unsupported_nested_definition_visible(tmp_path):
    source = NAMED_AGE_MODEL.replace("pre=[eligible]", "pre=[And(eligible, Person.score >= 5)]")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace(">= 18", ">= 16").replace(">= 5", ">= 6"))
    hidden, direct = validate(path, base="HEAD", full=True).change_review["guard_restorations"][
        "rows"
    ]
    assert hidden["before"]["path"] == "exprs.0"
    assert hidden["status"] == "unavailable" and "changed" in hidden["reason"]
    assert direct["target_path"] == "exprs.1" and direct["status"] == "missed"


@pytest.mark.parametrize("enum_base, values", [("Enum", "1, 2"), ("StrEnum", "'open', 'trial'")])
def test_restore_enum_and_named_boolean_guards(tmp_path, enum_base, values):
    source = f"""
from enum import {enum_base}
from analint import Action, Entity, Scenario, Set, Spec

class Status({enum_base}):
    OPEN, TRIAL = {values}

class Gate(Entity):
    status: Status = Status.OPEN
    open: bool = True

is_open = Gate.open
enter = Action(pre=[Gate.status == Status.OPEN, is_open], effect=[Set(Gate.open, True)])
example = Scenario(action=enter, given=[Gate(status=Status.TRIAL, open=False)])
spec = Spec(id="gate", name="Gate", actions=[enter], scenarios=[example])
"""
    path, _ = baseline(tmp_path, source)
    path.write_text(
        source.replace("Gate.status == Status.OPEN, is_open", "Gate.status != Status.OPEN")
    )
    result = validate(path, base="HEAD", full=True)
    rows = result.change_review["guard_restorations"]["rows"]
    # Two edited guards in one gap with one new guard have no unique pairing.
    assert [r["status"] for r in rows] == ["unavailable", "unavailable"]

    # Use a separate fixture path so the loader sees the new working source.
    direct = tmp_path / "direct"
    direct.mkdir()
    path, _ = baseline(
        direct,
        source.replace(
            "Gate.status == Status.OPEN, is_open",
            "Gate.status == Status.OPEN, Gate.open == False, is_open",
        ),
    )
    path.write_text(
        source.replace(
            "Gate.status == Status.OPEN, is_open", "Gate.status != Status.OPEN, Gate.open == False"
        )
    )
    rows = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    assert [(r["before"]["expression"], r["target_index"], r["status"]) for r in rows] == [
        ("Gate.status == Status.OPEN", 0, "detected"),
        ("is_open", 2, "detected"),
    ]


@pytest.mark.parametrize(
    ("old", "new", "tail", "reason"),
    [
        ("Person.allowed, Person.allowed", "Person.allowed", "", "ambiguous"),
        ("Person.allowed, Person.age >= 18", "Person.age >= 18, Person.allowed", "", "reordered"),
        (
            "Person.age >= 18, Person.allowed",
            "Person.age >= 16, Person.allowed",
            "\napprove.pre.reverse()\n",
            "order",
        ),
        ("Person.age >= 18", "Person.age >= 16", "\napprove.pre.clear()\n", "length"),
        ("Person.age >= 18", "Person.score >= 8", "", "same field"),
        ("Person.age >= 18", "Person.age >= 16", "\nPerson.age = Person.score\n", "runtime"),
        ("Person.allowed", "Person.age >= 16, Person.allowed", "", None),
    ],
)
def test_unavailable_guard_restoration_alignment(tmp_path, old, new, tail, reason):
    source = AGE_MODEL.replace("Person.age >= 18", old)
    path, _ = baseline(tmp_path, source)
    current = AGE_MODEL.replace("Person.age >= 18", new)
    current = current.replace("scenarios=[adult, child]", "scenarios=[]")
    path.write_text(current + tail)
    report = validate(path, base="HEAD", full=True).change_review["guard_restorations"]
    assert report["pending"] == 0
    if reason is None:
        assert not report["rows"]
    else:
        assert report["rows"]
        assert all(r["status"] == "unavailable" and reason in r["reason"] for r in report["rows"])


def test_restoration_never_executes_base_code(tmp_path):
    old = (
        AGE_MODEL.replace("Person.age >= 18", "historical()")
        + """
raise RuntimeError("Historical source executed")
"""
    )
    path, _ = baseline(tmp_path, old)
    path.write_text(AGE_MODEL.replace("Person.age >= 18", "Person.age >= 16"))
    (row,) = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
    assert row["status"] == "unavailable" and "whitelist" in row["reason"]


def test_restoration_resolves_local_imports_and_rejects_changed_named_binding(tmp_path):
    source = AGE_MODEL.replace(
        "approve = Action(pre=[Person.age >= 18]",
        "from .guards import eligible\n\napprove = Action(pre=[eligible]",
    )
    classes, action = source.split("from .guards import eligible", 1)
    classes, entity = classes.split("class Person", 1)
    guards = "from analint import Entity\n\nclass Person" + entity + "eligible = Person.age >= 18\n"
    source = classes + "from .guards import Person, eligible" + action
    for changed in (False, True):
        project = tmp_path / str(changed)
        project.mkdir()
        path, _ = baseline(project, source, package_files={"__init__.py": "", "guards.py": guards})
        path.write_text(source.replace("pre=[eligible]", "pre=[Person.age >= 16]"))
        if changed:
            path.with_name("guards.py").write_text(guards.replace(">= 18", ">= 17"))
        (row,) = validate(path, base="HEAD", full=True).change_review["guard_restorations"]["rows"]
        assert row["status"] == ("unavailable" if changed else "missed")


@pytest.mark.parametrize("examples_fail", [True, False])
def test_guard_restoration_respects_stage_baselines(tmp_path, examples_fail):
    path, _ = baseline(tmp_path, AGE_MODEL)
    source = AGE_MODEL.replace("Person.age >= 18", "Person.age >= 16")
    if examples_fail:
        source = source.replace("Person(age=20)", "Person(age=14)")
    else:
        source = source.replace(
            "spec = Spec",
            """
impossible = Reachable(Person.approved, given=[Person(age=14)])
spec = Spec""",
        ).replace("scenarios=[adult, child]", "scenarios=[adult, child], queries=[impossible]")
    path.write_text(source)
    result = validate(path, base="HEAD", full=True)
    (row,) = result.change_review["guard_restorations"]["rows"]
    assert result.verdict == "FAIL" and row["status"] == "unresolved"
    assert row["example_status"] == ("skipped" if examples_fail else "missed")
    assert row["property_status"] == ("skipped" if examples_fail else "baseline_not_passed")


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
@pytest.mark.parametrize("stage", ["examples", "properties"])
def test_interrupted_restorations_keep_completed_evidence(tmp_path, monkeypatch, stage):
    from analint import guard_restorations

    path = _two_replacements(tmp_path)
    if stage == "properties":
        source = path.read_text().replace(
            "scenarios=[adult, child, younger, lower_score]",
            "scenarios=[adult, child], queries=[goal]",
        )
        path.write_text(
            source.replace(
                "spec = Spec",
                """
goal = Reachable(Person.approved, given=[Person(age=16)])
spec = Spec""",
            )
        )
    function = "example_outcome" if stage == "examples" else "property_outcome"
    run = getattr(guard_restorations, function)

    def interrupt(spec, *args, **kwargs):
        trial = args[-1]
        if trial.index == 1:
            signal.raise_signal(signal.SIGALRM)
        return run(spec, *args, **kwargs)

    monkeypatch.setattr(guard_restorations, function, interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    inventory = report["change_review"]["guard_restorations"]
    assert inventory["status"] == "incomplete" and inventory["pending"] == 1
    first, second = inventory["rows"]
    assert first["status"] == "detected" and second["status"] == "unresolved"
    assert second["example_status" if stage == "examples" else "property_status"] == "pending"
    assert report["interruption"]["stage"] == f"guard_restoration_{stage}"
    assert report["interruption"]["location"] == "action:approve.pre.1"
    assert report["scenarios"][0]["passed"]


FEE_RESTORATION_MODEL = """
from analint import Action, Add, Assert, Entity, Flow, If, Reachable, Scenario, Set, Spec, Subtract

class Account(Entity):
    fee: int = 0
    credit: int = 10
    saved: int = 0
    previous_fee: int = 0

charge = Action(effect=[Set(Account.fee, 5)])
example = Scenario(action=charge, given=[Account()], then=[Account.fee > 0])
spec = Spec(id="fee", name="Fee", actions=[charge], scenarios=[example])
"""


@pytest.mark.parametrize("detected_by", ["scenario", "property", "split"])
def test_covered_effect_edit_without_added_scenarios(tmp_path, detected_by):
    source = FEE_RESTORATION_MODEL
    if detected_by == "scenario":
        source = source.replace("Account.fee > 0", "Account.fee == 7")
    else:
        if detected_by == "property":
            source = source.replace("Account.fee > 0", "Account.fee >= 0")
        source = source.replace(
            "spec = Spec", "exact = Reachable(Account.fee == 7)\nspec = Spec"
        ).replace("scenarios=[example]", "scenarios=[example], queries=[exact]")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("Account.fee, 5", "Account.fee, 7"))
    args = ("--base", "HEAD", "--full")
    report = json.loads(check(path, *args, "-f", "json"))
    review = report["change_review"]
    assert report["verdict"] == "PASS" and not review["open_reasons"]
    assert not review["added"]
    (restored,) = review["effect_restorations"]["rows"]
    assert restored["status"] == "detected"
    assert restored["example_status"] == ("detected" if detected_by == "scenario" else "missed")
    assert restored["property_status"] == (
        "not_needed" if detected_by == "scenario" else "detected"
    )
    (deleted,) = review["example_trials"]["rows"]
    assert deleted["status"] == ("missed" if detected_by == "property" else "detected")
    if detected_by == "property":
        (prop,) = review["property_trials"]["rows"]
        assert prop["status"] == "detected"
    assert "independently detected" in restored["review_resolution"]
    compact = json.loads(check(path, *args, "-f", "json", "--compact"))
    assert compact["change_review"]["effect_restorations"] == review["effect_restorations"]
    assert restored["review_resolution"] in " ".join(check(path, *args).split())


@pytest.mark.parametrize("detected_by", [None, "scenario", "flow", "property"])
@pytest.mark.parametrize("named", [False, True])
def test_restore_previous_effect_value(tmp_path, detected_by, named):
    original = FEE_RESTORATION_MODEL
    if named:
        original = original.replace("charge = Action", "FEE = 5\ncharge = Action").replace(
            "Account.fee, 5", "Account.fee, FEE"
        )
    path, _ = baseline(tmp_path, original)
    source = original.replace(
        "FEE = 5" if named else "Account.fee, 5", "FEE = 7" if named else "Account.fee, 7"
    )
    if detected_by == "scenario":
        source = source.replace("Account.fee > 0", "Account.fee == 7")
    elif detected_by == "flow":
        source = source.replace(
            "spec = Spec",
            "exact = Flow(given=[Account()], steps=[charge, Assert(Account.fee == 7)])\nspec = Spec",
        ).replace("scenarios=[example]", "scenarios=[example], flows=[exact]")
    elif detected_by == "property":
        source = source.replace(
            "spec = Spec", "exact = Reachable(Account.fee == 7)\nspec = Spec"
        ).replace("scenarios=[example]", "scenarios=[example], queries=[exact]")
    path.write_text(source)
    plain = validate(path)
    result = validate(path, base="HEAD", full=True)
    review = result.change_review
    assert plain.verdict == "PASS" and result.verdict == "INCONCLUSIVE"
    assert result.scenario_results == plain.scenario_results
    assert review["example_trials"]["rows"][0]["first_failure"] == {
        "kind": "scenario",
        "id": "example",
    }
    if named:
        assert not impact("HEAD", path)["changed_action_rules"]
        assert review["open_reasons"]["changed"]
    else:
        assert review["open_reasons"]["changed_action_rules"]
    inventory = review["effect_restorations"]
    assert inventory["status"] == "completed" and inventory["pending"] == 0
    (row,) = inventory["rows"]
    assert row["action_id"] == "charge"
    assert row["source"] == {"id": "spec.py:charge", "line": 11 if named else 10}
    before = "5" if named else "Set(Account.fee, 5)"
    after = "7" if named else "Set(Account.fee, 7)"
    if named:
        assert row["definition_key"] == "spec.py:FEE"
    assert row["before"] == {"expression": before, "line": 10, "index": 0}
    assert row["after"] == {"expression": after, "line": 10, "index": 0}
    assert row["target_index"] == 0
    if detected_by is None:
        assert row["status"] == "missed"
        assert (row["example_status"], row["property_status"]) == ("missed", "no_obligations")
        assert "first_failure" not in row
        args = ("--base", "HEAD", "--full")
        for compact in ((), ("--compact",)):
            report = json.loads(check(path, *args, "-f", "json", *compact, code=4))
            assert report["change_review"]["effect_restorations"] == inventory
        terminal = " ".join(check(path, *args, code=4).split()).split("Effect restorations", 1)[1]
        if named:
            assert "spec.py:charge, line 11, effect spec.py:FEE" in terminal
        assert f"{before} (line 10, effect[0])" in terminal
        assert f"{after} (line 10, effect[0]): missed" in terminal
        assert "change_review" not in json.loads(check(path, "--base", "HEAD", "-f", "json"))
        assert "effect_restorations" not in impact("HEAD", path)
    elif detected_by == "property":
        assert (row["status"], row["example_status"], row["property_status"]) == (
            "detected",
            "missed",
            "detected",
        )
        assert row["first_failure"]["location"] == "query:exact"
        assert row["first_failure"]["code"] == "query.not_reachable"
        assert [r.status for r in result.query_results] == [r.status for r in plain.query_results]
    else:
        assert row["status"] == "detected" and row["property_status"] == "not_needed"
        assert row["first_failure"] == {
            "kind": detected_by,
            "id": "exact" if detected_by == "flow" else "example",
        }


@pytest.mark.parametrize("import_form", ["local", "alias", "module"])
def test_restore_shared_integer_effects_independently(tmp_path, monkeypatch, import_form):
    from analint import Set, guard_restorations
    from analint.validator.engine import prepare_model

    use = {"local": "COST", "alias": "fee", "module": "rules.COST"}[import_form]
    definition = "COST: int = 5"
    statement = {
        "local": definition,
        "alias": "from .constants import COST as fee",
        "module": "from . import constants as rules",
    }[import_form]
    old = (
        FEE_RESTORATION_MODEL.replace("charge = Action", statement + "\ncharge = Action")
        .replace(
            "Set(Account.fee, 5)",
            f"Set(Account.fee, {use}), "
            f"Add(Account.saved, amount={use}), Subtract(amount={use}, field=Account.credit), "
            "Set(Account.previous_fee, 5)",
        )
        .replace(
            "Account.fee > 0",
            f"Account.fee == {use}, Account.saved == {use}, "
            f"Account.credit == 10 - {use}, Account.previous_fee == 5",
        )
        .replace(
            "spec = Spec",
            f"other = Action(effect=Set(field=Account.fee, value={use}))\n"
            f"other_check = Scenario(action=other, given=[Account()], then=[Account.fee == {use}])\n"
            "spec = Spec",
        )
        .replace(
            "actions=[charge], scenarios=[example]",
            "actions=[charge, other], scenarios=[example, other_check]",
        )
    )
    files = (
        None
        if import_form == "local"
        else {
            "__init__.py": "",
            "constants.py": definition + '\nraise RuntimeError("Historical source executed")\n',
        }
    )
    path, _ = baseline(tmp_path, old, package_files=files)
    new = (
        old.replace("COST: int = 5", "COST: int = 7")
        .replace("Account.previous_fee, 5", "Account.previous_fee, 7")
        .replace("Account.previous_fee == 5", "Account.previous_fee == 7")
        .replace(
            f"Set(Account.fee, {use}), Add(Account.saved, amount={use})",
            f"Add(Account.saved, amount={use}), Set(Account.fee, {use})",
        )
    )
    if files:
        path.with_name("constants.py").write_text("COST: int = 7\n")
    path.write_text(new)
    actions = {a.id: a for a in prepare_model(path).spec.actions}
    originals = {name: action.effect for name, action in actions.items()}
    replay = guard_restorations.example_outcome
    seen = []

    def observe(spec, examples, trial):
        if trial and trial.part == "effect":
            effects = originals[trial.action.id]
            assert trial.action is actions[trial.action.id] and trial.action.effect is effects
            assert trial.variant.effect is not effects
            position = (
                {0: 1, 1: 0}.get(trial.index, trial.index) if trial.action.id == "charge" else 0
            )
            assert [
                i
                for i, (a, b) in enumerate(zip(effects, trial.variant.effect, strict=True))
                if a is not b
            ] == [position]
            restored = trial.variant.effect[position]
            current = effects[position]
            operand = "value" if isinstance(restored, Set) else "amount"
            assert type(restored) is type(current)
            assert getattr(restored, operand) == 5 and getattr(current, operand) == 7
            seen.append((trial.action.id, trial.index))
        return replay(spec, examples, trial)

    monkeypatch.setattr(guard_restorations, "example_outcome", observe)
    review = validate(path, base="HEAD", full=True).change_review
    rows = review["effect_restorations"]["rows"]
    assert seen == [("charge", 3), ("charge", 0), ("charge", 1), ("charge", 2), ("other", 0)]
    assert [(r["action_id"], r["before"]["index"], r["status"]) for r in rows] == [
        (name, index, "detected") for name, index in seen
    ]
    assert [r["after"]["index"] for r in rows] == [3, 1, 0, 2, 0]
    assert [r["target_index"] for r in rows] == [3, 1, 0, 2, 0]
    assert "definition_key" not in rows[0]
    definition_key = f"{path.parent.name}/constants.py:COST" if files else "spec.py:COST"
    assert all(r["definition_key"] == definition_key for r in rows[1:])
    assert all(
        r["before"]["expression"] == "5" and r["after"]["expression"] == "7" for r in rows[1:]
    )
    assert review["open_reasons"]


@pytest.mark.parametrize(
    ("old_value", "new_value", "old_tail", "new_tail", "reason"),
    [
        ("True", "7", "", "", "integer"),
        ("5", "True", "", "", "integer"),
        ("5.0", "7", "", "", "integer"),
        ("5", "7.0", "", "", "integer"),
        ("2 + 3", "7", "", "", "integer"),
        ("5", "7", "\nFEE += 1\n", "", "binding"),
        ("5", "7", "", "", "before its use"),
        ("5", "7", "", "", "loaded integer value"),
        ("5", "7", "", "\nif True:\n    FEE = 7\n", "binding"),
        ("5", "7", "", "\nsetattr(charge.effect[0], 'value', 8)\n", "values"),
    ],
)
def test_unavailable_named_effect(tmp_path, old_value, new_value, old_tail, new_tail, reason):
    source = FEE_RESTORATION_MODEL.replace(
        "charge = Action", "FEE = {value}\ncharge = Action"
    ).replace("Account.fee, 5", "Account.fee, FEE")
    previous = source.format(value=old_value) + old_tail
    if reason == "before its use":
        previous = previous.replace("FEE = 5\n", "") + "\nFEE = 5\n"
    path, _ = baseline(tmp_path, previous)
    current = source.format(value=new_value) + new_tail
    if reason == "loaded integer value":
        current = current.replace("charge = Action", 'globals()["FEE"] = 8\ncharge = Action')
    path.write_text(current)
    (row,) = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert row["definition_key"] == "spec.py:FEE"
    assert row["status"] == "unavailable" and reason in row["reason"]


def test_unavailable_named_effect_with_changed_import_binding(tmp_path):
    source = FEE_RESTORATION_MODEL.replace(
        "charge = Action", "from .constants import FEE\ncharge = Action"
    ).replace("Account.fee, 5", "Account.fee, FEE")
    path, _ = baseline(
        tmp_path, source, package_files={"__init__.py": "", "constants.py": "FEE = 5\nOTHER = 7\n"}
    )
    path.write_text(source.replace("import FEE", "import OTHER as FEE"))
    (row,) = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert row["status"] == "unavailable" and "binding changed" in row["reason"]


@pytest.mark.parametrize("retained", [False, True])
def test_named_effect_ignores_formatting_and_new_uses(tmp_path, retained):
    source = FEE_RESTORATION_MODEL.replace("charge = Action", "FEE = 5\ncharge = Action")
    if retained:
        source = source.replace("Account.fee, 5", "Account.fee, FEE")
    path, _ = baseline(tmp_path, source)
    current = source.replace("FEE = 5", "FEE = (5)  # fee" if retained else "FEE = 7")
    current = current.replace("])\nexample", ", Add(Account.saved, FEE)])\nexample", 1)
    path.write_text(current)
    assert validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"] == []


def test_restore_final_effect(tmp_path):
    old = (
        FEE_RESTORATION_MODEL.replace("effect=[Set(Account.fee, 5)]", "effect=Set(Account.fee, 5)")
        + '\nraise RuntimeError("Historical source executed")\n'
    )
    path, _ = baseline(tmp_path, old)
    path.write_text(
        FEE_RESTORATION_MODEL.replace("effect=[Set(Account.fee, 5)]", "").replace(
            "Account.fee > 0", "Account.fee == 0"
        )
    )
    (row,) = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert row["classification"] == "removed"
    assert row["after"] is None and row["target_index"] == 0
    assert row["first_failure"] == {"kind": "scenario", "id": "example"}


def _reordered_effects(tmp_path):
    retained = "Set(Account.previous_fee, Account.fee), Set(Account.saved, If(True, 1, 0))"
    old = f"Set(Account.fee, 5), {retained}, Subtract(Account.credit, 2)"
    new = (
        "Add(field=Account.credit, amount=-1), Set(Account.saved, If(True, 1, 0)), "
        "Set(Account.fee, 7), Set(Account.previous_fee, Account.fee)"
    )
    path, _ = baseline(
        tmp_path,
        FEE_RESTORATION_MODEL.replace("Set(Account.fee, 5)", old).replace(
            "Action, Add,", "Action,"
        ),
    )
    path.write_text(
        FEE_RESTORATION_MODEL.replace("Set(Account.fee, 5)", new)
        .replace(", Subtract\n", "\n")
        .replace(
            "Account.fee > 0", "Account.fee == 7, Account.previous_fee == 0, Account.saved == 1"
        )
        .replace(
            "spec = Spec",
            "balance = Scenario(action=charge, given=[Account()], then=[Account.credit == 9])\nspec = Spec",
        )
        .replace("scenarios=[example]", "scenarios=[example, balance]")
    )
    return path


def test_effect_replacements_match_targets_independently(tmp_path, monkeypatch):
    from analint import guard_restorations
    from analint.validator.engine import prepare_model

    path = _reordered_effects(tmp_path)
    (action,) = prepare_model(path).spec.actions
    effects = action.effect
    replay = guard_restorations.example_outcome

    def observe(spec, examples, trial):
        assert trial.action is action and action.effect is effects
        assert trial.variant.effect is not effects
        changed = [
            i
            for i, (a, b) in enumerate(zip(effects, trial.variant.effect, strict=True))
            if a is not b
        ]
        assert changed == [{0: 2, 3: 0}[trial.index]]
        return replay(spec, examples, trial)

    monkeypatch.setattr(guard_restorations, "example_outcome", observe)
    rows = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert [
        (r["before"]["index"], r["after"]["index"], r["first_failure"]["id"]) for r in rows
    ] == [(0, 2, "example"), (3, 0, "balance")]
    assert rows[1]["before"]["expression"] == "Subtract(Account.credit, 2)"


@pytest.mark.parametrize(("enum_base", "values"), [("Enum", "1, 2"), ("StrEnum", "'held', 'paid'")])
def test_restore_boolean_and_enum_effects(tmp_path, enum_base, values):
    old = f"""
from enum import {enum_base}
from analint import Action, Entity, Scenario, Set as Write, Spec

class Status({enum_base}):
    HELD, PAID = {values}

class Account(Entity):
    settled: bool = False
    status: Status = Status.HELD

charge = Action(effect=[Write(Account.settled, False), Write(Account.status, Status.HELD)])
example = Scenario(action=charge, given=[Account()], then=[Account.settled, Account.status == Status.PAID])
spec = Spec(id="fee", name="Fee", actions=[charge], scenarios=[example])
"""
    path, _ = baseline(tmp_path, old)
    path.write_text(
        old.replace("settled, False", "settled, True").replace(
            "status, Status.HELD", "status, Status.PAID"
        )
    )
    rows = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert [r["status"] for r in rows] == ["detected", "detected"]


@pytest.mark.parametrize(
    ("old", "new", "old_tail", "new_tail", "reason"),
    [
        ("Set(Account.fee, 5)", "Set(Account.saved, 7)", "", "", "ambiguous"),
        ("Set(Account.fee, 5.0)", "Set(Account.fee, 7)", "", "", "whitelist"),
        (
            "Set(Account.fee, 5)",
            "Set(Account.fee, 7)",
            "",
            "\nsetattr(charge.effect[0], 'value', 8)\n",
            "values",
        ),
        (
            "Set(Account.fee, 5)",
            "Set(Account.fee, 7)",
            "\nSet = Add\n",
            "",
            "binding",
        ),
        (
            "Set(Account.fee, 5)",
            "Set(Account.fee, 7)",
            "",
            "\nSet = Add\n",
            "binding",
        ),
        (
            "history(Account.fee)",
            "Set(Account.fee, 7)",
            '\nraise RuntimeError("Historical source executed")\n',
            "",
            "binding",
        ),
        (
            "Set(Account.fee, 5)",
            "Set(Account.fee, 7), Set(Account.fee, 8)",
            "",
            "",
            "ambiguous",
        ),
        (
            "Set(Account.fee, 5)",
            "",
            "",
            "",
            "current model",
        ),
    ],
)
def test_unavailable_effect_restorations(tmp_path, old, new, old_tail, new_tail, reason):
    path, _ = baseline(
        tmp_path, FEE_RESTORATION_MODEL.replace("Set(Account.fee, 5)", old) + old_tail
    )
    path.write_text(
        FEE_RESTORATION_MODEL.replace("Set(Account.fee, 5)", new).replace(
            "scenarios=[example]", "scenarios=[]"
        )
        + new_tail
    )
    inventory = validate(path, base="HEAD", full=True).change_review["effect_restorations"]
    assert inventory["pending"] == 0 and inventory["status"] == "incomplete"
    (row,) = inventory["rows"]
    assert row["status"] == "unavailable" and reason in row["reason"]


@pytest.mark.parametrize(
    "arguments",
    ['**{"effect": [Set(Account.fee, 5)]}', "*[Set(Account.fee, 5)]"],
)
def test_unavailable_effect_restoration_with_opaque_base_arguments(tmp_path, arguments):
    source = FEE_RESTORATION_MODEL.replace("effect=[Set(Account.fee, 5)]", arguments)
    path, _ = baseline(tmp_path, source)
    path.write_text(FEE_RESTORATION_MODEL.replace("Account.fee, 5", "Account.fee, 7"))

    inventory = validate(path, base="HEAD", full=True).change_review["effect_restorations"]
    assert inventory["pending"] == 0 and inventory["status"] == "incomplete"
    (row,) = inventory["rows"]
    assert row["before"] is None and row["after"]["expression"] == "[Set(Account.fee, 7)]"
    assert row["status"] == "unavailable" and "explicit keywords" in row["reason"]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "unknown → [Set(Account.fee, 7)]" in terminal


@pytest.mark.parametrize(
    ("old", "matched"),
    [("Set(Account.fee, 5.0)", "Set(Account.fee, 7)"), ("history(Account.fee)", None)],
)
def test_unavailable_effect_evidence_uses_field_correspondence(tmp_path, old, matched):
    path, _ = baseline(
        tmp_path,
        FEE_RESTORATION_MODEL.replace("Set(Account.fee, 5)", f"{old}, Set(Account.saved, 1)"),
    )
    path.write_text(
        FEE_RESTORATION_MODEL.replace(
            "Set(Account.fee, 5)", "Set(Account.saved, 2), Set(Account.fee, 7)"
        )
    )
    first, second = validate(path, base="HEAD", full=True).change_review["effect_restorations"][
        "rows"
    ]
    assert first["status"] == "unavailable"
    if matched is None:
        assert first["after"] is None
    else:
        assert first["after"]["expression"] == matched and first["after"]["index"] == 1
    assert second["after"]["index"] == 0


@pytest.mark.parametrize("retained", ["Set(Account.saved, abs(-1))", 'Create(slots["new"])'])
def test_unavailable_effect_restoration_names_unverified_current_effect(tmp_path, retained):
    source = FEE_RESTORATION_MODEL.replace(
        "charge = Action",
        "from analint import Create, Scope\n\n"
        "class Slot(Entity):\n    value: int = 0\n\n"
        'slots = Scope(Slot, keys=["new"], initially_present=False)\n\n'
        "charge = Action",
    ).replace("Set(Account.fee, 5)", f"Set(Account.fee, 5), {retained}")
    path, _ = baseline(tmp_path, source)
    path.write_text(source.replace("Account.fee, 5", "Account.fee, 7"))
    (row,) = validate(path, base="HEAD", full=True).change_review["effect_restorations"]["rows"]
    assert row["status"] == "unavailable" and retained.replace('"', "'") in row["reason"]


@pytest.mark.parametrize("omitted", [False, True])
def test_effect_addition_has_no_restoration(tmp_path, omitted):
    if omitted:
        old = FEE_RESTORATION_MODEL.replace("effect=[Set(Account.fee, 5)]", "")
        new = FEE_RESTORATION_MODEL.replace(
            "charge = Action(effect=[Set(Account.fee, 5)])",
            "fees = [Set(Account.fee, 7)]\ncharge = Action(effect=fees)",
        )
    else:
        old = FEE_RESTORATION_MODEL
        new = old.replace("Set(Account.fee, 5)", "Set(Account.fee, 5), Set(Account.saved, 1)")
    path, _ = baseline(tmp_path, old)
    path.write_text(new)
    review = validate(path, base="HEAD", full=True).change_review
    assert review["effect_restorations"] == {"status": "completed", "rows": [], "pending": 0}
    assert review["open_reasons"]["changed_action_rules"]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
@pytest.mark.parametrize("stage", ["examples", "properties"])
def test_interrupted_effect_restorations_keep_completed_evidence(tmp_path, monkeypatch, stage):
    from analint import guard_restorations

    path = _reordered_effects(tmp_path)
    if stage == "properties":
        path.write_text(
            path.read_text()
            .replace("charge = Action(", "charge = Action(pre=[Account.credit == 10], ")
            .replace(
                "Account.fee == 7, Account.previous_fee", "Account.fee > 0, Account.previous_fee"
            )
            .replace("spec = Spec", "goal = Reachable(Account.fee == 7)\nspec = Spec")
            .replace("scenarios=[example, balance]", "scenarios=[example, balance], queries=[goal]")
            .replace("then=[Account.credit == 9]", "then=[Account.credit < 10]")
        )
    function = "example_outcome" if stage == "examples" else "property_outcome"
    replay = getattr(guard_restorations, function)

    def interrupt(spec, *args, **kwargs):
        trial = args[-1]
        if trial.index == 3:
            signal.raise_signal(signal.SIGALRM)
        return replay(spec, *args, **kwargs)

    monkeypatch.setattr(guard_restorations, function, interrupt)
    report = json.loads(
        check(path, "--base", "HEAD", "--full", "--deadline", "10", "-f", "json", code=4)
    )
    inventory = report["change_review"]["effect_restorations"]
    assert inventory["status"] == "incomplete" and inventory["pending"] == 1
    first, second = inventory["rows"]
    assert first["status"] == "detected" and second["status"] == "unresolved"
    if stage == "examples":
        assert first["first_failure"] == {"kind": "scenario", "id": "example"}
        assert second["example_status"] == "pending"
    else:
        assert first["first_failure"]["location"] == "query:goal"
        assert second["example_status"] == "missed" and second["property_status"] == "pending"
    assert report["interruption"]["stage"] == f"effect_restoration_{stage}"
    assert report["interruption"]["location"] == "action:charge.effect.3"
    assert all(r["passed"] for r in report["scenarios"])


COMPARISON_MODEL = """
from analint import Action, And, Entity, Field, Flow, If, Not, Param, Refused, Set, Spec
class Gate(Entity):
    ready: bool = True
    enabled: bool = False
    count: int = Field(0, ge=0, le=2)

blocked = Action(pre=[Gate.ready, Not(Gate.ready), Gate.enabled],
                 effect=[Set(Gate.enabled, False)])
duplicate = Action(pre=[Gate.ready, Gate.ready])
untested = Action(pre=[Gate.ready, Gate.ready])
dup_denied = Flow(given=[Gate(ready=False)], steps=[Refused(duplicate)])
blocked_denied = Flow(given=[Gate()], steps=[Refused(blocked)])
mutual = Action(pre=[Gate.count != 0, Gate.count > 0])
redundant = Action(pre=[Gate.ready, Gate.count >= 0],
                   effect=[Set(Gate.enabled, Gate.enabled)], explore_pre=[Not(True)])
joint_equal = Action(pre=[Gate.count >= 0, Gate.ready, Gate.count <= 2])
guard = And(Gate.ready, Gate.ready)
nested = Action(pre=[And(guard, Gate.ready), Gate.ready])
conditional = Action(effect=[Set(Gate.count, If(Gate.count >= 0, 1, 2))])
n = Param("n", 0, 1)
family = Action(params=[n], pre=[Gate.count >= 0], effect=[Set(Gate.count, Gate.count + n)])
spec = Spec(id="s", name="S",
            actions=[blocked, duplicate, untested, mutual, redundant, nested, conditional,
                     family, joint_equal],
            flows=[dup_denied, blocked_denied])
"""


def test_compare_deletions_on_legal_inputs(tmp_path, monkeypatch):
    pytest.importorskip("z3")
    from analint import deletion_comparison
    from analint.reporter.json_reporter import result_to_dict

    path, _ = baseline(tmp_path, '"""Previous model."""\n')
    path.write_text(COMPARISON_MODEL)
    build_roots = deletion_comparison.build_canonical_initials
    calls = []

    def roots(spec):
        calls.append(spec)
        return build_roots(spec)

    monkeypatch.setattr(deletion_comparison, "build_canonical_initials", roots)
    result = validate(path, base="HEAD", full=True, fast=False)
    assert len(calls) == 1
    review = result.change_review
    comparison = review["deletion_comparison"]
    rows = comparison["rows"]
    assert comparison["status"] == "completed"
    assert not comparison["pending"] and not comparison["pending_groups"]
    assert [
        {key: row[key] for key in miss}
        for row, miss in zip(rows, review["rule_deletions"]["missed"], strict=True)
    ] == review["rule_deletions"]["missed"]

    def decisions(action):
        return [(r["status"], r["actionable"]) for r in rows if r["action_id"] == action]

    assert decisions("blocked") == [("never_accepted", True)] * 4
    crossed_effect = next(
        r for r in rows if r["action_id"] == "blocked" and r["component"] == "effect"
    )
    assert crossed_effect["example_status"] == "missed"
    for action in ("duplicate", "untested", "mutual", "nested"):
        assert all(r == ("same_transition", True) for r in decisions(action))
        assert {r["group"] for r in rows if r["action_id"] == action} == {action}
    assert [g["action_id"] for g in comparison["groups"]] == [
        "duplicate",
        "joint_equal",
        "mutual",
        "nested",
        "untested",
    ]
    assert [g["status"] for g in comparison["groups"]] == [
        "different",
        "same_transition",
        "different",
        "different",
        "different",
    ]
    nested = next(g for g in comparison["groups"] if g["action_id"] == "nested")
    assert nested["members"] == [
        {"index": 0},
        {"index": 0, "path": "exprs.0"},
        {"index": 0, "path": "exprs.0.exprs.0"},
        {"index": 0, "path": "exprs.0.exprs.1"},
        {"index": 0, "path": "exprs.1"},
        {"index": 1},
    ]
    assert decisions("redundant") == [
        ("different", True),
        ("same_transition", False),
        ("same_transition", False),
    ]
    assert decisions("joint_equal") == [
        ("same_transition", False),
        ("different", True),
        ("same_transition", False),
    ]
    assert decisions("conditional") == [
        ("different", True),
        ("different", True),
        ("same_transition", False),
    ]
    assert decisions("family(n=0)") == [("same_transition", False)] * 2
    assert decisions("family(n=1)") == [("same_transition", False), ("different", True)]
    for compact in (False, True):
        assert result_to_dict(result, compact=compact)["change_review"] == review
        args = ("--compact",) if compact else ()
        report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *args, code=4))
        assert report["change_review"]["deletion_comparison"] == comparison
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    inventory = terminal.split("Rule deletion inventory:", 1)[1]
    assert "duplicate pre[0]" in inventory and "needs joint coverage review" in inventory
    assert "conditional effect[0].value.then_value" in inventory
    assert "conditional effect[0].value.else_value" not in inventory
    assert "blocked effect[0]" in inventory and "never accepted" in inventory
    assert "Proven equal and cleared from the actionable list: 8" in inventory


def test_comparison_checks_assumptions_and_ignores_limits():
    pytest.importorskip("z3")
    from analint import Action, Entity, Invariant, Not, Set, Spec
    from analint.example_trials import deletion_trial
    from analint.mutation_smt import DeletionComparison, Unsupported

    class Gate(Entity):
        ready: bool = True

    action = Action(
        id="gate", pre=[Gate.ready], effect=[Set(Gate.ready, True)], explore_pre=[Not(True)]
    )
    spec = Spec(id="s", name="S", actions=[action], explore_states=[Not(True)])
    roots = [{Gate: Gate()}]
    solved = DeletionComparison(spec, roots, action, float("inf"))
    assert not solved.never_accepted
    assert solved.compare(deletion_trial(action, "pre", 0).variant) == "different"

    on = Invariant(Gate.ready, id="on")
    off = Invariant(Not(Gate.ready), id="off")
    with pytest.raises(Unsupported, match="inconsistent"):
        DeletionComparison(
            spec.model_copy(update={"invariants": [on, off]}), roots, action, float("inf")
        )
    solved = DeletionComparison(
        spec.model_copy(update={"invariants": [off]}), roots, action, float("inf")
    )
    assert solved.never_accepted


def test_joint_deletion_preserves_original_indices_and_shared_guards():
    from analint import Action, And, Entity
    from analint.deletion_comparison import _joint_variant

    class Gate(Entity):
        level: int = 0

    first, second, third, fourth = (Gate.level > i for i in range(4))
    shared = And(first, second, third, fourth)
    action = Action(id="gate", pre=[And(shared, first), second, third])
    variant = _joint_variant(
        action,
        [
            {"index": 0, "path": "exprs.0.exprs.0"},
            {"index": 0, "path": "exprs.0.exprs.2"},
            {"index": 1},
        ],
        float("inf"),
    )
    remaining = variant.pre[0].exprs[0].exprs
    assert len(remaining) == 2 and remaining[0] is second and remaining[1] is fourth
    assert variant.pre[0].exprs[1] is first and variant.pre[1] is third
    assert action.pre[0].exprs[0] is shared and len(shared.exprs) == 4
    assert action.pre[1] is second and action.pre[2] is third


@pytest.mark.parametrize("reason", ["solver", "roots", "unsupported"])
def test_deletion_comparison_unknown(tmp_path, monkeypatch, reason):
    from analint import deletion_comparison

    source = MODEL.replace("queries=[goal]", "queries=[]")
    if reason == "unsupported":
        pytest.importorskip("z3")
        source = source.replace("eligible: bool = False", "eligible: float = 1.0")
        source = source.replace("Approval.eligible]", "Approval.eligible > 0.0]")
        source = source.replace("eligible=True", "eligible=1.0")
    path, _ = baseline(tmp_path, source.replace("pre=[", "pre=[True, "))
    path.write_text(source)
    if reason == "solver":
        monkeypatch.setattr(deletion_comparison, "_load_solver", lambda: None)
    if reason == "roots":
        monkeypatch.setattr(deletion_comparison, "_load_solver", lambda: pytest.fail)
        monkeypatch.setattr(
            deletion_comparison,
            "build_canonical_initials",
            lambda spec: (None, "no complete inputs"),
        )
    result = validate(path, base="HEAD", full=True)
    comparison = result.change_review["deletion_comparison"]
    (row,) = comparison["rows"]
    assert row["actionable"] and row["status"] == "unknown"
    assert {"solver": "Z3", "roots": "no complete inputs", "unsupported": "declared type"}[
        reason
    ] in row["reason"]
    assert not comparison["pending"] and comparison["status"] == "completed"


def test_ordinary_and_base_checks_skip_full_review_work(tmp_path, monkeypatch):
    from analint import (
        deletion_comparison,
        example_trials,
        guard_restorations,
        property_trials,
        restoration_comparison,
        source_refs,
    )
    from analint.validator import engine

    def unexpected(*args, **kwargs):
        pytest.fail("Only a full review should run this stage")

    for module, names in (
        (source_refs, ("review_changes",)),
        (example_trials, ("prepare_example_trials", "replay_example_trials")),
        (property_trials, ("record_property_baseline", "replay_property_trials")),
        (
            guard_restorations,
            (
                "prepare_restorations",
                "replay_restoration_examples",
                "replay_restoration_properties",
            ),
        ),
        (deletion_comparison, ("compare_deletions",)),
        (restoration_comparison, ("compare_restorations",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, unexpected)

    collect_firings = engine.collect_firings

    def without_review_scope(scope):
        assert scope is None, "Ordinary checks must not collect per-action review evidence"
        return collect_firings(scope)

    monkeypatch.setattr(engine, "collect_firings", without_review_scope)

    source = (
        MODEL.replace("Action, Entity, Reachable", "Action, Entity, AlwaysHolds, Implies")
        .replace(
            "Reachable(Approval.approved == True,",
            "AlwaysHolds(Implies(Approval.approved, Approval.eligible),",
        )
        .replace(
            "example = Scenario",
            "blocked = Action(pre=[Approval.eligible == False], "
            "effect=[Set(Approval.approved, True)])\nexample = Scenario",
        )
        .replace("actions=[approve]", "actions=[approve, blocked]")
    )
    path, commit = baseline(tmp_path, source)
    path.write_text(source.replace("pre=[Approval.eligible], ", ""))

    plain = validate(path)
    focused = validate(path, base=commit)
    assert plain.verdict == focused.verdict == "PASS"
    assert plain.change_review is focused.change_review is None
    assert focused.never_fired_scope == {"base": commit, "actions": ["approve"]}
    (plain_query,) = plain.query_results
    (focused_query,) = focused.query_results
    assert not plain_query.exact_firings and not focused_query.exact_firings
    assert plain_query.never_fired == {"query:goal": ["blocked"]}
    assert focused_query.never_fired == {}
    assert focused_query.never_fired_outside_scope == plain_query.never_fired


def test_deletion_comparison_only_loads_solver_for_full_review_misses(tmp_path, monkeypatch):
    from analint import deletion_comparison

    def unexpected():
        pytest.fail("No deletion comparison should load the solver")

    monkeypatch.setattr(deletion_comparison, "_load_solver", unexpected)
    path, _ = baseline(tmp_path)
    assert validate(path).change_review is None
    assert validate(path, base="HEAD").change_review is None
    assert not validate(path, base="HEAD", full=True).change_review["deletion_comparison"]["rows"]
    fresh = tmp_path / "edited"
    fresh.mkdir()
    path, _ = baseline(fresh)
    path.write_text(NO_GUARD)
    review = validate(path, base="HEAD", full=True).change_review
    assert review["example_trials"]["rows"][0]["status"] == "detected"
    assert not review["deletion_comparison"]["rows"]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timers")
@pytest.mark.parametrize("stop", ["restoration", "occurrence", "joint", "local"])
def test_deletion_comparison_preserves_partial_evidence(tmp_path, monkeypatch, stop):
    from analint import deletion_comparison, guard_restorations
    from analint.validator.run_budget import current_budget, run_bounded

    source = MODEL.replace("queries=[goal]", "queries=[]").replace(
        "pre=[Approval.eligible]", "pre=[Approval.eligible, Approval.eligible]"
    )
    source = source.replace("then=[Approval.approved == True]", "then=[]")
    old = MODEL.replace("Approval.eligible],", "Approval.approved],").replace(
        "Set(Approval.approved, True)", "Set(Approval.approved, False)"
    )
    old = old.replace("then=[Approval.approved == True]", "then=[]").replace(
        "queries=[goal]", "queries=[]"
    )
    path, _ = baseline(tmp_path, old)
    path.write_text(source)
    restore = guard_restorations.replay_restoration_properties
    seen = []

    def properties(*args, **kwargs):
        restore(*args, **kwargs)
        seen.append(args[2])
        if stop == "restoration" and args[2] == "effect":
            current_budget.get().expired = True
            current_budget.get().poll()

    class Solver:
        never_accepted = False

        def __init__(self, spec, roots, action, deadline):
            assert seen == ["pre", "effect"]
            assert deadline == current_budget.get().until

        def compare(self, variant):
            pending = current_budget.get()
            if stop == "occurrence" and pending.location.endswith(".pre.1"):
                pending.expired = True
            if not variant.pre:
                if stop == "joint":
                    pending.expired = True
                if stop == "local":
                    raise TimeoutError
            return "same_transition" if variant.effect else "different"

    monkeypatch.setattr(guard_restorations, "replay_restoration_properties", properties)
    monkeypatch.setattr(deletion_comparison, "_load_solver", lambda: Solver)
    result = run_bounded(lambda: validate(path, base="HEAD", full=True, fast=False), 3, None)
    review = result.change_review
    comparison = review["deletion_comparison"]
    assert review["example_trials"]["status"] == "completed"
    assert review["rule_deletions"]["status"] == "completed"
    assert len(review["rule_deletions"]["missed"]) == 3
    assert not review["guard_restorations"]["pending"]
    assert not review["effect_restorations"]["pending"]
    assert review["guard_restorations"]["rows"]
    assert review["effect_restorations"]["rows"]
    assert all(row["actionable"] for row in comparison["rows"])
    expected = {
        "restoration": (["pending"] * 3, 3, 0),
        "occurrence": (["same_transition", "pending", "pending"], 2, 0),
        "joint": (["same_transition", "same_transition", "different"], 0, 1),
        "local": (["same_transition", "same_transition", "different"], 0, 0),
    }
    assert (
        [r["status"] for r in comparison["rows"]],
        comparison["pending"],
        comparison["pending_groups"],
    ) == expected[stop]
    if stop == "local":
        assert comparison["status"] == "completed"
        assert not result.interruption
        (group,) = comparison["groups"]
        assert group["status"] == "unknown" and "time limit" in group["reason"]
    else:
        assert comparison["status"] == "interrupted"
        assert result.interruption
        if stop != "restoration":
            assert result.interruption["stage"] == "deletion_comparison"
            assert result.interruption["location"] == (
                "action:approve.pre.1"
                if stop == "occurrence"
                else "action:approve (joint guard deletions)"
            )


@pytest.mark.parametrize("with_solver", [False, True])
def test_compare_restored_last_guard_without_deletion_misses(tmp_path, monkeypatch, with_solver):
    from analint import deletion_comparison, restoration_comparison

    def unexpected():
        pytest.fail("No deletion comparison should load the solver")

    monkeypatch.setattr(deletion_comparison, "_load_solver", unexpected)
    if with_solver:
        pytest.importorskip("z3")
    else:
        monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: None)
    path, _ = baseline(tmp_path, MODEL + '\nraise RuntimeError("Historical source executed")\n')
    path.write_text(NO_GUARD)
    result = validate(path, base="HEAD", full=True, fast=False)
    review = result.change_review
    (raw,) = review["guard_restorations"]["rows"]
    assert raw["status"] == raw["example_status"] == "missed"
    assert raw["property_status"] == "passed" and raw["after"] is None
    assert raw["before"]["expression"] == "Approval.eligible"
    assert not review["rule_deletions"]["missed"] and not review["deletion_comparison"]["rows"]
    assert review["open_reasons"]["changed_action_rules"] and result.verdict == "INCONCLUSIVE"
    decision = {"component": "pre", "row_index": 0, "action_id": "approve"}
    decision.update(
        {"status": "current_only", "never_accepted": False}
        if with_solver
        else {"status": "unknown", "reason": "Optional Z3 solver is unavailable"}
    )
    comparison = {"status": "completed", "rows": [decision], "pending": 0}
    assert review["restoration_comparison"] == comparison
    for args in ((), ("--compact",)):
        report = json.loads(check(path, "--base", "HEAD", "--full", "-f", "json", *args, code=4))
        assert report["change_review"]["restoration_comparison"] == comparison
        assert report["change_review"]["guard_restorations"] == review["guard_restorations"]
    terminal = " ".join(check(path, "--base", "HEAD", "--full", code=4).split())
    assert "approve pre[0] (spec.py:approve, base line 8)" in terminal
    assert ("current only" if with_solver else "Optional Z3 solver is unavailable") in terminal
    assert json.loads(check(path, "--base", "HEAD", "-f", "json"))["verdict"] == "PASS"


@pytest.mark.parametrize(
    ("current", "blocked", "expected"),
    [
        ("Person.age >= 16", False, "current_only"),
        ("Person.age >= 19", False, "restored_only"),
        ("Person.age > 17", False, "same_transition"),
        ("Person.age >= 16", True, "same_transition"),
    ],
)
def test_compare_restored_threshold(tmp_path, current, blocked, expected):
    original = AGE_MODEL
    if blocked:
        original = original.replace("Person.age >= 18]", "Person.age >= 18, Person.age < 0]")
        original = original.replace(
            "given=[Person(age=20)])", "given=[Person(age=20)], expected=Expect.FAIL)"
        )
    path, _ = baseline(tmp_path, original)
    path.write_text(original.replace("Person.age >= 18", current))
    review = validate(path, base="HEAD", full=True, fast=False).change_review
    (decision,) = review["restoration_comparison"]["rows"]
    assert review["guard_restorations"]["rows"][decision["row_index"]]["status"] == "missed"
    pytest.importorskip("z3")
    assert decision["status"] == expected
    assert decision["never_accepted"] is blocked


def test_compare_restored_final_effect_with_terminal_lock(tmp_path):
    old = """
from enum import Enum
from analint import Action, Entity, Field, Lifecycle, Scenario, Set, Spec

class Status(Enum):
    OPEN = 1
    CLOSED = 2

class Account(Entity):
    fee: int = Field(5, values=[5])
    status: Status = Lifecycle(Status.OPEN, {Status.OPEN: [Status.CLOSED]}, [Status.CLOSED])

charge = Action(effect=[Set(Account.fee, 5)])
example = Scenario(action=charge, given=[Account()])
spec = Spec(id="fee", name="Fee", entities=[Account], actions=[charge], scenarios=[example])
"""
    path, _ = baseline(tmp_path, old)
    path.write_text(old.replace("Action(effect=[Set(Account.fee, 5)])", "Action()"))
    review = validate(path, base="HEAD", full=True, fast=False).change_review
    (raw,) = review["effect_restorations"]["rows"]
    assert raw["status"] == "missed" and raw["after"] is None
    (decision,) = review["restoration_comparison"]["rows"]
    pytest.importorskip("z3")
    # The restored effect cannot change fee, but touching Account adds the lock.
    assert decision == {
        "component": "effect",
        "row_index": 0,
        "action_id": "charge",
        "status": "current_only",
        "never_accepted": False,
    }


def test_compare_changed_effect_outputs(tmp_path):
    path, _ = baseline(tmp_path, FEE_RESTORATION_MODEL)
    path.write_text(FEE_RESTORATION_MODEL.replace("Account.fee, 5", "Account.fee, 7"))
    review = validate(path, base="HEAD", full=True, fast=False).change_review
    (decision,) = review["restoration_comparison"]["rows"]
    assert decision["component"] == "effect"
    assert review["effect_restorations"]["rows"][decision["row_index"]]["status"] == "missed"
    pytest.importorskip("z3")
    assert decision["status"] == "both_directions"


def test_restoration_comparison_skips_detected_rows(tmp_path, monkeypatch):
    from analint import restoration_comparison

    def unexpected():
        pytest.fail("A detected restoration should not load the solver")

    monkeypatch.setattr(restoration_comparison, "_load_solver", unexpected)
    path, _ = baseline(tmp_path, FEE_RESTORATION_MODEL)
    path.write_text(
        FEE_RESTORATION_MODEL.replace("Account.fee, 5", "Account.fee, 7").replace(
            "Account.fee > 0", "Account.fee == 7"
        )
    )
    review = validate(path, base="HEAD", full=True, fast=False).change_review
    (raw,) = review["effect_restorations"]["rows"]
    assert raw["status"] == "detected" and raw["first_failure"]["id"] == "example"
    assert review["restoration_comparison"] == {"status": "completed", "rows": [], "pending": 0}


@pytest.mark.parametrize("stop", ["none", "local", "deadline"])
def test_compare_repeated_and_shared_restoration_rows(tmp_path, monkeypatch, stop):
    from analint import restoration_comparison
    from analint.validator.run_budget import current_budget, run_bounded

    if stop == "deadline" and not hasattr(signal, "setitimer"):
        pytest.skip("POSIX timers")
    old = NAMED_AGE_MODEL.replace(
        "eligible = Person.age >= 18", "eligible = And(Person.allowed, Person.age >= 18)"
    ).replace("pre=[eligible]", "pre=[eligible, eligible]")
    old = old.replace(
        "spec = Spec",
        "review = Action(pre=[eligible, Person.age >= 20])\n"
        "other = Scenario(action=review, given=[Person(age=20)])\nspec = Spec",
    ).replace(
        "actions=[approve], scenarios=[adult, child]",
        "actions=[approve, review], scenarios=[adult, child, other]",
    )
    path, _ = baseline(tmp_path, old)
    path.write_text(old.replace(">= 18", ">= 16"))
    calls = []

    def compare(spec, roots, trial, deadline):
        calls.append((trial.action.id, trial.index, trial.path, deadline))
        assert trial.variant.pre[trial.index].exprs[1].right == 18
        assert trial.action.pre[trial.index].exprs[1].right == 16
        if trial.action.id == "approve" and trial.index == 1:
            if stop == "deadline":
                assert deadline == current_budget.get().until
                current_budget.get().expired = True
            if stop in ("deadline", "local"):
                raise TimeoutError
        return {
            "status": "current_only" if trial.action.id == "approve" else "same_transition",
            "never_accepted": False,
        }

    monkeypatch.setattr(restoration_comparison, "_load_solver", lambda: compare)

    def run():
        return validate(path, base="HEAD", full=True, fast=False)

    result = run_bounded(run, 4, None) if stop == "deadline" else run()
    review = result.change_review
    raw = review["guard_restorations"]["rows"]
    assert [(row["action_id"], row["before"]["index"], row["before"]["path"]) for row in raw] == [
        ("approve", 0, "exprs.1"),
        ("approve", 1, "exprs.1"),
        ("review", 0, "exprs.1"),
    ]
    assert all(row["status"] == "missed" for row in raw)
    expected_calls = [("approve", 0, "exprs.1"), ("approve", 1, "exprs.1")]
    if stop != "deadline":
        expected_calls.append(("review", 0, "exprs.1"))
    assert [call[:3] for call in calls] == expected_calls
    assert calls[0][3] == calls[1][3]
    comparison = review["restoration_comparison"]
    rows = comparison["rows"]
    assert [(row["component"], row["row_index"], row["action_id"]) for row in rows] == [
        ("pre", index, source["action_id"]) for index, source in enumerate(raw)
    ]
    assert [row["status"] for row in rows] == {
        "none": ["current_only", "current_only", "same_transition"],
        "local": ["current_only", "unknown", "same_transition"],
        "deadline": ["current_only", "pending", "pending"],
    }[stop]
    if stop == "deadline":
        assert comparison["pending"] == 2 and comparison["status"] == "interrupted"
        assert result.interruption["stage"] == "restoration_comparison"
        assert result.interruption["location"] == "action:approve pre restoration row 1"
    else:
        assert comparison["pending"] == 0 and not result.interruption
        if stop == "local":
            assert "time limit" in rows[1]["reason"]
