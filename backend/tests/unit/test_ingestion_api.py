from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api import ingestion as ingestion_api
from app.contracts.raw_record import AdapterDescriptor, RawRecord
from app.ingestion.adapter_base import PollResult, SourceAdapter
from app.ingestion.orchestrator import IngestionOrchestrator
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


class _StubAdapter(SourceAdapter):
    def __init__(
        self,
        adapter_id: str,
        dataset: str,
        mode: str,
        enabled: bool,
        records: list[RawRecord] | None = None,
        failure: str | None = None,
    ) -> None:
        self.adapter_id = adapter_id
        self.dataset = dataset
        self.mode = mode
        self.enabled = enabled
        self.records = records or []
        self.failure = failure
        self.last_run_status = "never_run"
        self.last_error = None
        self.poll_calls = 0

    def descriptor(self) -> AdapterDescriptor:
        return AdapterDescriptor(
            adapter_id=self.adapter_id,
            source_type="test",
            dataset=self.dataset,
            mode=self.mode,
            enabled=self.enabled,
            last_run_status=self.last_run_status,
            last_error=self.last_error,
        )

    def fetch_batch(self) -> list[RawRecord]:
        if self.failure:
            raise RuntimeError(self.failure)
        self.last_run_status = "ok"
        return self.records

    def poll(self, cursor: str | None) -> PollResult:
        self.poll_calls += 1
        if self.failure:
            self.last_run_status = "error"
            self.last_error = self.failure
            return PollResult([], cursor or "cursor")
        self.last_run_status = "ok"
        return PollResult(self.records, cursor or "cursor")


def _record(
    record_id: str = "synthetic-1",
    dataset: str = "synthetic_demo",
    adapter_id: str = "synthetic_v1",
) -> RawRecord:
    return RawRecord(
        record_id=record_id,
        dataset=dataset,
        source_type="FIR",
        source_adapter_id=adapter_id,
        ingested_at="2025-01-01T00:00:00Z",
        payload={"text": "record"},
    )


def _runtime(
    *,
    live_enabled: bool = False,
    synthetic_failure: str | None = None,
    live_failure: str | None = None,
    consumer=None,
) -> tuple[
    ingestion_api._IngestionRuntime,
    _StubAdapter,
    _StubAdapter,
    list[RawRecord],
]:
    synthetic = _StubAdapter(
        "synthetic_v1",
        "synthetic_demo",
        "batch",
        True,
        [_record()],
        synthetic_failure,
    )
    live = _StubAdapter(
        "rss_public_v1",
        "live_public",
        "poll",
        True,
        [_record("live-1", "live_public", "rss_public_v1")],
        failure=live_failure,
    )
    received = []
    handoff = consumer or received.extend
    orchestrator = IngestionOrchestrator(
        synthetic,
        handoff,
        live_adapter=live,
        live_adapter_enabled=live_enabled,
    )
    entries = [
        {
            "adapter_id": "synthetic_v1",
            "dataset": "synthetic_demo",
            "mode": "batch",
            "enabled": True,
        },
        {
            "adapter_id": "rss_public_v1",
            "dataset": "live_public",
            "mode": "poll",
            "enabled": True,
        },
    ]
    runtime = ingestion_api._IngestionRuntime(
        SimpleNamespace(LIVE_ADAPTER_ENABLED=live_enabled),
        entries,
        {synthetic.adapter_id: synthetic, live.adapter_id: live},
        orchestrator,
    )
    return runtime, synthetic, live, received


def test_runtime_factory_uses_configured_adapters_and_offline_extractor(monkeypatch):
    ingestion_api._get_ingestion_runtime.cache_clear()
    synthetic = _StubAdapter(
        "synthetic_v1",
        "synthetic_demo",
        "batch",
        True,
        [_record()],
    )
    live = _StubAdapter("rss_public_v1", "live_public", "poll", True)
    entries = [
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
            "feed_url": "https://example.invalid/feed.xml",
        },
    ]
    mock_extractor = MagicMock()

    def build_test_extractor(*, with_llm):
        assert with_llm is False
        return mock_extractor

    def build_test_live_adapter(**kwargs):
        assert kwargs["feed_url"] == "https://example.invalid/feed.xml"
        assert kwargs["poll_interval_seconds"] == 300
        return live

    monkeypatch.setattr(
        ingestion_api,
        "get_config",
        lambda: SimpleNamespace(LIVE_ADAPTER_ENABLED=False),
    )
    monkeypatch.setattr(ingestion_api, "load_adapters_config", lambda: entries)
    monkeypatch.setattr(ingestion_api, "SyntheticAdapter", lambda: synthetic)
    monkeypatch.setattr(ingestion_api, "LivePublicAdapter", build_test_live_adapter)
    monkeypatch.setattr(ingestion_api, "build_extractor", build_test_extractor)

    try:
        runtime = ingestion_api._get_ingestion_runtime()
        result = runtime.run(None)
    finally:
        ingestion_api._get_ingestion_runtime.cache_clear()

    assert result == {
        "status": "ok",
        "records_ingested": 1,
        "message": None,
    }
    mock_extractor.extract_one.assert_called_once_with(_record())
    assert live.poll_calls == 0


