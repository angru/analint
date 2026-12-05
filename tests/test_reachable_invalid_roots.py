"""Invariant-violating roots expand normally and report under their invariant."""

import json
import zlib

import pytest

from analint import Action, Entity, Event, Initial, Invariant, Not, Reachable, Set, Spec
from analint.reporter.base import Code
from analint.validator.engine import validate, validate_spec


def model(source, legal_missing=False, single=False, matching=False):
    class Box(Entity):
        allowed: bool = True
        enabled: bool = True
        done: bool = False

    finish = Action(id="finish", pre=[Box.allowed, Box.enabled], effect=[Set(Box.done, True)])
    legal = Invariant(Box.allowed, id="legal")
    query = Reachable(Box.done, id="done")
    spec = Spec(id="roots", name="Roots", actions=[finish], invariants=[legal], queries=[query])
    roots = [[Box(allowed=False, done=matching)]]
    if not single:
        roots.append([Box()])
    if legal_missing:
        roots.append([Box(enabled=False)])
    if source in ("canonical", "initial"):
        relation = (
            Initial(given=roots[0])
            if single
            else Initial(
                vary=[Box.allowed, Box.enabled] if legal_missing else [Box.allowed],
                given=[Box(done=matching)],
            )
        )
        if source == "canonical":
            spec.initial = relation
        else:
            query.initial = relation
    else:
        query.given_any = roots
    return spec, query, Box


@pytest.mark.parametrize("matching", [False, True])
@pytest.mark.parametrize("source", ["canonical", "initial", "given_any"])
@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_violating_root_uses_transition_reachability_and_cache(
    source, sliced, selected, tmp_path, monkeypatch, matching
):
    spec, _, _ = model(source, matching=matching)
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(tmp_path / "cache"))
    statuses = []
    for cache in [False, True, True]:
        result = validate_spec(
            spec, sliced=sliced, checks=["done"] if selected else None, cache=cache
        )
        [qr] = result.query_results
        if matching:
            assert qr.status == "PASS"
            assert any(f.code == Code.WITNESS for f in qr.findings)
        else:
            assert qr.status == "FAIL"
            assert any(f.code == Code.NOT_REACHABLE for f in qr.findings)
        if not selected:
            assert result.verdict == "FAIL"
            assert any(f.code == Code.INVARIANT_VIOLATED for f in result.exploration_findings)
        statuses.append((qr.status, [(f.code, f.message) for f in qr.findings]))
    assert statuses[0] == statuses[1] == statuses[2]


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_root_numbering_identifies_missing_root(sliced, selected):
    spec, _, _ = model("given_any", legal_missing=True)
    result = validate_spec(spec, sliced=sliced, checks=["done"] if selected else None)
    assert result.verdict == "FAIL"
    qr = result.query_results[0]
    assert any(f.code == Code.NOT_REACHABLE and "init #1" in f.message for f in qr.findings)


@pytest.mark.parametrize("sliced", [False, True])
def test_projection_expands_violating_roots_when_action_allows_it(sliced):
    spec, query, box = model("given_any")
    spec.actions[0].pre = [Not(Not(box.enabled))]  # allowed is outside done's slice
    query.given_any += [query.given_any[0], query.given_any[1]]
    result = validate_spec(spec, sliced=sliced, checks=["done"])
    assert result.verdict == "PASS"
    assert result.query_results[0].status == "PASS"


def test_tlc_expands_every_root_including_violating_ones(monkeypatch):
    from analint.backends.tlc import TlcResult
    from analint.reporter.base import QueryResult
    from analint.validator import tlc_fallback
    from analint.validator.explorer import resolve_query_initials

    monkeypatch.setattr(tlc_fallback, "find_tlc", lambda: ("java", "test.jar"))
    calls = []

    def run(export, **kwargs):
        calls.append(export)
        return TlcResult("ok", distinct_states=1)

    monkeypatch.setattr(tlc_fallback, "run_tlc", run)
    spec, query, _ = model("given_any")
    roots, _ = resolve_query_initials(query, spec)
    result = QueryResult(query_id=query.id, kind="Reachable", status="INCONCLUSIVE")
    tlc_fallback._decide_query(spec, result, query, None, None, roots, None)
    assert len(calls) == 1
    assert result.status == "FAIL" and result.backend == "tlc"
    assert any(f.code == Code.NOT_REACHABLE and "init #1" in f.message for f in result.findings)


