"""Unit tests for the Gridkin runner internals.

These exercise the runner mechanics — JSON Schema validation, SQL
normalization, the coverage matrix — without a database. Full-scenario
integration is `test_gridkin.py`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from tap_plugin.gryphon_playground.gridkin import coverage, loader, stage_coverage
from tap_plugin.gryphon_playground.gridkin.loader import PLUGIN_ROOT, GridkinScenarioError, Scenario
from tap_plugin.gryphon_playground.gridkin.runner import (
    _ASSERTED_MEMBER_KEYS,
    _ENTITY_COLUMNS_SENTINEL,
    _REGISTRY_SENTINEL,
    _canonical_envelope,
    _project_member,
    _sql_mismatch_headline,
    collapse_entity_columns,
    entity_column_run,
    normalize_sql,
    redact_registry_scan,
)

from tap.jsonfiles import load_json_file, load_schema

_VALID_SCENARIO = {
    "feature": "Type scan returns every node of a type",
    "background": {"grift_fixture": "fixtures/sparse_dense.grift.json"},
    "scenarios": [
        {
            "name": "scan returns all pg_node entities",
            "covers": ["req-grid-traversal-lang-shape"],
            "inspired_by": "opencypher TCK — clauses/match (full label scan)",
            "query": "MATCH (n:grid_fixtures__node) RETURN n",
            "expected_envelope": "expected/type_scan.expected.json",
            "expected_sql_snapshot": "expected/type_scan.sql.txt",
        }
    ],
}


def _write(tmp_path: Path, name: str, document: object) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class TestNormalizeSql:
    def test_collapses_whitespace_runs(self):
        assert normalize_sql("SELECT   a,    b") == "SELECT a, b"

    def test_trims_lines_and_drops_blanks(self):
        assert normalize_sql("  SELECT a \n\n   FROM t  \n") == "SELECT a\nFROM t"

    def test_empty_input_is_empty(self):
        assert normalize_sql("   \n  \n") == ""

    def test_django_61_quoted_aliases_match_the_bare_form(self):
        # Django 6.1 quotes generated aliases; 6.0 does not. One snapshot holds for both.
        quoted = 'INNER JOIN "tap_entity" "T3" ON ("tap_edge"."from_entity_id" = "T3"."id")'
        bare = 'INNER JOIN "tap_entity" T3 ON ("tap_edge"."from_entity_id" = T3."id")'
        assert normalize_sql(quoted) == normalize_sql(bare) == bare

    def test_subquery_alias_prefixes_are_unquoted_too(self):
        # bump_prefix moves nested queries to U, V, ... then AA, AB, ...
        sql = 'SELECT "U0"."id", "AB12"."id" FROM "a" "U0" INNER JOIN "b" "AB12" ON (1=1)'
        assert normalize_sql(sql) == 'SELECT U0."id", AB12."id" FROM "a" U0 INNER JOIN "b" AB12 ON (1=1)'

    def test_a_real_identifier_shaped_like_an_alias_keeps_its_quotes(self):
        # Only alias positions are unquoted: a table "T3" after FROM/JOIN and a column x."AB12" stay quoted.
        assert normalize_sql('SELECT * FROM "T3"') == 'SELECT * FROM "T3"'
        assert normalize_sql('SELECT "x"."AB12" FROM "x"') == 'SELECT "x"."AB12" FROM "x"'
        assert normalize_sql('SELECT "T3"."AB12" FROM "t" "T3"') == 'SELECT T3."AB12" FROM "t" T3'

    def test_only_an_alias_the_statement_declares_is_unquoted(self):
        # A real table "T3" used as a qualifier is not declared as an alias, so it keeps its quotes.
        assert normalize_sql('SELECT "T3"."id" FROM "T3"') == 'SELECT "T3"."id" FROM "T3"'
        # Adjacent quoted names outside FROM/JOIN (a column alias) are not a declaration.
        assert normalize_sql('SELECT "name" "T3" FROM "t"') == 'SELECT "name" "T3" FROM "t"'
        # A quoted column alias spelled like the table alias is not touched; only the FROM/JOIN declaration is.
        assert normalize_sql('SELECT "name" "T3" FROM "t" "T3"') == 'SELECT "name" "T3" FROM "t" T3'
        # A declaration in one statement does not unquote the name in another.
        two = '-- statement 1\nSELECT "T3"."id" FROM "t" "T3"\n-- statement 2\nSELECT "T3"."id" FROM "T3"'
        assert normalize_sql(two) == '-- statement 1\nSELECT T3."id" FROM "t" T3\n-- statement 2\nSELECT "T3"."id" FROM "T3"'

    def test_table_and_column_names_keep_their_quotes(self):
        sql = (
            'SELECT "T3"."name" AS "_g_col_0" FROM "grid_fixtures__node" '
            'INNER JOIN "tap_entity" "T3" ON (1=1) WHERE "tap_entity"."deleted_at" IS NULL'
        )
        assert normalize_sql(sql) == (
            'SELECT T3."name" AS "_g_col_0" FROM "grid_fixtures__node" '
            'INNER JOIN "tap_entity" T3 ON (1=1) WHERE "tap_entity"."deleted_at" IS NULL'
        )


class TestSchemaValidation:
    def test_accepts_a_minimal_valid_file(self, tmp_path):
        _write(tmp_path, "type_scan.gridkin.json", _VALID_SCENARIO)
        scenarios = loader.discover_scenarios(tmp_path)
        assert len(scenarios) == 1
        assert scenarios[0].name == "scan returns all pg_node entities"
        assert scenarios[0].layer == "full"  # default applied

    def test_rejects_missing_required_field(self, tmp_path):
        bad = json.loads(json.dumps(_VALID_SCENARIO))
        del bad["scenarios"][0]["query"]
        _write(tmp_path, "bad.gridkin.json", bad)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_rejects_unknown_field(self, tmp_path):
        bad = json.loads(json.dumps(_VALID_SCENARIO))
        bad["scenarios"][0]["typo_field"] = "oops"
        _write(tmp_path, "bad.gridkin.json", bad)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_rejects_empty_covers(self, tmp_path):
        bad = json.loads(json.dumps(_VALID_SCENARIO))
        bad["scenarios"][0]["covers"] = []
        _write(tmp_path, "bad.gridkin.json", bad)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_rejects_missing_inspired_by(self, tmp_path):
        # Anti-drift guard (req-grid-traversal-lang-tck-mining-3): a forgotten
        # TCK mining pass — a scenario with no breadcrumb — fails loudly.
        bad = json.loads(json.dumps(_VALID_SCENARIO))
        del bad["scenarios"][0]["inspired_by"]
        _write(tmp_path, "bad.gridkin.json", bad)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_rejects_malformed_inspired_by(self, tmp_path):
        # A non-empty but non-conforming breadcrumb (e.g. a TODO) is rejected:
        # the author must write a folder cite or the explicit empty-pass marker.
        bad = json.loads(json.dumps(_VALID_SCENARIO))
        bad["scenarios"][0]["inspired_by"] = "TODO: mine the TCK"
        _write(tmp_path, "bad.gridkin.json", bad)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_accepts_empty_pass_marker(self, tmp_path):
        # "Looked, found nothing" is a deliberate, recorded state for a
        # TAP-native feature with no TCK analog — and must be accepted.
        ok = json.loads(json.dumps(_VALID_SCENARIO))
        ok["scenarios"][0][
            "inspired_by"
        ] = "opencypher TCK — no applicable feature folder (TAP-native: soft-delete visibility filter)"
        _write(tmp_path, "ok.gridkin.json", ok)
        scenarios = loader.discover_scenarios(tmp_path)
        assert len(scenarios) == 1

    def test_every_shipped_scenario_carries_a_tck_breadcrumb(self):
        # The corpus-level guard: loading the real scenario directory validates
        # every shipped scenario against the schema (which requires a conforming
        # `inspired_by`). A new scenario that skips the mining pass breaks this.
        scenarios = loader.discover_scenarios()
        missing = [s.name for s in scenarios if not s.inspired_by]
        assert not missing, (
            "Gridkin scenarios missing the openCypher-TCK breadcrumb — run the "
            "mining pass per req-gridkin-tck-inspiration / build-gryphon-capability "
            "Step 8, then cite the folder or record the empty-pass marker: " + ", ".join(missing)
        )


_FOLDER_RE = re.compile(r"^opencypher TCK — ([a-zA-Z][a-zA-Z-]*/[a-zA-Z][a-zA-Z-]*)")


def _cited_folder(inspired_by: str) -> str | None:
    """Extract the TCK folder from a folder-cite breadcrumb, or None for an
    empty-pass ('no applicable feature folder ...') marker."""
    match = _FOLDER_RE.match(inspired_by)
    return match.group(1) if match else None


class TestTckCoverageLedger:
    """Guard for the corpus-wide TCK coverage ledger (req-gridkin-tck-coverage).

    The ledger answers 'how much of each TCK folder did we carry over' with an
    auditable, machine-checked record. `covered` is DERIVED here (scenarios
    citing the folder), never stored — so the x/y ratio cannot silently lie.
    """

    LEDGER = loader.SCENARIOS_DIR / "gryphon_playground.tck-coverage.json"
    LEDGER_SCHEMA = loader.SCENARIOS_DIR / "tck-coverage.schema.json"

    def _load_ledger(self):
        return load_json_file(self.LEDGER, schema=load_schema(self.LEDGER_SCHEMA))

    def test_ledger_validates_against_its_schema(self):
        ledger = self._load_ledger()
        assert ledger["folders"], "coverage ledger has no folder entries"

    def test_every_cited_folder_has_a_ledger_entry(self):
        # Forgotten-mining guard: a scenario citing a TCK folder with no ledger
        # entry means a folder was used without recording its coverage state.
        scenarios = loader.discover_scenarios()
        cited = {f for s in scenarios if (f := _cited_folder(s.inspired_by or ""))}
        ledgered = {entry["folder"] for entry in self._load_ledger()["folders"]}
        missing = cited - ledgered
        assert not missing, (
            "TCK folders cited by scenarios but absent from the coverage ledger — "
            "run the folder's mining pass and add its ledger entry: " + ", ".join(sorted(missing))
        )

    def test_no_orphan_ledger_entries(self):
        # Orphan guard: a ledger folder no scenario cites is stale (or its last
        # scenario was removed) and should be pruned or backfilled.
        scenarios = loader.discover_scenarios()
        cited = {f for s in scenarios if (f := _cited_folder(s.inspired_by or ""))}
        ledgered = {entry["folder"] for entry in self._load_ledger()["folders"]}
        orphans = ledgered - cited
        assert not orphans, "the coverage ledger lists folders no scenario cites (stale entries): " + ", ".join(
            sorted(orphans)
        )

    def test_no_applicable_folder_features_use_the_empty_pass_marker(self):
        # Every feature recorded as having no TCK analog must actually exist and
        # carry the empty-pass breadcrumb on its scenarios.
        ledger = self._load_ledger()
        by_file: dict[str, list[str]] = {}
        for scenario in loader.discover_scenarios():
            stem = scenario.source_file.name.replace(".gridkin.json", "")
            by_file.setdefault(stem, []).append(scenario.inspired_by or "")
        for entry in ledger.get("no_applicable_folder", []):
            feature = entry["feature"]
            assert feature in by_file, f"no_applicable_folder lists unknown feature {feature!r}"
            non_empty = [b for b in by_file[feature] if _cited_folder(b) is not None]
            assert not non_empty, (
                f"{feature} is recorded as having no applicable TCK folder but a " f"scenario cites one: {non_empty}"
            )

    def test_carried_over_ratio_is_derivable(self):
        # x/y carried-over = covered / (covered + open gaps), with covered derived
        # live. Asserts each ledger folder has at least one covering scenario (it
        # is cited) — i.e. the ratio is well-formed and never 0/y.
        scenarios = loader.discover_scenarios()
        covered_counts: dict[str, int] = {}
        for s in scenarios:
            folder = _cited_folder(s.inspired_by or "")
            if folder:
                covered_counts[folder] = covered_counts.get(folder, 0) + 1
        for entry in self._load_ledger()["folders"]:
            covered = covered_counts.get(entry["folder"], 0)
            assert covered >= 1, f"ledger folder {entry['folder']} has no covering scenario"

    def test_rejects_invalid_json(self, tmp_path):
        (tmp_path / "bad.gridkin.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(GridkinScenarioError, match="invalid JSON"):
            loader.discover_scenarios(tmp_path)

    def test_empty_directory_yields_no_scenarios(self, tmp_path):
        assert loader.discover_scenarios(tmp_path) == []

    def test_accepts_a_rejection_scenario(self, tmp_path):
        # A rejection scenario asserts the query is refused — expected_error
        # instead of an envelope/SQL pair.
        doc = json.loads(json.dumps(_VALID_SCENARIO))
        sc = doc["scenarios"][0]
        del sc["expected_envelope"]
        del sc["expected_sql_snapshot"]
        sc["expected_error"] = {"type": "GryphonParseError", "message_contains": "LIMIT"}
        _write(tmp_path, "reject.gridkin.json", doc)
        scenarios = loader.discover_scenarios(tmp_path)
        assert len(scenarios) == 1
        assert scenarios[0].expected_error == {"type": "GryphonParseError", "message_contains": "LIMIT"}
        assert scenarios[0].expected_envelope_path is None

    def test_rejects_scenario_with_both_envelope_and_error(self, tmp_path):
        # The two modes are mutually exclusive.
        doc = json.loads(json.dumps(_VALID_SCENARIO))
        doc["scenarios"][0]["expected_error"] = {"type": "GryphonParseError"}
        _write(tmp_path, "bad.gridkin.json", doc)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)

    def test_rejects_scenario_with_neither_envelope_nor_error(self, tmp_path):
        doc = json.loads(json.dumps(_VALID_SCENARIO))
        del doc["scenarios"][0]["expected_envelope"]
        del doc["scenarios"][0]["expected_sql_snapshot"]
        _write(tmp_path, "bad.gridkin.json", doc)
        with pytest.raises(GridkinScenarioError, match="schema validation"):
            loader.discover_scenarios(tmp_path)


def _scenario(scenario_id: str, covers: tuple[str, ...]) -> Scenario:
    base = Scenario(
        scenario_id=scenario_id,
        feature="f",
        name=scenario_id,
        tags=(),
        covers=covers,
        inspired_by=None,
        layer="full",
        query="MATCH (n:grid_fixtures__node) RETURN n",
        params={},
        fixture_paths=(Path("x"),),
        expected_envelope_path=Path("x"),
        expected_sql_path=Path("x"),
        source_file=Path("x"),
    )
    return base


class TestStageCoverage:
    """Empirical executor-stage coverage gate (the intent≠path-coverage AAR).

    The dispatch-path set is derived from the executor source (every
    `gryphon_stage("...")` call), the exercised set from the committed SQL
    snapshots. The gate is sharpened past reachability: each stage must be
    exercised by a scenario that *carries a WHERE* — the property whose absence
    on the edge-type-scan path was the envelope-WHERE silent-drop bug.
    """

    def test_every_dispatch_stage_is_exercised_with_a_where(self):
        enumerated = stage_coverage.enumerate_stage_labels()
        _, with_where = stage_coverage.where_exercised_stages(loader.discover_scenarios())
        uncovered = enumerated - with_where
        assert not uncovered, (
            "executor dispatch stages never exercised by a WHERE-carrying result "
            f"scenario: {sorted(uncovered)}. Each stage applies a WHERE; a stage "
            "reached only without one is the envelope-WHERE blind spot the "
            "intent≠path-coverage AAR names. Author a WHERE-carrying scenario that "
            "routes through it (see stage_coverage.py)."
        )

    def test_no_snapshot_stage_is_unknown_to_the_executor(self):
        # Drift axis: a stage label in a committed snapshot that the executor no
        # longer emits (renamed / removed) is a stale snapshot or a typo.
        enumerated = stage_coverage.enumerate_stage_labels()
        seen, _ = stage_coverage.where_exercised_stages(loader.discover_scenarios())
        stale = seen - enumerated
        assert not stale, (
            "SQL snapshots record stage labels the executor source no longer emits "
            f"(regenerate the snapshots or fix the label): {sorted(stale)}"
        )

    def test_known_dispatch_stages_are_acknowledged(self):
        # Tripwire: adding or removing a dispatch stage changes this set, forcing
        # the author to confront the new path's coverage rather than let it slip in
        # untested. The WHERE-coverage test above already fails for an unexercised
        # new stage; this pins the inventory so the change is deliberate.
        assert stage_coverage.enumerate_stage_labels() == {
            "optional-match",
            "advanced",
            "bare-type-scan",
            "type-scan",
            "single-hop",
        }

    def test_enumerate_stage_labels_rejects_a_non_literal(self, tmp_path):
        source = tmp_path / "fake_executor.py"
        source.write_text("label = 'x'\ngryphon_stage(label)\n", encoding="utf-8")
        with pytest.raises(ValueError, match="non-literal stage label"):
            stage_coverage.enumerate_stage_labels(source)

    def test_snapshot_stages_parses_the_header_lines(self):
        text = "-- statement 1 · stage: single-hop\nSELECT 1\n\n-- statement 2 · stage: advanced\nSELECT 2\n"
        assert stage_coverage.snapshot_stages(text) == {"single-hop", "advanced"}

    def test_query_carries_where_counts_not_exists_inner(self):
        # A NOT EXISTS with only an inner WHERE still exercises the advanced
        # stage's WHERE-application path, so it counts as WHERE-carrying.
        no_where = "MATCH (n:grid_fixtures__node) RETURN n"
        outer_where = "MATCH (n:grid_fixtures__node) WHERE n.data.severity_score > 1 RETURN n"
        inner_only = (
            "MATCH (s)-[:PG_LINKS__grid_fixtures]->(t) "
            "NOT EXISTS { MATCH (g:grid_fixtures__node)-[:PG_OPTIONAL__grid_fixtures]->(t) "
            "WHERE g.data.severity_score > 100 }"
        )
        assert not stage_coverage.query_carries_where(no_where)
        assert stage_coverage.query_carries_where(outer_where)
        assert stage_coverage.query_carries_where(inner_only)


class TestRegistryRedaction:
    """`redact_registry_scan` collapses the registry by identity, never by shape.

    `Issue# 22 - tap-plugin-gryphon-playground`: a second application collapsed a
    query's own `entity_type IN` filter, because the run was chosen as "the first
    `entity_type IN`" rather than "the run that binds the registry".
    """

    _REGISTRY = frozenset({"grid_fixtures__node", "grid_fixtures__hub", "grid_fixtures__leaf"})
    _TWO_IN = (
        "-- statement 1 · stage: bare-type-scan\n"
        'SELECT <entity-spine-columns> FROM "tap_entity"\n'
        'WHERE ("tap_entity"."deleted_at" IS NULL AND "tap_entity"."entity_type" IN (%s, %s, %s) '
        'AND "tap_entity"."entity_type" IN (%s))\n'
        "-- params: ['grid_fixtures__hub', 'grid_fixtures__leaf', 'grid_fixtures__node', 'grid_fixtures__node']"
    )

    def _redact(self, text):
        return redact_registry_scan(text, registry=self._REGISTRY)

    def test_idempotent_on_a_two_in_statement(self):
        once = self._redact(self._TWO_IN)
        assert self._redact(once) == once
        assert once.count(_REGISTRY_SENTINEL) == 2  # the SQL run + its one collapsed param

    def test_the_querys_own_in_list_is_never_collapsed(self):
        once = self._redact(self._TWO_IN)
        assert f'"entity_type" IN ({_REGISTRY_SENTINEL}) AND "tap_entity"."entity_type" IN (%s))' in once
        assert once.endswith(f"-- params: ['{_REGISTRY_SENTINEL}', 'grid_fixtures__node']")

    def test_a_query_in_list_that_is_not_the_registry_is_left_alone(self):
        text = (
            'WHERE "tap_entity"."entity_type" IN (%s, %s)\n'
            "-- params: ['grid_fixtures__hub', 'grid_fixtures__node']"
        )
        assert self._redact(text) == text

    def test_the_run_is_found_by_its_params_not_its_position(self):
        # The query's own filter comes FIRST here; shape-based redaction ate it.
        text = (
            'WHERE ("tap_entity"."entity_type" IN (%s) AND "tap_entity"."entity_type" IN (%s, %s, %s))\n'
            "-- params: ['grid_fixtures__node', 'grid_fixtures__hub', 'grid_fixtures__leaf', 'grid_fixtures__node']"
        )
        once = self._redact(text)
        assert f'IN (%s) AND "tap_entity"."entity_type" IN ({_REGISTRY_SENTINEL}))' in once
        assert once.endswith(f"-- params: ['grid_fixtures__node', '{_REGISTRY_SENTINEL}']")
        assert self._redact(once) == once

    # Non-literal param reprs: core captures ``list(stmt.params)!r``, so a bound value that is an
    # object (``Jsonb``, ``UUID``, ``Decimal``, ``datetime``) arrives as a call, not a literal.
    # Redaction normalizes the registry enumeration only; every such param stays byte-for-byte.
    _NONLITERAL = (
        "Jsonb('gridkin')",
        "UUID('019e4dbd-db9c-7713-b0fd-22b48f16a484')",
        "Decimal('1.50')",
        "datetime.datetime(2026, 10, 27, 1, 2, tzinfo=datetime.timezone.utc)",
    )

    @staticmethod
    def _capture(registry_types, tail):
        marks = ", ".join(["%s"] * len(registry_types))
        quoted = ", ".join(t if "(" in t else repr(t) for t in registry_types)
        return (
            "-- statement 1 · stage: bare-type-scan\n"
            'SELECT <entity-spine-columns> FROM "tap_entity"\n'
            f'WHERE ("tap_entity"."entity_type" IN ({marks}) AND ("tap_entity"."dimensions" -> %s) = %s)\n'
            f"-- params: [{quoted}, 'tap.playground', {tail}]"
        )

    @pytest.mark.parametrize("tail", _NONLITERAL)
    def test_registry_collapses_beside_a_nonliteral_param(self, tail):
        types = sorted(self._REGISTRY)
        once = self._redact(self._capture(types, tail))
        assert once.count(_REGISTRY_SENTINEL) == 2
        assert once.endswith(f"-- params: ['{_REGISTRY_SENTINEL}', 'tap.playground', {tail}]")
        assert self._redact(once) == once  # idempotent

    @pytest.mark.parametrize("tail", _NONLITERAL)
    def test_nonliteral_param_is_left_byte_identical_when_registry_is_absent(self, tail):
        # A query's own type filter (not the registry) next to a non-literal param: nothing changes.
        text = self._capture(["grid_fixtures__hub", "grid_fixtures__node"], tail)
        assert self._redact(text) == text

    def test_a_nonliteral_param_never_equals_a_registered_type(self):
        # Same width as the registry, but one bound value is an object: not the registry's run.
        text = self._capture(["grid_fixtures__hub", "grid_fixtures__leaf", "Jsonb('grid_fixtures__node')"], "1")
        assert self._redact(text) == text

    def test_plain_literal_params_render_exactly_as_before(self):
        types = sorted(self._REGISTRY)
        once = self._redact(self._capture(types, "'gridkin'"))
        assert once.endswith(f"-- params: ['{_REGISTRY_SENTINEL}', 'tap.playground', 'gridkin']")

    def test_an_unparseable_params_line_is_returned_unchanged(self):
        text = (
            'WHERE "tap_entity"."entity_type" IN (%s, %s, %s)\n'
            "-- params: ['grid_fixtures__hub', <object at 0x7f>, 'grid_fixtures__node']"
        )
        assert self._redact(text) == text

    def test_mismatch_headline_names_a_params_identical_difference(self):
        a = "WHERE x IN (%s)\n-- params: ['a']"
        b = "WHERE x IN (<entity-type-registry>)\n-- params: ['a']"
        assert "every bound param is identical" in _sql_mismatch_headline(a, b)
        assert "query plan and params" in _sql_mismatch_headline(a, "WHERE y\n-- params: ['b']")


class TestSnapshotLiveness:
    """Every captured query plan filters out soft-deleted rows.

    TAP soft-deletes by stamping `tap_entity.deleted_at`; a query path that
    forgets the filter answers with retired rows, no error and a plausible count.
    That was `Issue# 802 - tap`: the labelless spine scan's committed snapshots
    carried no `deleted_at` predicate for months — the defect was visible in the
    text of the expected files and nothing read them for it. A committed SQL
    snapshot with captured SQL must mention `"deleted_at" IS NULL` at least once.
    """

    _LIVENESS = '"deleted_at" IS NULL'
    _NO_SQL = "-- (no SQL captured)"

    def test_every_sql_snapshot_carries_a_liveness_filter(self):
        missing = []
        for path in sorted((PLUGIN_ROOT / "expected").glob("*.sql.txt")):
            text = path.read_text(encoding="utf-8")
            if text.strip() == self._NO_SQL:
                continue  # an empty IN list / LIMIT 0 short-circuits before any SQL
            if self._LIVENESS not in text:
                missing.append(path.name)
        assert not missing, (
            f"SQL snapshots with no {self._LIVENESS} predicate: {missing}. A query plan "
            "that never filters soft-deleted rows returns retired entities; fix the "
            "executor path, never the snapshot."
        )


class TestCoverageMatrix:
    def test_maps_rid_to_covering_scenarios(self):
        scenarios = [
            _scenario("a", ("req-grid-traversal-lang-shape",)),
            _scenario("b", ("req-grid-traversal-lang-shape", "req-grid-traversal-lang-patterns")),
        ]
        matrix = coverage.build_matrix(scenarios)
        assert matrix["req-grid-traversal-lang-shape"] == ["a", "b"]
        assert matrix["req-grid-traversal-lang-patterns"] == ["b"]

    def test_render_reports_uncovered_requirements(self):
        # The capture-seam RID exists in the execution spec and is covered by
        # nothing here, so it must show up in the uncovered gap list.
        report = coverage.render([_scenario("a", ("req-grid-traversal-lang-shape",))])
        assert "req-grid-traversal-exec-sql-capture" in report
        assert "Uncovered Gryphon-spec requirements" in report


class TestEntityColumnCollapse:
    """The `tap_entity` column enumeration is core's fact, collapsed to a sentinel.

    The whole mechanism rests on `entity_column_run()` producing exactly the string
    Django emits. If that derivation ever stops matching, the collapse becomes a
    silent no-op and the corpus quietly re-acquires the coupling it was built to
    shed — so these are positive controls, not shape checks.
    """

    def test_the_derived_run_is_what_django_actually_emits(self):
        # The control. A derivation nothing compares against is a declaration, and a
        # declaration that is false passes every check that only tests presence.
        from tap_grid.models import Entity

        compiled = str(Entity.objects.all().query)
        assert entity_column_run() in compiled

    def test_the_committed_corpus_carries_the_sentinel(self):
        # Proves the collapse FIRED when the snapshots were written. A broken
        # derivation regenerates literal columns and this fails.
        sql_files = sorted(PLUGIN_ROOT.glob("expected/*.sql.txt"))
        assert sql_files, "no committed SQL snapshots found"
        with_sentinel = [p for p in sql_files if _ENTITY_COLUMNS_SENTINEL in p.read_text(encoding="utf-8")]
        assert with_sentinel, (
            f"no committed .sql.txt carries {_ENTITY_COLUMNS_SENTINEL}. Either the corpus has not "
            "been regenerated since the collapse landed, or entity_column_run() no longer matches "
            "what Django emits and the collapse is a silent no-op."
        )

    def test_no_committed_snapshot_still_names_the_full_column_run(self):
        run = entity_column_run()
        offenders = [p.name for p in PLUGIN_ROOT.glob("expected/*.sql.txt") if run in p.read_text(encoding="utf-8")]
        assert not offenders, (
            "these snapshots still pin core's full entity column list, so an Entity column "
            f"change would red them: {offenders}"
        )

    def test_a_narrowed_select_does_not_collapse(self):
        # THE ANTI-VACUUM. Only the full run collapses, so an executor that narrowed
        # the spine select — .only(), a deferred field, a hand-built projection — is a
        # real query-plan change and still reds against a sentinel-bearing oracle.
        narrowed = ", ".join(entity_column_run().split(", ")[:2])
        assert collapse_entity_columns(f"SELECT {narrowed} FROM tap_entity") == f"SELECT {narrowed} FROM tap_entity"

    def test_a_predicate_on_one_entity_column_is_untouched(self):
        where = 'WHERE "tap_entity"."deleted_at" IS NULL'
        assert collapse_entity_columns(where) == where

    def test_collapse_is_idempotent(self):
        once = collapse_entity_columns(f"SELECT {entity_column_run()} FROM x")
        assert collapse_entity_columns(once) == once
        assert _ENTITY_COLUMNS_SENTINEL in once


class TestMemberProjection:
    """A member envelope asserts a declared key set, not core's spine surface."""

    def _member(self, **overrides):
        member = {
            "entity_id": "019e6eab-0000-7000-8000-000000000001",
            "entity_type": "grid_fixtures__node",
            "name": "Reading One",
            "natural_key": None,
            "dimensions": {"tap.playground": "gridkin"},
            "created_at": "2026-09-16T00:00:00Z",
            "updated_at": "2026-09-16T00:00:00Z",
            "deleted_at": None,
            "version": 1,
            "originating_grid_id": "019e6eab-0000-7000-8000-00000000000a",
        }
        member.update(overrides)
        return member

    def test_keeps_exactly_the_asserted_keys(self):
        assert set(_project_member(self._member())) == set(_ASSERTED_MEMBER_KEYS) - {"data"}

    def test_drops_the_spine_keys_core_owns(self):
        projected = _project_member(self._member())
        for key in ("natural_key", "created_at", "updated_at", "originating_grid_id"):
            assert key not in projected

    def test_a_new_core_spine_key_does_not_reach_the_comparison(self):
        # The point of the whole change: core can add to its serialization surface
        # without reddening this corpus. The complement is pinned in tap by
        # tap_grid/tests/test_core_serialization_contract.py.
        projected = _project_member(self._member(some_future_spine_field="x"))
        assert "some_future_spine_field" not in projected

    def test_the_data_lane_survives(self):
        projected = _project_member(self._member(data={"kind": "reading"}))
        assert projected["data"] == {"kind": "reading"}

    def test_rows_are_not_projected(self):
        envelope = {"nodes": [], "edges": [], "rows": [{"n.name": "Reading One", "count": 3}]}
        assert _canonical_envelope(envelope)["rows"] == [{"n.name": "Reading One", "count": 3}]

    def test_members_are_projected_and_sorted_by_entity_id(self):
        high = self._member(entity_id="019e6eab-0000-7000-8000-00000000000f", name="High")
        low = self._member(entity_id="019e6eab-0000-7000-8000-000000000001", name="Low")
        canonical = _canonical_envelope({"nodes": [high, low], "edges": []})
        assert [m["name"] for m in canonical["nodes"]] == ["Low", "High"]
        assert all("natural_key" not in m for m in canonical["nodes"])

    def test_no_committed_envelope_carries_a_key_outside_the_projection(self):
        allowed = set(_ASSERTED_MEMBER_KEYS)
        offenders: dict[str, set[str]] = {}
        for path in sorted(PLUGIN_ROOT.glob("expected/*.expected.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            for lane in ("nodes", "edges"):
                for member in document.get(lane) or []:
                    extra = set(member) - allowed
                    if extra:
                        offenders.setdefault(path.name, set()).update(extra)
        assert not offenders, (
            "these committed envelopes still carry spine keys this corpus does not assert, "
            f"so a core serialization change would red them: { {k: sorted(v) for k, v in offenders.items()} }"
        )


_NODE = "grid_fixtures__node"
_HUB = "grid_fixtures__hub"


class TestOracleJudgesReturnRefusals:
    """The model oracle answers "refused" for the RETURN shapes the spec refuses (tap#1558/#1562/#1565).

    Before, it raised `OracleUnmodeled` for a union with a RETURN list or ORDER BY / LIMIT, and for
    a bare variable in a row, so neither the corpus nor the fuzzer could judge them. No database:
    the oracle runs over an empty in-memory graph, and these are judged before any match.
    """

    @staticmethod
    def _judge(ast):
        from tap_plugin.gryphon_playground.gridkin.model_oracle import Graph, evaluate

        return evaluate(ast, Graph(), {})

    def _refusal(self, ast):
        from tap_plugin.gryphon_playground.gridkin.model_oracle import OracleRefusal

        with pytest.raises(OracleRefusal) as caught:
            self._judge(ast)
        return caught.value

    @staticmethod
    def _parse(query):
        from tap_grid.gryphon.parser import parse_gryphon

        return parse_gryphon(query)

    def _with_items(self, query, items):
        """Parse a valid query, then hand the oracle a RETURN the parser would refuse."""
        import dataclasses

        from tap_grid.gryphon.ast_nodes import ReturnClause

        return dataclasses.replace(self._parse(query), return_clause=ReturnClause(items=tuple(items)))

    @pytest.mark.parametrize(
        "query",
        [
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a.name AS an, b.name AS bn",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN b.name AS bn",
            f"MATCH (a:{_NODE}) MATCH (b:{_NODE}) RETURN a.name AS an, b.name AS bn",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) MATCH (c:grid_fixtures__leaf) RETURN a.name AS an, c.name AS cn",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) WHERE b.data.severity_score > 5 RETURN b.name AS bn",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN COUNT(a) AS n",
        ],
    )
    def test_a_union_row_projection_is_refused(self, query):
        assert self._refusal(self._parse(query)).phrase == "exactly one top-level MATCH"

    @pytest.mark.parametrize(
        "query",
        [
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a.name AS an LIMIT 1",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a.name AS an ORDER BY an",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) ORDER BY a.data.severity_score LIMIT 2",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a, b LIMIT 1",
            f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) LIMIT 3",
        ],
    )
    def test_order_by_or_limit_over_a_union_is_refused_in_every_return_form(self, query):
        assert self._refusal(self._parse(query)).phrase == "Run one query per MATCH clause"

    def test_a_bare_return_of_every_union_variable_is_the_union_graph(self):
        result = self._judge(self._parse(f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a, b"))
        assert result.kind == "envelope"

    def test_a_bare_return_of_some_union_variables_is_not_modeled(self):
        from tap_plugin.gryphon_playground.gridkin.model_oracle import OracleUnmodeled

        with pytest.raises(OracleUnmodeled):
            self._judge(self._parse(f"MATCH (a:{_HUB}) MATCH (b:{_NODE}) RETURN a"))

    def test_a_mixed_return_reaching_the_oracle_is_refused(self):
        from tap_grid.gryphon.ast_nodes import FieldPath, ReturnItem

        bare = ReturnItem(FieldPath("a"), None)
        proj = self._parse(f"MATCH (a:{_NODE}) RETURN a.name AS n").return_clause.items[0]
        for items in ([proj, bare], [bare, proj]):
            ast = self._with_items(f"MATCH (a:{_NODE}) RETURN a.name AS n", items)
            assert self._refusal(ast).phrase == "RETURN mixes the whole variable"

    def test_a_mixed_return_beside_an_aggregate_is_refused(self):
        from tap_grid.gryphon.ast_nodes import FieldPath, ReturnItem

        query = f"MATCH (a:{_NODE}) RETURN COUNT(a) AS n"
        agg = self._parse(query).return_clause.items[0]
        ast = self._with_items(query, [ReturnItem(FieldPath("a"), None), agg])
        assert self._refusal(ast).phrase == "RETURN mixes the whole variable"

    def test_a_mixed_return_naming_a_path_variable_has_its_own_phrase(self):
        from tap_grid.gryphon.ast_nodes import FieldPath, ReturnItem

        query = f"MATCH p = (a:{_HUB})-[:PG_LINKS__grid_fixtures]->(b:{_NODE}) RETURN a.name AS an"
        proj = self._parse(query).return_clause.items[0]
        ast = self._with_items(query, [ReturnItem(FieldPath("p"), None), proj])
        assert self._refusal(ast).phrase == "is a path variable"

    @pytest.mark.parametrize(
        ("path", "phrase"),
        [
            ('a["name"]', "must start with a dot-step"),
            ('a.dimensions["tap.playground"]', "cannot be walked into"),
            ("a.dimensions.zone", "cannot be walked into"),
            ('a.data.tags["k"]', "only dot-steps are supported"),
            ("a.display.name", "Cannot use the `display` lane in RETURN paths"),
            ("a.data", "requires at least one further step"),
        ],
    )
    @pytest.mark.parametrize(
        "pattern",
        [f"MATCH (a:{_NODE})", f"MATCH (a:{_HUB})-[:PG_LINKS__grid_fixtures]->(b:{_NODE})"],
    )
    def test_a_non_projectable_return_path_is_refused_on_every_row_shape(self, pattern, path, phrase):
        ast = self._parse(f"{pattern} RETURN a.name AS n, {path} AS bad")
        assert self._refusal(ast).phrase == phrase

    def test_the_projectable_surface_is_still_answered(self):
        query = f"MATCH (a:{_NODE}) RETURN a.entity_id AS a_id, a.data.kind AS k, a.name AS n"
        result = self._judge(self._parse(query))
        assert result.kind == "rows"
