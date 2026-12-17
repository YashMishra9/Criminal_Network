"""Ingestion → Graph pipeline (DOC3 §3, §4, §5, §6; Contract Invariant 8).

One place that takes `RawRecord`s from an adapter and drives them through the
documented pipeline into the graph:

    RawRecord[] → Extraction (B5/B6) → Entity Resolution (B7)
                → Evidence (C3) → CanonicalEntity (C2)
                → ResolutionDecision (C3) → Relationship + EdgeRef + SUPPORTS (C2)

Adapters never touch Neo4j themselves (Contract Invariant 8): they only produce
records, and every write here goes through the Graph Write Layer.

`scripts/seed_demo.py` remains the offline CLI that performs the same steps for
the bundled synthetic dataset; this module is what the `/ingestion/run` endpoint
uses so an operator can trigger the same pipeline from the dashboard.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel

from app.contracts.entity import CanonicalEntity
from app.contracts.evidence import Evidence
from app.contracts.raw_record import RawRecord
from app.contracts.relationship import Relationship
from app.extraction.extractor import build_extractor
from app.graph.write_layer import (
    evidence_from_raw_record,
    write_entity,
    write_evidence,
    write_relationship,
    write_resolution_decision,
)
from app.resolution.resolver import BatchResolver

logger = logging.getLogger(__name__)

DATASETS = frozenset({"synthetic_demo", "live_public"})


class IngestSummary(BaseModel):
    """Counts produced by one pipeline run (informational; not a DOC3 contract type)."""

    records: int = 0
    entity_mentions: int = 0
    relationship_mentions: int = 0
    entities: int = 0
    relationships: int = 0
    evidence: int = 0
    skipped_relationships: int = 0


def _snippet(record: RawRecord) -> str:
    text = getattr(record, "payload_text", None)
    if text:
        return text[:200]
    return f"{record.source_type} record {record.record_id}"


def ingest_records(records: Sequence[RawRecord], dataset: str) -> IngestSummary:
    """Run records through extraction → resolution → graph writes.

    Args:
        records: `RawRecord`s produced by a source adapter.
        dataset: the dataset the records belong to (`synthetic_demo` | `live_public`).

    Returns:
        `IngestSummary` with the counts written.

    Raises:
        ValueError: if the dataset is unknown or a record belongs to another dataset
            (Contract Invariant 2 — one pipeline run never mixes datasets).
    """
    if dataset not in DATASETS:
        raise ValueError(f"dataset must be one of {sorted(DATASETS)}, got {dataset!r}")

    records = list(records)
    for record in records:
        if record.dataset != dataset:
            raise ValueError(
                f"record {record.record_id!r} belongs to dataset {record.dataset!r}, "
                f"not {dataset!r} (Contract Invariant 2)"
            )

    summary = IngestSummary(records=len(records))
    if not records:
        return summary

    # --- Extraction (B5/B6): non-LLM path only, so ingestion never depends on the LLM
    # (Contract Invariant 4).
    extractor = build_extractor(with_llm=False)
    entity_mentions: List[Any] = []
    rel_mentions_by_record: Dict[str, List[Any]] = {}

    for record in records:
        result = extractor.extract_one(record)
        entity_mentions.extend(result.entities)
        rel_mentions_by_record[record.record_id] = list(result.relationships)

    summary.entity_mentions = len(entity_mentions)
    summary.relationship_mentions = sum(len(v) for v in rel_mentions_by_record.values())

    # --- Resolution (B7)
    resolution = BatchResolver().resolve(entity_mentions, dataset=dataset)
    entities: List[CanonicalEntity] = list(resolution.entities)

    # --- Evidence (C3), one node per record, idempotent on (source_id, dataset)
    evidence_by_record: Dict[str, Evidence] = {}
    for record in records:
        evidence = write_evidence(
            evidence_from_raw_record(
                record_id=record.record_id,
                dataset=record.dataset,
                source_type=record.source_type,
                ingested_at=record.ingested_at,
                occurred_at=record.occurred_at,
                snippet=_snippet(record),
            )
        )
        evidence_by_record[record.record_id] = evidence
    summary.evidence = len(evidence_by_record)

    # --- Entities (C2) then decisions (C3), so RESOLVED_FROM/BASED_ON have their endpoints
    for entity in entities:
        write_entity(entity)
    summary.entities = len(entities)

    for decision in resolution.decisions:
        write_resolution_decision(decision)

    # --- Relationships (C2): resolve mention endpoints, attach evidence, write
    mention_to_entity: Dict[str, str] = {}
    for entity in entities:
        for mention_id in entity.resolved_from:
            mention_to_entity[mention_id] = entity.entity_id

    for record in records:
        evidence = evidence_by_record.get(record.record_id)
        if evidence is None:
            continue
        for mention in rel_mentions_by_record.get(record.record_id, []):
            from_entity_id = mention_to_entity.get(mention.from_mention_id)
            to_entity_id = mention_to_entity.get(mention.to_mention_id)
            if not from_entity_id or not to_entity_id:
                summary.skipped_relationships += 1
                continue

            occurred_at: Optional[str] = mention.occurred_at
            valid_from = occurred_at or evidence.ingested_at
            attributes = dict(mention.attributes) if mention.attributes else {}
            if not occurred_at:
                # DOC3 §2.4 — the fallback must be visible to the Timeline.
                attributes["timestamp_is_fallback"] = True

            relationship = Relationship(
                relationship_id=_new_uuid(),
                relationship_type=mention.relationship_type,
                from_entity_id=from_entity_id,
                to_entity_id=to_entity_id,
                dataset=dataset,
                attributes=attributes,
                valid_from=valid_from,
                evidence_ids=[evidence.evidence_id],
                created_at=_iso_now(),
                updated_at=_iso_now(),
            )

            try:
                write_relationship(relationship, evidence_list=[evidence])
            except ValueError as exc:
                logger.error("write_relationship failed for %s: %s", relationship.relationship_id, exc)
                summary.skipped_relationships += 1
                continue
            summary.relationships += 1

    logger.info(
        "ingest_records: %d records → %d entities, %d relationships, %d evidence",
        summary.records,
        summary.entities,
        summary.relationships,
        summary.evidence,
    )
    return summary


def _new_uuid() -> str:
    import uuid

    return str(uuid.uuid4())


def _iso_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
