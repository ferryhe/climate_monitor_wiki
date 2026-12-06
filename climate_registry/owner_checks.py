"""Owner-authorized source captures and a separate exact-candidate agent review.

These are owner-agent records, never native T1 executions. Original observations
stay immutable; only the independently approved, excerpt-supported scope is public.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from climate_delivery.io import transaction_lock
from climate_monitor.meeting_fields import MEETING_FIELDS
from .acquisition_review import digest, timestamp
from .errors import RegistryBuildError, RegistryInputError, RegistryLockError
from .information_checks import KINDS, _json, _sha
from .owner_meeting_followup import IPCC_RESUMPTION, verify_ipcc_resumption
from .owner_overview import is_overview, validate_overview, validate_overview_pairs, verify_archives
from .persistent import _backup_connection, _backup_name, _exclusive_database_lock, _file_sha256, _sqlite_sidecars
from .publication import _identity_aliases, canonical_entity, require_publication_migration, resolve_database, snapshot_entity, stage_snapshot

CHECK_VERSION = "owner-agent-information-check.v1"
EDITORIAL_CHECK_VERSION = "owner-agent-information-check.v2"
PLAN_VERSION = "owner-agent-information-plan.v1"
REVIEW_VERSION = "owner-agent-information-review.v1"
EDITORIAL_REVIEW_VERSION = "owner-agent-information-review.v2"
EDITORIAL_BASIS = "source_capture_editorial_classification"
SCHEDULE_REVIEW_BASIS = "same_event_published_schedule"
CONSULTATION_YEAR_END_BASIS = "same_consultation_year_end"


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _actor(value):
    if not isinstance(value, dict) or not all(_nonempty(value.get(k)) for k in ("id", "task_id")):
        raise ValueError("actual actor id and task_id are required")


def _url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("source capture requires an HTTP(S) URL")


def _plan(connection, database, kind, identity):
    identity_aliases = _identity_aliases(connection)
    kind, identity = canonical_entity(connection, kind, identity, identity_aliases=identity_aliases)
    snapshot = snapshot_entity(connection, kind, identity, identity_aliases=identity_aliases)
    if not snapshot["information_targets"]:
        raise ValueError("entity has no current source observations")
    row = connection.execute("SELECT latest_candidate_sha256,published_candidate_sha256,is_visible FROM registry_publication WHERE entity_kind=? AND entity_id=?", (kind, identity)).fetchone()
    if row is None:
        raise ValueError("entity must be staged before owner verification")
    return {"schema_version": PLAN_VERSION, "registry_database": str(database), "entity_kind": kind, "entity_id": identity,
        "expected_state": dict(zip(("latest_candidate_sha256", "published_candidate_sha256", "is_visible"), row)),
        "source_snapshot_sha256": digest(snapshot), "targets": snapshot["information_targets"]}


def plan_owner_check(database, kind, identity, *, identity_correction=False, identity_participants=(), with_editorial_metadata=False, publication_date_only=False, date_fields=None, activity_dates_only=False, human_date_override=False):
    """Read-only live binding; observations are templates, never a factual PASS."""
    if identity_correction:
        if any((with_editorial_metadata, publication_date_only, date_fields, activity_dates_only, human_date_override)):
            raise ValueError("identity and human/source-date authority require separate exact scopes")
        from .identity import plan_identity_check
        return plan_identity_check(database, kind, identity, participants=identity_participants)
    if identity_participants:
        raise ValueError("identity participants require the explicit identity correction scope")
    database = resolve_database(database)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        require_publication_migration(connection)
        connection.execute("BEGIN")
        plan = _plan(connection, database, kind, identity)
        if human_date_override and (not (date_fields or activity_dates_only) or publication_date_only or with_editorial_metadata):
            raise ValueError("human date override requires explicitly selected article date fields")
        if sum(bool(value) for value in (publication_date_only, date_fields, activity_dates_only)) > 1:
            raise ValueError("article date scopes cannot be combined")
        if activity_dates_only:
            if with_editorial_metadata:
                raise ValueError("activity date scope cannot include editorial metadata")
            from .owner_dates import date_plan
            result = date_plan(connection, plan, activity_dates_only=True)
            if human_date_override:
                result["manual_authorization"] = {"instruction": "", "authorized_by": "", "scope": "record"}
            return result
        if publication_date_only:
            if with_editorial_metadata:
                raise ValueError("publication date scope cannot include editorial metadata")
            from .owner_dates import date_plan
            return date_plan(connection, plan)
        if date_fields:
            if with_editorial_metadata:
                raise ValueError("selected date fields cannot include editorial metadata")
            from .owner_dates import REVIEWED_COLLECTION, date_plan
            if human_date_override and REVIEWED_COLLECTION in date_fields:
                raise ValueError("reviewed collection requires independent source review")
            result = date_plan(connection, plan, fields=date_fields)
            if human_date_override:
                result["manual_authorization"] = {"instruction": "", "authorized_by": "", "scope": "record"}
            return result
    if with_editorial_metadata:
        if kind not in {"article", "pdf_article"}:
            raise ValueError("editorial metadata is available only for article sources")
        from climate_monitor.taxonomy import load_article_taxonomy
        selected = load_article_taxonomy()
        return {"schema_version": EDITORIAL_CHECK_VERSION, "taxonomy": {
            "schema_version": selected.schema_version, "taxonomy_id": selected.taxonomy_id,
            "sha256": selected.sha256, "definition_yaml": selected.definition_yaml},
            "plan": plan, "actor": {"id": "", "task_id": ""},
            "authorization_reference": "", "audit_reference": "", "checked_at": "", "observations": []}
    return {"schema_version": CHECK_VERSION, "plan": plan, "actor": {"id": "", "task_id": ""},
        "authorization_reference": "", "audit_reference": "", "checked_at": "", "observations": []}


def _editorial_metadata_sha256(value, taxonomy):
    return digest({"taxonomy": taxonomy, "editorial_metadata": value})


def _validate_editorial_metadata(value, *, taxonomy_identity, public_fields, capture):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"basis", "capture_sha256", "public_fields_sha256", "categories", "keywords", "evidence"}:
        raise ValueError("editorial metadata must have the exact v2 scope")
    from climate_monitor.taxonomy import frozen_article_taxonomy, validate_semantic_bundle
    taxonomy = frozen_article_taxonomy(taxonomy_identity)
    if (value["basis"] != EDITORIAL_BASIS or value["capture_sha256"] != capture["sha256"]
            or value["public_fields_sha256"] != digest(public_fields)):
        raise ValueError("editorial metadata source binding differs")
    evidence = value["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != {"categories", "keywords"}:
        raise ValueError("editorial metadata evidence must cover categories and keywords")
    text = capture["text"]
    for key, values in (("categories", value["categories"]), ("keywords", value["keywords"])):
        proofs = evidence[key]
        if not isinstance(values, list) or not isinstance(proofs, list) or len(values) != len(proofs):
            raise ValueError("each editorial value needs one source-bound evidence item")
        for expected, proof in zip(values, proofs):
            if (not isinstance(proof, dict) or set(proof) != {"value", "excerpt", "record_context", "reason"}
                    or proof["value"] != expected or not _nonempty(proof.get("excerpt"))
                    or proof["excerpt"] not in text or not _nonempty(proof.get("record_context"))
                    or proof["record_context"] not in text or not _nonempty(proof.get("reason"))):
                raise ValueError("editorial evidence must be literal and bound to the same capture")
    validate_semantic_bundle({"schema_version": "article-semantic-bundle.v1", "taxonomy_id": taxonomy.taxonomy_id,
        "taxonomy_sha256": taxonomy.sha256, "summary": public_fields.get("summary", ""),
        "categories": value["categories"], "keywords": value["keywords"]}, taxonomy=taxonomy)
    return value


def _dates(text, *, strict=False):
    from climate_monitor.pdf_intake import _parse_calendar_date
    value = re.sub(r"\s+to\s+", "-", text.strip(), flags=re.I)
    if strict:
        for match in re.finditer(r"\b(\d{1,2})(st|nd|rd|th)\b", value, flags=re.I):
            number = int(match[1])
            expected = "th" if 11 <= number % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
            if match[2].lower() != expected:
                raise ValueError("invalid owner date ordinal")
        value = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", value, flags=re.I)
    dotted = re.fullmatch(r"(\d{2})\.(\d{2})\.(20\d{2})\s*[-–—]\s*(\d{2})\.(\d{2})\.(20\d{2})", value)
    if dotted:
        from datetime import date
        day1, month1, year1, day2, month2, year2 = map(int, dotted.groups())
        if max(day1, day2) <= 12:
            raise ValueError("ambiguous dotted owner date interval")
        try:
            start, end = date(year1, month1, day1), date(year2, month2, day2)
        except ValueError as exc:
            raise ValueError("invalid owner date interval") from exc
        if start > end:
            raise ValueError("invalid or reversed owner date interval")
        return {"start_date": start.isoformat(), "end_date": end.isoformat(), "date_precision": "day"}
    weekday_range = re.fullmatch(
        r"(\d{1,2})\s+([A-Za-z]+),?\s*[-–—]\s*(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})",
        value, re.I,
    )
    ordinal_range = re.fullmatch(
        r"([A-Za-z]+)\s+(\d{1,2})(st|nd|rd|th)\s*[-–—]\s*(\d{1,2})(st|nd|rd|th)\s+(20\d{2})",
        value, re.I,
    )
    if weekday_range or ordinal_range:
        from datetime import date
        if weekday_range:
            day1, month1, weekday, day2, month2, year = weekday_range.groups()
            start = _parse_calendar_date(f"{day1} {month1} {year}")["start_date"]
            end = _parse_calendar_date(f"{day2} {month2} {year}")["start_date"]
            if (not start or not end or start[:7] != end[:7]
                    or ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[date.fromisoformat(end).weekday()] != weekday.lower()):
                raise ValueError("invalid owner date interval or weekday")
        else:
            month, day1, suffix1, day2, suffix2, year = ordinal_range.groups()
            for day, suffix in ((day1, suffix1), (day2, suffix2)):
                number = int(day)
                expected = "th" if 11 <= number % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
                if suffix.lower() != expected:
                    raise ValueError("invalid owner date ordinal")
            start = _parse_calendar_date(f"{day1} {month} {year}")["start_date"]
            end = _parse_calendar_date(f"{day2} {month} {year}")["start_date"]
            if not start or not end:
                raise ValueError("invalid owner date interval")
        if start > end:
            raise ValueError("invalid or reversed owner date interval")
        return {"start_date": start, "end_date": end, "date_precision": "day"}
    iso_month = re.fullmatch(r"(\d{4})-(\d{2})", value)
    if iso_month:
        from datetime import date
        year, month = map(int, iso_month.groups())
        date(year, month, 1)
        return {"start_date": value, "end_date": None, "date_precision": "month"}
    if re.fullmatch(r"\d{1,2}-[A-Za-z]+-\d{4}", value):
        value = value.replace("-", " ")
    full_day_range = re.fullmatch(
        r"(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})\s*[-–—]\s*(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})",
        value,
    )
    if full_day_range:
        start = _parse_calendar_date(" ".join(full_day_range.groups()[:3]))
        end = _parse_calendar_date(" ".join(full_day_range.groups()[3:]))
        if (start["date_precision"] != "day" or end["date_precision"] != "day"
                or start["start_date"] > end["start_date"]):
            raise ValueError("invalid or reversed owner date interval")
        return {"start_date": start["start_date"], "end_date": end["start_date"], "date_precision": "day"}
    interval = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2})\s*[-–—]\s*([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", value)
    if interval:
        first_month, first_day, last_month, last_day, year = interval.groups()
        dates = _parse_calendar_date(f"{first_day} {first_month}-{last_day} {last_month} {year}")
        if not dates["end_date"] or dates["start_date"] > dates["end_date"]:
            raise ValueError("invalid or reversed owner date interval")
        return dates
    match = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?,?\s+(\d{4})", value)
    if match:
        month, start, end, year = match.groups()
        value = start + ("-" + end if end else "") + " " + month + " " + year
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        from datetime import date
        date.fromisoformat(value)
        return {"start_date": value, "end_date": None, "date_precision": "day"}
    parsed = _parse_calendar_date(value)
    if (strict and ((parsed["end_date"] and parsed["start_date"] > parsed["end_date"])
            or (parsed["date_precision"] == "day" and not parsed["end_date"]
                and re.search(r"\d\s*[-–—]\s*\d", value)))):
        raise ValueError("invalid or reversed owner date interval")
    return parsed


_PDF_CUTOFF = r"\b(?:by|until|no later than|on or before)\b"
_PDF_SUBMISSION_PORTAL = r"(?:via|through|using) (?:the )?submission portal\d*(?: on a rolling basis)?"
_PDF_POST_PORTAL_OBJECT = r"\b(?:information|(?:further )?submissions|views) on\b"
_PDF_SUBMISSION_ACTION = (
    r"\b(?:submission deadline\s*:\s*|submissions?\s+(?:are due|must be received)\s+" + _PDF_CUTOFF
    + r"|submit\b(?P<object>(?:(?!\bsubmit\b)[^.!?;])*?)\s+" + _PDF_CUTOFF + r")"
)
_PDF_EFFECTIVE_ACTION = (
    r"\b(?:(?:is|are|becomes?|will be|shall be|officially)\s+effective"
    r"|(?:takes?|will take)\s+effect|(?:enters?|will enter)\s+into force)"
    r"(?:\s+(?:on|from|as of)|\s+for annual reporting periods beginning on or after)?"
)
_PDF_PREREQUISITE = (
    r"\b(?:if|unless|provided that|subject to|pending|awaiting|depends on|"
    r"(?:conditional|contingent) (?:on|upon))\b"
)
_PDF_DATE_CONTINUATION = (
    r"\s*[,.;]?\s*(?:"
    r"(?:this|that|the foregoing)\s+(?:effective\s+date|date|deadline|appointment|designation)\b|"
    r"the\s+(?:effective date|deadline|appointment)\s+(?:is|applies|depends|remains)\b|"
    r"only\b|except\b|excluding\b|with\b|for entities\b|for annual\b|" + _PDF_PREREQUISITE + r")"
)
_PDF_DATE_SUBJECT = r"(?:effective date|date|(?:submission )?deadline)"
_PDF_DATE_CHANGE = r"(?:moved|postponed|rescheduled|changed|extended|revised|deferred)"
_PDF_DAY_LITERAL = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[\s-]+[A-Za-z]+[\s-]+\d{4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4})"
_PDF_DATE_NEGATION = r"\b(?:not|never|neither|cannot|no(?!\s+later\s+than\b))\b|n['’]t\b"
_PDF_DATE_UNCERTAIN = r"\b(?:draft|proposed|expected|tentative|may|might|could|would)\b"
_PDF_DATE_CORRECTION = re.compile(
    rf"(?:the (?P<subject>{_PDF_DATE_SUBJECT})(?: for (?P<matter>.+?))? "
    rf"(?:(?:was|has been|is) {_PDF_DATE_CHANGE} (?P<link>to|until|from)|is now)|"
    rf"(?:(?:the [\w ’'-]+?) )?(?:has (?:since )?)?{_PDF_DATE_CHANGE} the "
    rf"(?P<active_subject>{_PDF_DATE_SUBJECT})(?: for (?P<active_matter>.+?))? (?P<active_link>to|until|from))\b",
    re.I,
)
_PDF_SOURCE_SENTENCE = re.compile(r"\S.*?(?:[.!?;](?=\s|$)|$)", re.S)
_PDF_SOURCE_SECTION_BREAK = re.compile(r"\n[ \t\r]*\n|\n[ \t]*(?=\d+[.)]\s|#{1,6}[ \t])")


def _pdf_attached_qualification(after):
    if re.match(_PDF_DATE_CONTINUATION, after, re.I):
        return True
    following = after.lstrip(" \t\r\n.!?;")
    next_sentence = " ".join(re.split(r"[.!?;]|\n[ \t\r]*\n", following, maxsplit=1)[0].split())
    return bool(
        re.search(r"\b(?:only|eligible)\b.*\b(?:this|that) date\b", next_sentence, re.I)
        or re.match(r"(?:all )?other entities\b", next_sentence, re.I)
        or (re.match(r"(?:the )?hosting arrangement\b", next_sentence, re.I)
            and re.search(_PDF_PREREQUISITE, next_sentence, re.I))
    )


def _pdf_source_statements(excerpt, capture, *, allow_attached=False):
    """Locate complete literal statements and keep adjacent source context."""
    for passage in re.finditer(re.escape(excerpt), capture):
        before = capture[:passage.start()]
        after = capture[passage.end():]
        boundary = before.rstrip(" \t")
        if boundary and boundary[-1] not in ".!?;\n":
            continue
        if not allow_attached and _pdf_attached_qualification(after):
            continue
        # A PDF decision may end a numbered paragraph with a semicolon.
        next_paragraph = excerpt[-1] == ";" and re.match(r"\s*\d+\.\s", after)
        if after.strip() and excerpt[-1] not in ".!?" and not next_paragraph and not re.match(r"\s*[.!?]", after):
            continue
        yield before, after


def _pdf_effective_subject(lead, before, name):
    if re.fullmatch(rf"(?:the\s+)?{name}", lead, re.I):
        return True
    # A definite reference can continue a nearby named amendment, but cannot
    # cross a new section or a sentence on a different matter.
    reference = r"(?:the|these) amendments\b"
    if not re.fullmatch(reference, lead, re.I):
        return False
    paragraph = re.split(r"\n[ \t\r]*\n", before)[-1].strip()
    for sentence in reversed(re.split(r"[.!?]\s+|\n", paragraph)):
        sentence = sentence.strip().rstrip(".!?")
        if re.fullmatch(name, sentence, re.I) or re.search(
                rf"\b(?:issued|published|adopted|approved)\s+(?:the\s+)?{name}\b", sentence, re.I):
            return True
        if not re.match(reference, sentence, re.I):
            break
    return False


def _pdf_submission_section(before, name):
    section = re.split(r"\n[ \t\r]*\n", before)[-1].strip()
    for line in reversed(section.splitlines()):
        line = line.strip()
        if re.fullmatch(name + r":?", line, re.I):
            return True
        if not line.endswith(".") or not re.search(name, line, re.I) or re.search(r"\bsubmit\b", line, re.I):
            break
    return False


def _pdf_competing_submission(text, name, literal_date):
    cutoff_date = _PDF_CUTOFF + r"\s+(?:\d{1,2}\s+[A-Za-z]+|[A-Za-z]+\s+\d{1,2}|\d{4}-\d{2}-\d{2})"
    selected_date = re.escape(" ".join(literal_date.split()))
    named_action = (rf"\bsubmit\s+(?:(?:the\s+|their\s+)?{name}\s+{cutoff_date}"
        rf"|{_PDF_SUBMISSION_PORTAL}\s+{cutoff_date}[^,;]*?{_PDF_POST_PORTAL_OBJECT}[^,;]*?{name})")
    for clause in re.split(r"[;.!?]\s+|\n[ \t\r]*\n", text):
        clause = " ".join(clause.split())
        action = re.search(named_action, clause, re.I)
        if action and not re.search(_PDF_CUTOFF + rf"\s+{selected_date}\b", clause[action.start():], re.I):
            return True
    return False


def _pdf_key_date_original(raw_date, literal_date, before, after, *, effective, matter):
    name = r"(?<!\w)" + re.escape(matter) + r"(?!\w)"
    action = _PDF_EFFECTIVE_ACTION if effective else _PDF_SUBMISSION_ACTION
    negation = _PDF_DATE_NEGATION
    if effective:
        negation += "|" + _PDF_DATE_UNCERTAIN
    range_end = (r"\s*,?\s*(?:(?:through|until|to|and ends on|and expires on)\s+|[–—-]\s*)"
        r"(?:\d|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d)")
    date_pattern = rf"(?<!\w){re.escape(literal_date)}(?!\w)"
    invalid_lead = negation + "|" + _PDF_PREREQUISITE
    if re.search(r"(?:" + invalid_lead + r")[^.!?;]*$", before, re.I):
        return False
    for date in re.finditer(date_pattern, raw_date):
        lead = " ".join(raw_date[:date.start()].split())
        match = re.search(action + r"\s*$", lead, re.I)
        if match is None or re.search(invalid_lead, lead, re.I):
            continue
        tail = raw_date[date.end():] + after
        if re.match(range_end, tail, re.I):
            continue
        subject = lead[:match.start()].rstrip()
        if effective:
            if not _pdf_effective_subject(subject, before, name):
                continue
        elif (submission_object := match.group("object")) is not None:
            submission_object = re.sub(r"^\s*(?:the\s+|their\s+)?", "", submission_object, flags=re.I)
            # Some decisions put the portal and cutoff before the object.
            after_portal = re.fullmatch(_PDF_SUBMISSION_PORTAL, submission_object, re.I)
            if after_portal:
                source_object = re.split(r"[,;.!?]", raw_date[date.end():], maxsplit=1)[0]
                submission_object = " ".join(source_object.split())
            named_object = re.fullmatch(name, submission_object, re.I) or (
                after_portal and re.match(_PDF_POST_PORTAL_OBJECT, submission_object, re.I)
                and re.search(name, submission_object, re.I))
            if named_object:
                if _pdf_competing_submission(before, name, literal_date) or _pdf_competing_submission(
                        after, name, literal_date):
                    continue
            elif after_portal or not submission_object or not re.search(
                    rf"(?<!\w){re.escape(submission_object)}(?!\w)", matter, re.I) or not _pdf_submission_section(before, name):
                continue
        elif not re.fullmatch(name, subject, re.I) and not (not subject and _pdf_submission_section(before, name)):
            continue
        return True
    return False


def _pdf_correction_statement(sentence, *, effective, matter):
    # PDF extraction may put an unpunctuated matter heading over the notice.
    heading, newline, body = sentence.partition("\n")
    if newline and heading.strip().casefold() == matter.casefold():
        sentence = body
    wording = " ".join(sentence.split())
    match = _PDF_DATE_CORRECTION.match(wording)
    if not match or re.search(_PDF_DATE_NEGATION + "|" + _PDF_DATE_UNCERTAIN, match.group(), re.I):
        return None
    subjects = {"date", "effective date"} if effective else {"date", "deadline", "submission deadline"}
    named_matter = match["matter"] or match["active_matter"]
    if (match["subject"] or match["active_subject"]).casefold() not in subjects or (
            named_matter and named_matter.casefold() != matter.casefold()):
        return None
    link = (match["link"] or match["active_link"] or "").casefold()
    from_date = rf"(?P<prior>{_PDF_DAY_LITERAL})\s+to\s+" if link == "from" else ""
    tail = wording[match.end():]
    revised = re.match(rf"\s+{from_date}(?P<date>{_PDF_DAY_LITERAL})(?!\w)", tail)
    if not revised or re.search(_PDF_DAY_LITERAL, tail[revised.end():]):
        return named_matter, None, None
    return named_matter, revised.groupdict().get("prior"), revised["date"]


def _pdf_operative_date(text):
    action_date = rf"(?:{_PDF_SUBMISSION_ACTION}|{_PDF_EFFECTIVE_ACTION})\s*{_PDF_DAY_LITERAL}(?!\w)"
    for statement in _PDF_SOURCE_SENTENCE.finditer(text):
        wording = " ".join(statement.group().split())
        for action in re.finditer(action_date, wording, re.I):
            # A portal may be described by what its users submit before stating its own opening date.
            portal_before_action = re.search(r"\bportal\b", wording[:action.start()], re.I)
            portal_predicate = re.search(r"\b(?:opens|closes|will open|will close)\b", action["object"] or "", re.I)
            if not (portal_before_action and portal_predicate):
                return True
        correction = _PDF_DATE_CORRECTION.match(wording)
        if correction and re.search(_PDF_DAY_LITERAL, wording[correction.end():]):
            return True
    return False


def _pdf_correction_context(passage, first, second):
    left, right = sorted((first, second), key=lambda item: item.start())
    gap = passage[left.end():right.start()]
    return not _PDF_SOURCE_SECTION_BREAK.search(gap) and not _pdf_operative_date(gap)


def _pdf_key_date_correction(raw_date, before, after, *, effective, matter):
    """Resolve affirmative corrections in either source order within their matter."""
    before_end = len(before.rstrip())
    start = len(before)
    if before_end and before[before_end - 1] in ".!?;":
        start = 1 + max(before.rfind(mark, 0, before_end - 1) for mark in ".!?;")
        section_start = 0
        for boundary in _PDF_SOURCE_SECTION_BREAK.finditer(before):
            section_start = boundary.end()
        start = min(start, section_start)
    claim_start = len(before) - start
    claim_end = claim_start + len(raw_date)
    passage = before[start:] + raw_date + after
    following_boundary = _PDF_SOURCE_SECTION_BREAK.search(after)
    section_end = claim_end + (following_boundary.start() if following_boundary else len(after))
    sentences = []
    for sentence in _PDF_SOURCE_SENTENCE.finditer(passage):
        sentences.append(sentence)
        if sentence.start() >= section_end:
            break
    original = current = last_change = None
    complete = True
    for index, sentence in enumerate(sentences):
        correction = _pdf_correction_statement(sentence.group(), effective=effective, matter=matter)
        if correction is None:
            continue
        named, prior, replacement = correction
        if last_change is not None and (last_change == index - 1 or (
                named and prior and _pdf_correction_context(passage, sentences[last_change], sentence))):
            gap = passage[sentences[index - 1].end():sentence.start()]
            if not named and _PDF_SOURCE_SECTION_BREAK.search(gap):
                continue
        else:
            candidates = [index - 1, index + 1]
            if named and prior:
                for direction in (-1, 1):
                    neighbor = index + direction
                    while (0 <= neighbor < len(sentences)
                            and not _pdf_operative_date(sentences[neighbor].group())
                            and _pdf_correction_context(passage, sentence, sentences[neighbor])):
                        neighbor += direction
                    if abs(neighbor - index) > 1:
                        candidates.append(neighbor)
            for neighbor in candidates:
                if not 0 <= neighbor < len(sentences):
                    continue
                anchor = sentences[neighbor]
                # A leading correction must name the matter or name the day being superseded.
                if neighbor > index and not (named or prior):
                    continue
                left, right = sorted((sentence, anchor), key=lambda item: item.start())
                if not any(item.start() < claim_end and item.end() > claim_start for item in (left, right)):
                    continue
                if (not named or abs(neighbor - index) > 1) and not _pdf_correction_context(passage, left, right):
                    continue
                prefix_text = before[:start] + passage[:anchor.start()]
                literal = next((day[0] for day in re.finditer(_PDF_DAY_LITERAL, anchor.group())
                    if _pdf_key_date_original(anchor.group(), day[0], prefix_text, "", effective=effective, matter=matter)), None)
                if literal:
                    break
            else:
                continue
            if original is not None and original != neighbor:
                return None, False
            original = neighbor
            current = literal
            complete = complete and claim_start <= anchor.start() and anchor.end() <= claim_end
        if prior and current:
            try:
                previous_date = _dates(prior)
                if previous_date["date_precision"] != "day" or previous_date["start_date"] != _dates(current)["start_date"]:
                    return None, False
            except ValueError:
                return None, False
        if not replacement:
            return None, False
        current, last_change = replacement, index
        complete = complete and claim_start <= sentence.start() and sentence.end() <= claim_end
    return (current, complete) if original is not None else None


def _pdf_key_date_action(raw_date, literal_date, capture, *, effective, matter):
    if re.search(_PDF_PREREQUISITE, " ".join(raw_date.split()), re.I):
        return False
    kwargs = {"effective": effective, "matter": " ".join(matter.split())}
    supported = False
    for before, after in _pdf_source_statements(raw_date, capture, allow_attached=True):
        revision = _pdf_key_date_correction(raw_date, before, after, **kwargs)
        if revision is None:
            if _pdf_key_date_original(raw_date, literal_date, before, after, **kwargs):
                if _pdf_attached_qualification(after):
                    return False
                supported = True
            continue
        replacement, complete = revision
        if (not complete or not replacement or _pdf_attached_qualification(after)
                or replacement.casefold() != " ".join(literal_date.split()).casefold()):
            return False
        supported = True
    return supported


def _pdf_key_date_organizer(name, organizer, proof, capture):
    item = r"\s+".join(re.escape(word) for word in name.split())
    entity = re.escape(organizer)
    role = (
        rf"(?:the\s+)?{item}(?: submission)?\s+(?:is|will be)\s+(?:hosted|organized|organised)\s+by\s+{entity}"
        rf"|{entity}\s+(?:hosts|organizes|organises|will host|will organize|will organise)\s+(?:the\s+)?{item}"
    )
    excerpt = proof["excerpt"]
    return (bool(re.fullmatch(role, " ".join(excerpt.split()).rstrip("."), re.I))
        and any(_pdf_source_statements(excerpt, proof["record_context"]))
        and any(_pdf_source_statements(excerpt, capture)))


def _pdf_linked_version_identity(target, entry, fields, capture):
    from .capture import extract_html

    identity = entry["source_identity"]
    if set(identity) != {"kind", "origin_capture", "link_title"}:
        raise ValueError("linked standard requires an official version link and a separate origin capture")
    origin = identity["origin_capture"]
    link_title = identity["link_title"]
    version_match = re.search(r"\bVersion (\d+(?:\.\d+)+)$", link_title, re.I) if _nonempty(link_title) else None
    expected = {"requested_url", "final_url", "captured_at", "status", "history", "bytes_base64", "sha256"}
    if (not isinstance(origin, dict) or set(origin) != expected or origin["status"] != 200
            or not all(_nonempty(origin[key]) for key in ("final_url", "captured_at", "bytes_base64", "sha256"))
            or origin["requested_url"] != target["source_url"] or not version_match
            or not _nonempty(fields.get("name")) or fields["name"].casefold() != link_title.casefold()
            or not re.search(r"(?<!\w)" + re.escape(link_title) + r"(?![\w.])", target["fields"].get("name") or "", re.I)):
        raise ValueError("linked standard version does not match the original PDF observation")
    origin_host = urlsplit(origin["requested_url"]).hostname
    urls = (origin["requested_url"], origin["final_url"], capture["requested_url"], capture["final_url"])
    for url in urls:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or not origin_host
                or not (parts.hostname == origin_host or parts.hostname.endswith("." + origin_host))):
            raise ValueError("linked standard must remain under the original official publisher")
    if capture["requested_url"] != capture["final_url"] or timestamp(origin["captured_at"]) > timestamp(capture["captured_at"]):
        raise ValueError("linked standard requires its own exact final document capture")
    current_url = origin["requested_url"]
    if not isinstance(origin["history"], list):
        raise ValueError("origin redirect history must be an ordered list")
    for hop in origin["history"]:
        if (not isinstance(hop, dict) or set(hop) != {"status", "url", "location"}
                or hop["status"] not in {301, 302, 303, 307, 308} or hop["url"] != current_url
                or not _nonempty(hop["location"])):
            raise ValueError("origin redirect history differs from the frozen source")
        current_url = urljoin(current_url, hop["location"])
        if urlsplit(current_url).hostname != origin_host or urlsplit(current_url).scheme != "https":
            raise ValueError("origin redirect must remain under the original publisher")
    if current_url != origin["final_url"]:
        raise ValueError("origin redirect history does not reach the retained landing page")
    body = base64.b64decode(origin["bytes_base64"], validate=True)
    if hashlib.sha256(body).hexdigest() != origin["sha256"]:
        raise ValueError("origin HTML bytes differ from their SHA")
    from .fetch import FetchFailure
    try:
        markdown = extract_html(body, base_url=origin["final_url"], charset="utf-8")
    except FetchFailure as error:
        raise ValueError("could not read the official version link from the retained origin HTML") from error
    exact_link = f"[{link_title}]({capture['requested_url']})"
    if exact_link not in markdown:
        raise ValueError("origin HTML does not link the named version to the captured formal document")
    return version_match[1]


def _pdf_version_effective_date(version, raw_date, capture):
    pages = [page for page in capture.split("\f") if raw_date in page]
    if len(pages) != 1 or len(raw_date.splitlines()) != 2:
        raise ValueError("linked standard needs both layout lines of its version table row")
    page = pages[0]
    preceding, _, following = page.partition(raw_date)
    header = re.search(r"(?m)^([ \t]*)Release[ \t]{2,}Effective[ \t]*\r?$", preceding)
    if not header or "VERSION HISTORY" not in preceding.upper():
        raise ValueError("version row must follow the formal release/effective table header")
    top, bottom = (re.split(r"[ \t]{2,}", line.strip()) for line in raw_date.splitlines())
    if len(top) != 4 or len(bottom) != 3 or top[0] != version:
        raise ValueError("version row must contain separate release and effective dates")
    for line in following.splitlines()[1:]:
        if not line.strip() or re.match(r"\s*\d+(?:\.\d+)+\s", line):
            break
        if line[len(header[1]) + len("Release") + 2:].strip():
            raise ValueError("version row has additional date conditions outside the quoted cells")
    release, effective = (_dates(f"{top[index]} {bottom[index - 1]}") for index in (2, 3))
    if any(day["date_precision"] != "day" or day["end_date"] for day in (release, effective)):
        raise ValueError("version row must contain separately readable single-day dates")
    return effective["start_date"]


_CMA_NINTH_SESSION = (
    "the ninth session of the Conference of the Parties serving as the meeting of the Parties to the Paris Agreement"
)


def _pdf_cma_deadline_derivation(target, entry, fields, evidence):
    identity = entry["source_identity"]
    if set(identity) != {"kind", "anchor_capture", "anchor_excerpt"}:
        raise ValueError("relative deadline requires a separate official session capture and excerpt")
    anchor = identity["anchor_capture"]
    anchor_excerpt = identity["anchor_excerpt"]
    if (not isinstance(anchor, dict) or not all(_nonempty(anchor.get(key)) for key in
            ("requested_url", "final_url", "captured_at", "title", "tool", "text", "bytes_base64", "sha256"))
            or not _nonempty(anchor_excerpt)
            or not re.search(r"technical task force.*outputs", target["fields"].get("name") or "", re.I)):
        raise ValueError("relative deadline needs the technical task force and official session evidence")
    for url in (anchor["requested_url"], anchor["final_url"], entry["capture"]["final_url"]):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or (
                parts.hostname != "unfccc.int" and not parts.hostname.endswith(".unfccc.int")):
            raise ValueError("relative deadline evidence must be from the official UNFCCC publisher")
    timestamp(anchor["captured_at"])
    raw = base64.b64decode(anchor["bytes_base64"], validate=True)
    if (raw.decode("utf-8") != anchor["text"] or hashlib.sha256(raw).hexdigest() != anchor["sha256"]
            or anchor_excerpt not in anchor["text"]):
        raise ValueError("session capture bytes or literal excerpt differ")
    raw_date = fields.get("raw_date") or ""
    relative_excerpt = evidence["deadline_date"]["excerpt"]
    wording = " ".join(raw_date.split())
    relative = "four weeks prior to " + _CMA_NINTH_SESSION
    required = "requests the technical task force to submit to the secretariat its outputs referred to in paragraph 26 above"
    if (" ".join(relative_excerpt.split()).casefold() != relative.casefold()
            or not re.search(re.escape(required + " by no later than " + relative), wording, re.I)
            or not any(_pdf_source_statements(raw_date, entry["capture"]["text"]))
            or any(evidence[key]["excerpt"] != relative_excerpt or raw_date not in evidence[key]["record_context"]
                for key in ("deadline_date", "date_precision"))):
        raise ValueError("relative deadline must retain the task-force submission and full session-relative wording")
    dated_session = " ".join(anchor_excerpt.split())
    schedule = re.search(r"^\d+\. Accepts .*?\bhost\b.*?" + re.escape(_CMA_NINTH_SESSION)
        + r" in [A-Za-z -]+ from [A-Za-z]+, (\d{1,2} [A-Za-z]+), to [A-Za-z]+, (\d{1,2} [A-Za-z]+) (\d{4})",
        dated_session, re.I)
    if not schedule:
        raise ValueError("official session excerpt must name the same session and its opening day")
    start, end = (_dates(f"{schedule[index]} {schedule[3]}") for index in (1, 2))
    if any(value["date_precision"] != "day" or value["end_date"] for value in (start, end)) or start["start_date"] > end["start_date"]:
        raise ValueError("official session must state two valid calendar days in chronological order")
    if (date.fromisoformat(start["start_date"]) - timedelta(weeks=4)).isoformat() != fields["deadline_date"]:
        raise ValueError("derived deadline must be exactly four weeks before the verified session opening")
    return {"anchor_date": start["start_date"], "anchor_url": anchor["final_url"], "weeks_before": 4}


def _pdf_key_date_fields(fields, evidence, text, *, linked_version=None, deadline_derivation=None):
    """Check normalized PDF date types against one literal source passage."""
    effective = fields.get("event_type") == "effective_date"
    submission = fields.get("deadline_type") == "submission"
    if not (effective or submission):
        return set()
    date_field = "start_date" if effective else "deadline_date"
    invalid = ("deadline_type", "deadline_date", "end_date") if effective else ("start_date", "end_date")
    if (not fields.get(date_field) or fields.get("date_precision") != "day"
            or any(fields.get(key) is not None for key in invalid)
            or submission and fields.get("event_type") != "deadline"
            or not _nonempty(fields.get("raw_date"))):
        raise ValueError("PDF effective dates and submission deadlines need a single explicit day and literal conditions")
    normalized = {"event_type"} if effective else {"event_type", "deadline_type"}
    raw_date = fields["raw_date"]
    if fields.get("organizer") and not _pdf_key_date_organizer(
            fields["name"], fields["organizer"], evidence["organizer"], text):
        raise ValueError("PDF key date organizer must be explicitly identified as organizing the same matter")
    if linked_version:
        if (not effective or fields.get("organizer") or any(
                evidence[key]["excerpt"] != raw_date or raw_date not in evidence[key]["record_context"]
                for key in (date_field, "date_precision", "raw_date"))
                or evidence["event_type"]["excerpt"].casefold() != "effective"
                or _pdf_version_effective_date(linked_version, raw_date, text) != fields[date_field]):
            raise ValueError("linked standard date must be the effective day in the approved version row")
        return normalized
    for key in normalized | {date_field, "date_precision", "raw_date"}:
        excerpt, context = evidence[key]["excerpt"], evidence[key]["record_context"]
        if excerpt not in raw_date or raw_date not in context:
            raise ValueError("PDF key date evidence must bind to the same literal conditions")
    action = r"\b(?:effective|applicable|appl(?:y|ies)|takes? effect|enters? into force)\b" if effective else (
        r"\b(?:submit(?:s|ted|ting)?|submissions?)\b")
    proof = evidence["event_type" if effective else "deadline_type"]
    if not re.search(action, proof["excerpt"], re.I):
        raise ValueError("PDF key date evidence must state the effective or submission action")
    if deadline_derivation:
        return normalized
    date_text = evidence[date_field]["excerpt"]
    dates = _dates(date_text)
    if dates["end_date"] is not None or dates["date_precision"] != "day":
        raise ValueError("PDF key date evidence cannot collapse a date interval")
    if not _pdf_key_date_action(raw_date, date_text, text, effective=effective, matter=fields["name"]):
        raise ValueError("PDF key date must directly follow the affirmative effective or submission deadline action for the same matter with its full conditions")
    return normalized


_NATIVE_DAY_OTHER_ACTIVITY = re.compile(
    r"^(?:[\w'-]+\s+){0,7}(?:briefing|ceremony|conference|discussion|forum|meeting|panel|reception|roundtable|session|track|workshop)"
    r"(?:\s+\d+)?(?=$|\s*[,:(]|\s+(?:is|was|has|will|takes|starts|scheduled|following|follows|after|before|during|alongside|for|of|within)\b)", re.I,
)


def _native_day_programme_titles(page):
    from climate_monitor.meeting_fields import TIME_TEXT
    from .capture import _plain_markdown

    agenda = re.search(r"(?mi)^##[ \t]+(?:program(?:me)?|agenda)[ \t]*$", page)
    if not agenda:
        return []
    section = re.split(r"(?m)^#{1,2}[ \t]+", page[agenda.end():], maxsplit=1)[0]
    lines = section.splitlines()
    headings = [(index, len(title[1]), title[2]) for index, line in enumerate(lines)
                if (title := re.fullmatch(r"(#{3,6})[ \t]+(.+)", line))]
    clock_rows = [index for index, line in enumerate(lines) if TIME_TEXT.fullmatch(line.strip())]
    if clock_rows:
        headings = [heading for heading in headings if heading[0] > clock_rows[0]]
    if not headings:
        return []
    level = headings[0][1] if clock_rows else min(heading[1] for heading in headings)
    entries = [heading for heading in headings if heading[1] == level]
    if clock_rows:
        # End the confirmed list at the first item after the final clock row.
        last_clock = clock_rows[-1]
        first_final = next((i for i, entry in enumerate(entries) if entry[0] > last_clock), len(entries))
        entries = entries[:first_final + 1]
    return [title for _, _, raw in entries if (title := _plain_markdown(raw))]


def _native_day_short_name(text, name, schedule):
    from .capture import _plain_markdown

    heading = re.search(r"(?m)^#[ \t]+([^\r\n]+)", text)
    if heading is None:
        return None, set(), "", False
    parent_title = heading[1].strip()
    name_parts = re.fullmatch(rf"(.+?)\s+of\s+(?:the\s+)?{re.escape(parent_title)}", name, re.I)
    if name_parts is None:
        return None, set(), "", False
    page = re.split(r"(?m)^#[ \t]+", text[heading.end():], maxsplit=1)[0]
    overview = re.split(r"(?m)^#{1,6}[ \t]+", page, maxsplit=1)[0]
    at = overview.find(schedule)
    if at < 0:
        return None, set(), "", False
    short_name = name_parts[1]
    declaration = re.compile(
        rf"(?m)^[ \t]*(?:#{{1,6}}[ \t]+)?\**{re.escape(short_name)}[ \t]*:[ \t]*([^\r\n]+)", re.I,
    )
    labels = list(declaration.finditer(text))
    local_labels = [label for label in labels if heading.end() <= label.start() < heading.end() + at]
    if not local_labels:
        return None, set(), "", False
    children = "|".join(re.escape(title) for title in _native_day_programme_titles(page))
    child_suffix = rf"(?:\s+|\s*[:–—-]\s*)(?:{children})(?!\w)" if children else ""

    descriptions = {" ".join(label[1].strip(" *_").casefold().split()) for label in local_labels}
    conflicting_labels = any(
        label not in local_labels and not (
            child_suffix and heading.end() + at <= label.start() < heading.end() + len(page)
            and re.match(child_suffix, ": " + _plain_markdown(label[1]), re.I)
        )
        for label in labels
    )
    ambiguous = len(descriptions) != 1 or "" in descriptions or conflicting_labels
    return short_name, {label[0].strip() for label in local_labels}, child_suffix, ambiguous


def _native_day_event_statements(text, name, schedule, short_name, declared_titles, child_suffix):
    from .capture import _plain_markdown

    qualifier = re.match(r"(\w+)\s+track\b", name, re.I)
    programme = rf"(?:{re.escape(qualifier[1])}\s+)?program(?:me)?" if qualifier else r"program(?:me)?"
    reference = re.compile(rf"^(?:this|the)\s+(?:schedule|event|meeting|track|{programme})\b", re.I)
    notice_title = re.compile(
        r"^(?:(?:new|revised|updated|important|official)\s+)*"
        r"(?:announcements?|cancell?ations?|changes?|dates?|location|notices?|postponement|"
        r"rescheduling|schedule|status|updates?|venue)"
        r"(?:\s+(?:announcements?|changes?|notices?|updates?))*\b", re.I,
    )

    event_name = re.escape(name)
    child_subject = None
    boundary = r"(?!\w)"
    if child_suffix:
        child_subject = re.compile(
            rf"(?<!\w)(?:the\s+)?(?:{event_name}|{re.escape(short_name)}){child_suffix}", re.I,
        )
        boundary = rf"(?!\w|{child_suffix})"
    other_activity = _NATIVE_DAY_OTHER_ACTIVITY
    named_event = re.compile(rf"(?<!\w){event_name}{boundary}", re.I)
    full_subject = re.compile(rf"^(?:the\s+)?{event_name}{boundary}", re.I)
    short_subject = re.compile(
        rf"^(?:the\s+)?{re.escape(short_name)}{boundary}(?!\s+of\b|['’]s\b)", re.I
    ) if short_name else None

    def name_subject(statement):
        return full_subject.match(statement) or short_subject and short_subject.match(statement)

    def is_child_subject(statement):
        return child_subject is not None and child_subject.match(statement) is not None

    # A second activity may use the target name as a time or scope reference.
    relation = re.compile(r"\b(?:following|follows|after|before|during|alongside|for|of|within)\s+(?:the\s+)?$", re.I)
    clause_boundary = re.compile(r"\bthat\s+|\s*[:;–—]\s+", re.I)

    conjunction = r"\b(?:and|or|nor|as well as)\s+"
    member_boundary = re.compile(rf",\s*(?:{conjunction})?|{conjunction}", re.I)
    scoped_reference = re.compile(r"\b(?:after|before|between|during|following|for|of|within|alongside)\b", re.I)
    finite_verb = re.compile(
        r"\b(?:is|was|has|does|are|were|have|do|will|would|can|could|may|might|shall|should|must)\b", re.I,
    )

    def closing_parenthesis(fragment, start):
        depth = 1
        for index, char in enumerate(fragment[start:], start):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return index
        return None

    def mentions_short_subject(statement):
        if short_subject is None:
            return False
        # Keep punctuation inside a documented child title out of the clause boundaries.
        if child_subject:
            statement = child_subject.sub(" ", statement)
        for fragment in clause_boundary.split(statement):
            fragment = fragment.lstrip()
            leading = re.sub(r"^(?:both|either|neither)\s+", "", fragment, flags=re.I)
            if short_subject.match(leading):
                return True
            scope = next((ref for ref in scoped_reference.finditer(fragment)
                          if other_activity.fullmatch(fragment[:ref.start()].rstrip(" ,("))), None)
            parenthesized = scope and fragment[:scope.start()].rstrip().endswith("(")
            scope_end = closing_parenthesis(fragment, scope.end()) if parenthesized else None
            # A closed parenthetical without its own predicate is a single reference phrase.
            reference_list = scope_end is not None and not finite_verb.search(fragment, scope.end(), scope_end)
            if parenthesized and not reference_list and short_subject.match(fragment[scope.end():].lstrip()):
                return True
            for separator in member_boundary.finditer(fragment):
                following = fragment[separator.end():]
                match = short_subject.match(following)
                if not match:
                    continue
                if scope and scope.end() <= separator.start():
                    if parenthesized:
                        if reference_list and separator.end() + match.end() <= scope_end:
                            continue
                    else:
                        intervening = fragment[scope.end():separator.start()]
                        predicate = finite_verb.search(following[match.end():])
                        if (not finite_verb.search(intervening) and predicate
                                and predicate[0].casefold() in {"is", "was", "has", "does"}):
                            continue
                return True
        return False

    def distinct_reference(value):
        if mentions_short_subject(value):
            return False
        references = [fragment[:match.start()] for fragment in clause_boundary.split(value)
                      for match in named_event.finditer(fragment)]
        return bool(references) and all(other_activity.match(prefix) and relation.search(prefix)
                                        for prefix in references)

    def mentions_event(statement):
        return bool(named_event.search(statement) or mentions_short_subject(statement))

    def subject_after_label(statement):
        label = notice_title.match(statement)
        if label:
            detail = statement[label.end():].lstrip()
            if re.match(r"^(?:for|of|about|regarding)\s+|^[:–—-]", detail, re.I):
                detail = re.sub(r"^(?:for|of|about|regarding)\s+|^[:–—-]\s*", "", detail, flags=re.I)
                return name_subject(detail), detail
        return name_subject(statement), statement

    sections: list[tuple[int, bool, bool]] = []
    follows_schedule = False
    statements = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line in declared_titles:
            continue
        in_event, in_notice = sections[-1][1:] if sections else (False, False)
        if heading := re.fullmatch(r"(#{1,6})\s+(.+)", line):
            level, title = len(heading[1]), _plain_markdown(heading[2])
            while sections and sections[-1][0] >= level:
                sections.pop()
            in_event, in_notice = sections[-1][1:] if sections else (False, False)
            label = notice_title.match(title)
            match, named_title = subject_after_label(title)
            labeled = title.partition(":")
            if match is None and labeled[1] and not is_child_subject(named_title):
                named_title = labeled[2].lstrip()
                match = name_subject(named_title)
            suffix = named_title[match.end():].lstrip() if match else ""
            names_event = bool(match and (
                not suffix or suffix[0] in ":–—-(," or notice_title.match(suffix)
                or re.match(r"^(?:has|is|must|takes|was|will|won't)\b", suffix, re.I)
            ))
            detail = title[label.end():].strip() if label else ""
            mentions_target = mentions_event(title)
            distinct = not names_event and (
                distinct_reference(title) or not mentions_target and (
                    is_child_subject(named_title)
                    or other_activity.match(named_title)
                    or re.match(r"^(?:for|of|about|regarding)\s+", detail, re.I)
                )
            )
            scoped = names_event or in_event and not distinct
            if scoped:
                # A date in an update label dates the notice; substantive update headings need review.
                neutral_label = not in_notice or names_event
                if label:
                    detail = "" if names_event else title[label.end():].strip()
                    dated_notice = re.fullmatch(r"\(([^()]+)\)", detail)
                    neutral_label = bool(
                        re.fullmatch(r"(?:updates?|announcements?|notices?|schedule)", label[0], re.I)
                        and (not detail or dated_notice and _dates(dated_notice[1], strict=True)["date_precision"] == "day")
                    )
                if suffix or not neutral_label:
                    statements[title] = None
            if not names_event and not distinct and mentions_target:
                statements[title] = None
            sections.append((level, scoped, scoped and (in_notice or bool(label) or named_title != title)))
            follows_schedule = False
            continue
        for statement in re.split(r"(?<=[.!?])\s+", line):
            statement = statement.strip("*_").rstrip(".!?")
            visible = _plain_markdown(statement)
            match, clause = subject_after_label(visible)
            if match is None and (follows_schedule or in_event):
                match = reference.match(clause)
            if match is not None:
                statements.setdefault(statement, clause[match.end():].lstrip(" ,:"))
            elif mentions_event(visible):
                if not distinct_reference(visible):
                    statements[statement] = None
                else:
                    follows_schedule = False
            elif is_child_subject(clause) or other_activity.match(clause):
                follows_schedule = False
            elif in_notice or (in_event or follows_schedule) and notice_title.match(visible):
                statements[statement] = None
            if statement == schedule:
                follows_schedule = True
    return statements


def _native_day_schedule_evidence(original, fields, evidence, text):
    from climate_monitor.meeting_fields import TIME_TEXT
    from climate_monitor.meetings import _bound_evidence_contexts, _event_date_context, _heading_schedule
    from climate_monitor.pdf_intake import _MONTH

    if (original.get("event_type") != "meeting" or original.get("status") != "scheduled"
            or original.get("date_precision") != "day"
            or fields["location"] != original.get("location")
            or any(record.get(key) is not None for record in (original, fields)
                   for key in ("end_date", "raw_time_text", "event_timezone"))
            or any(fields.get(key) is not None for key in ("online_url", "deadline_type", "deadline_date"))):
        return False
    name, day, venue = fields["name"], fields["start_date"], fields["location"]
    date_proof = evidence["start_date"]
    date_excerpt = date_proof.get("excerpt")
    context = date_proof.get("record_context")
    if not _nonempty(context) or not _nonempty(date_excerpt):
        return False
    if not all(
        evidence[key].get("record_context") == context
        and _nonempty(evidence[key].get("excerpt"))
        and evidence[key]["excerpt"] in context
        for key in ("event_type", "status", "start_date")
    ):
        return False
    dates = _dates(date_excerpt, strict=True)
    if dates != {"start_date": day, "end_date": None, "date_precision": "day"}:
        return False
    if "raw_date" in fields:
        proof = evidence["raw_date"]
        if (not isinstance(proof, dict) or proof.get("record_context") != context
                or fields["raw_date"] != date_excerpt or proof.get("excerpt") != date_excerpt):
            return False

    sentence = context.strip().rstrip(".!?")
    short_name, declared_titles, child_suffix, ambiguous = _native_day_short_name(text, name, sentence)
    if ambiguous:
        return False
    statements = _native_day_event_statements(text, name, sentence, short_name, declared_titles, child_suffix)
    modifier = r"(?:\s+(?:now|currently|instead))?"
    planned = (
        rf"(?:will{modifier}\s+(?:bring together|take place|be held|convene)|"
        rf"(?:is|has{modifier}\s+been|will{modifier}\s+be){modifier}\s+scheduled|takes place){modifier}"
    )
    day_literal = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}} {_MONTH} \d{{4}}|{_MONTH} \d{{1,2}},? \d{{4}})"
    schedule = re.compile(rf"^(?:on\s+({day_literal}),?\s+{planned}|{planned}\s+(?:on|for)\s+({day_literal}))\b", re.I)
    statement = schedule.match(statements.get(sentence) or "")
    if (not statement or (statement[1] or statement[2]).casefold() != date_excerpt.casefold()
            or TIME_TEXT.search(sentence)
            or sentence not in {value.strip() for value in _bound_evidence_contexts(text, date_excerpt, name)}
            or not _event_date_context(sentence, date_excerpt, name)
            or _heading_schedule(text, date_excerpt, name)):
        return False
    organizer_sentence = None
    if organizer := fields.get("organizer"):
        proof = evidence.get("organizer")
        if (organizer != original.get("organizer") or not isinstance(proof, dict)
                or not _nonempty(proof.get("record_context"))):
            return False
        organizer_sentence = proof["record_context"].strip().rstrip(".!?")
        clause = statements.get(organizer_sentence) or ""
        role = rf"^(?:(?:is|was|will be)\s+)?(?:co[- ]?)?organi[sz]ed(?: jointly)? by\s+(?:the\s+)?{re.escape(organizer)}(?=\W|$)"
        if not re.match(role, clause, re.I):
            return False

    place = re.compile(rf"(?:at|in)\s+{re.escape(venue)}(?: - In-Person)?", re.I)
    unstable = re.compile(
        _PDF_PREREQUISITE + r"|\b(?:cancelled|canceled|called off|postponed|rescheduled|"
        r"tentative|provisional|no longer|instead of|moved to|changed to|to be (?:confirmed|announced))\b", re.I,
    )
    for wording, clause in statements.items():
        if not clause or unstable.search(clause):
            return False
        if wording == organizer_sentence:
            continue
        event_schedule = schedule.match(clause)
        if not event_schedule or _dates(event_schedule[1] or event_schedule[2], strict=True)["start_date"] != day:
            return False
        remainder = clause[event_schedule.end():].strip()
        if wording == sentence and re.search(r"\bbring together\b", event_schedule[0], re.I):
            # Participants' descriptions can follow the action; an attached venue still needs proof.
            if at := re.search(r"\bat\s+", remainder, re.I):
                if not place.fullmatch(remainder[at.start():]):
                    return False
        elif remainder and not place.fullmatch(remainder):
            return False
    location = evidence["location"]
    excerpt, location_context = location.get("excerpt"), location.get("record_context")
    if not _nonempty(excerpt) or venue not in excerpt or not _nonempty(location_context):
        return False
    if location_context == context:
        return bool(re.search(r"\b(?:at\s+|venue:\s*)" + re.escape(excerpt) + r"(?=\W|$)", sentence, re.I))
    heading = re.search(r"(?m)^#[ \t]+[^\r\n]+", text)
    if heading is None:
        return False
    overview = re.split(r"(?m)^#{1,6}[ \t]+", text[heading.end():], maxsplit=1)[0]
    return (sentence in overview and location_context in overview and excerpt in location_context
            and bool(re.fullmatch(r"Location:?[ \t]*\r?\n\s*" + re.escape(excerpt), location_context, re.I)))


def _native_meeting_schedule_evidence(target, fields, evidence, capture, *, venue_withheld):
    from climate_monitor.meetings import _heading_schedule, _schedule_day, _schedule_timezone

    binding = target.get("source_binding")
    text = capture["text"]
    name = fields.get("name")
    day = fields.get("start_date")
    time = fields.get("raw_time_text")
    location = fields.get("location")
    date_proof = evidence.get("start_date")
    time_proof = evidence.get("raw_time_text")
    location_proof = evidence.get("location")
    type_proof = evidence.get("event_type")
    status_proof = evidence.get("status")
    if (not all(isinstance(value, dict) for value in (binding, date_proof, type_proof, status_proof))
            or binding.get("content_sha256") != capture["sha256"]
            or binding.get("source_url") != capture["final_url"]
            or name != target["fields"].get("name") or day != target["fields"].get("start_date")
            or fields.get("date_precision") != "day" or not all(map(_nonempty, (name, day)))):
        return False
    if not venue_withheld and (not _nonempty(location) or not isinstance(location_proof, dict)):
        return False
    if time is None:
        return not venue_withheld and _native_day_schedule_evidence(target["fields"], fields, evidence, text)
    if not _nonempty(time) or not isinstance(time_proof, dict):
        return False
    date_excerpt, time_excerpt = date_proof.get("excerpt"), time_proof.get("excerpt")
    if not all(map(_nonempty, (date_excerpt, time_excerpt))) or time not in time_excerpt:
        return False
    context = type_proof.get("record_context")
    excerpts = type_proof.get("excerpt"), status_proof.get("excerpt")
    heading = re.search(r"(?m)^#[ \t]+[^\r\n]+", text)
    if (not heading or not _nonempty(context) or context != status_proof.get("record_context")
            or not text.startswith(context, heading.start()) or not all(map(_nonempty, excerpts))):
        return False
    schedule = _heading_schedule(context, date_excerpt, name)
    if not schedule or _schedule_day(schedule["day"]) != day:
        return False
    slot = schedule["slot"]
    if " ".join(time.split()) not in {slot, f"{slot} {schedule['zone']}"}:
        return False

    section = re.split(r"(?m)^#{1,6}[ \t]+", context[heading.end() - heading.start():], maxsplit=1)[0]
    paragraphs = re.split(r"\r?\n[ \t]*\r?\n", section)
    schedule_blocks = [index for index, block in enumerate(paragraphs)
                       if " ".join(block.split()) == schedule.string and time_excerpt in block]
    if len(schedule_blocks) != 1:
        return False
    schedule_index = schedule_blocks[0]
    schedule_body = paragraphs[schedule_index]
    if "raw_date" in fields:
        raw_date = fields["raw_date"]
        raw_proof = evidence.get("raw_date")
        raw_excerpt = raw_proof.get("excerpt") if isinstance(raw_proof, dict) else None
        if (not _nonempty(raw_date) or not _nonempty(raw_excerpt) or raw_date not in raw_excerpt
                or raw_excerpt not in schedule_body or schedule["day"] not in " ".join(raw_date.split())):
            return False
    timezone = _schedule_timezone(schedule["zone"])
    if fields.get("event_timezone") != timezone:
        return False
    if timezone:
        zone_proof = evidence.get("event_timezone")
        zone_excerpt = zone_proof.get("excerpt") if isinstance(zone_proof, dict) else None
        if not _nonempty(zone_excerpt) or zone_excerpt not in schedule_body:
            return False
    after_schedule = paragraphs[schedule_index + 1:]
    columns = schedule.string[schedule.end("slot"):].count("|")
    if columns == 1:
        venue = schedule_body.rsplit("|", 1)[1].strip()
    elif columns == 0 and len(after_schedule) >= 2 and re.fullmatch(r"Location:?", after_schedule[0].strip(), re.I):
        venue = after_schedule[1].strip()
        after_schedule = after_schedule[2:]
    else:
        return False
    if not venue:
        return False
    if not venue_withheld:
        location_excerpt = location_proof.get("excerpt")
        if not _nonempty(location_excerpt) or location not in {venue, venue.splitlines()[0]} or location_excerpt not in venue:
            return False

    # The independent review assesses the meaning and any conflict in the complete capture.
    return all(any(excerpt in paragraph for paragraph in after_schedule) for excerpt in excerpts)


def _competing_consultation_deadline(lines, name, excerpt, context_index, expected_date):
    from climate_monitor.meetings import _SCHEDULE_CLOCK
    from climate_monitor.pdf_intake import _MONTH

    end = next((index for index in range(context_index + 1, len(lines))
                if re.fullmatch(r"About .+|Contact Us|Related (?:events|resources)", lines[index], re.I)), len(lines))
    association = re.compile(rf"\b(?:this|the) consultation\b|(?<!\w){re.escape(name)}(?!\w)", re.I)
    cutoff = re.compile(
        r"\b(?:deadlines?|cut[ -]?off|last (?:day|date)|clos(?:es|ed|ing)|extend(?:ed|s|ing)?|extension|reopen(?:ed|ing)?|"
        r"postponed?|rescheduled?|cancelled|canceled|deferred)\b|"
        r"\b(?:open|respond|submit)\b[^.;!?]*\b(?:by|until|through|no later than)\b|"
        r"\b(?:responses?|submissions?|questionnaire)\s+(?:(?:is|are|will be|must be)\s+)?"
        r"(?:(?:accepted|received|submitted|available)\s+)?(?:by|until|through|due|no later than)\b", re.I)
    zone = r"UTC|GMT|CET|CEST|EST|EDT|PST|PDT"
    precision = re.compile(rf"\b(?:{_SCHEDULE_CLOCK}|\d{{1,2}}\s*[ap]\.?m\.?|noon|midnight|"
                           rf"end of day|(?-i:{zone}))\b", re.I)
    month, day, year = rf"{_MONTH}\.?(?=\W|$)", r"\d{1,2}(?:st|nd|rd|th)?", r"20\d{2}"
    date_literal = (rf"(?:{year}-\d{{2}}-\d{{2}}(?=\b|T\d)|\d{{1,2}}[/.]\d{{1,2}}[/.]{year}\b|"
                    rf"{day}[ -]{month}(?:(?:,?\s+|-){year})?\b|"
                    rf"{month}\s+(?:{year}|{day}(?:,?\s+{year})?)\b)")
    calendar = re.compile(rf"\b{date_literal}", re.I)
    other_event = r"(?:webinar|conference|workshop|summit|briefing)"
    named_event = rf"(?:the )?(?:(?-i:[A-Z][\w'’&-]*) )+{other_event}"
    clock = rf"{_SCHEDULE_CLOCK}(?: (?:{zone}))?"
    when = rf"(?:(?:on )?{date_literal}(?:,? at {clock})?|at {clock}(?: on {date_literal})?)"
    separate_event = re.compile(
        rf"(?:{named_event} (?:starts?|begins?|takes? place|will be held|registration closes) {when}|"
        rf"For {named_event}, registration closes {when}|"
        rf"(?:the )?(?:registration )?deadline for {named_event} is {when})\.?", re.I)
    result_release = re.compile(
        rf"Following the consultation, [^,.;]+ will (?:publish|release) (?:the )?(?:findings|results)"
        rf" on {date_literal}(?: at {_SCHEDULE_CLOCK} (?:UTC|GMT))?\.?", re.I)
    for index, line in enumerate(lines):
        if index == context_index or line == excerpt:
            continue
        for clause in re.split(r"(?<=[.!?])\s+(?=[A-Z])|;\s*|,\s+(?i:and|but|while)\s+", line):
            associated = association.search(clause)
            if (not associated and separate_event.fullmatch(clause)) or result_release.fullmatch(clause):
                continue
            if cutoff.search(clause):
                return True
            if not (associated or index < end or re.match(r"(?:Update|Correction):", clause, re.I)):
                continue
            # A stated date can change the deadline even without a deadline verb.
            if precision.search(clause) or any(
                    _dates(literal.replace(".", "") if re.search(r"[A-Za-z]", literal) else literal,
                           strict=True)["start_date"] != expected_date for literal in calendar.findall(clause)):
                return True
    return False


def _pdf_consultation_year_end(target, fields, evidence, capture):
    keys = {"name", "event_type", "deadline_type", "deadline_date", "date_precision"}
    if (target.get("entity_kind") != "pdf_meeting" or target.get("check_kind") != "meetings"
            or not target["source_url"] or capture["final_url"] != target["source_url"]
            or set(fields) != keys or fields["event_type"] != "deadline"
            or fields["deadline_type"] != "consultation" or fields["date_precision"] != "day"):
        raise ValueError("year-end evidence applies only to an exact-source PDF consultation deadline")

    proof = evidence["deadline_date"]
    excerpt, context = proof["excerpt"], proof["record_context"]
    day = re.fullmatch(r"Access the consultation questionnaire until (31 December)", excerpt)
    year = re.fullmatch(r"The consultation will remain open until the end of (20\d{2})\.", context)
    name = fields["name"]
    lines = capture["text"].splitlines()
    # shortcut: this published single-consultation layout only, until another layout has literal same-record evidence.
    headings = ("Have your say", "What is being reviewed?", "Who should participate in the consultation?", "Timeline")
    if (not day or not year or not _nonempty(name) or len(lines) < 7
            or lines[0] != headings[0] or lines[2] != excerpt or lines[3] != headings[1]
            or any(lines.count(heading) != 1 for heading in headings) or lines.count(context) != 1):
        raise ValueError("year-end deadline lacks the two exact statements in one consultation")
    participants, timeline = (lines.index(heading) for heading in headings[2:])
    context_index = timeline + 1
    subject = re.match(rf"[^.]+ is inviting feedback on (?:the )?{re.escape(name)}\b[^.]*\.", lines[1])
    response = lines[context_index + 1] if context_index + 1 < len(lines) else ""
    if (not subject or evidence["name"]["excerpt"] not in subject[0]
            or not 3 < participants < timeline or lines[context_index:context_index + 1] != [context]
            or not re.search(rf"\bThe feedback will inform the further development of (?:the )?{re.escape(name)}\b", response)
            or any(not (line.startswith("- ") or line.endswith((".", ":")) or line == headings[2])
                   for line in lines[4:timeline])
            or re.search(r"\bis inviting feedback\b",
                         "\n".join(lines[4:timeline]), re.I)
            or len(re.findall(r"\bthe consultation will remain open until\b", capture["text"], re.I)) != 1):
        raise ValueError("year-end deadline statements must describe the same named consultation")
    if any((evidence[key]["excerpt"], evidence[key]["record_context"]) != (excerpt, context)
           for key in keys - {"name", "deadline_date"}):
        raise ValueError("normalized consultation fields need the same deadline proof")
    dates = _dates(f"{day[1]} {year[1]}", strict=True)
    if fields["deadline_date"] != dates["start_date"]:
        raise ValueError("consultation deadline differs from the two source statements")
    if _competing_consultation_deadline(lines, name, excerpt, context_index, dates["start_date"]):
        raise ValueError("year-end deadline has competing cutoff or more precise timing evidence")


def validate_observation(target, entry, *, publication_date_only=False, date_fields_only=False, activity_dates_only=False, strict_date_types=False, strict_ranges=False):

    """Validate actual archived UTF-8 tool output and literal public field scope.

    Semantic record association is the checker's and independent reviewer's job.
    Literal excerpts prevent a new assertion from masquerading as captured text.
    """
    if not isinstance(target, dict) or not isinstance(target.get("fields"), dict):
        raise ValueError("owner target fields must be an object")
    if entry.get("target") != target:
        raise ValueError("owner target differs from the exact frozen source binding")
    capture = entry["capture"]
    if not isinstance(capture, dict):
        raise ValueError("source capture must be an object")
    for key in ("requested_url", "final_url", "title", "captured_at", "tool", "text"):
        if not _nonempty(capture.get(key)):
            raise ValueError("source capture is incomplete: " + key)
    date_only = publication_date_only or date_fields_only or activity_dates_only
    fields = entry["public_fields"]
    identity = entry.get("source_identity")
    review_overview = is_overview(entry)
    if review_overview:
        if date_only:
            raise ValueError("official Overview source representation applies only to the article body")
        validate_overview(target, entry)
    linked_version = None
    ipcc_resumption = isinstance(identity, dict) and identity.get("kind") == IPCC_RESUMPTION
    if ipcc_resumption and date_only:
        raise ValueError("resumed IPCC session dates require a PDF meeting review")
    relative_deadline = isinstance(identity, dict) and identity.get("kind") == "relative_cma_deadline"
    if isinstance(identity, dict) and identity.get("kind") == "official_version_link":
        if (date_only or target.get("entity_kind") != "pdf_meeting" or target.get("check_kind") != "meetings"
                or not isinstance(fields, dict) or fields.get("event_type") != "effective_date"):
            raise ValueError("official version links apply only to PDF standards' effective dates")
        linked_version = _pdf_linked_version_identity(target, entry, fields, capture)
    if relative_deadline and (date_only or target.get("entity_kind") != "pdf_meeting"
            or target.get("check_kind") != "meetings" or not isinstance(fields, dict)
            or fields.get("event_type") != "deadline" or fields.get("deadline_type") != "submission"
            or fields.get("date_precision") != "day" or not _nonempty(fields.get("raw_date"))
            or not fields.get("deadline_date") or fields.get("organizer")):
        raise ValueError("relative CMA basis applies only to a PDF submission deadline")
    source_less_pdf_meeting = (target.get("entity_kind") == "pdf_meeting"
        and target.get("check_kind") == "meetings" and target.get("source_url") == ""
        and not target["fields"].get("source_urls"))
    if (capture["requested_url"] != target["source_url"] and not date_only
            and not source_less_pdf_meeting and not linked_version and not review_overview and not ipcc_resumption):
        raise ValueError("capture requested URL differs from observation")
    _url(capture["requested_url"]); _url(capture["final_url"])
    timestamp(capture["captured_at"])
    raw = base64.b64decode(capture["bytes_base64"], validate=True)
    text = raw.decode("utf-8")
    if text != capture["text"] or hashlib.sha256(raw).hexdigest() != capture["sha256"]:
        raise ValueError("captured bytes, text or SHA differ")
    if source_less_pdf_meeting:
        identity = entry.get("source_identity")
        public_name = entry.get("public_fields", {}).get("name") if isinstance(entry.get("public_fields"), dict) else None
        source_binding = target.get("source_binding")
        source_binding = source_binding if isinstance(source_binding, dict) else {}
        source_sha = source_binding.get("source_document_sha256")
        reason = identity.get("reason", "").casefold() if isinstance(identity, dict) and isinstance(identity.get("reason"), str) else ""
        if (not isinstance(identity, dict)
                or set(identity) != {"occurrence_id", "source_document_sha256", "excerpt", "reason"}
                or identity["occurrence_id"] != target.get("occurrence_id")
                or source_binding.get("occurrence_id") != target.get("occurrence_id")
                or not _nonempty(source_sha) or identity["source_document_sha256"] != source_sha
                or target["fields"].get("source_document_sha256") != source_sha
                or not _nonempty(identity["excerpt"]) or identity["excerpt"] not in text
                or not _nonempty(public_name)
                or public_name.casefold() not in identity["excerpt"].casefold()
                or not _nonempty(identity["reason"])
                or not ("same edition" in reason or "same event edition" in reason
                    or "official source" in reason and ("event" in reason or "edition" in reason))):
            raise ValueError("source-less PDF meeting needs literal same-edition source identity for independent review")
    if date_only:
        identity = entry.get("source_identity")
        if (not isinstance(identity, dict) or set(identity) != {"article_url", "excerpt", "reason"}
                or identity["article_url"] != target["source_url"]
                or not _nonempty(identity["excerpt"]) or identity["excerpt"] not in text
                or not _nonempty(identity["reason"])):
            raise ValueError("date-only capture needs literal same-article source identity for independent review")
    evidence = entry["field_evidence"]
    if not isinstance(evidence, dict):
        raise ValueError("owner field_evidence must be an object")
    comparisons = entry["original_comparisons"]
    if not isinstance(comparisons, dict) or any(not isinstance(value, dict) for value in comparisons.values()):
        raise ValueError("original field dispositions must be objects")
    requested_fields = set(entry.get("public_fields", {})) if isinstance(entry.get("public_fields"), dict) else set()
    required = {key for key, value in target["fields"].items() if value is not None and value != "" and key != "source_document_sha256"}
    if publication_date_only:
        required &= {"publication_date"}
    elif date_fields_only or activity_dates_only:
        required &= requested_fields
    if set(comparisons) != required or any(value.get("status") not in {"supported", "missing", "conflict"} for value in comparisons.values()):
        raise ValueError("every original field needs an honest disposition")
    original = "conflict" if any(v["status"] == "conflict" for v in comparisons.values()) else "partial" if any(v["status"] == "missing" for v in comparisons.values()) else "verified"
    kind = target["check_kind"]
    allowed = ({"title", "summary", "publication_date"} if kind == "articles" else set(MEETING_FIELDS) - {"source_urls", "relevance_reason"})
    if publication_date_only:
        allowed = {"publication_date"}
        if kind != "articles" or not isinstance(fields, dict) or set(fields) != allowed:
            raise ValueError("date-only scope requires exactly an article publication_date")
        proof = evidence.get("publication_date") if isinstance(evidence, dict) else None
        if not isinstance(proof, dict) or proof.get("date_kind") not in ({"published"} if strict_date_types else {"updated", "published"}):
            raise ValueError("publication date evidence must identify a published date")
    if date_fields_only:
        allowed = {"publication_date", "updated_date", "revision_date"}
        if kind != "articles" or not isinstance(fields, dict) or not fields or set(fields) - allowed:
            raise ValueError("date-field scope requires one or more supported article date fields")
        expected_kinds = {"publication_date": {"published"} if strict_date_types else {"published", "updated"},
            "updated_date": {"updated"}, "revision_date": {"revision"}}
        if any(not isinstance(evidence.get(key), dict)
                or evidence[key].get("date_kind") not in expected_kinds[key] for key in fields):
            raise ValueError("date-field evidence must match each selected field")
    if activity_dates_only:
        allowed = {"activity_dates"}
        if kind != "articles" or not isinstance(fields, dict) or set(fields) != allowed:
            raise ValueError("activity date scope requires exactly activity_dates")
    if not isinstance(fields, dict) or set(fields) - allowed or set(evidence) != set(fields):
        raise ValueError("unsupported public field scope")
    actual_session = verify_ipcc_resumption(target, entry, _dates) if ipcc_resumption else None
    access = entry.get("access_status")
    if access not in {"accessible", "unavailable", "failed"} or fields and access != "accessible":
        raise ValueError("unsupported source access cannot establish public facts")
    binding = target.get("source_binding")
    calendar_action = binding.get("calendar_action") if isinstance(binding, dict) else None
    calendar_action_labels = {"name", "event_type", "deadline_type"} if calendar_action else set()
    pdf_key_date = kind == "meetings" and target["entity_kind"] == "pdf_meeting" and (
        fields.get("event_type") == "effective_date" or fields.get("deadline_type") == "submission")
    deadline_proof = evidence.get("deadline_date")
    consultation_year_end = (isinstance(deadline_proof, dict)
        and deadline_proof.get("date_basis") == CONSULTATION_YEAR_END_BASIS)
    review_schedule = "schedule_review" in entry
    if review_schedule:
        proposal = entry["schedule_review"]
        venue_withheld = "location" not in fields and comparisons.get("location", {}).get("status") == "conflict"
        if (target["entity_kind"] != "meeting" or kind != "meetings"
                or fields.get("event_type") != "meeting" or fields.get("status") != "scheduled"
                or not isinstance(proposal, dict) or set(proposal) != {"basis", "reason"}
                or proposal["basis"] != SCHEDULE_REVIEW_BASIS or not _nonempty(proposal["reason"])
                or not _native_meeting_schedule_evidence(target, fields, evidence, capture, venue_withheld=venue_withheld)):
            raise ValueError("schedule review needs the exact native event, source and published schedule")
    for key, value in fields.items():
        proof = evidence[key]
        if not isinstance(proof, dict):
            raise ValueError("field evidence must be an object")
        if strict_date_types and key == "publication_date" and proof.get("date_kind") != "published":
            raise ValueError("publication date evidence must identify a published date")
        excerpt = proof.get("excerpt")
        if not _nonempty(excerpt) or excerpt not in text or proof.get("value") != value or not _nonempty(proof.get("record_context")) or proof["record_context"] not in text:
            raise ValueError("public field lacks literal record-specific capture evidence: " + key)
        if actual_session:
            # The common source sentence supports the bounded set of normalized public fields.
            if not proof["record_context"].startswith(fields["raw_date"] + "，政府间气候变化专门委员会（IPCC）") or excerpt not in proof["record_context"]:
                raise ValueError("public IPCC fields must cite the same participant report sentence")
            continue
        if key == "activity_dates" and activity_dates_only:
            from .owner_dates import validate_activity_dates
            validate_activity_dates(value, entry)
        elif (linked_version and key in {"start_date", "date_precision"}
                or relative_deadline and key in {"deadline_date", "date_precision"}):
            continue  # The two-source date proof is checked below.
        elif consultation_year_end and key in {"deadline_date", "date_precision", "event_type", "deadline_type"}:
            continue  # The literal fields share the deadline proof checked below.
        elif key in {"start_date", "end_date", "date_precision", "deadline_date", "publication_date", "updated_date", "revision_date"}:
            scalar_date = key in {"publication_date", "deadline_date", "updated_date", "revision_date"}
            if strict_ranges and date_only and scalar_date:
                # Check the literal before ordinal normalization can hide an invalid end.
                if _dates(excerpt, strict=True)["end_date"] is not None:
                    raise ValueError("public date exceeds explicit source precision: " + key)
            date_text = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", excerpt, flags=re.I) if date_only else excerpt
            if date_only:
                date_text = re.sub(r"(?<=\d)\s+of\s+", " ", date_text, flags=re.I).replace(",", "")
                date_text = re.sub(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.(?=\s)",
                    lambda match: "Sep" if match[1].casefold() == "sept" else match[1], date_text, flags=re.I)
                date_format = proof.get("date_format")
                if date_format is not None and date_format not in {"MM/DD/YYYY", "DD/MM/YYYY"}:
                    raise ValueError("unsupported explicit date-only date_format")
                if "/" in date_text:
                    from datetime import datetime
                    if re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", date_text) and date_format is None:
                        pattern = "%Y/%m/%d"
                    elif re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", date_text) and date_format:
                        pattern = "%m/%d/%Y" if date_format == "MM/DD/YYYY" else "%d/%m/%Y"
                    else:
                        raise ValueError("slash publication date requires an explicit matching date_format")
                    date_text = datetime.strptime(date_text, pattern).date().isoformat()
                elif date_format is not None:
                    raise ValueError("explicit date_format differs from literal publication date")
            dates = _dates(date_text, strict=strict_ranges)
            normalization = proof.get("date_normalization") if date_only else None
            if normalization == "month_midpoint":
                if (dates["date_precision"] != "month" or dates["end_date"] is not None
                        or proof.get("source_date_precision") != "month"):
                    raise ValueError("month midpoint requires a month-precision source")
                expected = dates["start_date"] + "-15"
            elif normalization is not None or publication_date_only and proof.get("source_date_precision") is not None:
                raise ValueError("unsupported publication date normalization")
            else:
                expected = dates["start_date"] if key in {"deadline_date", "publication_date", "updated_date", "revision_date"} else dates[key]
            invalid_precision = dates["date_precision"] == "unknown" or (
                scalar_date
                and (strict_ranges and dates["end_date"] is not None
                    or dates["date_precision"] != ("month" if normalization == "month_midpoint" else "day")))
            if value != expected or invalid_precision:
                raise ValueError("public date exceeds explicit source precision: " + key)
        elif key == "summary":
            if not _nonempty(value) or proof.get("support") != "complete":
                raise ValueError("public summary needs complete semantic support for independent review")
        elif key in calendar_action_labels or pdf_key_date and key in {"event_type", "deadline_type"}:
            continue
        elif review_schedule and key in {"event_type", "status"}:
            continue
        elif not _nonempty(value) or value.casefold() not in excerpt.casefold():
            raise ValueError("public text must be an exact source excerpt: " + key)
    if consultation_year_end:
        _pdf_consultation_year_end(target, fields, evidence, capture)
    deadline_derivation = _pdf_cma_deadline_derivation(target, entry, fields, evidence) if relative_deadline else None
    if calendar_action and fields:
        from climate_monitor.edition6_calendar_actions import validate_owner_action

        validate_owner_action(calendar_action, fields, evidence, capture)
    if fields:
        if kind == "articles" and not date_only:
            if not fields.get("title") or not fields.get("summary") or evidence["summary"].get("section") != "article_body":
                raise ValueError("article scope needs a useful source-body summary and title")
        elif kind != "articles" and (not fields.get("name") or not fields.get("date_precision") or not (fields.get("start_date") or fields.get("deadline_date"))):
            raise ValueError("meeting scope needs explicit identity and dates")
        if kind == "meetings":
            from climate_monitor.meetings import EVENT_TYPES, EVENT_STATUSES, DEADLINE_TYPES
            normalized = (_pdf_key_date_fields(fields, evidence, text, linked_version=linked_version,
                deadline_derivation=deadline_derivation) if pdf_key_date else set())
            for key, allowed_values in (("event_type", EVENT_TYPES), ("status", EVENT_STATUSES), ("deadline_type", DEADLINE_TYPES)):
                if key not in normalized and key not in calendar_action_labels and fields.get(key) is not None and fields[key] not in allowed_values:
                    raise ValueError("unsupported normalized meeting value: " + key)
            if target["entity_kind"] == "meeting" and not all(fields.get(key) for key in ("event_type", "status")):
                raise ValueError("native meeting scope needs supported event_type and status")
            if fields.get("start_date") and not linked_version and not actual_session:
                dates = _dates(evidence["start_date"]["excerpt"], strict=strict_ranges)
                if fields.get("end_date") != dates["end_date"] or fields.get("date_precision") != dates["date_precision"]:
                    raise ValueError("public meeting interval must retain the explicit source bounds")
    excluded = sorted(key for key, value in target["fields"].items() if value is not None and value != "" and key != "source_document_sha256" and fields.get(key) != value)
    if date_only:
        excluded = []
    if entry.get("excluded_fields") != excluded:
        raise ValueError("excluded original fields must be complete and exact")
    if deadline_derivation:
        fields = {**fields, "deadline_derivation": deadline_derivation}
    if review_schedule or review_overview:
        scope = "schedule_review_required" if review_schedule else "overview_review_required"
        return {"public_fields": fields, "original_verification_status": original, "excluded_fields": excluded,
            "verification_status": "unchecked", scope: True}
    return {"public_fields": fields, "original_verification_status": original, "excluded_fields": excluded,
        **({"actual_session": actual_session} if actual_session else {}),
        "verification_status": "verified" if fields else "conflict" if original == "conflict" else "unchecked"}


def validate_manifest(manifest, *, require_current_taxonomy=True, strict_date_types=False, strict_ranges=None):
    if strict_ranges is None:
        strict_ranges = strict_date_types
    from .identity import SCOPE as IDENTITY_SCOPE, _validate as validate_identity_manifest
    if isinstance(manifest, dict) and manifest.get("schema_version") == IDENTITY_SCOPE:
        return validate_identity_manifest(manifest)
    from .owner_dates import DATE_CHECK_VERSION, validate_date_manifest
    if not isinstance(manifest, dict) or not isinstance(manifest.get("plan"), dict):
        raise ValueError("owner check and plan must be objects")
    if not all(_nonempty(manifest["plan"].get(key)) for key in ("entity_kind", "entity_id")):
        raise ValueError("owner plan entity_kind and entity_id must be nonempty strings")
    if manifest.get("schema_version") == DATE_CHECK_VERSION:
        return validate_date_manifest(manifest, strict_ranges=strict_ranges)
    if "collection_archive" in manifest:
        raise ValueError("collection archive requires its own PDF article date check")
    version = manifest.get("schema_version")
    if version not in {CHECK_VERSION, EDITORIAL_CHECK_VERSION} or manifest["plan"].get("schema_version") != PLAN_VERSION:
        raise ValueError("unsupported owner-agent check format")
    taxonomy = manifest.get("taxonomy") if version == EDITORIAL_CHECK_VERSION else None
    if version == EDITORIAL_CHECK_VERSION:
        if manifest["plan"].get("entity_kind") not in {"article", "pdf_article"} or not isinstance(taxonomy, dict):
            raise ValueError("editorial metadata checks require an article and frozen taxonomy")
        from climate_monitor.taxonomy import frozen_article_taxonomy, load_article_taxonomy
        frozen = frozen_article_taxonomy(taxonomy)
        if require_current_taxonomy:
            current = load_article_taxonomy()
            if (frozen.taxonomy_id, frozen.sha256) != (current.taxonomy_id, current.sha256):
                raise ValueError("new editorial metadata must use the current article taxonomy")
    _actor(manifest["actor"])
    for key in ("authorization_reference", "audit_reference"):
        if not _nonempty(manifest.get(key)):
            raise ValueError("owner authorization and audit references are required")
    if not isinstance(manifest.get("checked_at"), str):
        raise ValueError("owner checked_at must be a timestamp string")
    timestamp(manifest["checked_at"])
    entries = manifest["observations"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("owner check observations must be nonempty")
    targets = manifest["plan"]["targets"]
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("target"), dict):
            raise ValueError("owner observation and target must be objects")
        target = entry["target"]
        key = (target["occurrence_id"], target["source_url"])
        if target not in targets or key in seen:
            raise ValueError("owner check contains a duplicate or unplanned target")
        seen.add(key)
        if is_overview(entry) and version != EDITORIAL_CHECK_VERSION:
            raise ValueError("official Overview needs the v2 Article editorial scope")
        validate_observation(target, entry, strict_date_types=strict_date_types, strict_ranges=strict_ranges)
        if version == EDITORIAL_CHECK_VERSION:
            _validate_editorial_metadata(entry.get("editorial_metadata"), taxonomy_identity=taxonomy,
                public_fields=entry["public_fields"], capture=entry["capture"])
            if "editorial_metadata" not in entry:
                raise ValueError("v2 observation must explicitly include editorial_metadata or null")
        if timestamp(entry["capture"]["captured_at"]) > timestamp(manifest["checked_at"]):
            raise ValueError("source capture is later than its check")
        source_identity = entry.get("source_identity")
        if isinstance(source_identity, dict) and source_identity.get("kind") == IPCC_RESUMPTION:
            for role in ("original_capture", "schedule_capture"):
                if timestamp(source_identity[role]["captured_at"]) > timestamp(manifest["checked_at"]):
                    raise ValueError("resumed IPCC session supporting capture is later than its check")
    validate_overview_pairs(entries)


def _owner_database_fingerprint(database):
    if sidecars := _sqlite_sidecars(database):
        raise RegistryInputError(
            "registry has SQLite sidecar files; reconcile before taking an exact SHA-256: "
            + ", ".join(path.name for path in sidecars)
        )
    return _file_sha256(database)


@contextmanager
def _transaction(database, queue_dir, apply, *, expected_database_sha256=None, receipt=None):
    """Use the same intake-writer ownership as projection activation."""
    committing = False
    try:
        with (transaction_lock(Path(queue_dir), "intake-writer") if apply else nullcontext()), (
            _exclusive_database_lock(database) if apply else nullcontext()
        ):
            if expected_database_sha256 is not None and _owner_database_fingerprint(database) != expected_database_sha256:
                raise RegistryLockError("registry does not match the expected SHA-256 for owner ingest")
            with closing(sqlite3.connect(database if apply else f"{database.as_uri()}?mode=ro", uri=not apply)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys=ON")
                require_publication_migration(connection)
                connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
                with connection:
                    yield connection
                    if apply:
                        from .display import refresh_display
                        refresh_display(connection)
                        committing = True
            if expected_database_sha256 is not None:
                receipt["committed_database_sha256"] = _owner_database_fingerprint(database)
    except Exception as exc:
        if expected_database_sha256 is not None and committing:
            raise RegistryBuildError(
                "owner ingest may have committed; verify its exact runs, attempts and latest candidates "
                f"before retrying: {exc}"
            ) from exc
        raise


def _backup(connection, database, backup_dir):
    root = Path(backup_dir); root.mkdir(parents=True, exist_ok=True)
    # A separate read handle can back up while this writer holds BEGIN IMMEDIATE.
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source:
        target = root / _backup_name(database)
        _backup_connection(source, target)
    return str(target)


def _ingest_one(connection, database, manifest, apply):
    from .identity import SCOPE as IDENTITY_SCOPE, ingest_identity_check
    if manifest["schema_version"] == IDENTITY_SCOPE:
        return ingest_identity_check(connection, database, manifest, apply)
    from .owner_dates import DATE_CHECK_VERSION, ingest_date_check
    if manifest["schema_version"] == DATE_CHECK_VERSION:
        return ingest_date_check(connection, database, manifest, apply)
    run_id = "owner-check-" + digest(manifest)
    plan = manifest["plan"]
    kind = manifest["observations"][0]["target"]["check_kind"]
    prefix = KINDS[kind]
    schema_version = manifest["schema_version"]
    review_version = EDITORIAL_REVIEW_VERSION if schema_version == EDITORIAL_CHECK_VERSION else REVIEW_VERSION
    repeat = connection.execute(f"SELECT input_json FROM {prefix}_check_runs WHERE run_id=?", (run_id,)).fetchone()
    if repeat:
        if json.loads(repeat[0]).get("owner_manifest") != manifest:
            raise ValueError("owner check repeat differs")
        latest = connection.execute("SELECT latest_candidate_sha256 FROM registry_publication WHERE entity_kind=? AND entity_id=?", (plan["entity_kind"], plan["entity_id"])).fetchone()
        row = connection.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?", (latest[0],)).fetchone()
        current = snapshot_entity(connection, plan["entity_kind"], plan["entity_id"])
        from .identity import retain_approved_identity
        retain_approved_identity(connection,current)
        previous = json.loads(row[0]); previous.pop("derived_display", None); previous.pop("enrichment_scope", None)
        if digest(current) != digest(previous) or not any(value["run_id"] == run_id for value in previous["dependencies"].get(prefix + "_check_runs", [])):
            raise ValueError("owner check repeat has changed live sources or candidate")
        return {"status": "no-op", "run_id": run_id, "candidate_sha256": latest[0]}
    validate_manifest(manifest, strict_date_types=True, strict_ranges=True)
    current = _plan(connection, database, plan["entity_kind"], plan["entity_id"])
    if current != plan:
        raise ValueError("owner check plan is stale; export and reconcile a new live plan")
    if not apply:
        return {"status": "dry_run", "run_id": run_id, "observation_count": len(manifest["observations"])}
    targets = [{k: v for k, v in entry["target"].items() if k != "check_kind"} for entry in manifest["observations"]]
    frozen = {"schema_version": schema_version, "registry_database": str(database), "kind": kind,
        "targets": targets, "owner_manifest": manifest}
    encoded = _json(frozen)
    outcomes = [validate_observation(entry["target"], entry) for entry in manifest["observations"]]
    status = "complete" if all(value["verification_status"] == "verified" for value in outcomes) else "partial"
    connection.execute(f"INSERT INTO {prefix}_check_runs(run_id,input_json,input_sha256,created_at,completed_at,status,item_count,completed_count) VALUES(?,?,?,?,?,?,?,?)",
        (run_id, encoded, hashlib.sha256(encoded.encode()).hexdigest(), manifest["checked_at"], manifest["checked_at"], status, len(targets), len(targets)))
    for target, entry, outcome in zip(targets, manifest["observations"], outcomes):
        packet = {"schema_version": schema_version, **target, **outcome, "checked_at": manifest["checked_at"],
            "access_status": entry["access_status"], "actor": manifest["actor"], "authorization_reference": manifest["authorization_reference"],
            "audit_reference": manifest["audit_reference"], "baseline": plan, "owner_observation": entry}
        if schema_version == EDITORIAL_CHECK_VERSION:
            packet["taxonomy"] = manifest["taxonomy"]
            packet["taxonomy_id"] = manifest["taxonomy"]["taxonomy_id"]
            packet["taxonomy_sha256"] = manifest["taxonomy"]["sha256"]
            packet["editorial_metadata"] = entry["editorial_metadata"]
            packet["editorial_metadata_sha256"] = _editorial_metadata_sha256(entry["editorial_metadata"], manifest["taxonomy"])
        packet["reader"] = {"content_hash": entry["capture"]["sha256"], "final_url": entry["capture"]["final_url"]}
        packet["website_candidate"] = outcome["public_fields"] if prefix == "meeting" and outcome["verification_status"] == "verified" else None
        native = not target["entity_kind"].startswith("pdf_")
        column = "core_article_id" if prefix == "article" else "event_source_id"
        columns = "attempt_id,run_id,occurrence_id,source_url,source_revision_sha256,checked_at,access_status,verification_status,packet_json,packet_sha256"
        values = ["owner-attempt-" + digest([run_id, target]), run_id, None if native else target["occurrence_id"], target["source_url"], target["source_revision_sha256"], manifest["checked_at"], entry["access_status"], outcome["verification_status"], _json(packet), _sha(packet)]
        if native:
            columns += "," + column
            values.append(target["entity_id"] if prefix == "article" else target["occurrence_id"])
        connection.execute(f"INSERT INTO {prefix}_check_attempts({columns}) VALUES({','.join('?' for _ in values)})", values)
    sha = stage_snapshot(connection, snapshot_entity(connection, plan["entity_kind"], plan["entity_id"]))
    return {"status": "staged", "run_id": run_id, "candidate_sha256": sha,
        "review_schema_version": review_version, "fact_publication": "awaiting_independent_owner_review"}

def prepare_owner_checks(database, manifests, *, root, overview_runtime=None):
    """Read-only preflight into complete ready/held/invalid owner manifests."""
    from .item_lifecycle import partition_items, record_items
    database = resolve_database(database)
    if not isinstance(manifests, list) or not manifests or len(manifests) > 100:
        raise RegistryInputError("owner preparation needs 1 to 100 complete manifests")
    valid, invalid = [], []
    keys = [(item["plan"].get("entity_kind"), item["plan"].get("entity_id")) for item in manifests
        if isinstance(item, dict) and isinstance(item.get("plan"), dict)]
    with _transaction(database, root, False) as connection:
        for index, manifest in enumerate(manifests):
            try:
                validate_manifest(manifest, strict_date_types=True, strict_ranges=False)
                if manifest["schema_version"] == EDITORIAL_CHECK_VERSION:
                    verify_archives(manifest, overview_runtime)
                plan = manifest["plan"]
                key = (plan["entity_kind"], plan["entity_id"])
                if Path(plan["registry_database"]).resolve() != database or keys.count(key) != 1:
                    raise ValueError("owner preparation requires unique canonical entities in this Registry")
                from .identity import SCOPE as IDENTITY_SCOPE
                identity_scope = manifest.get("schema_version") == IDENTITY_SCOPE
                if not identity_scope and len({entry["target"]["check_kind"] for entry in manifest["observations"]}) != 1:
                    raise ValueError("one owner check run must use one information kind")
                _ingest_one(connection, database, manifest, False)
                state = plan["participants"][0]["expected_state"] if identity_scope else plan["expected_state"]
                valid.append((index, manifest, state["latest_candidate_sha256"]))
            except (ValueError, KeyError, TypeError, RegistryInputError) as exc:
                plan = manifest.get("plan") if isinstance(manifest, dict) else None
                plan = plan if isinstance(plan, dict) else {}
                identity = {key: plan.get(key) if _nonempty(plan.get(key)) else None for key in ("entity_kind", "entity_id")}
                invalid.append({"index": index, **identity,
                    "classification": "invalid", "reason": str(exc)})
        partition = partition_items(connection, root, [sha for _, manifest, sha in valid if not manifest.get("manual_authorization")],
            require_information=False, invalid_entities=invalid)
    record_items(root, database, [sha for _, _, sha in valid])
    ready = {item["candidate_sha256"] for item in partition["ready"]}
    return {"ready": [manifest for _, manifest, sha in valid if sha in ready or manifest.get("manual_authorization")],
        "held": partition["held"], "invalid": [*invalid, *partition["invalid"]],
        "lifecycle_root": str(Path(root).resolve()), "registry_database": str(database),
        "execution": "not_dispatched"}


def ingest_owner_check(database, manifest, *, queue_dir, backup_dir=None, apply=False,
                       expected_database_sha256=None, overview_runtime=None):
    """One object or a bounded list: preflight all, one backup, atomic writes."""
    try:
        database = resolve_database(database)
        manifests = manifest if isinstance(manifest, list) else [manifest]
        if not manifests or len(manifests) > 100:
            raise ValueError("owner check batch must contain 1 to 100 manifests")
        keys = set()
        for item in manifests:
            validate_manifest(item, strict_date_types=True, strict_ranges=False)
            if item["schema_version"] == EDITORIAL_CHECK_VERSION:
                verify_archives(item, overview_runtime)
            if Path(item["plan"]["registry_database"]).resolve() != database:
                raise ValueError("owner plan belongs to another Registry")
            if item.get("schema_version") != "article_identity_relations.v1" and len({entry["target"]["check_kind"] for entry in item["observations"]}) != 1:
                raise ValueError("one owner check run must use one information kind")
            key = (item["plan"]["entity_kind"], item["plan"]["entity_id"])
            if key in keys:
                raise ValueError("owner batch canonical entities must be unique")
            keys.add(key)
        if apply and backup_dir is None:
            raise ValueError("apply requires a backup directory")
        if expected_database_sha256 is not None:
            if not apply:
                raise ValueError("expected database SHA-256 requires apply")
            if not isinstance(expected_database_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_database_sha256):
                raise ValueError("expected database SHA-256 must contain 64 lowercase hex digits")
        receipt = {}
        with _transaction(database, queue_dir, apply,
                          expected_database_sha256=expected_database_sha256, receipt=receipt) as connection:
            results = [_ingest_one(connection, database, item, False) for item in manifests]
            backup = None
            if apply and any(item["status"] != "no-op" for item in results):
                backup = _backup(connection, database, backup_dir)
                results = [_ingest_one(connection, database, item, True) for item in manifests]
            if isinstance(manifest, list):
                receipt.update(status="staged" if apply else "dry_run", results=results)
            else:
                receipt.update(results[0])
            receipt["backup_path"] = backup
        return receipt
    except (ValueError, KeyError, TypeError, UnicodeError) as exc:
        raise RegistryInputError(str(exc)) from exc




def owner_packet(snapshot, target, row, packet):
    """Validate a frozen owner packet without consulting mutable live observations."""
    expected = {key: value for key, value in target.items() if key not in {"check_kind", "_row", "_native_binding"}}
    if any(packet.get(key) != value for key, value in expected.items()):
        raise ValueError("owner packet source binding differs")
    if any(packet.get(key) != row[key] for key in ("source_revision_sha256", "checked_at", "access_status", "verification_status")):
        raise ValueError("owner attempt columns differ from its packet")
    prefix = KINDS[target["check_kind"]]
    run = next((run for run in snapshot.get("dependencies", {}).get(prefix + "_check_runs", []) if run["run_id"] == row["run_id"]), None)
    if not run or hashlib.sha256(run["input_json"].encode()).hexdigest() != run["input_sha256"] or run["status"] not in {"complete", "partial"} or not run.get("completed_at"):
        raise ValueError("owner check run is incomplete")
    frozen = json.loads(run["input_json"])
    manifest = frozen["owner_manifest"]
    validate_manifest(manifest, require_current_taxonomy=False)
    frozen_targets = [{key: value for key, value in entry["target"].items() if key != "check_kind"} for entry in manifest["observations"]]
    if frozen.get("targets") != frozen_targets or run["created_at"] != manifest["checked_at"]:
        raise ValueError("owner frozen run targets differ")
    version = manifest["schema_version"]
    if (frozen.get("schema_version") != version or packet.get("schema_version") != version
            or frozen.get("registry_database") != manifest["plan"]["registry_database"]
            or row["run_id"] != "owner-check-" + digest(manifest) or frozen.get("kind") != target["check_kind"]
            or run["item_count"] != len(manifest["observations"]) or run["completed_count"] != run["item_count"]):
        raise ValueError("owner run identity differs")
    entry = packet["owner_observation"]
    bound = dict(expected, check_kind=target["check_kind"])
    if entry not in manifest["observations"] or entry["target"] != bound or packet["baseline"] != manifest["plan"] or snapshot.get("information_targets") != manifest["plan"]["targets"]:
        raise ValueError("owner frozen plan differs")
    outcome = validate_observation(bound, entry)
    if version == EDITORIAL_CHECK_VERSION:
        metadata = _validate_editorial_metadata(entry["editorial_metadata"], taxonomy_identity=manifest["taxonomy"],
            public_fields=entry["public_fields"], capture=entry["capture"])
        metadata_sha = _editorial_metadata_sha256(metadata, manifest["taxonomy"])
        if packet.get("taxonomy") != manifest["taxonomy"] or packet.get("editorial_metadata") != metadata or packet.get("editorial_metadata_sha256") != metadata_sha:
            raise ValueError("owner editorial metadata packet differs from its frozen scope")
        outcome = {**outcome, "editorial_metadata": metadata, "editorial_metadata_sha256": metadata_sha,
            "taxonomy_id": manifest["taxonomy"]["taxonomy_id"], "taxonomy_sha256": manifest["taxonomy"]["sha256"]}
    if any(packet.get(key) != value for key, value in outcome.items()) or any(packet.get(key) != manifest[key] for key in ("actor", "authorization_reference", "audit_reference", "checked_at")) or packet["access_status"] != entry["access_status"]:
        raise ValueError("owner packet conclusion differs")
    return outcome


def public_owner_verification(snapshot, target, row, packet, reviews, *, legacy_date_projection=False):
    outcome = owner_packet(snapshot, target, row, packet)
    schedule_review_required = outcome.pop("schedule_review_required", False)
    overview_review_required = outcome.pop("overview_review_required", False)
    scoped_review = schedule_review_required or overview_review_required
    candidate = snapshot.get("_approved_candidate_sha256") or digest(snapshot)
    capture = packet["owner_observation"]["capture"]
    version = packet["schema_version"]
    review_version = EDITORIAL_REVIEW_VERSION if version == EDITORIAL_CHECK_VERSION else REVIEW_VERSION
    verification = {**outcome, "verification_basis": version, "actor": packet["actor"],
        "checked_at": row["checked_at"], "source_url": target["source_url"], "final_url": capture["final_url"],
        "capture_sha256": capture["sha256"]}
    identity = packet["owner_observation"].get("source_identity")
    if isinstance(identity, dict) and identity.get("kind") == "official_version_link":
        origin = identity["origin_capture"]
        verification["official_version_origin"] = {"landing_url": origin["final_url"], "sha256": origin["sha256"]}
    if overview_review_required:
        verification["source_representation"] = {
            "kind": "official_report_overview", "report_number": identity["report_number"],
            "directory_source_sha256": identity["directory_handoff"]["artifacts"][0]["sha256"],
            "attachment_source_sha256": identity["attachment_handoff"]["artifacts"][0]["sha256"],
        }
    if version == EDITORIAL_CHECK_VERSION:
        metadata = packet["editorial_metadata"]
        public_metadata = None if metadata is None else {"categories": list(metadata["categories"]), "keywords": list(metadata["keywords"])}
        verification.update(editorial_metadata=public_metadata,
            editorial_metadata_sha256=packet["editorial_metadata_sha256"], taxonomy_id=packet["taxonomy_id"],
            taxonomy_sha256=packet["taxonomy_sha256"],
            public_fields_sha256=packet["editorial_metadata"]["public_fields_sha256"] if metadata else digest(outcome["public_fields"]))
    if outcome["public_fields"].get("publication_date"):
        verification["publication_date_evidence"] = {"text": packet["owner_observation"]["field_evidence"]["publication_date"]["excerpt"],
            "source_url": target["source_url"], "date_kind": "publication_date"}
    from .enrichment_contract import reviewed_content_receipt
    content_review = reviewed_content_receipt(snapshot, reviews)
    if content_review is not None and not scoped_review:
        if outcome["verification_status"] != "verified":
            return "owner_public_scope_unsupported", None
        source_reviewer = content_review.get("source_reviewer", content_review["reviewer"])
        if any(source_reviewer[key] == packet["actor"][key] for key in ("id", "task_id")):
            return "owner_independent_review_missing", verification
        verified = {**verification, **content_review}
        if content_review.get("source_review"):
            verified.update(content_approval={key: content_review[key] for key in
                ("candidate_sha256", "enrichment_contract_sha256", "scope", "review_id", "reviewer")},
                **content_review["source_review"])
        return None, verified
    for review in reviews:
        receipt = json.loads(review["receipt_json"])
        accepted_versions = {review_version}
        if version == CHECK_VERSION:
            accepted_versions.add(EDITORIAL_REVIEW_VERSION)
        if (receipt.get("schema_version") in accepted_versions and review.get("status") == "pass" and review.get("candidate_sha256") == candidate
                and review.get("review_id") == digest([candidate, "pass", receipt])):
            validate_review(snapshot, receipt)
            if outcome["verification_status"] != "verified" and not scoped_review:
                return "owner_public_scope_unsupported", None
            verified = {**verification, "reviewer": receipt["actor"], "review_id": review["review_id"]}
            if scoped_review:
                verified["verification_status"] = "verified"
            if legacy_date_projection and "publication_date_evidence" in verified:
                # Historical occurrence_json hashes include this nested insertion order.
                proof = verified.pop("publication_date_evidence")
                verified["publication_date_evidence"] = proof
            return None, verified
    return "owner_independent_review_missing", verification


def review_bindings(snapshot):
    from .verification import frozen_targets
    from .information_checks import attempt_identity, verified_packet_from_attempt
    values = []
    scopes = {}
    for target in frozen_targets(snapshot):
        prefix = KINDS[target["check_kind"]]
        rows = [row for row in snapshot["tables"].get(prefix + "_check_attempts", []) if attempt_identity(row, prefix) == target["occurrence_id"] and row["source_url"] == target["source_url"]]
        row = max(rows, key=lambda row: (row["checked_at"], row["attempt_id"]), default=None)
        if row is None:
            continue
        packet = verified_packet_from_attempt(row)
        if packet.get("schema_version") not in {CHECK_VERSION, EDITORIAL_CHECK_VERSION}:
            continue
        outcome = owner_packet(snapshot, target, row, packet)
        editorial_metadata = packet.get("editorial_metadata") if packet.get("schema_version") == EDITORIAL_CHECK_VERSION else None
        if outcome["public_fields"] or editorial_metadata is not None:
            scope = {"public_fields": outcome["public_fields"], "editorial_metadata": editorial_metadata}
            previous = scopes.setdefault(target["occurrence_id"], scope)
            if previous != scope:
                raise ValueError("owner sources disagree on the public or editorial scope of one observation")
        binding = {"attempt_id": row["attempt_id"], "packet_sha256": row["packet_sha256"], "capture_sha256": packet["owner_observation"]["capture"]["sha256"],
            "public_fields_sha256": digest(packet["public_fields"]), "actor": packet["actor"]}
        for scope in ("schedule_review_required", "overview_review_required"):
            if outcome.get(scope):
                binding[scope] = True
        if packet["schema_version"] == EDITORIAL_CHECK_VERSION:
            binding.update(check_schema_version=EDITORIAL_CHECK_VERSION,
                editorial_metadata_sha256=packet["editorial_metadata_sha256"])
        values.append(binding)
    return sorted(values, key=digest)


def owner_information_ready(snapshot):
    """Scoped owner completion does not invent terminal checks for other targets."""
    try:
        if not any(any(version in row.get("packet_json", "") for version in (CHECK_VERSION, EDITORIAL_CHECK_VERSION)) for prefix in ("article", "meeting")
                for row in snapshot.get("tables", {}).get(prefix + "_check_attempts", [])):
            return False
        return bool(review_bindings(snapshot))
    except (ValueError, KeyError, TypeError):
        return False


def public_check_state(kind, verification):
    """Public derived state contains no capture body, original claims or run input."""
    fields = verification["public_fields"]
    candidate = dict(fields) if kind == "meetings" else None
    if candidate and candidate.get("event_timezone"):
        candidate["timezone"] = candidate["event_timezone"]
    return {"verification_status": "verified", "access_status": "accessible", "collection_status": "collected",
        "checked_at": verification["checked_at"], "collected_candidate": candidate, "canonical_event_id": None,
        "checks": [{"source_url": verification["source_url"], "final_url": verification["final_url"],
            "verification_status": "verified", "access_status": "accessible", "checked_at": verification["checked_at"],
            "website_candidate": candidate, "verification_basis": verification.get("verification_basis", CHECK_VERSION)}]}


def owner_review_template(database, candidate_sha256):
    database = resolve_database(database)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?", (candidate_sha256,)).fetchone()
        if row is None or digest(json.loads(row[0])) != candidate_sha256:
            raise RegistryInputError("owner review candidate not found or hash differs")
        from .identity import OVERLAY as IDENTITY, is_identity_scope, review_template as identity_review_template
        if is_identity_scope(json.loads(row[0])):
            return identity_review_template(json.loads(row[0]))
        from .owner_dates import OVERLAY, date_review_template
        if OVERLAY in json.loads(row[0]):
            return date_review_template(json.loads(row[0]))
        bindings = review_bindings(json.loads(row[0]))
        from .enrichment_contract import review_projection
        contract = review_projection(json.loads(row[0]))
    version = EDITORIAL_REVIEW_VERSION if any(binding.get("check_schema_version") == EDITORIAL_CHECK_VERSION for binding in bindings) else REVIEW_VERSION
    result = {"schema_version": version, "candidate_sha256": candidate_sha256, "source_checks": bindings,
        "actor": {"id": "", "task_id": ""}, "authorization_reference": "", "audit_reference": "",
        "reviewed_at": "", "decision": "", "reason": ""}
    if version == EDITORIAL_REVIEW_VERSION:
        result["review_scope"] = "source_fields_and_article_editorial_metadata"
    if attempts := [binding["attempt_id"] for binding in bindings if binding.get("schedule_review_required")]:
        result["schedule_reviews"] = {attempt: {"same_event": "", "schedule_supported": "", "reason": ""} for attempt in attempts}
    if attempts := [binding["attempt_id"] for binding in bindings if binding.get("overview_review_required")]:
        result["overview_reviews"] = {
            attempt: {"same_work": "", "overview_scope_supported": "", "reason": ""} for attempt in attempts}
    result["enrichment_contract"] = contract
    return result


def validate_review(snapshot, receipt):
    from .identity import OVERLAY as IDENTITY, is_identity_scope, validate_review as validate_identity_review
    if is_identity_scope(snapshot):
        return validate_identity_review(snapshot, receipt)
    from .owner_dates import OVERLAY, validate_date_review
    if OVERLAY in snapshot:
        return validate_date_review(snapshot, receipt)
    if not isinstance(receipt, dict):
        raise ValueError("owner independent review must be an object")
    from .enrichment_contract import inherited_content_scope
    if snapshot.get("enrichment_scope") and not inherited_content_scope(snapshot):
        raise ValueError("owner v1/v2 receipt cannot approve complete content update scope")
    if inherited_content_scope(snapshot) and not snapshot["enrichment_scope"]["operation_scope"].startswith("owner_source_fields."):
        raise ValueError("owner review cannot approve another inherited operation scope")
    version = receipt.get("schema_version")
    if version not in {REVIEW_VERSION, EDITORIAL_REVIEW_VERSION} or receipt.get("candidate_sha256") != (snapshot.get("_approved_candidate_sha256") or digest(snapshot)) or receipt.get("decision") != "pass":
        raise ValueError("owner review must pass the exact new candidate")
    bindings = review_bindings(snapshot)
    has_editorial = any(binding.get("check_schema_version") == EDITORIAL_CHECK_VERSION for binding in bindings)
    if (version == EDITORIAL_REVIEW_VERSION) != has_editorial:
        raise ValueError("review schema does not match selected owner evidence scope")
    if version == EDITORIAL_REVIEW_VERSION and receipt.get("review_scope") != "source_fields_and_article_editorial_metadata":
        raise ValueError("v2 review must explicitly cover editorial metadata")
    _actor(receipt["actor"])
    timestamp(receipt["reviewed_at"])
    if not all(_nonempty(receipt.get(key)) for key in ("authorization_reference", "audit_reference", "reason")):
        raise ValueError("owner independent review references and reason are required")
    if not bindings or receipt.get("source_checks") != bindings or any(receipt["actor"][key] == binding["actor"][key] for binding in bindings for key in ("id", "task_id")):
        raise ValueError("independent reviewer and exact evidence bindings are required")
    schedule_attempts = {binding["attempt_id"] for binding in bindings if binding.get("schedule_review_required")}
    if schedule_attempts:
        judgments = receipt.get("schedule_reviews")
        if (not isinstance(judgments, dict) or set(judgments) != schedule_attempts
                or any(not isinstance(judgment, dict) or set(judgment) != {"same_event", "schedule_supported", "reason"}
                    or judgment["same_event"] != "confirmed" or judgment["schedule_supported"] != "confirmed"
                    or not _nonempty(judgment["reason"]) for judgment in judgments.values())):
            raise ValueError("independent review must confirm the same event and its supported published schedule")
    overview_attempts = {binding["attempt_id"] for binding in bindings if binding.get("overview_review_required")}
    if overview_attempts:
        judgments = receipt.get("overview_reviews")
        if (not isinstance(judgments, dict) or set(judgments) != overview_attempts
                or any(not isinstance(judgment, dict) or set(judgment) != {"same_work", "overview_scope_supported", "reason"}
                    or judgment["same_work"] != "confirmed" or judgment["overview_scope_supported"] != "confirmed"
                    or not _nonempty(judgment["reason"]) for judgment in judgments.values())):
            raise ValueError("independent review must confirm the same official report and supported Overview scope")
    if any(timestamp(receipt["reviewed_at"]) < timestamp(row["checked_at"]) for prefix in ("article", "meeting")
            for row in snapshot["tables"].get(prefix + "_check_attempts", []) if row["attempt_id"] in {item["attempt_id"] for item in bindings}):
        raise ValueError("independent review predates its source check")


def _approve_one(connection, database, receipt, apply):
    from .publication import _approve
    from .verification import evaluate_snapshot
    sha = receipt["candidate_sha256"]
    row = connection.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?", (sha,)).fetchone()
    if row is None:
        raise ValueError("owner review candidate does not exist")
    snapshot = json.loads(row[0])
    if digest(snapshot) != sha:
        raise ValueError("candidate hash differs")
    from .identity import OVERLAY as IDENTITY, is_identity_scope, _current as current_identity, validate_review as validate_identity_review
    if is_identity_scope(snapshot):
        validate_identity_review(snapshot, receipt)
        review_id = digest([sha, "pass", receipt])
        repeat = connection.execute("SELECT 1 FROM registry_reviews WHERE review_id=?", (review_id,)).fetchone()
        current_identity(connection, snapshot, allow_published=bool(repeat))
        if repeat:
            return {"status": "no-op", "review_id": review_id, "candidate_sha256": sha}
        if not apply:
            return {"status": "dry_run", "review_id": review_id}
        _approve(connection, sha, receipt)
        return {"status": "approved", "review_id": review_id, "candidate_sha256": sha}
    from .owner_dates import OVERLAY, approve_date_check
    if OVERLAY in snapshot:
        return approve_date_check(connection, database, snapshot, receipt, apply)
    validate_review(snapshot, receipt)
    plan = _plan(connection, database, snapshot["entity_kind"], snapshot["entity_id"])
    if plan["expected_state"]["latest_candidate_sha256"] != sha:
        raise ValueError("owner review is stale")
    repeat = connection.execute("SELECT 1 FROM registry_reviews WHERE review_id=?", (digest([sha, "pass", receipt]),)).fetchone()
    for prefix in ("article", "meeting"):
        for row in snapshot["tables"].get(prefix + "_check_attempts", []):
            packet = json.loads(row["packet_json"])
            if packet.get("schema_version") in {CHECK_VERSION, EDITORIAL_CHECK_VERSION} and row["attempt_id"] in {item["attempt_id"] for item in receipt["source_checks"]}:
                validate_observation(packet["owner_observation"]["target"], packet["owner_observation"], strict_date_types=True, strict_ranges=not repeat)
                baseline = packet["baseline"]["expected_state"]
                if plan["expected_state"]["is_visible"] != baseline["is_visible"] or (not repeat and plan["expected_state"]["published_candidate_sha256"] != baseline["published_candidate_sha256"]):
                    raise ValueError("owner review publication or visibility binding changed")
    # A new live write cannot be hidden by a still-current latest pointer.
    current = snapshot_entity(connection, snapshot["entity_kind"], snapshot["entity_id"])
    from .identity import retain_approved_identity
    retain_approved_identity(connection,current)
    candidate = dict(snapshot); candidate.pop("derived_display", None); candidate.pop("enrichment_scope", None)
    if digest(current) != digest(candidate):
        raise ValueError("owner review live source changed; stage and review again")
    review_id = digest([sha, "pass", receipt])
    proof = {"review_id": review_id, "candidate_sha256": sha, "status": "pass", "receipt_json": _json(receipt)}
    from .enrichment_contract import approval_context
    if not evaluate_snapshot(snapshot, reviews=approval_context(connection, snapshot, [proof]))["eligible"]:
        raise ValueError("owner review has no eligible supported public scope")
    existing = connection.execute("SELECT 1 FROM registry_reviews WHERE review_id=?", (review_id,)).fetchone()
    if existing:
        return {"status": "no-op", "review_id": review_id}
    if not apply:
        return {"status": "dry_run", "review_id": review_id}
    _approve(connection, sha, receipt)
    return {"status": "approved", "review_id": review_id, "candidate_sha256": sha}


def _require_owner_lifecycle(connection, database, receipts, lifecycle_root):
    from .item_lifecycle import _load, _snapshot, _key, _reference, partition_items
    from .owner_dates import OVERLAY
    ordinary = {}
    for receipt in receipts:
        sha = receipt["candidate_sha256"]
        snapshot = _snapshot(connection, sha)
        if not snapshot.get(OVERLAY, {}).get("manifest", {}).get("manual_authorization"):
            ordinary[sha] = snapshot
    if not ordinary:
        return  # G1 validates its exact human instruction and inherited non-date scope.
    if lifecycle_root is None:
        raise ValueError("owner approval requires an explicit lifecycle_root")
    root = Path(lifecycle_root).resolve()
    state = _load(root, database, require_existing=True)
    for sha, snapshot in ordinary.items():
        # Ingest creates a new SHA; preparation registered this check's exact input.
        references = {sha}
        if "identity_correction" in snapshot:
            references.add(snapshot["identity_correction"]["manifest"]["plan"]["participants"][0]["expected_state"]["latest_candidate_sha256"])
        elif OVERLAY in snapshot:
            references.add(snapshot[OVERLAY]["manifest"]["plan"]["expected_state"]["latest_candidate_sha256"])
        else:
            attempts = {binding["attempt_id"] for binding in review_bindings(snapshot)}
            for prefix in ("article", "meeting"):
                for row in snapshot["tables"].get(prefix + "_check_attempts", []):
                    if row["attempt_id"] in attempts:
                        references.add(json.loads(row["packet_json"])["baseline"]["expected_state"]["latest_candidate_sha256"])
        retained = state["items"].get(_key(database, snapshot["entity_kind"], snapshot["entity_id"]), {}).get("candidates", {})
        if not any(reference in retained and retained[reference]["bindings"] == _reference(_snapshot(connection, reference))
                for reference in references):
            raise ValueError("selected exact owner candidate/input scope is absent from lifecycle state")
    partition = partition_items(connection, root, ordinary, require_information=False)
    held = [item for item in partition["held"] if item.get("reason") != "date_scope_uses_existing_owner_date_writer"]
    if held or partition["invalid"]:
        raise ValueError("selected complete owner scope or required dependency is held or invalid")


def approve_owner_check(database, receipt, *, queue_dir, lifecycle_root=None, backup_dir=None, apply=False):
    try:
        database = resolve_database(database)
        receipts = receipt if isinstance(receipt, list) else [receipt]
        if not receipts or len(receipts) > 100 or len({item["candidate_sha256"] for item in receipts}) != len(receipts):
            raise ValueError("owner review batch must contain 1 to 100 unique candidates")
        if apply and backup_dir is None:
            raise ValueError("apply requires a backup directory")
        with _transaction(database, queue_dir, apply) as connection:
            _require_owner_lifecycle(connection, database, receipts, lifecycle_root)
            results = [_approve_one(connection, database, item, False) for item in receipts]
            backup = None
            if apply and any(item["status"] != "no-op" for item in results):
                backup = _backup(connection, database, backup_dir)
                results = [_approve_one(connection, database, item, True) for item in receipts]
            if isinstance(receipt, list):
                return {"status": "approved" if apply else "dry_run", "results": results, "backup_path": backup}
            return {**results[0], "backup_path": backup}
    except (ValueError, KeyError, TypeError, OSError, UnicodeError) as exc:
        raise RegistryInputError(str(exc)) from exc
