"""Real isolated owner captures, new candidate review, and public projections."""
import base64
import hashlib
import json
import sqlite3
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from climate_registry.acquisition_review import digest
from climate_registry.errors import RegistryInputError
from climate_monitor.meeting_fields import MEETING_FIELDS
from climate_registry.owner_checks import plan_owner_check, ingest_owner_check, approve_owner_check, owner_review_template
from climate_registry.publication import stage_entities, public_connection, export_public_snapshot, public_wiki_pages
from climate_registry.read_api import RegistryReader, RegistryNotFoundError
from test_verified_publication import _database, _reader, _pdf_pair, DOC


def _manifest(database, *, kind="article", identity="good", occurrence="core:good", fields=None, body=None, final_url=None):
    with sqlite3.connect(database) as db:
        stage_entities(db)
    plan = plan_owner_check(database, kind, identity)
    target = next(row for row in plan["plan"]["targets"] if row["occurrence_id"] == occurrence)
    fields = fields or {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region."}
    body = body or "Climate risk findings\nFlood exposure increased in the study region.\nPRIVATE TOOL FOOTER"
    proof = {}
    for key, value in fields.items():
        excerpt = "10–12 June 2027" if key in {"start_date", "end_date", "date_precision"} else value
        proof[key] = {"value": value, "excerpt": excerpt, "record_context": fields.get("name") or fields["title"]}
        if key == "summary":
            proof[key]["section"] = "article_body"
            proof[key]["support"] = "complete"
        elif key == "publication_date":
            proof[key]["date_kind"] = "published"
    excluded = sorted(key for key, value in target["fields"].items() if value is not None and value != "" and key != "source_document_sha256" and fields.get(key) != value)
    plan.update(actor={"id": "source-checker", "task_id": "check-task"}, authorization_reference="owner-message-actual-scope",
        audit_reference="audit/capture-record", checked_at="2026-10-15T23:00:00Z", observations=[{
            "target": target, "access_status": "accessible", "capture": {"requested_url": target["source_url"],
                "final_url": final_url or target["source_url"], "title": fields.get("title") or fields["name"],
                "tool": "browser-rendered-text", "captured_at": "2026-10-15T22:59:00Z", "text": body,
                "bytes_base64": base64.b64encode(body.encode()).decode(), "sha256": hashlib.sha256(body.encode()).hexdigest()},
            "original_comparisons": {key: {"status": "conflict" if key == "summary" else "missing"} for key, value in target["fields"].items() if value is not None and value != "" and key != "source_document_sha256"},
            "public_fields": fields, "field_evidence": proof, "excluded_fields": excluded}])
    return plan


def _ingest(database, tmp_path, manifest):
    return ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)


def _review(database, tmp_path, sha):
    from climate_registry.item_lifecycle import record_items
    record_items(tmp_path / "runs", database, [sha])
    review = owner_review_template(database, sha)
    review.update(actor={"id": "independent-reviewer", "task_id": "separate-review-task"},
        authorization_reference="owner-message-actual-scope", audit_reference="audit/independent-report",
        reviewed_at="2026-10-15T23:01:00Z", decision="pass", reason="Inspected exact capture and each corrected public field")
    return review


def _editorial_manifest(database, *, kind="article", identity="good", occurrence="core:good", disposition="complete", fields=None, body=None):
    manifest = _manifest(database, kind=kind, identity=identity, occurrence=occurrence, fields=fields, body=body)
    planned = plan_owner_check(database, kind, identity, with_editorial_metadata=True)
    manifest["schema_version"] = planned["schema_version"]
    manifest["taxonomy"] = planned["taxonomy"]
    entry = manifest["observations"][0]
    if disposition == "hold":
        entry["editorial_metadata"] = None
        return manifest
    capture = entry["capture"]
    evidence = "Flood exposure increased in the study region."
    values = {
        "categories": ["Physical Risk"],
        "keywords": ["flood", "exposure", "study region"],
    }
    proofs = {key: [{"value": value, "excerpt": evidence, "record_context": "Climate risk findings",
        "reason": "The exact source sentence describes flood exposure."} for value in seq]
        for key, seq in values.items()}
    from climate_registry.acquisition_review import digest
    entry["editorial_metadata"] = {"basis": "source_capture_editorial_classification",
        "capture_sha256": capture["sha256"], "public_fields_sha256": digest(entry["public_fields"]),
        **values, "evidence": proofs}
    return manifest


def _approve_exact_pdf_alias(database, tmp_path, *, identity="pdf-good", target="good", occurrence="occurrence"):
    """Establish same-object authority through retained captures and a new exact PASS."""
    from test_verified_publication import _check, _approve_all
    from test_identity_relations import _merge_identity
    import climate_registry.information_checks as checks
    # The later owner capture in these fixtures is dated 15 October.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(checks, "_now", lambda: "2026-10-01T00:00:00Z")
        _check(database, tmp_path, ids={"core:"+target, occurrence},
            body="Title good. Summary good. Title a. Summary a. Original PDF title. Original PDF observation. Same climate report landing and download.")
    _approve_all(database)
    return _merge_identity(database,tmp_path,[("pdf_article",identity)],identity=target)


def _seed_native_article_report_context(database, tmp_path, monkeypatch):
    """Provide real schema-23 report and annotation inputs for JSON round-trip checks."""
    from climate_registry.reports import parse_historical_report

    report_date = "2026-09-14"
    filename = f"climate-monitor-{report_date}.md"
    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    report_path = source_dir / filename
    report_path.write_bytes((Path(__file__).parents[1] / "sources" / filename).read_bytes())
    parsed = parse_historical_report(report_path, allow_offcycle=True)
    monkeypatch.setenv("SOURCE_DIR", str(source_dir))

    metadata_dir = tmp_path / "article-metadata"
    metadata_dir.mkdir()
    metadata = {
        "schema_version": 1,
        "annotation_method": "subagent-original-content-v1",
        "source_scope": "linked-original-content-with-report-fallback",
        "generated_on": "2026-08-17",
        "articles": [{
            "canonical_url": "https://example.org/good",
            "source_url": "https://example.org/good",
            "title": "Climate risk findings",
            "source_basis": "original_content",
            "summary": "Insurers reviewed flood pricing.",
            "categories": ["Physical Risk", "Insurance Risk"],
            "keywords": ["flood", "pricing", "insurers"],
        }],
    }
    metadata_path = metadata_dir / "articles-001-001.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setenv("ARTICLE_METADATA_DIR", str(metadata_dir))

    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "owner-report", report_date, filename, parsed.title, parsed.sha256, parsed.cadence,
            parsed.report_format, parsed.sites_checked, parsed.sites_succeeded, parsed.sites_failed,
            json.dumps(list(parsed.warnings)),
        ))
        db.execute("INSERT INTO discoveries VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            "owner-discovery", "owner-report", 1, "Pillar A", "A", "good", "v-good",
            "https://example.org/good", "Climate risk findings", "Flood exposure increased in the study region.", 1, None,
        ))
        db.execute("INSERT INTO report_appearances(report_id,article_id,version_id,discovery_id,section,pillar,ordinal,disposition) VALUES(?,?,?,?,?,?,?,?)", (
            "owner-report", "good", "v-good", "owner-discovery", "Pillar A", "A", 1, "new",
        ))
    return report_path, metadata_path


def _mutate_native_article_context(database, report_path, metadata_path, mutation):
    if mutation == "source":
        with sqlite3.connect(database) as db:
            db.execute("UPDATE article_versions SET observed_summary='Changed source summary' WHERE version_id='v-good'")
    elif mutation == "report_fallback":
        report_path.write_text(report_path.read_text(encoding="utf-8") + "\nChanged report source evidence.\n", encoding="utf-8")
    else:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["articles"][0]["summary"] = "Insurers reviewed changed flood pricing."
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")


def test_owner_correction_requires_distinct_new_candidate_review_and_projects_every_reader(tmp_path):
    database = _database(tmp_path)
    reviewed_date = {"date_kind": "updated", "date_precision": "day", "review_status": "pass",
        "source_url": "https://example.org/good", "target_url": "https://example.org/good",
        "field": "Last updated", "text": "Last updated 15 October 2026"}
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO article_date_observations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "reviewed-update", "good", "https://example.org/good", "page_information", "2026-10-15",
            "official_page", "source_page", "official_dates", "reviewed-update", json.dumps(reviewed_date), "2026-10-16"))
    manifest = _manifest(database)
    with sqlite3.connect(database) as db:
        original = db.execute("SELECT * FROM article_versions").fetchall()
    reader = _reader(database, tmp_path)
    assert reader.articles()["items"] == []
    result = _ingest(database, tmp_path, manifest)
    assert result["status"] == "staged"
    assert reader.articles()["items"] == []
    assert _ingest(database, tmp_path, manifest)["status"] == "no-op"
    review = _review(database, tmp_path, result["candidate_sha256"])
    bad = deepcopy(review); bad["actor"] = manifest["actor"]
    with pytest.raises(RegistryInputError, match="independent"):
        approve_owner_check(database, bad, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    approved = approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    assert approved["status"] == "approved"
    def check(current):
        article = current.article("good")
        assert article["title"] == "Climate risk findings"
        assert article["summary"] == "Flood exposure increased in the study region."
        assert article["summary_provenance"] == "owner_agent_verified_source"
        assert article["updated_date"] == "2026-10-15"
        assert [item["observed_at"] for item in article["date_observations"]] == ["2026-10-15"]
        assert "PRIVATE TOOL" not in json.dumps(article)
        assert "Summary good" not in json.dumps(article)
        with pytest.raises(RegistryNotFoundError):
            current.article("unchecked")
    check(reader)
    with reader.public_snapshot():
        check(reader)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM article_versions").fetchall() == original
        assert db.execute("PRAGMA user_version").fetchone()[0] == 27
        assert db.execute("SELECT count(*) FROM registry_reviews WHERE status='pass'").fetchone()[0] == 1
        projected = public_connection(db)
        try:
            assert projected.execute("SELECT observed_summary FROM article_versions WHERE article_id='good'").fetchone()[0] == manifest["observations"][0]["public_fields"]["summary"]
        finally:
            projected.close()
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    check(RegistryReader.from_public_export(root))
    pages = public_wiki_pages(database)
    text = json.dumps(pages)
    assert "Flood exposure increased" in text and "PRIVATE TOOL" not in text and "Summary good" not in text
    from climate_registry.verification_report import write_verification_report
    report = write_verification_report(database, tmp_path/"reports")
    rows = json.loads(__import__('pathlib').Path(report["json_path"]).read_text())["rows"]
    published = next(row for row in rows if row["entity_id"] == "good" and row["version"] == "published")
    assert published["owner_agent_verification"]["original_verification_status"] == "conflict"
    assert published["owner_agent_verification"]["excluded_fields"] == ["summary", "title"]


def test_native_article_report_json_roundtrip_survives_ingest_and_independent_review(tmp_path, monkeypatch):
    from climate_registry.publication import snapshot_entity

    database = _database(tmp_path)
    _seed_native_article_report_context(database, tmp_path, monkeypatch)
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 27
        current = snapshot_entity(db, "article", "good")
    assert current["report_fallbacks"]["2026-09-14"]["articles"]
    assert current["fallback_annotations"]["https://example.org/good"]["categories"] == ("Physical Risk", "Insurance Risk")

    manifest = _manifest(database)
    staged = _ingest(database, tmp_path, manifest)
    assert staged["status"] == "staged"
    with sqlite3.connect(database) as db:
        candidate_row = db.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?",
            (staged["candidate_sha256"],)).fetchone()
    persisted = json.loads(candidate_row[0])
    assert persisted["fallback_annotations"]["https://example.org/good"]["categories"] == ["Physical Risk", "Insurance Risk"]
    assert _ingest(database, tmp_path, manifest)["status"] == "no-op"

    # The reviewer identity and receipt content are test fixtures, bound to the actual candidate template.
    review = _review(database, tmp_path, staged["candidate_sha256"])
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue")["status"] == "dry_run"
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "no-op"


@pytest.mark.parametrize("mutation", ["source", "report_fallback", "annotation"])
@pytest.mark.parametrize("operation", ["repeat_ingest", "approval"])
def test_native_article_json_guards_reject_real_live_drift_before_writes(tmp_path, monkeypatch, mutation, operation):
    database = _database(tmp_path)
    report_path, metadata_path = _seed_native_article_report_context(database, tmp_path, monkeypatch)
    manifest = _manifest(database)
    staged = _ingest(database, tmp_path, manifest)
    review = _review(database, tmp_path, staged["candidate_sha256"])
    with sqlite3.connect(database) as db:
        latest_before = db.execute("SELECT latest_candidate_sha256 FROM registry_publication WHERE entity_kind='article' AND entity_id='good'").fetchone()[0]
    _mutate_native_article_context(database, report_path, metadata_path, mutation)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    backups_before = set((tmp_path/"backups").glob("*"))

    with pytest.raises(RegistryInputError, match="changed live|live source changed"):
        if operation == "repeat_ingest":
            ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
        else:
            approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)

    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert set((tmp_path/"backups").glob("*")) == backups_before
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT latest_candidate_sha256 FROM registry_publication WHERE entity_kind='article' AND entity_id='good'").fetchone()[0] == latest_before


def test_v2_editorial_metadata_requires_new_review_and_projects_from_exact_capture(tmp_path, monkeypatch):
    from climate_registry.owner_checks import EDITORIAL_CHECK_VERSION, EDITORIAL_REVIEW_VERSION, validate_manifest

    database = _database(tmp_path)
    _seed_native_article_report_context(database, tmp_path, monkeypatch)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at,core_article_id) VALUES('linked','https://example.org/good','PRIVATE PDF title','2026-09-14','good')")
        raw = {"title": "PRIVATE PDF title", "summary": "PRIVATE PDF summary", "report_date": "2026-09-14",
            "source_document_sha256": DOC, "page": 7, "raw_url": "https://example.org/good", "summary_basis": "verbatim_pdf_article_row"}
        db.execute("INSERT INTO pdf_intake_article_occurrences VALUES('linked-occ','linked',?,7,'https://example.org/good','2026-09-14',NULL,?,?,?)",
            (DOC, "d"*64, "c"*64, json.dumps(raw)))
    manifest = _editorial_manifest(database, fields={"title": "Climate risk findings",
        "summary": "Flood exposure increased in the study region.", "publication_date": "2026-09-14"},
        body="Climate risk findings\nFlood exposure increased in the study region.\n2026-09-14\nPRIVATE TOOL FOOTER")
    assert manifest["schema_version"] == EDITORIAL_CHECK_VERSION
    validate_manifest(manifest)
    staged = _ingest(database, tmp_path, manifest)
    assert staged["status"] == "staged"
    review = _review(database, tmp_path, staged["candidate_sha256"])
    assert review["schema_version"] == EDITORIAL_REVIEW_VERSION
    assert review["review_scope"] == "source_fields_and_article_editorial_metadata"
    review.update(actor={"id": "metadata-reviewer", "task_id": "metadata-review-task"},
        authorization_reference="owner-message-actual-scope", audit_reference="audit/editorial-review",
        reviewed_at="2026-10-15T23:01:00Z", decision="pass", reason="Reviewed each exact source and metadata value")
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue")["status"] == "dry_run"
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    article = _reader(database, tmp_path).article("good")
    assert article["categories"] == ["Physical Risk"]
    assert article["keywords"] == ["flood", "exposure", "study region"]
    assert article["metadata_provenance"] == {"categories": "owner_reviewed_editorial_classification",
        "keywords": "owner_reviewed_editorial_classification"}
    assert article["editorial_metadata_provenance"]["review_id"] == digest([staged["candidate_sha256"], "pass", review])
    assert "PRIVATE TOOL FOOTER" not in json.dumps(article)
    assert "evidence" not in article["owner_agent_verification"]["editorial_metadata"]
    pdf_article = _reader(database, tmp_path).pdf_report(DOC)["articles"][0]
    assert pdf_article["categories"] == ["Physical Risk"] and pdf_article["keywords"] == ["flood", "exposure", "study region"]
    assert "PRIVATE PDF" not in json.dumps(pdf_article)
    from climate_registry.list_projection import RegistryListProjection
    list_reader = _reader(database, tmp_path)
    with list_reader.public_snapshot(direct=True):
        listing = RegistryListProjection(list_reader)
        assert b"Physical Risk" in listing.category_body and b"owner_reviewed_editorial_classification" in listing.category_body
    assert "Physical Risk" in json.dumps(public_wiki_pages(database))
    from climate_registry.range_reports import _range_source
    ranged = _range_source(_reader(database, tmp_path), "2026-09-14", "2026-09-14")
    ranged_article = next(item for item in ranged["articles"] if item.get("article_id") == "good")
    assert ranged_article["categories"] == ["Physical Risk"] and ranged_article["keywords"] == ["flood", "exposure", "study region"]
    root = tmp_path/"export-root"
    (root/"wiki").mkdir(parents=True)
    export = root/"wiki/public-registry.json"
    export_public_snapshot(database, export)
    exported = RegistryReader.from_public_export(root).article("good")
    assert exported["categories"] == article["categories"] and exported["keywords"] == article["keywords"]


