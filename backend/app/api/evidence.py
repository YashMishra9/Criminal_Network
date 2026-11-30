"""Evidence retrieval API (DOC3 §12.7), backed exclusively by C4."""

import logging
from typing import Optional

from fastapi import APIRouter
from neo4j.exceptions import AuthError, ServiceUnavailable

from app.contracts.evidence import Evidence
from app.contracts.errors import GraphUnavailableError, ValidationError
from app.evidence.resolver import evidence_resolver

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/evidence", tags=["evidence"])


@router.get("")
def get_evidence(
    entity_id: Optional[str] = None,
    relationship_id: Optional[str] = None,
    finding_id: Optional[str] = None,
    decision_id: Optional[str] = None,
) -> dict[str, list[Evidence]]:
    """Resolve evidence for exactly one entity, relationship, finding, or decision."""
    references = [
        ("entity_id", entity_id, evidence_resolver.for_entity),
        ("relationship_id", relationship_id, evidence_resolver.for_relationship),
        ("finding_id", finding_id, evidence_resolver.for_finding),
        (
            "decision_id",
            decision_id,
            evidence_resolver.for_resolution_decision,
        ),
    ]
    selected = [
        (name, value, resolver)
        for name, value, resolver in references
        if value is not None
    ]
    if len(selected) != 1:
        raise ValidationError(
            "Exactly one of entity_id, relationship_id, finding_id, or "
            "decision_id must be provided.",
            details={"provided": [name for name, _, _ in selected]},
        )

    reference_name, reference_id, resolver = selected[0]
    if not reference_id.strip():
        raise ValidationError(f"{reference_name} must be a non-empty ID.")

    try:
        evidence = resolver(reference_id)
    except (ServiceUnavailable, AuthError, OSError) as exc:
        logger.warning(
            "Neo4j unavailable while resolving evidence for %s=%s: %s",
            reference_name,
            reference_id,
            exc,
        )
        raise GraphUnavailableError(
            "Neo4j graph is unavailable. Try again later.",
            details={"original_error": str(exc)},
        ) from exc

    return {"evidence": evidence}
