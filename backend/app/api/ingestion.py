"""Ingestion and adapter-status API (DOC3 §12.10)."""

import logging
from functools import lru_cache
from typing import Any, Optional

from fastapi import APIRouter

from app.config import Config, get_config, load_adapters_config
from app.contracts.errors import ValidationError
from app.contracts.raw_record import AdapterDescriptor, RawRecord
from app.extraction.extractor import Extractor, build_extractor
from app.ingestion.adapter_base import SourceAdapter
from app.ingestion.live_public_adapter import LivePublicAdapter
from app.ingestion.orchestrator import IngestionOrchestrator
from app.ingestion.synthetic_adapter import SyntheticAdapter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ingestion", tags=["ingestion"])

_STANDALONE_ADAPTER_DEFAULTS: list[dict[str, Any]] = [
    {
        "adapter_id": "synthetic_v1",
        "source_type": "synthetic",
        "dataset": "synthetic_demo",
        "mode": "batch",
        "enabled": True,
        "poll_interval_seconds": None,
    },
    {
        "adapter_id": "rss_public_v1",
        "source_type": "rss",
        "dataset": "live_public",
        "mode": "poll",
        "enabled": False,
        "poll_interval_seconds": 300,
        "feed_url": "https://feeds.bbci.co.uk/news/world/rss.xml",
    },
]


class _IngestionRuntime:
    """Configured adapters, extraction handoff, and their shared orchestrator."""

    def __init__(
        self,
        config: Config,
        entries: list[dict[str, Any]],
        adapters: dict[str, SourceAdapter],
        orchestrator: IngestionOrchestrator,
    ) -> None:
        self._config = config
        self._entries = entries
        self._adapters = adapters
        self._orchestrator = orchestrator

    def descriptors(self) -> list[AdapterDescriptor]:
        """Return configured adapters with their latest in-process run status."""
        descriptors = []
        for entry in self._entries:
            adapter = self._adapters[entry["adapter_id"]]
            descriptor = adapter.descriptor()
            is_live = entry["dataset"] == "live_public"
            descriptors.append(
                descriptor.model_copy(
                    update={
                        "enabled": bool(entry["enabled"])
                        and (not is_live or self._config.LIVE_ADAPTER_ENABLED)
                    }
                )
            )
        return descriptors

    def run(self, adapter_id: Optional[str]) -> dict[str, Any]:
        """Run one configured adapter or all adapters enabled for this process."""
        if adapter_id is not None:
            if not adapter_id.strip():
                raise ValidationError("adapter_id must be a non-empty configured ID")
            entries = [
                entry for entry in self._entries
                if entry["adapter_id"] == adapter_id
            ]
            if not entries:
                raise ValidationError(
                    f"Unknown adapter_id '{adapter_id}'.",
                    details={"adapter_id": adapter_id},
                )
            entry = entries[0]
            if not entry["enabled"]:
                raise ValidationError(
                    f"Adapter '{adapter_id}' is disabled.",
                    details={"adapter_id": adapter_id},
                )
            if (
                entry["dataset"] == "live_public"
                and not self._config.LIVE_ADAPTER_ENABLED
            ):
                raise ValidationError(
                    "The live adapter is disabled by LIVE_ADAPTER_ENABLED.",
                    details={"adapter_id": adapter_id},
                )
            selected = entries
        else:
            if not any(
                entry["dataset"] == "synthetic_demo" and entry["enabled"]
                for entry in self._entries
            ):
                raise RuntimeError(
                    "The synthetic adapter must be enabled for the default "
                    "offline ingestion run."
                )
            selected = [
                entry
                for entry in self._entries
                if entry["enabled"]
                and (
                    entry["dataset"] != "live_public"
                    or self._config.LIVE_ADAPTER_ENABLED
                )
            ]

        total = 0
        failed_messages = []
        for entry in selected:
            if entry["mode"] == "batch":
                count = self._orchestrator.run_batch()
            else:
                count = self._orchestrator.run_poll()
            total += count

            descriptor = self._adapters[entry["adapter_id"]].descriptor()
            if descriptor.last_run_status == "error":
                failed_messages.append(
                    descriptor.last_error or f"Adapter '{entry['adapter_id']}' failed."
                )

        return {
            "status": "error" if failed_messages else "ok",
            "records_ingested": total,
            "message": "; ".join(failed_messages) if failed_messages else None,
        }