def test_v2_null_is_explicit_source_only_and_bad_metadata_bindings_are_rejected(tmp_path, monkeypatch):
    from climate_registry.owner_checks import validate_manifest

    database = _database(tmp_path)
    _seed_native_article_report_context(database, tmp_path, monkeypatch)
    hold = _editorial_manifest(database, disposition="hold")
    validate_manifest(hold)
    staged = _ingest(database, tmp_path, hold)
    review = _review(database, tmp_path, staged["candidate_sha256"])
    review["schema_version"] = "owner-agent-information-review.v1"
    review.pop("review_scope")
    with pytest.raises(RegistryInputError, match="schema does not match"):
        approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue")
    v2_review = owner_review_template(database, staged["candidate_sha256"])
    v2_review.update(actor={"id": "metadata-hold-reviewer", "task_id": "metadata-hold-review-task"},
        authorization_reference="owner-message-actual-scope", audit_reference="audit/editorial-hold",
        reviewed_at="2026-10-15T23:01:00Z", decision="pass", reason="Confirmed source-only metadata hold")
    assert approve_owner_check(database, v2_review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    article = _reader(database, tmp_path).article("good")
    assert article["categories"] == [] and article["keywords"] == []
    assert article["owner_agent_verification"]["editorial_metadata"] is None

    bad = _editorial_manifest(database)
    bad["observations"][0]["editorial_metadata"]["capture_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="source binding differs"):
        validate_manifest(bad)

    bad = _editorial_manifest(database)
    bad["observations"][0]["editorial_metadata"]["evidence"]["keywords"][0]["excerpt"] = "unseen evidence phrase"
    with pytest.raises(ValueError, match="literal"):
        validate_manifest(bad)


def test_v2_pdf_article_primary_projects_reviewed_metadata_to_pdf_report(tmp_path):
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at) VALUES('pdf-good','https://example.org/pdf-good','PRIVATE PDF title','2026-09-14')")
        raw = {"title": "PRIVATE PDF title", "summary": "PRIVATE PDF summary", "report_date": "2026-09-14",
            "source_document_sha256": DOC, "page": 8, "raw_url": "https://example.org/pdf-good", "summary_basis": "verbatim_pdf_article_row"}
        db.execute("INSERT INTO pdf_intake_article_occurrences VALUES('pdf-occ','pdf-good',?,8,'https://example.org/pdf-good','2026-09-14',NULL,?,?,?)",
            (DOC, "e"*64, "f"*64, json.dumps(raw)))
    manifest = _editorial_manifest(database, kind="pdf_article", identity="pdf-good", occurrence="pdf-occ")
    staged = _ingest(database, tmp_path, manifest)
    review = _review(database, tmp_path, staged["candidate_sha256"])
    review.update(actor={"id": "pdf-metadata-reviewer", "task_id": "pdf-metadata-review-task"},
        authorization_reference="owner-message-actual-scope", audit_reference="audit/pdf-editorial-review",
        reviewed_at="2026-10-15T23:01:00Z", decision="pass", reason="Reviewed the exact PDF article source scope")
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    item = _reader(database, tmp_path).pdf_report(DOC)["articles"][0]
    assert item["categories"] == ["Physical Risk"] and item["keywords"] == ["flood", "exposure", "study region"]
    assert "PRIVATE PDF" not in json.dumps(item)


def test_plan_owner_check_cli_can_request_v2_article_scope(tmp_path, capsys):
    from climate_registry.cli import main

    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        stage_entities(db)
    assert main(["plan-owner-check", "--database", str(database), "--kind", "article", "--id", "good",
        "--with-editorial-metadata"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["schema_version"] == "owner-agent-information-check.v2"
    assert plan["taxonomy"]["taxonomy_id"] == "climate-actuarial-v2"


@pytest.mark.parametrize("change", ["bytes", "page", "field", "actor", "authorization", "state", "source", "evidence"])
def test_owner_preflight_aborts_before_any_registry_write(tmp_path, change):
    database = _database(tmp_path)
    manifest = _manifest(database)
    entry = manifest["observations"][0]
    if change == "bytes": entry["capture"]["bytes_base64"] = base64.b64encode(b"other").decode()
    if change == "page": entry["target"]["source_binding"]["page"] = 999
    if change == "field": entry["public_fields"]["summary"] = "Invented unsupported claim"
    if change == "actor": manifest["actor"]["task_id"] = ""
    if change == "authorization": manifest["authorization_reference"] = ""
    if change == "state": manifest["plan"]["expected_state"]["is_visible"] = 0
    if change == "source": entry["capture"]["requested_url"] = "https://elsewhere.example/"
    if change == "evidence": entry["field_evidence"]["summary"]["record_context"] = "Different record"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError):
        _ingest(database, tmp_path, manifest)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert not list((tmp_path/"backups").glob("*"))


def test_owner_meeting_does_not_publish_original_extra_facts_and_keeps_report_metadata(tmp_path):
    database = _database(tmp_path)
    _pdf_pair(database, target_extra={"location": "PRIVATE unsupported venue", "relevance": "PRIVATE unsupported recommendation"})
    fields = {"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027", "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="IAIS Annual Conference 2027\n10–12 June 2027\nPRIVATE TOOL FOOTER")
    result = _ingest(database, tmp_path, manifest)
    review = _review(database, tmp_path, result["candidate_sha256"])
    approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    def check(current):
        meetings = current.meetings_all(base_date="2026-10-15")
        assert len(meetings) == 1
        assert meetings[0]["start_date"] == "2027-06-10" and meetings[0]["verification_status"] == "verified"
        assert not meetings[0].get("location") and not meetings[0].get("relevance_reason")
        assert "PRIVATE" not in json.dumps(meetings) and "Verified primary observation" not in json.dumps(meetings)
        report = current.pdf_report(DOC)
        assert report["calendar_count"] == 1 and report["calendar_items"][0]["page"] == 9
        assert not current.pdf_report('a'*64)["calendar_items"]
    check(reader)
    with reader.public_snapshot(): check(reader)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    check(RegistryReader.from_public_export(root))


def _key_date_manifest(database, identity, label, date, quote, conditions, *, occurrence=None, name=None):
    name = name or ("Amendments to Greenhouse Gas Emissions Disclosures" if label == "effective_date"
        else "Adaptation indicator metadata")
    fields = {"name": name, "event_type": "effective_date" if label == "effective_date" else "deadline",
        "date_precision": "day", "raw_date": conditions}
    if label == "effective_date":
        fields["start_date"] = date
    else:
        fields.update(deadline_type="submission", deadline_date=date)
    manifest = _manifest(database, kind="pdf_meeting", identity=identity, occurrence=occurrence or identity + "-occ",
        fields=fields, body=f"{name}\n{conditions}")
    evidence = manifest["observations"][0]["field_evidence"]
    for key, proof in evidence.items():
        if key != "name":
            proof.update(record_context=conditions, excerpt=conditions if key == "raw_date" else quote)
    for key in ("event_type", "deadline_type"):
        if key in evidence:
            evidence[key]["excerpt"] = "effective" if label == "effective_date" else "submit"
    return manifest


def _replace_owner_capture(entry, body):
    encoded = body.encode()
    entry["capture"].update(text=body, bytes_base64=base64.b64encode(encoded).decode(),
        sha256=hashlib.sha256(encoded).hexdigest())


def test_pdf_key_date_types_are_reviewed_precise_and_sorted_everywhere(tmp_path):
    from datetime import datetime, timezone
    from agentic_wiki import AgenticWikiResponder
    from agentic_wiki.chat_evidence import EvidenceTurn
    from climate_delivery.templates.adapters import _key_date_rows
    from climate_registry.acceptance import _event_date_evidence
    from climate_registry.display import display_snapshot
    from climate_registry.publication import public_revision

    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        for identity in ("effective", "submission", "conference"):
            row = {"event_id": identity, "occurrence_id": identity + "-occ", "name": identity,
                "kind": "launch", "raw_date": "1 Jan 2027", "start_date": "2027-01-01", "date_precision": "day",
                "summary": "PRIVATE raw claim", "page": 12, "source_document_sha256": DOC,
                "source_urls": [f"https://example.org/{identity}"]}
            db.execute("INSERT INTO pdf_intake_calendar_items VALUES(?,?,?,?,?,'launch',?,'day',?,NULL,?,?,NULL,?)",
                (row["occurrence_id"], identity, DOC, 12, row["name"], row["raw_date"], row["start_date"],
                    row["summary"], "c"*64, json.dumps(row)))
        originals = db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall()
        core_schema = db.execute("SELECT sql FROM sqlite_master WHERE name='climate_events'").fetchone()
    conditions = "The amendments are effective for annual reporting periods beginning on or after 1 January 2027, with early application permitted."
    effective = _key_date_manifest(database, "effective", "effective_date", "2027-01-01", "1 January 2027", conditions)
    submission = _key_date_manifest(database, "submission", "submission", "2027-04-15", "15 April 2027",
        "The portal opens by 30 March 2027 for organizations to submit metadata by 15 April 2027.")
    conference = _manifest(database, kind="pdf_meeting", identity="conference", occurrence="conference-occ",
        fields={"name": "Climate conference", "event_type": "conference", "start_date": "2027-06-10",
            "end_date": "2027-06-12", "date_precision": "day"}, body="Climate conference\n10–12 June 2027")
    before = public_revision(database)
    staged = _ingest(database, tmp_path, [effective, submission, conference])
    assert staged["status"] == "staged" and public_revision(database) == before
    reader = _reader(database, tmp_path)
    assert reader.pdf_calendar_items_all() == []
    receipts = [_review(database, tmp_path, row["candidate_sha256"]) for row in staged["results"]]
    approval = {"lifecycle_root": tmp_path/"runs", "queue_dir": tmp_path/"queue", "backup_dir": tmp_path/"backups", "apply": True}
    assert approve_owner_check(database, receipts, **approval)["status"] == "approved"
    repeat = approve_owner_check(database, receipts, **approval)
    assert repeat["backup_path"] is None and all(row["status"] == "no-op" for row in repeat["results"])
    assert public_revision(database) != before
    expected = ["effective-occ", "submission-occ", "conference-occ"]

    def assert_records(records):
        assert [row["occurrence_id"] for row in records] == expected
        first, second, third = records
        assert first["kind"] == first["event_type"] == "effective_date"
        assert first["raw_date"] == conditions and first["start_date"] == "2027-01-01"
        assert first.get("deadline_date") is None and first.get("organizer") is None
        assert second["kind"] == second["event_type"] == "deadline" and second["deadline_type"] == "submission"
        assert second.get("start_date") is None and second["deadline_date"] == "2027-04-15"
        assert third["event_type"] == "conference" and "PRIVATE" not in json.dumps(records)
        assert first["source_urls"] == ["https://example.org/effective"]

    def assert_reader(current):
        assert_records(current.pdf_calendar_items_all())
        assert_records(current.pdf_report(DOC)["calendar_items"])
        assert_records(current.meetings_all(base_date="2027-01-01"))
        assert current.pdf_calendar_items(query="submission deadline")["items"][0]["occurrence_id"] == "submission-occ"
        assert current.meetings(base_date="2027-01-02", query="effective date")["items"] == []
        assert [row["occurrence_id"] for row in current.meetings(base_date="2027-04-16")["items"]] == ["conference-occ"]

    assert_reader(reader)
    with reader.public_snapshot():
        assert_reader(reader)
        assert [value for kind, value in reader.pdf_report_module_catalog(DOC) if kind == "calendar"] == expected
    root = tmp_path/"static"
    (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    assert_reader(RegistryReader.from_public_export(root))
    with display_snapshot(reader) as stored:
        assert_records(stored.pdf_calendar(page=1, page_size=20)["items"])
        assert_records(stored.report(DOC, pdf=True)["calendar_items"])
        assert stored.meetings(page=1, page_size=20, base_date="2027-01-01", query="submission deadline")["items"][0]["occurrence_id"] == "submission-occ"
    first, second, _ = reader.pdf_calendar_items_all()
    pages = public_wiki_pages(database)
    markdown = pages["registry-meetings.md"]
    for item, line in [(first, "Effective date: 2027-01-01"), (second, "Submission deadline: 2027-04-15")]:
        assert line in markdown and item["raw_date"] in markdown
        assert _event_date_evidence(item, {"excerpt": markdown}) == ([], [])
        assert len(rows := _key_date_rows(item)) == 1 and line.split(":")[0] in rows[0][1]
    knowledge = _rendered_owner_knowledge_base(tmp_path, pages)
    assert any("Effective date: 2027-01-01" in chunk.text for chunk in knowledge.chunks)
    assert any("Submission deadline: 2027-04-15" in chunk.text for chunk in knowledge.chunks)
    response = AgenticWikiResponder(tmp_path/"rendered-wiki", tmp_path/"empty-sources")
    response.client = None
    response.chat_evidence.reader_factory = lambda: reader
    for date_type, item, date, previous_day, next_day in (
            ("effective dates", first, "2027-01-01", "2026-12-31", "2027-01-02"),
            ("submission deadlines", second, "2027-04-15", "2027-04-14", "2027-04-16")):
        for question, day, visible in ((f"Show upcoming {date_type}", previous_day, True),
                (f"Show upcoming {date_type}", date, True),
                (f"Show upcoming {date_type}", next_day, False), (f"Show {date_type}", next_day, True)):
            turn = EvidenceTurn(response.chat_evidence, question, None, [])
            turn.now = datetime.fromisoformat(day + "T12:00:00").replace(tzinfo=timezone.utc)
            evidence = turn.search_knowledge(question)
            if not visible:
                assert evidence == []
                continue
            entry, = evidence
            assert entry["source"]["date"] == date and entry["source"]["date_kind"] == "event_date"
            assert entry["source"]["event_type"] == item["event_type"]
            assert entry["source"]["source_urls"] == item["source_urls"] and item["raw_date"] in entry["text"]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall() == originals
        assert db.execute("SELECT sql FROM sqlite_master WHERE name='climate_events'").fetchone() == core_schema


@pytest.mark.parametrize("change", ["native_meeting", "different_url", "unrelated_context", "missing_action", "range", "missing_conditions"])
def test_pdf_effective_date_rejects_unbound_or_nonpoint_evidence(tmp_path, change):
    from climate_registry.owner_checks import validate_observation

    database = _database(tmp_path)
    _pdf_pair(database)
    quote = "1–2 January 2027" if change == "range" else "1 January 2027"
    text = f"Officially effective from {quote}."
    entry = _key_date_manifest(database, "target", "effective_date", "2027-01-01", quote, text)["observations"][0]
    target = entry["target"]
    if change == "native_meeting":
        target["entity_kind"] = "meeting"
    elif change == "different_url":
        entry["capture"]["requested_url"] = "https://example.org/other"
    elif change == "unrelated_context":
        entry["field_evidence"]["start_date"]["record_context"] = entry["public_fields"]["name"]
    elif change == "missing_action":
        entry["field_evidence"]["event_type"]["excerpt"] = "Officially"
    elif change == "missing_conditions":
        entry["public_fields"].pop("raw_date")
        entry["field_evidence"].pop("raw_date")
    with pytest.raises(ValueError):
        validate_observation(target, entry)


@pytest.mark.parametrize("change", ["native_meeting", "missing_cutoff"])
def test_pdf_submission_deadline_requires_pdf_scope_and_cutoff(tmp_path, change):
    from climate_registry.owner_checks import validate_observation

    database = _database(tmp_path)
    _pdf_pair(database)
    wording = "Submit information by 30 March 2027." if change == "native_meeting" else "Submitters may start to submit on 30 March 2027."
    entry = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", wording)["observations"][0]
    if change == "native_meeting":
        entry["target"]["entity_kind"] = "meeting"
    with pytest.raises(ValueError):
        validate_observation(entry["target"], entry)


@pytest.mark.parametrize("label,date,quote,conditions,leading,trailing", [
    ("effective_date", "2027-01-01", "1 January 2027", "The draft standard is not effective on 1 January 2027.", "", ""),
    ("effective_date", "2027-01-01", "1 January 2027",
        "The board meets on 1 January 2027 and the final standard becomes effective on 1 February 2027.", "", ""),
    ("effective_date", "2027-01-01", "1 January 2027",
        "The transitional rule is effective from 1 January 2027 through 31 December 2027.", "", ""),
    ("effective_date", "2027-01-01", "1 January 2027", "The rule becomes effective on 1 January 2027",
        "", "\nthrough 31 December 2027."),
    ("submission", "2027-03-30", "30 March 2027",
        "The portal opens by 30 March 2027 for organizations to submit metadata by 15 April 2027.", "", ""),
    ("submission", "2027-03-30", "30 March 2027",
        "Organizations must not submit metadata by 30 March 2027.", "", ""),
    ("submission", "2027-03-30", "30 March 2027", "No organization is required to submit by 30 March 2027.", "", ""),
    ("submission", "2027-03-30", "30 March 2027",
        "submit metadata by 30 March 2027.", "Organizations must not normally\n", ""),
    ("submission", "2027-03-30", "30 March 2027",
        "Organizations submit metadata by 15 April 2027 but the portal opens by 30 March 2027.", "", ""),
])
def test_pdf_key_date_from_wrong_action_cannot_be_staged(tmp_path, label, date, quote, conditions, leading, trailing):
    from climate_registry.errors import RegistryInputError
    from climate_registry.publication import public_revision

    database = _database(tmp_path)
    _pdf_pair(database)
    manifest = _key_date_manifest(database, "target", label, date, quote, conditions)
    if leading or trailing:
        entry = manifest["observations"][0]
        _replace_owner_capture(entry, entry["public_fields"]["name"] + "\n" + leading + conditions + trailing)
    before = public_revision(database)
    with pytest.raises(RegistryInputError, match="affirmative effective or submission deadline action"):
        _ingest(database, tmp_path, manifest)
    assert public_revision(database) == before and _reader(database, tmp_path).pdf_calendar_items_all() == []
    assert not list((tmp_path/"backups").glob("*"))


@pytest.mark.parametrize("clause,leading,trailing", [
    ("The guidance is effective on 1 January 2027.",
        "The amendments are effective on 1 January 2028.\n\nSeparate climate disclosure guidance\n", ""),
    ("The amendments are effective on 1 January 2027.",
        "The amendments are effective on 1 January 2028.\n\nSeparate amendments to another standard\n", ""),
    ("The amendments are effective on 1 January 2027.",
        "The amendments are effective on 1 January 2028.\n\n", ""),
    ("The early application guidance for Amendments to Greenhouse Gas Emissions Disclosures is effective on 1 January 2027.", "", ""),
    ("If adopted, the amendments take effect on 1 January 2027.", "", ""),
    ("The amendments take effect on 1 January 2027.", "If adopted,\n", ""),
    ("The amendments are effective on 1 January 2027 only if the proposal is approved.", "", ""),
    ("The amendments are effective on 1 January 2027 contingent upon final regulatory approval.", "", ""),
    ("The amendments are effective on 1 January 2027", "",
        "\nonly for entities that elect early application. All other entities apply them from 1 January 2028."),
    ("The amendments are effective on 1 January 2027.", "",
        "\nOnly for entities that elect early application."),
    ("The amendments are effective on 1 January 2027.", "",
        "\nFor entities that elect early application."),
    ("The amendments are effective on 1 January 2027.", "",
        "\nThis date is subject to final regulatory approval."),
    ("The amendments are effective on 1 January 2027.", "",
        "\nThis date applies only to entities that elect early application."),
])
def test_pdf_effective_date_requires_its_own_subject_and_full_source_clause(tmp_path, clause, leading, trailing):
    database = _database(tmp_path)
    name = "Amendments to Greenhouse Gas Emissions Disclosures"
    _pdf_pair(database, target_extra={"name": name})
    manifest = _key_date_manifest(database, "target", "effective_date", "2027-01-01", "1 January 2027", clause)
    entry = manifest["observations"][0]
    _replace_owner_capture(entry, f"{name}\n{leading}{clause}{trailing}")
    if "take effect" in clause:
        entry["field_evidence"]["event_type"]["excerpt"] = "take effect"
    with pytest.raises(RegistryInputError, match="affirmative effective or submission deadline action for the same matter"):
        _ingest(database, tmp_path, manifest)
    assert _reader(database, tmp_path).pdf_calendar_items_all() == []


def test_pdf_submission_deadline_uses_the_matching_object_and_explicit_host(tmp_path):
    database = _database(tmp_path)
    name = "Adaptation indicator metadata"
    _pdf_pair(database, target_extra={"name": name})
    clause = "Organizations may submit questions by 30 March 2027, but must submit metadata by 15 April 2027."
    wrong_matter = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", clause)
    with pytest.raises(RegistryInputError, match="affirmative effective or submission deadline action for the same matter"):
        _ingest(database, tmp_path, wrong_matter)
    manifest = _key_date_manifest(database, "target", "submission", "2027-04-15", "15 April 2027", clause)
    entry = manifest["observations"][0]
    entry["public_fields"]["organizer"] = "Climate Data Office"
    role = f"The {name} submission is hosted by Climate Data Office"
    for excerpt, context in (
            ("Published by Climate Data Office.", "Published by Climate Data Office."),
            ("Climate Data Office hosts a different submission.", "Climate Data Office hosts a different submission."),
            (role, role + " only if the board approves the request."),
            (role, role + ".\nThe hosting arrangement is conditional on board approval."),
            (role + ".", role + ".\nThe hosting arrangement is conditional on board approval."),
            (role + ".", role + ".\nThis appointment is subject to board approval.")):
        entry["field_evidence"]["organizer"] = {"value": "Climate Data Office", "excerpt": excerpt, "record_context": context}
        _replace_owner_capture(entry, f"{name}\n{context}\n{clause}")
        with pytest.raises(RegistryInputError, match="organizer must be explicitly identified"):
            _ingest(database, tmp_path, manifest)
    reader = _reader(database, tmp_path)
    assert reader.pdf_calendar_items_all() == []
    role += "."
    entry["field_evidence"]["organizer"].update(excerpt=role, record_context=role)
    _replace_owner_capture(entry, f"{name}\n{role}\n{clause}")
    staged = _ingest(database, tmp_path, manifest)
    assert reader.pdf_calendar_items_all() == []
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    published, = reader.pdf_calendar_items_all()
    assert published["deadline_date"] == "2027-04-15"
    assert published["organizer"] == "Climate Data Office"


def test_pdf_submission_object_cannot_inherit_a_different_sections_title(tmp_path):
    database = _database(tmp_path)
    name = "Adaptation indicator metadata"
    _pdf_pair(database, target_extra={"name": name})
    wrong = "Organizations may submit metadata by 30 March 2027."
    other = "Organizations must submit adaptation indicator metadata by 15 April 2027."
    manifest = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", wrong)
    entry = manifest["observations"][0]
    for boundary in ("\n", "\n\n"):
        _replace_owner_capture(entry, f"{name}\n{other}{boundary}Emissions inventory\n{wrong}")
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, manifest)
    assert _reader(database, tmp_path).pdf_calendar_items_all() == []


def test_pdf_submission_date_separates_feedback_from_the_required_material(tmp_path):
    database = _database(tmp_path)
    name = "Adaptation indicator metadata"
    _pdf_pair(database, target_extra={"name": name})
    comments = "Organizations may submit comments on adaptation indicator metadata by 30 March 2027."
    forms = "Organizations must submit adaptation indicator metadata by 15 April 2027."
    body = f"{name}\n{comments}\n{forms}"
    wrong = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", comments)
    _replace_owner_capture(wrong["observations"][0], body)
    with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
        _ingest(database, tmp_path, wrong)
    correct = _key_date_manifest(database, "target", "submission", "2027-04-15", "15 April 2027", forms)
    _replace_owner_capture(correct["observations"][0], body)
    result = _ingest(database, tmp_path, correct)
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    record, = _reader(database, tmp_path).pdf_calendar_items_all()
    assert record["deadline_date"] == "2027-04-15"


@pytest.mark.parametrize("name,quote,date,paragraph", [
    ("methodologies relevant to the Belém Adaptation Indicators", "30 March 2027", "2027-03-30", 18),
    ("voluntarily testing and using the Belém Adaptation", "31 August\n2027", "2027-08-31", 4),
])
def test_pdf_submission_object_after_date_uses_the_correct_unfccc_paragraph(tmp_path, name, quote, date, paragraph):
    from climate_registry.publication import public_wiki_pages

    # Official CMA8 decision paragraphs 4 and 18 in their archived rendered form.
    clauses = {
        4: ("4. Invites Parties to submit via the submission portal3 on a rolling basis until 31 August\n"
            "2027 information on their experience of voluntarily testing and using the Belém Adaptation\n"
            "Indicators, including any challenges, gaps and needs;"),
        18: ("18. Recalls paragraph 25 of decision 12/CMA.7 and invites international organizations\n"
            "and agencies to submit via the submission portal by 30 March 2027 information on metadata\n"
            "and methodologies relevant to the Belém Adaptation Indicators;"),
    }
    body = "\n\n".join(clauses.values())
    url = "https://unfccc.int/sites/default/files/resource/CMA8_9a_GGA_AUV.pdf"
    database = _database(tmp_path)
    _pdf_pair(database, target_extra={"name": name, "source_urls": [url]})
    manifest = _key_date_manifest(database, "target", "submission", date, quote, clauses[paragraph], name=name)
    entry = manifest["observations"][0]
    _replace_owner_capture(entry, body)
    if paragraph == 18:
        broad_name = "Belém Adaptation Indicators"
        ambiguous = _key_date_manifest(database, "target", "submission", date, quote, clauses[paragraph], name=broad_name)
        ambiguous_entry = ambiguous["observations"][0]
        _replace_owner_capture(ambiguous_entry, body)
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, ambiguous)
        # A capture from the final source cannot be written against a different requested URL.
        wrong_url = deepcopy(manifest)
        wrong_url["observations"][0]["capture"]["requested_url"] = "https://example.org/old-draft"
        with pytest.raises(RegistryInputError, match="capture requested URL differs from observation"):
            _ingest(database, tmp_path, wrong_url)
    result = _ingest(database, tmp_path, manifest)
    reader = _reader(database, tmp_path)
    assert reader.pdf_calendar_items_all() == []
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    published, = reader.pdf_calendar_items_all()
    assert published["deadline_date"] == date and published["name"] == name
    assert published["raw_date"] == clauses[paragraph] and published["source_urls"] == [url]
    assert published.get("organizer") is None
    assert clauses[paragraph] in public_wiki_pages(database)["registry-meetings.md"]


def test_pdf_effective_date_keeps_a_literal_cross_line_condition(tmp_path):
    database = _database(tmp_path)
    name = "Amendments to Greenhouse Gas Emissions Disclosures"
    _pdf_pair(database, target_extra={"name": name})
    clause = f"{name} are effective on 1 January 2027,\nwith early application permitted."
    manifest = _key_date_manifest(database, "target", "effective_date", "2027-01-01", "1 January 2027", clause)
    result = _ingest(database, tmp_path, manifest)
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    published, = _reader(database, tmp_path).pdf_calendar_items_all()
    assert published["raw_date"] == clause


def test_pdf_effective_date_keeps_early_adopter_scope_and_rejects_superseded_date(tmp_path):
    database = _database(tmp_path)
    name = "Amendments to Greenhouse Gas Emissions Disclosures"
    _pdf_pair(database, target_extra={"name": name})
    original = f"{name} are effective on 1 January 2027."
    scope = ("Early adopters are the only entities eligible to apply the amendments on that date. "
        "All other entities must apply them from 1 January 2028.")
    moved = "The board has since moved the effective date to 1 January 2028."
    for excerpt, body in ((original, f"{original}\n{scope}"), (original.rstrip("."), f"{original}\n{scope}"),
            (original, f"{original}\n{moved}"), (f"{original}\n{moved}", f"{original}\n{moved}")):
        manifest = _key_date_manifest(database, "target", "effective_date", "2027-01-01", "1 January 2027", excerpt)
        _replace_owner_capture(manifest["observations"][0], body)
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, manifest)
    full = f"{original}\n{scope}"
    manifest = _key_date_manifest(database, "target", "effective_date", "2027-01-01", "1 January 2027", full)
    result = _ingest(database, tmp_path, manifest)
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    record, = _reader(database, tmp_path).pdf_calendar_items_all()
    assert record["start_date"] == "2027-01-01" and record["raw_date"] == full


@pytest.mark.parametrize("label,old_date,old_literal,new_date,new_literal,original,correction,correction_first", [
    ("submission", "2027-03-30", "30 March 2027", "2027-04-15", "15 April 2027",
        "Organizations must submit adaptation indicator metadata by 30 March 2027.",
        "The deadline has been extended to 15 April 2027.", False),
    ("submission", "2027-03-30", "30 March 2027", "2027-04-15", "15 April 2027",
        "Organizations must submit adaptation indicator metadata by 30 March 2027.",
        "The submission deadline for adaptation indicator metadata has been extended to 15 April 2027.", False),
    ("submission", "2027-03-30", "30 March 2027", "2027-04-15", "15 April 2027",
        "Organizations must submit adaptation indicator metadata by 30 March 2027.",
        "The submission deadline for adaptation indicator metadata has been extended from 30 March 2027 to 15 April 2027.", False),
    ("submission", "2027-03-30", "30 March 2027", "2027-04-15", "15 April 2027",
        "Organizations must submit adaptation indicator metadata by 30 March 2027.",
        "The submission deadline for adaptation indicator metadata has been extended until 15 April 2027.", False),
    ("submission", "2027-03-30", "30 March 2027", "2027-04-15", "15 April 2027",
        "Organizations must submit adaptation indicator metadata by 30 March 2027.",
        "The submission deadline for adaptation indicator metadata has been extended to 15 April 2027.", True),
    ("effective_date", "2027-01-01", "1 January 2027", "2028-01-01", "1 January 2028",
        "Amendments to Greenhouse Gas Emissions Disclosures are effective on 1 January 2027.",
        "The effective date is now 1 January 2028, with early application permitted.", False),
    ("effective_date", "2027-01-01", "1 January 2027", "2028-01-01", "1 January 2028",
        "Amendments to Greenhouse Gas Emissions Disclosures are effective on 1 January 2027.",
        "The effective date has been deferred from 1 January 2027 to 1 January 2028.", False),
])
def test_pdf_key_date_uses_the_corrected_value_and_continuous_evidence(
        tmp_path, label, old_date, old_literal, new_date, new_literal, original, correction, correction_first):
    database = _database(tmp_path)
    _pdf_pair(database)
    full = f"{correction}\n{original}" if correction_first else f"{original}\n{correction}"
    for excerpt in (original, full):
        manifest = _key_date_manifest(database, "target", label, old_date, old_literal, excerpt)
        entry = manifest["observations"][0]
        _replace_owner_capture(entry, f"{entry['public_fields']['name']}\n{full}")
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, manifest)
    standalone = _key_date_manifest(database, "target", label, new_date, new_literal, correction)
    entry = standalone["observations"][0]
    _replace_owner_capture(entry, f"{entry['public_fields']['name']}\n{full}")
    with pytest.raises(RegistryInputError):
        _ingest(database, tmp_path, standalone)
    manifest = _key_date_manifest(database, "target", label, new_date, new_literal, full)
    result = _ingest(database, tmp_path, manifest)
    reader = _reader(database, tmp_path)
    assert reader.pdf_calendar_items_all() == []
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    record, = reader.pdf_calendar_items_all()
    assert record["raw_date"] == full
    assert (record.get("deadline_date") or record["start_date"]) == new_date


