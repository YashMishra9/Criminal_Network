"""G1 / G2 — Case Workspace (DOC3 §11, §6.5, §12.9).

Implements the `CaseWorkspace` interface exactly as DOC3 §11 defines it:

    create_case(title, dataset)                     -> Case
    add_entity(case_id, entity_id)                  -> None
    remove_entity(case_id, entity_id)               -> None
    add_relationship(case_id, relationship_id)      -> EdgeRef
    remove_relationship(case_id, edge_ref_id)       -> None
    add_evidence(case_id, evidence_id)              -> None
    add_note(case_id, text, about?)                 -> Note
    generate_summary(case_id)                       -> CaseSummaryResult

plus the read-side assembly `GET /cases/{case_id}` needs (`case_detail`).

Contract rules enforced here:
  - Invariant 11 (DOC3 §15): every entity, relationship (via its `EdgeRef`) and
    evidence item associated with a case must share the case's `dataset`; a note's
    optional `about` target must match too. Violations raise
    `DatasetIsolationViolationError` before any write happens.
  - Invariant 12 (DOC3 §15, §6.5): `add_relationship` looks up the *existing*
    `EdgeRef` for the relationship and only creates the `INCLUDES_EDGE` edge. It
    never creates an `EdgeRef`; a missing one is a data-integrity error.
  - Invariant 16: `Case` is a Case Workspace object, never a `CanonicalEntity`.
  - G2 / DOC2 §12A: `generate_summary` hands the LLM only the assembled case
    context and degrades to a typed `llm_unavailable` result — it never
    fabricates a summary.

The class is graph-native (DOC2 §13.1): cases, notes and their associations are
Neo4j nodes/edges, so evidence stays reachable through the normal graph
structure (DOC3 §11 "Evidence linkage") rather than being copied into a case.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.contracts.case import (
    Case,
    CaseDetail,
    CaseSummaryOk,
    CaseSummaryResult,
    CaseSummaryUnavailable,
    EdgeRef,
    Note,
)
from app.contracts.entity import CanonicalEntity
from app.contracts.errors import (
    DatasetIsolationViolationError,
    NotFoundError,
    ValidationError,
)
from app.contracts.evidence import Evidence
from app.evidence.resolver import EvidenceResolver, evidence_resolver
from app.graph.connection import get_session
from app.graph.schema import CANONICAL_ENTITY_LABELS, entity_label_filter
from app.llm.client import LLMClient, LLMResultOk, get_llm_client

logger = logging.getLogger(__name__)

DATASETS = frozenset({"synthetic_demo", "live_public"})
ABOUT_TYPES = ("entity", "edge_ref", "evidence")

_ENTITY_TYPES = CANONICAL_ENTITY_LABELS

# `entity_id` also lives on ResolutionDecision nodes (DOC3 §1.7), so every entity
# lookup must be restricted to the CanonicalEntity labels — otherwise a case
# association would link the case to the entity's provenance nodes as well.
_ENTITY_LABEL_FILTER = entity_label_filter("n")

_SUMMARY_PROMPT = (
    "Write a concise investigation summary for the case described in the context. "
    "Use only the entities, relationships, notes and evidence listed there. "
    "Do not introduce any person, relationship, amount or date that is not present. "
    "Treat every connection as an investigative lead, not evidence of wrongdoing."
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _row_data(row: Any) -> Dict[str, Any]:
    if hasattr(row, "data"):
        return row.data()
    return dict(row)


def _attributes(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class CaseWorkspace:
    """Graph-native implementation of the DOC3 §11 Case Workspace interface."""

    def __init__(
        self,
        resolver: Optional[EvidenceResolver] = None,
        llm_client: Optional[LLMClient] = None,
    ) -> None:
        self._resolver = resolver or evidence_resolver
        self._llm = llm_client or get_llm_client()

    # ------------------------------------------------------------------
    # Case lifecycle
    # ------------------------------------------------------------------

    def create_case(self, title: str, dataset: str) -> Case:
        """Create a new open case scoped to `dataset` (DOC3 §1.9, §11)."""
        if not isinstance(title, str) or not title.strip():
            raise ValidationError("title must be a non-empty string")
        if dataset not in DATASETS:
            raise ValidationError(
                f"dataset must be one of {sorted(DATASETS)}", details={"dataset": dataset}
            )

        now = _iso_now()
        case = Case(
            case_id=_new_uuid(),
            title=title.strip(),
            status="open",
            dataset=dataset,
            created_at=now,
            updated_at=now,
        )

        with get_session() as session:
            session.run(
                """
                CREATE (c:Case {
                    case_id: $case_id,
                    title: $title,
                    status: $status,
                    dataset: $dataset,
                    created_at: $created_at,
                    updated_at: $updated_at
                })
                """,
                {
                    "case_id": case.case_id,
                    "title": case.title,
                    "status": case.status,
                    "dataset": case.dataset,
                    "created_at": case.created_at,
                    "updated_at": case.updated_at,
                },
            )

        logger.info("create_case: %s (%s, %s)", case.case_id, case.title, case.dataset)
        return case

    def get_case(self, case_id: str) -> Case:
        """Return the `Case` for `case_id`, or raise `NotFoundError`."""
        with get_session() as session:
            record = session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                RETURN c.case_id AS case_id, c.title AS title, c.status AS status,
                       c.dataset AS dataset, c.created_at AS created_at,
                       c.updated_at AS updated_at
                """,
                {"case_id": case_id},
            ).single()

        if record is None:
            raise NotFoundError(f"Case {case_id!r} does not exist")

        row = _row_data(record)
        return Case(
            case_id=row["case_id"],
            title=row["title"],
            status=row["status"],
            dataset=row["dataset"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ------------------------------------------------------------------
    # Entity associations
    # ------------------------------------------------------------------

    def add_entity(self, case_id: str, entity_id: str) -> None:
        """Associate an entity with the case (DOC3 §11, Invariant 11)."""
        case = self.get_case(case_id)
        entity_dataset = self._entity_dataset(entity_id)

        if entity_dataset != case.dataset:
            raise DatasetIsolationViolationError(
                f"Entity {entity_id!r} belongs to dataset {entity_dataset!r}, "
                f"case {case_id!r} belongs to {case.dataset!r} (Contract Invariant 11)"
            )

        with get_session() as session:
            session.run(
                f"""
                MATCH (c:Case {{case_id: $case_id}})
                MATCH (n)
                WHERE n.entity_id = $entity_id AND {_ENTITY_LABEL_FILTER}
                MERGE (c)-[:INCLUDES_ENTITY]->(n)
                """,
                {"case_id": case_id, "entity_id": entity_id},
            )

        self._touch_case(case_id)

    def remove_entity(self, case_id: str, entity_id: str) -> None:
        """Remove an entity association from the case (DOC3 §11)."""
        self.get_case(case_id)

        with get_session() as session:
            record = session.run(
                """
                MATCH (c:Case {case_id: $case_id})-[rel:INCLUDES_ENTITY]->(n {entity_id: $entity_id})
                DELETE rel
                RETURN count(rel) AS removed
                """,
                {"case_id": case_id, "entity_id": entity_id},
            ).single()

        if not record or record["removed"] == 0:
            raise NotFoundError(
                f"Entity {entity_id!r} is not associated with case {case_id!r}"
            )

        self._touch_case(case_id)

    # ------------------------------------------------------------------
    # Relationship associations — EdgeRef is always reused (Invariant 12)
    # ------------------------------------------------------------------

    def add_relationship(self, case_id: str, relationship_id: str) -> EdgeRef:
        """Associate a relationship with the case by reusing its existing `EdgeRef`.

        Never creates an `EdgeRef` (DOC3 §6.5, Contract Invariant 12): the write
        layer creates exactly one per relationship, and a missing one is a
        data-integrity error rather than something Case Workspace repairs.
        """
        case = self.get_case(case_id)
        edge_ref = self._find_edge_ref(relationship_id)

        if edge_ref is None:
            raise NotFoundError(
                f"No EdgeRef exists for relationship {relationship_id!r}. "
                "EdgeRefs are created by the Graph Write Layer at relationship-creation "
                "time (DOC3 §6.5); Case Workspace never creates one (Invariant 12)."
            )

        edge_ref_dataset = self._edge_ref_dataset(relationship_id)
        if edge_ref_dataset != case.dataset:
            raise DatasetIsolationViolationError(
                f"Relationship {relationship_id!r} belongs to dataset "
                f"{edge_ref_dataset!r}, case {case_id!r} belongs to {case.dataset!r} "
                "(Contract Invariant 11)"
            )

        with get_session() as session:
            session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                MATCH (er:EdgeRef {relationship_id: $relationship_id})
                MERGE (c)-[:INCLUDES_EDGE]->(er)
                """,
                {"case_id": case_id, "relationship_id": relationship_id},
            )

        self._touch_case(case_id)
        return edge_ref

    def remove_relationship(self, case_id: str, edge_ref_id: str) -> None:
        """Remove a relationship association from the case (DOC3 §11)."""
        self.get_case(case_id)

        with get_session() as session:
            record = session.run(
                """
                MATCH (c:Case {case_id: $case_id})-[rel:INCLUDES_EDGE]->(er:EdgeRef {edge_ref_id: $edge_ref_id})
                DELETE rel
                RETURN count(rel) AS removed
                """,
                {"case_id": case_id, "edge_ref_id": edge_ref_id},
            ).single()

        if not record or record["removed"] == 0:
            raise NotFoundError(
                f"EdgeRef {edge_ref_id!r} is not associated with case {case_id!r}"
            )

        self._touch_case(case_id)

    # ------------------------------------------------------------------
    # Evidence associations
    # ------------------------------------------------------------------

    def add_evidence(self, case_id: str, evidence_id: str) -> None:
        """Associate an existing Evidence node with the case (DOC3 §11)."""
        case = self.get_case(case_id)
        evidence_dataset = self._evidence_dataset(evidence_id)

        if evidence_dataset != case.dataset:
            raise DatasetIsolationViolationError(
                f"Evidence {evidence_id!r} belongs to dataset {evidence_dataset!r}, "
                f"case {case_id!r} belongs to {case.dataset!r} (Contract Invariant 11)"
            )

        with get_session() as session:
            session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                MATCH (ev:Evidence {evidence_id: $evidence_id})
                MERGE (c)-[:INCLUDES_EVIDENCE]->(ev)
                """,
                {"case_id": case_id, "evidence_id": evidence_id},
            )

        self._touch_case(case_id)

    # ------------------------------------------------------------------
    # Notes
    # ------------------------------------------------------------------

    def add_note(
        self,
        case_id: str,
        text: str,
        about: Optional[Dict[str, str]] = None,
    ) -> Note:
        """Add a note to the case, optionally scoped to one associated item (DOC3 §1.10, §11)."""
        case = self.get_case(case_id)

        if not isinstance(text, str) or not text.strip():
            raise ValidationError("text must be a non-empty string")

        about_entity_id = about_edge_ref_id = about_evidence_id = None
        target_label = None
        target_id = None

        if about is not None:
            if not isinstance(about, dict):
                raise ValidationError("about must be an object with 'type' and 'id'")
            about_type = about.get("type")
            about_id = about.get("id")
            if about_type not in ABOUT_TYPES:
                raise ValidationError(
                    f"about.type must be one of {list(ABOUT_TYPES)}",
                    details={"type": about_type},
                )
            if not isinstance(about_id, str) or not about_id:
                raise ValidationError("about.id must be a non-empty string")

            target_dataset = self._about_target_dataset(about_type, about_id)
            if target_dataset != case.dataset:
                raise DatasetIsolationViolationError(
                    f"Note target {about_type} {about_id!r} belongs to dataset "
                    f"{target_dataset!r}, case {case_id!r} belongs to {case.dataset!r} "
                    "(Contract Invariant 11)"
                )

            target_label = {"entity": None, "edge_ref": "EdgeRef", "evidence": "Evidence"}[
                about_type
            ]
            target_id = about_id
            if about_type == "entity":
                about_entity_id = about_id
            elif about_type == "edge_ref":
                about_edge_ref_id = about_id
            else:
                about_evidence_id = about_id

        note = Note(
            note_id=_new_uuid(),
            case_id=case_id,
            text=text.strip(),
            about_entity_id=about_entity_id,
            about_edge_ref_id=about_edge_ref_id,
            about_evidence_id=about_evidence_id,
            created_at=_iso_now(),
        )

        with get_session() as session:
            session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                CREATE (n:Note {
                    note_id: $note_id,
                    case_id: $case_id,
                    text: $text,
                    about_entity_id: $about_entity_id,
                    about_edge_ref_id: $about_edge_ref_id,
                    about_evidence_id: $about_evidence_id,
                    created_at: $created_at
                })
                """,
                {
                    "note_id": note.note_id,
                    "case_id": case_id,
                    "text": note.text,
                    "about_entity_id": note.about_entity_id,
                    "about_edge_ref_id": note.about_edge_ref_id,
                    "about_evidence_id": note.about_evidence_id,
                    "created_at": note.created_at,
                },
            )

            if target_id is not None:
                # ABOUT: Note -> entity | EdgeRef | Evidence (DOC3 §6.2)
                if target_label is None:
                    session.run(
                        f"""
                        MATCH (n:Note {{note_id: $note_id}})
                        MATCH (target)
                        WHERE target.entity_id = $target_id AND {entity_label_filter("target")}
                        MERGE (n)-[:ABOUT]->(target)
                        """,
                        {"note_id": note.note_id, "target_id": target_id},
                    )
                else:
                    session.run(
                        f"""
                        MATCH (n:Note {{note_id: $note_id}})
                        MATCH (target:{target_label} {{{'edge_ref_id' if target_label == 'EdgeRef' else 'evidence_id'}: $target_id}})
                        MERGE (n)-[:ABOUT]->(target)
                        """,
                        {"note_id": note.note_id, "target_id": target_id},
                    )

        self._touch_case(case_id)
        return note

    # ------------------------------------------------------------------
    # Read-side assembly for GET /cases/{case_id} (DOC3 §12.9)
    # ------------------------------------------------------------------

    def case_detail(self, case_id: str) -> CaseDetail:
        """Return the case with its associated entities, edge refs, evidence and notes."""
        case = self.get_case(case_id)

        with get_session() as session:
            entity_rows = [
                _row_data(row)
                for row in session.run(
                    """
                    MATCH (c:Case {case_id: $case_id})-[:INCLUDES_ENTITY]->(n)
                    RETURN n.entity_id AS entity_id, labels(n) AS labels,
                           n.dataset AS dataset, n.display_name AS display_name,
                           n.attributes_json AS attributes_json,
                           n.resolved_from AS resolved_from,
                           n.resolution_method AS resolution_method,
                           n.created_at AS created_at, n.updated_at AS updated_at
                    ORDER BY n.entity_id
                    """,
                    {"case_id": case_id},
                )
            ]
            edge_ref_rows = [
                _row_data(row)
                for row in session.run(
                    """
                    MATCH (c:Case {case_id: $case_id})-[:INCLUDES_EDGE]->(er:EdgeRef)
                    RETURN er.edge_ref_id AS edge_ref_id,
                           er.relationship_id AS relationship_id,
                           er.from_entity_id AS from_entity_id,
                           er.to_entity_id AS to_entity_id,
                           er.relationship_type AS relationship_type,
                           er.created_at AS created_at
                    ORDER BY er.relationship_id
                    """,
                    {"case_id": case_id},
                )
            ]
            evidence_rows = [
                _row_data(row)
                for row in session.run(
                    """
                    MATCH (c:Case {case_id: $case_id})-[:INCLUDES_EVIDENCE]->(ev:Evidence)
                    RETURN ev.evidence_id AS evidence_id, ev.dataset AS dataset,
                           ev.source_id AS source_id, ev.source_type AS source_type,
                           ev.record_timestamp AS record_timestamp,
                           ev.ingested_at AS ingested_at, ev.snippet AS snippet,
                           ev.pointer_json AS pointer_json
                    ORDER BY ev.evidence_id
                    """,
                    {"case_id": case_id},
                )
            ]
            note_rows = [
                _row_data(row)
                for row in session.run(
                    """
                    MATCH (n:Note {case_id: $case_id})
                    RETURN n.note_id AS note_id, n.case_id AS case_id, n.text AS text,
                           n.about_entity_id AS about_entity_id,
                           n.about_edge_ref_id AS about_edge_ref_id,
                           n.about_evidence_id AS about_evidence_id,
                           n.created_at AS created_at
                    ORDER BY n.created_at, n.note_id
                    """,
                    {"case_id": case_id},
                )
            ]

        entities = [self._entity_from_row(row) for row in entity_rows]
        edge_refs = [
            EdgeRef(
                edge_ref_id=row["edge_ref_id"],
                relationship_id=row["relationship_id"],
                from_entity_id=row["from_entity_id"],
                to_entity_id=row["to_entity_id"],
                relationship_type=row["relationship_type"],
                created_at=row["created_at"],
            )
            for row in edge_ref_rows
        ]
        evidence = [self._evidence_from_row(row) for row in evidence_rows]
        notes = [
            Note(
                note_id=row["note_id"],
                case_id=row["case_id"],
                text=row["text"],
                about_entity_id=row.get("about_entity_id"),
                about_edge_ref_id=row.get("about_edge_ref_id"),
                about_evidence_id=row.get("about_evidence_id"),
                created_at=row["created_at"],
            )
            for row in note_rows
        ]

        return CaseDetail(
            case=case,
            entities=entities,
            edge_refs=edge_refs,
            evidence=evidence,
            notes=notes,
        )

    # ------------------------------------------------------------------
    # G2 — Summary generation
    # ------------------------------------------------------------------

    def generate_summary(self, case_id: str) -> CaseSummaryResult:
        """Generate an investigation summary from the case's assembled material.

        The LLM receives only the assembled context (entities, relationships,
        notes and their resolved evidence) — never open-ended graph access — and
        its absence degrades to a typed `llm_unavailable` result (DOC2 §12A).
        """
        detail = self.case_detail(case_id)
        context = self._summary_context(detail)

        result = self._llm.generate(prompt=_SUMMARY_PROMPT, context=context)

        if isinstance(result, LLMResultOk):
            return CaseSummaryOk(summary=result.text, generated_at=_iso_now())

        reason = getattr(result, "reason", "provider_error")
        logger.warning("generate_summary: LLM unavailable (%s) for case %s", reason, case_id)
        return CaseSummaryUnavailable(
            message=(
                "Summary generation is unavailable because the language model could not "
                f"be reached ({reason}). The case's entities, relationships, evidence and "
                "notes remain fully accessible."
            )
        )

    def _summary_context(self, detail: CaseDetail) -> Dict[str, Any]:
        """Assemble the only material the summary LLM is allowed to see."""
        entities: List[Dict[str, Any]] = []
        for entity in detail.entities:
            entities.append(
                {
                    "entity_id": entity.entity_id,
                    "entity_type": entity.entity_type,
                    "display_name": entity.display_name,
                    "attributes": entity.attributes,
                    "evidence": [self._evidence_summary(item) for item in self._resolver.for_entity(entity.entity_id)],
                }
            )

        relationships: List[Dict[str, Any]] = []
        for edge_ref in detail.edge_refs:
            relationships.append(
                {
                    "relationship_id": edge_ref.relationship_id,
                    "relationship_type": edge_ref.relationship_type,
                    "from_entity_id": edge_ref.from_entity_id,
                    "to_entity_id": edge_ref.to_entity_id,
                    "evidence": [
                        self._evidence_summary(item)
                        for item in self._resolver.for_relationship(edge_ref.relationship_id)
                    ],
                }
            )

        return {
            "case": {
                "case_id": detail.case.case_id,
                "title": detail.case.title,
                "status": detail.case.status,
                "dataset": detail.case.dataset,
                "created_at": detail.case.created_at,
            },
            "entities": entities,
            "relationships": relationships,
            "evidence": [self._evidence_summary(item) for item in detail.evidence],
            "notes": [
                {
                    "text": note.text,
                    "created_at": note.created_at,
                    "about_entity_id": note.about_entity_id,
                    "about_edge_ref_id": note.about_edge_ref_id,
                    "about_evidence_id": note.about_evidence_id,
                }
                for note in detail.notes
            ],
        }

    @staticmethod
    def _evidence_summary(evidence: Evidence) -> Dict[str, Any]:
        return {
            "evidence_id": evidence.evidence_id,
            "source_id": evidence.source_id,
            "source_type": evidence.source_type,
            "record_timestamp": evidence.record_timestamp,
            "snippet": evidence.snippet,
        }

    # ------------------------------------------------------------------
    # Internal lookups
    # ------------------------------------------------------------------

    def _touch_case(self, case_id: str) -> None:
        with get_session() as session:
            session.run(
                "MATCH (c:Case {case_id: $case_id}) SET c.updated_at = $now",
                {"case_id": case_id, "now": _iso_now()},
            )

    def _entity_dataset(self, entity_id: str) -> str:
        with get_session() as session:
            record = session.run(
                f"MATCH (n) WHERE n.entity_id = $entity_id AND {_ENTITY_LABEL_FILTER} "
                "RETURN n.dataset AS dataset",
                {"entity_id": entity_id},
            ).single()

        if record is None or not record["dataset"]:
            raise NotFoundError(f"Entity {entity_id!r} does not exist")
        return record["dataset"]

    def _evidence_dataset(self, evidence_id: str) -> str:
        with get_session() as session:
            record = session.run(
                "MATCH (ev:Evidence {evidence_id: $evidence_id}) RETURN ev.dataset AS dataset",
                {"evidence_id": evidence_id},
            ).single()

        if record is None or not record["dataset"]:
            raise NotFoundError(f"Evidence {evidence_id!r} does not exist")
        return record["dataset"]

    def _edge_ref_dataset(self, relationship_id: str) -> str:
        with get_session() as session:
            record = session.run(
                """
                MATCH (er:EdgeRef {relationship_id: $relationship_id})
                RETURN er.dataset AS dataset
                """,
                {"relationship_id": relationship_id},
            ).single()

        if record is not None and record["dataset"]:
            return record["dataset"]

        # Older EdgeRef nodes may not carry the denormalised dataset; fall back
        # to the relationship itself, which always does (DOC3 §6.4).
        with get_session() as session:
            record = session.run(
                """
                MATCH ()-[r {relationship_id: $relationship_id}]->()
                RETURN r.dataset AS dataset
                """,
                {"relationship_id": relationship_id},
            ).single()

        if record is None or not record["dataset"]:
            raise NotFoundError(f"Relationship {relationship_id!r} does not exist")
        return record["dataset"]

    def _find_edge_ref(self, relationship_id: str) -> Optional[EdgeRef]:
        with get_session() as session:
            record = session.run(
                """
                MATCH (er:EdgeRef {relationship_id: $relationship_id})
                RETURN er.edge_ref_id AS edge_ref_id,
                       er.relationship_id AS relationship_id,
                       er.from_entity_id AS from_entity_id,
                       er.to_entity_id AS to_entity_id,
                       er.relationship_type AS relationship_type,
                       er.created_at AS created_at
                """,
                {"relationship_id": relationship_id},
            ).single()

        if record is None:
            return None

        row = _row_data(record)
        return EdgeRef(
            edge_ref_id=row["edge_ref_id"],
            relationship_id=row["relationship_id"],
            from_entity_id=row["from_entity_id"],
            to_entity_id=row["to_entity_id"],
            relationship_type=row["relationship_type"],
            created_at=row["created_at"],
        )

    def _about_target_dataset(self, about_type: str, about_id: str) -> str:
        if about_type == "entity":
            return self._entity_dataset(about_id)
        if about_type == "evidence":
            return self._evidence_dataset(about_id)

        with get_session() as session:
            record = session.run(
                "MATCH (er:EdgeRef {edge_ref_id: $edge_ref_id}) "
                "RETURN er.relationship_id AS relationship_id",
                {"edge_ref_id": about_id},
            ).single()

        if record is None:
            raise NotFoundError(f"EdgeRef {about_id!r} does not exist")
        return self._edge_ref_dataset(record["relationship_id"])

    @staticmethod
    def _entity_from_row(row: Dict[str, Any]) -> CanonicalEntity:
        labels = row.get("labels") or []
        entity_type = next(
            (label for label in labels if label in _ENTITY_TYPES),
            labels[0] if labels else "Person",
        )
        return CanonicalEntity(
            entity_id=row["entity_id"],
            entity_type=entity_type,
            dataset=row["dataset"],
            display_name=row["display_name"],
            attributes=_attributes(row.get("attributes_json")),
            resolved_from=list(row.get("resolved_from") or []),
            resolution_method=row.get("resolution_method") or "manual",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _evidence_from_row(row: Dict[str, Any]) -> Evidence:
        pointer = None
        raw_pointer = row.get("pointer_json")
        if raw_pointer:
            try:
                pointer = json.loads(raw_pointer)
            except (TypeError, ValueError):
                pointer = raw_pointer

        return Evidence(
            evidence_id=row["evidence_id"],
            dataset=row["dataset"],
            source_id=row["source_id"],
            source_type=row["source_type"],
            record_timestamp=row.get("record_timestamp"),
            ingested_at=row.get("ingested_at") or "",
            snippet=row.get("snippet"),
            pointer=pointer,
        )


case_workspace = CaseWorkspace()
