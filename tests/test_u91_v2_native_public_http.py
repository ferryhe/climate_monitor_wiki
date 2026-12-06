import base64
from hashlib import sha256
from fastapi.testclient import TestClient
import api_server
from test_owner_publication_dates import _date_fields_manifest, _date_review, _approve, _ingest, _reader
from test_owner_checks import _editorial_manifest, _review
from test_registry_publication import _pdf
from test_verified_publication import _database
import sqlite3

def test_portable_fixture_covers_native_read_and_nested_paths(tmp_path, monkeypatch):
    db = _database(tmp_path)
    with sqlite3.connect(db) as connection:
        _pdf(connection, identity="pdf-good", url="https://example.org/pdf-only", verified=False)
    body = _editorial_manifest(db, kind="pdf_article", identity="pdf-good", occurrence="occurrence")
    staged_body = _ingest(db, tmp_path, body)
    _approve(db, tmp_path, _review(db, tmp_path, staged_body["candidate_sha256"]))
    manifest = _date_fields_manifest(db, source="pdf", fields=("publication_date",))
    entry = manifest["observations"][0]
    entry["public_fields"]["publication_date"] = "2026-09-15"
    entry["field_evidence"]["publication_date"]["value"] = "2026-09-15"
    raw = entry["capture"]["text"].replace("2 October 2026", "Sep 2026").encode()
    entry["capture"].update(text=raw.decode(), bytes_base64=base64.b64encode(raw).decode(), sha256=sha256(raw).hexdigest())
    entry["field_evidence"]["publication_date"].update(excerpt="Sep 2026", date_precision="month", date_normalization="month_midpoint", source_date_precision="month")
    stage = _ingest(db,tmp_path,manifest)
    _approve(db,tmp_path,_date_review(db,tmp_path,stage["candidate_sha256"]))
    reader = _reader(db,tmp_path)
    row = reader.pdf_article("pdf-good")
    assert row["publication_date"] == "2026-09-15"
    occurrence = row["occurrences"][0]["occurrence_id"]
    doc = row["occurrences"][0]["source_document_sha256"]
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None,None,None))
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        for route, select in (
            ("/api/registry/pdf-intake/articles", lambda x: x["items"][0]["latest_occurrence"]),
            ("/api/registry/pdf-intake/articles/pdf-good?occurrence_id="+occurrence, lambda x: x["reviewed_pdf_source_dates"]["occurrences"][occurrence]),
            ("/api/registry/pdf-intake/reports/"+doc+"?page=1", lambda x: x["articles"][0]["reviewed_pdf_source_dates"]["occurrences"][occurrence]),
        ):
            response=client.get(route)
            assert response.status_code==200
            out=select(response.json())
            print(route,out["publication_date"],out["publication_date_evidence"]["source_date_precision"])
            assert out["publication_date"]=="2026-09"