def test_default_ingestion_processes_synthetic_dataset_with_live_adapter_off(monkeypatch):
    from app.config import get_config

    monkeypatch.setenv("LIVE_ADAPTER_ENABLED", "false")
    get_config.cache_clear()
    ingestion_api._get_ingestion_runtime.cache_clear()
    try:
        response = client.post("/api/v1/ingestion/run")
        status_response = client.get("/api/v1/ingestion/status")
    finally:
        ingestion_api._get_ingestion_runtime.cache_clear()
        get_config.cache_clear()

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "records_ingested": 31,
        "message": None,
    }
    adapters = status_response.json()["adapters"]
    synthetic_adapter = next(
        adapter for adapter in adapters if adapter["dataset"] == "synthetic_demo"
    )
    live_adapter = next(
        adapter for adapter in adapters if adapter["dataset"] == "live_public"
    )
    assert synthetic_adapter["last_run_status"] == "ok"
    assert live_adapter["enabled"] is False


def test_post_run_fetches_and_hands_synthetic_records_to_extraction(monkeypatch):
    runtime, _, _, received = _runtime()
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run?adapter_id=synthetic_v1")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "records_ingested": 1,
        "message": None,
    }
    assert [record.record_id for record in received] == ["synthetic-1"]


def test_status_lists_configured_adapters_and_effective_live_gate(monkeypatch):
    runtime, _, _, _ = _runtime(live_enabled=False)
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.get("/api/v1/ingestion/status")

    assert response.status_code == 200
    adapters = response.json()["adapters"]
    assert [adapter["adapter_id"] for adapter in adapters] == [
        "synthetic_v1",
        "rss_public_v1",
    ]
    assert adapters[0]["enabled"] is True
    assert adapters[1]["enabled"] is False


@pytest.mark.parametrize(
    "adapter_id",
    ["unknown_adapter", ""],
)
def test_post_run_rejects_invalid_adapter_id(monkeypatch, adapter_id):
    runtime, _, _, _ = _runtime()
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post(
        "/api/v1/ingestion/run",
        params={"adapter_id": adapter_id},
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"


def test_post_run_rejects_live_adapter_when_global_gate_is_off(monkeypatch):
    runtime, _, live, _ = _runtime(live_enabled=False)
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run?adapter_id=rss_public_v1")

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"
    assert live.poll_calls == 0


def test_post_run_reports_live_adapter_poll_failure(monkeypatch):
    runtime, _, _, _ = _runtime(live_enabled=True, live_failure="feed unavailable")
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run?adapter_id=rss_public_v1")

    assert response.status_code == 200
    assert response.json() == {
        "status": "error",
        "records_ingested": 0,
        "message": "feed unavailable",
    }


def test_default_run_hands_each_dataset_to_extraction_separately(monkeypatch):
    batches = []
    runtime, _, _, _ = _runtime(
        live_enabled=True,
        consumer=lambda records: batches.append([record.dataset for record in records]),
    )
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run")

    assert response.status_code == 200
    assert response.json()["records_ingested"] == 2
    assert batches == [["synthetic_demo"], ["live_public"]]


def test_extraction_service_failure_uses_standard_error_envelope(monkeypatch):
    def fail_extraction(_records):
        assert _records
        raise RuntimeError("extractor failed")

    runtime, _, _, _ = _runtime(consumer=fail_extraction)
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run?adapter_id=synthetic_v1")

    assert response.status_code == 500
    assert response.json()["error"]["type"] == "internal_error"


def test_synthetic_adapter_failure_uses_standard_error_envelope(monkeypatch):
    runtime, _, _, _ = _runtime(synthetic_failure="dataset file is unavailable")
    monkeypatch.setattr(ingestion_api, "_get_ingestion_runtime", lambda: runtime)

    response = client.post("/api/v1/ingestion/run?adapter_id=synthetic_v1")

    assert response.status_code == 500
    assert response.json()["error"]["type"] == "internal_error"


def test_runtime_factory_uses_standalone_defaults_when_adapters_yaml_missing(monkeypatch):
    """Standalone Docker context without config/adapters.yaml falls back safely."""
    ingestion_api._get_ingestion_runtime.cache_clear()
    monkeypatch.setattr(
        ingestion_api,
        "get_config",
        lambda: SimpleNamespace(LIVE_ADAPTER_ENABLED=False),
    )

    def _missing_yaml():
        raise FileNotFoundError("config/adapters.yaml missing")

    monkeypatch.setattr(ingestion_api, "load_adapters_config", _missing_yaml)
    try:
        runtime = ingestion_api._get_ingestion_runtime()
        descriptors = runtime.descriptors()
    finally:
        ingestion_api._get_ingestion_runtime.cache_clear()

    assert [d.adapter_id for d in descriptors] == ["synthetic_v1", "rss_public_v1"]
    assert descriptors[0].enabled is True
    assert descriptors[1].enabled is False
