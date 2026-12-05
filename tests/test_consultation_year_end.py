import base64
from copy import deepcopy
import hashlib
import sqlite3

import pytest

from climate_registry.errors import RegistryInputError
from climate_registry.owner_checks import approve_owner_check, ingest_owner_check, validate_observation
from climate_registry.publication import public_wiki_pages
from test_owner_checks import _manifest, _review
from test_verified_publication import DOC, _database, _pdf_pair, _reader


NAME = "Transition Data Framework"
URL = "https://example.org/transition-consultation"
DAY = "Access the consultation questionnaire until 31 December"
YEAR = "The consultation will remain open until the end of 2026."
BODY = "\n".join((
    "Have your say", f"The Climate Office is inviting feedback on the {NAME} as part of its review.",
    DAY, "What is being reviewed?", "The consultation covers how the framework is used in practice.",
    "Who should participate in the consultation?", "All framework users can respond.",
    "Timeline", YEAR, f"The feedback will inform the further development of the {NAME} and supporting resources.",
    "Following the consultation, findings will be published in Q1 2027.",
))


@pytest.fixture
def consultation(tmp_path):
    database = _database(tmp_path)
    _pdf_pair(database, target_extra={"name": NAME, "source_urls": [URL]})
    fields = {"name": NAME, "event_type": "deadline", "deadline_type": "consultation",
              "deadline_date": "2026-12-31", "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
                         fields=fields, body=BODY)
    entry = manifest["observations"][0]
    for key in fields.keys() - {"name"}:
        entry["field_evidence"][key].update(excerpt=DAY, record_context=YEAR)
    entry["field_evidence"]["deadline_date"]["date_basis"] = "same_consultation_year_end"
    return database, manifest


def test_consultation_year_end_keeps_both_literals_through_approval(consultation, tmp_path):
    database, manifest = consultation
    queue, backups = tmp_path / "queue", tmp_path / "backups"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with sqlite3.connect(database) as db:
        observations = db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall()
    assert ingest_owner_check(database, manifest, queue_dir=queue)["status"] == "dry_run"
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    staged = ingest_owner_check(database, manifest, queue_dir=queue, backup_dir=backups, apply=True,
                                expected_database_sha256=before)
    reader = _reader(database, tmp_path)
    assert not reader.pdf_report(DOC)["calendar_items"]
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    assert approve_owner_check(database, receipt, lifecycle_root=tmp_path / "runs", queue_dir=queue,
                               backup_dir=backups, apply=True)["status"] == "approved"
    meeting, = reader.meetings_all(base_date="2026-12-31")
    assert (meeting["name"], meeting["deadline_date"], meeting["date_precision"], meeting["source_urls"]) == (
        NAME, "2026-12-31", "day", [URL])
    assert meeting.get("raw_time_text") is None and meeting.get("event_timezone") is None
    assert not reader.meetings_all(base_date="2027-01-01")
    report_item, = reader.pdf_report(DOC)["calendar_items"]
    assert report_item["deadline_date"] == "2026-12-31"
    assert "Deadline: 2026-12-31" in public_wiki_pages(database, reader=reader)["registry-meetings.md"]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall() == observations


@pytest.mark.parametrize("before,after", [
    ("until 31 December", "until 30 December"),
    ("end of 2026", "end of 2027"),
    (YEAR, "The report is planned for the end of 2026."),
    ("Timeline\n", "Timeline\nAnother consultation\n"),
    (f"the {NAME} and supporting resources", "the Coastal Flooding Survey and supporting resources"),
    ("All framework users can respond.", "Questionnaire until 31 December 2025."),
    ("All framework users can respond.", "The consultation will remain open until the end of 2025."),
    (DAY, f"{DAY} at 23:59 UTC"),
])
def test_consultation_year_end_rejects_ambiguous_source(consultation, before, after):
    _, manifest = consultation
    entry = manifest["observations"][0]
    raw = BODY.replace(before, after).encode()
    entry["capture"].update(text=raw.decode(), bytes_base64=base64.b64encode(raw).decode(),
                            sha256=hashlib.sha256(raw).hexdigest())
    for proof in entry["field_evidence"].values():
        for key in ("excerpt", "record_context"):
            proof[key] = proof[key].replace(before, after)
    with pytest.raises(ValueError, match="year-end deadline|consultation deadline differs|literal record-specific"):
        validate_observation(entry["target"], entry, strict_ranges=True)


@pytest.mark.parametrize("case", ["redirect", "wrong_capture", "invented_context", "precision", "time", "old_single_excerpt"])
def test_consultation_year_end_requires_exact_scope_and_proof(consultation, tmp_path, case):
    database, manifest = consultation
    entry = manifest["observations"][0]
    proof = entry["field_evidence"]["deadline_date"]
    if case == "redirect":
        entry["capture"]["final_url"] = "https://other.example/consultation"
    elif case == "wrong_capture":
        entry["capture"]["sha256"] = "0" * 64
    elif case == "invented_context":
        proof["record_context"] = "The consultation closes on 31 December 2026."
    elif case == "precision":
        entry["public_fields"]["date_precision"] = entry["field_evidence"]["date_precision"]["value"] = "month"
    elif case == "time":
        entry["public_fields"]["event_timezone"] = "UTC"
        entry["field_evidence"]["event_timezone"] = {"value": "UTC", "excerpt": DAY, "record_context": YEAR}
    else:
        del proof["date_basis"]
    with pytest.raises(RegistryInputError):
        ingest_owner_check(database, manifest, queue_dir=tmp_path / "queue")


