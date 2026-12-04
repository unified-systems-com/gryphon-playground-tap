"""Differential property fuzzer for Gryphon — the capstone rung of the ladder.

The model oracle (`req-gridkin-oracle-assertion`, `model_oracle.py`) is a second
Gryphon engine that recomputes a query's answer over plain Python objects with
**zero lowering shared** with the SQL-compiling executor. Gridkin wires it as a
per-scenario differential over the *authored* corpus. This module removes the
"authored" restriction: it is a **seedable generator** that emits a random small
GRIFT graph over the playground types and a random VALID query over the oracle's
modeled surface, runs both engines, and asserts they agree. The oracle IS the
differential harness — only the generator was missing, and this is it.

Load-bearing discipline (the whole guarantee rests on it):

- **Zero shared lowering, still.** The generator and the oracle are authored from
  the language spec / grammar; neither imports a line of `executor.py` ORM
  lowering. Two independent implementations grinding on random input is the
  entire source of the differential signal.
- **Generate WITHIN the modeled surface, skip the rest loudly.** Every query the
  generator emits is well-typed (severity_score/int, is_open/bool,
  kind·name·description/string, observed_at/null-predicates only — matching
  `_declared_data_types` so the type-strictness gate never rejects a generated
  query) and stays inside the shapes the oracle models. If a case still hits
  `OracleUnmodeled` it is recorded as an honest skip, never a fake green. The one
  permanent oracle skip — `LIMIT` without `ORDER BY` — is never generated (LIMIT
  is only emitted alongside an ORDER BY, or as the always-empty `LIMIT 0`).
- **Bind to real data.** Literals are sampled from the values actually present in
  the seeded graph, so filters partition the graph (meaningful differentials)
  rather than trivially returning empty. Nulls are produced deliberately — both
  the 2VL null *literal* operand (`field OP null`, genuine FALSE) and the 3VL
  null *field* (an unobserved `observed_at`, SQL three-valued logic) — because the
  2VL/3VL boundary is where Gryphon's null risk concentrates.
- **Replayable from the seed alone.** All randomness (graph shape, field values,
  entity UUIDs, query shape) flows from one `random.Random(graph_seed)` stream, so
  a divergence prints the seed + the emitted GRIFT + the query + both results and
  is reproducible with nothing but the seed. UUIDs are drawn from the seeded RNG
  (never `uuid4()`), so replay is bit-exact.
- **Production seeding.** The graph is imported through the real `grift_import`
  path with the same error discipline `gridkin/runner.py::_seed_fixture` uses, so
  the fuzzer exercises production seeding, not a test-only shortcut.

See `plugins/gryphon_playground/specs/spec-gridkin-v0.md`
(`req-gridkin-property-fuzz`) and `docs/misc/doc-gryphon-testing-philosophy.md`
("The frontier").
"""

from __future__ import annotations

import json
import random
import uuid
from datetime import UTC, datetime
from dataclasses import dataclass
from typing import Any

from tap_plugin.gryphon_playground.gridkin.model_oracle import Graph, OracleRefusal, OracleUnmodeled, evaluate
from tap_plugin.gryphon_playground.gridkin.runner import _oracle_agrees

from tap_grid.exceptions import SearchExecutionError
from tap_grid.grift import grift_import
from tap_grid.grift.upgrade import build_header
from tap_grid.gryphon import explain_gryphon_raw
from tap_grid.gryphon.parser import GryphonParseError, parse_gryphon

# ---------------------------------------------------------------------------
# The generator's alphabet — the registered playground surface
# ---------------------------------------------------------------------------
#
# All four pg_* types carry the identical FIELD_CRUD_SCHEMA, so any of them is a
# valid, type-uniform target; drawing from several exercises type-scan
# selectivity (a scan of one type must exclude the others). Edges are the two
# wildcard-endpoint playground edge types, so any topology is importable.
_LABELS = (
    "grid_fixtures__node",
    "grid_fixtures__hub",
    "grid_fixtures__leaf",
)
_EDGE_TYPES = (
    "PG_LINKS__grid_fixtures",
    "PG_OPTIONAL__grid_fixtures",
)

# Small, low-cardinality value pools so a random equality/`IN`/comparison filter
# actually partitions the graph instead of matching all-or-nothing. `kind` and
# `description` include "" (the observed-empty value) alongside real values.
_NAMES = ("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta")
_KINDS = ("root", "mid", "tail", "iso", "")
_DESCRIPTIONS = ("primary", "secondary", "edge-case", "")
_SEVERITIES = (0, 5, 10, 15, 20, 30)
# ISO-8601 UTC timestamps: their lexicographic order equals their chronological
# order, so the oracle's string sort and Postgres's datetime sort agree — which
# is what makes ORDER BY over `observed_at` a safe (still null-exercising) shape.
_TIMES = ("2026-05-21T08:00:00Z", "2026-05-22T09:00:00Z", "2026-05-23T10:00:00Z")

# The fixed query clock for every temporal comparison (req-gridkin-scenario-clock): it equals one of the
# `_TIMES`, so `observed_at + hours(0) <op> now()` lands EXACTLY on the boundary for that value, and the
# +/- 24h offsets land on the others. Both engines are handed this same instant.
FUZZ_NOW = datetime(2026, 5, 22, 9, 0, tzinfo=UTC)

# The one unlinked lookup row every generated graph carries (req-grid-traversal-lang-temporal-offset).
# It is derived from the graph's first node id, not drawn from the RNG, so adding it does not shift the
# random stream of any committed seed. Its `severity_score` is the policy window in hours.
_POLICY_KIND = "zz-policy"
_POLICY_HOURS = 24
_OFFSET_HOURS = (0, 1, 12, 24, 25, 48)


def _uuid(rng: random.Random) -> str:
    """A valid UUID string drawn deterministically from the seeded RNG.

    `grift_import` accepts any RFC-4122 UUID (any version); using the RNG rather
    than `uuid.uuid4()` keeps every generated fixture bit-exactly replayable from
    the graph seed alone.
    """
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


