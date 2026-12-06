import json
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from analint import Action, Add, Entity, Field, NoDeadEnd, Reachable, Spec, Unreachable
from analint.backends.tla import ExportError, Target, export_tla
from analint.cli import app
from analint.reporter.base import Code, QueryStatus, Severity, Verdict
from analint.validator.engine import validate_spec


class Meter(Entity):
    v: int = Field(0, ge=0, le=3)
    hits: int = 0

    def __copy__(self):
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        new.__dict__["hits"] = self.hits + 1
        return new


class CopyCounter:
    def __copy__(self):
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        new.__dict__["hits"] += 1
        return new


class MeterWithTouch(CopyCounter, Entity):
    v: int = Field(0, ge=0, le=3)
    w: int = Field(0, ge=0, le=1)
    hits: int = 0


@pytest.mark.parametrize(
    ("sliced", "fast", "tlc"),
    [
        (True, False, False),
        (False, False, False),
        (True, True, False),
        (True, False, True),
        (False, False, True),
    ],
    ids=["sliced", "whole", "fast", "tlc-sliced", "tlc-whole"],
)
@pytest.mark.parametrize("with_touch", [False, True], ids=["limit", "no-dead-end"])
def test_copy_cannot_change_exploration_limit_inputs(sliced, fast, tlc, with_touch):
    if with_touch:
        entity = MeterWithTouch
        spec = Spec(
            id="touch",
            name="Copy outside the property slice",
            actions=[
                Action(id="bump", pre=[entity.v < 2], effect=[Add(entity.v, 1)]),
                Action(id="touch", pre=[entity.w < 1], effect=[Add(entity.w, 1)]),
            ],
            queries=[NoDeadEnd(entity.v == 2, id="recover")],
            explore_states=[entity.hits <= 2],
        )
    else:
        entity = Meter
        spec = Spec(
            id="copy",
            name="Copy changes a field read by the limit",
            actions=[Action(id="bump", pre=[entity.v < 3], effect=[Add(entity.v, 1)])],
            queries=[
                Reachable(entity.v == 2, id="reach2"),
                Unreachable(entity.v == 2, id="never2"),
                Reachable(entity.v == 1, id="reach1"),
            ],
            explore_states=[entity.hits <= 1],
        )
    result = validate_spec(spec, sliced=sliced, fast=fast, tlc=tlc, max_states=2)
    assert result.verdict is Verdict.FAIL
    assert not result.query_results
    [finding] = [f for f in result.structural_findings if f.severity is Severity.ERROR]
    assert finding.code is Code.ENTITY_STATE_HOOK
    assert finding.location == f"entity:{entity.__name__}"
    assert entity.__name__ in finding.message and "__copy__" in finding.message


def test_ordinary_entity_can_reach_goal():
    class Counter(Entity):
        value: int = Field(0, ge=0, le=2)

    spec = Spec(
        id="plain",
        name="Plain data",
        actions=[Action(id="inc", pre=[Counter.value < 2], effect=[Add(Counter.value, 1)])],
        queries=[Reachable(Counter.value == 2, id="reach2")],
    )
    result = validate_spec(spec)
    assert result.verdict is Verdict.PASS
    assert [query.status for query in result.query_results] == [QueryStatus.PASS]


def test_show_reports_structural_hook_error(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text(
        dedent("""\
            from analint import Entity, Reachable, Spec

            class Counter(Entity):
                n: int = 0

                def __deepcopy__(self, memo):
                    raise AssertionError("the hook must not run")

            spec = Spec(id="counter", name="Counter", queries=[Reachable(Counter.n == 0)])
            """)
    )
    result = CliRunner().invoke(app, ["show", "entity", "Counter", "-p", str(path)])
    assert result.exit_code == 1, result.output
    [finding] = json.loads(result.output)["findings"]
    assert finding["severity"] == "ERROR"
    assert finding["location"] == "entity:Counter"
    assert "__deepcopy__" in finding["message"]


def test_tla_export_refuses_custom_copy():
    spec = Spec(
        id="copy",
        name="Custom copy",
        actions=[Action(id="bump", effect=[Add(Meter.v, 1)])],
    )
    with pytest.raises(ExportError, match=r"Meter.*__copy__"):
        export_tla(spec, [{Meter: Meter()}], target=Target("always", True))
