from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import sqlite3

import pytest
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from climate_monitor import edition6_calendar_actions as actions
from climate_monitor.pdf_intake import PDF_INTAKE_V3, import_pdf_reports
from climate_registry.errors import RegistryInputError
from climate_registry.owner_checks import approve_owner_check, plan_owner_check
from climate_registry.pdf_intake import persist_pdf_intake, validate_source_coverage
from climate_registry.persistent import initialize_registry
from climate_registry.read_api import RegistryReader
from test_owner_checks import _ingest, _manifest, _review


@pytest.fixture
def compound_report(tmp_path, monkeypatch):
    report = tmp_path / "report.pdf"
    pdf = Canvas(str(report), pagesize=(600, 800))
    pdf.setFont("Helvetica", 8)
    pdf.drawString(52, 760, "Key Dates")
    for x, title in zip((52, 157, 302, 377), ("DATE(S)", "EVENT", "HOST", "RELEVANCE")):
        pdf.drawString(x, 729, title)
    for y in (716, 655, 595):
        for x, width in ((50, 105), (155, 145), (300, 75), (375, 175)):
            pdf.rect(x, y, width, 1, fill=1, stroke=0)
    compound = ((694, "28 Feb 2027", "Nominations and workshops"),
        (633, "30 Sep 2027", "Synthesis report and views"))
    for y, date, title in compound:
        for x, text in zip((52, 157, 302, 377), (date, title, "Host", "Two independent actions")):
            pdf.drawString(x, y, text)
        pdf.drawString(52, y - 12, "DEADLINE")
        pdf.linkURL(actions.DECISION_URL, (157, y - 2, 260, y + 5))
    pdf.showPage()
    pdf.drawString(52, 720, "Unrelated article")
    pdf.linkURL("https://example.org/article", (52, 718, 140, 725))
    pdf.save()

    official = tmp_path / "decision.pdf"
    pdf = Canvas(str(official), pagesize=(600, 800))
    pdf.drawString(52, 740, "Official test decision")
    pdf.showPage()
    pdf.setFont("Helvetica", 8)
    for y, text in zip((740, 720, 700, 680), (
        "5. Requests the secretariat to prepare a synthesis report, to be made available by 30 September 2027;",
        "13. Experts are nominated and nominations should be received by 28 February 2027;",
        "29. Submissions on workshops should be sent by 28 February 2027;",
        "43. Views on the review scope should be sent by 30 September 2027;",
    )):
        pdf.drawString(52, y, text)
    pdf.save()

    v2 = import_pdf_reports([report], calendar_continuations=True)
    assert len(v2["calendar_items"]) == 2 and len(v2["articles"]) == 1
    monkeypatch.setattr(actions, "REPORT_SHA256", sha256(report.read_bytes()).hexdigest())
    monkeypatch.setattr(actions, "DECISION_SHA256", sha256(official.read_bytes()).hexdigest())
    monkeypatch.setattr(actions, "_ACTIONS", tuple((parent["occurrence_id"], parent["page"], *spec[2:])
        for parent, spec in zip(v2["calendar_items"], actions._ACTIONS)))
    v3 = import_pdf_reports([report], edition6_action_source=official)
    return v2, v3, PdfReader(official).pages[1].extract_text()


def test_compound_actions_keep_the_original_pdf_rows_and_ledger(compound_report, tmp_path):
    v2, v3, official_text = compound_report
    validate_source_coverage(v3)
    assert v3["schema_version"] == PDF_INTAKE_V3
    for key in ("documents", "articles", "calendar_items", "source_coverage"):
        assert v3[key] == v2[key]
    nomination, report = v3["calendar_action_items"]
    assert [row["deadline_date"] for row in (nomination, report)] == ["2027-02-28", "2027-09-30"]
    assert report["kind"] == "planned_report_availability"
    for row, parent, paragraph in zip((nomination, report), v2["calendar_items"], (13, 5)):
        binding = row["calendar_action"]
        official = binding["official"]
        assert binding["parent_occurrence_id"] == parent["occurrence_id"]
        assert binding["parent_page"] == parent["page"]
        assert official["paragraph"] == paragraph
        assert official_text[official["char_start"]:official["char_end"]] == official["excerpt"] == row["summary"]
        assert row["occurrence_id"] != parent["occurrence_id"] and row["event_id"] != parent["event_id"]
        assert row["start_date"] is row["end_date"] is None
        assert "raw_text" not in row and "source_region" not in row

    db = tmp_path / "registry.sqlite3"
    initialize_registry(db)
    backups = tmp_path / "backups"
    persist_pdf_intake(db, backups, v2)
    def retained():
        with closing(sqlite3.connect(db)) as connection:
            return [connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("pdf_intake_documents", "pdf_intake_article_occurrences", "pdf_source_coverage", "pdf_intake_calendar_items")]
    before = retained()
    assert persist_pdf_intake(db, backups, v3)["added"] == {"documents": 0, "article_occurrences": 0, "calendar_items": 2}
    after = retained()
    assert after[:-1] == before[:-1] and after[-1][:2] == before[-1]
    assert len(after[-1]) == 4
    for row in (nomination, report):
        plan = plan_owner_check(db, "pdf_meeting", row["event_id"])["plan"]
        assert plan["expected_state"]["published_candidate_sha256"] is None
        assert plan["targets"][0]["source_binding"]["calendar_action"] == row["calendar_action"]
    assert not RegistryReader(db, repository_root=tmp_path / "app").meetings_all(base_date="2026-12-01")
    assert not any(persist_pdf_intake(db, backups, v3)["added"].values())
    assert retained() == after


