"""An exact, independently reviewed archive capture may supply a PDF sort date."""
from base64 import b64decode, b64encode
from copy import deepcopy
import hashlib
from html import escape
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from climate_registry.article_dates import content_date_projection, validate_exported_content_update
from climate_registry.display import DisplayReader
from climate_registry.errors import RegistryInputError
from climate_registry.owner_checks import ingest_owner_check, plan_owner_check
from climate_registry.owner_dates import REVIEWED_COLLECTION, _HTML_EXTRACTION
from climate_registry.publication import export_public_snapshot, public_wiki_pages
from climate_registry.read_api import RegistryReader
from test_owner_checks import _editorial_manifest, _ingest
from test_owner_publication_dates import _approve, _date_fields_manifest, _date_manifest, _date_review
from test_verified_publication import DOC, _database, _reader


def _encoded(body):
    return b64encode(body).decode("ascii")


def _hex(body):
    return hashlib.sha256(body).hexdigest()


def _seed_pdf(database, tmp_path, identity, occurrence, *, final_url=None, body=None):
    url = f"https://example.org/{identity}"
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at) VALUES(?,?,?,?)",
            (identity, url, "Observed PDF title", "2026-09-14"))
        raw = {"title": "Observed PDF title", "summary": "Observed PDF summary", "report_date": "2026-09-14",
            "source_document_sha256": DOC, "page": 8, "raw_url": url, "summary_basis": "verbatim_pdf_article_row"}
        db.execute("INSERT INTO pdf_intake_article_occurrences VALUES(?,?,?,8,?,'2026-09-14',NULL,?,?,?)",
            (occurrence, identity, DOC, url, "e" * 64, "f" * 64, json.dumps(raw)))
    manifest = _editorial_manifest(database, kind="pdf_article", identity=identity, occurrence=occurrence, body=body)
    if final_url:
        manifest["observations"][0]["capture"]["final_url"] = final_url
    staged = _ingest(database, tmp_path, manifest)
    assert _approve(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))["status"] == "approved"


def _archive(proof, body, **changes):
    meta = {"requested": proof["source_url"], "final": proof["final_url"], "at": proof["captured_at"],
        "http": proof["http_status"], "bytes_sha256": _hex(body), "status": "captured", "format": "HTML",
        "tool": "climate_registry.fetch.fetch_document", "mime": "text/html", **changes}
    metadata = json.dumps(meta).encode("utf-8")
    proof["capture_metadata_sha256"] = _hex(metadata)
    return {"source_bytes_base64": _encoded(body), "metadata_base64": _encoded(metadata)}


def _collection_manifest(database, *, identity="pdf-good", occurrence="occurrence"):
    manifest = plan_owner_check(database, "pdf_article", identity, date_fields=[REVIEWED_COLLECTION])
    plan = manifest["plan"]
    target = next(row for row in plan["targets"] if row["occurrence_id"] == occurrence)
    with sqlite3.connect(database) as db:
        snapshot = json.loads(db.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?",
            (plan["baseline_candidate_sha256"],)).fetchone()[0])
    attempt = next(row for row in snapshot["tables"]["article_check_attempts"] if row["occurrence_id"] == occurrence)
    capture = json.loads(attempt["packet_json"])["owner_observation"]["capture"]
    html = ("<html><main>" + "".join(f"<p>{escape(line)}</p>" for line in capture["text"].splitlines()) + "</main></html>").encode("utf-8")
    evidence = {"source_url": capture["requested_url"], "final_url": capture["final_url"], "captured_at": capture["captured_at"],
        "prior_captured_at": capture["captured_at"], "media_type": "text/html",
        "http_status": 200, "extraction_method": _HTML_EXTRACTION, "prior_packet_sha256": attempt["packet_sha256"], "derived_text_sha256": capture["sha256"],
        "source_bytes_sha256": _hex(html)}
    manifest.update(actor={"id": "archive-author", "task_id": "prepare-archive"}, checked_at="2026-10-16T12:00:00Z",
        audit_reference="archive/new-date-check", authorization_reference="owner-authorized-capture-date",
        observations=[{"target": target, "public_fields": {REVIEWED_COLLECTION: capture["captured_at"]},
            "field_evidence": {REVIEWED_COLLECTION: evidence}}], collection_archive=_archive(evidence, html))
    return manifest


def test_collection_date_requires_independent_review_and_projects_identically(tmp_path):
    database = _database(tmp_path)
    _seed_pdf(database, tmp_path, "pdf-good", "occurrence")
    _seed_pdf(database, tmp_path, "pdf-a-undated", "other-occurrence")
    reader = _reader(database, tmp_path)
    initial = reader.pdf_article("pdf-good")
    assert initial["content_date_basis"] == "unknown"
    assert reader.pdf_articles(page_size=1)["items"][0]["article_id"] == "pdf-a-undated"
    manifest = _collection_manifest(database)
    staged = _ingest(database, tmp_path, manifest)
    assert staged["status"] == "staged"
    assert reader.pdf_article("pdf-good") == initial
    assert _ingest(database, tmp_path, manifest)["status"] == "no-op"
    receipt = _date_review(database, tmp_path, staged["candidate_sha256"])
    assert receipt["enrichment_contract"]["date_and_sort_basis"]["content_date_basis"] == "collection_time"
    wrong_reviewer = {**receipt, "actor": manifest["actor"]}
    with pytest.raises(RegistryInputError, match="independent actor and task"):
        _approve(database, tmp_path, wrong_reviewer)
    assert reader.pdf_article("pdf-good") == initial
    result = _approve(database, tmp_path, receipt)
    assert result["status"] == "approved"
    assert _approve(database, tmp_path, receipt)["status"] == "no-op"
    direct = reader.pdf_article("pdf-good")
    assert direct["content_date"] == "2026-10-15"
    assert direct["content_date_basis"] == "collection_time"
    assert direct["content_date_label"] == "Collected on"
    assert direct["content_date_evidence"]["review_id"] == result["review_id"]
    assert direct.get("publication_date") is None and direct.get("first_collected_at") is None
    assert content_date_projection({**direct, "updated_date": "2026-10-16"})["content_date_basis"] == "collection_time"
    for field in ("title", "summary", "categories", "keywords", "canonical_url"):
        assert direct[field] == initial[field]
    for context in (reader.public_snapshot(), reader.public_snapshot(direct=True)):
        with context:
            assert reader.pdf_article("pdf-good") == direct
            assert reader.pdf_articles(page_size=1)["items"][0]["article_id"] == "pdf-good"
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        assert DisplayReader(db).pdf_articles(page=1, page_size=1)["items"][0]["article_id"] == "pdf-good"
        assert db.execute("SELECT COUNT(*) FROM pdf_article_date_observations").fetchone()[0] == 0
        frozen = db.execute("SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?",
            (staged["candidate_sha256"],)).fetchone()[0]
        assert "source_bytes_base64" not in frozen and "metadata_base64" not in frozen
    static = tmp_path / "static"
    (static / "wiki").mkdir(parents=True)
    export_public_snapshot(database, static / "wiki/public-registry.json")
    exported = RegistryReader.from_public_export(static)
    assert exported.pdf_articles(page_size=1)["items"][0]["article_id"] == "pdf-good"
    assert exported.pdf_article("pdf-good")["content_date_evidence"] == direct["content_date_evidence"]
    publication = _ingest(database, tmp_path, _date_manifest(database, source="pdf", date="2026-10-02"))
    _approve(database, tmp_path, _date_review(database, tmp_path, publication["candidate_sha256"]))
    dated = reader.pdf_article("pdf-good")
    assert dated["content_date"] == "2026-10-02"
    assert dated["content_date_basis"] == "publication_date"


