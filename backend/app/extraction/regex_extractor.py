"""Regex-based entity/relationship extractor — B5, DOC3 §4.

Extracts well-formed identifiers from structured payload fields using
regex patterns and field-name heuristics. No NLP or ML dependencies —
runs in full offline mode without any model download.

Handles the following DOC3 §1.3 entity types:
  Phone          — 10-digit Indian mobile numbers, optionally +91 prefix
  Vehicle        — Indian vehicle registration plates (MH-01-AB-1234, DL05CD5678)
  BankAccount    — account numbers matching known patterns in the H1 dataset
  Transaction    — transaction records from the 'transaction' source type
  Organization   — company names from structured payload fields
  Person         — names from structured payload fields (fallback, no NLP)
  Location       — location strings from structured payload fields

Relationship types extracted:
  CALLED         — from CDR records (caller → callee)
  TRANSFERRED    — from transaction records (from_account → to_account)
  OWNS           — registered vehicle owner or explicitly linked person/account
  PART_OF        — corporate bank account linked to an organization holder
  USED           — person explicitly reported driving or using a vehicle
  WORKS_FOR      — person/company pair with an explicit role
  MET            — named people explicitly reported as meeting
  VISITED        — surveillance, last-seen, or check-in location
  ASSOCIATED_WITH — organization named as an MoU counterpart
"""

import hashlib
import logging
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.contracts.mention import (
    EntityMention,
    EntityType,
    RelationshipMention,
    RelationshipType,
)
from app.contracts.raw_record import RawRecord

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Indian 10-digit mobile number (optionally with +91 / 91 prefix)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+91[\s\-]?|91[\s\-]?)?([6-9]\d{9})(?!\d)"
)

# Indian vehicle registration plate — various formats:
# MH-01-AB-1234  MH01AB1234  DL-05-CD-5678  KA01MN9999
_VEHICLE_RE = re.compile(
    r"\b([A-Z]{2})[\s\-]?(\d{2})[\s\-]?([A-Z]{1,3})[\s\-]?(\d{1,4})\b"
)

# Bank account identifiers used in H1 dataset (format: BANK-TYPE-NNNN)
_BANK_ACCOUNT_RE = re.compile(
    r"\b([A-Z]{2,10}-[A-Z]{2,8}-\d{4})\b"
)

# PAN number (Indian permanent account number)
_PAN_RE = re.compile(r"\b([A-Z]{5}\d{4}[A-Z])\b")
_ORG_TEXT_RE = re.compile(
    r"\b(?:[A-Z][A-Za-z&'.-]*\s+){0,3}"
    r"(?i:enterprises?|trading|exports?|industries|corporation|limited|ltd|fze|llc|inc|co)\b"
    r"(?:\s+(?i:pvt|ltd|limited|fze|llc|inc|corp)\b){0,2}"
)
_HOTEL_LOCATION_RE = re.compile(
    r"\bHotel\s+[A-Z][A-Za-z'-]*(?:[\s,]+[A-Z][A-Za-z'-]*){1,2}\b"
)
_IDENTIFIED_PERSON_RE = re.compile(
    r"\bidentified\s+as\s+(.+?)(?=\s+from\b|\s*\(|[,;]|$)",
    re.IGNORECASE,
)
_OBSERVED_PERSON_NAME_RE = re.compile(
    r"\byrs?\b[^,]*,\s*([A-Z][A-Za-z'.-]+(?:\s+[A-Z][A-Za-z'.-]+)+)"
    r"(?=\s+(?:entering|using|arrived|left|from)\b|\s*\(|[,;]|$)",
    re.IGNORECASE,
)
_LOCATION_DATE_RE = re.compile(r",?\s+\d{4}-\d{2}-\d{2}.*$")
_EMPLOYMENT_ROLE_RE = re.compile(
    r"\b(?:managing\s+director|director|manager|employee|officer|staff)\b",
    re.IGNORECASE,
)

_ORGANIZATION_TERMS = frozenset({
    "bank", "co", "company", "corp", "corporation", "enterprise", "enterprises",
    "exports", "fze", "inc", "industries", "limited", "llc", "ltd", "pvt", "trading",
})
_NARRATIVE_FIELDS = {
    "FIR": ("description", "vehicle_seen"),
    "police_report": ("summary", "next_steps", "subject"),
    "transaction": ("narration",),
    "surveillance": ("notes",),
    "social_media": ("post_text",),
    "rss": ("title", "description"),
}


