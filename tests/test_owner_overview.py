"""Owner publication of a PDF-backed overview of the original report."""

import base64
from copy import deepcopy
import hashlib
import json
import sqlite3

import pytest

from climate_registry.acquisition_review import digest
from climate_registry.display import DisplayReader
from climate_registry.errors import RegistryInputError
from climate_registry.owner_checks import (
    approve_owner_check, ingest_owner_check, owner_review_template, plan_owner_check,
    prepare_owner_checks, validate_manifest,
)
from climate_registry.owner_overview import OVERVIEW
from climate_registry.publication import _approve, stage_entities
from test_verified_publication import DOC, _database, _reader


def capture(text, url, title, time, tool):
    data = text.encode("utf-8")
    return {"requested_url": url, "final_url": url, "title": title, "captured_at": time, "tool": tool,
            "text": text, "bytes_base64": base64.b64encode(data).decode(), "sha256": hashlib.sha256(data).hexdigest()}


def manifest(tmp_path, identity, text, title, summary, passages, metadata, directory, work_title, *, link_anchors=False):
    database = _database(tmp_path)
    attachment = identity["attachment_handoff"]
    url = attachment["source"]["requested_url"]
    time = attachment["artifacts"][0]["observed_at"]
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at) VALUES('pdf-overview',?,?,'2026-12-02')",
                   (directory, work_title))
        for pos, context in enumerate(("Title link position", "Source link position"), 1):
            raw = {"title": work_title, "summary": context, "report_date": "2026-09-14",
                   "source_document_sha256": DOC, "page": 53, "raw_url": directory,
                   "summary_basis": "verbatim_pdf_article_row"}
            if link_anchors:
                del raw["title"]
                raw["anchor_text"] = work_title if pos == 1 else directory
                raw["summary"] = "Both links are from the same original passage."
            content_sha = "1"*64 if link_anchors else str(pos)*64
            db.execute("INSERT INTO pdf_intake_article_occurrences VALUES(?,'pdf-overview',?,53,?,'2026-09-14',NULL,?,?,?)",
                       (f"pdf-article-occurrence-{pos:024x}", DOC, directory, content_sha, str(pos+2)*64, json.dumps(raw)))
        stage_entities(db)
    result = plan_owner_check(database, "pdf_article", "pdf-overview", with_editorial_metadata=True)
    source = capture(text, url, title, time, identity["extraction_tool"])
    public_fields = {"title": title, "summary": summary}
    values = {"categories": list(metadata["categories"]), "keywords": list(metadata["keywords"])}
    evidence = {key: [{"value": value, "excerpt": excerpt, "record_context": excerpt,
                      "reason": "This literal passage addresses the selected topic."}
                     for value, excerpt in metadata[key].items()] for key in metadata}
    observations = []
    for target in result["plan"]["targets"]:
        original = {k: v for k, v in target["fields"].items() if v not in (None, "") and k != "source_document_sha256"}
        example = passages[0]["excerpt"]
        observations.append({"target": target, "access_status": "accessible", "capture": source,
            "source_identity": identity, "public_fields": public_fields, "field_evidence": {
                "title": {"value": title, "excerpt": title, "record_context": title},
                "summary": {"value": summary, "excerpt": example, "record_context": example,
                            "section": "article_body", "support": "complete", "supporting_passages": passages},
            }, "excluded_fields": sorted(k for k, v in original.items() if public_fields.get(k) != v),
            "original_comparisons": {k: {"status": "missing"} for k in original},
            "editorial_metadata": {"basis": "source_capture_editorial_classification", "capture_sha256": source["sha256"],
                "public_fields_sha256": digest(public_fields), **values, "evidence": evidence}})
    result.update(actor={"id": "fixture-author", "task_id": "fixture-authorship"}, checked_at="2026-12-04T23:00:00Z",
                  authorization_reference="FIXTURE local only", audit_reference="FIXTURE", observations=observations)
    return database, result


def review(database, sha, *, scope=True, date=False):
    receipt = owner_review_template(database, sha)
    receipt.update(actor={"id": "fixture-reviewer", "task_id": "fixture-review-task"},
                   reviewed_at="2026-12-04T23:45:00Z", authorization_reference="FIXTURE local only",
                   audit_reference="FIXTURE", decision="pass", reason="Reviewed exact sources and scope in fixture")
    if scope and not date:
        for judgment in receipt["overview_reviews"].values():
            judgment.update(same_work="confirmed", overview_scope_supported="confirmed",
                            reason="Fixture same publication and literal overview passages")
    return receipt


def handoff(url, mime, text, job, *, derived=None):
    date = "2026-12-04T22:00:00Z"
    bodies = [(mime, text)] + ([("text/markdown", derived)] if derived is not None else [])
    artifacts = [{"artifact_id": f"{job}-{i}", "observation_id": f"{job}-obs-{i}",
                  "role": "derived" if i else "source", "mime_type": kind,
                  "source_url": url, "observed_at": date, "sha256": hashlib.sha256(body).hexdigest(),
                  "size_bytes": len(body), "lineage": [{"relation": "derived_from", "source_artifact_id": f"{job}-0",
                      "source_observation_id": f"{job}-obs-0"}] if i else []}
                 for i, (kind, body) in enumerate(bodies)]
    result = {"schema_version": "acquisition-handoff.v1", "job_id": job, "status": "completed", "errors": [],
              "source": {"requested_url": url, "current_url": url, "final_url": url, "redirects": []},
              "artifacts": artifacts, "attempts": [{"requested_url": url, "final_url": url, "outcome": "succeeded",
                  "http_status": 200, "robots_decisions": [{"target_url": url, "decision": "allowed"}]}],
              "usage": {"bytes_received": len(text)}}
    return {**result, "handoff_id": digest(result)}