def test_collection_preflight_rejects_altered_archives_and_unapproved_source_bindings(tmp_path):
    database = _database(tmp_path)
    _seed_pdf(database, tmp_path, "pdf-good", "occurrence")
    with pytest.raises(ValueError, match="separate PDF article date check"):
        plan_owner_check(database, "pdf_article", "pdf-good", date_fields=[REVIEWED_COLLECTION, "publication_date"])
    with pytest.raises(ValueError, match="independent source review"):
        plan_owner_check(database, "pdf_article", "pdf-good", date_fields=[REVIEWED_COLLECTION], human_date_override=True)
    manifest = _collection_manifest(database)
    for change, error in (
        ("raw_bytes", "SHA"), ("status", "HTTP 200"), ("partial", "HTTP 200"),
        ("final_url", "exact successful"), ("coherent_replacement", "re-extraction"),
        ("missing_archive", "requires the original"), ("other_packet", "approved same-article"),
        ("capture_time", "differs from the approved capture"), ("unknown_extractor", "extraction method"),
    ):
        bad = deepcopy(manifest)
        entry = bad["observations"][0]
        proof = entry["field_evidence"][REVIEWED_COLLECTION]
        body = b"<html><body>Replacement body.</body></html>"
        if change == "raw_bytes":
            bad["collection_archive"]["source_bytes_base64"] = _encoded(body)
        elif change == "status":
            proof["http_status"] = 403
        elif change == "partial":
            proof["http_status"] = 206
            bad["collection_archive"] = _archive(proof, b64decode(manifest["collection_archive"]["source_bytes_base64"]))
        elif change == "coherent_replacement":
            proof["source_bytes_sha256"] = _hex(body)
            bad["collection_archive"] = _archive(proof, body)
        elif change == "unknown_extractor":
            proof["extraction_method"] = "another HTML extraction"
        elif change == "final_url":
            proof["final_url"] = "https://example.org/different"
        elif change == "missing_archive":
            bad.pop("collection_archive")
        elif change == "other_packet":
            proof["prior_packet_sha256"] = "0" * 64
        elif change == "capture_time":
            proof["captured_at"] = entry["public_fields"][REVIEWED_COLLECTION] = "2026-10-15T22:59:01Z"
            proof["prior_captured_at"] = proof["captured_at"]
            bad["collection_archive"] = _archive(proof, b64decode(manifest["collection_archive"]["source_bytes_base64"]))
        with pytest.raises(RegistryInputError, match=error):
            _ingest(database, tmp_path, bad)
    assert _reader(database, tmp_path).pdf_article("pdf-good")["content_date_basis"] == "unknown"
    assert content_date_projection({REVIEWED_COLLECTION: "2026-10-15T22:59:00Z",
        "updated_date": "2026-10-16"})["content_date_basis"] == "unknown"


def _source_pdf(body):
    from reportlab.pdfgen import canvas
    output = BytesIO()
    document = canvas.Canvas(output, invariant=1)
    document.drawString(72, 720, body)
    document.save()
    return output.getvalue()


def test_pdf_recapture_uses_new_success_completion_with_the_same_approved_redirect(tmp_path):
    database = _database(tmp_path)
    final_url = "https://example.org/pdf-download"
    body = "Climate risk findings Flood exposure increased in the study region."
    _seed_pdf(database, tmp_path, "pdf-good", "occurrence", final_url=final_url, body=body)
    manifest = _collection_manifest(database)
    entry = manifest["observations"][0]
    proof = entry["field_evidence"][REVIEWED_COLLECTION]
    original = _source_pdf(body)
    method = "pdftotext -raw; UTF-8 whitespace normalized"
    completed = "2026-10-16T10:59:02Z"
    proof.update(media_type="application/pdf", captured_at=completed, source_bytes_sha256=_hex(original), extraction_method=method)
    entry["public_fields"][REVIEWED_COLLECTION] = completed
    data = {"requested_url": proof["source_url"], "final_url": final_url, "content_type": "application/pdf",
        "request_started_at": "2026-10-16T10:59:00Z", "response_headers_at": "2026-10-16T10:59:01Z",
        "completed_at": completed, "http_status": 200, "sha256": _hex(original), "existing_sha256": _hex(original),
        "bytes": len(original), "approved_candidate_sha256": manifest["plan"]["baseline_candidate_sha256"],
        "approved_packet_capture_sha256": proof["derived_text_sha256"], "extracted_text_sha256": proof["derived_text_sha256"],
        "original_sha_matches": True, "approved_packet_text_matches": True, "extraction_method": method}
    wrong_pdf = _source_pdf("Unrelated coastal engineering work in another region.")
    forged = deepcopy(manifest)
    forged_proof = forged["observations"][0]["field_evidence"][REVIEWED_COLLECTION]
    forged_proof["source_bytes_sha256"] = _hex(wrong_pdf)
    fake_metadata = json.dumps({**data, "sha256": _hex(wrong_pdf), "existing_sha256": _hex(wrong_pdf),
        "bytes": len(wrong_pdf)}).encode("utf-8")
    forged_proof["capture_metadata_sha256"] = _hex(fake_metadata)
    forged["collection_archive"] = {"source_bytes_base64": _encoded(wrong_pdf), "metadata_base64": _encoded(fake_metadata)}
    with pytest.raises(RegistryInputError, match="re-extraction"):
        _ingest(database, tmp_path, forged)
    for changes, error in (({"http_status": None}, "successful HTTP capture"),
            ({"response_headers_at": "2026-10-16T10:59:03Z"}, "recapture.*chronology"),
            ({"existing_sha256": "0" * 64}, "successful HTTP capture"),
            ({"approved_candidate_sha256": "0" * 64}, "successful HTTP capture"),
            ({"extracted_text_sha256": "0" * 64}, "successful HTTP capture")):
        bad = deepcopy(manifest)
        metadata = json.dumps({**data, **changes}).encode("utf-8")
        bad["collection_archive"] = {"source_bytes_base64": _encoded(original), "metadata_base64": _encoded(metadata)}
        bad["observations"][0]["field_evidence"][REVIEWED_COLLECTION]["capture_metadata_sha256"] = _hex(metadata)
        with pytest.raises(RegistryInputError, match=error):
            ingest_owner_check(database, bad, queue_dir=tmp_path / "queue")
    metadata = json.dumps(data).encode("utf-8")
    manifest["collection_archive"] = {"source_bytes_base64": _encoded(original), "metadata_base64": _encoded(metadata)}
    proof["capture_metadata_sha256"] = _hex(metadata)
    staged = _ingest(database, tmp_path, manifest)
    _approve(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))
    article = _reader(database, tmp_path).pdf_article("pdf-good")
    assert article["content_date"] == "2026-10-16"
    assert article["content_date_evidence"]["captured_at"] == completed
    assert article["content_date_evidence"]["prior_captured_at"] == "2026-10-15T22:59:00Z"
    assert article["content_date_evidence"]["final_url"] == final_url
    assert article.get("first_collected_at") is None


