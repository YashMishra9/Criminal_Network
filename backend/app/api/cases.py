"""G3 — Case Workspace API endpoints (DOC3 §12.9).

- POST /cases                              body {title, dataset} -> Case
- GET  /cases/{case_id}                    -> {case, entities, edge_refs, evidence, notes}
- POST /cases/{case_id}/entities           body {entity_id} -> 204
- POST /cases/{case_id}/relationships      body {relationship_id} -> EdgeRef
- POST /cases/{case_id}/notes              body {text, about?} -> Note
- GET  /cases/{case_id}/summary            -> CaseSummaryResult

Errors raised by the Case Workspace (G1/G2) are the typed DOC3 §13 exceptions, so
they surface through A6's `ErrorResponse` envelope unchanged — this router never
invents its own error shape.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Response, status

from app.cases.workspace import CaseWorkspace, case_workspace
from app.contracts.case import Case, CaseDetail, CaseSummaryResult, EdgeRef, Note
from app.contracts.errors import ValidationError
from app.graph.connection import graph_guard

router = APIRouter(prefix="/cases", tags=["cases"])


def _workspace() -> CaseWorkspace:
    return case_workspace


def _body(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("request body must be a JSON object")
    return payload


def _required(body: Dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"'{field}' is required and must be a non-empty string")
    return value.strip()


@router.post("", response_model=Case)
def create_case(payload: Optional[Dict[str, Any]] = None) -> Case:
    """Create a new investigation case (DOC3 §12.9)."""
    body = _body(payload)
    title = _required(body, "title")
    dataset = _required(body, "dataset")
    with graph_guard():
        return _workspace().create_case(title=title, dataset=dataset)


@router.get("/{case_id}", response_model=CaseDetail)
def get_case(case_id: str) -> CaseDetail:
    """Get a case with its associated entities, relationships, evidence and notes."""
    with graph_guard():
        return _workspace().case_detail(case_id)


@router.post("/{case_id}/entities", status_code=status.HTTP_204_NO_CONTENT)
def add_entity(case_id: str, payload: Optional[Dict[str, Any]] = None) -> Response:
    """Associate an entity with a case (DOC3 §12.9, Contract Invariant 11)."""
    body = _body(payload)
    with graph_guard():
        _workspace().add_entity(case_id=case_id, entity_id=_required(body, "entity_id"))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{case_id}/relationships", response_model=EdgeRef)
def add_relationship(case_id: str, payload: Optional[Dict[str, Any]] = None) -> EdgeRef:
    """Associate a relationship via its existing EdgeRef (DOC3 §12.9, Invariant 12)."""
    body = _body(payload)
    with graph_guard():
        return _workspace().add_relationship(
            case_id=case_id, relationship_id=_required(body, "relationship_id")
        )


@router.post("/{case_id}/notes", response_model=Note)
def add_note(case_id: str, payload: Optional[Dict[str, Any]] = None) -> Note:
    """Add a note to a case, optionally scoped via 'about' (DOC3 §12.9)."""
    body = _body(payload)
    text = _required(body, "text")
    about = body.get("about")
    if about is not None and not isinstance(about, dict):
        raise ValidationError("'about' must be an object with 'type' and 'id'")
    with graph_guard():
        return _workspace().add_note(case_id=case_id, text=text, about=about)


@router.get("/{case_id}/summary", response_model=CaseSummaryResult)
def get_case_summary(case_id: str) -> CaseSummaryResult:
    """Generate the investigation summary for a case (DOC3 §12.9, DOC2 §12A)."""
    with graph_guard():
        return _workspace().generate_summary(case_id)