@pytest.mark.parametrize("link_anchors", [False, True])
def test_overview_requires_local_acquisition_and_exact_independent_approval(tmp_path, monkeypatch, link_anchors):
    from pypdf import __version__ as pypdf_version
    from climate_registry import owner_checks

    directory = "https://example.org/publication"
    attachment = "https://example.org/overview.pdf"
    title = "Climate risk findings"
    full_title = f"{title}: Port resilience"
    body = "## Page 1\n\nClimate risk findings\nOVERVIEW\nPUB/2026 (Overview)\nFlood exposure increased."
    catalog = f"[{title} (OVERVIEW)]({attachment})\n\n(PUB/2026 (Overview)) -\n26 Nov 2026\n\n"
    catalog += f"[{full_title}](https://example.org/full.pdf)\n\n(PUB/2026) -\n26 Nov 2026"
    identity = {"kind": OVERVIEW, "report_number": "PUB/2026", "directory_text": catalog,
                "directory_handoff": handoff(directory, "text/html", b"html", "directory", derived=catalog.encode()),
                "attachment_handoff": handoff(attachment, "application/pdf", b"pdf", "overview"),
                "extraction_tool": "climate_registry.capture.extract_pdf.v1", "pypdf_version": pypdf_version}
    metadata = {"categories": {"Physical Risk": "Flood exposure increased."},
                "keywords": dict.fromkeys(("flood", "exposure", "ports"), "Flood exposure increased.")}
    db, draft = manifest(tmp_path, identity, body, title, "The official Overview reports increased flood exposure.",
                         [{"page": 1, "excerpt": "Flood exposure increased."}], metadata, directory, full_title,
                         link_anchors=link_anchors)
    before = db.read_bytes()
    with pytest.raises(RegistryInputError, match="original local acquisition runtime"):
        ingest_owner_check(db, draft, queue_dir=tmp_path / "queue", backup_dir=tmp_path / "backup", apply=True)
    wrong = deepcopy(draft)
    wrong["observations"][0]["field_evidence"]["summary"]["supporting_passages"] = [{"page": 2, "excerpt": "Flood"}]
    with pytest.raises(ValueError, match="literal supporting passages"):
        validate_manifest(wrong)
    wrong = deepcopy(draft)
    wrong["observations"][0]["source_identity"]["directory_text"] += "\nModified directory"
    with pytest.raises(ValueError, match="identity differs"):
        validate_manifest(wrong)
    if link_anchors:
        wrong = deepcopy(draft)
        wrong["observations"] = [row for row in wrong["observations"] if row["target"]["fields"]["anchor_text"] == directory]
        with pytest.raises(ValueError, match="title anchor in the same original PDF passage"):
            validate_manifest(wrong)
        for key, value, error in (
            ("page", 54, "title anchor in the same original PDF passage"),
            ("content_sha256", "0"*64, "title anchor in the same original PDF passage"),
            ("raw_url", "https://example.org/other", "exact original PDF source binding"),
        ):
            wrong = deepcopy(draft)
            target = next(row["target"] for row in wrong["observations"] if row["target"]["fields"]["anchor_text"] == directory)
            planned = next(row for row in wrong["plan"]["targets"] if row["occurrence_id"] == target["occurrence_id"])
            target["source_binding"][key] = planned["source_binding"][key] = value
            with pytest.raises(ValueError, match=error):
                validate_manifest(wrong)
        wrong = deepcopy(draft)
        target = next(row["target"] for row in wrong["observations"] if row["target"]["fields"]["anchor_text"] != directory)
        planned = next(row for row in wrong["plan"]["targets"] if row["occurrence_id"] == target["occurrence_id"])
        target["fields"]["anchor_text"] = planned["fields"]["anchor_text"] = "A different publication"
        with pytest.raises(ValueError, match="original PDF title or title anchor"):
            validate_manifest(wrong)
    assert db.read_bytes() == before

    # Only the local I/O is stubbed here. The real U65 replay also uses owned upstream Jobs and PDF extraction.
    monkeypatch.setattr(owner_checks, "verify_archives", lambda manifest, path: None)
    queue, backups, life = tmp_path / "queue", tmp_path / "backup", tmp_path / "lifecycle"
    assert prepare_owner_checks(db, [draft], root=life)["ready"] == [draft]
    stage = ingest_owner_check(db, draft, queue_dir=queue, backup_dir=backups, apply=True)
    sha = stage["candidate_sha256"]
    with sqlite3.connect(db) as connection:
        for status, message in (("pass", "exact new candidate"), ("accepted_legacy", "exact independent")):
            with pytest.raises(ValueError, match=message):
                _approve(connection, sha, {"schema_version": "registry-final-review.v1"}, status=status)
    bad = review(db, sha)
    bad.pop("overview_reviews")
    with pytest.raises(RegistryInputError, match="same official report"):
        approve_owner_check(db, bad, queue_dir=queue, backup_dir=backups, lifecycle_root=life, apply=True)
    good = review(db, sha)
    assert len(good["overview_reviews"]) == 2
    assert approve_owner_check(db, good, queue_dir=queue, backup_dir=backups, lifecycle_root=life, apply=True)["status"] == "approved"
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        article = DisplayReader(connection).article("pdf-overview", pdf=True)
    assert article["checked_source_url"] == attachment and article["original_source_url"] == directory
    assert article["owner_agent_verification"]["source_representation"]["kind"] == OVERVIEW
    assert "official Overview" in article["summary"]
    assert len(_reader(db, tmp_path).pdf_article("pdf-overview")["occurrences"]) == 2
