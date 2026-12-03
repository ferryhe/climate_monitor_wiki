import json
import sqlite3
from copy import deepcopy
from hashlib import sha256

import pytest
from reportlab.pdfgen.canvas import Canvas

from climate_monitor.pdf_intake import (
    PDF_COVERAGE_V2,
    PDF_INTAKE_V2,
    import_pdf_reports,
    reconcile_source_coverage,
    source_coverage_status,
)
from climate_registry.errors import RegistryInputError
from climate_registry.owner_checks import plan_owner_check
from climate_registry.pdf_intake import persist_pdf_intake, validate_source_coverage
from climate_registry.persistent import initialize_registry
from climate_registry.read_api import RegistryReader


@pytest.fixture
def calendar_bundles(tmp_path, monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    path = tmp_path / "report.pdf"
    pdf = Canvas(str(path), pagesize=(600, 800))

    def rule(y):
        for x, width in ((50, 105), (155, 145), (300, 75), (375, 175)):
            pdf.rect(x, y, width, 1, fill=1, stroke=0)

    def line(y, date, event="", host="", relevance=""):
        for x, text in zip((52, 157, 302, 377), (date, event, host, relevance)):
            if text:
                pdf.drawString(x, y, text)

    def footer():
        pdf.drawString(52, 25, "IAA CSC Climate Risk Intelligence Report")
        pdf.showPage()

    pdf.setFont("Helvetica", 9)
    pdf.drawString(52, 760, "Key Dates")
    line(730, "DATE(S)", "EVENT", "HOST", "RELEVANCE")
    rule(716)
    line(694, "1 Dec 2026", "Existing conference", "Host A", "Existing content.")
    line(682, "EVENT")
    pdf.linkURL("https://example.org/conference", (157, 692, 245, 703))
    rule(655)
    line(635, "mid-Jan 2027 (expected;", "Cross-page watch", "Host B", "First page.")
    footer()

    pdf.setFont("Helvetica", 9)
    line(754, "no announced date)", relevance="Second page.")
    line(742, "WATCH")
    pdf.linkURL("https://example.org/reference", (377, 750, 440, 763))
    rule(710)
    line(689, "1 Feb 2027", "Next event", "Host C", "Separate content.")
    line(677, "EVENT")
    pdf.linkURL("https://example.org/next-event", (156, 687, 220, 696))
    rule(652)
    line(630, "2 Feb 2027", "Unlinked briefing", "Host D", "No external annotation.")
    line(618, "EVENT")
    rule(590)
    footer()

    pdf.drawString(52, 710, "Unrelated section outside the calendar.")
    pdf.save()
    return import_pdf_reports([path]), import_pdf_reports([path], calendar_continuations=True)


def test_calendar_continuations_replay_both_pages_and_keep_legacy_observations(calendar_bundles):
    legacy, bundle = calendar_bundles
    validate_source_coverage(legacy)
    validate_source_coverage(bundle)
    old, recovered, following, unlinked = bundle["calendar_items"]
    source = bundle["source_coverage"][0]
    previous = legacy["source_coverage"][0]
    assert bundle["schema_version"] == PDF_INTAKE_V2
    assert source["schema_version"] == PDF_COVERAGE_V2
    assert [old] == legacy["calendar_items"]
    assert bundle["articles"] == legacy["articles"]
    assert source["bindings"][:len(previous["bindings"])] == previous["bindings"]
    assert source["observation_bindings"][old["occurrence_id"]] == previous["observation_bindings"][old["occurrence_id"]]
    assert (recovered["kind"], recovered["raw_date"], recovered["start_date"], recovered["date_precision"]) == (
        "watch", "mid-Jan 2027 (expected; no announced date)", "2027-01", "month")
    assert recovered["relevance"] == "First page. Second page."
    assert recovered["source_urls"] == []
    assert recovered["source_links"][0]["url"] == "https://example.org/reference"
    assert recovered["source_links"][0]["page"] == 2
    assert following["source_urls"] == ["https://example.org/next-event"]
    assert following["relevance"] == "Separate content."
    assert unlinked["name"] == "Unlinked briefing"
    assert unlinked["source_urls"] == unlinked["source_links"] == []
    assert [part["page"] for part in recovered["calendar_fragments"]] == [1, 2]
    assert len(source["observation_bindings"][recovered["occurrence_id"]]) == 2
    for fragment in recovered["calendar_fragments"]:
        page = bundle["documents"][0]["pages"][fragment["page"] - 1]
        assert fragment["raw_text"] == page["text"][fragment["char_start"]:fragment["char_end"]]
        assert fragment["text_sha256"] == sha256(fragment["raw_text"].encode()).hexdigest()
        assert fragment["page_sha256"] == page["content_sha256"]

    for part, key, value in ((0, "raw_cells", ["", "Fabricated", "", ""]),
            (1, "bbox", [0, 0, 1, 1]), (1, "native_links", []), (1, "text_sha256", "0" * 64)):
        altered = deepcopy(bundle)
        altered["calendar_items"][1]["calendar_fragments"][part][key] = value
        with pytest.raises(RegistryInputError, match="coverage calendar"):
            validate_source_coverage(altered)
    altered = deepcopy(bundle)
    altered["source_coverage"][0]["bindings"][-3]["bbox"] = [0, 0, 1, 1]
    with pytest.raises(RegistryInputError, match="exact PDF evidence"):
        validate_source_coverage(altered)
    with pytest.raises(RegistryInputError, match="requires replayable source coverage"):
        validate_source_coverage({key: value for key, value in bundle.items() if key != "source_coverage"})

    bindings = source["observation_bindings"][recovered["occurrence_id"]]
    decision = {"source_document_sha256": source["source_document_sha256"], "entry_key": "cross-page watch",
        "binding_ids": bindings, "observation_ids": [recovered["occurrence_id"]],
        "disposition": "mapped", "reason": "Both pages show one row.", "agent": "test"}
    with pytest.raises(ValueError, match="requires every original"):
        reconcile_source_coverage(bundle, [dict(decision, binding_ids=bindings[:1])])
    reconcile_source_coverage(bundle, [decision])
    validate_source_coverage(bundle)
    assert len(source_coverage_status(bundle["source_coverage"])["handoff_entry_ids"]) == 1


def test_calendar_recovery_appends_unpublished_owner_targets_once(calendar_bundles, tmp_path):
    legacy, bundle = calendar_bundles
    database = tmp_path / "registry.sqlite3"
    initialize_registry(database)
    backups = tmp_path / "backups"
    persist_pdf_intake(database, backups, legacy)
    old_plan = plan_owner_check(database, "pdf_meeting", legacy["calendar_items"][0]["event_id"])
    first = persist_pdf_intake(database, backups, bundle)
    assert first["added"] == {"documents": 0, "article_occurrences": 0, "calendar_items": 3}
    assert plan_owner_check(database, "pdf_meeting", legacy["calendar_items"][0]["event_id"]) == old_plan
    for item in bundle["calendar_items"][1:]:
        plan = plan_owner_check(database, "pdf_meeting", item["event_id"])["plan"]
        assert plan["expected_state"]["published_candidate_sha256"] is None
        assert [target["occurrence_id"] for target in plan["targets"]] == [item["occurrence_id"]]
    reader = RegistryReader(database, repository_root=tmp_path / "application")
    assert not reader.meetings_all(base_date="2026-12-01")
    assert not any(persist_pdf_intake(database, backups, bundle)["added"].values())
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM pdf_source_coverage").fetchone()[0] == 2


def test_calendar_continuation_cannot_supersede_existing_source_judgments(calendar_bundles, tmp_path):
    legacy, bundle = calendar_bundles
    database = tmp_path / "registry.sqlite3"
    initialize_registry(database)
    backups = tmp_path / "backups"
    source = legacy["source_coverage"][0]
    decision = {"source_document_sha256": source["source_document_sha256"], "entry_key": "header",
        "binding_ids": [source["bindings"][0]["binding_id"]], "disposition": "excluded",
        "reason": "Heading only.", "agent": "test"}
    reconcile_source_coverage(legacy, [decision])
    persist_pdf_intake(database, backups, legacy)
    before = database.read_bytes()
    with pytest.raises(RegistryInputError, match="cannot replace a reviewed PDF coverage ledger"):
        persist_pdf_intake(database, backups, bundle)
    assert database.read_bytes() == before


def test_calendar_continuation_requires_exact_legacy_ledger(calendar_bundles, tmp_path, monkeypatch):
    from climate_monitor import pdf_intake

    legacy, _ = calendar_bundles
    database = tmp_path / "registry.sqlite3"
    initialize_registry(database)
    backups = tmp_path / "backups"
    persist_pdf_intake(database, backups, legacy)
    original_read = pdf_intake._read_pdf

    def changed_parser(path, **kwargs):
        document = original_read(path, **kwargs)
        page = document["pages"][-1]
        page["text"] += "\nDifferent extracted whitespace."
        page["content_sha256"] = sha256(page["text"].encode()).hexdigest()
        return document

    monkeypatch.setattr(pdf_intake, "_read_pdf", changed_parser)
    incoming = import_pdf_reports([tmp_path / "report.pdf"], calendar_continuations=True)
    validate_source_coverage(incoming)
    before = database.read_bytes()
    with pytest.raises(RegistryInputError, match="must replay the existing PDF coverage exactly"):
        persist_pdf_intake(database, backups, incoming)
    assert database.read_bytes() == before


def test_legacy_queue_author_replays_recovered_coverage_without_rewriting_upload(calendar_bundles, tmp_path):
    from climate_registry.pdf_author import _bind_coverage, _coverage_input, _sources
    from climate_registry.pdf_pipeline import _bundle_digest

    legacy, bundle = calendar_bundles
    database = tmp_path / "registry.sqlite3"
    initialize_registry(database)
    backups = tmp_path / "backups"
    source_sha = bundle["documents"][0]["source"]["sha256"]
    queue = tmp_path / "queue"
    batch = _bundle_digest(legacy)
    upload = queue / batch / "bundle.json"
    upload.parent.mkdir(parents=True)
    raw_upload = json.dumps(legacy).encode("utf-8")
    upload.write_bytes(raw_upload)
    base = {"queue_dir": str(queue), "batch_id": batch,
        "registry_database": str(database), "document_sha256": source_sha}

    persist_pdf_intake(database, backups, legacy)
    assert _coverage_input(base)["source_coverage"] == legacy["source_coverage"]
    persist_pdf_intake(database, backups, bundle)
    coverage = _coverage_input(base)["source_coverage"]
    assert coverage == bundle["source_coverage"]
    authored = deepcopy(legacy)
    _bind_coverage(authored, coverage)
    occurrence = bundle["calendar_items"][1]["occurrence_id"]
    decision = {"source_document_sha256": source_sha, "entry_key": "cross-page watch",
        "binding_ids": coverage[0]["observation_bindings"][occurrence],
        "observation_ids": [occurrence], "disposition": "mapped", "reason": "Two source fragments.",
        "agent": "coverage-test"}
    reconcile_source_coverage(authored, [decision])
    persist_pdf_intake(database, backups, authored)
    assert upload.read_bytes() == raw_upload
    ready, _ = _sources(database, legacy)
    assert [item["target"]["occurrence_id"] for item in ready] == [occurrence]
