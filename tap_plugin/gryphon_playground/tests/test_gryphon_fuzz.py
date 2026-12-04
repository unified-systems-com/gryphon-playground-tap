"""Differential property fuzzer test (Phase 1, the capstone rung).

Seedable random GRIFT graph + random valid query over the model oracle's modeled
surface → executor vs oracle, asserting they agree on identity / row sets. The
oracle (`gridkin/model_oracle.py`) is the differential harness; `gridkin/fuzz.py`
is the generator that turns it into a property fuzzer. See
`plugins/gryphon_playground/specs/spec-gridkin-v0.md` (`req-gridkin-property-fuzz`).

DB-backed and per-graph isolated like `test_gridkin.py`: each parametrized item
seeds one generated graph into a fresh test database, then runs its whole batch
of read-only queries against that single seed (many differentials per truncation
— seeding is the hot spot, queries are cheap).

Bounded and env-tunable so it does not balloon the already-slow gate. For a
longer soak, raise the graph count / batch size or roll the seed:

    GRYPHON_FUZZ_SEED=... GRYPHON_FUZZ_GRAPHS=500 GRYPHON_FUZZ_QUERIES=25 \
        pytest plugins/gryphon_playground/tests/test_gryphon_fuzz.py

A divergence prints the seed + emitted GRIFT + query + both results; the case is
replayable from `random.Random(<graph_seed>)` alone.
"""

from __future__ import annotations

import os
import re

import pytest
from tap_plugin.gryphon_playground.gridkin import fuzz

from tap_grid.grift.upgrade import build_header


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


# Committed defaults: 12 graphs × 15 queries = 180 differentials from 12 DB seeds.
_SEED = _env_int("GRYPHON_FUZZ_SEED", 1729)
_N_GRAPHS = _env_int("GRYPHON_FUZZ_GRAPHS", 12)
_QUERIES_PER_GRAPH = _env_int("GRYPHON_FUZZ_QUERIES", 15)

_CASES = fuzz.build_cases(_SEED, _N_GRAPHS, _QUERIES_PER_GRAPH)


@pytest.mark.django_db(transaction=True, databases=["default", "search_readonly"])
@pytest.mark.parametrize("case", _CASES, ids=[c.case_id for c in _CASES])
def test_fuzz_executor_matches_oracle(case: fuzz.Case) -> None:
    """Every generated query's executor answer must match the independent oracle.

    A `diverge` or `rejected` outcome fails loudly with a fully replayable report.
    `unmodeled` outcomes are honest skips (never fake greens), but a per-case
    floor fails if the generator drifts so far off the oracle's modeled surface
    that most queries stop being asserted — a vacuous-coverage tripwire, the
    sibling of the metamorphic eligibility floor.
    """
    fuzz.seed_document(case.document)
    outcomes = [fuzz.run_query(case.document, q) for q in case.queries]

    failures = [o for o in outcomes if o.status in ("diverge", "rejected", "crashed")]
    assert not failures, "".join(fuzz.render_failure(case, o) for o in failures)

    # The RETURN-refusal lane over the same seeded graph (tap#1558, tap#1565): union row
    # projections, ORDER BY / LIMIT over a union, non-projectable RETURN paths, and the union
    # graph that is their remedy. The main generator never emitted these shapes and the oracle
    # skipped them. Every one is MODELED — a refusal the spec requires, or a graph — so every
    # one must agree: the executor refusing with the spec's phrase, or answering the same graph.
    # Its own RNG stream, so `case.queries` (and the campaign's bands) are unchanged.
    refusals = [fuzz.run_query(case.document, q) for q in fuzz.return_refusal_queries(case.graph_seed, case.nodes)]
    not_agreed = [o for o in refusals if o.status != "agree"]
    assert not not_agreed, "".join(fuzz.render_failure(case, o) for o in not_agreed)

    asserted = sum(1 for o in outcomes if o.status == "agree")
    floor = max(1, len(case.queries) // 2)
    assert asserted >= floor, (
        f"fuzz coverage collapsed for {case.case_id}: only {asserted}/{len(case.queries)} "
        f"queries were asserted (the rest hit OracleUnmodeled) — the generator has drifted "
        f"off the oracle's modeled surface. Unmodeled samples: "
        f"{[o.detail for o in outcomes if o.status == 'unmodeled'][:3]}"
    )


def test_fuzz_corpus_is_non_trivial() -> None:
    """Guard the generator itself: cases must carry queries to differentiate."""
    assert len(_CASES) >= 1
    assert all(len(c.queries) >= 1 for c in _CASES)
    assert sum(len(c.queries) for c in _CASES) >= 30
    queries = [query for case in _CASES for query in case.queries]
    assert any(query.startswith('MATCH (n) WHERE n.dimensions["tap.playground"]') for query in queries)
    assert any('.dimensions["tap.playground"]' in query and not query.startswith("MATCH (n)") for query in queries)


@pytest.mark.parametrize("seed", range(12))
def test_generated_duplicate_maps_are_refused(seed: int) -> None:
    """Invalid-key grammar is a rejection lane, never an oracle differential."""
    from tap_grid.gryphon.parser import GryphonParseError, parse_gryphon

    queries = fuzz.duplicate_inline_rejection_queries(seed)
    assert len(queries) == 9
    for query in queries:
        with pytest.raises(GryphonParseError, match="Duplicate inline property key"):
            parse_gryphon(query)


@pytest.mark.parametrize("seed", range(12))
def test_generated_mixed_returns_are_refused(seed: int) -> None:
    """A RETURN mixing a bare variable with field paths or aggregates is refused at parse (tap#1562).

    Parse-time, so a rejection lane like the duplicate maps rather than a differential: every
    shape (type scan with LIMIT / ORDER BY / WHERE, labelless scan, one and two hops,
    aggregates, OPTIONAL MATCH, a union, a path variable) must be refused with its phrase.
    """
    from tap_grid.gryphon.parser import GryphonParseError, parse_gryphon

    cases = fuzz.mixed_return_rejection_queries(seed)
    assert len(cases) == 11
    for query, phrase in cases:
        with pytest.raises(GryphonParseError, match=re.escape(phrase)):
            parse_gryphon(query)


def test_return_refusal_lanes_leave_the_case_stream_alone() -> None:
    """The refusal lanes draw from their own streams: a committed seed still replays the same batch."""
    before = fuzz.build_cases(_SEED, 2, 5)
    for case in before:
        fuzz.return_refusal_queries(case.graph_seed, case.nodes)
        fuzz.mixed_return_rejection_queries(case.graph_seed)
    after = fuzz.build_cases(_SEED, 2, 5)
    assert [c.queries for c in before] == [c.queries for c in after]
    assert [c.document for c in before] == [c.document for c in after]


@pytest.mark.django_db
def test_seed_document_writes_the_grids_format_1_header() -> None:
    """The generator writes no header (it runs with no database); seeding stamps core's format "1" one."""
    case = fuzz.build_cases(_SEED, 1, 0)[0]
    assert case.document["metadata"] == {}
    fuzz.seed_document(case.document)
    header = case.document["metadata"]
    assert header["grift_version"] == "1"
    assert header == build_header(case.document)
    assert {"batch", "grid_fixtures__node"} <= set(header["type_versions"])