def _configured_adapter(entry: dict[str, Any]) -> SourceAdapter:
    """Construct one of the source adapters supported by this application."""
    if (
        entry["dataset"] == "synthetic_demo"
        and entry["source_type"] == "synthetic"
        and entry["mode"] == "batch"
    ):
        adapter: SourceAdapter = SyntheticAdapter()
    elif (
        entry["dataset"] == "live_public"
        and entry["source_type"] == "rss"
        and entry["mode"] == "poll"
    ):
        feed_url = entry.get("feed_url")
        if not feed_url:
            raise ValueError(
                f"Configured RSS adapter '{entry['adapter_id']}' has no feed_url."
            )
        adapter = LivePublicAdapter(
            feed_url=feed_url,
            poll_interval_seconds=entry["poll_interval_seconds"],
        )
    else:
        raise ValueError(
            f"No source adapter implementation matches configuration "
            f"'{entry['adapter_id']}'."
        )

    descriptor = adapter.descriptor()
    if descriptor.adapter_id != entry["adapter_id"]:
        raise ValueError(
            f"Configured adapter_id '{entry['adapter_id']}' does not match "
            f"implementation ID '{descriptor.adapter_id}'."
        )
    return adapter


@lru_cache(maxsize=1)
def _get_ingestion_runtime() -> _IngestionRuntime:
    """Create the process-local adapter runtime and B5 extraction handoff."""
    config = get_config()
    try:
        entries = load_adapters_config()
    except FileNotFoundError:
        logger.warning(
            "config/adapters.yaml not found (standalone backend context); "
            "using default adapter descriptor definitions."
        )
        entries = [dict(entry) for entry in _STANDALONE_ADAPTER_DEFAULTS]
    adapter_ids = [entry["adapter_id"] for entry in entries]
    if len(adapter_ids) != len(set(adapter_ids)):
        raise ValueError("Adapter configuration contains duplicate adapter IDs.")

    adapters = {
        entry["adapter_id"]: _configured_adapter(entry)
        for entry in entries
    }
    synthetic_entries = [
        entry for entry in entries if entry["dataset"] == "synthetic_demo"
    ]
    live_entries = [entry for entry in entries if entry["dataset"] == "live_public"]
    if len(synthetic_entries) != 1 or len(live_entries) > 1:
        raise ValueError(
            "Ingestion requires exactly one synthetic adapter and at most one "
            "live adapter."
        )

    extractor: Optional[Extractor] = None

    def extract_records(records: list[RawRecord]) -> None:
        nonlocal extractor
        datasets = {record.dataset for record in records}
        if len(datasets) > 1:
            raise RuntimeError(
                "A single adapter handoff contained records from multiple datasets."
            )
        if extractor is None:
            extractor = build_extractor(with_llm=False)
        for record in records:
            extractor.extract_one(record)

    synthetic_entry = synthetic_entries[0]
    live_adapter = None
    if live_entries and live_entries[0]["enabled"]:
        live_adapter = adapters[live_entries[0]["adapter_id"]]

    orchestrator = IngestionOrchestrator(
        synthetic_adapter=adapters[synthetic_entry["adapter_id"]],
        live_adapter=live_adapter,
        live_adapter_enabled=(
            config.LIVE_ADAPTER_ENABLED
            and bool(live_entries)
            and bool(live_entries[0]["enabled"])
        ),
        consumer=extract_records,
    )
    return _IngestionRuntime(config, entries, adapters, orchestrator)


@router.post("/run")
def run_ingestion(adapter_id: Optional[str] = None) -> dict[str, Any]:
    """Run configured source adapters and hand records to B5 extraction."""
    return _get_ingestion_runtime().run(adapter_id)


@router.get("/status")
def get_ingestion_status() -> dict[str, list[AdapterDescriptor]]:
    """Return all configured adapter descriptors and their run status."""
    return {"adapters": _get_ingestion_runtime().descriptors()}
