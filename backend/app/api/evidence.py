"""C4 / C6 — Evidence API endpoint (DOC3 §12.7, §9.1, §9.4).

`GET /evidence?entity_id=|relationship_id=|finding_id=|decision_id=`

Retrieval goes through the Evidence/Provenance Resolver only (DOC3 §9.1) — this
router never queries `Evidence` nodes directly, so the `EdgeRef`/`SUPPORTS`
traversal lives in exactly one place.

Exactly one of the four selectors must be supplied. A selector that names an
object which does not exist is a `not_found` (DOC3 §13), so an empty `evidence`
array always means "this object genuinely has no evidence" (DOC3 §13's
no-partial-success rule), never "the lookup missed".
"""

from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from app.contracts.errors import NotFoundError, ValidationError
from app.contracts.evidence import Evidence
from app.evidence.resolver import EvidenceResolver, evidence_resolver
from app.graph.connection import get_session, graph_guard

router = APIRouter(prefix="/evidence", tags=["evidence"])

_SELECTORS = ("entity_id", "relationship_id", "finding_id", "decision_id")

_EXISTS_ENTITY = "MATCH (n {entity_id: $id}) RETURN n LIMIT 1"
_EXISTS_RELATIONSHIP = "MATCH ()-[r {relationship_id: $id}]->() RETURN r LIMIT 1"
_EXISTS_FINDING = "MATCH (f:Finding {finding_id: $id}) RETURN f LIMIT 1"
_EXISTS_DECISION = "MATCH (rd:ResolutionDecision {decision_id: $id}) RETURN rd LIMIT 1"


class EvidenceResponse(BaseModel):
    """Response body of `GET /evidence` (DOC3 §12.7)."""

    evidence: list[Evidence]


def _resolver() -> EvidenceResolver:
    return evidence_resolver


def _exists(cypher: str, value: str) -> bool:
    with get_session() as session:
        return session.run(cypher, {"id": value}).single() is not None


def _evidence_for(selector: str, value: str) -> EvidenceResponse:
    """Dispatch one evidence lookup through the resolver (DOC3 §9.1)."""
    resolver = _resolver()

    if selector == "entity_id":
        if not _exists(_EXISTS_ENTITY, value):
            raise NotFoundError(f"Entity {value!r} does not exist")
        return EvidenceResponse(evidence=resolver.for_entity(value))

    if selector == "relationship_id":
        if not _exists(_EXISTS_RELATIONSHIP, value):
            raise NotFoundError(f"Relationship {value!r} does not exist")
        return EvidenceResponse(evidence=resolver.for_relationship(value))

    if selector == "finding_id":
        if not _exists(_EXISTS_FINDING, value):
            raise NotFoundError(f"Finding {value!r} does not exist")
        return EvidenceResponse(evidence=resolver.for_finding(value))

    if not _exists(_EXISTS_DECISION, value):
        raise NotFoundError(f"Resolution decision {value!r} does not exist")
    return EvidenceResponse(evidence=resolver.for_resolution_decision(value))


@router.get("", response_model=EvidenceResponse)
def get_evidence(
    entity_id: Optional[str] = None,
    relationship_id: Optional[str] = None,
    finding_id: Optional[str] = None,
    decision_id: Optional[str] = None,
) -> EvidenceResponse:
    """Return the evidence supporting an entity, relationship, finding or decision."""
    supplied = {
        "entity_id": entity_id,
        "relationship_id": relationship_id,
        "finding_id": finding_id,
        "decision_id": decision_id,
    }
    provided = {name: value for name, value in supplied.items() if value}
    if len(provided) != 1:
        raise ValidationError(
            "exactly one of entity_id, relationship_id, finding_id or decision_id is required",
            details={"selectors": list(_SELECTORS)},
        )

    selector, value = next(iter(provided.items()))
    with graph_guard():
        return _evidence_for(selector, value)