def test_pdf_submission_correction_preserves_the_published_version_until_approved(tmp_path):
    from datetime import datetime, timezone
    from agentic_wiki import AgenticWikiResponder
    from agentic_wiki.chat_evidence import EvidenceTurn

    database = _database(tmp_path)
    _pdf_pair(database)
    original = "Organizations must submit adaptation indicator metadata by 30 March 2027."
    other = "The submission deadline for emissions data has been extended to 9 April 2027."
    initial = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", original)
    entry = initial["observations"][0]
    _replace_owner_capture(entry, f"{entry['public_fields']['name']}\n{other}\n{original}\n{other}")
    approval = {"lifecycle_root": tmp_path/"runs", "queue_dir": tmp_path/"queue",
        "backup_dir": tmp_path/"backups", "apply": True}
    wrong = _key_date_manifest(database, "target", "submission", "2027-04-09", "9 April 2027", f"{original}\n{other}")
    with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
        _ingest(database, tmp_path, wrong)
    staged = _ingest(database, tmp_path, initial)
    first_page = _reader(database, tmp_path)
    assert first_page.pdf_calendar_items_all() == []
    assert approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]), **approval)[
        "status"] == "approved"

    prior = "The deadline has been extended to 15 April 2027."
    latest = "The submission deadline for adaptation indicator metadata is now 20 April 2027."
    full = f"{original}\n{prior}\n{latest}"
    outdated = _key_date_manifest(database, "target", "submission", "2027-04-15", "15 April 2027", full)
    with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
        _ingest(database, tmp_path, outdated)
    corrected = _key_date_manifest(database, "target", "submission", "2027-04-20", "20 April 2027", full)
    corrected["checked_at"] = "2026-10-15T23:02:00Z"
    corrected["observations"][0]["capture"]["captured_at"] = "2026-10-15T23:01:00Z"
    staged = _ingest(database, tmp_path, corrected)
    assert first_page.pdf_calendar_items_all()[0]["deadline_date"] == "2027-03-30"
    assert "Submission deadline: 2027-03-30" in public_wiki_pages(database)["registry-meetings.md"]
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    receipt["reviewed_at"] = "2026-10-15T23:03:00Z"
    assert approve_owner_check(database, receipt, **approval)["status"] == "approved"
    assert first_page.pdf_calendar_items_all()[0]["deadline_date"] == "2027-04-20"
    assert first_page.pdf_report(DOC)["calendar_items"][0]["raw_date"] == full
    pages = public_wiki_pages(database)
    assert "Submission deadline: 2027-04-20" in pages["registry-meetings.md"]
    assert full in pages["registry-meetings.md"]
    _rendered_owner_knowledge_base(tmp_path, pages)
    response = AgenticWikiResponder(tmp_path/"rendered-wiki", tmp_path/"empty-sources")
    response.client = None
    response.chat_evidence.reader_factory = lambda: first_page
    question = "Show upcoming submission deadlines"
    turn = EvidenceTurn(response.chat_evidence, question, None, [])
    turn.now = datetime(2027, 4, 16, 12, tzinfo=timezone.utc)
    evidence, = turn.search_knowledge(question)
    assert evidence["source"]["date"] == "2027-04-20" and full in evidence["text"]


def test_pdf_submission_correction_with_a_conflicting_prior_date_needs_review(tmp_path):
    database = _database(tmp_path)
    _pdf_pair(database)
    original = "Organizations must submit adaptation indicator metadata by 30 March 2027."
    correction = ("The submission deadline for adaptation indicator metadata "
        "has been extended from 10 March 2027 to 15 April 2027.")
    full = f"{correction}\n{original}"
    for date, literal, excerpt in (("2027-03-30", "30 March 2027", original),
            ("2027-04-15", "15 April 2027", full)):
        manifest = _key_date_manifest(database, "target", "submission", date, literal, excerpt)
        entry = manifest["observations"][0]
        _replace_owner_capture(entry, f"{entry['public_fields']['name']}\n{full}")
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, manifest)
    assert _reader(database, tmp_path).pdf_calendar_items_all() == []


@pytest.mark.parametrize("correction_first", [False, True])
@pytest.mark.parametrize("instructions", [
    "The reporting template is available in the submission portal.",
    "The submission portal for adaptation indicator metadata opens on 1 March 2027.",
    "The portal for organizations to submit adaptation indicator metadata opens by 1 March 2027.",
])
def test_pdf_submission_correction_can_span_portal_instructions_in_the_same_paragraph(
        tmp_path, correction_first, instructions):
    database = _database(tmp_path)
    name = "Adaptation indicator metadata"
    _pdf_pair(database, target_extra={"name": name})
    old = "Organizations must submit adaptation indicator metadata by 30 March 2027."
    correction = ("The submission deadline for adaptation indicator metadata "
        "has been extended from 30 March 2027 to 15 April 2027.")
    clauses = (correction, instructions, old) if correction_first else (old, instructions, correction)
    wording = "\n".join(clauses)
    body = f"{name}\n{wording}"
    outdated = _key_date_manifest(database, "target", "submission", "2027-03-30", "30 March 2027", old)
    _replace_owner_capture(outdated["observations"][0], body)
    with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
        _ingest(database, tmp_path, outdated)
    if "1 March 2027" in instructions:
        opening = _key_date_manifest(database, "target", "submission", "2027-03-01", "1 March 2027", wording)
        with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
            _ingest(database, tmp_path, opening)
    corrected = _key_date_manifest(database, "target", "submission", "2027-04-15", "15 April 2027", wording)
    result = _ingest(database, tmp_path, corrected)
    reader = _reader(database, tmp_path)
    assert reader.pdf_calendar_items_all() == []
    receipt = _review(database, tmp_path, result["candidate_sha256"])
    approval = approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)
    assert approval["status"] == "approved"
    row, = reader.pdf_calendar_items_all()
    assert row["deadline_date"] == "2027-04-15" and row["raw_date"] == wording


@pytest.mark.parametrize("intervening,corrected_matter", [
    ("The reporting template is in the submission portal.", "emissions inventory data"),
    ("The reporting template is in the submission portal.\n\n", "adaptation indicator metadata"),
    ("Other organizations must submit emissions inventory data by 30 March 2027.", "adaptation indicator metadata"),
    ("The reporting template is in the submission portal.\n2. Additional instructions", "adaptation indicator metadata"),
])
def test_pdf_submission_correction_cannot_bridge_another_matter_or_section(tmp_path, intervening, corrected_matter):
    database = _database(tmp_path)
    name = "Adaptation indicator metadata"
    _pdf_pair(database, target_extra={"name": name})
    original = "Organizations must submit adaptation indicator metadata by 30 March 2027."
    correction = f"The submission deadline for {corrected_matter} has been extended from 30 March 2027 to 15 April 2027."
    wording = f"{original}\n{intervening}\n{correction}"
    manifest = _key_date_manifest(database, "target", "submission", "2027-04-15", "15 April 2027", wording)
    with pytest.raises(RegistryInputError, match="same matter with its full conditions"):
        _ingest(database, tmp_path, manifest)
    assert _reader(database, tmp_path).pdf_calendar_items_all() == []


@pytest.mark.parametrize("name,literal,day,clause", [
    ("submissions on workshops", "28 February 2027", "2027-02-28",
        "Invites Parties to submit via the submission portal by 28 February 2027 further\n"
        "submissions on workshops in response to the invitation in paragraph 30 of decision 12/CMA.7;"),
    ("scope of the terms of reference for the review", "30 September\n2027", "2027-09-30",
        "Invites Parties and observers to submit via the submission portal by 30 September\n"
        "2027 views on the scope of the terms of reference for the review of the United Arab Emirates\n"
        "Framework for Global Climate Resilience;"),
])
def test_pdf_submission_accepts_the_named_workshop_or_review_input(tmp_path, name, literal, day, clause):
    database = _database(tmp_path)
    _pdf_pair(database, target_extra={"name": name})
    manifest = _key_date_manifest(database, "target", "submission", day, literal, clause, name=name)
    staged = _ingest(database, tmp_path, manifest)
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    assert approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    result, = _reader(database, tmp_path).pdf_calendar_items_all()
    assert result["deadline_date"] == day and result["name"] == name and result["raw_date"] == clause


def test_pdf_effective_date_links_the_exact_original_standard_version_and_checks_its_effective_column(tmp_path):
    database = _database(tmp_path)
    title = "Corporate Net-Zero Standard Version 2.0"
    original = "https://example.org/consultation"
    landing = "https://example.org/standards"
    document = "https://files.example.org/final-v2.pdf"
    _pdf_pair(database, target_extra={"name": title + " takes effect", "source_urls": [original]})
    header = "                       Release          Effective"
    row = " 2.0  Full revision    June 11,         February 1,\n      Final text       2026             2027"
    source = f"{title}\n\fVERSION HISTORY\n{header}\n{row}\n"
    body = f'<html><a href="{document}">{title}</a></html>'.encode()
    candidate = _key_date_manifest(database, "target", "effective_date", "2027-02-01", row, row, name=title)
    entry = candidate["observations"][0]
    entry["capture"].update(requested_url=document, final_url=document)
    _replace_owner_capture(entry, source)
    entry["field_evidence"]["event_type"].update(excerpt="Effective", record_context=header)
    entry["source_identity"] = {"kind": "official_version_link", "link_title": title,
        "origin_capture": {"requested_url": original, "final_url": landing, "captured_at": "2026-10-15T22:58:00Z",
            "status": 200, "history": [{"status": 301, "url": original, "location": landing}],
            "bytes_base64": base64.b64encode(body).decode(), "sha256": hashlib.sha256(body).hexdigest()}}
    tampered = deepcopy(candidate)
    tampered["observations"][0]["capture"].update(requested_url=document + "?wrong", final_url=document + "?wrong")
    with pytest.raises(RegistryInputError, match="does not link the named version"):
        _ingest(database, tmp_path, tampered)
    tampered = deepcopy(candidate)
    change = tampered["observations"][0]
    change["public_fields"]["start_date"] = change["field_evidence"]["start_date"]["value"] = "2026-06-11"
    with pytest.raises(RegistryInputError, match="effective day in the approved version row"):
        _ingest(database, tmp_path, tampered)
    staged = _ingest(database, tmp_path, candidate)
    assert _reader(database, tmp_path).pdf_calendar_items_all() == []
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    assert approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    published, = _reader(database, tmp_path).pdf_calendar_items_all()
    assert published["start_date"] == "2027-02-01"
    assert published["source_urls"] == [document] and published["original_source_url"] == original


def test_pdf_relative_cma_deadline_keeps_literal_date_and_public_derivation_distinct(tmp_path, monkeypatch):
    import api_server
    from fastapi.testclient import TestClient

    database = _database(tmp_path)
    name = "technical task force to submit to the secretariat its outputs"
    original = "https://docs.unfccc.int/decision.pdf"
    agenda = "https://unfccc.int/venues.pdf"
    _pdf_pair(database, target_extra={"name": "GGA technical task force final outputs", "source_urls": [original]})
    session = "the ninth session of the Conference of the Parties serving as the meeting of the Parties to the Paris Agreement"
    quoted = "four weeks prior to " + session
    clause = f"27. Also requests the {name} referred to in paragraph 26 above by no later than {quoted};"
    schedule = (f"6. Accepts the offer of Ethiopia to host {session} in Addis Ababa "
        "from Monday, 8 November, to Friday, 19 November 2027;")
    agenda_body = schedule.encode()
    candidate = _key_date_manifest(database, "target", "submission", "2027-10-11", quoted, clause, name=name)
    entry = candidate["observations"][0]
    entry["source_identity"] = {"kind": "relative_cma_deadline", "anchor_excerpt": schedule,
        "anchor_capture": {"requested_url": agenda, "final_url": agenda, "captured_at": "2026-10-15T22:58:00Z",
            "title": "Dates and venues of future sessions", "tool": "fixture-text", "text": schedule,
            "bytes_base64": base64.b64encode(agenda_body).decode(), "sha256": hashlib.sha256(agenda_body).hexdigest()}}
    wrong = deepcopy(candidate)
    change = wrong["observations"][0]
    change["public_fields"]["deadline_date"] = change["field_evidence"]["deadline_date"]["value"] = "2027-10-12"
    with pytest.raises(RegistryInputError, match="exactly four weeks before"):
        _ingest(database, tmp_path, wrong)
    staged = _ingest(database, tmp_path, candidate)
    receipt = _review(database, tmp_path, staged["candidate_sha256"])
    assert approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs", queue_dir=tmp_path/"queue",
        backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    reader = _reader(database, tmp_path)
    published, = reader.pdf_calendar_items_all()
    assert published["deadline_date"] == "2027-10-11" and published["raw_date"] == clause
    assert published["deadline_derivation"] == {"anchor_date": "2027-11-08", "anchor_url": agenda, "weeks_before": 4}
    wiki = public_wiki_pages(database)["registry-meetings.md"]
    assert "Derived submission deadline: 2027-10-11" in wiki and agenda in wiki and clause in wiki
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    client = TestClient(api_server.app)
    url = f"/api/registry/pdf-intake/reports/{DOC}"
    full = client.get(url)
    page = client.get(url, params={"page": 1, "page_size": 5})
    assert full.status_code == page.status_code == 200
    paginated, = page.json()["calendar_items"]
    assert paginated["deadline_date"] == published["deadline_date"] and paginated["raw_date"] == clause
    assert paginated["deadline_derivation"] == full.json()["calendar_items"][0]["deadline_derivation"] == published["deadline_derivation"]
    assert paginated["source_urls"] == [original]
    if node := shutil.which("node"):
        payload = tmp_path/"approved-pdf-page.json"
        payload.write_text(page.text, encoding="utf-8")
        script = Path(__file__).with_name("test_pdf_report_pagination.mjs")
        subprocess.run([node, str(script), str(payload)], cwd=script.parent.parent, check=True)


def _source_less_pdf_meeting_manifest(database, tmp_path, *, pdf_name="IAIS Annual Conference 2027",
        public_name="IAIS Annual Conference 2027"):
    _pdf_pair(database, target_extra={"source_urls": [], "name": pdf_name})
    with sqlite3.connect(database) as db:
        stage_entities(db)
    fields = {"name": public_name, "raw_date": "10–12 June 2027",
        "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
        fields=fields, body=pdf_name + "\n10–12 June 2027\nOfficial event listing\n" + public_name)
    entry = manifest["observations"][0]
    entry["capture"]["requested_url"] = "https://example.org/official-dates"
    entry["capture"]["final_url"] = "https://example.org/official-dates"
    target = entry["target"]
    entry["source_identity"] = {"occurrence_id": target["occurrence_id"],
        "source_document_sha256": target["source_binding"]["source_document_sha256"],
        "excerpt": public_name + " appears in this official listing.",
        "reason": "This is the official source for the same event edition."}
    body = entry["capture"]["text"] + "\n" + entry["source_identity"]["excerpt"]
    entry["capture"].update(text=body, bytes_base64=base64.b64encode(body.encode()).decode(),
        sha256=hashlib.sha256(body.encode()).hexdigest())
    return manifest


def test_source_less_pdf_meeting_uses_frozen_identity_and_reviewed_capture_url(tmp_path):
    from climate_registry.publication import public_wiki_pages
    from agentic_wiki.chat_evidence import source_urls
    database = _database(tmp_path)
    manifest = _source_less_pdf_meeting_manifest(database, tmp_path)
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]),
        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    meeting = reader.meetings_all(base_date="2026-10-15")[0]
    assert meeting["checked_source_url"] == "https://example.org/official-dates"
    assert meeting["source_urls"] == ["https://example.org/official-dates"]
    assert source_urls(meeting) == ["https://example.org/official-dates"]
    markdown = public_wiki_pages(database)["registry-meetings.md"]
    assert "[checked source](https://example.org/official-dates)" in markdown
    assert "[]()" not in markdown and "Original PDF/source link (provenance): []()" not in markdown
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    from_static = RegistryReader.from_public_export(root)
    assert from_static.meetings_all(base_date="2026-10-15")[0]["checked_source_url"] == meeting["checked_source_url"]


@pytest.mark.parametrize("change", ["occurrence", "sha", "binding_sha", "excerpt", "name", "public_name", "reason", "missing"])
def test_source_less_pdf_meeting_identity_tampering_is_rejected_before_write(tmp_path, change):
    from climate_registry.owner_checks import validate_observation
    database = _database(tmp_path)
    manifest = _source_less_pdf_meeting_manifest(database, tmp_path)
    entry = manifest["observations"][0]
    identity = entry["source_identity"]
    if change == "occurrence": identity["occurrence_id"] = "other-occurrence"
    if change == "sha": identity["source_document_sha256"] = "0" * 64
    if change == "binding_sha": entry["target"]["source_binding"]["source_document_sha256"] = "0" * 64
    if change == "excerpt": identity["excerpt"] = "not captured"
    if change == "name": identity["excerpt"] = "Official listing for another event"
    if change == "public_name": entry["public_fields"]["name"] = "Another Conference"
    if change == "reason": identity["reason"] = "Reviewed a date"
    if change == "missing": entry.pop("source_identity")
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        validate_observation(entry["target"], entry)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_source_less_pdf_meeting_accepts_literal_official_name_when_pdf_name_is_abbreviated(tmp_path):
    from climate_registry.owner_checks import validate_observation
    database = _database(tmp_path)
    manifest = _source_less_pdf_meeting_manifest(database,
        tmp_path,
        pdf_name="CBD COP17, Yerevan, Armenia",
        public_name="Seventeenth meeting of the Conference of the Parties to the Convention on Biological Diversity (COP 17)")
    entry = manifest["observations"][0]
    outcome = validate_observation(entry["target"], entry)
    assert outcome["verification_status"] == "verified"
    assert "name" in outcome["excluded_fields"]
    assert entry["source_identity"]["excerpt"] in entry["capture"]["text"]


def test_linked_pdf_meeting_still_rejects_a_different_capture_url(tmp_path):
    from climate_registry.owner_checks import validate_observation
    database = _database(tmp_path)
    _pdf_pair(database)
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
        fields={"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027",
            "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"})
    entry = manifest["observations"][0]
    entry["capture"]["requested_url"] = "https://example.org/other-source"
    with pytest.raises(ValueError, match="capture requested URL differs"):
        validate_observation(entry["target"], entry)


def test_owner_reviewed_final_url_is_public_meeting_link_and_keeps_requested_url(tmp_path):
    from climate_registry.publication import public_wiki_pages
    database = _database(tmp_path)
    _pdf_pair(database)
    fields = {"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027", "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    final_url = "https://example.org/events/iais-2027"
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="IAIS Annual Conference 2027\n10–12 June 2027", final_url=final_url)
    result = _ingest(database, tmp_path, manifest)
    from climate_registry.publication import snapshot_entity
    from climate_registry.verification import evaluate_snapshot, public_snapshot_view
    with sqlite3.connect(database) as db:
        pending = snapshot_entity(db, "pdf_meeting", "target")
    pending_view = public_snapshot_view(pending, evaluate_snapshot(pending))
    pending_item = json.loads(next(row["item_json"] for row in pending_view["tables"]["pdf_intake_calendar_items"]
        if row["occurrence_id"] == "target-occ"))
    assert not pending_item.get("checked_source_url") and pending_item["source_urls"] == ["https://example.org/target"]
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]),
        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    meeting = reader.meetings_all(base_date="2026-10-15")[0]
    assert meeting["source_urls"] == [final_url]
    assert meeting["checked_source_url"] == final_url
    assert meeting["owner_agent_verification"]["source_url"] == "https://example.org/target"
    assert meeting["owner_agent_verification"]["final_url"] == final_url
    markdown = public_wiki_pages(database)["registry-meetings.md"]
    assert f"Source: [{final_url}]({final_url})" in markdown
    assert f"[checked source]({final_url})" in markdown
    assert "Original PDF/source link: https://example.org/target" in markdown
    assert "https://example.org/target" in markdown