def test_collection_and_reviewed_update_reach_wiki_rag_and_the_same_display_date(tmp_path):
    from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
    from climate_registry.wiki import _registry_source_observation_pages, render_runtime_registry

    database = _database(tmp_path)
    _seed_pdf(database, tmp_path, "pdf-good", "occurrence")
    reader = _reader(database, tmp_path)
    page = "registry-source-observation-occurrence.md"
    original = public_wiki_pages(database, reader=reader, page=page)[page]
    static = tmp_path / "static"
    wiki = static / "wiki"
    wiki.mkdir(parents=True)
    runtime = tmp_path / "runtime" / "wiki"
    sources = static / "sources"
    sources.mkdir()

    def check_consumers(date, basis, label):
        fields = {"content_date": date, "content_date_basis": basis, "content_date_label": label}
        detail = reader.pdf_article("pdf-good")
        assert {key: detail[key] for key in fields} == fields
        assert detail.get("publication_date") is None and detail.get("first_collected_at") is None
        with reader.public_snapshot():
            projected = reader.pdf_article("pdf-good")
        with sqlite3.connect(database) as db:
            db.row_factory = sqlite3.Row
            displayed = DisplayReader(db).article("pdf-good", pdf=True)
        path = wiki / "public-registry.json"
        export_public_snapshot(database, path)
        archived = json.loads(path.read_text(encoding="utf-8"))
        exported = RegistryReader.from_public_export(static).pdf_articles(page_size=1)["items"][0]
        for result in (projected, displayed, exported):
            assert {key: result[key] for key in fields} == fields
            assert result["content_date_evidence"] == detail["content_date_evidence"]
        rendered = public_wiki_pages(database, reader=reader, page=page)[page]
        assert rendered == public_wiki_pages(database)[page] == archived["wiki_pages"][page]
        assert f"Current content date: {label}: {date}" in rendered
        generated = render_runtime_registry(runtime, web_database=None, pdf_database=database,
            manifest={"pdf_occurrence_ids": ["occurrence"]})
        assert generated[page] == rendered
        responder = AgenticWikiResponder(runtime, sources)
        chunk = next(chunk for chunk in responder.kb.chunks if chunk.path == f"wiki/{page}")
        evidence = SearchHit(chunk, 1, "fixture").to_source(1)
        assert evidence["date"] == date and evidence["date_kind"] == basis
        assert evidence["content_date_evidence"] == detail["content_date_evidence"]
        other_source = deepcopy(detail)
        other_source["occurrences"][0]["owner_agent_verification"]["capture_sha256"] = "0" * 64
        assert "Content date metadata:" not in _registry_source_observation_pages([other_source])[page]
        return exported

    staged = _ingest(database, tmp_path, _collection_manifest(database))
    assert public_wiki_pages(database, reader=reader, page=page)[page] == original
    _approve(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))
    check_consumers("2026-10-15", "collection_time", "Collected on")

    update = _ingest(database, tmp_path, _date_fields_manifest(database, source="pdf", fields=("updated_date",)))
    _approve(database, tmp_path, _date_review(database, tmp_path, update["candidate_sha256"]))
    exported = check_consumers("2025-11-15", "source_updated_date", "Source updated date")
    assert exported["updated_date"] == "2025-11-15" and exported.get("content_update") is None
    assert exported[REVIEWED_COLLECTION] == "2026-10-15T22:59:00Z"
    with pytest.raises(ValueError, match="does not match its independently approved date fields"):
        validate_exported_content_update({**exported, "content_date": "2026-10-15"})


def _seed_paired_sources(database, tmp_path, *, same_url=False, other_document=DOC, same_passage=False,
    occurrence_ids=("occurrence", "other"), final_urls=None):
    identity = "pdf-good"
    first, second = occurrence_ids
    primary = "https://example.org/pdf-good"
    other = primary if same_url else "https://example.org/other-source"
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at) VALUES(?,?,?,?)",
            (identity, primary, "PDF title", "2026-09-14"))
        for occurrence, url, page, document in [(first, primary, 8, DOC), (second, other, 9, other_document)]:
            if same_passage:
                page = 8
            summary = "Same original PDF paragraph" if same_passage else "Report text for " + occurrence
            raw = {"title": "Observation " + occurrence, "summary": summary,
                "report_date": "2026-09-14", "source_document_sha256": document, "page": page, "raw_url": url,
                "summary_basis": "verbatim_pdf_article_row"}
            db.execute("INSERT INTO pdf_intake_article_occurrences VALUES(?,?,?,?,?,'2026-09-14',NULL,?,?,?)",
                (occurrence, identity, document, page, url, _hex(occurrence.encode()), "f" * 64, json.dumps(raw)))

    editorial = _editorial_manifest(database, kind="pdf_article", identity=identity, occurrence=first)
    different_body = "Climate risk findings\nFlood exposure increased in the study region.\nAnother regional survey."
    alternate = _editorial_manifest(database, kind="pdf_article", identity=identity, occurrence=second, body=different_body)
    if final_urls:
        editorial["observations"][0]["capture"]["final_url"], alternate["observations"][0]["capture"]["final_url"] = final_urls
    alternate["observations"][0]["capture"]["captured_at"] = "2026-10-14T22:59:00Z"
    editorial["observations"].extend(alternate["observations"])
    _publish_pdf_date_packet(database, tmp_path, editorial)
    return identity, primary, other


def _publish_pdf_date_packet(database, tmp_path, packet):
    staged = _ingest(database, tmp_path, packet)
    assert staged["status"] == "staged"
    result = _approve(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))
    assert result["status"] == "approved"
    return result


def test_duplicate_pdf_literal_date_stays_visible_without_ranking_as_reviewed():
    from climate_registry.information_checks import approved_pdf_date_representative, deduplicate_pdf_occurrences

    url = "https://example.org/article"
    old = {"occurrence_id": "first", "source_document_sha256": DOC, "page": 30, "raw_url": url,
        "summary": "One PDF paragraph", "publication_date": "2026-09-14", "publication_date_evidence": "14 SEP 2026"}
    duplicate = {**old, "occurrence_id": "second"}
    assert approved_pdf_date_representative([old, duplicate]) is None
    assert deduplicate_pdf_occurrences([old, duplicate], preserve_first_identity=True) == [old]

    owner = {"verification_status": "verified", "review_id": "owner-content", "source_url": url,
        "final_url": url, "capture_sha256": "a" * 64}
    binding = {"occurrence_id": "second", "owner_review_id": owner["review_id"], "source_url": url,
        "final_url": url, "capture_sha256": owner["capture_sha256"]}
    reviewed = {**duplicate, "owner_agent_verification": owner, "publication_date": "2026-09-15",
        "publication_date_evidence": {"record_id": "date-review", "source_binding": binding},
        "publication_date_verification": {"review_id": "date-review", "checked_at": "2026-09-16T12:00:00Z"}}
    assert deduplicate_pdf_occurrences([old, reviewed], preserve_first_identity=True) == [reviewed]
    wrong_source = {**reviewed, "publication_date_evidence": {"record_id": "date-review",
        "source_binding": {**binding, "final_url": "https://example.org/other"}}}
    assert approved_pdf_date_representative([old, wrong_source]) is None


