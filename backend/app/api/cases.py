"""Case Workspace API endpoints (DOC3 §12.9)."""

import json
import logging
from typing import Any, Literal, Optional, get_args

from fastapi import APIRouter, Response, status
from neo4j.exceptions import AuthError, ServiceUnavailable
from pydantic import BaseModel

from app.cases.workspace import CaseSummaryResult, case_workspace
from app.contracts.case import Case, EdgeRef, Note
from app.contracts.entity import CanonicalEntity
from app.contracts.errors import (
    DatasetIsolationViolationError,
    GraphUnavailableError,
    NotFoundError,
)
from app.contracts.evidence import Evidence
from app.contracts.mention import EntityType
from app.evidence.resolver import evidence_resolver
from app.graph.connection import get_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cases", tags=["cases"])
_ENTITY_LABELS = get_args(EntityType)


class CreateCaseRequest(BaseModel):
    title: str
    dataset: str


class AddEntityRequest(BaseModel):
    entity_id: str


class AddRelationshipRequest(BaseModel):
    relationship_id: str


class NoteAboutRequest(BaseModel):
    type: Literal["entity", "edge_ref", "evidence"]
    id: str


class AddNoteRequest(BaseModel):
    text: str
    about: Optional[NoteAboutRequest] = None


class CaseDetails(BaseModel):
    case: Case
    entities: list[CanonicalEntity]
    edge_refs: list[EdgeRef]
    evidence: list[Evidence]
    notes: list[Note]


def _assert_same_dataset(
    case_id: str,
    item_type: str,
    item_id: str,
    case_dataset: str,
    item_dataset: str,
) -> None:
    if item_dataset != case_dataset:
        raise DatasetIsolationViolationError(
            f"Cannot return {item_type} '{item_id}' from dataset "
            f"'{item_dataset}' as part of case '{case_id}' in dataset "
            f"'{case_dataset}'.",
            details={
                "case_id": case_id,
                "item_type": item_type,
                "item_id": item_id,
                "case_dataset": case_dataset,
                "item_dataset": item_dataset,
            },
        )


def _row_to_entity(record: Any) -> CanonicalEntity:
    return CanonicalEntity(
        entity_id=record["entity_id"],
        entity_type=record["entity_type"],
        dataset=record["item_dataset"],
        display_name=record["display_name"],
        attributes=json.loads(record["attributes_json"]),
        resolved_from=record["resolved_from"],
        resolution_method=record["resolution_method"],
        created_at=record["created_at"],
        updated_at=record["updated_at"],
    )


def _graph_unavailable(exc: Exception) -> GraphUnavailableError:
    logger.warning("Neo4j unavailable in Case Workspace API: %s", exc)
    return GraphUnavailableError(
        "Neo4j graph is unavailable. Try again later.",
        details={"original_error": str(exc)},
    )


@router.post("", response_model=Case)
async def create_case(case_data: CreateCaseRequest) -> Case:
    return case_workspace.create_case(case_data.title, case_data.dataset)


