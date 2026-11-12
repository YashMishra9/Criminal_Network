"""G1 — Case Workspace associations (DOC3 §11)."""

import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal, Optional, TypeVar

from neo4j.exceptions import AuthError, ServiceUnavailable

from app.contracts.case import Case, EdgeRef, Note
from app.contracts.errors import (
    DatasetIsolationViolationError,
    GraphUnavailableError,
    NotFoundError,
    ValidationError,
)
from app.graph.connection import get_session

logger = logging.getLogger(__name__)

_DATASETS = frozenset({"synthetic_demo", "live_public"})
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


case_workspace = CaseWorkspace()
