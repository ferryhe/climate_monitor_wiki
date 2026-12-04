"""Common reader fields; PDF source claims remain distinct from collected facts."""
from __future__ import annotations

import re
from typing import Any

MEETING_FIELDS = (
    "name", "event_type", "organizer", "status", "raw_date", "date_precision",
    "start_date", "end_date", "raw_time_text", "event_timezone", "location",
    "online_url", "deadline_type", "deadline_date", "relevance_reason", "source_urls",
)
PDF_REPORT_CALENDAR_FIELDS = frozenset(MEETING_FIELDS) | {
    "kind", "relevance", "metadata_only", "verified_primary_display", "verified_primary_reference",
    "checked_source_url", "original_source_url", "page", "source_filename", "source_document_sha256",
    "occurrence_id", "event_id", "canonical_pdf_event_id", "verification_status", "access_status",
    "collection_status", "owner_agent_verification", "publisher", "deadline_derivation",
}
TIMEZONE_TEXT = re.compile(
    r"\b(?:[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+|"
    r"(?:UTC|GMT)(?:[+-]\d{1,2}(?::\d{2})?)?|ET|CET|CEST|EST|EDT|PST|PDT|BST|JST)\b"
)
TIME_TEXT = re.compile(
    r"\b\d{1,2}:\d{2}(?:\s*(?:AM|PM)\b)?(?:\s*[-–—]\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM)\b)?)?", re.I
)


def key_date_label(item: dict[str, Any]) -> str | None:
    if item.get("event_type") == "effective_date":
        return "Effective date"
    if item.get("event_type") == "planned_report_availability":
        return "Planned report availability"
    if item.get("event_type") == "deadline" and item.get("deadline_type") == "submission":
        return "Derived submission deadline" if item.get("deadline_derivation") else "Submission deadline"
    if item.get("event_type") == "deadline" and item.get("deadline_type") == "nomination":
        return "Expert nomination deadline"
    return None


def deadline_derivation_text(item: dict[str, Any]) -> str | None:
    if basis := item.get("deadline_derivation"):
        return f"{basis['weeks_before']} weeks before the verified session opening on {basis['anchor_date']}"
    return None


