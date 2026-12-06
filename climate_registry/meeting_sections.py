"""Bind generated Dates sections to exact approved Registry records."""
from collections import Counter
import re
from urllib.parse import urlsplit


DATES_WIKI_PAGE = "registry-meetings.md"
_MARKER = "<!-- registry-meeting-v1 "
_REFERENCE = re.compile(r"<!-- registry-meeting-v1 (meeting|pdf_meeting) ([A-Za-z0-9_-]{1,128}) ([0-9a-f]{64}) -->")
_HEADING = re.compile(r"^## (.+)$", re.M)


def _visible_meeting_line(line):
    # Only the renderer can produce a section or its version marker.
    line = re.sub(r"^(\s*)#", r"\1\\#", line, count=1)
    return line.replace(_MARKER, "&lt;" + _MARKER[1:])


def meeting_wiki_section(title, blocks, reference):
    lines = [title.replace(_MARKER, "&lt;" + _MARKER[1:])]
    lines.extend(_visible_meeting_line(line) for line in "\n".join(blocks).splitlines())
    if reference:
        marker = _MARKER + "{entity_kind} {entity_id} {candidate_sha256} -->".format(**reference)
        if _REFERENCE.fullmatch(marker):
            lines.append(marker)
    return lines


def meeting_wiki_sections(markdown):
    """Return heading, exact visible text and an unambiguous approved binding."""
    headings = list(_HEADING.finditer(markdown))
    sections = []
    references = Counter()
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        section = markdown[heading.start():end].rstrip()
        body, _, marker = section.rpartition("\n")
        match = _REFERENCE.fullmatch(marker)
        reference = None
        if match and _MARKER not in body:
            kind, identity, sha = match.groups()
            reference = (kind, identity, sha)
            references[reference[:2]] += 1
            section = body
        sections.append((heading[1].strip(), section, reference))
    return [(title, body, dict(zip(("entity_kind", "entity_id", "published_candidate_sha256"), reference))
        if reference and references[reference[:2]] == 1 else {})
        for title, body, reference in sections]


def without_meeting_markers(markdown):
    return "\n".join(line for line in markdown.split("\n") if not _REFERENCE.fullmatch(line))


def _visible_fields(fields):
    return tuple(f"{label}: {' '.join(value.split())}" for label, value in fields
        if isinstance(value, str) and value.strip() and value.casefold().strip() != "unknown")


def approved_meeting_schedule_fields(record):
    fields = _visible_fields((
        ("Time", record.get("raw_time_text")),
        ("Timezone", record.get("event_timezone") or record.get("timezone")),
    ))
    if isinstance(url := record.get("online_url"), str) and not re.search(r"[\s<>]", url):
        try:
            parsed = urlsplit(url)
        except ValueError:
            return fields
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            destination = url.replace("(", "%28").replace(")", "%29")
            fields += (f"Online URL: [Open participation link]({destination})",)
    return fields


def _approved_field_record(record):
    owner = record.get("owner_agent_verification")
    return owner["public_fields"] if owner else record


def has_approved_meeting_details(record):
    """An event can carry additional approved facts beyond its dates and source wording."""
    record = _approved_field_record(record)
    return any(isinstance(value, str) and value.strip().casefold() not in {"", "unknown"}
        for key in ("organizer", "location", "raw_time_text", "event_timezone", "timezone", "online_url",
            "event_type", "status", "relevance_reason", "website_relevance_reason")
        if (value := record.get(key)) is not None)


def approved_meeting_answer_fields(record):
    """Render public meeting fields without assigning another source's dates or role."""
    from climate_monitor.meeting_fields import deadline_derivation_text, key_date_label

    owner = record.get("owner_agent_verification")
    record = _approved_field_record(record)
    label = key_date_label(record)
    start_label = label if label in {"Effective date", "Planned report availability"} else "Date(s)"
    deadline_type = record.get("deadline_type")
    deadline_label = label if label and label != "Effective date" else (
        "Registration deadline" if deadline_type == "registration" else "Deadline")
    raw = record.get("raw_date")
    wording = tuple(_visible_meeting_line(line) for line in f"Source wording: {raw}".splitlines()
        ) if isinstance(raw, str) and raw.strip() and raw.strip().casefold() != "unknown" else ()
    start, end = record.get("start_date"), record.get("end_date")
    if len(wording) > 1 and start_label == "Date(s)" and record.get("date_precision") == "day" and start and end:
        start, end = f"{start} to {end}", None
    fields = (
        (start_label, start), ("End date", end),
        (deadline_label, record.get("deadline_date")), ("Deadline type", deadline_type),
        ("Date precision", record.get("date_precision")), ("Location", record.get("location")),
        ("Host", record.get("organizer")), ("Event type", record.get("event_type")),
        ("Recorded status", record.get("status")),
    )
    relevance = (
        ("Relevance", record.get("relevance_reason")),
        ("Verified-source relevance", record.get("website_relevance_reason")),
    )
    result = _visible_fields(fields) + wording + _visible_fields(relevance) + approved_meeting_schedule_fields(record)
    if derivation := deadline_derivation_text(record):
        result += (f"Derivation: {derivation}. [Official session schedule]({record['deadline_derivation']['anchor_url']})",)
    if session := (owner or {}).get("actual_session"):
        result += (
            f"Actual dates (Beijing time, day precision): {record['start_date']} to {record['end_date']}",
            f"Original planned dates: {session['planned_start_date']} to {session['planned_end_date']}"
            f" ([official schedule]({session['planned_source_url']}))",
        )
    return result
