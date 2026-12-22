from __future__ import annotations

import hashlib
import heapq
import math
import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.domain.dsl_validator import ResolvedDimensionRef
from semantic_layer.domain.ir import DomainIR, EdgeIR, EntityIR
from semantic_layer.domain.yaml_schema import JoinType

_SAFE_CARDINALITIES = frozenset({"one_to_one", "many_to_one"})
_FANOUT_REACHABLE_CARDINALITIES = frozenset({"one_to_one", "many_to_one", "one_to_many"})
_MAX_ALIAS_LEN = 63
_HASH_SUFFIX_LEN = 8
_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")


def _raise_error(
    error_code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    suggested_fix: str = "",
) -> None:
    raise DSLValidationError(
        SelfHealingError(
            error_code=error_code,
            http_status=422,
            retryable_by_agent=True,
            message=message,
            details=details or {},
            suggested_fix=suggested_fix,
        )
    )


def _sanitize_ident(name: str) -> str:
    cleaned = _NON_IDENT_RE.sub("_", name.strip()).strip("_")
    return cleaned or "node"


def _entity_qualifiers(entity_key: str, domain_ir: DomainIR) -> set[str]:
    """Return all valid SQL qualifiers that can reference entity_key in join_on."""
    quals = {entity_key}
    if "." in entity_key:
        imp_domain, sym = entity_key.split(".", 1)
        quals.add(sym)
        for alias, target_domain in domain_ir.imports.items():
            if target_domain == imp_domain:
                quals.add(f"{alias}.{sym}")
    else:
        quals.add(f"{domain_ir.domain}.{entity_key}")
    return quals


@dataclass(slots=True)
class JoinTreeNode:
    """Single node in a grain-scoped prefix join tree."""

    entity_key: str
    entity: EntityIR
    alias: str
    edge: EdgeIR | None = None
    parent_alias: str | None = None
    role_chain: tuple[str, ...] = ()
    join_on_ast: exp.Expression | None = None
    join_type: JoinType = "left"
    children: list[JoinTreeNode] = field(default_factory=list)


@dataclass(slots=True)
class JoinPlan:
    """Compiled prefix join tree and field-to-alias lookup for a single grain."""

    root_entity: str
    root: JoinTreeNode
    joins: list[JoinTreeNode] = field(default_factory=list)
    nodes_by_chain: dict[tuple[str, ...], JoinTreeNode] = field(default_factory=dict)
    field_nodes: dict[str, JoinTreeNode] = field(default_factory=dict)

    @property
    def root_alias(self) -> str:
        return self.root.alias

    def node_for(self, field_ref: str | ResolvedDimensionRef) -> JoinTreeNode:
        """Return the JoinTreeNode owning the given field reference."""
        if isinstance(field_ref, ResolvedDimensionRef):
            if field_ref.raw in self.field_nodes:
                return self.field_nodes[field_ref.raw]
            if field_ref.dimension_ref in self.field_nodes:
                return self.field_nodes[field_ref.dimension_ref]
            raise KeyError(f"Unplanned field reference: {field_ref.raw}")
        if field_ref in self.field_nodes:
            return self.field_nodes[field_ref]
        raise KeyError(f"Unplanned field reference: {field_ref}")

    def alias_for(self, field_ref: str | ResolvedDimensionRef) -> str:
        """Return the path-scoped SQL alias owning the given field reference."""
        return self.node_for(field_ref).alias