@pytest.fixture
def entry(tmp_path):
    path = tmp_path / "spec.py"
    path.write_text("""from analint import Action, Entity, Initial, Invariant, Reachable, Set, Spec
class Box(Entity):
    allowed: bool = True
    done: bool = False
finish = Action(effect=[Set(Box.done, True)])
legal = Invariant(Box.allowed)
done = Reachable(Box.done)
spec = Spec(id="roots", name="Roots", actions=[finish], invariants=[legal],
            queries=[done], initial=Initial(vary=[Box.allowed]))
""")
    return path


@pytest.mark.parametrize("damage", [None, "missing", "not_a_root"])
def test_disk_cache_retains_root_numbers_and_rejects_invalid_metadata(
    entry, tmp_path, monkeypatch, damage
):
    from analint.validator import explorer

    directory = tmp_path / "cache"
    monkeypatch.setenv("ANALINT_CACHE_DIR", str(directory))

    def report():
        result = validate(entry, cache=True)
        return (
            result.verdict,
            result.query_results[0].status,
            [(f.code, f.message) for f in result.invariant_results[0].findings],
        )

    cold = report()
    paths = list(directory.glob("*.json.z"))
    assert paths
    if damage:
        for path in paths:
            data = json.loads(zlib.decompress(path.read_bytes()))
            if damage == "missing":
                del data["roots"]
            else:
                data["roots"] = [[-1, 1]]
            path.write_bytes(zlib.compress(json.dumps(data).encode()))
    calls = []
    explore_fn = explorer._explore

    def record(*args, **kwargs):
        calls.append(1)
        return explore_fn(*args, **kwargs)

    monkeypatch.setattr(explorer, "_explore", record)
    assert report() == cold
    assert bool(calls) == bool(damage)


def test_invariant_evaluation_error_does_not_block_query():
    spec, _, box = model("given_any", single=True)
    spec.actions[0].pre = []
    spec.invariants[0].expression = box.allowed < "wrong type"
    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert result.query_results[0].status == "PASS"
    assert result.invariant_results[0].status == "FAIL"
    assert any(f.code == Code.INVARIANT_EVALUATION_ERROR for f in result.exploration_findings)


def test_matching_violating_root_predicate_errors_still_fail_query():
    spec, query, box = model("given_any", single=True, matching=True)
    query.predicate = box.done < "wrong type"
    result = validate_spec(spec)
    assert result.verdict == "FAIL"
    assert any(f.code == Code.QUERY_EVALUATION_ERROR for f in result.query_results[0].findings)


@pytest.mark.parametrize("predicate", ["error", "missing", "unknown"])
def test_root_local_predicate_errors_still_surface(predicate):
    from analint.validator.explorer import _eval_reachable, explore, resolve_query_initials

    spec, query, box = model("given_any", single=True, matching=False)
    roots, _ = resolve_query_initials(query, spec)
    graph = explore(spec, roots, 100)
    if predicate == "error":
        query.predicate = box.done < "wrong type"
        expected = Code.QUERY_EVALUATION_ERROR
    elif predicate == "missing":

        class Payload(Event):
            ready: bool = True

        query.predicate = Payload.ready == True  # noqa: E712 - symbolic DSL comparison
        expected = Code.QUERY_VACUOUS
    else:
        query.predicate = object()
        expected = Code.QUERY_EVALUATION_ERROR

    qr = _eval_reachable(query, query.id, graph, True)
    assert qr.status == "FAIL"
    assert any(f.code == expected for f in qr.findings)
