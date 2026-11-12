"""G1 — Case Workspace associations (DOC3 §11)."""

import json
import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal, Optional, TypeVar, Union

from neo4j.exceptions import AuthError, ServiceUnavailable
from pydantic import BaseModel

from app.contracts.case import Case, EdgeRef, Note
from app.contracts.entity import CanonicalEntity
from app.contracts.evidence import Evidence
from app.contracts.errors import (
    DatasetIsolationViolationError,
    GraphUnavailableError,
    NotFoundError,
    ValidationError,
)
from app.contracts.relationship import Relationship
from app.evidence.resolver import evidence_resolver
from app.graph.connection import get_session
from app.llm.client import LLMResultOk, LLMResultUnavailable, get_llm_client

logger = logging.getLogger(__name__)

_DATASETS = frozenset({"synthetic_demo", "live_public"})
_DISCLAIMER = "This is an investigative lead, not evidence of wrongdoing."
_LLM_UNAVAILABLE_MESSAGE = (
    "The AI assistant is temporarily unavailable. The case data remains "
    "available for manual review; try again shortly."
)
_ENTITY_LABELS = (
    "Person",
    "Phone",
    "Vehicle",
    "Location",
    "Organization",
    "BankAccount",
    "Transaction",
    "Event",
)
_RELATIONSHIP_TYPES = (
    "CALLED",
    "OWNS",
    "USED",
    "TRANSFERRED",
    "VISITED",
    "MET",
    "WORKS_FOR",
    "ASSOCIATED_WITH",
    "MENTIONED_IN",
    "PART_OF",
)
_AboutType = Literal["entity", "edge_ref", "evidence"]
_Result = TypeVar("_Result")


class CaseSummaryOk(BaseModel):
    status: Literal["ok"] = "ok"
    summary: str
    generated_at: str


class CaseSummaryUnavailable(BaseModel):
    status: Literal["llm_unavailable"] = "llm_unavailable"
    message: str


CaseSummaryResult = Union[CaseSummaryOk, CaseSummaryUnavailable]


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    return str(uuid.uuid4())


def _check_dataset(
    case_id: str,
    item_type: str,
    item_id: str,
    case_dataset: str,
    item_dataset: str,
) -> None:
    if item_dataset != case_dataset:
        raise DatasetIsolationViolationError(
            f"Cannot associate {item_type} '{item_id}' from dataset "
            f"'{item_dataset}' with case '{case_id}' in dataset '{case_dataset}'.",
            details={
                "case_id": case_id,
                "item_type": item_type,
                "item_id": item_id,
                "case_dataset": case_dataset,
                "item_dataset": item_dataset,
            },
        )


def _required_record(result: Any, message: str) -> Any:
    record = result.single()
    if record is None:
        raise RuntimeError(message)
    return record