class JoinPathPlanner:
    """Directed multigraph join path planner using prefix trees and Yen's k=2."""

    @classmethod
    def validate_join_hints(
        cls,
        root_entity: str,
        join_hints: Mapping[str, str],
        domain_ir: DomainIR,
    ) -> dict[str, str]:
        """Validate and canonicalize explicit paths from one grain root."""
        root_key = domain_ir.resolve_entity_key(root_entity)
        if root_key is None or domain_ir.resolve_entity(root_key) is None:
            _raise_error(
                "UNKNOWN_ENTITY",
                f"Unknown grain root entity '{root_entity}' in domain '{domain_ir.domain}'.",
                details={"entity": root_entity},
            )
        normalized_hints = cls._normalize_join_hints(join_hints, domain_ir)
        for target_key, hint_str in normalized_hints.items():
            cls._resolve_hint_path(
                root_key=root_key,
                target_key=target_key,
                hint_str=hint_str,
                domain_ir=domain_ir,
            )
        return normalized_hints

    @staticmethod
    def _make_alias(
        role_chain: Sequence[str],
        *,
        root_entity: str | None = None,
    ) -> str:
        """Build a deterministic SQL alias truncated to 63 chars with an 8-char SHA-1 suffix."""
        if role_chain:
            raw = "t_" + "__".join(_sanitize_ident(role) for role in role_chain)
        else:
            raw = f"t_{_sanitize_ident(root_entity or 'root')}"

        if len(raw) <= _MAX_ALIAS_LEN:
            return raw

        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_HASH_SUFFIX_LEN]
        prefix_len = _MAX_ALIAS_LEN - 1 - _HASH_SUFFIX_LEN
        return f"{raw[:prefix_len]}_{digest}"

    @classmethod
    def plan_for_grain(
        cls,
        root_entity: str,
        field_refs: Iterable[ResolvedDimensionRef | str],
        join_hints: Mapping[str, str] | None,
        domain_ir: DomainIR,
    ) -> JoinPlan:
        """Resolve all field references into a deduplicated prefix join tree for root_entity."""
        root_key = domain_ir.resolve_entity_key(root_entity)
        root_ent = domain_ir.resolve_entity(root_key) if root_key is not None else None
        if root_key is None or root_ent is None:
            _raise_error(
                "UNKNOWN_ENTITY",
                f"Unknown grain root entity '{root_entity}' in domain '{domain_ir.domain}'.",
                details={"entity": root_entity},
                suggested_fix="Provide a valid entity name from get_model_details.",
            )
            raise AssertionError("unreachable")

        normalized_hints = cls._normalize_join_hints(join_hints or {}, domain_ir)
        root_node = JoinTreeNode(
            entity_key=root_key,
            entity=root_ent,
            alias=cls._make_alias((), root_entity=root_key),
        )
        nodes_by_chain: dict[tuple[str, ...], JoinTreeNode] = {(): root_node}
        joins: list[JoinTreeNode] = []
        field_nodes: dict[str, JoinTreeNode] = {}

        for ref in field_refs:
            edge_path = cls._resolve_field_path(
                root_key=root_key,
                field_ref=ref,
                normalized_hints=normalized_hints,
                domain_ir=domain_ir,
            )

            parent_node = root_node
            cur_chain: tuple[str, ...] = ()
            for edge in edge_path:
                next_chain = (*cur_chain, edge.name)
                if next_chain not in nodes_by_chain:
                    target_ent = domain_ir.resolve_entity(edge.target_entity)
                    if target_ent is None:
                        _raise_error(
                            "UNKNOWN_ENTITY",
                            f"Edge '{edge.name}' targets unknown entity '{edge.target_entity}'.",
                            details={"edge": edge.name, "target_entity": edge.target_entity},
                        )
                        raise AssertionError("unreachable")
                    node_alias = cls._make_alias(next_chain)
                    join_on_ast = cls._rewrite_join_on(
                        edge=edge,
                        parent_alias=parent_node.alias,
                        node_alias=node_alias,
                        domain_ir=domain_ir,
                    )
                    child_node = JoinTreeNode(
                        entity_key=edge.target_entity,
                        entity=target_ent,
                        alias=node_alias,
                        edge=edge,
                        parent_alias=parent_node.alias,
                        role_chain=next_chain,
                        join_on_ast=join_on_ast,
                        join_type=edge.join_type,
                    )
                    parent_node.children.append(child_node)
                    nodes_by_chain[next_chain] = child_node
                    joins.append(child_node)
                parent_node = nodes_by_chain[next_chain]
                cur_chain = next_chain

            if isinstance(ref, ResolvedDimensionRef):
                field_nodes[ref.raw] = parent_node
                field_nodes.setdefault(ref.dimension_ref, parent_node)
            else:
                field_nodes[ref] = parent_node

        return JoinPlan(
            root_entity=root_key,
            root=root_node,
            joins=joins,
            nodes_by_chain=nodes_by_chain,
            field_nodes=field_nodes,
        )

    @staticmethod
    def _normalize_join_hints(
        join_hints: Mapping[str, str],
        domain_ir: DomainIR,
    ) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for target_ref, path_spec in join_hints.items():
            target_key = domain_ir.resolve_entity_key(target_ref)
            if target_key is None:
                _raise_error(
                    "INVALID_JOIN_HINT",
                    f"join_hints target entity '{target_ref}' does not exist in domain '{domain_ir.domain}'.",
                    details={"target_entity": target_ref, "hint": path_spec},
                    suggested_fix="Use a valid entity name as the key in join_hints.",
                )
                raise AssertionError("unreachable")
            if not isinstance(path_spec, str) or not path_spec.strip():
                _raise_error(
                    "INVALID_JOIN_HINT",
                    f"join_hints path for '{target_ref}' must be a non-empty dot-delimited role path.",
                    details={"target_entity": target_ref, "hint": path_spec},
                )
            normalized[target_key] = path_spec.strip()
        return normalized

    @classmethod
    def _resolve_field_path(
        cls,
        *,
        root_key: str,
        field_ref: ResolvedDimensionRef | str,
        normalized_hints: Mapping[str, str],
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...]:
        if isinstance(field_ref, ResolvedDimensionRef):
            if field_ref.role_path:
                return cls._validate_or_rewalk_role_path(
                    root_key=root_key,
                    role_path=field_ref.role_path,
                    field_label=field_ref.raw,
                    domain_ir=domain_ir,
                )
            target_key = field_ref.entity_key
            if target_key == root_key:
                return ()
            return cls._resolve_entity_target(
                root_key=root_key,
                target_key=target_key,
                field_label=field_ref.raw,
                normalized_hints=normalized_hints,
                domain_ir=domain_ir,
            )

        if "." not in field_ref:
            return ()

        parts = field_ref.split(".")
        if any(not part for part in parts):
            _raise_error(
                "UNKNOWN_DIMENSION",
                f"Malformed field reference '{field_ref}'.",
                details={"field": field_ref},
            )

        # Support <root_entity>.<field> or <root_entity>.<role1>...<field>
        if domain_ir.resolve_entity_key(parts[0]) == root_key:
            if len(parts) == 2:
                return ()
            walked = cls._walk_role_chain(
                start_key=root_key,
                roles=parts[1:-1],
                field_label=field_ref,
                domain_ir=domain_ir,
            )
            if walked is not None:
                return walked

        # Explicit role chain <role1>[.<role2>...].<field>
        walked = cls._walk_role_chain(
            start_key=root_key,
            roles=parts[:-1],
            field_label=field_ref,
            domain_ir=domain_ir,
        )
        if walked is not None:
            return walked

        # Direct entity reference: <entity>.<field> or <domain|alias>.<entity>.<field>
        target_key: str | None = None
        if len(parts) == 2:
            target_key = domain_ir.resolve_entity_key(parts[0])
        elif len(parts) == 3:
            target_key = domain_ir.resolve_entity_key(f"{parts[0]}.{parts[1]}")

        if target_key is not None:
            if target_key == root_key:
                return ()
            return cls._resolve_entity_target(
                root_key=root_key,
                target_key=target_key,
                field_label=field_ref,
                normalized_hints=normalized_hints,
                domain_ir=domain_ir,
            )

        _raise_error(
            "UNREACHABLE_DIMENSION",
            f"Field '{field_ref}' is not reachable from entity '{root_key}'.",
            details={
                "field": field_ref,
                "root_entity": root_key,
                "reachable_via_fanout": False,
            },
            suggested_fix="Verify the entity or relationship role chain via get_model_details.",
        )
        raise AssertionError("unreachable")

    @classmethod
    def _validate_or_rewalk_role_path(
        cls,
        *,
        root_key: str,
        role_path: tuple[EdgeIR, ...],
        field_label: str,
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...]:
        if role_path[0].source_entity == root_key:
            cur_key = root_key
            for edge in role_path:
                if edge.source_entity != cur_key:
                    _raise_error(
                        "UNREACHABLE_DIMENSION",
                        f"Discontiguous role path for '{field_label}' from '{root_key}'.",
                        details={
                            "field": field_label,
                            "root_entity": root_key,
                            "reachable_via_fanout": False,
                        },
                    )
                if edge.cardinality not in _SAFE_CARDINALITIES:
                    _raise_error(
                        "UNREACHABLE_DIMENSION",
                        (
                            f"Field '{field_label}' traverses non-grain-safe relationship "
                            f"'{edge.name}' ({edge.cardinality})."
                        ),
                        details={
                            "field": field_label,
                            "relationship": edge.name,
                            "cardinality": edge.cardinality,
                            "reachable_via_fanout": edge.cardinality == "one_to_many",
                        },
                    )
                cur_key = edge.target_entity
            return role_path

        # Role path was resolved from a different anchor; walk same role names from root_key.
        role_names = [edge.name for edge in role_path]
        walked = cls._walk_role_chain(
            start_key=root_key,
            roles=role_names,
            field_label=field_label,
            domain_ir=domain_ir,
        )
        if walked is None:
            _raise_error(
                "UNREACHABLE_DIMENSION",
                f"Role path '{'.'.join(role_names)}' is not reachable from '{root_key}'.",
                details={
                    "field": field_label,
                    "root_entity": root_key,
                    "reachable_via_fanout": False,
                },
            )
            raise AssertionError("unreachable")
        return walked

    @staticmethod
    def _walk_role_chain(
        *,
        start_key: str,
        roles: Sequence[str],
        field_label: str,
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...] | None:
        cur_key = start_key
        traversed: list[EdgeIR] = []
        for role in roles:
            matching = [
                edge
                for edge in domain_ir.edges_from(cur_key)
                if not edge.is_reverse and edge.name == role
            ]
            if not matching:
                return None
            edge = matching[0]
            if edge.cardinality not in _SAFE_CARDINALITIES:
                _raise_error(
                    "UNREACHABLE_DIMENSION",
                    (
                        f"Field '{field_label}' traverses non-grain-safe relationship "
                        f"'{edge.name}' ({edge.cardinality})."
                    ),
                    details={
                        "field": field_label,
                        "relationship": edge.name,
                        "cardinality": edge.cardinality,
                        "reachable_via_fanout": edge.cardinality == "one_to_many",
                    },
                    suggested_fix="Only one_to_one and many_to_one relationships may be joined.",
                )
            traversed.append(edge)
            cur_key = edge.target_entity
        return tuple(traversed)

    @classmethod
    def _resolve_entity_target(
        cls,
        *,
        root_key: str,
        target_key: str,
        field_label: str,
        normalized_hints: Mapping[str, str],
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...]:
        if target_key in normalized_hints:
            return cls._resolve_hint_path(
                root_key=root_key,
                target_key=target_key,
                hint_str=normalized_hints[target_key],
                domain_ir=domain_ir,
            )
        return cls._find_shortest_safe_path(
            root_key=root_key,
            target_key=target_key,
            field_label=field_label,
            domain_ir=domain_ir,
        )

    @staticmethod
    def _resolve_hint_path(
        *,
        root_key: str,
        target_key: str,
        hint_str: str,
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...]:
        parts = hint_str.split(".")
        if not parts or any(not p for p in parts):
            _raise_error(
                "INVALID_JOIN_HINT",
                f"Malformed join_hints path '{hint_str}' for entity '{target_key}'.",
                details={"target_entity": target_key, "hint": hint_str},
            )

        roles = parts
        if len(parts) >= 2 and domain_ir.resolve_entity_key(parts[0]) == root_key:
            roles = parts[1:]
        elif len(parts) >= 3 and domain_ir.resolve_entity_key(f"{parts[0]}.{parts[1]}") == root_key:
            roles = parts[2:]
        elif len(parts) >= 2:
            lead_key = domain_ir.resolve_entity_key(parts[0])
            if lead_key is not None and lead_key != root_key:
                _raise_error(
                    "INVALID_JOIN_HINT",
                    (
                        f"join_hints path '{hint_str}' starts at '{lead_key}', "
                        f"but grain root entity is '{root_key}'."
                    ),
                    details={
                        "root_entity": root_key,
                        "target_entity": target_key,
                        "hint": hint_str,
                    },
                )

        cur_key = root_key
        traversed: list[EdgeIR] = []
        for role in roles:
            matching = [
                edge
                for edge in domain_ir.edges_from(cur_key)
                if not edge.is_reverse and edge.name == role
            ]
            if not matching:
                _raise_error(
                    "INVALID_JOIN_HINT",
                    (
                        f"join_hints path '{hint_str}' references unknown relationship "
                        f"'{role}' on entity '{cur_key}'."
                    ),
                    details={
                        "root_entity": root_key,
                        "target_entity": target_key,
                        "hint": hint_str,
                        "missing_role": role,
                        "at_entity": cur_key,
                    },
                )
            edge = matching[0]
            if edge.cardinality not in _SAFE_CARDINALITIES:
                _raise_error(
                    "INVALID_JOIN_HINT",
                    (
                        f"join_hints path '{hint_str}' traverses non-grain-safe edge "
                        f"'{edge.name}' ({edge.cardinality})."
                    ),
                    details={
                        "root_entity": root_key,
                        "target_entity": target_key,
                        "hint": hint_str,
                        "relationship": edge.name,
                        "cardinality": edge.cardinality,
                        "reachable_via_fanout": edge.cardinality == "one_to_many",
                    },
                    suggested_fix="Join hints may only traverse one_to_one or many_to_one edges.",
                )
            traversed.append(edge)
            cur_key = edge.target_entity

        if cur_key != target_key:
            _raise_error(
                "INVALID_JOIN_HINT",
                (
                    f"join_hints path '{hint_str}' resolves to '{cur_key}', "
                    f"expected '{target_key}'."
                ),
                details={
                    "root_entity": root_key,
                    "target_entity": target_key,
                    "resolved_entity": cur_key,
                    "hint": hint_str,
                },
            )
        return tuple(traversed)

    @classmethod
    def _find_shortest_safe_path(
        cls,
        *,
        root_key: str,
        target_key: str,
        field_label: str,
        domain_ir: DomainIR,
    ) -> tuple[EdgeIR, ...]:
        p1 = cls._dijkstra_loopless(
            source=root_key,
            target=target_key,
            domain_ir=domain_ir,
            banned_nodes=frozenset(),
            banned_edge_ids=frozenset(),
        )
        if p1 is None:
            fanout_reachable = cls._is_reachable_via_fanout(root_key, target_key, domain_ir)
            _raise_error(
                "UNREACHABLE_DIMENSION",
                (
                    f"No grain-safe (1:1 or N:1) join path from '{root_key}' to "
                    f"'{target_key}' for '{field_label}'."
                ),
                details={
                    "field": field_label,
                    "root_entity": root_key,
                    "target_entity": target_key,
                    "reachable_via_fanout": fanout_reachable,
                },
                suggested_fix=(
                    "Cross-grain fan-out relationships require a separate metric grain or "
                    "cannot be joined directly into this entity."
                    if fanout_reachable
                    else "Add a 1:1/N:1 relationship or specify an explicit role path / join_hints."
                ),
            )
            raise AssertionError("unreachable")

        cost_1, path_1 = p1
        k_paths = cls._yen_k_shortest(
            source=root_key,
            target=target_key,
            first_cost=cost_1,
            first_path=path_1,
            domain_ir=domain_ir,
            max_k=5,
        )

        tied_paths = [
            (cost, path)
            for cost, path in k_paths
            if math.isclose(cost, cost_1, rel_tol=1e-9, abs_tol=1e-9)
        ]
        if len(tied_paths) > 1:
            candidates = [
                {
                    "path": f"{root_key}." + ".".join(edge.name for edge in path),
                    "roles": [edge.name for edge in path],
                    "cost": round(cost, 6),
                    "descriptions": [edge.description for edge in path if edge.description],
                }
                for cost, path in tied_paths
            ]
            example_path = candidates[0]["path"]
            _raise_error(
                "AMBIGUOUS_JOIN_PATH",
                (
                    f"Multiple equal-cost join paths exist from '{root_key}' to "
                    f"'{target_key}' for '{field_label}'."
                ),
                details={
                    "field": field_label,
                    "root_entity": root_key,
                    "target_entity": target_key,
                    "candidate_paths": candidates,
                },
                suggested_fix=(
                    f"Disambiguate via role prefix or set join_hints={{'{target_key}': '{example_path}'}}."
                ),
            )

        return path_1

    @classmethod
    def _yen_k_shortest(
        cls,
        *,
        source: str,
        target: str,
        first_cost: float,
        first_path: tuple[EdgeIR, ...],
        domain_ir: DomainIR,
        max_k: int = 2,
    ) -> list[tuple[float, tuple[EdgeIR, ...]]]:
        """Yen's loopless k-shortest paths adapted for directed multigraphs."""
        accepted: list[tuple[float, tuple[EdgeIR, ...]]] = [(first_cost, first_path)]
        accepted_sigs: set[tuple[int, ...]] = {tuple(id(e) for e in first_path)}
        candidate_heap: list[tuple[float, int, int, tuple[EdgeIR, ...]]] = []
        candidate_sigs: set[tuple[int, ...]] = set()
        seq = 0

        for _ in range(1, max_k):
            prev_path = accepted[-1][1]
            for spur_idx in range(len(prev_path)):
                root_edges = prev_path[:spur_idx]
                spur_node = prev_path[spur_idx].source_entity
                root_cost = sum(edge.weight for edge in root_edges)
                banned_nodes = frozenset(
                    [source, *(edge.target_entity for edge in root_edges[:-1])]
                    if spur_idx > 0
                    else ()
                )

                banned_edge_ids = {
                    id(path[spur_idx])
                    for _, path in accepted
                    if len(path) > spur_idx and path[:spur_idx] == root_edges
                }

                spur_res = cls._dijkstra_loopless(
                    source=spur_node,
                    target=target,
                    domain_ir=domain_ir,
                    banned_nodes=banned_nodes,
                    banned_edge_ids=frozenset(banned_edge_ids),
                    initial_depth=len(root_edges),
                )
                if spur_res is None:
                    continue

                spur_cost, spur_edges = spur_res
                total_edges = (*root_edges, *spur_edges)
                sig = tuple(id(e) for e in total_edges)
                if sig in accepted_sigs or sig in candidate_sigs:
                    continue

                total_cost = root_cost + spur_cost
                seq += 1
                candidate_sigs.add(sig)
                heapq.heappush(candidate_heap, (total_cost, len(total_edges), seq, total_edges))

            if not candidate_heap:
                break

            next_cost, _, _, next_path = heapq.heappop(candidate_heap)
            accepted.append((next_cost, next_path))
            accepted_sigs.add(tuple(id(e) for e in next_path))
            # Stop early once the 2nd shortest path strictly exceeds the 1st.
            if not math.isclose(next_cost, first_cost, rel_tol=1e-9, abs_tol=1e-9):
                break

        return accepted

    @staticmethod
    def _dijkstra_loopless(
        *,
        source: str,
        target: str,
        domain_ir: DomainIR,
        banned_nodes: frozenset[str],
        banned_edge_ids: frozenset[int],
        initial_depth: int = 0,
    ) -> tuple[float, tuple[EdgeIR, ...]] | None:
        if source == target:
            return (0.0, ())
        if source in banned_nodes:
            return None

        seq = 0
        heap: list[tuple[float, int, int, str, tuple[EdgeIR, ...], frozenset[str]]] = [
            (0.0, 0, seq, source, (), frozenset({source}))
        ]
        best_cost: dict[str, float] = {}

        while heap:
            cost, hops, _, node, path, visited = heapq.heappop(heap)
            if node == target:
                return (cost, path)

            prev_best = best_cost.get(node)
            if prev_best is not None and cost > prev_best + 1e-12:
                continue
            best_cost[node] = cost

            next_depth = initial_depth + hops + 1
            for edge in domain_ir.edges_from(node):
                if id(edge) in banned_edge_ids:
                    continue
                if edge.exclude_from_auto_path:
                    continue
                if edge.cardinality not in _SAFE_CARDINALITIES:
                    continue
                if not math.isfinite(edge.weight):
                    continue
                if edge.max_depth is not None and next_depth > edge.max_depth:
                    continue

                nxt = edge.target_entity
                if nxt in banned_nodes or nxt in visited:
                    continue

                nxt_cost = cost + edge.weight
                nxt_best = best_cost.get(nxt)
                if nxt_best is not None and nxt_cost > nxt_best + 1e-12:
                    continue

                seq += 1
                heapq.heappush(
                    heap,
                    (nxt_cost, hops + 1, seq, nxt, (*path, edge), visited | {nxt}),
                )

        return None

    @staticmethod
    def _is_reachable_via_fanout(
        root_key: str,
        target_key: str,
        domain_ir: DomainIR,
    ) -> bool:
        queue: deque[str] = deque([root_key])
        visited = {root_key}
        while queue:
            cur = queue.popleft()
            if cur == target_key:
                return True
            for edge in domain_ir.edges_from(cur):
                if edge.exclude_from_auto_path:
                    continue
                if edge.cardinality not in _FANOUT_REACHABLE_CARDINALITIES:
                    continue
                if edge.target_entity not in visited:
                    visited.add(edge.target_entity)
                    queue.append(edge.target_entity)
        return False

    @staticmethod
    def _rewrite_join_on(
        *,
        edge: EdgeIR,
        parent_alias: str,
        node_alias: str,
        domain_ir: DomainIR,
    ) -> exp.Expression:
        try:
            ast = sqlglot.parse_one(edge.join_on)
        except sqlglot_errors.ParseError as exc:
            _raise_error(
                "INVALID_JOIN_ON",
                f"Failed to parse join_on expression '{edge.join_on}' on edge '{edge.name}': {exc}",
                details={"edge": edge.name, "join_on": edge.join_on},
            )
            raise AssertionError("unreachable")

        parent_quals = _entity_qualifiers(edge.source_entity, domain_ir)
        target_quals = _entity_qualifiers(edge.target_entity, domain_ir)
        if not edge.is_reverse and edge.name not in parent_quals:
            target_quals.add(edge.name)

        for col in ast.find_all(exp.Column):
            qualifier = f"{col.db}.{col.table}" if col.db else col.table
            if not qualifier:
                _raise_error(
                    "INVALID_JOIN_ON",
                    f"Unqualified column '{col.name}' in join_on '{edge.join_on}' on edge '{edge.name}'.",
                    details={"edge": edge.name, "join_on": edge.join_on, "column": col.name},
                )

            if qualifier in parent_quals and qualifier not in target_quals:
                bound_alias = parent_alias
            elif qualifier in target_quals and qualifier not in parent_quals:
                bound_alias = node_alias
            elif qualifier in parent_quals and qualifier in target_quals:
                parent_expr = col.parent
                if isinstance(parent_expr, exp.Binary) and col is parent_expr.right:
                    bound_alias = node_alias
                else:
                    bound_alias = parent_alias
            else:
                _raise_error(
                    "INVALID_JOIN_ON",
                    (
                        f"Column qualifier '{qualifier}' in join_on '{edge.join_on}' "
                        f"does not match source '{edge.source_entity}' or target '{edge.target_entity}'."
                    ),
                    details={
                        "edge": edge.name,
                        "join_on": edge.join_on,
                        "qualifier": qualifier,
                    },
                )
                raise AssertionError("unreachable")

            col.set("table", exp.to_identifier(bound_alias))
            col.set("db", None)
            col.set("catalog", None)

        return ast
