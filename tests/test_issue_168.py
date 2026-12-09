from analint import Action, Add, Entity, Field, Reachable, Set, Spec
from analint.backends.fast import graph, native
from analint.backends.fast.check import FastRun
from analint.validator.engine import validate_spec


def test_different_queries_share_equivalent_graph_inputs(monkeypatch):
    class Counter(Entity):
        value: int = Field(0, ge=0, le=2)

    class Options(Entity):
        verbose: bool = False

    spec = Spec(
        id="shared",
        name="Shared verification",
        entities=[Counter, Options],
        actions=[
            Action(id="tick", pre=[Counter.value < 2], effect=[Add(Counter.value, 1)]),
            Action(id="reset", pre=[Counter.value == 2], effect=[Set(Counter.value, 0)]),
        ],
        queries=[
            Reachable(Counter.value == 2, id="first", given=[Counter(), Options()]),
            Reachable(Counter.value == 2, id="second", given=[Counter(), Options(verbose=True)]),
            Reachable(Counter.value == 2, id="third", given=[Counter(value=1), Options()]),
        ],
    )
    builds = []
    lowerings = []
    compilations = []
    original_init = graph.Graph.__init__
    original_updates = graph._updates
    original_compile = graph.Graph._compile
    inputs = FastRun._graph_inputs

    def build(self, library, spec, roots, *args, **kwargs):
        builds.append(roots[0][Counter].value)
        original_init(self, library, spec, roots, *args, **kwargs)

    def lower(action):
        lowerings.append(action.id)
        return original_updates(action)

    def compile_rule(self, rule):
        compilations.append(rule.action.id)
        return original_compile(self, rule)

    def cold_inputs(self, analysis, piece, roots):
        _, projected, numbers = inputs(self, analysis, piece, roots)
        return (piece.key, analysis.roots_key(roots)), projected, numbers

    def decisions(result):
        return result.verdict, [
            (query.status, query.states_explored, query.backend, query.trace)
            for query in result.query_results
        ]

    monkeypatch.setattr(graph.Graph, "__init__", build)
    monkeypatch.setattr(graph, "_updates", lower)
    monkeypatch.setattr(graph.Graph, "_compile", compile_rule)
    shared = validate_spec(spec, fast=True)
    assert builds == [0, 1]
    assert lowerings == ["tick", "reset"]
    assert compilations == ["tick", "reset"]

    builds.clear()
    monkeypatch.setattr(FastRun, "_graph_inputs", cold_inputs)
    monkeypatch.setattr(graph.Graph, "_import", lambda self, rule, *_: compile_rule(self, rule))
    cold = validate_spec(spec, fast=True)
    assert builds == [0, 0, 1]
    assert decisions(shared) == decisions(cold)
    assert [query.states_explored for query in shared.query_results] == [3, 3, 3]
    assert all(query.backend == "bdd" for query in shared.query_results)


def test_native_import_reorders_current_and_future_bits():
    library = native.load()
    source = native.BDD(library, 2)
    relation = source.both(source.var(0) ^ 1, source.var(3))

    target = native.BDD(library, 3)
    destination_levels = source.level_map({0: 2, 1: 0})
    actual = target.import_refs(source, destination_levels, 0, [relation, relation ^ 1])
    expected = target.both(target.var(4) ^ 1, target.var(1))
    assert actual == [expected, expected ^ 1]