@pytest.mark.parametrize("update_first", [False, True])
def test_distinct_approved_occurrences_get_only_their_own_dates(tmp_path, update_first):
    from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
    from climate_registry.wiki import render_runtime_registry

    database = _database(tmp_path)
    identity, primary, other = _seed_paired_sources(database, tmp_path)

    def update_packet():
        manifest = _date_fields_manifest(database, source="pdf", fields=("updated_date",))
        entry = manifest["observations"][0]
        entry["target"] = next(target for target in manifest["plan"]["targets"] if target["occurrence_id"] == "other")
        context = "Official record for " + other
        capture = entry["capture"]
        body = capture["text"].replace(primary, other).encode()
        capture.update(requested_url=other, final_url=other, text=body.decode(), bytes_base64=_encoded(body), sha256=_hex(body))
        entry["source_identity"].update(article_url=other, excerpt=context)
        entry["field_evidence"]["updated_date"]["record_context"] = context
        return manifest

    if update_first:
        _publish_pdf_date_packet(database, tmp_path, update_packet())
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database))
    if not update_first:
        _publish_pdf_date_packet(database, tmp_path, update_packet())

    reader = _reader(database, tmp_path)
    article = reader.pdf_article(identity)
    assert article["content_date"] == "2026-10-15" and article["content_date_basis"] == "collection_time"
    assert article["content_date_evidence"]["source_url"] == primary
    assert article.get("updated_date") is None
    first, second = sorted(article["occurrences"], key=lambda item: item["occurrence_id"])
    assert first.get("updated_date") is None and second["updated_date"] == "2025-11-15"
    with reader.public_snapshot():
        assert reader.pdf_article(identity)["content_date_evidence"] == article["content_date_evidence"]

    first_page = "registry-source-observation-occurrence.md"
    second_page = "registry-source-observation-other.md"
    wiki = tmp_path / "runtime" / "wiki"
    sources = tmp_path / "runtime" / "sources"
    sources.mkdir(parents=True)
    pages = render_runtime_registry(wiki, web_database=None, pdf_database=database,
        manifest={"pdf_occurrence_ids": ["occurrence", "other"]})
    assert "Current content date: Collected on: 2026-10-15" in pages[first_page]
    assert "2025-11-15" not in pages[first_page] and other not in pages[first_page]
    assert "Current content date: Source updated date: 2025-11-15" in pages[second_page]
    assert "2026-10-15" not in pages[second_page] and primary not in pages[second_page]
    responder = AgenticWikiResponder(wiki, sources)
    expected = {f"wiki/{first_page}": ("2026-10-15", "collection_time", primary),
        f"wiki/{second_page}": ("2025-11-15", "source_updated_date", other)}

    def date_tuple(citation):
        return citation["date"], citation["date_kind"], citation["content_date_evidence"]["source_url"]

    for page, date_source in expected.items():
        chunk = next(chunk for chunk in responder.kb.chunks if chunk.path == page)
        assert date_tuple(SearchHit(chunk, 1, "fixture").to_source(1)) == date_source
    cited = responder.answer("Flood exposure increased in the study region", language="en", answer_mode="brief")
    citations = [entry for entry in cited["sources"] if entry["path"] in expected]
    assert citations and all(date_tuple(entry) == expected[entry["path"]] for entry in citations)


@pytest.mark.parametrize("same_url", [False, True])
def test_approving_a_second_occurrence_retains_the_first_capture_date(tmp_path, same_url):
    database = _database(tmp_path)
    identity, primary, other = _seed_paired_sources(database, tmp_path, same_url=same_url)
    reader = _reader(database, tmp_path)
    first_page = "registry-source-observation-occurrence.md"
    second_page = "registry-source-observation-other.md"
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence="occurrence"))
    before = reader.pdf_article(identity)["content_date_evidence"]
    assert before["source_url"] == primary
    first_capture = public_wiki_pages(database, reader=reader, page=first_page)[first_page]
    assert "Current content date: Collected on: 2026-10-15" in first_capture

    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence="other"))
    article = reader.pdf_article(identity)
    assert article["content_date"] == "2026-10-15" and article["content_date_evidence"] == before
    assert article["content_date_evidence"]["source_binding"]["occurrence_id"] == "occurrence"
    assert reader.pdf_articles(page_size=1)["items"][0]["content_date_evidence"] == before
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        assert DisplayReader(connection).article(identity, pdf=True)["content_date_evidence"] == before
    pages = public_wiki_pages(database, reader=reader)
    assert "Current content date: Collected on: 2026-10-15" in pages[first_page]
    assert "Current content date: Collected on: 2026-10-14" in pages[second_page]
    assert '"occurrence_id": "other"' in pages[second_page]
    assert f'"source_url": "{other}"' in pages[second_page]


@pytest.mark.parametrize("publication_first", [False, True])
def test_approved_official_alternate_publication_precedes_collection(tmp_path, publication_first):
    database = _database(tmp_path)
    _seed_pdf(database, tmp_path, "pdf-good", "occurrence")
    reader = _reader(database, tmp_path)

    def publish_day():
        packet = _date_manifest(database, source="pdf", date="2026-10-02", alternate=True)
        _publish_pdf_date_packet(database, tmp_path, packet)

    if publication_first:
        publish_day()
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database))
    if not publication_first:
        publish_day()

    article = reader.pdf_article("pdf-good")
    evidence = article["content_date_evidence"]
    assert article["publication_date"] == article["content_date"] == "2026-10-02"
    assert article["content_date_basis"] == "publication_date"
    assert evidence["source_url"] == "https://example.org/research-directory"
    assert evidence["source_identity"]["article_url"] == "https://example.org/pdf-good"
    assert evidence["source_binding"]["source_url"] == "https://example.org/pdf-good"
    assert article[REVIEWED_COLLECTION] == "2026-10-15T22:59:00Z"
    page = "registry-source-observation-occurrence.md"
    rendered = public_wiki_pages(database, reader=reader, page=page)[page]
    assert "Source publication date: 2026-10-02" in rendered
    assert "Current content date: Published: 2026-10-02" in rendered
    assert "https://example.org/research-directory" in rendered


