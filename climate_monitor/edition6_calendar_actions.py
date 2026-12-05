"""Recover the distinct actions in two compound rows of the IAA Edition 6 PDF."""

from __future__ import annotations

import re
from io import BytesIO

from pypdf import PdfReader


REPORT_SHA256 = "f2cb8e2385b4790a7bfe12d7c4d5e97f67c6fab3f160a7a6665be44587cdfd28"
DECISION_SHA256 = "0489e2df76da52413fd755ade43d17431e5f6c1c7162b44e20bd50579c8e3de6"
DECISION_URL = "https://docs.unfccc.int/documents/10000409/files/en/GGA_DT_SB653.pdf"
_ACTIONS = (
    ("pdf-event-occurrence-1169539f4aa29c105f0cf6e3", 15, 13, "expert_nomination_deadline",
        "GGA technical task force expert nominations", "nominations should be received by"),
    ("pdf-event-occurrence-487b09d466b8490adfa23e3f", 18, 5, "planned_report_availability",
        "UNFCCC secretariat synthesis report on voluntary Belém indicator testing submissions", "to be made available by"),
)


def recover_calendar_actions(calendar_items, official_pdf):
    from .pdf_intake import _coverage_id, _parse_calendar_date, _sha256

    if _sha256(official_pdf) != DECISION_SHA256:
        raise ValueError("Edition 6 calendar actions require the exact archived UNFCCC decision PDF")
    parents = {item["occurrence_id"]: item for item in calendar_items if item["source_document_sha256"] == REPORT_SHA256}
    official_page = 2
    text = PdfReader(BytesIO(official_pdf)).pages[official_page - 1].extract_text()
    result = []
    for parent_id, report_page, paragraph, action, title, cue in _ACTIONS:
        parent = parents.get(parent_id)
        if not parent or parent["page"] != report_page or DECISION_URL not in parent["source_urls"]:
            raise ValueError("Edition 6 calendar action requires its exact source-bound parent row")
        match = re.search(rf"(?m)^{paragraph}\.\s+[^;]+;", text)
        date_literal = re.search(rf"{cue}\s+(\d{{1,2}}\s+[A-Za-z]+\s+20\d{{2}})", match[0]) if match else None
        if not date_literal:
            raise ValueError(f"Edition 6 calendar action is missing from UNFCCC paragraph {paragraph}")
        raw_date = date_literal[1]
        fields = _parse_calendar_date(raw_date)
        if fields["date_precision"] != "day" or fields["end_date"]:
            raise ValueError("Edition 6 calendar action has no single-day deadline")
        digest = _coverage_id("", [REPORT_SHA256, parent_id, DECISION_URL, paragraph, action])[:24]
        excerpt = match[0]
        excerpt_sha = _sha256(excerpt)
        nomination = action == "expert_nomination_deadline"
        evidence = {"action": action, "parent_occurrence_id": parent_id, "parent_page": report_page,
            "parent_content_sha256": parent["content_sha256"], "source_document_sha256": REPORT_SHA256,
            "official": {"url": DECISION_URL, "document_sha256": DECISION_SHA256, "page": official_page,
                "page_sha256": _sha256(text), "paragraph": paragraph, "char_start": match.start(), "char_end": match.end(),
                "excerpt": excerpt, "excerpt_sha256": excerpt_sha, "date_literal": raw_date,
                "deadline_date": fields["start_date"]}}
        result.append({"event_id": f"event-{digest}", "occurrence_id": f"pdf-event-occurrence-{digest}",
            "name": title, "kind": "deadline" if nomination else action,
            "event_type": "deadline" if nomination else action, "deadline_type": "nomination" if nomination else None,
            "raw_date": raw_date, "date_precision": "day", "start_date": None, "end_date": None,
            "deadline_date": fields["start_date"], "deadline_evidence": date_literal[0],
            "summary": excerpt, "summary_basis": "verbatim_official_pdf_clause", "summary_sha256": excerpt_sha,
            "page": report_page, "page_sha256": parent["page_sha256"], "source_document_sha256": REPORT_SHA256,
            "content_sha256": excerpt_sha, "source_urls": [DECISION_URL], "calendar_action": evidence})
    return result


def validate_owner_action(action, fields, evidence, capture):
    """Constrain review to the official clause recovered for this observation."""
    _, _, _, kind, title, cue = next(spec for spec in _ACTIONS if spec[3] == action["action"])
    nomination = kind == "expert_nomination_deadline"
    official = action["official"]
    expected = {"name": title, "event_type": "deadline" if nomination else kind,
        "deadline_date": official["deadline_date"], "date_precision": "day"}
    if nomination:
        expected["deadline_type"] = "nomination"
    if set(fields) != expected.keys() | {"raw_date"} or any(fields[key] != value for key, value in expected.items()):
        raise ValueError("Edition 6 calendar action needs its own exact public type, title and deadline")
    compact = lambda value: re.sub(r"\s+([,;.])", r"\1", " ".join(value.split()))
    clause = compact(official["excerpt"])
    cutoff = cue + " " + compact(official["date_literal"])
    if (capture["final_url"] != official["url"] or clause not in compact(capture["text"])
            or any(compact(proof["excerpt"]) not in clause or clause not in compact(proof["record_context"])
                for proof in evidence.values())
            or cutoff not in compact(fields["raw_date"]) or cue not in compact(evidence["event_type"]["excerpt"])):
        raise ValueError("Edition 6 calendar action requires its exact official paragraph and conditions")