def _owner_cop31_with_unchecked_report_reference(tmp_path, *, fields=None, final_url=None, body=None):
    database = _database(tmp_path)
    event = "event-bbd46b0b29e416ce0a7aaee3"
    primary = "pdf-event-occurrence-d70e47832e567b739824cbb4"
    association = "pdf-event-occurrence-78d86d45491aad0088458623"
    with sqlite3.connect(database) as db:
        for document, report_date in (("a"*64, "2026-08-24"), ("d"*64, "2026-09-28")):
            db.execute("INSERT INTO pdf_intake_documents(document_sha256,source_path,filename,media_type,size_bytes,extracted_text_sha256,document_json,imported_at,date_of_run) VALUES(?,?,?,'application/pdf',1,?,'{}',?,?)",
                (document, "/evidence/"+report_date+".pdf", report_date+".pdf", "b"*64, report_date, report_date))
        for occurrence, document, page in ((association, "a"*64, 8), (primary, "d"*64, 11)):
            item = {"event_id": event, "occurrence_id": occurrence, "name": "COP31",
                "source_document_sha256": document, "page": page, "source_urls": ["https://unfccc.int/cop31"],
                "raw_date": "PRIVATE old PDF date", "date_precision": "unknown", "summary": "PRIVATE unchecked PDF claim",
                "location": "PRIVATE unsupported venue", "kind": "event"}
            db.execute("INSERT INTO pdf_intake_calendar_items VALUES(?,?,?,?,?,'event',?,'unknown',NULL,NULL,?,?,NULL,?)",
                (occurrence, event, document, page, item["name"], item["raw_date"], item["summary"], "c"*64, json.dumps(item)))
        raw = db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall()
    fields = fields or {"name": "COP31", "raw_date": "9 to 20 November 2026", "start_date": "2026-11-09",
        "end_date": "2026-11-20", "date_precision": "day", "location": "Antalya, Türkiye"}
    manifest = _manifest(database, kind="pdf_meeting", identity=event, occurrence=primary, fields=fields,
        body=body or "COP31\n9 to 20 November 2026\nAntalya, Türkiye", final_url=final_url)
    for key in ("start_date", "end_date", "date_precision"):
        if key in fields:
            manifest["observations"][0]["field_evidence"][key]["excerpt"] = fields["raw_date"]
    if "deadline_date" in fields:
        manifest["observations"][0]["field_evidence"]["deadline_date"]["excerpt"] = "31 October 2026"
    staged = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]),
        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    return database, event, primary, association, fields, raw


def test_owner_meeting_report_reference_is_not_an_extra_global_event(tmp_path):
    from climate_registry.range_reports import _pdf_calendar_payload
    database, event, primary, association, fields, raw = _owner_cop31_with_unchecked_report_reference(tmp_path)
    reader = _reader(database, tmp_path)
    def check(current):
        rows = current.meetings_all(base_date="2026-01-01", include_unknown=True)
        assert len(rows) == 1 and rows[0]["event_id"] == event and rows[0]["occurrence_id"] == primary
        assert {key: rows[0][key] for key in fields} == fields
        assert rows[0]["verification_status"] == "verified" and not rows[0].get("metadata_only")
        paged = current.meetings(base_date="2026-01-01", include_unknown=True)
        assert paged["pagination"]["total"] == 1 and paged["verification_counts"]["unchecked"] == 0
        assert current.meetings(base_date="2026-01-01", verification_status="unchecked")["items"] == []
        assert current.meetings_all(base_date="2026-12-01", include_unknown=True) == []
        assert current.meetings(base_date="2026-12-01", include_unknown=True)["items"] == []
        observations = {row["occurrence_id"]: row for row in current.pdf_calendar_items_all()}
        assert set(observations) == {primary, association}
        reference = current.pdf_report("a"*64)["calendar_items"][0]
        assert reference["occurrence_id"] == association and reference["page"] == 8
        assert reference["source_document_sha256"] == "a"*64 and reference["metadata_only"]
        assert reference["verification_status"] == "unchecked" and not reference.get("name") and not reference.get("start_date")
        assert reference["verified_primary_reference"]["entity_id"] == event
        assert reference["verified_primary_display"]["name"] == "COP31"
        assert current.pdf_report("d"*64)["calendar_items"][0]["occurrence_id"] == primary
        calendar = _pdf_calendar_payload(current, base_date="2026-01-01")
        assert len(calendar["records"]) == 1 and calendar["records"][0]["occurrence_id"] == primary
        assert "PRIVATE" not in json.dumps([rows, observations, reference, calendar])
    check(reader)
    with reader.public_snapshot(): check(reader)
    with reader.public_snapshot(direct=True): check(reader)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    static = RegistryReader.from_public_export(root)
    check(static)
    # A previously exported reference must also stay out of global static lists.
    static.static_snapshot["meeting_records"].append(static.pdf_report("a"*64)["calendar_items"][0])
    check(static)
    pages = public_wiki_pages(database)
    assert pages["registry-meetings.md"].count("## COP31\n") == 1
    assert "Location: Antalya, Türkiye" in pages["registry-meetings.md"]
    assert "Source: [https://unfccc.int/cop31](https://unfccc.int/cop31)" in pages["registry-meetings.md"]
    assert "PRIVATE" not in json.dumps(pages)
    kb = _rendered_owner_knowledge_base(tmp_path, pages)
    chunk = next(chunk for chunk in kb.chunks if chunk.heading == "COP31")
    assert "Location: Antalya, Türkiye" in chunk.text and "https://unfccc.int/cop31" in chunk.urls
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM pdf_intake_calendar_items ORDER BY occurrence_id").fetchall() == raw


@pytest.mark.skipif(__import__('os').name == 'nt', reason='API collection requires existing POSIX fcntl')
def test_owner_meeting_association_api_keeps_report_reference_without_global_duplicate(tmp_path, monkeypatch):
    import api_server
    from fastapi.testclient import TestClient
    fields = {"name": "COP31", "event_type": "conference", "status": "scheduled",
        "raw_date": "9 to 20 November 2026", "start_date": "2026-11-09", "end_date": "2026-11-20",
        "date_precision": "day", "raw_time_text": "09:00–09:30", "event_timezone": "UTC+1",
        "deadline_type": "registration", "deadline_date": "2026-10-31", "location": "Antalya, Türkiye"}
    body = ("COP31\nconference scheduled 9 to 20 November 2026\n09:00–09:30 UTC+1\n"
            "registration closes 31 October 2026\nAntalya, Türkiye")
    final_url = "https://g20.org/events"
    database, event, primary, association, fields, _ = _owner_cop31_with_unchecked_report_reference(
        tmp_path, fields=fields, final_url=final_url, body=body)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    calendar = client.get("/api/registry/meetings?base_date=2026-01-01&include_unknown=true").json()
    assert calendar["pagination"]["total"] == 1
    assert calendar["items"][0]["event_id"] == event
    assert {key: calendar["items"][0][key] for key in fields} == fields
    assert calendar["items"][0]["checked_source_url"] == final_url
    assert calendar["items"][0]["original_source_url"] == "https://unfccc.int/cop31"
    unpaginated = client.get("/api/registry/pdf-intake/reports/"+"d"*64).json()
    paged_approved = client.get("/api/registry/pdf-intake/reports/"+"d"*64+"?page=1&page_size=5").json()
    assert paged_approved["pagination"]["page"] == 1
    assert paged_approved["pagination"]["total"] == len(unpaginated["calendar_items"])
    approved = paged_approved["calendar_items"][0]
    complete = unpaginated["calendar_items"][0]
    projected_fields = set(MEETING_FIELDS)
    projected_fields.update({"checked_source_url", "original_source_url"})
    assert {key: approved.get(key) for key in projected_fields} == {key: complete.get(key) for key in projected_fields}
    assert {key: approved[key] for key in fields} == fields
    assert approved["checked_source_url"] == final_url
    assert approved["original_source_url"] == "https://unfccc.int/cop31"
    assert approved["owner_agent_verification"] == complete["owner_agent_verification"]
    report = client.get("/api/registry/pdf-intake/reports/"+"a"*64+"?page=1&page_size=5").json()
    reference = report["calendar_items"][0]
    assert reference["occurrence_id"] == association and reference["page"] == 8 and reference["metadata_only"]
    assert reference["verification_status"] == "unchecked" and reference["verified_primary_display"]["name"] == "COP31"
    assert not reference.get("name") and not reference.get("start_date")
    assert not reference.get("event_type") and not reference.get("raw_time_text")
    assert not reference.get("checked_source_url") and not reference.get("original_source_url")
    assert "PRIVATE" not in json.dumps([calendar, report])


def test_owner_publication_date_paraphrase_and_range_roundtrip(tmp_path):
    from climate_registry.range_reports import _range_source
    database = _database(tmp_path)
    fields = {"title": "Climate risk findings", "summary": "The study reports growing flood exposure.", "publication_date": "2026-10-02"}
    body = "Climate risk findings\nFlood exposure increased in the study region.\n2 October 2026\nPRIVATE TOOL FOOTER"
    manifest = _manifest(database, fields=fields, body=body)
    manifest["observations"][0]["field_evidence"]["summary"]["excerpt"] = "Flood exposure increased in the study region."
    manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = "2 October 2026"
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    assert reader.article("good")["information_date"] == "2026-10-02"
    live = _range_source(reader, "2026-10-02", "2026-10-02")
    assert [row["article_id"] for row in live["articles"]] == ["good"]
    assert "The study reports growing flood exposure." in json.dumps(live)
    assert "Summary good" not in json.dumps(live) and "PRIVATE TOOL" not in json.dumps(live)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    static = RegistryReader.from_public_export(root)
    assert _range_source(static, "2026-10-02", "2026-10-02")["articles"] == live["articles"]
    from climate_registry.owner_checks import _dates
    assert _dates("20-Aug-2026") == {"start_date": "2026-08-20", "end_date": None, "date_precision": "day"}


def test_owner_review_rejects_live_change_without_staging_and_preserves_prior_public(tmp_path):
    database = _database(tmp_path)
    manifest = _manifest(database)
    result = _ingest(database, tmp_path, manifest)
    review = _review(database, tmp_path, result["candidate_sha256"])
    approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    assert approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "no-op"
    old = _reader(database, tmp_path).article("good")["published_candidate_sha256"]
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO article_versions VALUES('new-version','good','New title','New title','New unverified fact','new-fingerprint','report-title-summary','2026-10-16','2026-10-16')")
        db.execute("UPDATE articles SET current_version_id='new-version' WHERE article_id='good'")
    with pytest.raises(RegistryInputError, match="live source"):
        approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    with pytest.raises(RegistryInputError, match="changed live"):
        _ingest(database, tmp_path, manifest)
    assert _reader(database, tmp_path).article("good")["published_candidate_sha256"] == old


@pytest.mark.parametrize("excerpt,start,end", [
    ("Oct 01\n\n- Oct 02, 2026", "2026-10-01", "2026-10-02"),
    ("Sep 30\n\n- Oct 01, 2026", "2026-09-30", "2026-10-01"),
    ("Oct 30\n\n- Oct 31, 2026", "2026-10-30", "2026-10-31"),
    ("Dec 14\n\n- Dec 15, 2026", "2026-12-14", "2026-12-15"),
    ("Sep\t30\r\n\n—\tOct\u00a001,\n2026", "2026-09-30", "2026-10-01"),
])
def test_owner_repeated_month_evidence_preserves_explicit_interval_and_literal_capture(tmp_path, excerpt, start, end):
    from climate_registry.owner_checks import _dates
    expected = {"start_date": start, "end_date": end, "date_precision": "day"}
    assert _dates(excerpt) == expected
    database = _database(tmp_path); _pdf_pair(database)
    fields = {"name": "Source conference", **expected}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="Source conference\n" + excerpt)
    for key in expected:
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    original = deepcopy(manifest)
    assert ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")["status"] == "dry_run"
    assert manifest == original
    normalized = deepcopy(manifest)
    normalized["observations"][0]["field_evidence"]["start_date"]["excerpt"] = " ".join(excerpt.split())
    with pytest.raises(RegistryInputError, match="literal record-specific capture"):
        ingest_owner_check(database, normalized, queue_dir=tmp_path/"queue")
    shortened = deepcopy(manifest)
    shortened["observations"][0]["public_fields"].pop("end_date")
    shortened["observations"][0]["field_evidence"].pop("end_date")
    with pytest.raises(RegistryInputError, match="retain the explicit source bounds"):
        ingest_owner_check(database, shortened, queue_dir=tmp_path/"queue")


@pytest.mark.parametrize("excerpt,start,end", [
    ("Oct 01\n\n- Oct 02", "2026-10-01", "2026-10-02"),
    ("Oct 01 - Oct 02, 26", "2026-10-01", "2026-10-02"),
    ("Feb 30 - Mar 01, 2026", "2026-02-28", "2026-03-01"),
    ("Feb 28 - Feb 30, 2026", "2026-02-28", "2026-03-01"),
    ("Oct 02 - Oct 01, 2026", "2026-10-02", "2026-10-01"),
    ("Oct 01 - Sep 30, 2026", "2026-10-01", "2026-09-30"),
    ("Dec 31 - Jan 01, 2026", "2026-12-31", "2027-01-01"),
])
def test_owner_repeated_month_evidence_refuses_missing_year_invalid_and_reversed_intervals(tmp_path, excerpt, start, end):
    database = _database(tmp_path); _pdf_pair(database)
    fields = {"name": "Source conference", "start_date": start, "end_date": end, "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="Source conference\n" + excerpt)
    for key in ("start_date", "end_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    original = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="date|precision|interval"):
        _ingest(database, tmp_path, manifest)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == original
    assert not list((tmp_path/"backups").glob("*"))


@pytest.mark.parametrize("excerpt,start,end", [
    ("18.01.2027 - 22.01.2027", "2027-01-18", "2027-01-22"),
    ("20 April to Friday, 23 April 2027", "2027-04-20", "2027-04-23"),
    ("8 November, to Friday, 19 November 2027", "2027-11-08", "2027-11-19"),
    ("May 19th to 21st 2027", "2027-05-19", "2027-05-21"),
])
def test_owner_source_intervals_keep_literal_bounds(tmp_path, excerpt, start, end):
    from climate_registry.owner_checks import _dates
    expected = {"start_date": start, "end_date": end, "date_precision": "day"}
    assert _dates(excerpt) == expected
    database = _database(tmp_path); _pdf_pair(database)
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
        fields={"name": "Source conference", **expected}, body="Source conference\n" + excerpt)
    for key in expected:
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    original = deepcopy(manifest)
    assert ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")["status"] == "dry_run"
    assert manifest == original
    shortened = deepcopy(manifest)
    shortened["observations"][0]["public_fields"].pop("end_date")
    shortened["observations"][0]["field_evidence"].pop("end_date")
    with pytest.raises(RegistryInputError, match="retain the explicit source bounds"):
        ingest_owner_check(database, shortened, queue_dir=tmp_path/"queue")
    invented = deepcopy(manifest)
    invented["observations"][0]["field_evidence"]["start_date"]["excerpt"] = "Not in the source"
    with pytest.raises(RegistryInputError, match="literal record-specific capture"):
        ingest_owner_check(database, invented, queue_dir=tmp_path/"queue")


@pytest.mark.parametrize("excerpt", [
    "01.04.2027 - 02.04.2027",  # Either order of day/month is possible.
    "30.02.2027 - 31.02.2027",
    "22.01.2027 - 18.01.2027",
    "20 April to Thursday, 23 April 2027",
    "24 April to Friday, 23 April 2027",
    "32 November, to Friday, 19 November 2027",
    "20 November, to Friday, 19 November 2027",
    "8 November, to Thursday, 19 November 2027",
    "20 April to Sunday, 23 May 2027",
    "May 19st to 21st 2027",
    "May 19th to 32nd 2027",
    "May 21st to 19th 2027",
])
def test_owner_source_intervals_reject_ambiguous_or_invalid_literals(excerpt):
    from climate_registry.owner_checks import _dates
    with pytest.raises(ValueError, match="date"):
        _dates(excerpt)


@pytest.mark.parametrize("excerpt", [
    "19–32 May 2027", "21–19 May 2027", "21 May – 19 May 2027", "November 2027 – October 2027",
    "May 19th to 32 2027", "May 19st, 2027",
])
def test_owner_strict_parser_rejects_incomplete_reversed_and_invalid_ordinals(excerpt):
    from climate_registry.owner_checks import _dates
    with pytest.raises(ValueError, match="date"):
        _dates(excerpt, strict=True)


def test_owner_c35_full_official_clause_retains_scope_and_literal(tmp_path):
    database = _database(tmp_path); _pdf_pair(database)
    name = "thirtysecond session of the Conference of the Parties"
    excerpt = "8 November, to Friday, 19 November 2027"
    clause = ("6. Accepts with appreciation the offer of the Government of Ethiopia to host the "
        "thirtysecond session of the Conference of the Parties, the twenty-second session of the Conference "
        "of the Parties serving as the meeting of the Parties to the Kyoto Protocol and the ninth session "
        "of the Conference of the Parties serving as the meeting of the Parties to the Paris Agreement "
        "in Addis Ababa from Monday, 8 November, to Friday, 19 November 2027;")
    fields = {"name": name, "start_date": "2027-11-08", "end_date": "2027-11-19", "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields, body=clause)
    for key in ("start_date", "end_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    assert ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")["status"] == "dry_run"
    assert manifest["observations"][0]["field_evidence"]["start_date"]["excerpt"] == excerpt
    assert "SB 67" not in clause


@pytest.mark.parametrize("excerpt,start", [
    ("18.01.2027 - 22.01.2027", "2027-01-18"),
    ("20 April to Friday, 23 April 2027", "2027-04-20"),
    ("8 November, to Friday, 19 November 2027", "2027-11-08"),
    ("May 19th to 21st 2027", "2027-05-19"),
])
def test_owner_source_interval_is_not_an_article_publication_date(tmp_path, excerpt, start):
    database = _database(tmp_path)
    fields = {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region.",
        "publication_date": start}
    manifest = _manifest(database, fields=fields,
        body="Climate risk findings\nFlood exposure increased in the study region.\n" + excerpt)
    manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = excerpt
    with pytest.raises(RegistryInputError, match="public date exceeds explicit source precision"):
        ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")


@pytest.mark.parametrize("excerpt,start", [
    ("18.01.2027 - 22.01.2027", "2027-01-18"),
    ("20 April to Friday, 23 April 2027", "2027-04-20"),
    ("8 November, to Friday, 19 November 2027", "2027-11-08"),
    ("May 19th to 21st 2027", "2027-05-19"),
])
def test_owner_source_interval_is_not_a_single_deadline(tmp_path, excerpt, start):
    database = _database(tmp_path); _pdf_pair(database)
    fields = {"name": "Source consultation", "deadline_date": start, "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
        fields=fields, body="Source consultation\n" + excerpt)
    for key in ("deadline_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    with pytest.raises(RegistryInputError, match="public date exceeds explicit source precision"):
        ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")


@pytest.mark.parametrize("excerpt,fields", [
    ("19–32 May 2027", {"deadline_date": "2027-05-19", "date_precision": "day"}),
    ("32 November, to Friday, 19 November 2027", {"deadline_date": "2027-11-19", "date_precision": "day"}),
    ("20 November, to Friday, 19 November 2027", {"start_date": "2027-11-20", "end_date": "2027-11-19", "date_precision": "day"}),
    ("21–19 May 2027", {"start_date": "2027-05-21", "end_date": "2027-05-19", "date_precision": "day"}),
    ("21 May – 19 May 2027", {"start_date": "2027-05-21", "end_date": "2027-05-19", "date_precision": "day"}),
    ("November 2027 – October 2027", {"start_date": "2027-11", "end_date": "2027-10", "date_precision": "month"}),
])
@pytest.mark.parametrize("apply", [False, True])
def test_owner_meeting_rejects_invalid_source_interval(tmp_path, excerpt, fields, apply):
    database = _database(tmp_path); _pdf_pair(database)
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
        fields={"name": "Source conference", **fields}, body="Source conference\n" + excerpt)
    for key in fields:
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = excerpt
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="date interval"):
        ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=apply)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert not list((tmp_path/"backups").glob("*"))


@pytest.mark.parametrize("excerpt", ["19–32 May 2027", "May 19th to 32 2027", "May 19st, 2027"])
@pytest.mark.parametrize("apply", [False, True])
def test_owner_full_article_rejects_invalid_date_literal(tmp_path, excerpt, apply):
    database = _database(tmp_path)
    fields = {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region.",
        "publication_date": "2027-05-19"}
    manifest = _manifest(database, fields=fields,
        body="Climate risk findings\nFlood exposure increased in the study region.\n" + excerpt)
    manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = excerpt
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="date"):
        ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=apply)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert not list((tmp_path/"backups").glob("*"))


@pytest.mark.parametrize("excerpt,start", [
    ("18.01.2027 - 22.01.2027", "2027-01-18"),
    ("20 April to Friday, 23 April 2027", "2027-04-20"),
    ("8 November, to Friday, 19 November 2027", "2027-11-08"),
    ("May 19th to 21st 2027", "2027-05-19"),
])
def test_owner_source_interval_is_not_a_content_publication_date(excerpt, start):
    from climate_registry.article_dates import validate_content_date_evidence
    article = {"canonical_url": "https://example.org/article"}
    current = {"markdown_content": excerpt}
    proof = {"content_version_id": "v1", "date_kind": "published", "source_url": article["canonical_url"],
        "final_url": article["canonical_url"], "captured_at": "2026-12-03T00:00:00Z", "text": excerpt,
        "date_precision": "day", "value": start}
    with pytest.raises(ValueError, match="differs from literal source date"):
        validate_content_date_evidence("publication_date", proof, article=article, current=current, version="v1")