@pytest.mark.parametrize("same_url", [False, True])
def test_secondary_publication_applies_only_to_the_same_checked_article(tmp_path, same_url):
    database = _database(tmp_path)
    identity, primary, other = _seed_paired_sources(database, tmp_path, same_url=same_url)
    packet = _date_manifest(database, source="pdf", date="2026-10-02", alternate=True)
    entry = packet["observations"][0]
    entry["target"] = next(target for target in packet["plan"]["targets"] if target["occurrence_id"] == "other")
    capture = entry["capture"]
    text = capture["text"].replace(primary, other)
    capture.update(text=text, bytes_base64=_encoded(text.encode()), sha256=_hex(text.encode()))
    entry["source_identity"].update(article_url=other, excerpt=entry["source_identity"]["excerpt"].replace(primary, other))
    evidence = entry["field_evidence"]["publication_date"]
    evidence["record_context"] = evidence["record_context"].replace(primary, other)
    _publish_pdf_date_packet(database, tmp_path, packet)
    for occurrence in ("occurrence", "other"):
        _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence=occurrence))

    reader = _reader(database, tmp_path)
    article = reader.pdf_article(identity)
    assert article["content_date"] == ("2026-10-02" if same_url else "2026-10-15")
    assert article["content_date_basis"] == ("publication_date" if same_url else "collection_time")
    if same_url:
        assert article["publication_date"] == "2026-10-02"
        assert article["content_date_evidence"]["source_binding"]["occurrence_id"] == "other"
    restricted = reader.pdf_article(identity, allowed_occurrence_ids={"other"})
    assert restricted["checked_source_url"] == other
    assert restricted["content_date_evidence"]["source_url"] == "https://example.org/research-directory"
    assert restricted["publication_date"] == restricted["content_date"] == "2026-10-02"
    pages = public_wiki_pages(database, reader=reader)
    assert "Current content date: Collected on: 2026-10-15" in pages["registry-source-observation-occurrence.md"]
    assert "Current content date: Published: 2026-10-02" in pages["registry-source-observation-other.md"]


def _render_report_article(article):
    app_path = Path(__file__).resolve().parents[1] / "showcase/app.js"
    render = subprocess.run(["node", "-e", r"""
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8").replace(/\r\n/g, "\n");
const names = ["registryArticleDateLabel", "registryOccurrenceDateSummary", "reviewedCheckedSourceUrl", "appendRegistryPdfOccurrences"];
const functions = names.map(name => {
  const start = source.indexOf("function " + name + "(");
  const end = source.indexOf("\n}\n", start);
  if (start < 0 || end < 0) throw new Error(name);
  return source.slice(start, end + 3);
});
function registryElement(_tag, _className, text = "") {
  return {text, children: [], append(...items) { this.children.push(...items); }};
}
const article = JSON.parse(fs.readFileSync(0, "utf8"));
const context = {article, container: registryElement("section"), registryElement,
  appendInformationCheck() {}, safeSourceUrl: url => url};
vm.runInNewContext(functions.join("\n") + "\nappendRegistryPdfOccurrences(container, article);", context);
const visible = node => [node.text, node.href, ...node.children.flatMap(visible)].filter(Boolean);
console.log(JSON.stringify(visible(context.container)));
""", str(app_path)], input=json.dumps(article), capture_output=True, encoding="utf-8", check=True)
    return " ".join(json.loads(render.stdout))


def test_pdf_report_date_and_source_are_projected_from_its_displayed_occurrence(tmp_path, monkeypatch):
    database = _database(tmp_path)
    body = b"%PDF-second"
    second_doc = _hex(body)
    with sqlite3.connect(database) as db:
        db.execute("""INSERT INTO pdf_intake_documents(document_sha256,source_path,filename,media_type,size_bytes,
            extracted_text_sha256,document_json,imported_at,date_of_run,original_pdf)
            SELECT ?, '/evidence/second.pdf', 'second.pdf', media_type, ?, extracted_text_sha256, document_json,
                '2026-09-15T00:00:00Z', '2026-09-15', ? FROM pdf_intake_documents WHERE document_sha256=?""",
            (second_doc, len(body), body, DOC))
    identity, primary, other = _seed_paired_sources(database, tmp_path, other_document=second_doc)
    reader = _reader(database, tmp_path)
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence="occurrence"))
    before = next(row for row in reader.pdf_report(second_doc)["articles"] if row["article_id"] == identity)
    assert before["checked_source_url"] == other and before["content_date_basis"] == "unknown"
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence="other"))
    assert reader.pdf_article(identity)["checked_source_url"] == primary
    export = tmp_path / "static" / "wiki" / "public-registry.json"
    export.parent.mkdir(parents=True)
    export_public_snapshot(database, export)
    exported = RegistryReader.from_public_export(export.parent.parent)

    def check_report(candidate):
        assert candidate.pdf_article(identity, allowed_occurrence_ids={"other"})["content_date"] == "2026-10-14"
        cards = candidate.pdf_articles(allowed_occurrence_ids={"other"})["items"]
        assert cards[0]["content_date"] == "2026-10-14" and cards[0]["checked_source_url"] == other
        for options in ({}, {"page": 1, "page_size": 5}):
            report = candidate.pdf_report(second_doc, **options)
            article = next(row for row in report["articles"] if row["article_id"] == identity)
            assert [row["occurrence_id"] for row in article["occurrences"]] == ["other"]
            assert article["checked_source_url"] == article["owner_agent_verification"]["source_url"] == other
            assert article["editorial_metadata_provenance"]["capture_sha256"] == article["owner_agent_verification"]["capture_sha256"]
            assert article["content_date"] == "2026-10-14"
            evidence = article["content_date_evidence"]
            assert evidence["source_url"] == other and evidence["source_binding"]["occurrence_id"] == "other"

    check_report(reader)
    with reader.public_snapshot():
        check_report(reader)
    check_report(exported)

    from fastapi.testclient import TestClient
    import api_server

    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    with TestClient(api_server.app) as client:
        response = client.get(f"/api/registry/pdf-intake/reports/{second_doc}?page=1&page_size=5")
    assert response.status_code == 200, response.text
    article = next(row for row in response.json()["articles"] if row["article_id"] == identity)
    occurrence, = article["occurrences"]
    assert occurrence[REVIEWED_COLLECTION] == "2026-10-14T22:59:00Z"
    assert occurrence[REVIEWED_COLLECTION + "_evidence"]["source_binding"]["occurrence_id"] == "other"
    rendered = _render_report_article(article)
    assert "Report date 2026-09-14" in rendered
    assert "Collected on 2026-10-14" in rendered
    assert "Collected on 2026-10-15" not in rendered


