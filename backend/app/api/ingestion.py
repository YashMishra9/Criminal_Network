"""Ingestion / adapter status API (DOC3 §12.10).

- POST /ingestion/run?adapter_id=  -> { status, records_ingested, message }
- GET  /ingestion/status           -> { adapters: AdapterDescriptor[] }

`POST /ingestion/run` triggers `fetch_batch()` (batch adapters) or `poll()`
(poll adapters) and hands the resulting records to the documented
Extraction → Resolution → Graph Write pipeline (`app.ingestion.pipeline`).

Contract Invariant 7: the live adapter is never a demo dependency. It only runs
when `LIVE_ADAPTER_ENABLED` is true, and a disabled or unreachable live adapter
reports a typed error message without affecting the synthetic path.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from app.config import get_config, load_adapters_config
from app.contracts.errors import ValidationError
from app.contracts.raw_record import AdapterDescriptor, RawRecord
from app.graph.connection import graph_guard
from app.ingestion.live_public_adapter import LivePublicAdapter
from app.ingestion.pipeline import ingest_records
from app.ingestion.synthetic_adapter import SyntheticAdapter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ingestion", tags=["ingestion"])

SYNTHETIC_ADAPTER_ID = "synthetic_v1"
LIVE_ADAPTER_ID = "rss_public_v1"


class IngestionRunResponse(BaseModel):
    """Response body of `POST /ingestion/run` (DOC3 §12.10)."""

    status: str
    records_ingested: int
    message: Optional[str] = None


class IngestionStatusResponse(BaseModel):
    """Response body of `GET /ingestion/status` (DOC3 §12.10)."""

    adapters: List[AdapterDescriptor]


# Adapter instances are held for the lifetime of the process so their
# AdapterDescriptor.last_run_status / last_run_at reflect this session's runs
# (DOC3 §3: adapters update their own descriptor on every call).
_adapters: Dict[str, Any] = {}
_cursors: Dict[str, Optional[str]] = {}


def _adapter_config(adapter_id: str) -> Dict[str, Any]:
    for entry in load_adapters_config():
        if entry.get("adapter_id") == adapter_id:
            return entry
    raise ValidationError(f"Unknown adapter_id {adapter_id!r}")


def _build_adapter(adapter_id: str):
    if adapter_id in _adapters:
        return _adapters[adapter_id]

    entry = _adapter_config(adapter_id)
    if entry["mode"] == "batch":
        adapter = SyntheticAdapter()
    else:
        feed_url = entry.get("feed_url")
        if not feed_url:
            raise ValidationError(f"Adapter {adapter_id!r} has no feed_url configured")
        adapter = LivePublicAdapter(
            feed_url=feed_url,
            poll_interval_seconds=float(entry.get("poll_interval_seconds") or 300),
        )

    _adapters[adapter_id] = adapter
    return adapter


def _reset_adapters() -> None:
    """Drop cached adapter instances (used by tests)."""
    _adapters.clear()
    _cursors.clear()


@router.post("/run", response_model=IngestionRunResponse)
def run_ingestion(adapter_id: Optional[str] = None) -> IngestionRunResponse:
    """Trigger one ingestion run for the named adapter (DOC3 §12.10)."""
    adapter_id = adapter_id or SYNTHETIC_ADAPTER_ID
    entry = _adapter_config(adapter_id)
    config = get_config()

    if entry["dataset"] == "live_public" and not config.LIVE_ADAPTER_ENABLED:
        # Contract Invariant 7 — the live adapter is optional and non-blocking.
        return IngestionRunResponse(
            status="error",
            records_ingested=0,
            message=(
                f"Adapter {adapter_id!r} is disabled. Set LIVE_ADAPTER_ENABLED=true to run "
                "the public/live adapter; the synthetic demo path does not need it."
            ),
        )

    adapter = _build_adapter(adapter_id)
    descriptor = adapter.descriptor()

    try:
        if descriptor.mode == "batch":
            records: List[RawRecord] = adapter.fetch_batch()
        else:
            poll_result = adapter.poll(_cursors.get(adapter_id))
            records = list(poll_result.records)
            _cursors[adapter_id] = poll_result.next_cursor
    except NotImplementedError as exc:
        return IngestionRunResponse(status="error", records_ingested=0, message=str(exc))
    except Exception as exc:  # pragma: no cover - defensive: adapters must not raise
        logger.exception("Adapter %s raised during run", adapter_id)
        return IngestionRunResponse(
            status="error", records_ingested=0, message=f"Adapter run failed: {exc}"
        )

    with graph_guard():
        summary = ingest_records(records, dataset=entry["dataset"])

    return IngestionRunResponse(
        status="ok",
        records_ingested=summary.records,
        message=(
            f"{summary.records} records ingested into {entry['dataset']}: "
            f"{summary.entities} entities, {summary.relationships} relationships, "
            f"{summary.evidence} evidence records."
        ),
    )


@router.get("/status", response_model=IngestionStatusResponse)
def get_ingestion_status() -> IngestionStatusResponse:
    """Report every configured adapter and its last run status (DOC3 §12.10)."""
    config = get_config()
    descriptors: List[AdapterDescriptor] = []

    for entry in load_adapters_config():
        adapter_id = entry["adapter_id"]
        enabled = bool(entry["enabled"])
        if entry["dataset"] == "live_public":
            enabled = enabled and config.LIVE_ADAPTER_ENABLED

        try:
            descriptor = _build_adapter(adapter_id).descriptor()
        except Exception as exc:  # pragma: no cover - config/network failure
            logger.warning("Could not build adapter %s: %s", adapter_id, exc)
            descriptor = AdapterDescriptor(
                adapter_id=adapter_id,
                source_type=entry["source_type"],
                dataset=entry["dataset"],
                mode=entry["mode"],
                enabled=enabled,
                poll_interval_seconds=entry.get("poll_interval_seconds"),
                last_run_at=None,
                last_run_status="error",
                last_error=str(exc),
            )

        descriptors.append(descriptor.model_copy(update={"enabled": enabled}))

    return IngestionStatusResponse(adapters=descriptors)