@router.get("/{case_id}", response_model=CaseDetails)
async def get_case(case_id: str) -> CaseDetails:
    try:
        with get_session() as session:
            case_record = session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                RETURN c.case_id AS case_id,
                       c.title AS title,
                       c.status AS status,
                       c.dataset AS dataset,
                       c.created_at AS created_at,
                       c.updated_at AS updated_at
                """,
                {"case_id": case_id},
            ).single()
            if case_record is None:
                raise NotFoundError(
                    f"Case '{case_id}' not found.", details={"case_id": case_id}
                )
            case = Case(
                case_id=case_record["case_id"],
                title=case_record["title"],
                status=case_record["status"],
                dataset=case_record["dataset"],
                created_at=case_record["created_at"],
                updated_at=case_record["updated_at"],
            )

            entity_records = session.run(
                """
                MATCH (c:Case {case_id: $case_id})-[:INCLUDES_ENTITY]->(n)
                RETURN c.dataset AS case_dataset,
                       n.dataset AS item_dataset,
                       head([label IN labels(n)
                             WHERE label IN $entity_labels]) AS entity_type,
                       n.entity_id AS entity_id,
                       n.display_name AS display_name,
                       n.attributes_json AS attributes_json,
                       n.resolved_from AS resolved_from,
                       n.resolution_method AS resolution_method,
                       n.created_at AS created_at,
                       n.updated_at AS updated_at
                ORDER BY n.entity_id
                """,
                {"case_id": case_id, "entity_labels": list(_ENTITY_LABELS)},
            ).data()
            edge_records = session.run(
                """
                MATCH (c:Case {case_id: $case_id})-[:INCLUDES_EDGE]->(er:EdgeRef)
                OPTIONAL MATCH ()-[r]->()
                WHERE r.relationship_id = er.relationship_id
                RETURN c.dataset AS case_dataset,
                       er.dataset AS edge_ref_dataset,
                       er.edge_ref_id AS edge_ref_id,
                       er.relationship_id AS edge_relationship_id,
                       er.from_entity_id AS from_entity_id,
                       er.to_entity_id AS to_entity_id,
                       er.relationship_type AS relationship_type,
                       er.created_at AS created_at,
                       r.relationship_id AS relationship_id,
                       r.dataset AS relationship_dataset
                ORDER BY er.edge_ref_id
                """,
                {"case_id": case_id},
            ).data()
            note_records = session.run(
                """
                MATCH (c:Case {case_id: $case_id})
                MATCH (n:Note {case_id: c.case_id})
                OPTIONAL MATCH (n)-[:ABOUT]->(target)
                RETURN c.dataset AS case_dataset,
                       n.note_id AS note_id,
                       n.case_id AS case_id,
                       n.text AS text,
                       n.created_at AS created_at,
                       target.dataset AS target_dataset,
                       target.entity_id AS about_entity_id,
                       target.edge_ref_id AS about_edge_ref_id,
                       target.evidence_id AS about_evidence_id
                ORDER BY n.created_at, n.note_id
                """,
                {"case_id": case_id},
            ).data()

        entities = []
        seen_entities = set()
        for record in entity_records:
            entity_id = record["entity_id"]
            if entity_id in seen_entities:
                raise RuntimeError(
                    f"Entity '{entity_id}' is associated with case '{case_id}' more than once."
                )
            seen_entities.add(entity_id)
            _assert_same_dataset(
                case_id,
                "entity",
                entity_id,
                case.dataset,
                record["item_dataset"],
            )
            entities.append(_row_to_entity(record))

        edge_refs = []
        seen_edge_refs = set()
        for record in edge_records:
            edge_ref_id = record["edge_ref_id"]
            if edge_ref_id in seen_edge_refs:
                raise RuntimeError(
                    f"EdgeRef '{edge_ref_id}' is associated with multiple relationships."
                )
            seen_edge_refs.add(edge_ref_id)
            if record["relationship_id"] != record["edge_relationship_id"]:
                raise RuntimeError(
                    f"EdgeRef '{edge_ref_id}' has no matching relationship."
                )
            _assert_same_dataset(
                case_id,
                "relationship",
                record["edge_relationship_id"],
                case.dataset,
                record["relationship_dataset"],
            )
            _assert_same_dataset(
                case_id,
                "EdgeRef",
                edge_ref_id,
                case.dataset,
                record["edge_ref_dataset"],
            )
            edge_refs.append(
                EdgeRef(
                    edge_ref_id=edge_ref_id,
                    relationship_id=record["edge_relationship_id"],
                    from_entity_id=record["from_entity_id"],
                    to_entity_id=record["to_entity_id"],
                    relationship_type=record["relationship_type"],
                    created_at=record["created_at"],
                )
            )

        notes = []
        seen_notes = set()
        for record in note_records:
            note_id = record["note_id"]
            if note_id in seen_notes:
                raise RuntimeError(
                    f"Note '{note_id}' is attached to multiple ABOUT targets."
                )
            seen_notes.add(note_id)
            about_id = (
                record["about_entity_id"]
                or record["about_edge_ref_id"]
                or record["about_evidence_id"]
            )
            if about_id is not None:
                _assert_same_dataset(
                    case_id,
                    "note target",
                    about_id,
                    case.dataset,
                    record["target_dataset"],
                )
            notes.append(
                Note(
                    note_id=note_id,
                    case_id=record["case_id"],
                    text=record["text"],
                    about_entity_id=record["about_entity_id"],
                    about_edge_ref_id=record["about_edge_ref_id"],
                    about_evidence_id=record["about_evidence_id"],
                    created_at=record["created_at"],
                )
            )

        evidence = evidence_resolver.for_case(case_id)
        return CaseDetails(
            case=case,
            entities=entities,
            edge_refs=edge_refs,
            evidence=evidence,
            notes=notes,
        )
    except (ServiceUnavailable, AuthError, OSError) as exc:
        raise _graph_unavailable(exc) from exc


@router.post("/{case_id}/entities", status_code=status.HTTP_204_NO_CONTENT)
async def add_entity_to_case(case_id: str, entity_data: AddEntityRequest) -> Response:
    case_workspace.add_entity(case_id, entity_data.entity_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{case_id}/relationships", response_model=EdgeRef)
async def add_relationship_to_case(
    case_id: str, relationship_data: AddRelationshipRequest
) -> EdgeRef:
    return case_workspace.add_relationship(case_id, relationship_data.relationship_id)


@router.post("/{case_id}/notes", response_model=Note)
async def add_note_to_case(case_id: str, note_data: AddNoteRequest) -> Note:
    about = note_data.about.model_dump() if note_data.about is not None else None
    return case_workspace.add_note(case_id, note_data.text, about)


@router.get("/{case_id}/summary", response_model=CaseSummaryResult)
async def get_case_summary(case_id: str) -> CaseSummaryResult:
    return case_workspace.generate_summary(case_id)
