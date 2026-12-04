"""An independent reference oracle for Gryphon, authored from the language spec.

Gryphon is a compiler: it translates a parsed AST into SQL over a Postgres
schema TAP owns. Gridkin's existing oracles (envelope + SQL snapshot) are
hand-authored expected files — and a captured expected nobody read cannot catch
a bug the executor already has (`req-gridkin-oracle-assertion`). This module is
the mechanical, authoring-independent complement: a *second* Gryphon engine that
interprets the **same parsed AST** over plain Python objects loaded from the
**same GRIFT fixture**, and whose answer is diffed against the SQL-compiled
executor's. The model IS the oracle — no per-scenario expected to hand-review.

Load-bearing discipline (do not violate):

- **Authored from the spec, never from `tap_grid/gryphon/executor.py`.** Sharing
  the AST and parser is fine — they sit upstream of the AST→SQL translation, which
  is the bug surface. Sharing one line of ORM-lowering logic would reintroduce
  common-mode failure and turn the oracle into a mirror. The semantics here come
  from `tap_grid/specs/spec-grid-traversal-language.md`.
- **Right altitude: identities and projected values, not serialization.** The
  oracle asserts *which* nodes/edges (by `entity_id`) an envelope query returns,
  and *what* rows a projection returns — the correctness claim the envelope-WHERE
  silent-drop defect violates. It does not re-check spine serialization, edge-name
  format, or version numbers; the committed envelope snapshot already pins those.
- **No silent caps.** A query shape the oracle does not yet model raises
  `OracleUnmodeled`; the runner records the skip loudly rather than fake-greening.
- **A refusal is an answer.** A query the spec says the engine must refuse raises
  `OracleRefusal`, carrying the stable phrase of the refusal: the engine agrees
  by refusing with it, and diverges by answering. It is never a skip.

NULL semantics (the subtle, load-bearing part — spec regex/type-strictness §§):
the executor lowers predicates to Django `Q` → **SQL three-valued logic** for a
null *field* value, but applies a deliberate **two-valued short-circuit for a
null *literal* operand** (`x = null` compiles to a genuine-FALSE contradiction,
not UNKNOWN). So this oracle evaluates predicates in Kleene 3VL (TRUE / FALSE /
NULL) with the null-literal operand short-circuited to FALSE, and includes a row
iff the top-level predicate is TRUE. A naive "null → False at the leaf" model
would disagree with the executor under `NOT` / `OR`.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from tap_grid.gryphon.ast_nodes import (
    AggregateReturnItem,
    AndPred,
    Comparison,
    DotStep,
    FieldPath,
    GryphonAST,
    InComparison,
    IsNullComparison,
    KeyStep,
    NotExistsClause,
    NotPred,
    ObservationComparison,
    OrPred,
    ParamRef,
    PathPattern,
    Predicate,
    ReturnItem,
    TemporalComparison,
    NowRef,
)

# ---------------------------------------------------------------------------
# Unmodeled-shape signal
# ---------------------------------------------------------------------------


class OracleUnmodeled(Exception):
    """Raised when a query uses a shape the reference oracle does not yet model.

    The runner catches this and records a loud per-scenario skip — the oracle
    asserts on what it models and names what it does not, never fake-greening an
    unmodeled path (`req-gridkin`-style no-silent-caps discipline).
    """


class OracleRefusal(Exception):
    """Raised when the spec says the engine must REFUSE the query: the oracle's answer is "no answer".

    A refusal is a modeled outcome, not a skip. `OracleUnmodeled` says "I cannot judge this"; this
    says "the correct result is a refusal", so an executor that answers instead is a divergence, and
    an executor that refuses agrees. `phrase` is the stable fragment of the refusal the spec names
    (matched case-insensitively against the executor's message), so a refusal for a different
    reason is told apart from the one the spec requires.
    """

    def __init__(self, reason: str, phrase: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.phrase = phrase


# ---------------------------------------------------------------------------
# The in-memory graph model (built from the same GRIFT fixture the runner seeds)
# ---------------------------------------------------------------------------

# Spine fields addressable as `n.<field>` (Entity row). `dimensions` is JSON and
# may be walked into (`n.dimensions.zone`); the scalar spine fields cannot.
_SPINE_FIELDS = frozenset(
    {
        "entity_id",
        "entity_type",
        "name",
        "dimensions",
        "version",
        "deleted_at",
        "originating_grid_id",
        "created_at",
        "updated_at",
    }
)


@dataclass(frozen=True)
class NodeRecord:
    """One node: its Entity spine surface plus its per-model `data` lane."""

    entity_id: str
    entity_type: str
    name: str | None
    dimensions: dict[str, Any]
    data: dict[str, Any]
    deleted: bool


@dataclass(frozen=True)
class EdgeRecord:
    """One edge: endpoints, type, inline properties, and liveness."""

    entity_id: str
    from_id: str
    to_id: str
    edge_type: str
    properties: dict[str, Any]
    deleted: bool


@dataclass
class Graph:
    """A tiny graph over plain Python objects — the oracle's substrate.

    Built from the identical GRIFT document the runner seeds into Postgres, so
    both engines answer over the same ground truth.
    """

    nodes: dict[str, NodeRecord] = field(default_factory=dict)
    edges: list[EdgeRecord] = field(default_factory=list)

    @classmethod
    def from_grift(cls, document: dict[str, Any], soft_deleted: frozenset[str] = frozenset()) -> Graph:
        """Load a graph from a GRIFT batch document.

        `soft_deleted` is the set of entity_ids the scenario tombstones after
        import (the runner's `soft_delete` directive); those nodes/edges are
        marked deleted and excluded from results, mirroring the executor's
        `deleted_at IS NULL` filter.
        """
        graph = cls()
        for batch in document.get("batches", []):
            # The batch itself is a registered node type, so a whole-population
            # labelless `MATCH (n)` scan includes it. Load it as a node.
            batch_entity = batch.get("batch_entity")
            if batch_entity is not None:
                beid = batch_entity["entity_id"]
                graph.nodes[beid] = NodeRecord(
                    entity_id=beid,
                    entity_type=batch_entity["entity_type"],
                    name=batch_entity.get("name"),
                    dimensions=batch_entity.get("dimensions", {}) or {},
                    data=batch.get("batch_node", {}) or {},
                    deleted=beid in soft_deleted,
                )
            for raw in batch.get("nodes", []):
                entity = raw["entity"]
                data = raw.get("node", {})
                eid = entity["entity_id"]
                graph.nodes[eid] = NodeRecord(
                    entity_id=eid,
                    entity_type=entity["entity_type"],
                    name=entity.get("name"),
                    dimensions=entity.get("dimensions", {}) or {},
                    data=data,
                    deleted=eid in soft_deleted,
                )
            for raw in batch.get("edges", []):
                entity = raw["entity"]
                edge = raw["edge"]
                eid = entity["entity_id"]
                graph.edges.append(
                    EdgeRecord(
                        entity_id=eid,
                        from_id=edge["from_entity_id"],
                        to_id=edge["to_entity_id"],
                        edge_type=edge["edge_type"],
                        properties=edge.get("properties", {}) or {},
                        deleted=(
                            eid in soft_deleted
                            or edge["from_entity_id"] in soft_deleted
                            or edge["to_entity_id"] in soft_deleted
                        ),
                    )
                )
        return graph

    def live_nodes(self) -> list[NodeRecord]:
        return [n for n in self.nodes.values() if not n.deleted]

    def live_edges(self) -> list[EdgeRecord]:
        return [e for e in self.edges if not e.deleted]


# ---------------------------------------------------------------------------
# Kleene three-valued logic: TRUE / FALSE / NULL(=None)
# ---------------------------------------------------------------------------
#
# A predicate evaluates to one of True / False / None. A row is included iff the
# top-level predicate is True (`is True`). Matches SQL: NULL is not TRUE, so it
# drops from a positive filter, and propagates through NOT/OR/AND per Kleene.

_MISSING = object()  # a field/key that is absent — distinct from a stored null


def _kleene_and(a: bool | None, b: bool | None) -> bool | None:
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _kleene_or(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def _kleene_not(a: bool | None) -> bool | None:
    if a is None:
        return None
    return not a


# ---------------------------------------------------------------------------
# Field-path resolution (lanes: spine / data / dimensions)
# ---------------------------------------------------------------------------


def _resolve_value(value: Any, inputs: dict[str, Any]) -> Any:
    """Resolve a literal or `$param` reference to a concrete Python value."""
    if isinstance(value, ParamRef):
        if value.name not in inputs:
            raise OracleUnmodeled(f"unbound param ${value.name}")
        return inputs[value.name]
    return value


def _walk_json(container: Any, steps: tuple[Any, ...]) -> Any:
    """Walk DotStep/KeyStep into a JSON container. Missing key → NULL (None).

    IndexStep / WildcardStep (array access) are not modeled yet.
    """
    current = container
    for step in steps:
        if current is None:
            return None
        if isinstance(step, (DotStep, KeyStep)):
            key = step.name if isinstance(step, DotStep) else step.key
            if not isinstance(current, dict):
                return None
            current = current.get(key, None)
        else:
            raise OracleUnmodeled("array index/wildcard field path")
    return current


def _walk_json_spine(container: Any, steps: tuple[Any, ...]) -> Any:
    """Resolve the steps AFTER a JSON-typed spine field (`dimensions`).

    `Entity.dimensions` is a **flat** object by construction (`req-grid-dimension-em`:
    "a flat JSON object, not nested namespace objects", whose keys are "namespaced
    keys separated by `.`"). TAP's house dimension keys are therefore dotted —
    `tap.cloud`, `tap.playground`, `git.host` — while a dot in a Gryphon property
    path means "one level deeper". Those two facts collide.

    **Ruled 2026-09-23 by the owner (`Issue# 781 - tap`, option a):** a path of
    MORE THAN ONE step after `dimensions` is REFUSED by the engine with an error
    naming the bracketed form, and is never reinterpreted as a whole key
    (`req-grid-dimension-query-form`, `req-grid-traversal-lang-envelope-paths-9`).
    One step is legal in either spelling and names one key.
    This rule applies to labelled and bare scans alike; neither uses nested
    walking for the spine, while ordinary data JSON keeps `_walk_json`.

    So this oracle models exactly one step, and refuses to model more. It does not
    raise the engine's error, because the runner never consults the oracle on a
    rejection scenario (`_check_oracle` returns early on `expected_error`) — a
    multi-step path reaching here therefore came from the FUZZ GENERATOR, not from
    a hand-authored scenario, and the honest answer is "not modelled" rather than a
    value. `OracleUnmodeled` is the existing channel for that and skips the
    comparison instead of asserting something false.

    Two earlier versions of this function were both wrong in ways worth recording,
    because each looked correct:

    - It first routed `dimensions` through the per-step `_walk_json`, which is the
      executor's B2 defect exactly. An oracle that walks per-step AGREES with the
      bug and would report the executor's repair as a regression.
    - It was then changed to join a run of dot-steps into one key — the rival
      design, which the owner considered and DECLINED. Modelling that here would
      make the lane green against an engine implementing the opposite rule.

    The lesson (`Issue# 779 - tap`): the judge can carry the same defect as the
    thing it judges, so a green differential lane is only as strong as the oracle
    has been checked to be.
    """
    if len(steps) > 1:
        raise OracleUnmodeled("multi-step path into a JSON spine field (refused by the engine)")

    for step in steps:
        if isinstance(step, DotStep):
            key = step.name
        elif isinstance(step, KeyStep):
            key = step.key
        else:
            raise OracleUnmodeled("array index/wildcard field path")
        if not isinstance(container, dict):
            return None
        return container.get(key, None)

    return container


def _resolve_field(field_path: FieldPath, record: NodeRecord) -> Any:
    """Resolve a node field path to its value (None == NULL/unobserved).

    Lane rules (spec `req-grid-traversal-lang-envelope-paths`):
      - `n.<spinefield>`      → Entity spine
      - `n.data.<...>`        → per-model data lane (may walk into JSON)
      - `n.dimensions.<key>`  → JSON key inside the spine `dimensions`, whose
        dot-runs segment as ONE flat key (`_walk_json_spine`)
    """
    steps = field_path.steps
    if not steps:
        # Bare variable reference in a predicate is not a scalar; unsupported.
        raise OracleUnmodeled("bare-variable predicate operand")
    first = steps[0]
    if not isinstance(first, DotStep):
        raise OracleUnmodeled("non-dot first field step")
    head = first.name
    rest = steps[1:]

    if head == "data":
        return _walk_json(record.data, rest)
    if head == "display":
        raise OracleUnmodeled("display-lane field path")
    if head in _SPINE_FIELDS:
        if head == "entity_id":
            base: Any = record.entity_id
        elif head == "entity_type":
            base = record.entity_type
        elif head == "name":
            base = record.name
        elif head == "dimensions":
            # JSON-typed spine field: dot-RUN segmentation, not a per-step walk
            # (req-grid-traversal-lang-envelope-paths-9).
            return _walk_json_spine(record.dimensions, rest)
        elif head == "deleted_at":
            base = None  # live records only reach here; deleted are pre-filtered
        else:
            # version / originating_grid_id / timestamps — not used in result-set
            # predicates in the corpus; refuse rather than guess.
            raise OracleUnmodeled(f"spine field predicate on {head!r}")
        if rest:
            raise OracleUnmodeled(f"cannot walk into scalar spine field {head!r}")
        return base
    # An unprefixed non-spine field is a parse-time error in the real language;
    # it should never reach a valid result scenario.
    raise OracleUnmodeled(f"unrecognized field-path head {head!r}")


# ---------------------------------------------------------------------------
# Predicate evaluation (Kleene 3VL)
# ---------------------------------------------------------------------------

_COMPARATORS = {
    "=": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    ">=": lambda a, b: a >= b,
}


def _eval_comparison(pred: Comparison, record: NodeRecord, inputs: dict[str, Any]) -> bool | None:
    literal = _resolve_value(pred.value, inputs)
    # Null-literal short-circuit (two-valued): `x OP null` is genuine FALSE, not
    # UNKNOWN — the deliberate divergence owned by the null short-circuit.
    if literal is None:
        return False
    value = _resolve_field(pred.field_path, record)
    if value is None:
        return None  # null field vs non-null literal → UNKNOWN (SQL 3VL)

    op = pred.op
    if op in _COMPARATORS:
        try:
            return _COMPARATORS[op](value, literal)
        except TypeError as exc:
            # Mismatched Python types (e.g. int vs str). The executor would have
            # rejected this at the type-strictness gate before running, so a
            # result scenario should never reach here.
            raise OracleUnmodeled(f"cross-type comparison {value!r} {op} {literal!r}") from exc
    if op in ("starts_with", "ends_with", "contains"):
        if not isinstance(value, str) or not isinstance(literal, str):
            raise OracleUnmodeled("string op on non-string operand")
        if op == "starts_with":
            return value.startswith(literal)
        if op == "ends_with":
            return value.endswith(literal)
        return literal in value
    if op == "regex":
        if not isinstance(value, str) or not isinstance(literal, str):
            raise OracleUnmodeled("regex op on non-string operand")
        # Search semantics (substring), Postgres POSIX. Python `re` agrees with
        # POSIX on the corpus's patterns; a genuine divergence surfaces as a
        # disagreement to investigate rather than a silent pass.
        try:
            return re.search(literal, value) is not None
        except re.error as exc:
            raise OracleUnmodeled(f"regex not expressible in Python re: {literal!r}") from exc
    raise OracleUnmodeled(f"comparison op {op!r}")


def _eval_in(pred: InComparison, record: NodeRecord, inputs: dict[str, Any]) -> bool | None:
    value = _resolve_field(pred.field_path, record)
    if value is None:
        return None  # null field → UNKNOWN
    members = [_resolve_value(v, inputs) for v in pred.values]
    for m in members:
        if m is None:
            continue  # null members are stripped (two-valued): they never match
        try:
            if value == m:
                return True
        except TypeError:
            continue
    # Non-null value, no member matched. Gryphon strips null members before
    # lowering (`field__in=[non-null...]`), so this is a genuine FALSE, not SQL's
    # NULL — the deliberate two-valued divergence (`NOT (x IN [m, null])` keeps
    # non-members). Pinned by the `in_lists` not-over-in-null-member scenario.
    return False


# ---------------------------------------------------------------------------
# Temporal offset comparison (req-grid-traversal-lang-temporal-offset)
# ---------------------------------------------------------------------------
#
# `base +/- hours(x) <op> now() | $instant`, authored from the spec: the base is shifted by
# whole hours and compared with the clock or a supplied instant. A NULL base never satisfies
# the comparison and NOT of it is TRUE, so the leaf is a two-valued FALSE for a null base, not
# UNKNOWN (the spec defines this, not sibling parity). A null offset, a null instant and a
# lookup that does not select exactly one row are ERRORS in the engine; this oracle has no
# error channel inside a result scenario, so it names them unmodeled instead of guessing.


@dataclass(frozen=True)
class _TemporalEnv:
    """The per-evaluation state a temporal leaf reads: the scenario clock and resolved lookups."""

    now: datetime | None
    lookups: dict[str, NodeRecord]


_TEMPORAL_ENV: ContextVar[_TemporalEnv | None] = ContextVar("gridkin_oracle_temporal_env", default=None)


def _parse_instant(value: Any, what: str) -> datetime:
    """An aware datetime from an ISO-8601 string or datetime; anything else is not modeled."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise OracleUnmodeled(f"{what} is not an ISO-8601 date-time: {value!r}") from exc
    else:
        raise OracleUnmodeled(f"{what} is not a date-time: {value!r}")
    if parsed.tzinfo is None:
        raise OracleUnmodeled(f"{what} is a naive date-time")
    return parsed


def _eval_temporal(pred: TemporalComparison, record: NodeRecord, inputs: dict[str, Any]) -> bool | None:
    env = _TEMPORAL_ENV.get()
    if env is None:
        raise OracleUnmodeled("temporal comparison evaluated without an environment")
    raw_base = _resolve_field(pred.offset.base, record)
    if raw_base is None:
        return False  # a null base never satisfies the comparison; NOT of it is TRUE
    base = _parse_instant(raw_base, "temporal base")

    hours = pred.offset.hours
    if isinstance(hours, FieldPath):
        source = env.lookups.get(hours.variable)
        if source is None:
            raise OracleUnmodeled(f"hours() reads unresolved lookup {hours.variable!r}")
        count = _resolve_field(hours, source)
    else:
        count = _resolve_value(hours, inputs)
    if count is None:
        raise OracleUnmodeled("null offset (an error in the engine)")
    if isinstance(count, bool) or not isinstance(count, int):
        raise OracleUnmodeled(f"non-integer hours {count!r} (an error in the engine)")

    if isinstance(pred.operand, NowRef):
        if env.now is None:
            raise OracleUnmodeled("now() without a scenario clock")
        instant = env.now
    else:
        supplied = _resolve_value(pred.operand, inputs)
        if supplied is None:
            raise OracleUnmodeled("null instant (an error in the engine)")
        instant = _parse_instant(supplied, "supplied instant")

    shift = timedelta(hours=count)
    shifted = base + shift if pred.offset.sign == "+" else base - shift
    return _COMPARATORS[pred.op](shifted, instant)


def _same_value(stored: Any, wanted: Any) -> bool:
    """Equality that keeps bool and int apart (``1 == True`` in Python; the engine is type-strict)."""
    return stored == wanted and isinstance(stored, bool) == isinstance(wanted, bool)


def resolve_lookups(ast: GryphonAST, graph: Graph, inputs: dict[str, Any]) -> dict[str, NodeRecord]:
    """Each LOOKUP's one live row: nodes of the label whose data matches every key.

    Zero or several rows is an engine error, which a result scenario cannot contain, so it is
    named unmodeled here rather than guessed.
    """
    out: dict[str, NodeRecord] = {}
    for lc in ast.lookup_clauses:
        wanted = {key: _resolve_value(value, inputs) for key, value in lc.props.items()}
        rows = [
            n
            for n in graph.live_nodes()
            if n.entity_type == lc.label and all(_same_value(n.data.get(k), v) for k, v in wanted.items())
        ]
        if len(rows) != 1:
            raise OracleUnmodeled(f"LOOKUP {lc.variable} selects {len(rows)} rows (an error in the engine)")
        out[lc.variable] = rows[0]
    return out


def eval_predicate(pred: Predicate | None, record: NodeRecord, inputs: dict[str, Any]) -> bool | None:
    """Evaluate a WHERE predicate over one bound node in Kleene 3VL."""
    if pred is None:
        return True
    if isinstance(pred, Comparison):
        return _eval_comparison(pred, record, inputs)
    if isinstance(pred, InComparison):
        return _eval_in(pred, record, inputs)
    if isinstance(pred, IsNullComparison):
        is_null = _resolve_field(pred.field_path, record) is None
        return (not is_null) if pred.negated else is_null
    if isinstance(pred, ObservationComparison):
        is_null = _resolve_field(pred.field_path, record) is None
        return is_null if pred.kind == "unknown" else (not is_null)
    if isinstance(pred, TemporalComparison):
        return _eval_temporal(pred, record, inputs)
    if isinstance(pred, AndPred):
        return _kleene_and(eval_predicate(pred.left, record, inputs), eval_predicate(pred.right, record, inputs))
    if isinstance(pred, OrPred):
        return _kleene_or(eval_predicate(pred.left, record, inputs), eval_predicate(pred.right, record, inputs))
    if isinstance(pred, NotPred):
        return _kleene_not(eval_predicate(pred.operand, record, inputs))
    raise OracleUnmodeled(f"predicate leaf {type(pred).__name__}")


# ---------------------------------------------------------------------------
# Predicate variable scoping (mirrors the executor's per-clause WHERE filter)
# ---------------------------------------------------------------------------


def _predicate_vars(pred: Predicate | None) -> set[str]:
    """Collect every variable a predicate references."""
    if pred is None:
        return set()
    if isinstance(pred, (Comparison, InComparison, IsNullComparison, ObservationComparison)):
        return {pred.field_path.variable}
    if isinstance(pred, TemporalComparison):
        return {pred.offset.base.variable}  # the lookup variable is a scalar source, not a binding
    if isinstance(pred, (AndPred, OrPred)):
        return _predicate_vars(pred.left) | _predicate_vars(pred.right)
    if isinstance(pred, NotPred):
        return _predicate_vars(pred.operand)
    return set()


def _multi_var_predicate(pred: Predicate | None) -> bool:
    """True if the predicate spans more than one variable (needs a joint binding)."""
    return len(_predicate_vars(pred)) > 1


# ---------------------------------------------------------------------------
# Binding enumeration over a single PathPattern
# ---------------------------------------------------------------------------

Binding = dict[str, NodeRecord]  # node-variable → record (plus __edges__ side channel)


@dataclass
class PatternMatch:
    """One realized pattern instance: the node/edge records it touched."""

    node_vars: dict[str, NodeRecord]
    node_ids: list[str]
    edge_ids: list[str]
    edge_records: list[EdgeRecord]


def _node_matches(node_pat: Any, record: NodeRecord, inputs: dict[str, Any]) -> bool:
    if node_pat.label is not None and record.entity_type != node_pat.label:
        return False
    # Maps arrive through the validated parser: repeated authored keys are
    # refused BEFORE dict reduction. The oracle never interprets last-wins
    # constraints; the rejection corpus and rejection generator pin that gate.
    for key, raw in node_pat.inline_props.items():
        want = _resolve_value(raw, inputs)
        # DATA-LANE ONLY — `{k: v}` is exactly `WHERE var.data.k = v` (#196 and
        # req-grid-traversal-lang-filters-1; the executor routes inline keys
        # through the same data-lane resolver as the WHERE spelling). This
        # previously resolved spine-first (name/entity_type, then data), a rule
        # written speculatively when the executor consumed node maps NOWHERE, so
        # there was no behavior to disagree with. There is now, and on a model
        # that declares its own `name` the two rules pick different columns.
        # The oracle judges the specified semantics, never a private variant —
        # a spine-addressing map would be a divergence for the harness to catch.
        have = record.data.get(key, None)
        if have != want:
            return False
    return True


def _edge_matches(edge_pat: Any, edge: EdgeRecord, inputs: dict[str, Any]) -> bool:
    if edge_pat.edge_type is not None and edge.edge_type != edge_pat.edge_type:
        return False
    for key, raw in edge_pat.inline_props.items():
        if edge.properties.get(key, None) != _resolve_value(raw, inputs):
            return False
    return True


def _enumerate_pattern(pattern: PathPattern, graph: Graph, inputs: dict[str, Any]) -> list[PatternMatch]:
    """Enumerate every realized instance of a path pattern over the graph.

    Handles node-only patterns (type scan / bare labelless scan) and single- or
    multi-hop chains with directed / undirected edges. Bounded repetition
    (`*min..max`) is not modeled (v0 executor rejects it too).

    **In-pattern variable reuse is a JOIN, not a rebind** (`req-grid-traversal-lang-shape-9`).
    `MATCH (p)-[:X]->(o)<-[:Y]-(p)` says "the same `p` on both ends", so a repeat
    occurrence CONSTRAINS the extension rather than overwriting the binding. This
    model previously did `new_vars[var] = other` unconditionally — last-wins —
    which is precisely the defect the executor carried (tap#743): the repeat
    position was tied to nothing and the answer was a superset the size of that
    position's fan-out. An oracle that models the bug certifies it, so the
    equality is enforced here, by identity, exactly as the executor's
    `_repeated_variable_equality_filters` emits it in SQL.

    Two adjacent reuse shapes are NOT modeled and fail closed:

    - a repeated EDGE variable — the executor unifies those on the Edge row's
      `pk`, and this model does not bind edge variables at all, so it would
      silently answer a superset;
    - one name used for both a node and an edge position — the executor refuses
      it (`SearchExecutionError`); the runner's rejection path, not this one,
      is where that case belongs.
    """
    for edge_pat in pattern.edges:
        if edge_pat.min_hops != 1 or edge_pat.max_hops != 1:
            raise OracleUnmodeled("bounded multi-hop traversal")

    node_names = [n.variable for n in pattern.nodes if n.variable]
    edge_names = [e.variable for e in pattern.edges if e.variable]
    if len(edge_names) != len(set(edge_names)):
        raise OracleUnmodeled("edge variable repeated within one pattern")
    if set(node_names) & set(edge_names):
        raise OracleUnmodeled("one variable names both a node and an edge position")

    nodes = pattern.nodes
    edges = pattern.edges

    # Seed: every live node matching nodes[0].
    matches: list[PatternMatch] = []
    for record in graph.live_nodes():
        if not _node_matches(nodes[0], record, inputs):
            continue
        node_vars = {nodes[0].variable: record} if nodes[0].variable else {}
        matches.append(
            PatternMatch(node_vars=dict(node_vars), node_ids=[record.entity_id], edge_ids=[], edge_records=[])
        )

    # Extend hop by hop.
    live_by_id = {n.entity_id: n for n in graph.live_nodes()}
    for hop, edge_pat in enumerate(edges):
        next_node_pat = nodes[hop + 1]
        extended: list[PatternMatch] = []
        for m in matches:
            cur_id = m.node_ids[-1]
            for edge in graph.live_edges():
                if not _edge_matches(edge_pat, edge, inputs):
                    continue
                direction = edge_pat.direction
                if direction == "out" and edge.from_id == cur_id:
                    other_id = edge.to_id
                elif direction == "in" and edge.to_id == cur_id:
                    other_id = edge.from_id
                elif direction == "any" and cur_id in (edge.from_id, edge.to_id):
                    other_id = edge.to_id if edge.from_id == cur_id else edge.from_id
                else:
                    continue
                other = live_by_id.get(other_id)
                if other is None or not _node_matches(next_node_pat, other, inputs):
                    continue
                new_vars = dict(m.node_vars)
                if next_node_pat.variable:
                    bound = m.node_vars.get(next_node_pat.variable)
                    if bound is not None and bound.entity_id != other_id:
                        # Repeat occurrence of an already-bound name: the same
                        # variable cannot denote two entities, so this extension
                        # is not a match (req-grid-traversal-lang-shape-9).
                        continue
                    new_vars[next_node_pat.variable] = other
                extended.append(
                    PatternMatch(
                        node_vars=new_vars,
                        node_ids=[*m.node_ids, other_id],
                        edge_ids=[*m.edge_ids, edge.entity_id],
                        edge_records=[*m.edge_records, edge],
                    )
                )
        matches = extended
    return matches


# ---------------------------------------------------------------------------
# WHERE application over enumerated matches
# ---------------------------------------------------------------------------


def _passes_where(match: PatternMatch, predicate: Predicate | None, inputs: dict[str, Any]) -> bool:
    """Apply the WHERE (scoped to this match's bound vars) in 3VL; include iff TRUE.

    A predicate leaf whose variable is not bound by this match is not applied
    (mirrors the executor's `_filter_predicate_for_bindings`). A single-variable
    predicate is evaluated on that variable's record. A predicate that jointly
    spans multiple bound variables is evaluated by requiring TRUE on each of its
    single-variable projections' records — supported only for AND-composed
    per-variable leaves (the corpus's two-node-AND shape).
    """
    if predicate is None:
        return True
    result = _eval_scoped(predicate, match, inputs)
    return result is True


def _inner_pattern_exists(
    not_exists: NotExistsClause, outer: PatternMatch, graph: Graph, inputs: dict[str, Any]
) -> bool:
    """True iff the NOT EXISTS inner pattern has ≥1 match correlated to `outer`.

    The inner MATCH shares variable(s) with the outer query (correlation, per
    req-grid-gryphon-not-exists-2); those shared variables are pinned to the
    outer match's records. Inner-scoped variables range freely. The inner WHERE
    (if any) is evaluated over the *combined* inner+outer bindings, so it may
    reference either scope. Any surviving inner match means the anti-join must
    exclude the outer row (req-grid-gryphon-not-exists-3).

    The inner pattern is enumerated freely and then filtered to the correlated
    subset — the same identity comparison the executor's `OuterRef` correlation
    expresses in SQL, computed here over plain objects.
    """
    inner_clause = not_exists.match_clause
    if len(inner_clause.patterns) != 1:
        raise OracleUnmodeled("multiple patterns in a NOT EXISTS block")
    inner_pattern = inner_clause.patterns[0]
    inner_pred = not_exists.where_clause.predicate if not_exists.where_clause else None

    shared_vars = set(outer.node_vars) & {n.variable for n in inner_pattern.nodes if n.variable}

    for inner in _enumerate_pattern(inner_pattern, graph, inputs):
        if any(inner.node_vars[v].entity_id != outer.node_vars[v].entity_id for v in shared_vars):
            continue
        combined = PatternMatch(
            node_vars={**outer.node_vars, **inner.node_vars},
            node_ids=inner.node_ids,
            edge_ids=inner.edge_ids,
            edge_records=inner.edge_records,
        )
        if _passes_where(combined, inner_pred, inputs):
            return True
    return False


def _eval_scoped(pred: Predicate | None, match: PatternMatch, inputs: dict[str, Any]) -> bool | None:
    """Kleene-evaluate a predicate against a multi-variable match.

    Each leaf resolves against the record of the variable it references. A leaf
    referencing an unbound variable is treated as TRUE (not applied, per
    per-clause scoping).
    """
    if pred is None:
        return True
    if isinstance(pred, (Comparison, InComparison, IsNullComparison, ObservationComparison)):
        var = pred.field_path.variable
        record = match.node_vars.get(var)
        if record is None:
            return True  # variable not bound here → leaf not applied
        return eval_predicate(pred, record, inputs)
    if isinstance(pred, TemporalComparison):
        record = match.node_vars.get(pred.offset.base.variable)
        if record is None:
            # Unlike an ordinary leaf, a temporal leaf is never "not applied": the engine refuses an
            # unbound base, so the oracle must not model the silent drop.
            raise OracleUnmodeled(f"temporal base variable {pred.offset.base.variable!r} is not bound")
        return eval_predicate(pred, record, inputs)
    if isinstance(pred, AndPred):
        return _kleene_and(_eval_scoped(pred.left, match, inputs), _eval_scoped(pred.right, match, inputs))
    if isinstance(pred, OrPred):
        return _kleene_or(_eval_scoped(pred.left, match, inputs), _eval_scoped(pred.right, match, inputs))
    if isinstance(pred, NotPred):
        return _kleene_not(_eval_scoped(pred.operand, match, inputs))
    raise OracleUnmodeled(f"predicate leaf {type(pred).__name__}")


# ---------------------------------------------------------------------------
# Top-level evaluation
# ---------------------------------------------------------------------------


@dataclass
class OracleResult:
    """The oracle's answer: either an envelope identity set or projected rows."""

    kind: str  # "envelope" | "rows"
    node_ids: frozenset[str] = frozenset()
    edge_ids: frozenset[str] = frozenset()
    rows: tuple[dict[str, Any], ...] = ()


def evaluate(
    ast: GryphonAST, graph: Graph, inputs: dict[str, Any], *, clock: datetime | None = None
) -> OracleResult:
    """Evaluate a parsed Gryphon query over the in-memory graph.

    ``clock`` is the scenario's fixed instant for ``now()`` (req-gridkin-scenario-clock); the
    LOOKUP rows are resolved here, once, from the same graph the engine reads.
    """
    token = _TEMPORAL_ENV.set(_TemporalEnv(now=clock, lookups=resolve_lookups(ast, graph, inputs)))
    try:
        return _evaluate(ast, graph, inputs)
    finally:
        _TEMPORAL_ENV.reset(token)


def _where_leaf_variables(pred: Predicate | None) -> list[str]:
    """Every variable a WHERE tree's leaves name (the temporal leaf names its BASE variable)."""
    if pred is None:
        return []
    if isinstance(pred, (AndPred, OrPred)):
        return _where_leaf_variables(pred.left) + _where_leaf_variables(pred.right)
    if isinstance(pred, NotPred):
        return _where_leaf_variables(pred.operand)
    if isinstance(pred, (Comparison, InComparison, IsNullComparison, ObservationComparison)):
        return [pred.field_path.variable]
    if isinstance(pred, TemporalComparison):
        return [pred.offset.base.variable]
    return []


def _refuse_unbound_where(ast: GryphonAST) -> None:
    """A WHERE leaf on a variable NO mandatory MATCH clause binds is refused by the engine.

    The oracle must not model the silent drop (Issue# 1072, Issue# 1084): per-clause scoping applies
    only to a leaf ANOTHER clause binds. Only named node and edge variables bind.
    """
    if ast.where_clause is None:
        return
    bound = _bound_variables(ast)
    for var in _where_leaf_variables(ast.where_clause.predicate):
        if var not in bound:
            raise OracleUnmodeled(f"WHERE names variable {var!r}, which no MATCH clause binds (the engine refuses it)")


def _bound_variables(ast: GryphonAST) -> set[str]:
    """Every named node and edge variable the mandatory MATCH clauses bind."""
    bound: set[str] = set()
    for mc in ast.match_clauses:
        for pattern in mc.patterns:
            bound |= {n.variable for n in pattern.nodes if n.variable}
            bound |= {e.variable for e in pattern.edges if e.variable}
    return bound


def _refuse_unbound_return(ast: GryphonAST) -> None:
    """A RETURN item on a variable NO mandatory MATCH clause binds is refused by the engine (Issue# 1079).

    The type-scan projection used to skip such an item; the oracle must not model that drop.
    """
    if ast.return_clause.items is None:
        return
    bound = _bound_variables(ast)
    for it in ast.return_clause.items:
        if isinstance(it, ReturnItem) and it.path.variable not in bound:
            raise OracleUnmodeled(f"RETURN names variable {it.path.variable!r}, which no MATCH clause binds (the engine refuses it)")


def _is_row_projection(items: tuple[Any, ...] | None) -> bool:
    """A RETURN naming any field path or aggregate (req-grid-traversal-lang-returns-2)."""
    return items is not None and not _is_bare_variable_return(items)


def _refuse_mixed_return(ast: GryphonAST) -> None:
    """A RETURN mixing bare variables with field paths or aggregates is refused (returns-7).

    A result is either a graph (bare variables only) or rows (field paths and aggregates); a
    whole variable has no place in a row and cannot be a group key. `COUNT(a)` is an aggregate,
    not a bare item. The spec puts this refusal at parse, on every shape, so the parser normally
    refuses before an AST exists; the oracle still judges an AST that reaches it, so a parser
    that stopped refusing would surface here as a divergence rather than a skip. A path
    variable carries its own remedy in the message, so its phrase differs.
    """
    items = ast.return_clause.items or ()
    bare = [it.path.variable for it in items if isinstance(it, ReturnItem) and not it.path.steps]
    if not bare or len(bare) == len(items):
        return
    path_vars = {mc.path_var for mc in ast.match_clauses if mc.path_var}
    what = "path variable" if bare[0] in path_vars else "whole variable"
    phrase = "is a path variable" if bare[0] in path_vars else "RETURN mixes the whole variable"
    raise OracleRefusal(f"RETURN mixes the {what} {bare[0]!r} with field paths or aggregates", phrase)


def _rebound_across_clauses(ast: GryphonAST) -> bool:
    """True if a named variable is bound by more than one mandatory MATCH clause (shape-8)."""
    seen: set[str] = set()
    for mc in ast.match_clauses:
        names: set[str] = set()
        for pattern in mc.patterns:
            names |= {n.variable for n in pattern.nodes if n.variable}
            names |= {e.variable for e in pattern.edges if e.variable}
        if names & seen:
            return True
        seen |= names
    return False


def _refuse_non_projectable_return_path(field_path: FieldPath) -> None:
    """The v1 RETURN-projection boundary (req-grid-traversal-exec-row-materialization-16).

    Narrower than WHERE on purpose, and the same on every row shape: the path starts with a
    dot-step; the `display` lane is refused (the extended layer computes display values); the
    `data` lane takes at least one further step, dot-steps only; a spine field is a single step
    and is never walked into (`dimensions["k"]`, `dimensions.k`). Aggregate arguments are not
    projections and are not gated.
    """
    steps = field_path.steps
    if not steps or not isinstance(steps[0], DotStep):
        raise OracleRefusal("RETURN path does not start with a dot-step", "must start with a dot-step")
    head = steps[0].name
    if head == "display":
        raise OracleRefusal("RETURN projects the display lane", "Cannot use the `display` lane in RETURN paths")
    if head == "data":
        if len(steps) == 1:
            raise OracleRefusal("RETURN projects the bare data lane", "requires at least one further step")
        if any(not isinstance(step, DotStep) for step in steps[1:]):
            raise OracleRefusal("RETURN path walks the data lane with a non-dot step", "only dot-steps are supported")
        return
    if len(steps) > 1:
        raise OracleRefusal(f"RETURN path walks into spine field {head!r}", "cannot be walked into")


def _refuse_before_dispatch(ast: GryphonAST) -> None:
    """The refusals the spec places above every dispatch shape, in the order the spec applies them.

    1. A mixed RETURN (returns-7), at parse.
    2. ORDER BY / LIMIT over a union, in every RETURN form (shape-12).
    3. A row projection over a union (shape-12).
    4. A RETURN path outside the v1 projection boundary, on every row shape
       (row-materialization-16).

    Between 2 and 3 the engine refuses other shapes first (a path variable, a variable bound in
    two MATCH clauses, an unbound WHERE or RETURN variable); the oracle does not claim a refusal
    phrase for those and skips them as unmodeled, so a refusal it does claim is the one the
    engine must give. An OPTIONAL MATCH query keeps its own unbound-variable handling, after the
    boundary check.
    """
    _refuse_mixed_return(ast)
    if len(ast.match_clauses) > 1 and (ast.order_by is not None or ast.limit is not None):
        raise OracleRefusal("ORDER BY / LIMIT over a multi-MATCH union", "Run one query per MATCH clause")
    items = ast.return_clause.items
    if not _is_row_projection(items):
        return
    assert items is not None  # a row projection names items
    if any(mc.path_var for mc in ast.match_clauses):
        raise OracleUnmodeled("path variable binding (refused by the engine)")
    if _rebound_across_clauses(ast):
        raise OracleUnmodeled("a variable bound in more than one MATCH clause (refused by the engine)")
    if not ast.optional_match_clauses:
        _refuse_unbound_where(ast)
        _refuse_unbound_return(ast)
    if len(ast.match_clauses) > 1:
        raise OracleRefusal("row projection over a multi-MATCH union", "exactly one top-level MATCH")
    for it in items:
        if isinstance(it, ReturnItem):
            _refuse_non_projectable_return_path(it.path)


def _evaluate(ast: GryphonAST, graph: Graph, inputs: dict[str, Any]) -> OracleResult:
    """The evaluation body (see :func:`evaluate`).

    Raises `OracleUnmodeled` for any shape not yet modeled (bounded multi-hop,
    display lane, array field paths, aggregates other than COUNT / MIN / MAX, and any
    OPTIONAL MATCH beyond the v0 single-hop scoreboard scope).
    """
    _refuse_before_dispatch(ast)

    if ast.optional_match_clauses:
        return _evaluate_optional_match(ast, graph, inputs)

    _refuse_unbound_where(ast)
    _refuse_unbound_return(ast)

    # LIMIT with a positive cap but no ORDER BY: the specific subset returned is
    # the executor's arbitrary-but-deterministic default order — an
    # implementation detail, not a spec-defined result. Refuse to guess it (a
    # LIMIT 0 is always the empty set, which IS deterministic — model that).
    if ast.limit is not None and ast.limit.count > 0 and ast.order_by is None:
        raise OracleUnmodeled("LIMIT without ORDER BY (executor-order-dependent subset)")

    predicate = ast.where_clause.predicate if ast.where_clause else None

    # Multiple MATCH clauses compose as a deduplicated UNION of graph envelopes
    # (req-grid-traversal-lang-shape-5). The one global WHERE is applied to each
    # clause scoped to the variables that clause binds — a leaf naming a variable
    # the clause does not bind is simply not applied (`_passes_where` already does
    # this per-match). A union is graph-only (req-grid-traversal-lang-shape-12): a
    # row projection over one, and ORDER BY / LIMIT over one in any RETURN form,
    # are refusals the spec requires, judged above by `_refuse_before_dispatch`.
    # Only the graph forms reach this branch.
    if len(ast.match_clauses) > 1:
        if ast.not_exists_clauses:
            raise OracleUnmodeled("NOT EXISTS combined with a multi-MATCH union")
        return _build_union_envelope(ast, graph, predicate, inputs)

    match_clause = ast.match_clauses[0]
    if len(match_clause.patterns) != 1:
        raise OracleUnmodeled("multiple patterns in one MATCH")

    pattern = match_clause.patterns[0]
    matches = _enumerate_pattern(pattern, graph, inputs)
    matches = [m for m in matches if _passes_where(m, predicate, inputs)]

    # NOT EXISTS blocks are correlated anti-join filters: drop every outer match
    # for which the inner pattern has ≥1 match under that match's bindings
    # (req-grid-gryphon-not-exists, ACID -3). Each sibling block narrows further.
    for not_exists in ast.not_exists_clauses:
        matches = [m for m in matches if not _inner_pattern_exists(not_exists, m, graph, inputs)]

    items = ast.return_clause.items
    if items is None or _is_bare_variable_return(items):
        # A RETURN naming only bare node variables (no field steps, no aggregate)
        # is a graph-envelope projection of those variables plus their connecting
        # edges — equivalent to omitting RETURN (req-grid-gryphon-multihop-envelope-2,
        # req-grid-gryphon-order-by-envelope-7). We model it only when the named
        # variables are exactly the pattern's bound node variables (so the envelope
        # is the full match); naming a strict subset would require pruning edges to
        # the named nodes, a shape absent from the corpus — refuse it loudly.
        if items is not None:
            # All items are bare ReturnItems here (guaranteed by _is_bare_variable_return);
            # the isinstance filter re-states that for the type checker.
            named = {it.path.variable for it in items if isinstance(it, ReturnItem)}
            bound = {n.variable for n in pattern.nodes if n.variable}
            if named != bound:
                raise OracleUnmodeled("bare-variable RETURN naming a subset of bound variables")
        return _build_envelope(ast, pattern, matches)
    return _build_rows(ast, matches, inputs)


# ---------------------------------------------------------------------------
# OPTIONAL MATCH — the left-outer-join scoreboard (req-grid-gryphon-optional-match)
# ---------------------------------------------------------------------------


def _flatten_conjunction(pred: Predicate | None) -> list[Predicate]:
    """Flatten an AND-only predicate into its leaves; refuse OR / NOT.

    OPTIONAL MATCH's WHERE is AND-only in v0 (`OR` / `NOT` are rejected by the
    executor); a result scenario therefore carries a pure conjunction of
    single-variable leaves. Anything else is not a modeled result shape.
    """
    if pred is None:
        return []
    if isinstance(pred, AndPred):
        return _flatten_conjunction(pred.left) + _flatten_conjunction(pred.right)
    if isinstance(pred, (OrPred, NotPred)):
        raise OracleUnmodeled("OR / NOT in an OPTIONAL MATCH WHERE")
    return [pred]


def _evaluate_optional_match(ast: GryphonAST, graph: Graph, inputs: dict[str, Any]) -> OracleResult:
    """Evaluate the v0 OPTIONAL MATCH scoreboard shape (req-grid-gryphon-optional-match).

    The modeled surface, authored straight from the spec's v0 scope:

    - exactly one mandatory `MATCH` that is a single node-only type scan binding `v`;
    - exactly one single-hop **directed** `OPTIONAL MATCH` anchored on `v`
      (`(v)-[e:E]->(w)` or `(v)<-[e:E]-(w)`);
    - a row-projection `RETURN` projecting `v`'s fields and `COUNT`ing the optional
      variable (`w` or the optional edge `e`).

    The left-outer-join semantics live in two places: **every** mandatory row is
    kept (a `v` with no qualifying optional edge still appears, count `0`, not
    absent — ACID-2/-3), and the WHERE filter-placement gotcha (ACID-4/-5) — a
    predicate on `v` filters the outer scan, a predicate on the optional variable
    is folded into the join and never drops a mandatory row. Any shape outside the
    v0 scope raises `OracleUnmodeled` (each is a spec-named future item / rejection).
    """
    if len(ast.optional_match_clauses) != 1:
        raise OracleUnmodeled("more than one OPTIONAL MATCH clause")
    if ast.not_exists_clauses:
        raise OracleUnmodeled("OPTIONAL MATCH combined with NOT EXISTS")
    if len(ast.match_clauses) != 1 or len(ast.match_clauses[0].patterns) != 1:
        raise OracleUnmodeled("OPTIONAL MATCH with a non-single mandatory MATCH")

    mandatory_pattern = ast.match_clauses[0].patterns[0]
    if len(mandatory_pattern.edges) != 0:
        raise OracleUnmodeled("OPTIONAL MATCH mandatory pattern is not a node-only type scan")
    mandatory_node = mandatory_pattern.nodes[0]
    v = mandatory_node.variable

    optional_pattern = ast.optional_match_clauses[0].patterns[0]
    if len(optional_pattern.edges) != 1:
        raise OracleUnmodeled("OPTIONAL MATCH optional pattern is not single-hop")
    optional_edge = optional_pattern.edges[0]
    if optional_edge.direction not in ("out", "in"):
        raise OracleUnmodeled("undirected OPTIONAL MATCH edge")
    if optional_pattern.nodes[0].variable != v:
        raise OracleUnmodeled("OPTIONAL MATCH pattern not anchored on the mandatory variable")
    optional_node = optional_pattern.nodes[1]
    w, e = optional_node.variable, optional_edge.variable

    items = ast.return_clause.items
    if items is None or _is_bare_variable_return(items):
        raise OracleUnmodeled("OPTIONAL MATCH graph-envelope RETURN")

    # Split the one global WHERE into outer (mandatory-var) and join (optional-var)
    # leaves. A leaf on the edge variable, or on a variable bound by neither clause,
    # is outside the modeled surface (the executor rejects the latter).
    outer_leaves: list[Predicate] = []
    join_leaves: list[Predicate] = []
    for leaf in _flatten_conjunction(ast.where_clause.predicate if ast.where_clause else None):
        leaf_vars = _predicate_vars(leaf)
        if leaf_vars == {v}:
            outer_leaves.append(leaf)
        elif leaf_vars == {w}:
            join_leaves.append(leaf)
        elif leaf_vars == {e}:
            raise OracleUnmodeled("optional-edge-property WHERE predicate")
        else:
            raise OracleUnmodeled(f"OPTIONAL MATCH WHERE leaf over unbound/joint vars {sorted(leaf_vars)}")

    # Validate the RETURN shape: non-aggregate items project `v`; the aggregate
    # COUNTs the optional variable (`w` or `e`). Over one hop, one optional edge is
    # one binding, so COUNT(w) == COUNT(e) == the number of qualifying edges.
    for it in items:
        if isinstance(it, AggregateReturnItem):
            if it.aggregate.function != "count":
                raise OracleUnmodeled(f"aggregate function {it.aggregate.function!r}")
            if it.aggregate.argument.variable not in (w, e):
                raise OracleUnmodeled("COUNT over a non-optional variable in OPTIONAL MATCH")
        elif it.path.variable != v:
            raise OracleUnmodeled("OPTIONAL MATCH RETURN projects a non-mandatory variable")

    live_by_id = {n.entity_id: n for n in graph.live_nodes()}
    # Mandatory rows: the type scan filtered by the outer (v-scoped) predicates.
    mandatory = [
        rec
        for rec in graph.live_nodes()
        if _node_matches(mandatory_node, rec, inputs)
        and all(eval_predicate(leaf, rec, inputs) is True for leaf in outer_leaves)
    ]
    mandatory.sort(key=lambda rec: rec.entity_id)  # deterministic identity tiebreak

    rows: list[dict[str, Any]] = []
    if not any(isinstance(it, ReturnItem) for it in items):
        # No group key: the whole mandatory scan is ONE group, so the answer is one row
        # holding the total of the per-anchor counts (req-grid-gryphon-count-4).
        total = sum(
            _count_optional_edges(rec, optional_pattern, optional_edge, w, join_leaves, live_by_id, graph, inputs)
            for rec in mandatory
        )
        return OracleResult(kind="rows", rows=({it.alias: total for it in items if isinstance(it, AggregateReturnItem)},))
    for rec in mandatory:
        count = _count_optional_edges(rec, optional_pattern, optional_edge, w, join_leaves, live_by_id, graph, inputs)
        row: dict[str, Any] = {}
        for it in items:
            if isinstance(it, AggregateReturnItem):
                row[it.alias] = count
            else:
                row[_return_key(it)] = _resolve_field(it.path, rec)
        rows.append(row)

    rows = _apply_order_and_limit(ast, rows)
    return OracleResult(kind="rows", rows=tuple(rows))


def _count_optional_edges(
    anchor: NodeRecord,
    optional_pattern: PathPattern,
    optional_edge: Any,
    w: str | None,
    join_leaves: list[Predicate],
    live_by_id: dict[str, NodeRecord],
    graph: Graph,
    inputs: dict[str, Any],
) -> int:
    """Count the optional edges from `anchor` that qualify (0 if none).

    Mirrors the executor's `Count(<edge>, filter=Q(...))` over the LEFT OUTER
    JOIN: an edge counts iff it matches the optional edge pattern, its far node
    matches the optional node pattern, and every join-scoped (optional-variable)
    predicate holds on that far node. A zero count is a real answer — the
    mandatory row is *kept* by the caller regardless.
    """
    optional_node = optional_pattern.nodes[1]
    direction = optional_edge.direction
    count = 0
    for edge in graph.live_edges():
        if not _edge_matches(optional_edge, edge, inputs):
            continue
        if direction == "out" and edge.from_id == anchor.entity_id:
            other_id = edge.to_id
        elif direction == "in" and edge.to_id == anchor.entity_id:
            other_id = edge.from_id
        else:
            continue
        other = live_by_id.get(other_id)
        if other is None or not _node_matches(optional_node, other, inputs):
            continue
        if not all(eval_predicate(leaf, other, inputs) is True for leaf in join_leaves):
            continue
        count += 1
    return count


def _is_bare_variable_return(items: tuple[Any, ...]) -> bool:
    """True if every RETURN item is a bare node variable (no field steps, no aggregate).

    Per req-grid-gryphon-multihop-envelope-2, an all-bare-variable RETURN
    (`RETURN n`, `RETURN c, l`) is a graph-envelope projection of the named
    variables, not a row projection — the executor routes it through the same
    envelope path as an omitted RETURN.
    """
    return bool(items) and all(isinstance(it, ReturnItem) and not it.path.steps for it in items)


def _prune_predicate_to_vars(pred: Predicate | None, bound: set[str]) -> Predicate | None:
    """Restrict a predicate to the leaves whose variable this clause binds.

    Per-clause union scoping (req-grid-traversal-lang-shape-5): a leaf naming a
    variable the clause does not bind is *dropped from the tree*, not evaluated —
    a distinction that is invisible for a bare comparison but load-bearing under
    `NOT` / `OR`. (Substituting TRUE for an unbound leaf and evaluating would make
    `NOT (a.x)` become FALSE for a clause that does not bind `a`, wrongly emptying
    that clause.) The surviving-child rules mirror the executor's own AST scoping:
    an AND keeps whichever children survive; an OR or NOT is dropped whole if any
    operand references an unbound variable (a conservative over-approximation for
    a UNION envelope — it widens, never narrows). Authored from the spec, not
    imported from the executor, so the two engines still share zero lowering.
    """
    if pred is None:
        return None
    if isinstance(pred, (Comparison, InComparison, IsNullComparison, ObservationComparison)):
        return pred if pred.field_path.variable in bound else None
    if isinstance(pred, AndPred):
        left = _prune_predicate_to_vars(pred.left, bound)
        right = _prune_predicate_to_vars(pred.right, bound)
        if left is not None and right is not None:
            return AndPred(left, right)
        return left or right
    if isinstance(pred, OrPred):
        left = _prune_predicate_to_vars(pred.left, bound)
        right = _prune_predicate_to_vars(pred.right, bound)
        return OrPred(left, right) if left is not None and right is not None else None
    if isinstance(pred, NotPred):
        inner = _prune_predicate_to_vars(pred.operand, bound)
        return NotPred(inner) if inner is not None else None
    return None


def _build_union_envelope(
    ast: GryphonAST, graph: Graph, predicate: Predicate | None, inputs: dict[str, Any]
) -> OracleResult:
    """Union the graph envelopes of every MATCH clause, deduplicated.

    Each clause is enumerated independently and filtered by the one global WHERE
    *pruned* to that clause's bound variables (per-clause scoping — a leaf naming a
    variable the clause does not bind is dropped, not applied; see
    `_prune_predicate_to_vars` for why pruning, not TRUE-substitution, is
    required). The node/edge identity sets are unioned across clauses, so a node
    satisfying two clauses appears once.

    The graph forms are modeled: RETURN omitted, or a bare-variable RETURN naming
    exactly the node variables the clauses bind (the same graph, shape-12's
    remedy). A bare RETURN naming a subset would prune the union to the named
    variables, a shape not modeled. A row projection or ORDER BY / LIMIT over a
    union never reaches here: `_refuse_before_dispatch` judges them as the
    refusals shape-12 requires.
    """
    items = ast.return_clause.items
    if items is not None:
        named = {it.path.variable for it in items if isinstance(it, ReturnItem)}
        bound_nodes = {n.variable for mc in ast.match_clauses for p in mc.patterns for n in p.nodes if n.variable}
        if not _is_bare_variable_return(items) or named != bound_nodes:
            raise OracleUnmodeled("bare-variable RETURN over a union naming a subset of bound variables")

    node_ids: set[str] = set()
    edge_ids: set[str] = set()
    for match_clause in ast.match_clauses:
        if len(match_clause.patterns) != 1:
            raise OracleUnmodeled("multiple patterns in one MATCH")
        pattern = match_clause.patterns[0]
        bound = {n.variable for n in pattern.nodes if n.variable}
        clause_pred = _prune_predicate_to_vars(predicate, bound)
        matches = _enumerate_pattern(pattern, graph, inputs)
        matches = [m for m in matches if _passes_where(m, clause_pred, inputs)]
        for m in matches:
            node_ids.update(m.node_ids)
            edge_ids.update(m.edge_ids)
    return OracleResult(kind="envelope", node_ids=frozenset(node_ids), edge_ids=frozenset(edge_ids))


def _build_envelope(ast: GryphonAST, pattern: PathPattern, matches: list[PatternMatch]) -> OracleResult:
    # ORDER BY / LIMIT on an envelope apply only to a node-only (type-scan)
    # pattern; the executor rejects them on single-hop graph-traversal patterns.
    if (ast.order_by is not None or ast.limit is not None) and len(pattern.edges) == 0:
        ordered = _order_limit_envelope(ast, matches)
        return OracleResult(
            kind="envelope",
            node_ids=frozenset(m.node_ids[0] for m in ordered),
            edge_ids=frozenset(),
        )

    node_ids: set[str] = set()
    edge_ids: set[str] = set()
    for m in matches:
        node_ids.update(m.node_ids)
        edge_ids.update(m.edge_ids)
    return OracleResult(kind="envelope", node_ids=frozenset(node_ids), edge_ids=frozenset(edge_ids))


def _order_limit_envelope(ast: GryphonAST, matches: list[PatternMatch]) -> list[PatternMatch]:
    """Order + limit a node-only envelope's matched nodes.

    ORDER BY terms carry full field paths in envelope mode; resolve each against
    the matched node. NULL ordering mirrors Postgres native (NULLS LAST under
    ASC, FIRST under DESC — `_sort_key`). Ties break by entity_id ascending, the
    executor's deterministic default.
    """
    result = sorted(matches, key=lambda m: m.node_ids[0])  # deterministic tiebreak
    if ast.order_by is not None:
        for term in reversed(ast.order_by.items):
            result = sorted(
                result,
                key=lambda m, t=term: _sort_key(_resolve_field(t.path, _only_node(m))),
                reverse=term.descending,
            )
    if ast.limit is not None:
        result = result[: ast.limit.count]
    return result


def _only_node(match: PatternMatch) -> NodeRecord:
    """The single node record of a node-only match (for envelope ordering)."""
    return next(iter(match.node_vars.values()))


def _return_key(item: ReturnItem) -> str:
    if item.alias:
        return item.alias
    steps = item.path.steps
    if steps and isinstance(steps[-1], DotStep):
        return steps[-1].name
    return item.path.variable


def _build_rows(ast: GryphonAST, matches: list[PatternMatch], inputs: dict[str, Any]) -> OracleResult:
    items = ast.return_clause.items
    assert items is not None
    has_aggregate = any(isinstance(it, AggregateReturnItem) for it in items)

    if has_aggregate:
        rows = _build_aggregate_rows(items, matches)
    else:
        rows = []
        for m in matches:
            row: dict[str, Any] = {}
            for it in items:
                if isinstance(it, AggregateReturnItem):
                    raise OracleUnmodeled("mixed aggregate/non-aggregate without grouping")
                row[_return_key(it)] = _project_field(it, m)
            rows.append(row)

    rows = _apply_order_and_limit(ast, rows)
    return OracleResult(kind="rows", rows=tuple(rows))


def _project_field(item: ReturnItem, match: PatternMatch) -> Any:
    steps = item.path.steps
    var = item.path.variable
    record = match.node_vars.get(var)
    if record is None:
        raise OracleUnmodeled(f"RETURN references unbound/edge variable {var!r}")
    if not steps:
        # A whole variable is never a row column (returns-7); `_refuse_mixed_return` judges
        # this before dispatch, and this is its backstop on the row path.
        reason = f"RETURN mixes the whole variable {var!r} with field paths"
        raise OracleRefusal(reason, "RETURN mixes the whole variable")
    return _resolve_field(item.path, record)


_ISO_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _extremum(function: str, values: list[Any]) -> Any:
    """MIN / MAX of one group's values, computed from the plain Python values.

    NULLs are ignored; an empty or all-NULL group is NULL (req-grid-gryphon-minmax-5).
    The oracle has no schema, so it types a group by its VALUES: numbers compare
    numerically; strings that are all ISO-8601 instants WITH an offset compare as
    instants and come back as a UTC `...Z` string; strings that are all
    `YYYY-MM-DD` compare as dates. Anything else (booleans, plain strings, objects,
    lists, mixed types, an offset-less timestamp whose zone the oracle would have to
    guess) is not modeled -- the engine rejects most of those by schema, and a
    rejection is asserted by an `expected_error` scenario, not by this oracle.
    """
    present = [v for v in values if v is not None]
    if not present:
        return None
    pick = min if function == "min" else max
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present):
        return pick(present)
    if all(isinstance(v, str) for v in present):
        if all(_ISO_INSTANT.match(v) for v in present):
            instants = [datetime.fromisoformat(v).astimezone(timezone.utc) for v in present]
            return pick(instants).isoformat().replace("+00:00", "Z")
        if all(_ISO_DATE.match(v) for v in present):
            return pick(date.fromisoformat(v) for v in present).isoformat()
    raise OracleUnmodeled(f"{function.upper()} over values of no comparable type")


def _build_aggregate_rows(items: tuple[Any, ...], matches: list[PatternMatch]) -> list[dict[str, Any]]:
    group_items = [it for it in items if isinstance(it, ReturnItem)]
    agg_items = [it for it in items if isinstance(it, AggregateReturnItem)]
    for agg in agg_items:
        if agg.aggregate.function not in ("count", "min", "max"):
            raise OracleUnmodeled(f"aggregate function {agg.aggregate.function!r}")

    groups: dict[tuple, dict[str, Any]] = {}
    members: dict[tuple, list[PatternMatch]] = {}
    order: list[tuple] = []
    for m in matches:
        key_parts = tuple(_project_field(gi, m) for gi in group_items)
        if key_parts not in groups:
            groups[key_parts] = {_return_key(gi): _project_field(gi, m) for gi in group_items}
            members[key_parts] = []
            order.append(key_parts)
        members[key_parts].append(m)
    if not group_items and not order:
        # No group key: the whole (here empty) match set is the one group, so the
        # answer is a single row -- COUNT 0, MIN / MAX NULL -- not an absent one.
        groups[()] = {}
        members[()] = []
        order.append(())

    def aggregate(agg: AggregateReturnItem, group: list[PatternMatch]) -> Any:
        if agg.aggregate.function == "count":
            # COUNT counts bindings in the group (inner-join chain: the counted
            # variable is always bound). Zero-degree groups never appear -- they
            # produce no binding -- which matches the executor's INNER JOIN.
            return len(group)
        argument = ReturnItem(path=agg.aggregate.argument, alias=None)
        return _extremum(agg.aggregate.function, [_project_field(argument, m) for m in group])

    rows: list[dict[str, Any]] = []
    for key in order:
        row = dict(groups[key])
        for agg in agg_items:
            row[agg.alias] = aggregate(agg, members[key])
        rows.append(row)
    return rows


def _apply_order_and_limit(ast: GryphonAST, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if ast.order_by is not None:
        for term in reversed(ast.order_by.items):
            key = term.key
            rows = sorted(rows, key=lambda r, k=key: _sort_key(r.get(k)), reverse=term.descending)
    if ast.limit is not None:
        rows = rows[: ast.limit.count]
    return rows


def _sort_key(value: Any) -> tuple[int, Any]:
    """Sort helper: NULLs last under ASC (tuple ordering puts them after values)."""
    if value is None:
        return (1, "")
    return (0, value)