def _make_mention_id(record_id: str, entity_type: str, raw_value: str, idx: int = 0) -> str:
    """Generate a stable, globally-unique mention_id."""
    digest = hashlib.sha256(
        f"{record_id}|{entity_type}|{raw_value}|{idx}".encode()
    ).hexdigest()[:12]
    return f"m_{entity_type[:3].lower()}_{digest}"


def _make_rel_id(record_id: str, rel_type: str, from_id: str, to_id: str) -> str:
    digest = hashlib.sha256(
        f"{record_id}|{rel_type}|{from_id}|{to_id}".encode()
    ).hexdigest()[:12]
    return f"rm_{rel_type.lower()[:6]}_{digest}"


def _make_named_mention(
    record: RawRecord,
    entity_type: EntityType,
    raw_text: str,
    idx: int,
    confidence: float,
    attributes: Optional[Dict[str, Any]] = None,
) -> EntityMention:
    return EntityMention(
        mention_id=_make_mention_id(record.record_id, entity_type, raw_text, idx),
        record_id=record.record_id,
        dataset=record.dataset,
        entity_type=entity_type,
        raw_text=raw_text,
        normalized_value=None,
        attributes=attributes or {},
        extraction_method="regex",
        confidence=confidence,
    )


def _is_organization_name(value: str) -> bool:
    words = set(re.findall(r"[a-z]+", value.casefold()))
    return bool(words & _ORGANIZATION_TERMS)


def _location_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _make_relationship_mention(
    record: RawRecord,
    relationship_type: RelationshipType,
    from_entity: EntityMention,
    to_entity: EntityMention,
    attributes: Optional[Dict[str, Any]] = None,
) -> RelationshipMention:
    return RelationshipMention(
        relationship_mention_id=_make_rel_id(
            record.record_id,
            relationship_type,
            from_entity.mention_id,
            to_entity.mention_id,
        ),
        record_id=record.record_id,
        dataset=record.dataset,
        relationship_type=relationship_type,
        from_mention_id=from_entity.mention_id,
        to_mention_id=to_entity.mention_id,
        occurred_at=record.occurred_at,
        attributes=attributes or {},
        extraction_method="regex",
    )


def _explicitly_met(text: str, left: EntityMention, right: EntityMention) -> bool:
    """Require the source text to state that these two named people met."""
    for first, second in ((left, right), (right, left)):
        pattern = (
            re.escape(first.raw_text)
            + r"(?:\s*\([^)]*\))?\s+met\s+"
            + re.escape(second.raw_text)
        )
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


def _explicitly_met_at(
    text: str,
    left: EntityMention,
    right: EntityMention,
    location: EntityMention,
) -> bool:
    location_words = [
        re.escape(word) for word in re.split(r"[\s,]+", location.raw_text) if word
    ]
    location_pattern = r"[\s,]+".join(location_words)
    for first, second in ((left, right), (right, left)):
        pattern = (
            re.escape(first.raw_text)
            + r"(?:\s*\([^)]*\))?\s+met\s+"
            + re.escape(second.raw_text)
            + r"(?:\s*\([^)]*\))?\s+(?:at|in)\s+"
            + location_pattern
        )
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


# ---------------------------------------------------------------------------
# RegexExtractor
# ---------------------------------------------------------------------------