def test_adding_collection_preserves_effective_publication_correction(tmp_path):
    database = _database(tmp_path)
    identity, _, _ = _seed_paired_sources(database, tmp_path, same_url=True)
    _publish_pdf_date_packet(database, tmp_path, _date_manifest(database, source="pdf", alternate=True))

    correction = _date_manifest(database, source="pdf", date="2026-10-03", alternate=True)
    correction["observations"][0]["target"] = next(
        target for target in correction["plan"]["targets"] if target["occurrence_id"] == "other")
    result = _publish_pdf_date_packet(database, tmp_path, correction)
    reader = _reader(database, tmp_path)

    def assert_corrected(article):
        assert article["publication_date"] == article["content_date"] == "2026-10-03"
        assert article["content_date_basis"] == "publication_date"
        assert article["content_date_evidence"]["record_id"] == result["review_id"]

    assert_corrected(reader.pdf_article(identity))
    for occurrence in ("occurrence", "other"):
        _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence=occurrence))
        assert_corrected(reader.pdf_article(identity))
    assert_corrected(reader.pdf_articles()["items"][0])
    assert_corrected(reader.pdf_article(identity, allowed_occurrence_ids={"other"}))
    restricted = reader.pdf_article(identity, allowed_occurrence_ids={"occurrence"})
    assert restricted["content_date"] == "2026-10-02"
    assert restricted["content_date_evidence"]["source_binding"]["occurrence_id"] == "occurrence"


@pytest.mark.parametrize(
    ("approved", "representative", "day"),
    [(("occurrence",), "occurrence", "2026-10-15"), (("other",), "other", "2026-10-14"),
        (("occurrence", "other"), "occurrence", "2026-10-15")],
)
def test_approved_date_and_source_remain_together_after_pdf_deduplication(
    tmp_path, monkeypatch, approved, representative, day,
):
    from fastapi.testclient import TestClient
    import api_server
    from agentic_wiki.wiki_agent import AgenticWikiResponder

    database = _database(tmp_path)
    identity, _, _ = _seed_paired_sources(database, tmp_path, same_url=True, same_passage=True)
    reader = _reader(database, tmp_path)
    for occurrence in approved:
        _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence=occurrence))

    detail = reader.pdf_article(identity)
    assert detail["content_date"] == day
    assert detail["content_date_evidence"]["source_binding"]["occurrence_id"] == representative
    if representative != "occurrence":
        restricted = reader.pdf_article(identity, allowed_occurrence_ids={"occurrence"})
        assert restricted["content_date_basis"] == "unknown"

    def check_report(report):
        article = next(row for row in report["articles"] if row["article_id"] == identity)
        occurrence, = article["occurrences"]
        evidence = occurrence[REVIEWED_COLLECTION + "_evidence"]
        binding = evidence["source_binding"]
        assert occurrence["occurrence_id"] == binding["occurrence_id"] == representative
        assert occurrence[REVIEWED_COLLECTION][:10] == article["content_date"] == day
        assert article["content_date_evidence"] == evidence
        assert occurrence["owner_agent_verification"]["capture_sha256"] == binding["capture_sha256"]
        return article

    check_report(reader.pdf_report(DOC))
    check_report(reader.pdf_report(DOC, page=1))
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        check_report(DisplayReader(connection).report(DOC, pdf=True, page=1))
    export = tmp_path / "static" / "wiki" / "public-registry.json"
    export.parent.mkdir(parents=True)
    export_public_snapshot(database, export)
    check_report(RegistryReader.from_public_export(export.parent.parent).pdf_report(DOC, page=1))

    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    with TestClient(api_server.app) as client:
        response = client.get(f"/api/registry/pdf-intake/reports/{DOC}?page=1&page_size=5")
    assert response.status_code == 200, response.text
    article = check_report(response.json())
    assert f"Collected on {day}" in _render_report_article(article)

    filename = "registry-source-observation-occurrence.md"
    pages = public_wiki_pages(database, reader=reader)
    assert filename in pages and "registry-source-observation-other.md" not in pages
    assert pages[filename] == public_wiki_pages(database, reader=reader, page=filename)[filename]
    assert f"Current content date: Collected on: {day}" in pages[filename]
    wiki = tmp_path / "wiki"
    sources = tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    for name, body in pages.items():
        (wiki / name).write_text(body, encoding="utf-8")
    result = AgenticWikiResponder(wiki, sources).answer(
        "Flood exposure increased in the study region", language="en", answer_mode="brief")
    reference = next(row for row in result["sources"] if row.get("path") == f"wiki/{filename}")
    assert reference["date"] == day and reference["date_kind"] == "collection_time"
    assert reference["content_date_evidence"]["source_binding"]["occurrence_id"] == representative


@pytest.mark.parametrize("approved", [0, 1])
def test_pdf_duplicate_date_links_and_chat_click_open_the_approved_occurrence(tmp_path, monkeypatch, approved):
    from fastapi.testclient import TestClient
    import api_server
    from agentic_wiki.wiki_agent import AgenticWikiResponder

    database = _database(tmp_path)
    occurrence_ids = ("pdf-article-occurrence-a", "pdf-article-occurrence-b")
    final_urls = ("https://example.org/earlier-edition", "https://example.org/later-edition")
    identity, _, _ = _seed_paired_sources(database, tmp_path, same_url=True, same_passage=True,
        occurrence_ids=occurrence_ids, final_urls=final_urls)
    actual_id, checked_url = occurrence_ids[approved], final_urls[approved]
    day = ("2026-10-15", "2026-10-14")[approved]
    _publish_pdf_date_packet(database, tmp_path, _collection_manifest(database, occurrence=actual_id))
    reader = _reader(database, tmp_path)

    wiki = tmp_path / "wiki"
    sources = tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    for name, body in public_wiki_pages(database, reader=reader).items():
        (wiki / name).write_text(body, encoding="utf-8")
    answer = AgenticWikiResponder(wiki, sources).answer(
        "Flood exposure increased in the study region", language="en", answer_mode="brief")
    old_page = f"wiki/registry-source-observation-{occurrence_ids[0]}.md"
    citation = next(row for row in answer["sources"] if row["path"] == old_page)
    assert citation["date"] == day
    assert citation["content_date_evidence"]["source_binding"]["occurrence_id"] == actual_id
    assert citation["checked_source_url"] == checked_url

    endpoint = f"/api/registry/pdf-intake/articles/{identity}"
    scoped_endpoint = f"{endpoint}?occurrence_id={actual_id}"
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    with TestClient(api_server.app) as client:
        whole = client.get(endpoint)
        scoped = client.get(scoped_endpoint)
        cards = client.get("/api/registry/pdf-intake/articles?include_linked=true")
        assert client.get(f"{endpoint}?occurrence_id=missing").status_code == 404
    assert whole.status_code == scoped.status_code == cards.status_code == 200
    assert whole.json()["content_date"] == scoped.json()["content_date"] == day
    assert scoped.json()["checked_source_url"] == checked_url
    assert [row["occurrence_id"] for row in scoped.json()["occurrences"]] == [actual_id]
    fixture = dict(citation=citation, whole=whole.json(), scoped=scoped.json(), cards=cards.json(),
        endpoint=endpoint, scopedEndpoint=scoped_endpoint, actualId=actual_id, oldId=occurrence_ids[0],
        checkedUrl=checked_url, day=day, dateLabel="Collected on", checkWhole=True)
    _click_chat_pdf_observation(fixture)