def test_compound_action_bundle_rejects_mixed_or_forged_evidence(compound_report):
    _, bundle, _ = compound_report
    for key, changed in (("paragraph", 29), ("page", 99), ("excerpt", "Nominate someone next month.")):
        bad = deepcopy(bundle)
        bad["calendar_action_items"][0]["calendar_action"]["official"][key] = changed
        with pytest.raises(RegistryInputError, match="do not replay"):
            validate_source_coverage(bad)
    with pytest.raises(RegistryInputError, match="exact archived UNFCCC"):
        validate_source_coverage(dict(bundle, calendar_action_pdf_base64="YQ=="))
    with pytest.raises(RegistryInputError, match="own intake bundle version"):
        validate_source_coverage(dict(bundle, schema_version="climate-pdf-intake.v2"))


def test_each_compound_action_requires_its_own_native_owner_approval(compound_report, tmp_path):
    _, bundle, official_text = compound_report
    db = tmp_path / "registry.sqlite3"
    initialize_registry(db)
    persist_pdf_intake(db, tmp_path / "backups", bundle)
    nomination, report = bundle["calendar_action_items"]

    def manifest(row, title, action, date, paragraph, **overrides):
        fields = {"name": row["name"], "event_type": row["event_type"], "date_precision": "day",
            "deadline_date": row["deadline_date"], "raw_date": f"{action} {date}", **overrides}
        excerpts = {"name": title, "event_type": action, "date_precision": date, "deadline_date": date,
            "raw_date": fields["raw_date"]}
        if row["deadline_type"]:
            fields["deadline_type"] = row["deadline_type"]
            excerpts["deadline_type"] = action
        payload = _manifest(db, kind="pdf_meeting", identity=row["event_id"], occurrence=row["occurrence_id"],
            fields=fields, body=official_text)
        proof = payload["observations"][0]["field_evidence"]
        for key, excerpt in excerpts.items():
            proof[key].update(excerpt=excerpt, record_context=paragraph)
        return payload

    workshop = "29. Submissions on workshops should be sent by 28 February 2027;"
    wrong = manifest(nomination, "Submissions on workshops", "should be sent by", "28 February 2027", workshop)
    with pytest.raises(RegistryInputError, match="exact official paragraph"):
        _ingest(db, tmp_path, wrong)
    views = "43. Views on the review scope should be sent by 30 September 2027;"
    wrong = manifest(report, "Views on the review scope", "should be sent by", "30 September 2027", views)
    with pytest.raises(RegistryInputError, match="exact official paragraph"):
        _ingest(db, tmp_path, wrong)
    wrong = manifest(report, "prepare a synthesis report", "to be made available by", "30 September 2027",
        report["summary"], event_type="deadline")
    with pytest.raises(RegistryInputError, match="own exact public type"):
        _ingest(db, tmp_path, wrong)

    clause = nomination["summary"]
    source = manifest(nomination, "nominations", "nominations should be received by", "28 February 2027", clause)
    result = _ingest(db, tmp_path, source)
    reader = RegistryReader(db, repository_root=tmp_path / "app")
    assert not reader.meetings_all(base_date="2026-12-01")
    review = _review(db, tmp_path, result["candidate_sha256"])
    approved = approve_owner_check(db, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path / "queue",
        backup_dir=tmp_path / "backups", apply=True)
    assert approved["status"] == "approved"
    visible, = reader.meetings_all(base_date="2026-12-01")
    assert visible["occurrence_id"] == nomination["occurrence_id"]
    assert visible["event_type"] == "deadline" and visible["deadline_type"] == "nomination"
    assert visible["deadline_date"] == "2027-02-28"

    source = manifest(report, "prepare a synthesis report", "to be made available by", "30 September 2027", report["summary"])
    result = _ingest(db, tmp_path, source)
    assert [row["occurrence_id"] for row in reader.meetings_all(base_date="2026-12-01")] == [nomination["occurrence_id"]]
    review = _review(db, tmp_path, result["candidate_sha256"])
    assert approve_owner_check(db, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path / "queue",
        backup_dir=tmp_path / "backups", apply=True)["status"] == "approved"
    visible = next(row for row in reader.meetings_all(base_date="2026-12-01") if row["occurrence_id"] == report["occurrence_id"])
    assert visible["event_type"] == "planned_report_availability" and visible["deadline_date"] == "2027-09-30"
    assert visible["start_date"] is visible["end_date"] is visible["deadline_type"] is visible["organizer"] is None
