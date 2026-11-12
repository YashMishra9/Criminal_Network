"""Integrity checks for the H1 synthetic dataset and its resolution answer key."""

import json
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DATASET_ROOT = _REPO_ROOT / "data" / "synthetic"
_ANSWER_KEY_PATH = _DATASET_ROOT / "answer_key.json"


def _load_dataset_records() -> dict[str, list[dict]]:
    records_by_file = {}
    for path in _DATASET_ROOT.rglob("*.json"):
        if path == _ANSWER_KEY_PATH:
            continue
        contents = json.loads(path.read_text(encoding="utf-8"))
        records = contents if isinstance(contents, list) else [contents]
        records_by_file[path.relative_to(_DATASET_ROOT).as_posix()] = records
    return records_by_file


def test_answer_key_mentions_and_relationships_reference_dataset():
    answer_key = json.loads(_ANSWER_KEY_PATH.read_text(encoding="utf-8"))
    records_by_file = _load_dataset_records()
    all_record_ids = {
        record["record_id"]
        for records in records_by_file.values()
        for record in records
    }

    entities = answer_key["canonical_entities"]
    entity_ids = [entity["expected_entity_id"] for entity in entities]
    assert entity_ids
    assert len(entity_ids) == len(set(entity_ids))

    for entity in entities:
        assert entity["raw_mentions"]
        for mention in entity["raw_mentions"]:
            source_records = records_by_file.get(mention["source_file"])
            assert source_records is not None, mention["source_file"]

            referenced_ids = mention.get("records")
            if referenced_ids is None:
                referenced_ids = [mention["record_id"]] if "record_id" in mention else None
            if referenced_ids is None:
                assert len(source_records) == 1, (
                    f"Array source requires record_id(s): {mention['source_file']}"
                )
                referenced_records = source_records
            else:
                referenced_records = [
                    record for record in source_records
                    if record["record_id"] in referenced_ids
                ]
                assert {record["record_id"] for record in referenced_records} == set(
                    referenced_ids
                )

            raw_text = mention["raw_text"].casefold()
            assert any(
                raw_text in json.dumps(record, ensure_ascii=False).casefold()
                for record in referenced_records
            ), f"{raw_text!r} is absent from {mention['source_file']}"

    for relationship in answer_key["expected_relationships"]:
        assert relationship["from"] in entity_ids
        assert relationship["to"] in entity_ids
        assert relationship["evidence"]
        assert set(relationship["evidence"]) <= all_record_ids


def test_multiple_canonical_entities_have_cross_source_aliases():
    from app.ingestion.synthetic_adapter import _SOURCE_TYPE_MAP

    answer_key = json.loads(_ANSWER_KEY_PATH.read_text(encoding="utf-8"))
    cross_source_entities = []

    for entity in answer_key["canonical_entities"]:
        source_types = {
            _SOURCE_TYPE_MAP[Path(mention["source_file"]).parts[0]]
            for mention in entity["raw_mentions"]
        }
        if len(source_types) >= 2:
            cross_source_entities.append(entity["expected_entity_id"])

    assert len(cross_source_entities) >= 3, (
        "H1 requires deliberate aliases across multiple source types"
    )
