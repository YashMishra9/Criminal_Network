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


def test_answer_key_relationships_match_doc3_endpoint_types_and_source_direction():
    answer_key = json.loads(_ANSWER_KEY_PATH.read_text(encoding="utf-8"))
    records_by_file = _load_dataset_records()
    entities_by_id = {
        entity["expected_entity_id"]: entity
        for entity in answer_key["canonical_entities"]
    }
    records_by_id = {
        record["record_id"]: record
        for records in records_by_file.values()
        for record in records
    }
    endpoint_types = {
        "CALLED": ({"Person", "Phone"}, {"Person", "Phone"}),
        "OWNS": ({"Person"}, {"Vehicle", "BankAccount", "Phone"}),
        "USED": ({"Person"}, {"Phone", "Vehicle"}),
        "TRANSFERRED": ({"BankAccount"}, {"BankAccount"}),
        "VISITED": ({"Person"}, {"Location"}),
        "MET": ({"Person"}, {"Person"}),
        "WORKS_FOR": ({"Person"}, {"Organization"}),
        "PART_OF": (None, {"Case", "Organization"}),
    }

    for relationship in answer_key["expected_relationships"]:
        if relationship["type"] not in endpoint_types:
            continue
        from_type, to_type = endpoint_types[relationship["type"]]
        source_type = entities_by_id[relationship["from"]]["entity_type"]
        target_type = entities_by_id[relationship["to"]]["entity_type"]
        if from_type is not None:
            assert source_type in from_type, relationship
        assert target_type in to_type, relationship

        if relationship["type"] == "CALLED":
            source_phone = entities_by_id[relationship["from"]][
                "canonical_display_name"
            ].removeprefix("+91")
            target_phone = entities_by_id[relationship["to"]][
                "canonical_display_name"
            ].removeprefix("+91")
            for record_id in relationship["evidence"]:
                record = records_by_id[record_id]
                assert record["payload"]["caller"] == source_phone
                assert record["payload"]["callee"] == target_phone

        if relationship["type"] == "TRANSFERRED":
            source_account = entities_by_id[relationship["from"]][
                "canonical_display_name"
            ]
            target_account = entities_by_id[relationship["to"]][
                "canonical_display_name"
            ]
            for record_id in relationship["evidence"]:
                record = records_by_id[record_id]
                assert record["payload"]["from_account"] == source_account
                assert record["payload"]["to_account"] == target_account

    called_evidence = {
        record_id
        for relationship in answer_key["expected_relationships"]
        if relationship["type"] == "CALLED"
        for record_id in relationship["evidence"]
    }
    assert called_evidence == {
        f"cdr_{record_number:03d}" for record_number in range(1, 11)
    }
    assert not any(
        "txn_005" in relationship["evidence"]
        and relationship["type"] == "TRANSFERRED"
        for relationship in answer_key["expected_relationships"]
    )


def test_answer_key_counts_and_qualified_account_evidence_are_explicit():
    answer_key = json.loads(_ANSWER_KEY_PATH.read_text(encoding="utf-8"))
    entities = {
        entity["expected_entity_id"]: entity
        for entity in answer_key["canonical_entities"]
    }
    relationships = answer_key["expected_relationships"]

    assert len(entities) == 18
    assert len(relationships) == 23
    assert entities["ent_bankacct_intl_dubai_7788"]["raw_mentions"] == [
        {
            "source_file": "transactions/records.json",
            "raw_text": "INTL-DUBAI-7788",
            "record_id": "txn_006",
            "field": "to_account",
        }
    ]

    rahul_ownership = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "OWNS"
        and relationship["to"] == "ent_bankacct_hdfc_priv_1234"
    )
    priya_ownership = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "OWNS"
        and relationship["to"] == "ent_bankacct_sbi_save_5678"
    )
    vehicle_ownership = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "OWNS"
        and relationship["to"] == "ent_vehicle_mh01ab1234"
    )
    vehicle_use = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "USED"
        and relationship["to"] == "ent_vehicle_dl05cd5678"
    )
    corporate_account = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "PART_OF"
        and relationship["from"] == "ent_bankacct_sbi_corp_9012"
    )
    company_association = next(
        relationship
        for relationship in relationships
        if relationship["type"] == "ASSOCIATED_WITH"
        and relationship["from"] == "ent_org_khanna_enterprises"
        and relationship["to"] == "ent_org_global_trading_fze"
    )
    assert rahul_ownership["evidence"] == ["pr_001", "txn_004"]
    assert "believed" in rahul_ownership["note"].casefold()
    assert priya_ownership["evidence"] == ["txn_001"]
    assert "allegation" in priya_ownership["note"].casefold()
    assert vehicle_ownership["evidence"] == ["veh_001"]
    assert vehicle_use["evidence"] == ["fir_002"]
    assert corporate_account["to"] == "ent_org_khanna_enterprises"
    assert company_association["evidence"] == ["pr_report_001"]
    global_trading = entities["ent_org_global_trading_fze"]
    assert not any(
        "linked to khanna" in signal.casefold()
        for signal in global_trading["resolution_signals"]
    )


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