def pdf_meeting_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize aliases without inventing event kind, status, venue or timezone."""
    if item.get("owner_agent_verification"):
        result = dict(item, origin="pdf_import", collection_status=item.get("collection_status") or "collected")
        for field in MEETING_FIELDS:
            result.setdefault(field, [] if field == "source_urls" else None)
        return result
    result = dict(item)
    result.update(
        event_type=item.get("event_type"), organizer=item.get("organizer"),
        status=item.get("status"), event_timezone=item.get("event_timezone") or item.get("timezone"),
        relevance_reason=item.get("relevance_reason") or item.get("relevance"),
        origin="pdf_import", collection_status=item.get("collection_status") or "pending",
    )
    # DATE(S) is date evidence. Only printed clock text belongs to raw_time_text.
    text = item.get("raw_date") or ""
    clock = TIME_TEXT.search(text)
    if clock and not result.get("raw_time_text"):
        result["raw_time_text"] = clock[0]
    zone = TIMEZONE_TEXT.search(text)
    if zone and not result.get("event_timezone"):
        result["event_timezone"] = zone[0]
    suffixes = [match.start() for match in (clock, zone) if match]
    if suffixes and result.get("date_precision") == "unknown":
        from .pdf_intake import _parse_calendar_date
        result.update(_parse_calendar_date(text[:min(suffixes)].rstrip(" ,;(")))
    if item.get("kind") == "deadline":
        result["event_type"] = "deadline"
        if result.get("date_precision") == "day" and result.get("start_date") and result.get("end_date") in {None, result["start_date"]}:
            result["deadline_date"] = item.get("deadline_date") or result["start_date"]
            result["start_date"] = result["end_date"] = None
            result["date_evidence"] = None
            result["deadline_evidence"] = item.get("deadline_evidence") or text
        if not result.get("deadline_type"):
            wording = " ".join(str(item.get(key) or "") for key in ("name", "summary"))
            for label, pattern in (("registration", r"\bregistration\b"), ("consultation", r"\bconsultation\b"),
                ("expert_review", r"\bexpert review\b")):
                if re.search(pattern, wording, re.I):
                    result["deadline_type"] = label
                    break
    for field in MEETING_FIELDS:
        result.setdefault(field, [] if field == "source_urls" else None)
    return result


def collected_pdf_meeting(item: dict[str, Any]) -> dict[str, Any]:
    if item.get("manual_verification") and item.get("verification_status") == "verified":
        return dict(item, event_id=item.get("canonical_pdf_event_id") or item["event_id"],
            pdf_event_id=item["event_id"], pdf_observations=[dict(item)])
    candidate = item.get("collected_candidate")
    if not candidate or item.get("verification_status") != "verified":
        if item.get("canonical_pdf_event_id"):
            return dict(item, pdf_event_id=item["event_id"], pdf_observations=[dict(item)])
        return item
    source_url = next((
        check.get("source_url") for check in item.get("checks", [])
        if check.get("verification_status") == "verified" and check.get("website_candidate") == candidate
    ), None)
    return {**item, **candidate, "event_id": item.get("canonical_event_id") or item.get("canonical_pdf_event_id") or item["event_id"], "pdf_event_id": item["event_id"],
        "event_timezone": candidate.get("timezone"), "pdf_observations": [dict(item)],
        "collected_candidate_source_url": source_url,
        "relevance_reason": item.get("relevance_reason"), "website_relevance_reason": candidate.get("relevance_reason")}


def merge_meeting_observations(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge validated identities, retaining source-local pending observations."""
    pdf_targets = {item.get("canonical_pdf_event_id") for item in records
        if item.get("canonical_pdf_event_id") == (item.get("pdf_event_id") or item.get("event_id"))
        and item.get("verification_status") == "verified" and (item.get("collected_candidate") or item.get("manual_verification"))}
    merged = {}
    for raw in records:
        item = dict(raw)
        imported = bool(item.get("source_document_sha256"))
        target = item.get("canonical_pdf_event_id")
        if target and target not in pdf_targets:
            item.pop("canonical_pdf_event_id", None)
            item["event_id"] = item.get("canonical_event_id") or item.get("pdf_event_id") or item.get("event_id")
        identity = (item.get("canonical_event_id") or item.get("canonical_pdf_event_id") or item.get("occurrence_id")) if imported else item.get("event_id")
        identity = identity or str(len(merged))
        if identity not in merged:
            merged[identity] = item
            continue
        existing = merged[identity]
        # A reviewed PDF target supplies the global display; both observations stay local.
        target = item.get("canonical_pdf_event_id")
        if (target and (item.get("pdf_event_id") or item.get("event_id")) == target
                and item.get("verification_status") == "verified" and (item.get("collected_candidate") or item.get("manual_verification"))
                and ((existing.get("pdf_event_id") or existing.get("event_id")) != target
                    or existing.get("verification_status") != "verified" or not (existing.get("collected_candidate") or existing.get("manual_verification")))):
            existing, item = item, existing
            merged[identity] = existing
        if target and target in pdf_targets:
            existing["pdf_observations"] = existing.get("pdf_observations", []) + item.get("pdf_observations", [])
            continue
        if existing.get("owner_agent_verification") or item.get("owner_agent_verification"):
            if item.get("owner_agent_verification") and not existing.get("owner_agent_verification"):
                existing, item = item, existing
                merged[identity] = existing
            # A separately supported observation may retain its own facts, but it
            # cannot fill fields excluded from the designated owner-reviewed scope.
            existing["pdf_observations"] = existing.get("pdf_observations", []) + item.get("pdf_observations", [])
            continue
        if existing.get("manual_verification") or item.get("manual_verification"):
            if item.get("manual_verification") and not existing.get("manual_verification"):
                existing, item = item, existing
                merged[identity] = existing
            observations = item.get("pdf_observations", [])
            if not item.get("manual_verification"):
                observations = [{key: value for key, value in observation.items() if key in {
                    "occurrence_id", "event_id", "source_document_sha256", "source_filename", "page", "source_urls",
                    "verified_primary_reference", "verified_primary_display"}} | {"metadata_only": True}
                    for observation in observations]
            existing["pdf_observations"] = existing.get("pdf_observations", []) + observations
            continue
        for field in MEETING_FIELDS:
            if field not in {"source_urls", "relevance_reason"} and not existing.get(field):
                existing[field] = item.get(field)
                if item.get(field) and item.get("record_reference") != existing.get("record_reference"):
                    existing.pop("record_reference", None)
        existing["source_urls"] = list(dict.fromkeys(existing.get("source_urls", []) + item.get("source_urls", [])))
        observations = existing.get("pdf_observations", []) + item.get("pdf_observations", [])
        if observations:
            existing["pdf_observations"] = observations
            existing["source_kind"] = "pdf"
            if not existing.get("raw_date"):
                existing["raw_date"] = observations[0].get("raw_date")
                if existing["raw_date"] and observations[0].get("record_reference") != existing.get("record_reference"):
                    existing.pop("record_reference", None)
            existing.setdefault("relevance", observations[0].get("relevance_reason"))
    return list(merged.values())