def _click_chat_pdf_observation(fixture):
    app_path = Path(__file__).resolve().parents[1] / "showcase/app.js"
    rendered = subprocess.run(["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8").replace(/\r\n/g, "\n");
const fixture = JSON.parse(fs.readFileSync(0, "utf8"));
const names = ["safeSourceUrl", "escapeHtml", "registryArticleDateLabel", "reviewedCheckedSourceUrl",
  "reviewedSourceRoles", "sourceNavigationTarget", "sourceNavigationAttributes", "sourceNavigationHref", "sourceNavigationFromHash",
  "beginEvidenceNavigation", "openPdfObservationEvidence", "loadRegistryArticle", "attachSourceCardClickHandler",
  "registryOccurrenceDateSummary", "appendPdfAppearances"];
const functions = names.map(name => {
  const marker = "function " + name + "(";
  const index = source.indexOf(marker);
  const end = source.indexOf("\n}\n", index);
  assert(index >= 0 && end >= 0, name);
  const start = source.slice(index - 6, index) === "async " ? index - 6 : index;
  return source.slice(start, end + 3);
});
class Element {
  constructor() { this.children = []; this.dataset = {}; }
  append(...items) { this.children.push(...items); }
  setAttribute() {}
  get childElementCount() { return this.children.length; }
  closest() { return this; }
}
const calls = [];
const clicks = [];
const els = new Proxy({}, {get(object, key) { return object[key] ??= new Element(); }});
const window = {location: {hash: ""}, history: {pushState(_state, _title, hash) { window.location.hash = hash; }}};
const context = {fixture, Element, window, URL, URLSearchParams, els, calls, clicks, assert,
  state: {activeView: "registryView", registry: {evidenceNavigationSequence: 0, articleDetailRequestSequence: 0}},
  document: {addEventListener(_event, listener) { clicks.push(listener); }},
  registryFetch: async path => {
    calls.push(path);
    if (path === fixture.scopedEndpoint) return fixture.scoped;
    if (path === fixture.endpoint) return fixture.whole;
    if (path.startsWith("/api/registry/pdf-intake/articles?")) return fixture.cards;
    throw new Error(path);
  },
  resetRegistryArticleDetail() {
    els.registryArticleMeta.children = [];
    els.registryAppearances.children = [];
  },
  registryElement(tag, _className, textContent = "") {
    return Object.assign(new Element(), {tag, textContent});
  },
  showMobileDetail() {}, setRegistryMode() {}, appendRegistryTags() {},
  registrySummaryPresentation: () => ({}), registryMetric: (label, value) => [label, value],
  registryErrorMessage(error) { throw error; }, setImmediate,
};
vm.runInNewContext(functions.join("\n") + `
(async () => {
  const checkVisible = () => {
    assert.equal(els.registryOriginalLink.textContent, "Open checked source");
    assert.equal(els.registryOriginalLink.href, fixture.checkedUrl);
    if (fixture.dateLabel) {
      assert(els.registryArticleMeta.children.some(([label, date]) => label === fixture.dateLabel && date.startsWith(fixture.day)));
    } else {
      assert(!els.registryArticleMeta.children.some(([label]) => label === "Publication date" || label === "Collected on"));
    }
  };
  if (fixture.checkWhole) {
    await loadRegistryArticle(fixture.whole.article_id, "pdf");
    checkVisible();
  }
  if (fixture.appearances) {
    await loadRegistryArticle(fixture.whole.article_id, "pdf");
    assert(els.registryArticleMeta.children.some(([label, date]) => label === "Publication date" && date.startsWith("2026-10-02")));
    assert.equal(els.registryAppearances.children.length, fixture.appearances.length);
    for (const [url, day] of fixture.appearances) {
      const occurrence = els.registryAppearances.children.find(item => item.children.some(child =>
        child.textContent === "Open checked source" && child.href === url));
      assert(occurrence, url);
      const meta = occurrence.children.find(child => child.tag === "span").textContent;
      if (day) assert(meta.includes("Publication date " + day), meta);
      else assert(!meta.includes("Publication date"), meta);
    }
  }
  const legacy = {...fixture.citation, content_date_evidence: null};
  assert.equal(sourceNavigationTarget(legacy).id, fixture.oldId);
  assert.equal(sourceNavigationTarget(fixture.citation).id, fixture.actualId);
  const card = new Element();
  for (const [, name, value] of sourceNavigationAttributes(fixture.citation).matchAll(/data-([a-z-]+)="([^"]*)"/g)) {
    card.dataset[name.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = value;
  }
  attachSourceCardClickHandler();
  clicks[0]({target: card, button: 0, preventDefault() {}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sourceNavigationFromHash().id, fixture.actualId);
  assert(calls.includes(fixture.scopedEndpoint));
  checkVisible();
})()
`, context).catch(error => { console.error(error); process.exitCode = 1; });
""", str(app_path)], input=json.dumps(fixture), capture_output=True, encoding="utf-8")
    assert rendered.returncode == 0, rendered.stderr


@pytest.mark.parametrize("same_passage", [True, False])
def test_publication_only_remains_bound_after_opening_a_pdf_chat_occurrence(tmp_path, monkeypatch, same_passage):
    from fastapi.testclient import TestClient
    import api_server
    from agentic_wiki.wiki_agent import AgenticWikiResponder
    from climate_registry.publication import _merge_pdf_article_payloads, _pdf_dto

    database = _database(tmp_path)
    first, second = ("pdf-article-occurrence-a", "pdf-article-occurrence-b")
    final_urls = ("https://example.org/earlier-edition", "https://example.org/later-edition")
    other_document = DOC
    if not same_passage:
        body = b"%PDF-second"
        other_document = _hex(body)
        with sqlite3.connect(database) as connection:
            connection.execute("""INSERT INTO pdf_intake_documents(document_sha256,source_path,filename,media_type,
                size_bytes,extracted_text_sha256,document_json,imported_at,date_of_run,original_pdf)
                SELECT ?, '/evidence/second.pdf', 'second.pdf', media_type, ?, extracted_text_sha256, document_json,
                    '2026-09-15T00:00:00Z', '2026-09-15', ? FROM pdf_intake_documents WHERE document_sha256=?""",
                (other_document, len(body), body, DOC))
    identity, _, _ = _seed_paired_sources(database, tmp_path, same_url=True, same_passage=same_passage,
        occurrence_ids=(first, second), final_urls=final_urls, other_document=other_document)
    packet = _date_manifest(database, source="pdf", date="2026-10-02", alternate=True, occurrence=second)
    packet["observations"][0]["capture"].update(requested_url=final_urls[1], final_url=final_urls[1])
    approved = _publish_pdf_date_packet(database, tmp_path, packet)
    reader = _reader(database, tmp_path)
    whole = reader.pdf_article(identity)

    def check_whole(detail, *, raw=False):
        assert detail["content_date"] == detail["publication_date"] == "2026-10-02"
        assert detail["content_date_evidence"]["record_id"] == approved["review_id"]
        rows = {row["occurrence_id"]: row for row in detail["occurrences"]}
        assert set(rows) == {first, second}
        assert rows[first]["checked_source_url"] == final_urls[0]
        for field in ("publication_date", "publication_date_evidence", "publication_date_verification"):
            assert rows[first].get(field) is None
        assert rows[second]["checked_source_url"] == final_urls[1]
        assert rows[second]["publication_date"] == "2026-10-02"
        evidence = rows[second]["publication_date_evidence"]
        assert evidence["record_id"] == approved["review_id"]
        assert evidence["source_url"] == final_urls[1]
        if raw:
            assert evidence["final_url"] == final_urls[1]
            assert evidence["source_binding"]["occurrence_id"] == second

    def check_scoped(first_detail, second_detail):
        assert [row["occurrence_id"] for row in first_detail["occurrences"]] == [first]
        assert first_detail["checked_source_url"] == final_urls[0]
        assert first_detail.get("publication_date") is None
        assert first_detail["content_date_basis"] == "unknown" and not first_detail["content_date_evidence"]
        assert first_detail["occurrences"][0].get("publication_date") is None
        assert second_detail["checked_source_url"] == final_urls[1]
        assert second_detail["content_date"] == second_detail["publication_date"] == "2026-10-02"
        assert second_detail["content_date_evidence"]["record_id"] == approved["review_id"]
        assert second_detail["content_date_evidence"]["source_binding"]["occurrence_id"] == second

    check_whole(whole, raw=True)
    with reader.public_snapshot(direct=True):
        aggregate = _pdf_dto(_merge_pdf_article_payloads(reader._pdf_article(identity), None))
    assert next(row for row in aggregate["occurrences"] if row["occurrence_id"] == first)["publication_date"] == "2026-10-02"
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        check_whole(DisplayReader(connection).article(identity, pdf=True))
        connection.execute("UPDATE display_details SET dto=? WHERE kind='pdf_article' AND identity=?",
            (json.dumps(aggregate), identity))
        connection.execute("UPDATE display_state SET metadata=json_remove(metadata,'$.scoped_pdf_appearance_dates')")
        old_display = DisplayReader(connection)
        assert not old_display.scoped_pdf_appearance_dates
        check_whole(old_display.article(identity, pdf=True))
        connection.rollback()
    check_scoped(reader.pdf_article(identity, allowed_occurrence_ids={first}),
        reader.pdf_article(identity, allowed_occurrence_ids={second}))
    archive = tmp_path / "archive" / "wiki" / "public-registry.json"
    archive.parent.mkdir(parents=True)
    export_public_snapshot(database, archive)
    check_whole(next(item for item in json.loads(archive.read_text(encoding="utf-8"))["pdf_articles"]
        if item["article_id"] == identity))
    static = RegistryReader.from_public_export(archive.parent.parent)
    check_scoped(static.pdf_article(identity, allowed_occurrence_ids={first}),
        static.pdf_article(identity, allowed_occurrence_ids={second}))
    check_whole(static.pdf_article(identity))
    for candidate in (reader, static):
        assert candidate.pdf_articles(allowed_occurrence_ids={first})["items"][0]["content_date_basis"] == "unknown"
        assert candidate.pdf_articles(allowed_occurrence_ids={second})["items"][0]["content_date"] == "2026-10-02"

    def check_report(report, *, dated):
        detail = next(row for row in report["articles"] if row["article_id"] == identity)
        occurrence, = detail["occurrences"]
        expected_id = second if dated else first
        expected_url = final_urls[dated]
        assert occurrence["occurrence_id"] == expected_id
        assert occurrence["checked_source_url"] == detail["checked_source_url"] == expected_url
        assert detail.get("publication_date") == occurrence.get("publication_date") == ("2026-10-02" if dated else None)
        evidence = detail["content_date_evidence"]
        if dated:
            assert evidence["record_id"] == approved["review_id"]
            assert evidence["source_binding"]["occurrence_id"] == second
        else:
            assert not evidence
        return detail

    reports = [(DOC, same_passage)] if same_passage else [(DOC, False), (other_document, True)]
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        display = DisplayReader(connection)
        for kwargs in ({}, {"page": 1, "page_size": 5}):
            for doc, dated in reports:
                check_report(reader.pdf_report(doc, **kwargs), dated=dated)
                with reader.public_snapshot():
                    check_report(reader.pdf_report(doc, **kwargs), dated=dated)
                check_report(static.pdf_report(doc, **kwargs), dated=dated)
                check_report(display.report(doc, pdf=True, **kwargs), dated=dated)

    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    pages = public_wiki_pages(database, reader=reader)
    for filename, body in pages.items():
        (wiki / filename).write_text(body, encoding="utf-8")
    alias_page = "registry-source-observation-" + first + ".md"
    assert public_wiki_pages(database, reader=reader, page=alias_page)[alias_page] == pages[alias_page]
    answer = AgenticWikiResponder(wiki, sources).answer(
        "Flood exposure increased in the study region", language="en", answer_mode="brief")
    citation = next(row for row in answer["sources"] if row["path"].endswith(alias_page))
    if same_passage:
        assert citation["date"] == "2026-10-02"
        assert citation["checked_source_url"] == final_urls[1]
        assert citation["content_date_evidence"]["source_binding"]["occurrence_id"] == second
    else:
        assert not citation.get("content_date_evidence")

    endpoint = f"/api/registry/pdf-intake/articles/{identity}"
    scoped_endpoint = f"{endpoint}?occurrence_id={first}"
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    with TestClient(api_server.app) as client:
        whole_response = client.get(endpoint)
        assert whole_response.status_code == 200, whole_response.text
        check_whole(whole_response.json())
        response = client.get(scoped_endpoint)
        second_response = client.get(f"{endpoint}?occurrence_id={second}")
        cards = client.get("/api/registry/pdf-intake/articles?include_linked=true")
        for doc, dated in reports:
            report_endpoint = f"/api/registry/pdf-intake/reports/{doc}"
            for page in ("", "?page=1&page_size=5"):
                report = client.get(report_endpoint + page)
                assert report.status_code == 200, report.text
                rendered = _render_report_article(check_report(report.json(), dated=dated))
                assert ("Publication date 2026-10-02" in rendered) == dated
                assert "Open checked source " + final_urls[dated] in rendered
    assert response.status_code == second_response.status_code == cards.status_code == 200
    check_scoped(response.json(), second_response.json())
    _click_chat_pdf_observation(dict(citation={**citation, "content_date_evidence": None}, whole=whole_response.json(),
        scoped=response.json(), cards=cards.json(), endpoint=endpoint, scopedEndpoint=scoped_endpoint,
        actualId=first, oldId=first, checkedUrl=final_urls[0], dateLabel=None, checkWhole=False,
        appearances=[(final_urls[0], None), (final_urls[1], "2026-10-02")]))
    if same_passage:
        _click_chat_pdf_observation(dict(citation=citation, whole=whole, scoped=second_response.json(), cards=cards.json(),
            endpoint=endpoint, scopedEndpoint=f"{endpoint}?occurrence_id={second}", actualId=second, oldId=first,
            checkedUrl=final_urls[1], dateLabel="Publication date", day="2026-10-02", checkWhole=False))