def test_legacy_approved_publication_range_remains_visible_and_repeatable(tmp_path, monkeypatch):
    import climate_registry.owner_checks as owner
    database = _database(tmp_path)
    excerpt = "21–24 October 2026"
    fields = {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region.",
        "publication_date": "2026-10-21"}
    manifest = _manifest(database, fields=fields,
        body="Climate risk findings\nFlood exposure increased in the study region.\n" + excerpt)
    manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = excerpt
    original_manifest, original_observation = owner.validate_manifest, owner.validate_observation
    def legacy_manifest(*args, **kwargs):
        kwargs["strict_ranges"] = False
        return original_manifest(*args, **kwargs)
    def legacy_observation(*args, **kwargs):
        kwargs["strict_ranges"] = False
        return original_observation(*args, **kwargs)
    with monkeypatch.context() as legacy:
        legacy.setattr(owner, "validate_manifest", legacy_manifest)
        legacy.setattr(owner, "validate_observation", legacy_observation)
        staged = _ingest(database, tmp_path, manifest)
        receipt = _review(database, tmp_path, staged["candidate_sha256"])
    with pytest.raises(RegistryInputError, match="public date exceeds explicit source precision"):
        approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs",
            queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    with monkeypatch.context() as legacy:
        legacy.setattr(owner, "validate_manifest", legacy_manifest)
        legacy.setattr(owner, "validate_observation", legacy_observation)
        assert approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs",
            queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "approved"
    assert _reader(database, tmp_path).article("good")["publication_date"] == "2026-10-21"
    prepared = owner.prepare_owner_checks(database, [manifest], root=tmp_path/"runs")
    assert len(prepared["invalid"]) == 1 and prepared["invalid"][0]["reason"].startswith("candidate_changed:")
    assert _ingest(database, tmp_path, manifest)["status"] == "no-op"
    assert approve_owner_check(database, receipt, lifecycle_root=tmp_path/"runs",
        queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["status"] == "no-op"


@pytest.mark.parametrize(("excerpt", "start", "end"), [
    ("1 December 2027–31 January 2028", "2027-12-01", "2028-01-31"),
    ("27 October 2026 – 28 October 2026", "2026-10-27", "2026-10-28"),
])
def test_owner_full_date_range_preserves_both_explicit_years(excerpt, start, end):
    from climate_registry.owner_checks import _dates
    assert _dates(excerpt) == {"start_date": start, "end_date": end, "date_precision": "day"}


@pytest.mark.parametrize("excerpt", [
    "31 February 2028–1 March 2028",
    "2 January 2028–1 January 2028",
])
def test_owner_full_date_range_rejects_invalid_or_reversed_bounds(excerpt):
    from climate_registry.owner_checks import _dates
    with pytest.raises(ValueError, match="invalid or reversed owner date interval"):
        _dates(excerpt)


def test_owner_explicit_to_range_and_no_year_or_end_inference(tmp_path):
    database = _database(tmp_path); _pdf_pair(database)
    fields = {"name": "COP31", "raw_date": "9 to 20 November 2026", "start_date": "2026-11-09", "end_date": "2026-11-20", "date_precision": "day"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="COP31\n9 to 20 November 2026")
    for key in ("start_date", "end_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = "9 to 20 November 2026"
    assert ingest_owner_check(database, manifest, queue_dir=tmp_path/"queue")["status"] == "dry_run"
    invalid = deepcopy(manifest)
    entry = invalid["observations"][0]
    entry["public_fields"]["end_date"] = "2026-11-21"
    entry["field_evidence"]["end_date"]["value"] = "2026-11-21"
    with pytest.raises(RegistryInputError, match="precision"):
        _ingest(database, tmp_path, invalid)
    invalid = deepcopy(manifest); entry = invalid["observations"][0]
    text = "COP31\n9 to 20 November"
    entry["capture"].update(text=text, bytes_base64=base64.b64encode(text.encode()).decode(), sha256=hashlib.sha256(text.encode()).hexdigest())
    for key in ("start_date", "end_date", "date_precision"):
        entry["field_evidence"][key]["excerpt"] = "9 to 20 November"
    entry["public_fields"].pop("raw_date"); entry["field_evidence"].pop("raw_date")
    with pytest.raises(RegistryInputError, match="precision"):
        _ingest(database, tmp_path, invalid)


def test_cli_owner_plan_and_review_templates_are_read_only(tmp_path, capsys):
    from climate_registry.cli import main
    database = _database(tmp_path)
    manifest = _manifest(database)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    assert main(["plan-owner-check", "--database", str(database), "--kind", "article", "--id", "good"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["plan"] == manifest["plan"] and output["observations"] == []
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_batch_owner_preflight_is_atomic_and_uses_one_backup_per_phase(tmp_path):
    database = _database(tmp_path)
    manifests = [_manifest(database), _manifest(database, identity="unchecked", occurrence="core:unchecked")]
    invalid = deepcopy(manifests); invalid[1]["plan"]["expected_state"]["is_visible"] = 0
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="stale"):
        _ingest(database, tmp_path, invalid)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert not list((tmp_path/"backups").glob("*"))
    result = _ingest(database, tmp_path, manifests)
    assert len(result["results"]) == 2 and len(list((tmp_path/"backups").glob("*"))) == 1
    assert __import__('pathlib').Path(result["backup_path"]).is_file()
    receipts = [_review(database, tmp_path, item["candidate_sha256"]) for item in result["results"]]
    bad = deepcopy(receipts); bad[1]["actor"] = manifests[1]["actor"]
    with pytest.raises(RegistryInputError, match="independent"):
        approve_owner_check(database, bad, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    assert _reader(database, tmp_path).articles()["items"] == []
    assert len(list((tmp_path/"backups").glob("*"))) == 1
    result = approve_owner_check(database, receipts, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    assert len(result["results"]) == 2 and len(list((tmp_path/"backups").glob("*"))) == 2
    assert len(_reader(database, tmp_path).articles()["items"]) == 2
    assert approve_owner_check(database, receipts, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)["backup_path"] is None


def test_owner_linked_core_and_three_reports_keep_unchecked_copies_metadata_only(tmp_path):
    from test_registry_publication import _pdf
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        _pdf(db, identity="pdf-good", url="https://example.org/good", verified=False)
        db.execute("INSERT INTO pdf_intake_documents(document_sha256,source_path,filename,media_type,size_bytes,extracted_text_sha256,document_json,imported_at,date_of_run) VALUES(?, '/evidence/third.pdf','third.pdf','application/pdf',1,?,'{}','2026-09-28','2026-09-28')", ('a'*64, 'b'*64))
        for index, document in enumerate((DOC, 'a'*64), 1):
            raw = {"title": "PRIVATE unsupported alias title", "summary": "PRIVATE unsupported alias prose", "summary_basis": "verbatim_pdf_article_row", "raw_url": "https://example.org/good"}
            db.execute("INSERT INTO pdf_intake_article_occurrences VALUES(?,?,?,?,?,'2026-09-14',NULL,?,?,?)",
                ("copy-"+str(index), "pdf-good", document, index+3, "https://example.org/good", 'd'*64, 'c'*64, json.dumps(raw)))
        originals = db.execute("SELECT occurrence_json FROM pdf_intake_article_occurrences ORDER BY occurrence_id").fetchall()
    _approve_exact_pdf_alias(database,tmp_path)
    manifest = _manifest(database, kind="pdf_article", identity="pdf-good", occurrence="occurrence")
    assert manifest["plan"]["entity_kind"] == "article" and len(manifest["plan"]["targets"]) == 4
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    def check(current):
        core = current.article("good")
        assert core["summary_provenance"] == "owner_agent_verified_source"
        assert core["summary"] == "Flood exposure increased in the study region."
        assert core["title"] == "Climate risk findings"
        article = current.pdf_article("pdf-good")
        assert article["title"] == "Climate risk findings"
        assert len(article["occurrences"]) == 3
        observations = {row["occurrence_id"]: row for row in article["occurrences"]}
        assert observations["occurrence"]["verification_status"] == "verified"
        assert all(observations[key]["metadata_only"] and not observations[key].get("summary") for key in ("copy-1", "copy-2"))
        for document in ('f'*64, DOC, 'a'*64):
            report = current.pdf_report(document)
            assert report["article_count"] == 1
            assert report["articles"][0]["title"] == "Climate risk findings"
        assert len(current.pdf_articles_all(include_linked=True)) == 1
        assert "PRIVATE" not in json.dumps(core) + json.dumps(article)
    reader = _reader(database, tmp_path)
    check(reader)
    with reader.public_snapshot(): check(reader)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    check(RegistryReader.from_public_export(root))
    assert "PRIVATE" not in (root/"wiki/public-registry.json").read_text()
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT occurrence_json FROM pdf_intake_article_occurrences ORDER BY occurrence_id").fetchall() == originals


def test_owner_reviewed_final_url_drives_article_citation_but_raw_url_stays_provenance(tmp_path):
    from climate_registry.wiki import _registry_source_observation_pages
    from test_registry_publication import _pdf
    database = _database(tmp_path)
    requested = "https://example.org/pdf-only"
    final_url = "https://example.org/articles/current"
    with sqlite3.connect(database) as db:
        _pdf(db, identity="pdf-only", url=requested, verified=False)
    manifest = _manifest(database, kind="pdf_article", identity="pdf-only", occurrence="occurrence",
        fields={"title": "Climate risk findings", "summary": "Flood exposure increased."},
        body="Climate risk findings\nFlood exposure increased.", final_url=final_url)
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]),
        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    occurrence = _reader(database, tmp_path).pdf_article("pdf-only")["occurrences"][0]
    assert occurrence["raw_url"] == requested and occurrence["checked_source_url"] == final_url
    markdown = next(iter(_registry_source_observation_pages([_reader(database, tmp_path).pdf_article("pdf-only")]).values()))
    assert f"[checked source]({final_url})" in markdown and f"original PDF/source link (provenance): [{requested}]({requested})" in markdown


@pytest.mark.skipif(__import__('os').name == 'nt', reason='API imports existing POSIX fcntl management')
def test_owner_actual_api_chat_and_frozen_range_consume_only_reviewed_scope(tmp_path, monkeypatch):
    import api_server
    from fastapi.testclient import TestClient
    from climate_registry.range_reports import _range_source
    from agentic_wiki.wiki_agent import AgenticWikiResponder
    database = _database(tmp_path); _pdf_pair(database, target_extra={"kind": "publication", "location": "PRIVATE venue"})
    fields = {"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027", "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day", "event_type": "conference"}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="IAIS Annual Conference 2027\n10–12 June 2027\nThis conference brings together supervisors.\nPRIVATE TOOL FOOTER")
    manifest["observations"][0]["field_evidence"]["event_type"]["excerpt"] = "This conference brings together supervisors."
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    response = client.get('/api/registry/pdf-intake/reports/'+DOC+'?page=1&page_size=5')
    assert response.status_code == 200
    item = response.json()["calendar_items"][0]
    assert item["name"] == fields["name"] and item["start_date"] == fields["start_date"]
    assert item.get("kind") != "publication" and "PRIVATE" not in response.text
    wiki = tmp_path/"chat-wiki"; wiki.mkdir()
    for name, content in public_wiki_pages(database).items():
        (wiki/name).write_text(content, encoding="utf-8")
    responder = AgenticWikiResponder(wiki, tmp_path/"sources"); responder.client = None
    responder.chat_evidence.reader_factory = lambda: _reader(database, tmp_path)
    chat = responder.chat_evidence.answer("What are the confirmed dates for the IAIS Annual Conference 2027? Cite sources.")
    assert not chat["needs_clarification"] and chat["sources"]
    assert "2027-06-10" in chat["text"] and "PRIVATE" not in json.dumps(chat)
    range_source = _range_source(reader, "2027-06-01", "2027-06-20")
    assert "PRIVATE" not in json.dumps(range_source)


def test_failed_owner_scope_cannot_replace_prior_approved_version(tmp_path):
    database = _database(tmp_path)
    first = _manifest(database)
    staged = _ingest(database, tmp_path, first)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    prior = _reader(database, tmp_path).article("good")["published_candidate_sha256"]
    failed = _manifest(database)
    failed["checked_at"] = "2026-10-15T23:02:00Z"
    entry = failed["observations"][0]
    entry.update(public_fields={}, field_evidence={}, access_status="unavailable",
        excluded_fields=sorted(key for key, value in entry["target"]["fields"].items() if value is not None and value != "" and key != "source_document_sha256"))
    staged = _ingest(database, tmp_path, failed)
    review = _review(database, tmp_path, staged["candidate_sha256"])
    review["reviewed_at"] = "2026-10-15T23:03:00Z"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    with pytest.raises(RegistryInputError, match="no eligible"):
        approve_owner_check(database, review, lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert _reader(database, tmp_path).article("good")["published_candidate_sha256"] == prior


def test_owner_scope_does_not_normalize_excluded_time_or_fill_from_another_copy():
    from climate_monitor.meeting_fields import pdf_meeting_fields, merge_meeting_observations
    item = {"event_id": "one", "occurrence_id": "one", "source_document_sha256": DOC, "name": "Conference",
        "raw_date": "10 June 2027 at 10:00 UTC", "owner_agent_verification": {"public_fields": {"name": "Conference"}},
        "verification_status": "verified", "pdf_observations": []}
    normalized = pdf_meeting_fields(item)
    assert normalized["raw_time_text"] is None and normalized["event_timezone"] is None
    unrelated = {**item, "owner_agent_verification": None, "location": "PRIVATE other location"}
    for records in ([normalized, unrelated], [unrelated, normalized]):
        merged = merge_meeting_observations(records)
        assert len(merged) == 1 and not merged[0].get("location")


@pytest.mark.parametrize("change", [
    "bound", "bound_zone", "bound_raw_date", "missing_zone", "publication_as_raw_date", "raw_date_proof_outside_slot",
    "no_marker", "missing_capture_bytes", "different_capture",
    "different_final_url", "other_kind", "different_heading", "no_location",
    "different_event_zone", "different_event_same_zone", "artificial_excerpt",
    "other_section", "unbound_time",
])
def test_native_schedule_proposal_only_checks_structural_evidence(change):
    from climate_registry.owner_checks import SCHEDULE_REVIEW_BASIS, validate_observation

    url = "https://example.test/activity"
    name = "Financing Adaptation Investment"
    day, clock, place = "10 December 2027", "8:30 - 9:45", "Room 2"
    announcement = "Our panel will explore financing adaptation investment."
    heading = "Other Event" if change == "different_heading" else name
    zone = " +03" if change in {"bound_zone", "missing_zone", "different_event_same_zone"} else ""
    venue = f" | {place}" if change != "no_location" else ""
    published = "10th of November 2027" if change == "publication_as_raw_date" else day
    metadata = f"\n\nPublished on {published}" if change in {"publication_as_raw_date", "raw_date_proof_outside_slot"} else ""
    body = f"# {heading}{metadata}\n\n{day} | {clock}{zone}{venue}"
    if change == "other_section":
        body += "\n\n## Related activities"
    body += f"\n\n{announcement}"
    context = body
    if change == "different_heading":
        body += f"\n\n{name}"
    if change in {"different_event_zone", "different_event_same_zone", "unbound_time"}:
        body += "\n\n## Related activities\n\nThe reception begins at 17:00 +03."
    raw = body.encode()
    sha = hashlib.sha256(raw).hexdigest()
    target = {"check_kind": "meetings", "entity_kind": "pdf_meeting" if change == "other_kind" else "meeting",
        "source_url": url, "source_binding": {"source_url": url,
            "content_sha256": "0" * 64 if change == "different_capture" else sha},
        "fields": {"name": name, "start_date": "2027-12-10"}}
    fields = {**target["fields"], "raw_time_text": "17:00" if change == "unbound_time" else clock,
        "date_precision": "day", "event_type": "meeting", "status": "scheduled"}
    if change != "no_location":
        fields["location"] = place
    quotes = {**fields, "start_date": day, "date_precision": day,
        "event_type": "An invented statement" if change == "artificial_excerpt" else announcement, "status": announcement}
    if change in {"bound_zone", "different_event_zone", "different_event_same_zone"}:
        fields["event_timezone"] = "+03"
        quotes["event_timezone"] = "+03" if change == "bound_zone" else "17:00 +03"
    if change in {"bound_raw_date", "publication_as_raw_date", "raw_date_proof_outside_slot"}:
        fields["raw_date"] = published
        quotes["raw_date"] = f"Published on {published}" if change == "raw_date_proof_outside_slot" else published
    entry = {"target": target, "capture": {"text": body, "title": name, "tool": "fixture",
            "captured_at": "2027-12-01T00:00:00Z", "requested_url": url,
            "final_url": f"{url}/other" if change == "different_final_url" else url,
            "sha256": sha, "bytes_base64": base64.b64encode(b"modified" if change == "missing_capture_bytes" else raw).decode()},
        "public_fields": fields, "field_evidence": {key: {"value": value, "excerpt": quotes[key],
            "record_context": context} for key, value in fields.items()},
        "access_status": "accessible", "excluded_fields": [],
        "original_comparisons": {key: {"status": "supported"} for key in target["fields"]}}
    if change != "no_marker":
        entry["schedule_review"] = {"basis": SCHEDULE_REVIEW_BASIS, "reason": "Exact official activity section."}
    if change in {"bound", "bound_zone", "bound_raw_date"}:
        staged = validate_observation(target, entry)
        assert staged["public_fields"] == fields
        assert staged["verification_status"] == "unchecked" and staged["schedule_review_required"] is True
    else:
        with pytest.raises(ValueError, match="exact native event|captured bytes|exact source excerpt"):
            validate_observation(target, entry)


@pytest.mark.parametrize("case", [
    "official_day", "verbal_schedule_before_day", "inline_venue", "participant_origin", "parent_identity", "other_venue",
    "publication_date", "conditional", "month_only", "cancelled", "inherited_clock",
    "inherited_timezone", "known_target_clock", "wrong_capture", "parent_programme", "opening_webcast",
    "adjacent_condition", "withdrawn_update", "moved_update", "another_event_cancelled", "another_event_refs_track",
    "titled_cancelled", "titled_rescheduled", "explicit_replacement", "competing_date",
    "joint_organizers", "speaker_affiliation", "organizer_on_other_event",
    "now_scheduled", "nested_cancellation", "nested_other_activity", "sibling_after_other_activity",
    "cancelled_after_original_date", "dated_notice_section", "replacement_date_heading", "replacement_venue",
    "venue_notice_section", "ambiguous_linked_notice", "distinct_activity_in_notice", "distinct_notice_heading",
    "corroborating_schedule", "unlabeled_notice_heading", "bare_date_under_notice",
    "attributed_cancellation", "emphasized_notice_heading", "attributed_foreign_activity",
    "attributed_same_event_with_foreign_event", "foreign_activity_heading_with_target_reference",
    "short_official_title", "short_changed_date", "short_attributed_cancellation", "short_same_corroboration",
    "short_different_parent", "short_other_activity", "short_distinct_longer_name",
    "short_alias_collision", "outer_short_title",
    "short_bold_update", "short_linked_update", "short_documented_child_heading", "short_documented_child_sentence",
    "short_documented_child_link", "short_unknown_child",
    "short_documented_child_colon", "short_documented_child_dash", "short_documented_child_linked_colon",
    "short_documented_child_nested_notice", "short_documented_child_and_track", "short_documented_child_other_parent",
    "short_unknown_child_colon",
    "short_programme_remarks", "short_programme_inaugural", "short_programme_footer", "short_programme_nested_role",
    "short_documented_child_joint_subjects", "short_documented_child_attributed_subjects",
    "short_documented_child_reversed_subjects", "short_documented_child_mixed_references",
    "short_documented_child_scope_reference", "short_documented_child_time_range", "short_documented_child_shared_scope",
    "short_documented_child_list_middle", "short_documented_child_list_no_oxford",
    "short_documented_child_list_first", "short_documented_child_list_last",
    "short_documented_child_list_scope", "short_documented_child_list_scope_before_group",
    "short_documented_child_appositive_scope",
    "short_documented_child_list_scope_last", "short_documented_child_scope_completed",
    "short_documented_child_scope_modal_completed", "short_documented_child_timing_before_target",
    "short_documented_child_scope_parenthesis_closed",
    "short_documented_child_scope_modal_parenthetical_last", "short_documented_child_scope_modal_parenthetical_first",
    "short_documented_child_scope_nested_parenthetical", "short_documented_child_scope_modal_outside",
    "short_documented_child_scope_modal_without_parens", "short_documented_child_scope_parenthetical_with_predicate",
    "short_documented_child_scope_parenthetical_unbalanced",
])
def test_native_owner_schedule_from_exact_event_day_without_clock(case):
    from climate_registry.owner_checks import SCHEDULE_REVIEW_BASIS, validate_observation

    url = "https://example.com/programme"
    day = "13 November 2026"
    name = "trade track of the Climate Policy Forum"
    venue = "Convention Centre"
    schedule = f"The {name} on {day} will bring together the participants"
    if case == "verbal_schedule_before_day":
        schedule = f"The {name} will take place on {day}"
    if case == "publication_date":
        schedule = f"The programme for the {name} was published on {day}"
    if case == "conditional":
        schedule = f"The {name} on {day} will bring together the participants if funding is approved"
    if case in {"inline_venue", "participant_origin"}:
        preposition = "at" if case == "inline_venue" else "for participants from"
        schedule = f"The {name} will take place on {day} {preposition} {venue}"
    if case == "month_only":
        day = "November 2026"
        schedule = f"The {name} in {day} will take place at the Convention Centre"
    venue_context = f"Location\n\n{venue} - In-Person"
    body = f"# Climate Policy Forum\n\nDate and time\n\n08:00–20:15 on 13 November 2026 +03\n\n{venue_context}\n\n{schedule}."
    if case.startswith("short_"):
        body = body.replace("Date and time", "Trade Track: Climate implementation\n\n"
                            "**Trade Track: Climate implementation **\n\nDate and time", 1)
    if case.startswith("short_programme_"):
        body += ("\n\n## Programme\n\n08:00\n\n### Opening Ceremony\n\n"
                 "#### Moderator\n\n### Inaugural Address by the COP31 President\n\n"
                 "08:15 - 08:30\n\n### Opening Remarks\n\n### Disclaimer")
    elif case.startswith("short_documented_child"):
        body += "\n\n## Programme\n\n### Opening Ceremony\n\nOpening remarks will follow."
    later_notice = {
        "cancelled": f"The {name} has been cancelled.",
        "adjacent_condition": "This schedule is subject to approval.",
        "withdrawn_update": f"Update: The {name} will no longer take place.",
        "moved_update": f"Update: The {name} has moved to 16 November 2026.",
        "another_event_cancelled": "## Reception\n\nThe reception has been cancelled.",
        "another_event_refs_track": f"The reception, a separate event following the {name}, has been cancelled.",
        "titled_cancelled": f"## Update: {name}\n\nThis event has been cancelled.",
        "titled_rescheduled": f"## Update: {name}\n\nThis event has been rescheduled for 16 November 2026.",
        "explicit_replacement": f"Update: The {name} will instead take place on 16 November 2026.",
        "competing_date": f"## Update: {name}\n\nThis event will take place on 16 November 2026.",
        "now_scheduled": f"The {name} is now scheduled for 16 November 2026.",
        "nested_cancellation": f"## Update: {name}\n\n### Cancellation notice\n\nThis event has been cancelled.",
        "nested_other_activity": f"## Update: {name}\n\n### Reception\n\n#### Cancellation notice\n\nThis event has been cancelled.",
        "cancelled_after_original_date": f"The {name}, scheduled for {day}, has been cancelled.",
        "dated_notice_section": (f"## Update: {name}\n\n### Update (12 November 2026)"
                                 "\n\nThis event has been cancelled."),
        "replacement_date_heading": f"## New date for the {name}: 16 November 2026",
        "replacement_venue": f"The {name} will take place on {day} at City Hall instead of {venue}.",
        "venue_notice_section": f"## Update: {name}\n\n### Venue\n\nCity Hall",
        "unlabeled_notice_heading": (f"## Update: {name}\n\n### Operational arrangements"
                                     "\n\nThis event cannot take place as planned."),
        "bare_date_under_notice": f"## Update: {name}\n\n### 16 November 2026",
        "ambiguous_linked_notice": f"## Update: {name}\n\nThe organizers are reviewing alternative arrangements.",
        "distinct_activity_in_notice": (f"## Update: {name}\n\nThe reception, a separate event following the {name},"
                                        " has been cancelled."),
        "distinct_notice_heading": (f"## Update: {name}\n\n### Cancellation notice for the reception"
                                    "\n\nThis event has been cancelled."),
        "corroborating_schedule": f"The {name} will take place on {day} at {venue}.",
        "attributed_cancellation": f"The organizer confirms that the {name} has been cancelled.",
        "emphasized_notice_heading": f"## Important: {name}\n\nThis event has been cancelled.",
        "attributed_foreign_activity": f"The organizer confirms that the reception following the {name} has been cancelled.",
        "attributed_same_event_with_foreign_event": (
            f"The organizer confirms that the reception following the {name} has been cancelled, "
            f"and that the {name} will take place on 16 November."
        ),
        "short_bold_update": ("## Update: **Trade Track**"
                              "\n\nThis event has been rescheduled for 16 November 2026."),
        "short_linked_update": ("## Update: [Trade Track](#programme)"
                                "\n\nThis event has been rescheduled for 16 November 2026."),
        "short_documented_child_heading": ("## Trade Track Opening Ceremony"
                                          "\n\nThis opening ceremony has been cancelled."),
        "short_documented_child_sentence": "The Trade Track opening ceremony has been cancelled.",
        "short_documented_child_link": ("## Notice: [Trade Track Opening Ceremony](#opening-ceremony)"
                                        "\n\nThis opening ceremony has been cancelled."),
        "short_unknown_child": "The Trade Track opening ceremony has been cancelled.",
        "short_documented_child_colon": ("## Trade Track: Opening Ceremony"
                                         "\n\nThis opening ceremony has been cancelled."),
        "short_documented_child_dash": ("## Trade Track — Opening Ceremony"
                                        "\n\nThis opening ceremony has been cancelled."),
        "short_documented_child_linked_colon": ("## [Trade Track: Opening Ceremony](#opening-ceremony)"
                                                "\n\nThis opening ceremony has been cancelled."),
        "short_documented_child_list_middle": ("## Trade Track: Opening Ceremony\n\n"
                                               "The opening ceremony, the Trade Track, and Session 1 have been cancelled."),
        "short_documented_child_list_no_oxford": ("## Trade Track: Opening Ceremony\n\n"
                                                  "The opening ceremony, the Trade Track and Session 1 were cancelled."),
        "short_documented_child_list_first": ("## Trade Track: Opening Ceremony\n\n"
                                              "The Trade Track, the opening ceremony, and Session 1 have been cancelled."),
        "short_documented_child_list_last": ("## Trade Track: Opening Ceremony\n\n"
                                             "The opening ceremony, Session 1, and the Trade Track have been cancelled."),
        "short_documented_child_list_scope": ("## Reception\n\nThe reception after the opening ceremony, "
                                              "the Trade Track and Session 1 has been postponed."),
        "short_documented_child_list_scope_last": (
            "## Reception\n\nThe reception after the opening ceremony, Opening Remarks, "
            "and the Trade Track has been postponed."
        ),
        "short_documented_child_scope_completed": (
            "## Reception\n\nThe reception after the opening ceremony has been postponed, "
            "and the Trade Track has been cancelled."
        ),
        "short_documented_child_scope_modal_completed": (
            "## Reception\n\nThe reception after the opening ceremony will be postponed, "
            "and the Trade Track has been cancelled."
        ),
        "short_documented_child_timing_before_target": (
            "## Trade Track: Opening Ceremony\n\nAfter the opening ceremony, the Trade Track has been cancelled."
        ),
        "short_documented_child_scope_modal_parenthetical_last": (
            "## Reception\n\nThe reception (after the opening ceremony, Opening Remarks, "
            "and the Trade Track) will be postponed."
        ),
        "short_documented_child_scope_modal_parenthetical_first": (
            "## Reception\n\nThe reception (after the Trade Track, the opening ceremony, "
            "and Opening Remarks) will be postponed."
        ),
        "short_documented_child_scope_nested_parenthetical": (
            "## Reception\n\nThe reception (after the opening ceremony (morning slot) "
            "and the Trade Track) will be postponed."
        ),
        "short_documented_child_scope_modal_outside": (
            "## Reception\n\nThe reception (after the opening ceremony), and the Trade Track will be postponed."
        ),
        "short_documented_child_scope_modal_without_parens": (
            "## Reception\n\nThe reception after the opening ceremony and the Trade Track will be postponed."
        ),
        "short_documented_child_scope_parenthetical_with_predicate": (
            "## Reception\n\nThe reception (after the Trade Track has been cancelled) will be postponed."
        ),
        "short_documented_child_scope_parenthetical_unbalanced": (
            "## Reception\n\nThe reception (after the Trade Track and the opening ceremony will be postponed."
        ),
        "short_documented_child_scope_parenthesis_closed": (
            "## Reception\n\nThe reception (after the opening ceremony), "
            "and the Trade Track has been cancelled."
        ),
        "short_documented_child_list_scope_before_group": (
            "## Trade Track: Opening Ceremony\n\nThe opening ceremony between the two speeches, "
            "the Trade Track, and Session 1 have been cancelled."
        ),
        "short_documented_child_appositive_scope": ("## Trade Track: Opening Ceremony\n\n"
                                                    "The opening ceremony, part of the Trade Track, was cancelled."),
        "short_documented_child_joint_subjects": ("## Trade Track: Opening Ceremony"
                                                 "\n\nThe opening ceremony and the Trade Track have been cancelled."),
        "short_documented_child_attributed_subjects": ("## Trade Track: Opening Ceremony"
                                                       "\n\nThe host confirms that both the Opening Ceremony and the Trade Track"
                                                       " have been cancelled."),
        "short_documented_child_reversed_subjects": ("## Trade Track: Opening Ceremony"
                                                     "\n\nThe host confirms that both the Trade Track and the opening ceremony"
                                                     " were cancelled."),
        "short_documented_child_mixed_references": (
            f"## Trade Track: Opening Ceremony\n\nThe reception after the {name} and the Trade Track have been cancelled."
        ),
        "short_documented_child_scope_reference": ("## Trade Track: Opening Ceremony"
                                                   "\n\nThe opening ceremony of the Trade Track has been cancelled."),
        "short_documented_child_time_range": ("## Reception"
                                              "\n\nThe reception between the opening ceremony and the Trade Track was cancelled."),
        "short_documented_child_shared_scope": ("## Reception"
                                                "\n\nThe reception following the opening ceremony and the Trade Track has been postponed."),
        "short_documented_child_nested_notice": ("## Update: Trade Track\n\n### Trade Track: Opening Ceremony"
                                                 "\n\nThis opening ceremony has been cancelled."),
        "short_documented_child_and_track": ("The Trade Track: Opening Ceremony has been cancelled;"
                                             " the Trade Track has moved to 16 November 2026."),
        "short_documented_child_other_parent": ("# Other Forum\n\n## Trade Track: Opening Ceremony"
                                                "\n\nThis opening ceremony has been cancelled."),
        "short_programme_remarks": "## Trade Track: Opening Remarks\n\nThis item has been cancelled.",
        "short_programme_inaugural": ("## Trade Track: Inaugural Address by the COP31 President"
                                      "\n\nThis item has been cancelled."),
        "short_programme_footer": "## Trade Track: Disclaimer\n\nThis event has been cancelled.",
        "short_programme_nested_role": "## Trade Track: Moderator\n\nThis event has been cancelled.",
        "short_unknown_child_colon": ("## Trade Track: Opening Ceremony"
                                      "\n\nThis opening ceremony has been cancelled."),
        "short_changed_date": "## Update: Trade Track\n\nThe Trade Track will now take place on 16 November 2026.",
        "short_attributed_cancellation": "The organizer confirms that the Trade Track has been cancelled.",
        "short_same_corroboration": f"The Trade Track will take place on {day} at {venue}.",
        "short_different_parent": "The Trade Track of the Other Forum will take place on 16 November 2026.",
        "short_other_activity": "The organizers confirm that the reception following the Trade Track has been postponed.",
        "short_distinct_longer_name": "## Regional Trade Track\n\nThis event has been cancelled.",
        "short_alias_collision": ("# Other Forum\n\n## Trade Track: Independent programme"
                                  "\n\n## Update: Trade Track\n\nThis event has been cancelled."),
        "outer_short_title": ("# Other Forum\n\n## Trade Track: Independent programme"
                              "\n\n## Update: Trade Track\n\nThis event has been cancelled."),
        "foreign_activity_heading_with_target_reference": (
            f"## Important: reception following the {name}\n\nThis event has been cancelled."
        ),
        "sibling_after_other_activity": (f"## Update: {name}\n\n### Reception\n\nThe reception is separate."
            "\n\n### Revised dates\n\nThis event has now been scheduled for 16 November 2026."),
    }
    if case in later_notice:
        body += "\n\n" + later_notice[case]
    official_organizer = "Finance Office and the Trade Ministry"
    organizer_context = {
        "joint_organizers": f"The trade programme, organized jointly by the {official_organizer}, continues below.",
        "speaker_affiliation": "Panelist Name, World Trade Organization (WTO).",
        "organizer_on_other_event": f"The reception is organized by the {official_organizer}.",
    }
    if case in organizer_context:
        body += "\n\n" + organizer_context[case]
    if case in {"parent_programme", "opening_webcast"}:
        link = f"https://example.com/{case}"
        label = "Download programme" if case == "parent_programme" else "Opening Ceremony webcast"
        link_context = f"[{label}]({link})"
        body += f"\n\n{link_context}"
    if case == "other_venue":
        body += "\n\n## Another activity\n\nLocation\n\nRoom 4"
        venue = "Room 4"
        venue_context = "Location\n\nRoom 4"
    raw = body.encode()
    sha = hashlib.sha256(raw).hexdigest()
    fields = {"name": "Climate Policy Forum" if case == "parent_identity" else name,
              "start_date": "2026-11-13", "date_precision": "day", "raw_date": day,
              "location": venue, "event_type": "meeting", "status": "scheduled"}
    target = {"check_kind": "meetings", "entity_kind": "meeting",
              "source_url": url, "source_binding": {"source_url": url,
              "content_sha256": "0" * 64 if case == "wrong_capture" else sha},
              "fields": dict(fields)}
    proofs = {key: {"value": value, "excerpt": value, "record_context": schedule}
              for key, value in fields.items()}
    for key in ("start_date", "date_precision"):
        proofs[key]["excerpt"] = day
    for key in ("event_type", "status"):
        proofs[key]["excerpt"] = schedule
    proofs["location"].update(excerpt=venue_context.splitlines()[-1], record_context=venue_context)
    if case in {"inline_venue", "participant_origin"}:
        proofs["location"].update(excerpt=venue, record_context=schedule)
    if case in {"inherited_clock", "inherited_timezone"}:
        key, value = ("raw_time_text", "08:00–20:15") if case == "inherited_clock" else ("event_timezone", "+03")
        fields[key] = value
        proofs[key] = {"value": value, "excerpt": value, "record_context": "08:00–20:15 on 13 November 2026 +03"}
    if case in {"parent_programme", "opening_webcast"}:
        fields["online_url"] = link
        proofs["online_url"] = {"value": link, "excerpt": link, "record_context": link_context}
    if case in organizer_context:
        organizer = "World Trade Organization (WTO)" if case == "speaker_affiliation" else official_organizer
        fields["organizer"] = organizer
        target["fields"]["organizer"] = official_organizer
        proofs["organizer"] = {"value": organizer, "excerpt": organizer, "record_context": organizer_context[case]}
    if case == "known_target_clock":
        target["fields"]["raw_time_text"] = "10:00–11:00"
    entry = {"target": target, "capture": {"text": body, "title": name, "tool": "fixture",
             "captured_at": "2026-11-15T00:00:00Z", "requested_url": url, "final_url": url,
             "sha256": sha, "bytes_base64": base64.b64encode(raw).decode()},
             "public_fields": fields, "field_evidence": proofs, "access_status": "accessible",
             "excluded_fields": ["raw_time_text"] if case == "known_target_clock" else [],
             "original_comparisons": {key: {"status": "supported"} for key in target["fields"]},
             "schedule_review": {"basis": SCHEDULE_REVIEW_BASIS, "reason": "Exact trade track wording."}}

    if case in {"official_day", "verbal_schedule_before_day", "inline_venue", "another_event_cancelled",
                "another_event_refs_track", "joint_organizers", "nested_other_activity",
                "distinct_activity_in_notice", "distinct_notice_heading", "corroborating_schedule",
                "attributed_foreign_activity", "foreign_activity_heading_with_target_reference",
                "short_official_title", "short_same_corroboration", "short_different_parent", "short_other_activity",
                "short_distinct_longer_name", "outer_short_title", "short_documented_child_heading",
                "short_documented_child_sentence", "short_documented_child_link", "short_documented_child_colon",
                "short_documented_child_dash", "short_documented_child_linked_colon",
                "short_documented_child_nested_notice", "short_programme_remarks", "short_programme_inaugural",
                "short_documented_child_scope_reference", "short_documented_child_time_range",
                "short_documented_child_shared_scope", "short_documented_child_list_scope",
                "short_documented_child_appositive_scope", "short_documented_child_list_scope_last",
                "short_documented_child_scope_modal_parenthetical_last", "short_documented_child_scope_modal_parenthetical_first",
                "short_documented_child_scope_nested_parenthetical"}:
        result = validate_observation(target, entry)
        assert result["public_fields"] == fields
        assert result["verification_status"] == "unchecked" and result["schedule_review_required"]
    else:
        with pytest.raises(ValueError, match="exact native event"):
            validate_observation(target, entry)


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Existing native meeting fixture imports POSIX API management')
@pytest.mark.parametrize(("announcement", "later_notice", "same_event", "schedule_supported"), [
    ("Our panel will explore financing adaptation.", "## Related activities\n\nThe other workshop has been cancelled.",
        "confirmed", "confirmed"),
    ("Our panel will explore financing adaptation.", "This event has moved to June 11, 2027.",
        "confirmed", "conflict"),
    ("Our panel will explore financing adaptation.", "The event has moved to Room 3.",
        "confirmed", "conflict"),
    ("Our panel will explore financing adaptation.", "This event will no longer be taking place.",
        "confirmed", "conflict"),
    ("This event will showcase results of the earlier Financing Adaptation Investment session.", "",
        "conflict", "unresolved"),
    ("More details will be provided.", "", "unresolved", "unresolved"),
])
def test_native_schedule_needs_exact_independent_decisions(tmp_path, announcement, later_notice, same_event, schedule_supported):
    from climate_monitor.meetings import process_batch
    from climate_registry.owner_checks import SCHEDULE_REVIEW_BASIS, prepare_owner_checks
    from climate_registry.publication import _approve, migrate_publication
    from test_issue136_meetings import _database as native_database, _candidate

    name = "Financing Adaptation Investment"
    day, clock, room = "10 June 2027", "8:30 - 9:45", "Room 2"
    context = f"# {name}\n\n{day} | {clock} | {room}\n\n{announcement}"
    body = context + (f"\n\n{later_notice}" if later_notice else "")
    database = native_database(tmp_path, [body])
    migrate_publication(database, tmp_path / "backups", apply=True)
    candidate = _candidate(name=name, event_type="meeting", date_evidence=day, location=room,
        organizer=None, raw_time_text=clock, end_date=None, online_url=None,
        deadline_type=None, deadline_date=None, deadline_evidence=None)
    result = process_batch(database, "batch", prompt_text="fixture", prompt_version="v1", provider="fixture",
        model="fixture", extractor=lambda request: {"events": [candidate]})
    assert result["status"] == "succeeded", result
    with sqlite3.connect(database) as db:
        event, source = db.execute("SELECT event_id,event_source_id FROM climate_event_sources").fetchone()
    fields = {"name": name, "event_type": "meeting", "status": "scheduled", "raw_date": day,
        "start_date": "2027-06-10", "date_precision": "day", "raw_time_text": clock, "location": room}
    manifest = _manifest(database, kind="meeting", identity=event, occurrence=source, fields=fields, body=body)
    entry = manifest["observations"][0]
    entry["schedule_review"] = {"basis": SCHEDULE_REVIEW_BASIS, "reason": "The retained official activity page lists this slot."}
    for key in ("event_type", "status"):
        entry["field_evidence"][key].update(excerpt=announcement, record_context=context)
    for key in ("start_date", "date_precision"):
        entry["field_evidence"][key]["excerpt"] = day
    root = tmp_path / "runs"
    assert prepare_owner_checks(database, [manifest], root=root)["ready"] == [manifest]
    staged = _ingest(database, tmp_path, manifest)["candidate_sha256"]
    review = owner_review_template(database, staged)
    review.update(actor={"id": "independent-reviewer", "task_id": "independent-review-task"},
        authorization_reference="owner authorization", audit_reference="independent source assessment",
        reviewed_at="2026-10-15T23:01:00Z", decision="pass", reason="Reviewed exact proposal.")
    decisions = next(iter(review["schedule_reviews"].values()))
    params = {"queue_dir": tmp_path / "queue", "lifecycle_root": root,
        "backup_dir": tmp_path / "backups", "apply": True}
    original = database.read_bytes()
    if same_event == schedule_supported == "confirmed":
        with pytest.raises(RegistryInputError, match="must confirm the same event"):
            approve_owner_check(database, review, **params)
        with sqlite3.connect(database) as db:
            with pytest.raises(ValueError, match="must confirm the same event"):
                _approve(db, staged, {"schema_version": review["schema_version"], "candidate_sha256": staged,
                    "decision": "pass", "actor": review["actor"], "reviewed_at": review["reviewed_at"],
                    "authorization_reference": review["authorization_reference"],
                    "audit_reference": review["audit_reference"], "reason": review["reason"],
                    "source_checks": review["source_checks"]})
            with pytest.raises(ValueError, match="requires exact independent review"):
                _approve(db, staged, {"basis": "legacy accepted"}, status="accepted_legacy")
        stale_evidence = deepcopy(review)
        stale_evidence["source_checks"][0]["packet_sha256"] = "0" * 64
        with pytest.raises(RegistryInputError, match="independent reviewer and exact evidence"):
            approve_owner_check(database, stale_evidence, **params)
    decisions.update(same_event=same_event, schedule_supported=schedule_supported,
        reason=later_notice or announcement)
    author = deepcopy(review)
    author["actor"]["task_id"] = manifest["actor"]["task_id"]
    with pytest.raises(RegistryInputError, match="independent reviewer and exact evidence"):
        approve_owner_check(database, author, **params)
    assert database.read_bytes() == original
    if same_event != "confirmed" or schedule_supported != "confirmed":
        with pytest.raises(RegistryInputError, match="must confirm the same event"):
            approve_owner_check(database, review, **params)
        assert database.read_bytes() == original
        assert not _reader(database, tmp_path).meetings_all(base_date="2026-01-01")
        return
    assert approve_owner_check(database, review, **params)["status"] == "approved"
    meetings = _reader(database, tmp_path).meetings_all(base_date="2026-01-01")
    assert len(meetings) == 1 and meetings[0]["verification_status"] == "verified"
    assert meetings[0]["location"] == room and meetings[0]["status"] == "scheduled"


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Existing native meeting fixture imports POSIX API management')
def test_native_schedule_publishes_only_reviewed_fields_when_venue_conflicts(tmp_path, monkeypatch):
    import api_server
    from fastapi.testclient import TestClient
    from climate_monitor.meeting_fields import merge_meeting_observations
    from climate_monitor.meetings import process_batch
    from climate_registry.acquisition import store_acquisition_batch
    from climate_registry.content_enrichment import bind_current_body
    from climate_registry.information_checks import _writer
    from climate_registry.owner_checks import SCHEDULE_REVIEW_BASIS, prepare_owner_checks
    from climate_registry.publication import migrate_publication, snapshot_entity, stage_snapshot
    from test_issue136_meetings import _candidate, _database as native_database, _stored_batch, _stored_item

    url = ("https://www.ngfs.net/en/news/un-water-conference-water-resilience-economic-and-"
           "financial-imperative-risk-assessment-action-ngfs")
    name = ("UN Water Conference - Water Resilience as an Economic and Financial Imperative: "
            "From Risk Assessment to Action (NGFS, ECB, CBUAE, OECD)")
    day, clock, room = "10 December 2026", "8:30 - 9:45", "Abu Dhabi National Exhibition Center (ADNEC), Special Events Room 2"
    organizers = ("Network for Greening the Financial System (NGFS), alongside the European Central Bank (ECB), "
                  "the Central Bank of the UAE (CBUAE), and the Organisation for Economic Co-operation and Development (OECD)")
    announcement = "will host a side-event"
    body = (f"# {name}\n\nPublished on 10th of November 2026\n\n{day} | {clock} | {room}\n\n"
            "The 2026 United Nations Water Conference will be held from 8-10 December 2026.\n\n"
            f"On this occasion, the {organizers} {announcement} on water-related financial risks.")
    database = native_database(tmp_path, [])
    migrate_publication(database, tmp_path / "backups", apply=True)
    observed = "2026-11-10T00:00:00Z"
    store_acquisition_batch(database, _stored_batch("u39", observed[:10], observed, _stored_item(url, body, observed)))
    candidate = _candidate(name=name, event_type="meeting", start_date="2026-12-10", date_evidence=day,
        location=room, organizer=organizers, raw_time_text=clock, end_date=None, online_url=None,
        deadline_type=None, deadline_date=None, deadline_evidence=None, relevance_reason=None)
    extracted = process_batch(database, "u39", prompt_text="fixture", prompt_version="v1", provider="fixture",
        model="fixture", extractor=lambda request: {"events": [candidate]})
    assert extracted["status"] == "succeeded", extracted
    with sqlite3.connect(database) as db:
        event, source, article_id, original = db.execute(
            "SELECT event_id,event_source_id,article_id,candidate_json FROM climate_event_sources").fetchone()
    fields = {"name": name, "event_type": "meeting", "status": "scheduled", "raw_date": day, "start_date": "2026-12-10",
        "date_precision": "day", "raw_time_text": clock, "organizer": organizers}
    manifest = _manifest(database, kind="meeting", identity=event, occurrence=source, fields=fields, body=body)
    with _writer(database) as db:
        article = snapshot_entity(db, "article", article_id)
        bind_current_body(article)
        stage_snapshot(db, article)
    manifest["checked_at"] = "2026-12-05T23:00:00Z"
    entry = manifest["observations"][0]
    entry["capture"]["captured_at"] = "2026-12-05T22:59:00Z"
    entry["original_comparisons"] = {key: {"status": "conflict" if key == "location" else "supported" if key in fields else "missing"}
        for key in entry["original_comparisons"]}
    assert entry["target"]["fields"]["location"] == room and entry["excluded_fields"] == ["location", "source_urls"]
    entry["schedule_review"] = {"basis": SCHEDULE_REVIEW_BASIS, "reason": "The side-event slot is explicit and venue sources disagree."}
    for key in ("event_type", "status"):
        entry["field_evidence"][key].update(excerpt=announcement, record_context=body)
    for key in ("start_date", "date_precision"):
        entry["field_evidence"][key]["excerpt"] = day

    root = tmp_path / "runs"
    before = database.read_bytes()
    prepared = prepare_owner_checks(database, [manifest], root=root)
    assert prepared["ready"] == [manifest], prepared["invalid"] or prepared["held"]
    other_body = body.replace("financial risks.", "financial risks and implementation.")
    for change, expected in (
        ({"original_comparisons": {k: v for k, v in entry["original_comparisons"].items() if k != "location"}}, "honest disposition"),
        ({"original_comparisons": {**entry["original_comparisons"], "location": {"status": "missing"}}}, "exact native event"),
        ({"excluded_fields": []}, "excluded original fields"),
        ({"capture": {**entry["capture"], "final_url": "https://www.oecd.org/events/"}}, "exact native event"),
        ({"capture": {**entry["capture"], "text": other_body, "sha256": hashlib.sha256(other_body.encode()).hexdigest(),
            "bytes_base64": base64.b64encode(other_body.encode()).decode()}}, "exact native event"),
        ({"public_fields": {**fields, "event_timezone": "GST"}, "field_evidence": {**entry["field_evidence"],
            "event_timezone": {"value": "GST", "excerpt": "GST", "record_context": "08:30–09:45 (GST) | Room 11"}}}, "exact native event"),
        ({"public_fields": {**fields, "raw_time_text": "08:00 - 09:45"}}, "exact native event"),
        ({"public_fields": {**fields, "location": "Room 11"}, "field_evidence": {**entry["field_evidence"],
            "location": {"value": "Room 11", "excerpt": "Room 11", "record_context": "08:30–09:45 (GST) | Room 11"}}}, "exact native event"),
    ):
        prepared = prepare_owner_checks(database, [{**manifest, "observations": [{**entry, **change}]}], root=root)
        assert not prepared["ready"] and expected in prepared["invalid"][0]["reason"]
    assert database.read_bytes() == before

    staged = _ingest(database, tmp_path, manifest)
    assert staged["status"] == "staged"
    reader = _reader(database, tmp_path)
    assert not reader.meetings_all(base_date="2026-12-05")
    review = _review(database, tmp_path, staged["candidate_sha256"])
    review["reviewed_at"] = "2026-12-05T23:01:00Z"
    judgment, = review["schedule_reviews"].values()
    params = {"queue_dir": tmp_path / "queue", "lifecycle_root": root,
        "backup_dir": tmp_path / "backups", "apply": True}
    judgment.update(same_event="confirmed", reason="The sources concern the same side-event.")
    before = database.read_bytes()
    with pytest.raises(RegistryInputError, match="must confirm the same event"):
        approve_owner_check(database, review, **params)
    assert database.read_bytes() == before
    judgment.update(schedule_supported="confirmed", reason="NGFS confirms the day and clock. Conflicting venue is excluded.")
    assert approve_owner_check(database, review, **params)["status"] == "approved"

    with sqlite3.connect(database) as db:
        packet = json.loads(db.execute("SELECT packet_json FROM meeting_check_attempts").fetchone()[0])
        assert db.execute("SELECT candidate_json FROM climate_event_sources").fetchone()[0] == original
    assert packet["owner_observation"] == entry and packet["original_verification_status"] == "conflict"
    meeting, = reader.meetings_all(base_date="2026-12-05")
    assert meeting["owner_agent_verification"]["public_fields"] == fields
    copy = {"event_id": event, "location": "Room 11", "event_timezone": "GST"}
    for records in ([meeting, copy], [copy, meeting]):
        merged, = merge_meeting_observations(records)
        assert not merged.get("location") and not merged.get("event_timezone")
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    response = TestClient(api_server.app).get("/api/registry/meetings?base_date=2026-12-05")
    assert response.status_code == 200
    item, = response.json()["items"]
    assert item["name"] == name and item["start_date"] == "2026-12-10" and item["raw_time_text"] == clock
    assert item["organizer"] == organizers and url in response.text
    assert not item.get("location") and not item.get("event_timezone") and room not in response.text
    wiki = public_wiki_pages(database)["registry-meetings.md"]
    assert name in wiki and "2026-12-10" in wiki and clock in wiki and room not in wiki


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Existing native meeting fixture imports POSIX API management')
def test_native_owner_meeting_keeps_supported_facts_and_truthful_provenance(tmp_path):
    from test_issue136_meetings import _database as native_database, _candidate
    from climate_monitor.meetings import process_batch
    from climate_registry.publication import migrate_publication
    body = "World Climate Summit 2027. June 10–12, 2027. Climate risk agenda."
    database = native_database(tmp_path, [body])
    migrate_publication(database, tmp_path/"backups", apply=True)
    candidate = _candidate(location=None, online_url=None, organizer=None, raw_time_text=None,
        deadline_type=None, deadline_date=None, deadline_evidence=None)
    result = process_batch(database, "batch", prompt_text="fixture", prompt_version="v1", provider="fixture", model="fixture", extractor=lambda request: {"events": [candidate]})
    assert result["status"] == "succeeded", result
    with sqlite3.connect(database) as db:
        event, source = db.execute("SELECT event_id,event_source_id FROM climate_event_sources").fetchone()
    fields = {"name": "World Climate Summit 2027", "event_type": "conference", "status": "scheduled", "raw_date": "10–12 June 2027", "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    final_url = "https://example.com/events/reviewed-final-page"
    manifest = _manifest(database, kind="meeting", identity=event, occurrence=source, fields=fields,
        body="World Climate Summit 2027\n10–12 June 2027\nThe conference is scheduled.\nPRIVATE TOOL FOOTER",
        final_url=final_url)
    for key in ("event_type", "status"):
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = "The conference is scheduled."
    result = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, result["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    requested_url = manifest["observations"][0]["target"]["source_url"]
    def check(current):
        meetings = current.meetings_all(base_date="2026-10-15")
        assert len(meetings) == 1 and meetings[0]["start_date"] == fields["start_date"]
        assert meetings[0]["owner_agent_verification"]["verification_basis"] == "owner-agent-information-check.v1"
        assert meetings[0]["checked_source_url"] == final_url
        assert meetings[0]["source_urls"] == [final_url]
        assert meetings[0]["original_source_url"] == requested_url
        assert meetings[0]["sources"][0]["source_url"] == requested_url
        assert not meetings[0].get("relevance_reason") and "PRIVATE" not in json.dumps(meetings)
    check(reader)
    with reader.public_snapshot(): check(reader)
    from agentic_wiki.chat_evidence import source_urls
    approved_meeting = reader.meetings_all(base_date="2026-10-15")[0]
    assert source_urls(approved_meeting) == [final_url]
    from types import SimpleNamespace
    from agentic_wiki.chat_evidence import EvidenceTurn
    turn = object.__new__(EvidenceTurn)
    turn.source_only = False; turn.sources = []; turn.evidence = []; turn.chars = 0; turn.notes = []
    turn.question = "When is the World Climate Summit?"
    turn.owner = SimpleNamespace(responder=SimpleNamespace(kb=SimpleNamespace(documents=[], source_documents=[])))
    evidence = turn.add(approved_meeting, kind="meeting", text="World Climate Summit 2027", urls=source_urls(approved_meeting))
    assert evidence["source"]["source_urls"] == [final_url]
    assert evidence["source"]["original_source_url"] == requested_url
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    static = RegistryReader.from_public_export(root)
    check(static)
    static_meeting = static.meetings_all(base_date="2026-10-15")[0]
    assert static_meeting["checked_source_url"] == final_url and static_meeting["original_source_url"] == requested_url
    markdown = public_wiki_pages(database)["registry-meetings.md"]
    assert f"Source: [checked source]({final_url})" in markdown
    assert f"Original source link (provenance): [{requested_url}]({requested_url})" in markdown
    assert static.static_snapshot["wiki_pages"]["registry-meetings.md"] == markdown


def _owner_article_with_private_metadata(tmp_path, source, final_url=None, *, report_appearance=False, occurrence_id="occurrence", native_body=False):
    from test_registry_publication import _pdf
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO article_enrichments(enrichment_id,article_id,article_version_id,status,summary,categories_json,keywords_json,language,generator_kind,generator_name,generator_version,generated_at) VALUES('e-good','good','v-good','complete','PRIVATE original enrichment summary','[\"PRIVATE category\"]','[\"PRIVATE keyword\"]','en','manual','PRIVATE generator','v1','2026-09-01T00:00:00Z')")
        if native_body:
            text="Title good. Summary good. Title a. Summary a. Original PDF title. Original PDF observation. Same climate report landing and download."
            body_sha=hashlib.sha256(text.encode()).hexdigest()
            db.execute("INSERT INTO article_content_versions VALUES('native-owner-body','good',?,?,?,'text/markdown',NULL,'fixture','v1','2026-09-01T00:00:00Z')",(body_sha,text,body_sha))
            db.execute("UPDATE articles SET current_content_version_id='native-owner-body',display_policy='full_markdown' WHERE article_id='good'")
        if source != "native":
            _pdf(db, identity="pdf-good", url="https://example.org/"+("good" if source == "linked" else "pdf-only"),
                occurrence_id=occurrence_id, verified=False)
            db.execute("UPDATE pdf_intake_articles SET type_safe_classification_json=?", (json.dumps({"label": "article", "reason": "PRIVATE classifier reason"}),))
        if report_appearance:
            db.execute("INSERT INTO reports VALUES ('review-report','2026-09-28','climate-monitor-2026-09-28.md','Review report',?,'weekly','weekly-pillars-v1',1,1,0,'[]')", ("e" * 64,))
            db.execute("INSERT INTO discoveries VALUES ('review-discovery','review-report',1,'Pillar A','A','good','v-good','https://example.org/good','Title good','Summary good',1,NULL)")
            db.execute("INSERT INTO report_appearances(report_id,article_id,version_id,discovery_id,section,pillar,ordinal,disposition) VALUES ('review-report','good','v-good','review-discovery','Pillar A','A',1,'new')")
        originals = {table: db.execute("SELECT * FROM "+table).fetchall() for table in ("article_enrichments", "pdf_intake_articles", "pdf_intake_article_occurrences")}
    if source == "linked":
        _approve_exact_pdf_alias(database,tmp_path,occurrence=occurrence_id)
    fields = {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region.", "publication_date": "2026-10-02"}
    manifest = _manifest(database, kind="article" if source == "native" else "pdf_article",
        identity="good" if source == "native" else "pdf-good", occurrence="core:good" if source == "native" else occurrence_id,
        fields=fields, body="Climate risk findings\nFlood exposure increased in the study region.\n2 October 2026",
        final_url=final_url)
    manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = "2 October 2026"
    staged = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    return database, originals


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
@pytest.mark.parametrize("source", ["pdf", "linked"])
def test_owner_checked_url_reaches_article_api_wiki_and_chat(tmp_path, monkeypatch, source):
    from agentic_wiki.chat_evidence import EvidenceTurn, source_urls
    from climate_registry.publication import public_wiki_pages
    from fastapi.testclient import TestClient
    import api_server

    final_url = "https://example.org/articles/current"
    original = "https://example.org/" + ("pdf-only" if source == "pdf" else "good")
    database, _ = _owner_article_with_private_metadata(tmp_path, source, final_url=final_url)
    reader = _reader(database, tmp_path)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)

    endpoint = "/api/registry/pdf-intake/articles/pdf-good"
    pdf_detail = client.get(endpoint).json()
    assert pdf_detail["checked_source_url"] == final_url
    assert source_urls(pdf_detail) == [final_url]
    pdf_occurrence = pdf_detail["occurrences"][0]
    assert pdf_occurrence["raw_url"] == original and pdf_occurrence["checked_source_url"] == final_url

    if source == "linked":
        from climate_registry.wiki import _registry_report_markdown

        article_detail = client.get("/api/registry/articles/good").json()
        assert article_detail["checked_source_url"] == final_url
        assert source_urls(article_detail) == [final_url]
        assert article_detail["pdf_occurrences"][0]["raw_url"] == original
        article_list = client.get("/api/registry/articles?page=1&page_size=100&include_pdf=true").json()
        listed = next(item for item in article_list["items"] if item["article_id"] == "good")
        assert listed["checked_source_url"] == final_url
        assert listed["owner_agent_verification"]["final_url"] == final_url
        node = shutil.which("node")
        assert node, "Node.js is required for the actual article-card navigation regression"
        script = Path(__file__).with_name("test_checked_source_article_card.mjs")
        harness_payload = {"items": [listed], "pagination": article_list["pagination"]}
        subprocess.run([node, str(script), json.dumps(harness_payload)], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, check=True)
        page = public_wiki_pages(database)["article-good.md"]
        assert f"Canonical article: [checked source]({final_url})" in page
        assert f"Original canonical/PDF source link (provenance): [{original}]({original})" in page
        assert "Source verification: owner_agent_verified_source; independently reviewed." in page
        for label in ("article citation", "Article citation"):
            lines = [line for line in page.splitlines() if label in line]
            assert lines and all(f"[checked source]({final_url})" in line for line in lines)
            assert all(f"original canonical/source link (provenance): [{original}]({original})" in line for line in lines)
        report = _registry_report_markdown("2026-10-12", "report.md", "f" * 64,
            [{"article": article_detail, "source_report_article": True}], approved_versions=True)
        assert f"Report article citation: [checked source]({final_url})" in report
        assert f"original canonical/source link (provenance): [{original}]({original})" in report
        turn = object.__new__(EvidenceTurn)
        turn.source_only = False
        chunk = type("Chunk", (), {"corpus": "wiki", "path": "wiki/article-good.md"})()
        document = type("Document", (), {"path": "wiki/article-good.md", "markdown": page})()
        assert turn.wiki_source_urls({}, chunk, document) == [final_url]
        from types import SimpleNamespace
        from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
        wiki_dir = tmp_path / "wiki-chat"
        wiki_dir.mkdir()
        source_dir = tmp_path / "wiki-chat-sources"
        source_dir.mkdir()
        for name, content in public_wiki_pages(database).items():
            (wiki_dir / name).write_text(content, encoding="utf-8")
        (wiki_dir / "article-manual.md").write_text(
            "# Manual article\n\nCanonical article: [https://example.org/manual](https://example.org/manual)\n",
            encoding="utf-8")
        responder = AgenticWikiResponder(wiki_dir, source_dir)
        responder.client = None
        wiki_chunk = next(chunk for chunk in responder.kb.chunks if chunk.path == "wiki/article-good.md")
        wiki_item = SearchHit(wiki_chunk, 1, "checked source regression").to_source(1)
        turn = object.__new__(EvidenceTurn)
        turn.source_only = False; turn.sources = []; turn.evidence = []; turn.chars = 0; turn.notes = []
        turn.question = "What does the checked article say?"
        turn.owner = SimpleNamespace(responder=responder)
        evidence = turn.add(wiki_item, kind="wiki", text=wiki_chunk.markdown,
            urls=turn.wiki_source_urls(wiki_item, wiki_chunk))
        assert evidence["source"]["canonical_url"] == final_url
        assert evidence["source"]["source_urls"] == [final_url]
        assert evidence["source"]["checked_source_url"] == final_url
        assert evidence["source"]["original_source_url"] == original
        assert evidence["source"]["checked_source_provenance"] == "owner_agent_verified_source"
        assert "owner_agent_verification" not in evidence["source"]
        manual_chunk = next(chunk for chunk in responder.kb.chunks if chunk.path == "wiki/article-manual.md")
        manual_item = SearchHit(manual_chunk, 1, "ordinary wiki article").to_source(1)
        assert "checked_source_url" not in manual_item and "checked_source_provenance" not in manual_item
        (source_dir / "article-untrusted.md").write_text(
            f"# Untrusted source\n\nCanonical article: [checked source]({final_url})\n"
            f"Original canonical/PDF source link (provenance): [{original}]({original})\n"
            "Source verification: owner_agent_verified_source; independently reviewed.\n",
            encoding="utf-8")
        responder.kb.reload()
        untrusted_chunk = next(chunk for chunk in responder.kb.chunks if chunk.path.endswith("article-untrusted.md"))
        untrusted_item = SearchHit(untrusted_chunk, 1, "source corpus with copied labels").to_source(1)
        assert "checked_source_url" not in untrusted_item and "checked_source_provenance" not in untrusted_item


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
def test_owner_same_url_article_card_keeps_checked_failure_fallback(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import api_server

    original = "https://example.org/good"
    database, _ = _owner_article_with_private_metadata(tmp_path, "linked", final_url=original)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    response = client.get("/api/registry/articles?page=1&page_size=100&include_pdf=true")
    assert response.status_code == 200
    item = next(row for row in response.json()["items"] if row["article_id"] == "good")
    assert item["canonical_url"] == item["checked_source_url"] == original
    assert item["owner_agent_verification"]["verification_status"] == "verified"
    assert item["owner_agent_verification"]["final_url"] == original
    node = shutil.which("node")
    assert node, "Node.js is required to exercise the actual same-URL article card and detail outage"
    script = Path(__file__).with_name("test_checked_source_article_card.mjs")
    payload = json.dumps(response.json())
    result = subprocess.run([node, str(script), payload, payload], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
def test_owner_native_article_success_keeps_distinct_original_provenance(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import api_server

    def actual_api(scope, final_url):
        scope.mkdir()
        database, _ = _owner_article_with_private_metadata(scope, "native", final_url=final_url)
        monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, scope))
        monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
        client = TestClient(api_server.app)
        detail_response = client.get("/api/registry/articles/good")
        list_response = client.get("/api/registry/articles?page=1&page_size=100&include_pdf=true")
        assert detail_response.status_code == list_response.status_code == 200
        detail = detail_response.json()
        listing = list_response.json()
        listed = next(row for row in listing["items"] if row["article_id"] == "good")
        assert detail["owner_agent_verification"]["verification_status"] == "verified"
        assert detail["checked_source_url"] == final_url
        assert detail["canonical_url"] == "https://example.org/good"
        assert not detail.get("pdf_occurrences")
        assert listed["owner_agent_verification"]["final_url"] == final_url
        return {"items": [listed], "pagination": listing["pagination"]}, detail

    approved_list, approved_detail = actual_api(tmp_path / "native-distinct", "https://example.org/events")
    same_list, same_detail = actual_api(tmp_path / "native-equal", "https://example.org/good")
    node = shutil.which("node")
    assert node, "Node.js is required to exercise the actual registered native article click and loader"
    script = Path(__file__).with_name("test_checked_source_article_card.mjs")
    result = subprocess.run(
        [node, str(script), json.dumps(approved_list), json.dumps(same_list),
         json.dumps(approved_detail), json.dumps(same_detail)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
def test_owner_same_url_report_wiki_chat_keeps_checked_destination(tmp_path, monkeypatch):
    from climate_registry.publication import public_wiki_pages, export_public_snapshot
    from fastapi.testclient import TestClient
    import api_server
    from types import SimpleNamespace
    from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
    from agentic_wiki.chat_evidence import EvidenceTurn

    original = "https://example.org/good"
    database, _ = _owner_article_with_private_metadata(tmp_path, "linked", original, report_appearance=True)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    report = client.get("/api/registry/reports/2026-09-28")
    assert report.status_code == 200
    report_article = report.json()["articles"][0]
    assert report_article["canonical_url"] == report_article["checked_source_url"] == original
    assert report_article["owner_agent_verification"]["final_url"] == original

    pages = public_wiki_pages(database)
    report_page = pages["climate-monitor-2026-09-28.md"]
    assert report_page.count(f"]({original})") == 1
    assert f"Report article citation: [checked source]({original})" in report_page
    assert f"original canonical/source link (provenance): `{original}`" in report_page
    export_root = tmp_path / "export-equal"; (export_root / "wiki").mkdir(parents=True)
    export_public_snapshot(database, export_root / "wiki/public-registry.json")
    exported = json.loads((export_root / "wiki/public-registry.json").read_text(encoding="utf-8"))
    assert exported["wiki_pages"]["climate-monitor-2026-09-28.md"] == report_page

    wiki_dir = tmp_path / "wiki-equal"; wiki_dir.mkdir()
    source_dir = tmp_path / "sources-equal"; source_dir.mkdir()
    for name, markdown in pages.items():
        (wiki_dir / name).write_text(markdown, encoding="utf-8")
    responder = AgenticWikiResponder(wiki_dir, source_dir); responder.client = None
    article_chunk = next(item for item in responder.kb.chunks
        if item.path == "wiki/article-good.md" and item.checked_source_url == original)
    report_chunk = next(item for item in responder.kb.chunks
        if item.path == "wiki/climate-monitor-2026-09-28.md" and item.checked_source_url == original)
    assert article_chunk.original_source_url == report_chunk.original_source_url == original
    report_item = SearchHit(report_chunk, 1, "equal checked report citation").to_source(1)
    turn = object.__new__(EvidenceTurn)
    turn.source_only = False; turn.sources = []; turn.evidence = []; turn.chars = 0; turn.notes = []
    turn.question = "What does the report say?"; turn.owner = SimpleNamespace(responder=responder)
    evidence = turn.add(report_item, kind="wiki", text=report_chunk.markdown,
        urls=turn.wiki_source_urls(report_item, report_chunk))
    assert evidence["source"]["canonical_url"] == original
    assert evidence["source"]["checked_source_url"] == original
    assert evidence["source"]["original_source_url"] == original
    assert evidence["source"]["source_urls"] == [original]
    history_fixture = tmp_path / "equal-report-history.json"
    history_fixture.write_text(json.dumps({"source": evidence["source"],
        "checked_url": original, "original_url": original}), encoding="utf-8")
    node = shutil.which("node")
    assert node, "Node.js is required to exercise the actual report-card history and detail-outage path"
    subprocess.run([node, str(Path(__file__).with_name("test_checked_source_report_history.mjs")),
        str(history_fixture)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True)

    pdf_root = tmp_path / "pdf-equal"; pdf_root.mkdir()
    pdf_database, _ = _owner_article_with_private_metadata(pdf_root, "pdf", "https://example.org/pdf-only",
        occurrence_id="pdf-article-occurrence-equal-v7")
    pdf_pages = public_wiki_pages(pdf_database)
    pdf_wiki = tmp_path / "pdf-wiki-equal"; pdf_wiki.mkdir()
    pdf_sources = tmp_path / "pdf-sources-equal"; pdf_sources.mkdir()
    for name, markdown in pdf_pages.items():
        (pdf_wiki / name).write_text(markdown, encoding="utf-8")
    pdf_responder = AgenticWikiResponder(pdf_wiki, pdf_sources); pdf_responder.client = None
    observation = next(item for item in pdf_responder.kb.chunks
        if item.path == "wiki/registry-source-observation-pdf-article-occurrence-equal-v7.md"
        and item.checked_source_url == "https://example.org/pdf-only")
    assert observation.original_source_url == observation.checked_source_url
    pdf_turn = object.__new__(EvidenceTurn)
    pdf_turn.source_only = False; pdf_turn.sources = []; pdf_turn.evidence = []
    pdf_turn.chars = 0; pdf_turn.notes = []; pdf_turn.question = "What was checked?"
    pdf_turn.owner = SimpleNamespace(responder=pdf_responder)
    pdf_item = SearchHit(observation, 1, "equal checked PDF observation").to_source(1)
    pdf_evidence = pdf_turn.add(pdf_item, kind="wiki", text=observation.markdown,
        urls=pdf_turn.wiki_source_urls(pdf_item, observation))
    pdf_source = pdf_evidence["source"]
    assert pdf_source["checked_source_url"] == pdf_source["original_source_url"] == "https://example.org/pdf-only"
    assert pdf_source["source_urls"] == ["https://example.org/pdf-only"]
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(pdf_database, pdf_root))
    pdf_client = TestClient(api_server.app)
    pdf_fixture = {
        "pdf_report": pdf_client.get("/api/registry/pdf-intake/reports/" + "f" * 64 + "?page=1&page_size=5").json(),
        "pdf_list": pdf_client.get("/api/registry/pdf-intake/articles?page=1&page_size=100&include_linked=true").json(),
        "chat_source": pdf_source,
        "checked_url": "https://example.org/pdf-only",
        "original_url": "https://example.org/pdf-only",
    }
    pdf_fixture_path = tmp_path / "equal-pdf-entrypoints.json"
    pdf_fixture_path.write_text(json.dumps(pdf_fixture), encoding="utf-8")
    subprocess.run([node, str(Path(__file__).with_name("test_checked_source_entrypoints.mjs")),
        str(pdf_fixture_path)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True)


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
def test_owner_report_bulk_export_chat_and_category_carriers_keep_checked_role(tmp_path, monkeypatch):
    from climate_registry.publication import public_wiki_pages, export_public_snapshot
    from climate_registry.category_correction import correct_article_categories
    from climate_monitor.taxonomy import load_article_taxonomy
    from fastapi.testclient import TestClient
    import api_server

    original = "https://example.org/good"
    final = "https://example.org/articles/current"
    database, _ = _owner_article_with_private_metadata(tmp_path, "linked", final, report_appearance=True)
    reader = _reader(database, tmp_path)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    report = client.get("/api/registry/reports/2026-09-28")
    assert report.status_code == 200
    report_article = report.json()["articles"][0]
    assert report_article["canonical_url"] == original
    assert report_article["owner_agent_verification"]["final_url"] == final

    report_page = public_wiki_pages(database)["climate-monitor-2026-09-28.md"]
    assert f"Report article citation: [checked source]({final})" in report_page
    assert f"original canonical/source link (provenance): [{original}]({original})" in report_page
    export_root = tmp_path / "export"; (export_root / "wiki").mkdir(parents=True)
    export_public_snapshot(database, export_root / "wiki/public-registry.json")
    exported = json.loads((export_root / "wiki/public-registry.json").read_text(encoding="utf-8"))
    assert exported["wiki_pages"]["climate-monitor-2026-09-28.md"] == report_page

    wiki_dir = tmp_path / "report-wiki"; wiki_dir.mkdir()
    source_dir = tmp_path / "report-sources"; source_dir.mkdir()
    for name, markdown in public_wiki_pages(database).items():
        (wiki_dir / name).write_text(markdown, encoding="utf-8")
    from types import SimpleNamespace
    from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
    from agentic_wiki.chat_evidence import EvidenceTurn
    responder = AgenticWikiResponder(wiki_dir, source_dir); responder.client = None
    chunk = next(item for item in responder.kb.chunks if item.path == "wiki/climate-monitor-2026-09-28.md" and item.checked_source_url == final)
    item = SearchHit(chunk, 1, "checked report citation").to_source(1)
    turn = object.__new__(EvidenceTurn)
    turn.source_only = False; turn.sources = []; turn.evidence = []; turn.chars = 0; turn.notes = []
    turn.question = "What does the report say?"; turn.owner = SimpleNamespace(responder=responder)
    evidence = turn.add(item, kind="wiki", text=chunk.markdown, urls=turn.wiki_source_urls(item, chunk))
    assert evidence["source"]["canonical_url"] == final
    assert evidence["source"]["checked_source_url"] == final
    assert evidence["source"]["original_source_url"] == original
    assert evidence["source"]["source_urls"] == [final]
    history_fixture = tmp_path / "checked-source-report-history.json"
    history_fixture.write_text(json.dumps({"source": evidence["source"], "checked_url": final, "original_url": original}), encoding="utf-8")
    history_script = Path(__file__).with_name("test_checked_source_report_history.mjs")
    node = shutil.which("node")
    assert node, "Node.js is required to exercise the actual Chat report-card history and outage path"
    subprocess.run([node, str(history_script), str(history_fixture)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, check=True)

    pdf_root = tmp_path / "pdf-owner"; pdf_root.mkdir()
    occurrence_id = "pdf-article-occurrence-owner-v5"
    pdf_database, _ = _owner_article_with_private_metadata(pdf_root, "pdf", final, occurrence_id=occurrence_id)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(pdf_database, pdf_root))
    pdf_client = TestClient(api_server.app)
    pdf_report = pdf_client.get("/api/registry/pdf-intake/reports/" + "f" * 64 + "?page=1&page_size=5").json()
    pdf_list = pdf_client.get("/api/registry/pdf-intake/articles?page=1&page_size=100&include_linked=true").json()
    pdf_pages = public_wiki_pages(pdf_database)
    pdf_wiki = tmp_path / "pdf-wiki"; pdf_wiki.mkdir()
    pdf_sources = tmp_path / "pdf-sources"; pdf_sources.mkdir()
    for name, markdown in pdf_pages.items():
        (pdf_wiki / name).write_text(markdown, encoding="utf-8")
    pdf_responder = AgenticWikiResponder(pdf_wiki, pdf_sources); pdf_responder.client = None
    observation_chunk = next(item for item in pdf_responder.kb.chunks
        if item.path == "wiki/registry-source-observation-" + occurrence_id + ".md" and item.checked_source_url == final)
    observation_item = SearchHit(observation_chunk, 1, "checked PDF observation").to_source(1)
    observation_turn = object.__new__(EvidenceTurn)
    observation_turn.source_only = False; observation_turn.sources = []; observation_turn.evidence = []
    observation_turn.chars = 0; observation_turn.notes = []; observation_turn.question = "What was checked?"
    observation_turn.owner = SimpleNamespace(responder=pdf_responder)
    observation_evidence = observation_turn.add(observation_item, kind="wiki", text=observation_chunk.markdown,
        urls=observation_turn.wiki_source_urls(observation_item, observation_chunk))
    assert observation_evidence["source"]["checked_source_url"] == final
    assert observation_evidence["source"]["original_source_url"] == "https://example.org/pdf-only"
    workflow_fixture = {"pdf_report": pdf_report, "pdf_list": pdf_list,
        "chat_source": observation_evidence["source"], "checked_url": final,
        "original_url": "https://example.org/pdf-only"}
    workflow_path = tmp_path / "checked-source-ui-fixture.json"
    workflow_path.write_text(json.dumps(workflow_fixture), encoding="utf-8")
    script = Path(__file__).with_name("test_checked_source_entrypoints.mjs")
    node = shutil.which("node")
    assert node, "Node.js is required for the actual imported-report and Wiki-to-Chat navigation regression"
    subprocess.run([node, str(script), str(workflow_path)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, check=True)

    taxonomy = load_article_taxonomy()
    with sqlite3.connect(database) as db:
        binding = db.execute("SELECT is_visible,published_candidate_sha256,latest_candidate_sha256 FROM registry_publication WHERE entity_kind='article' AND entity_id='good'").fetchone()
    plan = {"schema_version": "registry-category-correction.v1", "taxonomy": {
        "taxonomy_id": taxonomy.taxonomy_id, "sha256": taxonomy.sha256, "definition_yaml": taxonomy.definition_yaml},
        "records": [{"entity_kind": "article", "entity_id": "good", "canonical_url": original,
            "expected_binding": {"is_visible": binding[0], "published_candidate_sha256": binding[1], "latest_candidate_sha256": binding[2]},
            "expected_categories": [], "categories": [taxonomy.categories[0].label, taxonomy.categories[1].label],
            "evidence_basis": "Retained climate source evidence."}]}
    plan_path = tmp_path / "category-correction.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    from climate_registry.errors import RegistryInputError
    with pytest.raises(RegistryInputError, match="category correction original URL or categories differ"):
        correct_article_categories(database=database, manifest=plan_path, apply=True, backup_dir=tmp_path / "category-backups")

    api_server._clear_registry_list_cache()
    categories = client.get("/api/registry/article-categories").json()
    assert categories["items"]
    assert all(not item["categories"] for item in categories["items"])
    node = shutil.which("node")
    assert node, "Node.js is required to check the category graph relationship payload"
    source = (Path(__file__).resolve().parents[1] / "showcase/app.js").read_text(encoding="utf-8")
    start = source.index("function buildArticleCategoryGraph(articles, taxonomy) {")
    end = source.index("\nfunction getNodeRadius(", start)
    script = r'''const assert=require("node:assert/strict");
const payload=JSON.parse(process.argv[1]);
const GRAPH_COPY={articleCategories:{title:"Category Map",hint:"",legendHtml:""}};
''' + source[start:end] + r'''
const graph=buildArticleCategoryGraph(payload.items,payload.taxonomy);
assert.ok(graph.nodes.every(node=>!Object.hasOwn(node,"articles")));
assert.ok(graph.links.every(edge=>!Object.hasOwn(edge,"articles")));
assert.ok(graph.nodes.every(node=>Number.isInteger(node.weight)));
process.stdout.write(JSON.stringify({owner_buttons:0,category_nodes:graph.nodes.length}));'''
    subprocess.run([node, "-e", script, json.dumps(categories)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True)


@pytest.mark.parametrize("source", ["native", "pdf", "linked"])
def test_owner_projection_clears_unreviewed_metadata_and_preserves_dates_across_consumers(tmp_path, source):
    from climate_registry.range_reports import _range_source
    database, originals = _owner_article_with_private_metadata(tmp_path, source)
    def check(current):
        item = current.pdf_article("pdf-good") if source == "pdf" else current.article("good")
        assert item["summary"] == "Flood exposure increased in the study region."
        assert not item.get("categories") and not item.get("keywords") and not item.get("type_safe_classification")
        assert not (item.get("enrichment") or {}).get("generator")
        assert item["publication_date"] == "2026-10-02"
        if source != "pdf":
            assert item["information_date"] == "2026-10-02"
            proof = item["date_observations"][0]["evidence"]
            assert proof["text"] == "2 October 2026" and proof["table"] == "registry_reviews"
            assert proof["record_id"] == item["owner_agent_verification"]["review_id"]
        assert "PRIVATE" not in json.dumps(item)
        if source != "native":
            pdf = current.pdf_article("pdf-good")
            assert not pdf.get("type_safe_classification")
            assert pdf["occurrences"][0]["publication_date"] == "2026-10-02"
            assert "PRIVATE" not in json.dumps(current.pdf_report('f'*64))
    reader = _reader(database, tmp_path)
    check(reader)
    with reader.public_snapshot(): check(reader)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    static = RegistryReader.from_public_export(root)
    check(static)
    assert "PRIVATE" not in (root/"wiki/public-registry.json").read_text()
    assert "PRIVATE" not in json.dumps(public_wiki_pages(database))
    live_range = _range_source(reader, "2026-10-02", "2026-10-02")
    assert "PRIVATE" not in json.dumps(live_range)
    assert "/evidence/source.pdf" not in json.dumps(live_range)
    if source == "linked":
        observation,=live_range["articles"][0]["source_observations"]
        assert observation["observation_id"] == "occurrence"
        assert observation["document_sha256"] == "f"*64 and observation["page"] == 2
        assert observation["filename"] == "source.pdf"
        assert observation["source_observations"] == [{"filename":"source.pdf","observed_at":"2026-08-01T00:00:00Z"}]
    if source != "pdf":
        assert [item["article_id"] for item in live_range["articles"]] == ["good"]
    assert _range_source(static, "2026-10-02", "2026-10-02")["articles"] == live_range["articles"]
    with sqlite3.connect(database) as db:
        for table, rows in originals.items():
            assert db.execute("SELECT * FROM "+table).fetchall() == rows


@pytest.mark.skipif(__import__('os').name == 'nt', reason='Actual API imports POSIX management')
@pytest.mark.parametrize("source", ["native", "pdf", "linked"])
def test_owner_actual_api_hides_metadata_and_keeps_reviewed_linked_date(tmp_path, monkeypatch, source):
    import api_server
    from fastapi.testclient import TestClient
    database, _ = _owner_article_with_private_metadata(tmp_path, source)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    client = TestClient(api_server.app)
    path = "/api/registry/pdf-intake/articles/pdf-good" if source == "pdf" else "/api/registry/articles/good"
    response = client.get(path)
    assert response.status_code == 200 and "PRIVATE" not in response.text
    assert response.json()["publication_date"] == "2026-10-02"
    listed = client.get("/api/registry/articles?include_pdf=true")
    assert listed.status_code == 200 and "PRIVATE" not in listed.text
    if source != "native":
        report = client.get('/api/registry/pdf-intake/reports/'+'f'*64+'?page=1&page_size=5')
        assert report.status_code == 200 and "PRIVATE" not in report.text


@pytest.mark.parametrize("date_scope,quote,expected", [
    ({"start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}, "10–12 June 2027",
        ("Date(s): 2027-06-10", "End date: 2027-06-12", "Date precision: day")),
    ({"start_date": "2027-06", "date_precision": "month"}, "June 2027", ("Date(s): 2027-06", "Date precision: month")),
    ({"deadline_date": "2027-05-01", "date_precision": "day"}, "1 May 2027", ("Deadline: 2027-05-01", "Date precision: day")),
])
def test_owner_wiki_uses_supported_structured_dates_without_excluded_raw_text(tmp_path, monkeypatch, date_scope, quote, expected):
    from climate_registry.wiki import render_runtime_registry
    from climate_registry.range_reports import _range_source
    database = _database(tmp_path); _pdf_pair(database)
    fields = {"name": "IAIS Annual Conference 2027", **date_scope}
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ", fields=fields,
        body="IAIS Annual Conference 2027\n"+quote)
    for key in date_scope:
        manifest["observations"][0]["field_evidence"][key]["excerpt"] = quote
    staged = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]), lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    reader = _reader(database, tmp_path)
    def check(current):
        item = current.pdf_calendar_items_all()[0]
        assert not item.get("raw_date")
        assert all(item.get(key) == value for key, value in date_scope.items())
        report = current.pdf_report(DOC)
        assert all(report["calendar_items"][0].get(key) == value for key, value in date_scope.items())
    check(reader)
    with reader.public_snapshot(): check(reader)
    pages = public_wiki_pages(database)
    assert all(line in pages["registry-meetings.md"].splitlines() for line in expected)
    assert "Date not provided" not in pages["registry-meetings.md"] and "Verified primary observation" not in json.dumps(pages)
    runtime = render_runtime_registry(tmp_path/"runtime", web_database=None, pdf_database=database,
        manifest={"web_items": [], "pdf_occurrence_ids": [], "pdf_calendar_occurrence_ids": ["target-occ"]})
    assert all(line in runtime["registry-meetings.md"].splitlines() for line in expected)
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    static = RegistryReader.from_public_export(root)
    check(static)
    assert all(line in static.static_snapshot["wiki_pages"]["registry-meetings.md"].splitlines() for line in expected)
    assert "Verified primary observation" not in json.dumps(_range_source(reader, "2027-05-01", "2027-05-14"))
    if __import__('os').name != 'nt':
        import api_server
        from fastapi.testclient import TestClient
        monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
        monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
        response = TestClient(api_server.app).get('/api/registry/pdf-intake/reports/'+DOC+'?page=1&page_size=5')
        assert response.status_code == 200
        item = response.json()["calendar_items"][0]
        assert not item.get("raw_date") and all(item.get(key) == value for key, value in date_scope.items())


def _rendered_owner_knowledge_base(tmp_path, pages):
    from agentic_wiki import WikiKnowledgeBase
    wiki, sources = tmp_path/"rendered-wiki", tmp_path/"empty-sources"
    wiki.mkdir(); sources.mkdir()
    for name, markdown in pages.items():
        (wiki/name).write_text(markdown, encoding="utf-8")
    return WikiKnowledgeBase(wiki, sources)


@pytest.mark.parametrize("publication_date,quote", [
    ("2026-08-20", "20-Aug-2026"),
    ("2026-08-07", "7 August 2026"),
    ("2026-08-17", "17 August 2026"),
    (None, ""),
])
def test_owner_pdf_publication_date_survives_source_body_and_retrieval_without_redating_catalog(tmp_path, publication_date, quote):
    from test_registry_publication import _pdf
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        _pdf(db, identity="pdf-good", verified=False, occurrence={"summary": "PRIVATE last updated 2026-08-19; planned event 2026-09-01",
            "summary_basis": "verbatim_pdf_article_row"})
        original = db.execute("SELECT * FROM pdf_intake_article_occurrences").fetchall()
    fields = {"title": "Climate risk findings", "summary": "Flood exposure increased in the study region."}
    if publication_date:
        fields["publication_date"] = publication_date
    manifest = _manifest(database, kind="pdf_article", identity="pdf-good", occurrence="occurrence", fields=fields,
        body="Climate risk findings\nFlood exposure increased in the study region.\n"+quote)
    if publication_date:
        manifest["observations"][0]["field_evidence"]["publication_date"]["excerpt"] = quote
    staged = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]),
        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path/"queue", backup_dir=tmp_path/"backups", apply=True)
    pages = public_wiki_pages(database)
    name = "registry-source-observation-occurrence.md"
    markdown = pages[name]
    assert fields["title"] in markdown and fields["summary"] in markdown
    if publication_date:
        assert "Source publication date: " + publication_date in markdown
    else:
        assert "publication date:" not in markdown.lower()
    assert "PRIVATE" not in markdown and "2026-08-19" not in markdown and "2026-09-01" not in markdown
    kb = _rendered_owner_knowledge_base(tmp_path, pages)
    chunks = [chunk for chunk in kb.chunks if chunk.path == "wiki/"+name]
    assert len(chunks) == 1 and fields["summary"] in chunks[0].text
    if publication_date:
        assert "Source publication date: " + publication_date in chunks[0].text
    else:
        assert "publication date:" not in chunks[0].text.lower()
    catalog = next(row for row in kb.document_catalog() if row["path"] == "wiki/"+name)
    assert catalog["date"] == "-" and catalog["display_date"] is None
    root = tmp_path/"static"; (root/"wiki").mkdir(parents=True)
    export_public_snapshot(database, root/"wiki/public-registry.json")
    assert RegistryReader.from_public_export(root).static_snapshot["wiki_pages"][name] == markdown
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM pdf_intake_article_occurrences").fetchall() == original


@pytest.mark.parametrize("name,location,url,dates,pages", [
    ("Asia-Pacific Social Protection Week 2026: Empowered Lives, Resilient Futures",
     "Auditorium Halls 1-4, ADB Headquarters, Manila, Philippines",
     "https://www.adb.org/news/events/asia-pacific-social-protection-week-2026", "6 - 8 October 2026", [7, 9]),
    ("COP31", "Antalya, Türkiye", "https://unfccc.int/cop31", "9 to 20 November 2026", [11]),
    ("Pre-COP 31", None, "https://unfccc.int/cop31", "5-8 October 2026", [9]),
])
def test_owner_pdf_meeting_scoped_venue_and_evidence_link_survive_retrieval(tmp_path, name, location, url, dates, pages):
    from climate_registry.wiki import _render_registry_meetings
    fields = {"name": name, "raw_date": dates}
    if location:
        fields["location"] = location
    observations = [{"occurrence_id": "obs-"+str(index), "source_document_sha256": str(index+1)*64,
        "source_filename": "report-"+str(index)+".pdf", "page": page, "summary": ""}
        for index, page in enumerate(pages)]
    item = {**fields, "origin": "pdf_import", "verification_status": "verified", "pdf_observations": observations,
        "owner_agent_verification": {"public_fields": fields, "source_url": url},
        "location": "PRIVATE raw venue", "organizer": "PRIVATE organizer", "event_timezone": "PRIVATE timezone",
        "raw_time_text": "PRIVATE time", "relevance_reason": "PRIVATE relevance", "source_urls": ["https://unvalidated.example/"]}
    markdown = _render_registry_meetings([item])
    assert "Source: ["+url+"]("+url+")" in markdown
    if location:
        assert "Location: " + location in markdown
    else:
        assert "Location:" not in markdown
    for observation in observations:
        assert observation["source_document_sha256"] in markdown and "page "+str(observation["page"]) in markdown
    assert "PRIVATE" not in markdown and "unvalidated.example" not in markdown
    kb = _rendered_owner_knowledge_base(tmp_path, {"registry-meetings.md": markdown})
    chunk = next(chunk for chunk in kb.chunks if chunk.heading == name)
    assert name in chunk.text and dates in chunk.text and url in chunk.text and url in chunk.urls
    if location:
        assert "Location: " + location in chunk.text
    else:
        assert "Location:" not in chunk.text
    assert "PRIVATE" not in chunk.text and "unvalidated.example" not in chunk.text


def test_v1_multisource_review_allows_empty_sibling_but_rejects_conflicting_nonempty_scope(tmp_path):
    import copy

    def manifest_for(root, *, conflicting=False):
        root.mkdir()
        database = _database(root)
        _pdf_pair(database, target_extra={"source_urls": [
            "https://example.org/target", "https://example.org/target-secondary"]})
        fields = {"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027",
            "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
        body = "IAIS Annual Conference 2027\nIAIS Alternate Annual Conference 2027\n10–12 June 2027\nPRIVATE TOOL FOOTER"
        manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
            fields=fields, body=body)
        assert len(manifest["plan"]["targets"]) == 2
        second = copy.deepcopy(manifest["observations"][0])
        second["target"] = next(x for x in manifest["plan"]["targets"] if x["source_url"].endswith("-secondary"))
        second["capture"]["requested_url"] = second["target"]["source_url"]
        second["capture"]["final_url"] = second["target"]["source_url"]
        if conflicting:
            alternative = "IAIS Alternate Annual Conference 2027"
            second["public_fields"]["name"] = alternative
            second["field_evidence"]["name"] = {"value": alternative, "excerpt": alternative,
                "record_context": alternative}
            second["excluded_fields"] = sorted(key for key, value in second["target"]["fields"].items()
                if value is not None and value != "" and key != "source_document_sha256"
                and second["public_fields"].get(key) != value)
        else:
            second["public_fields"] = {}
            second["field_evidence"] = {}
            second["excluded_fields"] = sorted(key for key, value in second["target"]["fields"].items()
                if value is not None and value != "" and key != "source_document_sha256")
        manifest["observations"].append(second)
        return database, manifest

    database, manifest = manifest_for(tmp_path / "empty-sibling")
    staged = _ingest(database, tmp_path / "empty-sibling", manifest)
    review = owner_review_template(database, staged["candidate_sha256"])
    assert len(review["source_checks"]) == 2

    database, manifest = manifest_for(tmp_path / "conflicting-sibling", conflicting=True)
    staged = _ingest(database, tmp_path / "conflicting-sibling", manifest)
    with pytest.raises(ValueError, match="sources disagree"):
        owner_review_template(database, staged["candidate_sha256"])