# ---------------------------------------------------------------------------
# Graph generation — a random small GRIFT batch over the playground types
# ---------------------------------------------------------------------------


def _gen_node(rng: random.Random) -> dict[str, Any]:
    """One random node envelope. All data-lane fields are written explicitly.

    Every field is emitted (never omitted) so the executor's column value and the
    oracle's `data` dict never disagree via a model default — the ONLY field that
    is ever null is `observed_at` (the sole nullable column), and it is set to a
    genuine JSON `null` roughly a third of the time to exercise 3VL null-field
    logic.
    """
    name = rng.choice(_NAMES)
    observed = rng.choice((*_TIMES, None, None))  # ~1/3 null → 3VL field-null
    return {
        "entity": {
            "entity_id": _uuid(rng),
            "entity_type": rng.choice(_LABELS),
            "name": name,
            "dimensions": {"tap.playground": "gridkin"},
        },
        "node": {
            "name": name,
            "description": rng.choice(_DESCRIPTIONS),
            "kind": rng.choice(_KINDS),
            "severity_score": rng.choice(_SEVERITIES),
            "is_open": rng.choice((True, False)),
            "observed_at": observed,
            "tags": {},
        },
    }


def _gen_edge(rng: random.Random, node_ids: list[str]) -> dict[str, Any]:
    """One random directed edge between two (possibly identical) node ids."""
    return {
        "entity": {
            "entity_id": _uuid(rng),
            "entity_type": "edge",
            "name": "fuzz edge",
            "dimensions": {"tap.playground": "gridkin"},
        },
        "edge": {
            "from_entity_id": rng.choice(node_ids),
            "to_entity_id": rng.choice(node_ids),
            "edge_type": rng.choice(_EDGE_TYPES),
            "properties": {},
        },
    }