class CaseWorkspace:
    """Create cases and manage their dataset-scoped graph associations."""

    def _execute_write(self, work: Callable[[Any], _Result]) -> _Result:
        try:
            with get_session() as session:
                return session.execute_write(work)
        except (ServiceUnavailable, AuthError, OSError) as exc:
            logger.warning("Neo4j unavailable in CaseWorkspace: %s", exc)
            raise GraphUnavailableError(
                "Neo4j graph is unavailable. Try again later.",
                details={"original_error": str(exc)},
            ) from exc

    def _execute_read(self, work: Callable[[Any], _Result]) -> _Result:
        try:
            with get_session() as session:
                return session.execute_read(work)
        except (ServiceUnavailable, AuthError, OSError) as exc:
            logger.warning("Neo4j unavailable while assembling case summary: %s", exc)
            raise GraphUnavailableError(
                "Neo4j graph is unavailable. Try again later.",
                details={"original_error": str(exc)},
            ) from exc

    @staticmethod
    def _case_dataset(tx: Any, case_id: str) -> str:
        record = tx.run(
            """
            MATCH (c:Case {case_id: $case_id})
            RETURN c.dataset AS dataset
            """,
            {"case_id": case_id},
        ).single()
        if record is None:
            raise NotFoundError(
                f"Case '{case_id}' not found.", details={"case_id": case_id}
            )
        dataset = record.get("dataset")
        if not dataset:
            raise RuntimeError(f"Case '{case_id}' has no dataset property.")
        return dataset

    @staticmethod
    def _entity_dataset(tx: Any, entity_id: str) -> str:
        record = tx.run(
            """
            MATCH (n)
            WHERE n.entity_id = $entity_id
              AND any(label IN labels(n) WHERE label IN $entity_labels)
            RETURN n.dataset AS dataset
            """,
            {"entity_id": entity_id, "entity_labels": list(_ENTITY_LABELS)},
        ).single()
        if record is None:
            raise NotFoundError(
                f"Entity '{entity_id}' not found.", details={"entity_id": entity_id}
            )
        dataset = record.get("dataset")
        if not dataset:
            raise RuntimeError(f"Entity '{entity_id}' has no dataset property.")
        return dataset

    @staticmethod
    def _evidence_dataset(tx: Any, evidence_id: str) -> str:
        record = tx.run(
            """
            MATCH (ev:Evidence {evidence_id: $evidence_id})
            RETURN ev.dataset AS dataset
            """,
            {"evidence_id": evidence_id},
        ).single()
        if record is None:
            raise NotFoundError(
                f"Evidence '{evidence_id}' not found.",
                details={"evidence_id": evidence_id},
            )
        dataset = record.get("dataset")
        if not dataset:
            raise RuntimeError(f"Evidence '{evidence_id}' has no dataset property.")
        return dataset

    @staticmethod
    def _relationship_dataset(tx: Any, relationship_id: str) -> str:
        records = list(
            tx.run(
                """
                MATCH ()-[r]->()
                WHERE r.relationship_id = $relationship_id
                  AND type(r) IN $relationship_types
                RETURN r.dataset AS dataset
                """,
                {
                    "relationship_id": relationship_id,
                    "relationship_types": list(_RELATIONSHIP_TYPES),
                },
            )
        )
        if not records:
            raise NotFoundError(
                f"Relationship '{relationship_id}' not found.",
                details={"relationship_id": relationship_id},
            )
        if len(records) != 1:
            raise RuntimeError(
                f"Relationship ID '{relationship_id}' is not unique in the graph."
            )
        dataset = records[0].get("dataset")
        if not dataset:
            raise RuntimeError(
                f"Relationship '{relationship_id}' has no dataset property."
            )
        return dataset

    @staticmethod
    def _edge_ref_by_relationship_id(
        tx: Any, relationship_id: str
    ) -> tuple[EdgeRef, str]:
        records = list(
            tx.run(
                """
                MATCH (er:EdgeRef {relationship_id: $relationship_id})
                RETURN er.edge_ref_id AS edge_ref_id,
                       er.relationship_id AS relationship_id,
                       er.from_entity_id AS from_entity_id,
                       er.to_entity_id AS to_entity_id,
                       er.relationship_type AS relationship_type,
                       er.created_at AS created_at,
                       er.dataset AS dataset
                """,
                {"relationship_id": relationship_id},
            )
        )
        if not records:
            raise RuntimeError(
                f"Relationship '{relationship_id}' has no EdgeRef; "
                "the Graph Write Layer invariant is broken."
            )
        if len(records) != 1:
            raise RuntimeError(
                f"Relationship '{relationship_id}' has multiple EdgeRefs; "
                "Contract Invariant 12 is broken."
            )
        record = records[0]
        if not record.get("dataset"):
            raise RuntimeError(
                f"EdgeRef for relationship '{relationship_id}' has no dataset property."
            )
        return (
            EdgeRef(
                edge_ref_id=record["edge_ref_id"],
                relationship_id=record["relationship_id"],
                from_entity_id=record["from_entity_id"],
                to_entity_id=record["to_entity_id"],
                relationship_type=record["relationship_type"],
                created_at=record["created_at"],
            ),
            record["dataset"],
        )

    @staticmethod
    def _edge_ref_dataset(tx: Any, edge_ref_id: str) -> tuple[str, str]:
        records = list(
            tx.run(
                """
                MATCH (er:EdgeRef {edge_ref_id: $edge_ref_id})
                RETURN er.relationship_id AS relationship_id,
                       er.dataset AS dataset
                """,
                {"edge_ref_id": edge_ref_id},
            )
        )
        if not records:
            raise NotFoundError(
                f"EdgeRef '{edge_ref_id}' not found.",
                details={"edge_ref_id": edge_ref_id},
            )
        if len(records) != 1:
            raise RuntimeError(f"EdgeRef ID '{edge_ref_id}' is not unique in the graph.")
        record = records[0]
        dataset = record.get("dataset")
        relationship_id = record.get("relationship_id")
        if not dataset or not relationship_id:
            raise RuntimeError(f"EdgeRef '{edge_ref_id}' is missing required properties.")
        return relationship_id, dataset

    @staticmethod
    def _about_target_dataset(tx: Any, about_type: _AboutType, item_id: str) -> str:
        if about_type == "entity":
            return CaseWorkspace._entity_dataset(tx, item_id)
        if about_type == "evidence":
            return CaseWorkspace._evidence_dataset(tx, item_id)

        edge_ref_id = item_id
        relationship_id, edge_ref_dataset = CaseWorkspace._edge_ref_dataset(
            tx, edge_ref_id
        )
        relationship_dataset = CaseWorkspace._relationship_dataset(tx, relationship_id)
        if relationship_dataset != edge_ref_dataset:
            raise RuntimeError(
                f"EdgeRef '{edge_ref_id}' and relationship '{relationship_id}' "
                "belong to different datasets."
            )
        return edge_ref_dataset

    def create_case(self, title: str, dataset: str) -> Case:
        if not isinstance(dataset, str) or dataset not in _DATASETS:
            raise ValidationError(
                f"Unsupported dataset '{dataset}'.",
                details={"dataset": dataset, "allowed": sorted(_DATASETS)},
            )

        case_id = _new_id()
        now = _iso_now()

        def create(tx: Any) -> Case:
            record = _required_record(
                tx.run(
                    """
                    CREATE (c:Case {
                        case_id: $case_id,
                        title: $title,
                        status: 'open',
                        dataset: $dataset,
                        created_at: $created_at,
                        updated_at: $updated_at
                    })
                    RETURN c.case_id AS case_id,
                           c.title AS title,
                           c.status AS status,
                           c.dataset AS dataset,
                           c.created_at AS created_at,
                           c.updated_at AS updated_at
                    """,
                    {
                        "case_id": case_id,
                        "title": title,
                        "dataset": dataset,
                        "created_at": now,
                        "updated_at": now,
                    },
                ),
                "Creating a case returned no graph record.",
            )
            return Case(
                case_id=record["case_id"],
                title=record["title"],
                status=record["status"],
                dataset=record["dataset"],
                created_at=record["created_at"],
                updated_at=record["updated_at"],
            )

        return self._execute_write(create)

    def add_entity(self, case_id: str, entity_id: str) -> None:
        def add(tx: Any) -> None:
            case_dataset = self._case_dataset(tx, case_id)
            entity_dataset = self._entity_dataset(tx, entity_id)
            _check_dataset(case_id, "entity", entity_id, case_dataset, entity_dataset)
            record = tx.run(
                """
                MATCH (c:Case {case_id: $case_id})
                MATCH (n)
                WHERE c.dataset = $dataset
                  AND n.entity_id = $entity_id
                  AND n.dataset = $dataset
                  AND any(label IN labels(n) WHERE label IN $entity_labels)
                MERGE (c)-[:INCLUDES_ENTITY]->(n)
                RETURN n.entity_id AS entity_id
                """,
                {
                    "case_id": case_id,
                    "entity_id": entity_id,
                    "dataset": case_dataset,
                    "entity_labels": list(_ENTITY_LABELS),
                },
            ).single()
            if record is None:
                raise RuntimeError(
                    f"Entity '{entity_id}' could not be associated with case '{case_id}'."
                )

        self._execute_write(add)

    def remove_entity(self, case_id: str, entity_id: str) -> None:
        def remove(tx: Any) -> None:
            case_dataset = self._case_dataset(tx, case_id)
            entity_dataset = self._entity_dataset(tx, entity_id)
            _check_dataset(case_id, "entity", entity_id, case_dataset, entity_dataset)
            tx.run(
                """
                MATCH (c:Case {case_id: $case_id})-[association:INCLUDES_ENTITY]->(n)
                WHERE c.dataset = $dataset
                  AND n.entity_id = $entity_id
                  AND n.dataset = $dataset
                  AND any(label IN labels(n) WHERE label IN $entity_labels)
                DELETE association
                """,
                {
                    "case_id": case_id,
                    "entity_id": entity_id,
                    "dataset": case_dataset,
                    "entity_labels": list(_ENTITY_LABELS),
                },
            )

        self._execute_write(remove)

    def add_relationship(self, case_id: str, relationship_id: str) -> EdgeRef:
        def add(tx: Any) -> EdgeRef:
            case_dataset = self._case_dataset(tx, case_id)
            relationship_dataset = self._relationship_dataset(tx, relationship_id)
            _check_dataset(
                case_id,
                "relationship",
                relationship_id,
                case_dataset,
                relationship_dataset,
            )
            edge_ref, edge_ref_dataset = self._edge_ref_by_relationship_id(
                tx, relationship_id
            )
            if edge_ref_dataset != relationship_dataset:
                raise RuntimeError(
                    f"EdgeRef '{edge_ref.edge_ref_id}' and relationship "
                    f"'{relationship_id}' belong to different datasets."
                )

            record = _required_record(
                tx.run(
                    """
                    MATCH (c:Case {case_id: $case_id})
                    MATCH (er:EdgeRef {edge_ref_id: $edge_ref_id})
                    WHERE c.dataset = $dataset AND er.dataset = $dataset
                    MERGE (c)-[:INCLUDES_EDGE]->(er)
                    RETURN er.edge_ref_id AS edge_ref_id,
                           er.relationship_id AS relationship_id,
                           er.from_entity_id AS from_entity_id,
                           er.to_entity_id AS to_entity_id,
                           er.relationship_type AS relationship_type,
                           er.created_at AS created_at
                    """,
                    {
                        "case_id": case_id,
                        "edge_ref_id": edge_ref.edge_ref_id,
                        "dataset": case_dataset,
                    },
                ),
                f"Existing EdgeRef for relationship '{relationship_id}' "
                f"could not be associated with case '{case_id}'.",
            )
            return EdgeRef(
                edge_ref_id=record["edge_ref_id"],
                relationship_id=record["relationship_id"],
                from_entity_id=record["from_entity_id"],
                to_entity_id=record["to_entity_id"],
                relationship_type=record["relationship_type"],
                created_at=record["created_at"],
            )

        return self._execute_write(add)

    def remove_relationship(self, case_id: str, edge_ref_id: str) -> None:
        def remove(tx: Any) -> None:
            case_dataset = self._case_dataset(tx, case_id)
            relationship_id, edge_ref_dataset = self._edge_ref_dataset(tx, edge_ref_id)
            relationship_dataset = self._relationship_dataset(tx, relationship_id)
            if edge_ref_dataset != relationship_dataset:
                raise RuntimeError(
                    f"EdgeRef '{edge_ref_id}' and relationship '{relationship_id}' "
                    "belong to different datasets."
                )
            _check_dataset(
                case_id,
                "relationship",
                relationship_id,
                case_dataset,
                relationship_dataset,
            )
            tx.run(
                """
                MATCH (c:Case {case_id: $case_id})-[association:INCLUDES_EDGE]->(er:EdgeRef)
                WHERE c.dataset = $dataset
                  AND er.edge_ref_id = $edge_ref_id
                  AND er.dataset = $dataset
                DELETE association
                """,
                {
                    "case_id": case_id,
                    "edge_ref_id": edge_ref_id,
                    "dataset": case_dataset,
                },
            )

        self._execute_write(remove)

    def add_evidence(self, case_id: str, evidence_id: str) -> None:
        def add(tx: Any) -> None:
            case_dataset = self._case_dataset(tx, case_id)
            evidence_dataset = self._evidence_dataset(tx, evidence_id)
            _check_dataset(
                case_id, "evidence", evidence_id, case_dataset, evidence_dataset
            )
            record = tx.run(
                """
                MATCH (c:Case {case_id: $case_id})
                MATCH (ev:Evidence {evidence_id: $evidence_id})
                WHERE c.dataset = $dataset AND ev.dataset = $dataset
                MERGE (c)-[:INCLUDES_EVIDENCE]->(ev)
                RETURN ev.evidence_id AS evidence_id
                """,
                {
                    "case_id": case_id,
                    "evidence_id": evidence_id,
                    "dataset": case_dataset,
                },
            ).single()
            if record is None:
                raise RuntimeError(
                    f"Evidence '{evidence_id}' could not be associated with case '{case_id}'."
                )

        self._execute_write(add)

    def add_note(
        self,
        case_id: str,
        text: str,
        about: Optional[Mapping[str, str]] = None,
    ) -> Note:
        about_type: Optional[_AboutType] = None
        about_id: Optional[str] = None
        if about is not None:
            if (
                not isinstance(about, Mapping)
                or set(about) != {"type", "id"}
                or not isinstance(about.get("id"), str)
                or not about.get("id")
            ):
                raise ValidationError(
                    "about must contain exactly a supported type and a non-empty id.",
                    details={"allowed_types": ["entity", "edge_ref", "evidence"]},
                )
            raw_about_type = about.get("type")
            if raw_about_type == "entity":
                about_type = "entity"
            elif raw_about_type == "edge_ref":
                about_type = "edge_ref"
            elif raw_about_type == "evidence":
                about_type = "evidence"
            else:
                raise ValidationError(
                    "about must contain exactly a supported type and a non-empty id.",
                    details={"allowed_types": ["entity", "edge_ref", "evidence"]},
                )
            about_id = about["id"]

        note_id = _new_id()
        now = _iso_now()

        def add(tx: Any) -> Note:
            case_dataset = self._case_dataset(tx, case_id)
            if about_type is not None and about_id is not None:
                target_dataset = self._about_target_dataset(tx, about_type, about_id)
                _check_dataset(
                    case_id,
                    about_type,
                    about_id,
                    case_dataset,
                    target_dataset,
                )

            parameters: dict[str, Any] = {
                "case_id": case_id,
                "dataset": case_dataset,
                "note_id": note_id,
                "text": text,
                "created_at": now,
            }
            if about_type is None or about_id is None:
                cypher = """
                MATCH (c:Case {case_id: $case_id})
                WHERE c.dataset = $dataset
                CREATE (n:Note {
                    note_id: $note_id,
                    case_id: $case_id,
                    text: $text,
                    created_at: $created_at
                })
                RETURN n.note_id AS note_id,
                       n.case_id AS case_id,
                       n.text AS text,
                       n.created_at AS created_at
                """
            else:
                parameters.update({"about_type": about_type, "about_id": about_id})
                target_patterns = {
                    "entity": (
                        "MATCH (target)",
                        "target.entity_id = $about_id AND "
                        "any(label IN labels(target) WHERE label IN $entity_labels)",
                    ),
                    "edge_ref": (
                        "MATCH (target:EdgeRef {edge_ref_id: $about_id})",
                        "true",
                    ),
                    "evidence": (
                        "MATCH (target:Evidence {evidence_id: $about_id})",
                        "true",
                    ),
                }
                target_match, target_condition = target_patterns[about_type]
                parameters["entity_labels"] = list(_ENTITY_LABELS)
                cypher = f"""
                MATCH (c:Case {{case_id: $case_id}})
                {target_match}
                WHERE c.dataset = $dataset
                  AND target.dataset = $dataset
                  AND {target_condition}
                CREATE (n:Note {{
                    note_id: $note_id,
                    case_id: $case_id,
                    text: $text,
                    created_at: $created_at
                }})
                CREATE (n)-[:ABOUT]->(target)
                RETURN n.note_id AS note_id,
                       n.case_id AS case_id,
                       n.text AS text,
                       n.created_at AS created_at,
                       target.entity_id AS about_entity_id,
                       target.edge_ref_id AS about_edge_ref_id,
                       target.evidence_id AS about_evidence_id
                """

            record = _required_record(
                tx.run(cypher, parameters),
                f"Note for case '{case_id}' could not be created.",
            )
            return Note(
                note_id=record["note_id"],
                case_id=record["case_id"],
                text=record["text"],
                about_entity_id=record.get("about_entity_id"),
                about_edge_ref_id=record.get("about_edge_ref_id"),
                about_evidence_id=record.get("about_evidence_id"),
                created_at=record["created_at"],
            )

        return self._execute_write(add)

    def _summary_snapshot(
        self, case_id: str
    ) -> tuple[
        Case,
        list[CanonicalEntity],
        list[tuple[EdgeRef, Relationship]],
        list[Note],
        list[str],
    ]:
        def read(tx: Any) -> tuple[
            Case,
            list[CanonicalEntity],
            list[tuple[EdgeRef, Relationship]],
            list[Note],
            list[str],
        ]:
            case_record = tx.run(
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

            entity_records = tx.run(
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
            entities = []
            for record in entity_records:
                _check_dataset(
                    case_id,
                    "entity",
                    record["entity_id"],
                    record["case_dataset"],
                    record["item_dataset"],
                )
                entities.append(
                    CanonicalEntity(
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
                )

            relationship_records = tx.run(
                """
                MATCH (c:Case {case_id: $case_id})-[:INCLUDES_EDGE]->(er:EdgeRef)
                OPTIONAL MATCH (from)-[r]->(to)
                WHERE r.relationship_id = er.relationship_id
                RETURN c.dataset AS case_dataset,
                       er.dataset AS edge_ref_dataset,
                       er.edge_ref_id AS edge_ref_id,
                       er.relationship_id AS edge_relationship_id,
                       er.from_entity_id AS edge_from_entity_id,
                       er.to_entity_id AS edge_to_entity_id,
                       er.relationship_type AS edge_relationship_type,
                       er.created_at AS edge_created_at,
                       r.relationship_id AS relationship_id,
                       type(r) AS relationship_type,
                       r.dataset AS relationship_dataset,
                       startNode(r).entity_id AS from_entity_id,
                       endNode(r).entity_id AS to_entity_id,
                       r.attributes_json AS attributes_json,
                       r.valid_from AS valid_from,
                       r.valid_to AS valid_to,
                       r.evidence_ids AS evidence_ids,
                       r.created_at AS created_at,
                       r.updated_at AS updated_at
                ORDER BY er.edge_ref_id
                """,
                {"case_id": case_id},
            ).data()
            relationships = []
            seen_edge_refs = set()
            for record in relationship_records:
                edge_ref_id = record["edge_ref_id"]
                if edge_ref_id in seen_edge_refs:
                    raise RuntimeError(
                        f"EdgeRef '{edge_ref_id}' is associated with multiple "
                        "domain relationships."
                    )
                seen_edge_refs.add(edge_ref_id)
                _check_dataset(
                    case_id,
                    "relationship",
                    record["edge_relationship_id"],
                    record["case_dataset"],
                    record["relationship_dataset"]
                    or record["edge_ref_dataset"],
                )
                if record["edge_ref_dataset"] != record["case_dataset"]:
                    _check_dataset(
                        case_id,
                        "EdgeRef",
                        edge_ref_id,
                        record["case_dataset"],
                        record["edge_ref_dataset"],
                    )
                if record["relationship_id"] != record["edge_relationship_id"]:
                    raise RuntimeError(
                        f"EdgeRef '{edge_ref_id}' has no matching relationship."
                    )

                edge_ref = EdgeRef(
                    edge_ref_id=edge_ref_id,
                    relationship_id=record["edge_relationship_id"],
                    from_entity_id=record["edge_from_entity_id"],
                    to_entity_id=record["edge_to_entity_id"],
                    relationship_type=record["edge_relationship_type"],
                    created_at=record["edge_created_at"],
                )
                relationship = Relationship(
                    relationship_id=record["relationship_id"],
                    relationship_type=record["relationship_type"],
                    from_entity_id=record["from_entity_id"],
                    to_entity_id=record["to_entity_id"],
                    dataset=record["relationship_dataset"],
                    attributes=json.loads(record["attributes_json"]),
                    valid_from=record["valid_from"],
                    valid_to=record["valid_to"],
                    evidence_ids=record["evidence_ids"],
                    created_at=record["created_at"],
                    updated_at=record["updated_at"],
                )
                if not relationship.evidence_ids:
                    raise RuntimeError(
                        f"Relationship '{relationship.relationship_id}' has no evidence."
                    )
                relationships.append((edge_ref, relationship))

            note_records = tx.run(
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
                    _check_dataset(
                        case_id,
                        "note target",
                        about_id,
                        record["case_dataset"],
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

            evidence_records = tx.run(
                """
                MATCH (c:Case {case_id: $case_id})-[:INCLUDES_EVIDENCE]->(ev:Evidence)
                RETURN c.dataset AS case_dataset,
                       ev.dataset AS item_dataset,
                       ev.evidence_id AS evidence_id
                ORDER BY ev.evidence_id
                """,
                {"case_id": case_id},
            ).data()
            evidence_ids = []
            for record in evidence_records:
                _check_dataset(
                    case_id,
                    "evidence",
                    record["evidence_id"],
                    record["case_dataset"],
                    record["item_dataset"],
                )
                evidence_ids.append(record["evidence_id"])

            return case, entities, relationships, notes, evidence_ids

        return self._execute_read(read)

    def _case_item_evidence(
        self,
        case_id: str,
        case_dataset: str,
        item_type: Literal["entity", "edge_ref", "evidence"],
        item_id: str,
    ) -> list[Evidence]:
        try:
            evidence = evidence_resolver.for_case_item(case_id, item_type, item_id)
        except (ServiceUnavailable, AuthError, OSError) as exc:
            logger.warning("Neo4j unavailable resolving case evidence: %s", exc)
            raise GraphUnavailableError(
                "Neo4j graph is unavailable. Try again later.",
                details={"original_error": str(exc)},
            ) from exc
        if not evidence:
            raise RuntimeError(
                f"No evidence is resolvable for case {item_type} '{item_id}'."
            )
        for item in evidence:
            _check_dataset(case_id, "evidence", item.evidence_id, case_dataset, item.dataset)
        return evidence

    def generate_summary(self, case_id: str) -> CaseSummaryResult:
        """Generate a grounded summary using only data associated with this case."""
        case, entities, relationships, notes, direct_evidence_ids = (
            self._summary_snapshot(case_id)
        )
        entity_context = []
        for entity in entities:
            evidence = self._case_item_evidence(
                case_id, case.dataset, "entity", entity.entity_id
            )
            entity_context.append(
                {
                    "entity": entity.model_dump(),
                    "evidence": [item.model_dump() for item in evidence],
                }
            )

        relationship_context = []
        for edge_ref, relationship in relationships:
            evidence = self._case_item_evidence(
                case_id, case.dataset, "edge_ref", edge_ref.edge_ref_id
            )
            resolved_ids = {item.evidence_id for item in evidence}
            if not set(relationship.evidence_ids).issubset(resolved_ids):
                raise RuntimeError(
                    f"Relationship '{relationship.relationship_id}' evidence "
                    "references do not match its provenance links."
                )
            relationship_context.append(
                {
                    "edge_ref": edge_ref.model_dump(),
                    "relationship": relationship.model_dump(),
                    "evidence": [item.model_dump() for item in evidence],
                }
            )

        direct_evidence = []
        for evidence_id in direct_evidence_ids:
            direct_evidence.extend(
                self._case_item_evidence(
                    case_id, case.dataset, "evidence", evidence_id
                )
            )

        note_evidence = []
        for note in notes:
            if note.about_entity_id:
                note_evidence.extend(
                    self._case_item_evidence(
                        case_id, case.dataset, "entity", note.about_entity_id
                    )
                )
            elif note.about_edge_ref_id:
                note_evidence.extend(
                    self._case_item_evidence(
                        case_id, case.dataset, "edge_ref", note.about_edge_ref_id
                    )
                )
            elif note.about_evidence_id:
                note_evidence.extend(
                    self._case_item_evidence(
                        case_id, case.dataset, "evidence", note.about_evidence_id
                    )
                )

        summary_context = {
            "case": case.model_dump(),
            "entities": entity_context,
            "relationships": relationship_context,
            "notes": [note.model_dump() for note in notes],
            "evidence": [
                item.model_dump()
                for item in {
                    evidence.evidence_id: evidence
                    for evidence in [*direct_evidence, *note_evidence]
                }.values()
            ],
        }
        prompt = (
            "Write a concise investigative case summary using only the supplied "
            "case context. Distinguish source evidence from investigator notes; "
            "do not infer wrongdoing or add facts that are not in the context. "
            f"End with this exact disclaimer: \"{_DISCLAIMER}\""
        )
        try:
            result = get_llm_client().generate(
                prompt=prompt,
                context=summary_context,
                options={},
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "Unexpected error generating case summary for case %s: %s",
                case_id,
                type(exc).__name__,
            )
            return CaseSummaryUnavailable(message=_LLM_UNAVAILABLE_MESSAGE)
        if isinstance(result, LLMResultUnavailable):
            logger.info(
                "Case summary unavailable for case %s (reason=%s)",
                case_id,
                result.reason,
            )
            return CaseSummaryUnavailable(message=_LLM_UNAVAILABLE_MESSAGE)
        if not isinstance(result, LLMResultOk):
            raise TypeError("LLMClient.generate returned an unsupported result type.")

        summary = result.text.strip()
        if not summary:
            return CaseSummaryUnavailable(
                message="The AI assistant returned no summary. "
                "The case data remains available for manual review."
            )
        if _DISCLAIMER not in summary:
            summary = f"{summary}\n\n{_DISCLAIMER}"
        return CaseSummaryOk(summary=summary, generated_at=_iso_now())


case_workspace = CaseWorkspace()