class RegexExtractor:
    """Extract structured identifiers and typed entities via regex and field heuristics.

    Stateless per record (DOC3 §4): no access to other records or the graph.
    Every mention carries record_id, dataset, and extraction_method='regex'
    as required by DOC3 §4.
    """

    def extract(
        self, record: RawRecord
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """Extract entities and relationships from one RawRecord.

        Dispatches to source-type-specific handlers, then also scans
        payload_text for additional identifiers (phone, vehicle, account).

        Args:
            record: one RawRecord; processed statelessly.

        Returns:
            (entities, relationships) — may be empty lists.
        """
        entities: List[EntityMention] = []
        relationships: List[RelationshipMention] = []

        source = record.source_type
        payload = record.payload or {}

        # Source-type-specific structured extraction
        if source == "CDR":
            e, r = self._extract_cdr(record, payload)
        elif source == "transaction":
            e, r = self._extract_transaction(record, payload)
        elif source == "vehicle_registry":
            e, r = self._extract_vehicle(record, payload)
        elif source in ("FIR", "police_report"):
            e, r = self._extract_fir_or_pr(record, payload)
        elif source == "surveillance":
            e, r = self._extract_surveillance(record, payload)
        elif source == "social_media":
            e, r = self._extract_social_media(record, payload)
        elif source == "rss":
            e, r = self._extract_rss(record, payload)
        else:
            e, r = [], []

        entities.extend(e)
        relationships.extend(r)

        # Always scan payload_text for additional phone/vehicle/account numbers
        # and names/locations not already captured by structured extraction.
        known_values = {m.raw_text for m in entities}
        known_entities = {
            (m.entity_type, m.raw_text.casefold()) for m in entities
        }
        text_parts = [record.payload_text or ""]
        text_parts.extend(
            str(payload[field])
            for field in _NARRATIVE_FIELDS.get(source, ())
            if isinstance(payload.get(field), str)
        )
        extra_entities = self._scan_text(
            record, "\n".join(text_parts), known_values, known_entities
        )
        entities.extend(extra_entities)

        existing_relationship_ids = {
            relationship.relationship_mention_id for relationship in relationships
        }
        for relationship in self._extract_contextual_relationships(
            record, payload, entities
        ):
            if relationship.relationship_mention_id not in existing_relationship_ids:
                relationships.append(relationship)
                existing_relationship_ids.add(relationship.relationship_mention_id)

        return entities, relationships

    # ------------------------------------------------------------------
    # Source-type handlers
    # ------------------------------------------------------------------

    def _extract_cdr(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """CDR → two Phone mentions + one CALLED relationship."""
        entities: List[EntityMention] = []
        relationships: List[RelationshipMention] = []

        caller_raw = str(payload.get("caller", "")).strip()
        callee_raw = str(payload.get("callee", "")).strip()

        if not caller_raw or not callee_raw:
            return entities, relationships

        m_caller = self._make_phone_mention(record, caller_raw, 0)
        m_callee = self._make_phone_mention(record, callee_raw, 1)
        entities.extend([m_caller, m_callee])

        attrs: Dict[str, Any] = {}
        if "duration_seconds" in payload:
            attrs["duration_seconds"] = payload["duration_seconds"]
        if "call_type" in payload:
            attrs["call_type"] = payload["call_type"]

        rel = RelationshipMention(
            relationship_mention_id=_make_rel_id(
                record.record_id, "CALLED", m_caller.mention_id, m_callee.mention_id
            ),
            record_id=record.record_id,
            dataset=record.dataset,
            relationship_type="CALLED",
            from_mention_id=m_caller.mention_id,
            to_mention_id=m_callee.mention_id,
            occurred_at=record.occurred_at,
            attributes=attrs,
            extraction_method="regex",
        )
        relationships.append(rel)
        return entities, relationships

    def _extract_transaction(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """Transaction record → BankAccount/Person mentions + TRANSFERRED relationship."""
        entities: List[EntityMention] = []
        relationships: List[RelationshipMention] = []

        from_acct = str(payload.get("from_account", "")).strip()
        to_acct = str(payload.get("to_account", "")).strip()
        from_holder = str(payload.get("from_account_holder", "")).strip()
        to_holder = str(payload.get("to_account_holder", "")).strip()
        amount = payload.get("amount")
        currency = payload.get("currency", "INR")
        txn_type = payload.get("transaction_type", "")

        # Transaction entity (the record itself is a Transaction)
        txn_mention = EntityMention(
            mention_id=_make_mention_id(record.record_id, "Transaction", record.record_id),
            record_id=record.record_id,
            dataset=record.dataset,
            entity_type="Transaction",
            raw_text=record.record_id,
            normalized_value=record.record_id,
            attributes={
                "amount": amount,
                "currency": currency,
                "transaction_type": txn_type,
                "from_account": from_acct,
                "to_account": to_acct,
            },
            extraction_method="regex",
            confidence=1.0,
        )
        entities.append(txn_mention)

        # From-account bank account mention
        m_from: Optional[EntityMention] = None
        if from_acct and _BANK_ACCOUNT_RE.match(from_acct):
            m_from = EntityMention(
                mention_id=_make_mention_id(record.record_id, "BankAccount", from_acct, 0),
                record_id=record.record_id,
                dataset=record.dataset,
                entity_type="BankAccount",
                raw_text=from_acct,
                normalized_value=from_acct,
                attributes={"holder_name": from_holder},
                extraction_method="regex",
                confidence=0.95,
            )
            entities.append(m_from)

        # To-account bank account mention
        m_to: Optional[EntityMention] = None
        if to_acct and _BANK_ACCOUNT_RE.match(to_acct):
            m_to = EntityMention(
                mention_id=_make_mention_id(record.record_id, "BankAccount", to_acct, 1),
                record_id=record.record_id,
                dataset=record.dataset,
                entity_type="BankAccount",
                raw_text=to_acct,
                normalized_value=to_acct,
                attributes={"holder_name": to_holder},
                extraction_method="regex",
                confidence=0.95,
            )
            entities.append(m_to)

        for idx, (holder, role, account_mention) in enumerate((
            (from_holder, "from", m_from),
            (to_holder, "to", m_to),
        )):
            if holder:
                holder_type: EntityType = (
                    "Organization" if _is_organization_name(holder) else "Person"
                )
                holder_mention = _make_named_mention(
                    record,
                    holder_type,
                    holder,
                    idx,
                    0.8,
                    {"account_holder_role": role},
                )
                entities.append(holder_mention)
                if account_mention is not None and holder_type == "Person":
                    relationships.append(_make_relationship_mention(
                        record,
                        "OWNS",
                        holder_mention,
                        account_mention,
                        {"account_holder_role": role},
                    ))
                elif account_mention is not None and holder_type == "Organization":
                    relationships.append(_make_relationship_mention(
                        record,
                        "PART_OF",
                        account_mention,
                        holder_mention,
                        {"account_holder_role": role},
                    ))

        # TRANSFERRED relationship between accounts
        if m_from and m_to:
            rel = RelationshipMention(
                relationship_mention_id=_make_rel_id(
                    record.record_id, "TRANSFERRED", m_from.mention_id, m_to.mention_id
                ),
                record_id=record.record_id,
                dataset=record.dataset,
                relationship_type="TRANSFERRED",
                from_mention_id=m_from.mention_id,
                to_mention_id=m_to.mention_id,
                occurred_at=record.occurred_at,
                attributes={"amount": amount, "currency": currency, "transaction_type": txn_type},
                extraction_method="regex",
            )
            relationships.append(rel)

        return entities, relationships

    def _extract_vehicle(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """Vehicle registry → Vehicle mention + optional OWNS relationship."""
        entities: List[EntityMention] = []
        relationships: List[RelationshipMention] = []

        plate = str(payload.get("registration_number", "")).strip()
        owner_name = str(payload.get("registered_owner", "")).strip()
        make = payload.get("make", "")
        model_ = payload.get("model", "")
        color = payload.get("color", "")

        if not plate:
            return entities, relationships

        # Normalize plate: remove spaces/hyphens
        normalized_plate = re.sub(r"[\s\-]", "", plate).upper()

        m_vehicle = EntityMention(
            mention_id=_make_mention_id(record.record_id, "Vehicle", plate),
            record_id=record.record_id,
            dataset=record.dataset,
            entity_type="Vehicle",
            raw_text=plate,
            normalized_value=normalized_plate,
            attributes={
                "make": make,
                "model": model_,
                "color": color,
                "registered_owner_raw": owner_name,
            },
            extraction_method="regex",
            confidence=0.98,
        )
        entities.append(m_vehicle)

        m_owner: Optional[EntityMention] = None
        if owner_name:
            owner_type: EntityType = (
                "Organization" if _is_organization_name(owner_name) else "Person"
            )
            m_owner = _make_named_mention(
                record, owner_type, owner_name, 0, 0.7,
                {"registered_owner": True},
            )
            entities.append(m_owner)

        if m_owner is not None and m_owner.entity_type == "Person":
            rel = RelationshipMention(
                relationship_mention_id=_make_rel_id(
                    record.record_id, "OWNS", m_owner.mention_id, m_vehicle.mention_id
                ),
                record_id=record.record_id,
                dataset=record.dataset,
                relationship_type="OWNS",
                from_mention_id=m_owner.mention_id,
                to_mention_id=m_vehicle.mention_id,
                occurred_at=record.occurred_at,
                attributes={},
                extraction_method="regex",
            )
            relationships.append(rel)

        return entities, relationships

    def _extract_fir_or_pr(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """FIR / police_report → Person + Organization mentions + WORKS_FOR."""
        relationships: List[RelationshipMention] = []

        persons: List[EntityMention] = []
        orgs: List[EntityMention] = []
        aliases: List[EntityMention] = []
        locations: List[EntityMention] = []
        seen_people: set = set()
        people_by_key: Dict[str, EntityMention] = {}
        organizations_by_key: Dict[str, EntityMention] = {}
        seen_locations: set = set()

        def add_person(
            value: Any, alias: bool = False
        ) -> Optional[EntityMention]:
            name = str(value).strip() if value is not None else ""
            key = name.casefold()
            if not name or key in seen_people:
                return people_by_key.get(key)
            seen_people.add(key)
            mention = _make_named_mention(
                record,
                "Person",
                name,
                len(persons) + len(aliases),
                0.8,
                {"alias": True} if alias else {},
            )
            (aliases if alias else persons).append(mention)
            people_by_key[key] = mention
            return mention

        def add_organization(value: Any) -> Optional[EntityMention]:
            name = str(value).strip() if value is not None else ""
            key = name.casefold()
            if not name:
                return None
            mention = organizations_by_key.get(key)
            if mention is None:
                mention = _make_named_mention(
                    record, "Organization", name, len(orgs), 0.85
                )
                organizations_by_key[key] = mention
                orgs.append(mention)
            return mention

        def add_location(value: Any) -> Optional[EntityMention]:
            name = str(value).strip() if value is not None else ""
            name = _LOCATION_DATE_RE.sub("", name).strip(" ,")
            key = name.casefold()
            if not name or key in seen_locations:
                return next(
                    (location for location in locations if location.raw_text.casefold() == key),
                    None,
                )
            seen_locations.add(key)
            location = _make_named_mention(
                record, "Location", name, len(locations), 0.8
            )
            locations.append(location)
            return location

        def add_work_relationship(
            person: Optional[EntityMention],
            organization: Optional[EntityMention],
        ) -> None:
            if person is not None and organization is not None:
                relationships.append(_make_relationship_mention(
                    record, "WORKS_FOR", person, organization
                ))

        def values(value: Any) -> List[Any]:
            return value if isinstance(value, list) else [value]

        for field in (
            "accused", "suspects", "known_associates", "persons_of_interest",
            "complainant_name",
        ):
            for item in values(payload.get(field)):
                if isinstance(item, dict):
                    name = item.get("name")
                    person = add_person(name)
                    for alias in values(item.get("alias")) + values(item.get("aliases")):
                        if alias:
                            add_person(alias, alias=True)
                    for associate in values(item.get("known_associates")):
                        if isinstance(associate, dict):
                            add_person(associate.get("name"))
                            for alias in values(associate.get("alias")):
                                if alias:
                                    add_person(alias, alias=True)
                        elif associate:
                            add_person(associate)
                    company = add_organization(item.get("company"))
                    role = str(item.get("role") or "")
                    if _EMPLOYMENT_ROLE_RE.search(role):
                        add_work_relationship(person, company)

                    address = str(item.get("address") or "")
                    if person is not None and _EMPLOYMENT_ROLE_RE.search(address):
                        for match in _ORG_TEXT_RE.finditer(address):
                            add_work_relationship(
                                person, add_organization(match.group(0))
                            )

                    for location_field in ("last_seen", "location"):
                        location = add_location(item.get(location_field))
                        if (
                            location_field == "last_seen"
                            and person is not None
                            and location is not None
                        ):
                            relationships.append(_make_relationship_mention(
                                record, "VISITED", person, location
                            ))
                elif item:
                    add_person(item)

        for field in (
            "organizations_involved", "companies_involved", "company_name",
            "organization", "company",
        ):
            for item in values(payload.get(field)):
                name = item.get("name") if isinstance(item, dict) else item
                add_organization(name)

        for field in ("locations_mentioned", "places_mentioned", "location"):
            for item in values(payload.get(field)):
                name = item.get("name") if isinstance(item, dict) else item
                add_location(name)

        entities = persons + aliases + orgs + locations

        narrative = self._record_text(record, payload)
        all_people = persons + aliases
        for index, person in enumerate(all_people):
            for other in all_people[index + 1:]:
                if _explicitly_met(narrative, person, other):
                    relationships.append(_make_relationship_mention(
                        record, "MET", person, other
                    ))

        return entities, relationships

    def _extract_surveillance(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """Surveillance → Person + Location mentions + MET/VISITED relationship."""
        entities: List[EntityMention] = []
        relationships: List[RelationshipMention] = []

        persons_raw = payload.get("persons_observed", [])
        location_raw = str(payload.get("location", "")).strip()

        persons: List[EntityMention] = []
        seen_people: set = set()
        for i, p in enumerate(persons_raw if isinstance(persons_raw, list) else []):
            name = (p.get("name", "") if isinstance(p, dict) else str(p)).strip()
            if not name and isinstance(p, dict):
                description = str(p.get("description", ""))
                identified = _IDENTIFIED_PERSON_RE.search(description)
                observed = _OBSERVED_PERSON_NAME_RE.search(description)
                match = identified or observed
                name = match.group(1).strip(" \t\r\n,;:-") if match else ""
            if name:
                if name.casefold() in seen_people:
                    continue
                seen_people.add(name.casefold())
                m = _make_named_mention(record, "Person", name, i, 0.75)
                persons.append(m)
        entities.extend(persons)

        m_loc: Optional[EntityMention] = None
        if location_raw:
            m_loc = _make_named_mention(
                record, "Location", location_raw, 0, 0.8
            )
            entities.append(m_loc)

        # Each person VISITED the location
        if m_loc:
            for person in persons:
                rel = RelationshipMention(
                    relationship_mention_id=_make_rel_id(
                        record.record_id, "VISITED", person.mention_id, m_loc.mention_id
                    ),
                    record_id=record.record_id,
                    dataset=record.dataset,
                    relationship_type="VISITED",
                    from_mention_id=person.mention_id,
                    to_mention_id=m_loc.mention_id,
                    occurred_at=record.occurred_at,
                    attributes={},
                    extraction_method="regex",
                )
                relationships.append(rel)

        # If ≥ 2 persons together, they MET
        if len(persons) >= 2:
            narrative = self._record_text(record, payload)
            for i in range(len(persons)):
                for j in range(i + 1, len(persons)):
                    if _explicitly_met(narrative, persons[i], persons[j]):
                        relationships.append(_make_relationship_mention(
                            record, "MET", persons[i], persons[j]
                        ))

        return entities, relationships

    def _extract_social_media(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """Social media → Person/Organization mention."""
        entities: List[EntityMention] = []

        display_name = str(payload.get("display_name", "")).strip()
        account_name = str(payload.get("account_name", "")).strip()
        company = str(payload.get("company", "")).strip()
        location_tag = str(payload.get("location_tag", "")).strip()
        platform = payload.get("platform", "")
        raw_name = display_name or account_name

        if raw_name:
            etype: EntityType = (
                "Organization" if _is_organization_name(raw_name) else "Person"
            )
            entities.append(_make_named_mention(
                record,
                etype,
                raw_name,
                0,
                0.7,
                {"platform": platform, "account_name": account_name},
            ))

        if company and not any(
            entity.entity_type == "Organization"
            and entity.raw_text.casefold() == company.casefold()
            for entity in entities
        ):
            entities.append(_make_named_mention(
                record, "Organization", company, len(entities), 0.85
            ))

        if location_tag:
            entities.append(_make_named_mention(
                record, "Location", location_tag, len(entities), 0.8
            ))

        return entities, []

    def _extract_contextual_relationships(
        self,
        record: RawRecord,
        payload: Dict[str, Any],
        entities: List[EntityMention],
    ) -> List[RelationshipMention]:
        """Extract only source-explicit relationships from local record mentions."""
        text = self._record_text(record, payload)
        people = [entity for entity in entities if entity.entity_type == "Person"]
        organizations = [
            entity for entity in entities if entity.entity_type == "Organization"
        ]
        locations = [entity for entity in entities if entity.entity_type == "Location"]
        relationships: List[RelationshipMention] = []

        if record.source_type in ("FIR", "police_report"):
            accounts = [
                entity for entity in entities if entity.entity_type == "BankAccount"
            ]
            vehicles = [
                entity for entity in entities if entity.entity_type == "Vehicle"
            ]

            for person in people:
                for account in accounts:
                    person_pattern = re.escape(person.raw_text)
                    account_pattern = re.escape(account.raw_text)
                    belief_pattern = (
                        account_pattern
                        + r"[^;\n]{0,60}\bbelieved\s+to\s+belong\s+to\s+"
                        + person_pattern
                    )
                    opening_pattern = (
                        person_pattern
                        + r"[^;\n]{0,60}\bto\s+open\b[^;\n]{0,40}\baccount\b"
                        + r"[^;\n]{0,40}"
                        + account_pattern
                    )
                    if re.search(belief_pattern, text, re.IGNORECASE):
                        relationships.append(_make_relationship_mention(
                            record,
                            "OWNS",
                            person,
                            account,
                            {"qualification": "reported_belief"},
                        ))
                    elif re.search(opening_pattern, text, re.IGNORECASE):
                        relationships.append(_make_relationship_mention(
                            record,
                            "OWNS",
                            person,
                            account,
                            {"qualification": "reported_account_opening"},
                        ))

                for vehicle in vehicles:
                    person_pattern = re.escape(person.raw_text)
                    vehicle_pattern = re.escape(vehicle.raw_text)
                    driver_pattern = (
                        person_pattern
                        + r"[^;\n]{0,100}\b(?:driving|drove|using|used)\b"
                        + r"[^;\n]{0,60}"
                        + vehicle_pattern
                    )
                    vehicle_user_pattern = (
                        vehicle_pattern
                        + r"[^;\n]{0,60}\b(?:driven|used)\s+by\s+"
                        + person_pattern
                    )
                    if re.search(driver_pattern, text, re.IGNORECASE) or re.search(
                        vehicle_user_pattern, text, re.IGNORECASE
                    ):
                        relationships.append(_make_relationship_mention(
                            record, "USED", person, vehicle
                        ))

            for organization in organizations:
                org_pattern = re.escape(organization.raw_text)
                for account in accounts:
                    account_pattern = re.escape(account.raw_text)
                    org_account_pattern = (
                        org_pattern
                        + r"(?:'s)?\s+(?:corporate\s+|business\s+|bank\s+)*bank\s+account\s+"
                        + account_pattern
                    )
                    generic_org_account_pattern = (
                        org_pattern
                        + r"(?:'s)?\s+(?:corporate|business)\s+account\s+"
                        + account_pattern
                    )
                    account_org_pattern = (
                        account_pattern
                        + r"[^.;\n]{0,40}\b(?:held|owned)\s+by\s+"
                        + org_pattern
                    )
                    if (
                        re.search(org_account_pattern, text, re.IGNORECASE)
                        or re.search(generic_org_account_pattern, text, re.IGNORECASE)
                        or re.search(account_org_pattern, text, re.IGNORECASE)
                    ):
                        relationships.append(_make_relationship_mention(
                            record,
                            "PART_OF",
                            account,
                            organization,
                        ))

            for index, person in enumerate(people):
                for other in people[index + 1:]:
                    if not _explicitly_met(text, person, other):
                        continue
                    for location in locations:
                        if _explicitly_met_at(text, person, other, location):
                            relationships.append(_make_relationship_mention(
                                record, "VISITED", person, location
                            ))
                            relationships.append(_make_relationship_mention(
                                record, "VISITED", other, location
                            ))

        elif record.source_type == "social_media":
            display_name = str(payload.get("display_name", "")).strip()
            display_entity = next(
                (
                    entity for entity in entities
                    if entity.raw_text.casefold() == display_name.casefold()
                ),
                None,
            )
            company_name = str(payload.get("company", "")).strip()
            company = next(
                (
                    entity for entity in organizations
                    if entity.raw_text.casefold() == company_name.casefold()
                ),
                None,
            )
            role = str(payload.get("role") or "")
            if (
                display_entity is not None
                and display_entity.entity_type == "Person"
                and company is not None
                and _EMPLOYMENT_ROLE_RE.search(role)
            ):
                relationships.append(_make_relationship_mention(
                    record, "WORKS_FOR", display_entity, company
                ))

            location_name = str(payload.get("location_tag", "")).strip()
            location = next(
                (
                    entity for entity in locations
                    if entity.raw_text.casefold() == location_name.casefold()
                ),
                None,
            )
            if (
                display_entity is not None
                and display_entity.entity_type == "Person"
                and location is not None
            ):
                relationships.append(_make_relationship_mention(
                    record, "VISITED", display_entity, location
                ))

            post_text = str(payload.get("post_text") or "")
            memorandum = re.search(
                r"\b(?:MoU|memorandum\s+of\s+understanding)\b"
                r".{0,80}?\bwith\b\s*",
                post_text,
                re.IGNORECASE | re.DOTALL,
            )
            focal_organization = company or (
                display_entity
                if display_entity is not None
                and display_entity.entity_type == "Organization"
                else None
            )
            if memorandum is not None and focal_organization is not None:
                counterpart_text = post_text[memorandum.end():]
                counterpart = next(
                    (
                        organization for organization in organizations
                        if organization.mention_id != focal_organization.mention_id
                        and re.match(
                            re.escape(organization.raw_text) + r"\b",
                            counterpart_text,
                            re.IGNORECASE,
                        )
                    ),
                    None,
                )
                if counterpart is not None:
                    relationships.append(_make_relationship_mention(
                        record,
                        "ASSOCIATED_WITH",
                        focal_organization,
                        counterpart,
                    ))

        return relationships

    @staticmethod
    def _record_text(record: RawRecord, payload: Dict[str, Any]) -> str:
        parts = [record.payload_text or ""]
        parts.extend(
            str(payload[field])
            for field in _NARRATIVE_FIELDS.get(record.source_type, ())
            if isinstance(payload.get(field), str)
        )
        return "\n".join(parts)

    def _extract_rss(
        self, record: RawRecord, payload: Dict[str, Any]
    ) -> Tuple[List[EntityMention], List[RelationshipMention]]:
        """RSS — structured fields are minimal; rely on text scan."""
        return [], []

    # ------------------------------------------------------------------
    # Cross-source text scan
    # ------------------------------------------------------------------

    def _scan_text(
        self,
        record: RawRecord,
        text: str,
        known_values: set,
        known_entities: set,
    ) -> List[EntityMention]:
        """Scan free text for identifiers, named organizations, and hotel locations."""
        extra: List[EntityMention] = []

        # Phones
        for m in _PHONE_RE.finditer(text):
            raw = m.group(0).strip()
            normalized = m.group(1)
            if (
                normalized not in known_values
                and raw not in known_values
                and ("Phone", normalized.casefold()) not in known_entities
            ):
                em = self._make_phone_mention(record, normalized, len(extra))
                known_values.add(normalized)
                known_entities.add(("Phone", em.raw_text.casefold()))
                extra.append(em)

        # Vehicle plates
        for m in _VEHICLE_RE.finditer(text):
            raw = m.group(0).strip()
            normalized = re.sub(r"[\s\-]", "", raw).upper()
            if (
                normalized not in known_values
                and raw not in known_values
                and ("Vehicle", raw.casefold()) not in known_entities
            ):
                em = EntityMention(
                    mention_id=_make_mention_id(record.record_id, "Vehicle", raw, len(extra)),
                    record_id=record.record_id,
                    dataset=record.dataset,
                    entity_type="Vehicle",
                    raw_text=raw,
                    normalized_value=normalized,
                    attributes={},
                    extraction_method="regex",
                    confidence=0.85,
                )
                known_values.add(normalized)
                known_entities.add(("Vehicle", em.raw_text.casefold()))
                extra.append(em)

        # Bank account numbers
        for m in _BANK_ACCOUNT_RE.finditer(text):
            raw = m.group(1).strip()
            if raw not in known_values and ("BankAccount", raw.casefold()) not in known_entities:
                em = EntityMention(
                    mention_id=_make_mention_id(record.record_id, "BankAccount", raw, len(extra)),
                    record_id=record.record_id,
                    dataset=record.dataset,
                    entity_type="BankAccount",
                    raw_text=raw,
                    normalized_value=raw,
                    attributes={},
                    extraction_method="regex",
                    confidence=0.9,
                )
                known_values.add(raw)
                known_entities.add(("BankAccount", em.raw_text.casefold()))
                extra.append(em)

        for m in _ORG_TEXT_RE.finditer(text):
            raw = m.group(0).strip(" \t\r\n,;:.!?")
            key = ("Organization", raw.casefold())
            if raw and key not in known_entities:
                extra.append(_make_named_mention(
                    record, "Organization", raw, len(extra), 0.8
                ))
                known_values.add(raw)
                known_entities.add(key)

        for m in _HOTEL_LOCATION_RE.finditer(text):
            raw = re.sub(r"\s+", " ", m.group(0)).strip(" \t\r\n,;:.!?")
            location_key = _location_key(raw)
            if raw and not any(
                entity_type == "Location"
                and _location_key(value) == location_key
                for entity_type, value in known_entities
            ):
                extra.append(_make_named_mention(
                    record, "Location", raw, len(extra), 0.8
                ))
                known_values.add(raw)
                known_entities.add(("Location", raw.casefold()))

        return extra

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_phone_mention(
        self, record: RawRecord, raw: str, idx: int
    ) -> EntityMention:
        normalized = re.sub(r"[\s\-\+]", "", raw)
        if normalized.startswith("91") and len(normalized) == 12:
            normalized = normalized[2:]
        return EntityMention(
            mention_id=_make_mention_id(record.record_id, "Phone", raw, idx),
            record_id=record.record_id,
            dataset=record.dataset,
            entity_type="Phone",
            raw_text=raw,
            normalized_value=normalized,
            attributes={},
            extraction_method="regex",
            confidence=0.95,
        )