def _gen_graph(rng: random.Random) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Generate a random GRIFT document plus its node envelopes.

    3–8 nodes, 0–(n+2) edges (allowing self-loops and multi-edges, the topology
    the playground types are unconstrained to permit). Returns the document and
    the node list (the latter feeds value sampling for the query generator).
    """
    n = rng.randint(3, 8)
    nodes = [_gen_node(rng) for _ in range(n)]
    node_ids = [nd["entity"]["entity_id"] for nd in nodes]
    m = rng.randint(0, n + 2)
    edges = [_gen_edge(rng, node_ids) for _ in range(m)]
    policy_id = str(uuid.UUID(int=int(node_ids[0].replace("-", ""), 16) ^ 0xA5A5A5A5))
    policy = {
        "entity": {
            "entity_id": policy_id,
            "entity_type": "grid_fixtures__node",
            "name": "Fuzz policy",
            "dimensions": {"tap.playground": "gridkin"},
        },
        "node": {
            "name": "Fuzz policy",
            "description": "",
            "kind": _POLICY_KIND,
            "severity_score": _POLICY_HOURS,
            "is_open": False,
            "observed_at": None,
            "tags": {},
        },
    }
    document = {
        # Stamped by `seed_document` with the grid's format "1" header: the
        # versions are the database's, and cases are generated at collection
        # time, before any database exists.
        "metadata": {},
        "_reserved": {},
        "batches": [
            {
                "batch_entity": {
                    "entity_id": _uuid(rng),
                    "entity_type": "batch",
                    "name": "Gryphon fuzz batch",
                    "dimensions": {},
                },
                "batch_node": {
                    "name": "Gryphon fuzz batch",
                    "description": "Generated by the differential property fuzzer.",
                    "source": "plugin:gryphon_playground",
                },
                "nodes": [*nodes, policy],
                "edges": edges,
            }
        ],
    }
    return document, nodes


# ---------------------------------------------------------------------------
# Value sampling — literals drawn from the graph so filters bind to real rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Values:
    """Real values present in the seeded graph, for binding query literals."""

    kinds: tuple[str, ...]
    descriptions: tuple[str, ...]
    names: tuple[str, ...]
    severities: tuple[int, ...]


def _sample_values(nodes: list[dict[str, Any]]) -> _Values:
    def _col(key: str) -> tuple[Any, ...]:
        seen = {nd["node"][key] for nd in nodes}
        return tuple(sorted(seen, key=lambda v: (v is None, v)))

    return _Values(
        kinds=_col("kind") or _KINDS,
        descriptions=_col("description") or _DESCRIPTIONS,
        names=_col("name") or _NAMES,
        severities=_col("severity_score") or _SEVERITIES,
    )


def _q(text: str) -> str:
    """Render a Python string as a Gryphon double-quoted string literal."""
    return json.dumps(text)


# ---------------------------------------------------------------------------
# Predicate generation — the WHERE surface, well-typed by construction
# ---------------------------------------------------------------------------
#
# Each leaf targets a data-lane field with an operator/literal its declared type
# admits, so `_enforce_type_strictness` never rejects a generated query:
#   severity_score (integer)  → =,!=,<,>,<=,>= with an int literal (or null=2VL); IN of ints
#   is_open        (boolean)  → =,!= with true/false (or null=2VL)
#   kind/description/name (string) → =,!= (NOT <,> — string collation would
#                              diverge from Python codepoint order), text ops
#                              STARTS_WITH/ENDS_WITH/CONTAINS, =~ regex; IN of strings
#   observed_at    (date-time, nullable) → IS NULL / IS NOT NULL / IS KNOWN /
#                              IS UNKNOWN only (value comparisons would risk
#                              datetime/string coercion + collation surprises)

_NUMERIC_OPS = ("=", "!=", "<", ">", "<=", ">=")
_TEXT_OPS = ("STARTS_WITH", "ENDS_WITH", "CONTAINS")


# A far node (beyond the root edge) bans `!=`: it lowers to `~Q` over the
# reverse-FK path, an executor-rejected shape (`_guard_negated_far_predicate`).
_NUMERIC_OPS_POSITIVE = ("=", "<", ">", "<=", ">=")


def _leaf_severity(rng: random.Random, var: str, vals: _Values, *, far: bool = False) -> str:
    op = rng.choice(_NUMERIC_OPS_POSITIVE if far else _NUMERIC_OPS)
    if rng.random() < 0.12:
        return f"{var}.data.severity_score {op} null"  # 2VL null-literal operand
    lit = rng.choice(vals.severities)
    if rng.random() < 0.4:  # nudge off a real value to probe the boundary
        lit += rng.choice((-1, 1))
    return f"{var}.data.severity_score {op} {lit}"


def _leaf_string(rng: random.Random, var: str, vals: _Values, *, far: bool = False) -> str:
    fieldname, pool = rng.choice((("kind", vals.kinds), ("description", vals.descriptions), ("name", vals.names)))
    path = f"{var}.data.{fieldname}"
    roll = rng.random()
    if roll < 0.1:
        return f"{path} = null"  # 2VL null-literal operand
    if roll < 0.55:
        op = "=" if far else rng.choice(("=", "!="))
        return f"{path} {op} {_q(rng.choice(pool))}"
    if roll < 0.85:
        op = rng.choice(_TEXT_OPS)
        sample = rng.choice(pool)
        # A prefix/suffix/substring of a real value (or the whole value) so the
        # match can succeed; an empty needle (from "") matches every string.
        needle = sample[: rng.randint(0, len(sample))] if sample else ""
        return f"{path} {op} {_q(needle)}"
    # regex search: a literal fragment of a real value (metacharacter-free), so
    # Python `re` and Postgres POSIX agree.
    sample = rng.choice(pool) or ""
    frag = sample[: rng.randint(1, len(sample))] if sample else ""
    return f"{path} =~ {_q(frag)}"


def _leaf_bool(rng: random.Random, var: str, _vals: _Values, *, far: bool = False) -> str:
    if rng.random() < 0.1:
        return f"{var}.data.is_open = null"  # 2VL null-literal operand
    return f"{var}.data.is_open = {rng.choice(('true', 'false'))}"


def _leaf_in(rng: random.Random, var: str, vals: _Values, *, far: bool = False) -> str:
    if rng.random() < 0.5:
        members = [str(m) for m in rng.sample(vals.severities, rng.randint(1, min(3, len(vals.severities))))]
        path = f"{var}.data.severity_score"
    else:
        members = [_q(m) for m in rng.sample(vals.kinds, rng.randint(1, min(3, len(vals.kinds))))]
        path = f"{var}.data.kind"
    if rng.random() < 0.25:
        members.append("null")  # a null member never matches (two-valued strip)
    rng.shuffle(members)
    return f"{path} IN [{', '.join(members)}]"


def _leaf_dimension(rng: random.Random, var: str, _vals: _Values, *, far: bool = False) -> str:
    # Generated fixture entities carry this one literal dotted key. A nudge to
    # an absent value makes the flat-key answer non-vacuous in either direction.
    value = rng.choice(("gridkin", "no-such-playground"))
    return f'{var}.dimensions["tap.playground"] = {_q(value)}'


def _leaf_observation(rng: random.Random, var: str, _vals: _Values, *, far: bool = False) -> str:
    return f"{var}.data.observed_at " + rng.choice(("IS NULL", "IS NOT NULL", "IS KNOWN", "IS UNKNOWN"))


_LEAF_GENERATORS = (
    _leaf_severity,
    _leaf_string,
    _leaf_bool,
    _leaf_in,
    _leaf_observation,
    _leaf_dimension,
)


def _gen_predicate(rng: random.Random, var: str, vals: _Values, depth: int = 0, *, far: bool = False) -> str:
    """A random single-variable predicate tree (AND / OR / NOT over typed leaves).

    ``far=True`` marks a node BEYOND the root edge of a multi-hop chain and keeps
    the tree to the executor-supported far-node surface: no ``NOT`` and no ``!=``.
    Both lower to a negation over the far node's reverse-FK path — an
    executor-rejected shape (it would compile to an existential anti-join with
    per-pattern, not per-binding, semantics — see `_guard_negated_far_predicate`).
    The positive / ``OR`` / ``IN`` / ``IS NULL`` / text / regex far-node forms are
    all still emitted, so far-node WHERE stays well-exercised.
    """
    ops = ("AND", "OR") if far else ("AND", "OR", "NOT")
    if depth >= 2 or rng.random() < 0.5:
        return rng.choice(_LEAF_GENERATORS)(rng, var, vals, far=far)
    op = rng.choice(ops)
    if op == "NOT":
        return f"NOT ({_gen_predicate(rng, var, vals, depth + 1, far=far)})"
    left = _gen_predicate(rng, var, vals, depth + 1, far=far)
    right = _gen_predicate(rng, var, vals, depth + 1, far=far)
    return f"({left}) {op} ({right})"


# ---------------------------------------------------------------------------
# Query generation — three families over the oracle's modeled surface
# ---------------------------------------------------------------------------

# (field-path suffix, alias stem) — the alias is qualified with the variable so a
# multi-variable RETURN never emits two columns under the same alias (a duplicate
# output alias is a malformed query the two engines resolve differently: the
# oracle last-wins, the executor refuses it at parse).
_PROJECTABLE = (
    ("data.kind", "kind"),
    ("data.severity_score", "sev"),
    ("data.name", "nm"),
    ("data.description", "descr"),
    ("data.is_open", "op"),
    ("entity_id", "eid"),
)


def _projection(rng: random.Random, var: str) -> str:
    picks = rng.sample(_PROJECTABLE, rng.randint(1, 3))
    return ", ".join(f"{var}.{suffix} AS {var}_{stem}" for suffix, stem in picks)


def _gen_inline_map(rng: random.Random, vals: _Values) -> str:
    """A node inline property map — 1-2 well-typed equality pairs, or nothing.

    `{k: v}` is data-lane equality (`WHERE var.data.k = v`, #196), so pairs draw
    from the same typed pools as the WHERE leaves: kind/str, severity_score/int
    (with the same off-by-one nudge so non-matching maps get exercised),
    is_open/bool — the boolean form is the shape 30+ of the BloodHound
    org-setting queries use. Only declared fields and only matching literal
    types: an undeclared key or a type mismatch is an executor REJECTION
    (allowlist / type strictness), and rejection-vs-filter divergence is the
    static suite's job (test_gryphon_construct_effect.py in core), not the
    differential lane's. `null` values are deliberately never emitted — the 2VL
    boundary belongs to the WHERE-leaf generators that model it explicitly.

    The generator emitting this construct at all is the point: the oracle has
    modeled node inline maps since v0 (`_node_matches`), but no generated query
    ever carried one, so the judge was never asked — which is why the executor
    dropping them survived three releases (#196).
    """
    if rng.random() >= 0.35:
        return ""
    pairs: list[str] = []
    for fieldname in rng.sample(("kind", "severity_score", "is_open"), rng.randint(1, 2)):
        if fieldname == "kind":
            pairs.append(f"kind: {_q(rng.choice(vals.kinds))}")
        elif fieldname == "severity_score":
            lit = rng.choice(vals.severities)
            if rng.random() < 0.4:  # nudge off a real value so empty results occur
                lit += rng.choice((-1, 1))
            pairs.append(f"severity_score: {lit}")
        else:
            pairs.append(f"is_open: {rng.choice(('true', 'false'))}")
    return " {" + ", ".join(pairs) + "}"


def duplicate_inline_rejection_queries(seed: int) -> list[str]:
    """Generate duplicate-key refusals separately from valid-query differentials.

    The valid generator samples UNIQUE keys; otherwise the parser's map-shaped
    AST would hide an earlier obligation before the independent oracle sees it.
    Exercise each shared-transformer surface with distinct non-null strings.
    """
    rng = random.Random(seed)
    first, later = rng.sample(("neighbor", "island", "leaf", "hub"), 2)  # NOSONAR: seeded, replayable test-data generator, not a security use
    props = f" {{kind: {_q(first)}, kind: {_q(later)}}}"
    label = rng.choice(_LABELS)  # NOSONAR: seeded, replayable test-data generator, not a security use
    return [
        f"MATCH (a:{label}{props}) RETURN a",
        f"MATCH (a:{label}{props})-[:X]->(b:{label}) RETURN a",
        f"MATCH (a:{label})-[:X]->(b:{label}{props})-[:Y]->(c:{label}) RETURN a",
        f"MATCH (a:{label})-[:X]->(b:{label})-[:Y]->(c:{label}{props}) RETURN a",
        f"MATCH (a:{label})-[e{props}]->(b:{label}) RETURN a",
        f"MATCH (a:{label}{props}) OPTIONAL MATCH (a)-[:X]->(b:{label}) " "RETURN a.entity_id AS id, COUNT(b) AS c",
        f"MATCH (a:{label}) OPTIONAL MATCH (a)-[:X]->(b:{label}{props}) " "RETURN a.entity_id AS id, COUNT(b) AS c",
        f"MATCH (a:{label}) MATCH (b:{label}{props}) RETURN a, b",
        f"LOOKUP cfg = (:{label}{props}) MATCH (a:{label}) "
        "WHERE a.data.observed_at + hours(cfg.data.severity_score) < now() RETURN a",
    ]


def _gen_typescan(rng: random.Random, vals: _Values) -> str:
    """`MATCH (v:LABEL) [WHERE p] [RETURN ...] [ORDER BY f [DESC] [LIMIT k]]`."""
    query = f"MATCH (v:{rng.choice(_LABELS)}{_gen_inline_map(rng, vals)})"
    if rng.random() < 0.85:
        query += f" WHERE {_gen_predicate(rng, 'v', vals)}"

    # Node-only aggregation (req-grid-gryphon-nodeonly-agg): COUNT / MIN / MAX over the scan,
    # with or without a group key. Group keys are non-null string fields so the engine and the
    # oracle group identically.
    mode = rng.choices(("envelope", "bare", "proj", "agg"), weights=(3, 2, 3, 2))[0]
    if mode == "agg":
        extremum = f"{rng.choice(('MIN', 'MAX'))}(v.data.{rng.choice(('severity_score', 'observed_at'))}) AS m"
        if rng.random() < 0.5:
            return query + f" RETURN v.data.kind AS k, {extremum}, COUNT(v) AS c"
        return query + f" RETURN {extremum}, COUNT(v) AS c"
    if mode == "bare":
        return query + " RETURN v"
    if mode == "proj":
        return query + f" RETURN {_projection(rng, 'v')}"

    # envelope (RETURN omitted): the one shape ORDER BY / LIMIT is legal on. A
    # total tiebreak (entity_id ASC, applied by both engines) makes the LIMIT
    # subset deterministic; LIMIT is never emitted without ORDER BY.
    if rng.random() < 0.5:
        order_field = rng.choice(("v.data.severity_score", "v.data.observed_at"))
        direction = rng.choice(("", " DESC", " ASC"))
        query += f" ORDER BY {order_field}{direction}"
        if rng.random() < 0.7:
            query += f" LIMIT {rng.randint(0, 8)}"
    return query


def _edge_step(rng: random.Random) -> str:
    """A random single-hop edge step (directed; typed or type-less)."""
    etype = rng.choice((*_EDGE_TYPES, None))
    body = f":{etype}" if etype else ""
    return f"-[{body}]->" if rng.random() < 0.75 else f"<-[{body}]-"


def _gen_chain(rng: random.Random, vals: _Values) -> str:
    """`MATCH (a:L)-[..]->(b:L)[-[..]->(c:L)] [WHERE ...] [RETURN ...]`.

    The WHERE is an AND of independent single-variable predicate trees (the
    corpus's two-node-AND shape) — a form both engines apply per bound variable.
    Traversal patterns take no ORDER BY / LIMIT (the executor rejects them, and
    the oracle refuses to model them).

    WHERE is emitted on both single- and multi-hop chains, including on a node
    BEYOND the root edge (`c` on a two-hop chain). That far-node case was a
    deferred executor defect — the predicate path `to_entity__edges_out__…`
    spawned a duplicate join (row inflation + wrong-edge-type far nodes) — now
    fixed by folding the WHERE into the chain's single `.filter()`
    (`_build_chain_queryset`); the `far_node_where` gridkin scenarios regression-
    lock it and the generator exercises the path here.

    **In-pattern variable reuse** (`req-grid-traversal-lang-shape-9`). One name in
    two node positions of ONE pattern is a JOIN — `MATCH (a)-[..]->(b)-[..]->(a)`
    asks for a closed walk, not a free third node. It was accepted and answered a
    superset (tap#743, fixed in `_repeated_variable_equality_filters`), and this
    generator could not ask the question at all: the position names were the hard-
    coded literals `a`/`b`/`c`, so a repeat was unreachable by construction — a
    differential lane blind to the shape by grammar, not by luck. The last position
    now sometimes re-mentions an earlier name.

    The repeat is emitted BARE — `(a)`, no label and no inline map. The label and
    map already constrain that entity at its first position, and re-stating a
    *different* label there would make the pattern unsatisfiable, so every
    generated reuse would be a vacuous empty-vs-empty agreement. Bare keeps the
    case discriminating.

    Two adjacent reuse shapes are deliberately NOT generated, because the
    executor REFUSES them and a refusal is not a differential: one name across a
    node and an edge position, and OPTIONAL MATCH reusing its mandatory variable.
    Those belong to the rejection corpus.

    No `$param` predicate is generated here, and that is a decision rather than an
    omission. `$p IS [NOT] NULL` (`req-grid-traversal-lang-param-null`) is folded
    out of the AST by the *executor's* `_fold_ast_param_predicates`, at a
    chokepoint downstream of `parse_gryphon` — so the oracle is handed the
    UNFOLDED tree and `eval_predicate` ends at `raise OracleUnmodeled(...)` on the
    `ParamNullTest` leaf. Generating the construct today would therefore produce
    100% skipped differentials: pure cost, zero signal. It becomes worth
    generating the moment the oracle grows a `ParamNullTest` branch, not before.
    """
    positions = ["a", "b"]
    if rng.random() < 0.3:  # two-hop
        positions.append("c")
    if rng.random() < 0.25:  # in-pattern variable reuse
        positions[-1] = rng.choice(positions[:-1])

    node_vars = list(dict.fromkeys(positions))  # distinct, first-appearance order
    first_at = {v: positions.index(v) for v in node_vars}

    pattern = f"MATCH ({positions[0]}:{rng.choice(_LABELS)}{_gen_inline_map(rng, vals)})"
    for idx in range(1, len(positions)):
        var = positions[idx]
        step = _edge_step(rng)
        if idx > first_at[var]:
            pattern += f"{step}({var})"  # repeat occurrence: bare re-mention
        else:
            pattern += f"{step}({var}:{rng.choice(_LABELS)}{_gen_inline_map(rng, vals)})"

    # Nodes past the root edge (first bound at position ≥ 2) bind through a
    # multi-valued reverse-FK hop; a negation over their predicate (`NOT`, or
    # `!=`) is executor-rejected, so generate their leaves on the positive
    # far-node surface only. A reused name is scoped by where it FIRST binds.
    far_vars = {v for v in node_vars if first_at[v] >= 2}
    where_parts = [f"({_gen_predicate(rng, v, vals, far=v in far_vars)})" for v in node_vars if rng.random() < 0.5]
    if where_parts:
        pattern += " WHERE " + " AND ".join(where_parts)

    mode = rng.choices(("envelope", "bare", "proj", "agg"), weights=(3, 2, 2, 2))[0]
    if mode == "bare":
        return pattern + " RETURN " + ", ".join(node_vars)  # must name ALL bound vars
    if mode == "proj":
        return pattern + " RETURN " + ", ".join(_projection(rng, v) for v in node_vars)
    if mode == "agg" and len(node_vars) > 1:
        # Reuse can collapse a chain to ONE distinct variable (`(a)-[..]->(a)`);
        # counting the grouping key itself is a different question, so fall
        # through to the envelope form rather than generate it here.
        anchor, counted = node_vars[0], node_vars[-1]
        # req-grid-gryphon-minmax: MIN / MAX over a typed data-lane field of the far
        # node (an integer or a nullable date-time), beside COUNT under one implicit
        # GROUP BY, or with no group key at all (the all-aggregate one-row shape).
        shape = rng.choices(("count", "minmax", "all"), weights=(3, 2, 1))[0]
        if shape == "count":
            return pattern + f" RETURN {anchor}.entity_id AS aid, COUNT({counted}) AS c"
        extremum = f"{rng.choice(('MIN', 'MAX'))}({counted}.data.{rng.choice(('severity_score', 'observed_at'))}) AS m"
        if shape == "minmax":
            return pattern + f" RETURN {anchor}.entity_id AS aid, {extremum}, COUNT({counted}) AS c"
        return pattern + f" RETURN {extremum}, COUNT({counted}) AS c"
    return pattern  # envelope (RETURN omitted)


def _temporal_leaf(rng: random.Random, var: str, *, lookup: bool) -> str:
    """`var.data.observed_at (+|-) hours(<n | p.data.severity_score>) <op> now()` (req-grid-traversal-lang-temporal-offset)."""
    hours = "p.data.severity_score" if lookup and rng.random() < 0.6 else str(rng.choice(_OFFSET_HOURS))
    sign = rng.choice(("+", "-"))
    op = rng.choice(("<", "<=", ">", ">="))
    return f"{var}.data.observed_at {sign} hours({hours}) {op} now()"


def _gen_temporal(rng: random.Random, vals: _Values) -> str:
    """A single-hop chain with a temporal-offset WHERE leaf: the only shape the executor applies it to.

    One MATCH, one directed labelled hop, no NOT EXISTS / OPTIONAL MATCH / ORDER BY. The leaf is
    optionally negated (the null-base-under-NOT boundary) and optionally combined with an ordinary
    predicate by AND / OR. A `LOOKUP` of the graph's one policy row feeds `hours(...)` sometimes; it is
    emitted only when the leaf reads it (an unused lookup is refused at parse).
    """
    lookup = rng.random() < 0.5
    pattern = (
        f"MATCH (a:{rng.choice(_LABELS)}){_edge_step(rng)}(b:{rng.choice(_LABELS)})"
    )
    leaf = _temporal_leaf(rng, rng.choice(("a", "b")), lookup=lookup)
    uses_lookup = "p.data." in leaf
    if uses_lookup:
        pattern += f' LOOKUP p = (:grid_fixtures__node {{kind: "{_POLICY_KIND}"}})'
    if rng.random() < 0.3:
        leaf = f"NOT {leaf}"
    if rng.random() < 0.4:
        other = _gen_predicate(rng, rng.choice(("a", "b")), vals)
        leaf = f"({leaf}) {rng.choice(('AND', 'OR'))} ({other})"
    pattern += f" WHERE {leaf}"
    mode = rng.choices(("envelope", "proj", "count"), weights=(3, 2, 2))[0]
    if mode == "proj":
        return pattern + " RETURN " + ", ".join(_projection(rng, v) for v in ("a", "b"))
    if mode == "count":
        return pattern + " RETURN a.entity_id AS aid, COUNT(b) AS c"
    return pattern


def _gen_bare_dimensions(rng: random.Random, _vals: _Values) -> str:
    """Exercise the Entity-spine resolver, independently of typed predicates."""
    value = rng.choice(("gridkin", "no-such-playground"))
    return f'MATCH (n) WHERE n.dimensions["tap.playground"] = {_q(value)} RETURN n'


def _gen_union(rng: random.Random, vals: _Values) -> str:
    """`MATCH (a:L1) MATCH (b:L2) [WHERE p]` — deduplicated envelope union.

    Modeled only in the RETURN-omitted envelope form; the one global WHERE is
    scoped per clause (a leaf on a variable a clause does not bind is not applied
    to it).
    """
    query = (
        f"MATCH (a:{rng.choice(_LABELS)}{_gen_inline_map(rng, vals)})"
        f" MATCH (b:{rng.choice(_LABELS)}{_gen_inline_map(rng, vals)})"
    )
    if rng.random() < 0.6:
        query += f" WHERE {_gen_predicate(rng, rng.choice(('a', 'b')), vals)}"
    return query


def _gen_query(rng: random.Random, nodes: list[dict[str, Any]]) -> str:
    vals = _sample_values(nodes)
    family = rng.choices(("typescan", "chain", "union", "temporal", "bare-dimensions"), weights=(6, 3, 1, 2, 2))[0]
    if family == "typescan":
        return _gen_typescan(rng, vals)
    if family == "chain":
        return _gen_chain(rng, vals)
    if family == "temporal":
        return _gen_temporal(rng, vals)
    if family == "bare-dimensions":
        return _gen_bare_dimensions(rng, vals)
    return _gen_union(rng, vals)


# ---------------------------------------------------------------------------
# RETURN-refusal lanes (tap#1558, tap#1562, tap#1565)
# ---------------------------------------------------------------------------
#
# These shapes live OUTSIDE `_gen_query`, on their own RNG streams, on purpose.
# Every committed seed replays from `random.Random(graph_seed)` alone
# (req-gridkin-property-fuzz-1), and the campaign ledger's rows and persisted
# defects are measured over that one stream (req-gridkin-fuzz-campaign): a new
# family or a new branch inside `_gen_query` / `_gen_union` would shift every
# later draw, so an old ledger seed would no longer regenerate the query it
# recorded and the trend would compare bands drawn from different generators.
# So the campaign's band stays exactly what it was, and the per-commit gate runs
# these lanes beside each generated graph instead, seeded from a string derived
# from the graph seed (still replayable from the seed alone).


def _refusal_rng(seed: int, lane: str) -> random.Random:
    """A lane's own seeded stream: replayable from (lane, seed), disjoint from the case stream."""
    return random.Random(f"{lane}:{seed}")  # nosec B311 # NOSONAR: seeded, replayable test-data generator, not security


def _union_clauses(rng: random.Random, vals: _Values, n: int) -> tuple[str, list[str]]:
    """`MATCH (v0:L) MATCH (v1:L) ...` — sometimes the same label twice — and the variables."""
    names = ["a", "b", "c"][:n]
    labels = [rng.choice(_LABELS) for _ in names]
    if rng.random() < 0.3:
        labels[1] = labels[0]  # the same type in two clauses (tap#1565)
    clauses = " ".join(f"MATCH ({v}:{lab}{_gen_inline_map(rng, vals)})" for v, lab in zip(names, labels))
    return clauses, names


def _gen_union_row_projection(rng: random.Random, vals: _Values) -> str:
    """A row projection over two or three MATCH clauses: refused before dispatch (shape-12).

    Ragged rows (each clause projecting its own columns), one clause projected and the
    others not (the `{}` rows), an aggregate, with or without a WHERE.
    """
    query, names = _union_clauses(rng, vals, rng.choice((2, 2, 3)))
    if rng.random() < 0.5:
        query += f" WHERE {_gen_predicate(rng, rng.choice(names), vals)}"
    if rng.random() < 0.25:
        return query + f" RETURN COUNT({rng.choice(names)}) AS n"
    projected = rng.sample(names, rng.randint(1, len(names)))
    return query + " RETURN " + ", ".join(_projection(rng, v) for v in projected)


def _gen_union_order_limit(rng: random.Random, vals: _Values) -> str:
    """ORDER BY and/or LIMIT over a union, in every RETURN form: refused (shape-12)."""
    query, names = _union_clauses(rng, vals, rng.choice((2, 3)))
    form = rng.choice(("omitted", "bare", "proj"))
    var = rng.choice(names)
    if form == "proj":
        query += f" RETURN {var}.data.severity_score AS sev"
        order = "sev"
    else:
        if form == "bare":
            query += " RETURN " + ", ".join(names)
        order = f"{var}.data.severity_score"
    tail = rng.choice(("order", "limit", "both"))
    if tail in ("order", "both"):
        query += f" ORDER BY {order}{rng.choice(('', ' DESC'))}"
    if tail in ("limit", "both"):
        query += f" LIMIT {rng.randint(0, 3)}"
    return query


def _gen_union_graph(rng: random.Random, vals: _Values) -> str:
    """The remedy shape-12 names: a bare RETURN of every clause variable is the union as a graph."""
    query, names = _union_clauses(rng, vals, rng.choice((2, 3)))
    if rng.random() < 0.5:
        query += f" WHERE {_gen_predicate(rng, rng.choice(names), vals)}"
    return query + " RETURN " + ", ".join(names)


# RETURN paths outside the v1 projection boundary (row-materialization-16), each refused on every
# row shape before any SQL. `{v}` is the variable.
_NON_PROJECTABLE = (
    '{v}["name"]',
    '{v}.dimensions["tap.playground"]',
    "{v}.dimensions.zone",
    '{v}.data.tags["k"]',
    "{v}.display.name",
    "{v}.data",
)


def _gen_non_projectable_return(rng: random.Random, vals: _Values) -> str:
    """A row projection naming a non-projectable path, on a type scan or a single hop (tap#1558)."""
    if rng.random() < 0.5:
        query = f"MATCH (a:{rng.choice(_LABELS)})"
        names = ["a"]
    else:
        query = f"MATCH (a:{rng.choice(_LABELS)}){_edge_step(rng)}(b:{rng.choice(_LABELS)})"
        names = ["a", "b"]
    var = rng.choice(names)
    bad = rng.choice(_NON_PROJECTABLE).format(v=var) + " AS bad"
    items = [bad]
    if rng.random() < 0.5:
        items.insert(rng.randint(0, 1), _projection(rng, rng.choice(names)))
    return query + " RETURN " + ", ".join(items)


def return_refusal_queries(seed: int, nodes: list[dict[str, Any]]) -> list[str]:
    """The union and projection-boundary refusals, plus the union graph control, for one graph.

    Every query is one the oracle MODELS: three spec refusals (`OracleRefusal`) and one
    graph envelope. So each must come back `agree` from `run_query` — the executor refusing
    with the spec's phrase, or answering the same graph — and anything else is a finding.
    Literals bind to the graph's own values, as in the main generator.
    """
    rng = _refusal_rng(seed, "return-refusals")
    vals = _sample_values(nodes)
    return [
        _gen_union_row_projection(rng, vals),
        _gen_union_row_projection(rng, vals),
        _gen_union_order_limit(rng, vals),
        _gen_union_graph(rng, vals),
        _gen_non_projectable_return(rng, vals),
    ]


def mixed_return_rejection_queries(seed: int) -> list[tuple[str, str]]:
    """RETURNs mixing a bare variable with field paths or aggregates, on every shape (returns-7).

    Refused at parse, so there is no AST for the oracle and no differential: like
    `duplicate_inline_rejection_queries`, this lane asserts the refusal and its phrase. Each
    entry is `(query, phrase)`; a path variable carries its own remedy, so its own phrase.
    The bare item lands first or last, one or two of them.
    """
    rng = _refusal_rng(seed, "mixed-return")
    lab = [rng.choice(_LABELS) for _ in range(3)]
    edge = rng.choice(_EDGE_TYPES)

    def mix(bare: list[str], other: list[str]) -> str:
        items = [*other, *bare] if rng.random() < 0.5 else [*bare, *other]
        return ", ".join(items)

    proj = "a.data.kind AS kind"
    mixed = "RETURN mixes the whole variable"
    return [
        (f"MATCH (a:{lab[0]}) RETURN {mix(['a'], [proj])}", mixed),
        (f"MATCH (a:{lab[0]}) RETURN {mix(['a'], [proj])} ORDER BY kind LIMIT 2", mixed),
        (f"MATCH (a:{lab[0]}) WHERE a.data.is_open = true RETURN {mix(['a'], ['a.entity_id AS a_id'])}", mixed),
        (f"MATCH (a) RETURN {mix(['a'], [proj])}", mixed),
        (f"MATCH (a:{lab[0]})-[:{edge}]->(b:{lab[1]}) RETURN {mix(['b'], [proj])}", mixed),
        (
            f"MATCH (a:{lab[0]})-[:{edge}]->(b:{lab[1]})-[:{edge}]->(c:{lab[2]}) "
            f"RETURN {mix(['a', 'c'], ['b.name AS bn'])}",
            mixed,
        ),
        (f"MATCH (a:{lab[0]})-[:{edge}]->(b:{lab[1]}) RETURN {mix(['a'], ['COUNT(b) AS n'])}", mixed),
        (f"MATCH (a:{lab[0]}) RETURN {mix(['a'], ['COUNT(a) AS n'])}", mixed),
        (
            f"MATCH (a:{lab[0]}) OPTIONAL MATCH (a)-[:{edge}]->(b:{lab[1]}) RETURN {mix(['a'], ['COUNT(b) AS n'])}",
            mixed,
        ),
        (f"MATCH (a:{lab[0]}) MATCH (b:{lab[1]}) RETURN {mix(['a'], ['b.name AS bn'])}", mixed),
        (f"MATCH p = (a:{lab[0]})-[:{edge}]->(b:{lab[1]}) RETURN {mix(['p'], ['a.name AS an'])}", "is a path variable"),
    ]


# ---------------------------------------------------------------------------
# Case assembly (seedable, replayable)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One seeded graph plus the batch of queries generated against it.

    Every query runs read-only against the one seeded graph, so a whole batch
    shares a single (expensive) DB seed — many differentials per truncation.
    """

    graph_seed: int
    document: dict[str, Any]
    nodes: list[dict[str, Any]]
    queries: tuple[str, ...]

    @property
    def case_id(self) -> str:
        return f"g{self.graph_seed}"


def build_cases(base_seed: int, n_graphs: int, queries_per_graph: int) -> list[Case]:
    """Deterministically build `n_graphs` cases, each with `queries_per_graph` queries.

    Graph `i` derives entirely from `random.Random(base_seed + i)`: first the
    graph, then its queries, off the same stream — so the whole case replays from
    `base_seed + i` alone.
    """
    cases: list[Case] = []
    for i in range(n_graphs):
        seed = base_seed + i
        rng = random.Random(seed)
        document, nodes = _gen_graph(rng)
        queries = tuple(_gen_query(rng, nodes) for _ in range(queries_per_graph))
        cases.append(Case(graph_seed=seed, document=document, nodes=nodes, queries=queries))
    return cases


# ---------------------------------------------------------------------------
# Execution: seed once, then diff executor vs oracle per query
# ---------------------------------------------------------------------------


def seed_document(document: dict[str, Any]) -> None:
    """Import a generated graph through the real GRIFT path.

    Mirrors `gridkin/runner.py::_seed_fixture`'s production seeding and its
    fail-loud error discipline (`result.success` alone can miss a partially
    rejected import — a bad fixture must not fake-green). No soft-delete
    directives: the fuzzer never tombstones.

    The header is written here, not by the generator: `build_header` reads the
    spine and type versions from the database, and cases are built at pytest
    collection time with no database. It is set on `document` in place, so a
    divergence report prints the document exactly as it was imported.
    """
    document["metadata"] = build_header(document)
    result = grift_import(document, dangling_edge_mode="strict")  # TAP-AUTHZ-COV: pytest-only fuzz seed
    if not result.success or result.errors:
        messages = [issue.message for issue in result.errors]
        raise AssertionError(f"fuzz fixture did not import cleanly (success={result.success}): {messages}")


@dataclass(frozen=True)
class QueryOutcome:
    """The differential verdict for one generated query."""

    query: str
    status: str  # "agree" | "diverge" | "unmodeled" | "rejected"
    detail: str = ""


def run_query(document: dict[str, Any], query: str) -> QueryOutcome:
    """Run one generated query through the executor and the oracle; diff them.

    - `agree`     — executor and oracle computed the same identity/row set, or
      both refused: the oracle raised `OracleRefusal` (the spec requires a
      refusal) and the executor refused with the phrase that refusal names.
    - `diverge`   — they disagree: a translation-fidelity bug in one engine. That
      includes the executor ANSWERING a query the spec refuses (an
      under-rejection), and refusing it for a different reason than the spec's.
    - `unmodeled` — the oracle does not model the shape (honest skip, not a green).
    - `rejected`  — the executor refused a query the oracle *does* model: an
      over-rejection bug (a well-typed generator should never trip this; if it
      does, it is a real finding, not a skip).
    - `crashed`   — the executor raised something OTHER than a clean
      `SearchExecutionError` (e.g. it emitted invalid SQL and Postgres raised).
      Emitting broken SQL is always a defect: a query is either answered or
      cleanly rejected, never crashed. Reported as a failure, never swallowed.

    A query the shared parser refuses has no AST for the oracle to judge: it is
    `unmodeled` here, and parse-time refusals are asserted by their own rejection
    lanes (`duplicate_inline_rejection_queries`, `mixed_return_rejection_queries`).
    """
    try:
        result = explain_gryphon_raw(  # TAP-AUTHZ-COV: pytest-only fuzz harness, not a production path
            query, {}, db_alias="default", layer="full", clock=lambda: FUZZ_NOW
        )
    except SearchExecutionError as exc:
        # Differentiate an out-of-surface shape from a genuine over-rejection by
        # asking whether the oracle even models the query.
        try:
            evaluate(parse_gryphon(query), Graph.from_grift(document), {}, clock=FUZZ_NOW)
        except GryphonParseError:
            return QueryOutcome(query, "unmodeled", f"refused at parse (no AST for the oracle): {exc}")
        except OracleUnmodeled:
            return QueryOutcome(query, "unmodeled", f"executor-rejected + oracle-unmodeled: {exc}")
        except OracleRefusal as refusal:
            if refusal.phrase.lower() in str(exc).lower():
                return QueryOutcome(query, "agree")
            return QueryOutcome(
                query,
                "diverge",
                f"  the spec refuses this query ({refusal.reason}) with a message containing "
                f"{refusal.phrase!r}, but the executor refused it with:\n  {exc}",
            )
        return QueryOutcome(query, "rejected", f"executor rejected a query the oracle models: {exc}")
    except Exception as exc:  # noqa: BLE001 — a non-clean executor failure is a finding, not a harness crash
        return QueryOutcome(query, "crashed", f"{type(exc).__name__}: {exc}")

    actual = result["envelope"]
    try:
        parsed = parse_gryphon(query)
        oracle = evaluate(parsed, Graph.from_grift(document), {}, clock=FUZZ_NOW)
    except OracleUnmodeled as exc:
        return QueryOutcome(query, "unmodeled", str(exc))
    except OracleRefusal as refusal:
        return QueryOutcome(
            query,
            "diverge",
            f"  the spec refuses this query ({refusal.reason}), but the executor answered it:\n"
            f"  rows={actual.get('rows')}\n  nodes={len(actual.get('nodes', []))} edges={len(actual.get('edges', []))}",
        )

    agrees, detail = _oracle_agrees(oracle, parsed, actual)
    return QueryOutcome(query, "agree" if agrees else "diverge", "" if agrees else detail)


def render_failure(case: Case, outcome: QueryOutcome) -> str:
    """A fully self-contained, replayable divergence report."""
    return (
        f"\n=== GRYPHON FUZZ DIVERGENCE ({outcome.status}) ===\n"
        f"replay: random.Random({case.graph_seed}) — regenerates this exact graph + query batch\n"
        f"query:\n  {outcome.query}\n"
        f"detail:\n{outcome.detail}\n"
        f"GRIFT graph:\n{json.dumps(case.document, indent=2, ensure_ascii=False)}\n"
        f"=== end divergence ===\n"
    )