def test_consultation_year_end_cannot_supply_another_item_in_a_batch(consultation, tmp_path):
    database, manifest = consultation
    entry = manifest["observations"][0]
    other = _manifest(database, kind="pdf_meeting", identity="source", occurrence="source-occ",
                      fields=entry["public_fields"], body=BODY)
    other_entry = other["observations"][0]
    other_entry["field_evidence"] = deepcopy(entry["field_evidence"])
    other_entry["capture"] = deepcopy(entry["capture"])
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="requested URL differs"):
        ingest_owner_check(database, [manifest, other], queue_dir=tmp_path / "queue",
                           backup_dir=tmp_path / "backups", apply=True, expected_database_sha256=before)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("sentence,position", [
    ("Update: The deadline for submitting responses to this consultation has been extended to 15 January 2027.", "result"),
    ("Please submit your responses to this consultation by 17:00 UTC on 31 December 2026.", "result"),
    ("New cutoff at 5 p.m. local time.", "result"),
    ("Submissions must be received no later than 15 January 2027.", "result"),
    ("Update: You have until 15 January 2027 to complete the questionnaire for this consultation.", "result"),
    ("Please return the completed questionnaire for this consultation by 15 January 2027.", "result"),
    ("You have until January 15, 2027 to complete the questionnaire.", "response"),
    ("Questionnaires can be handed back on 15 January.", "result"),
    ("Please return the questionnaire for this consultation by 2027-01-15.", "contact"),
    ("Update: The questionnaire is available through 15/01/2027.", "contact"),
    ("Update: You have until 15 Jan. 2027 to complete the questionnaire.", "contact"),
    ("2027-01-15", "result"),
    ("The consultation closes on 15 January 2027.", "lead"),
    (f"The deadline for the {NAME} is now 15 January 2027.", "contact"),
    ("Update: Submissions are due on 15 January 2027.", "contact"),
    ("Correction: 17:00 UTC on 31 December 2026.", "contact"),
    ("Please submit by midnight.", "response"),
    ("Following the consultation, the publisher will publish the results on 15 January 2027 at 17:00 UTC; submissions are due at 17:00 UTC.", "result"),
    ("The Coastal Resilience Webinar starts on 8 January 2027, and completed questionnaires are due on 15 January 2027.", "result"),
    ("The Coastal Resilience Webinar starts on 15 January 2027, and completed questionnaires are due at 17:00 UTC on 31 December 2026.", "result"),
    ("The Coastal Resilience Webinar starts on 8 January 2027, and the questionnaire linked above must be returned by 15 January 2027.", "result"),
    ("The Coastal Resilience Webinar starts on 31 December 2026 and the questionnaire is due at 17:00 UTC on 31 December 2026.", "result"),
    ("Completed questionnaires are due on 15 January 2027, and the Coastal Resilience Webinar starts on 8 January 2027.", "result"),
    ("For the Coastal Resilience Webinar, registration closes at 10:00 UTC on 8 January 2027, but completed questionnaires are due on 15 January 2027.", "result"),
])
def test_consultation_year_end_rejects_later_deadline_or_time(consultation, tmp_path, sentence, position):
    database, manifest = consultation
    entry = manifest["observations"][0]
    text = BODY
    if position == "lead":
        text = text.replace(f"review.\n{DAY}", f"review. {sentence}\n{DAY}")
    elif position == "response":
        text = text.replace("resources.\n", f"resources. {sentence}\n")
    elif position == "contact":
        text += f"\nContact Us\n{sentence}"
    else:
        text = text.replace("Following the consultation,", f"{sentence}\nFollowing the consultation,")
    entry["capture"].update(text=text, bytes_base64=base64.b64encode(text.encode()).decode(),
                            sha256=hashlib.sha256(text.encode()).hexdigest())
    with pytest.raises(RegistryInputError, match="competing cutoff or more precise timing"):
        ingest_owner_check(database, manifest, queue_dir=tmp_path / "queue")


@pytest.mark.parametrize("sentence", [
    "The Coastal Resilience Webinar starts on 15 January 2027 at 17:00 UTC.",
    "For the Coastal Resilience Webinar, registration closes at 17:00 UTC on 15 January 2027.",
    "The deadline for the Coastal Resilience Webinar is 15 January 2027 at 17:00 UTC.",
    "The Coastal Resilience Webinar starts on 15 January 2027 at 17:00 UTC, and the Rural Risk Workshop starts on 17 January 2027.",
    "Following the consultation, the Climate Office will publish the findings on 15 January 2027 at 17:00 UTC.",
    "Following the consultation, the Climate Office will release the results on January 15, 2027.",
    "Responses to the questionnaire will be reviewed by the Climate Office.",
    "Please return the completed questionnaire for this consultation by 31 December 2026.",
])
def test_consultation_year_end_accepts_distinct_follow_up_information(consultation, tmp_path, sentence):
    database, manifest = consultation
    entry = manifest["observations"][0]
    raw = BODY.replace("Following the consultation,", f"{sentence}\nFollowing the consultation,").encode()
    entry["capture"].update(text=raw.decode(), bytes_base64=base64.b64encode(raw).decode(),
                            sha256=hashlib.sha256(raw).hexdigest())
    assert ingest_owner_check(database, manifest, queue_dir=tmp_path / "queue")["status"] == "dry_run"
