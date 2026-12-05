from fastapi.testclient import TestClient
from climate_registry import acceptance
from test_publication_acceptance import _approved_update, _observation, _capture
from test_owner_publication_dates import _seed, _date_manifest, _date_review, _approve, _ingest, _reader
from pathlib import Path
from datetime import date
from copy import deepcopy
from hashlib import sha256
import base64
import api_server

def show_gaps(label,result):
    print(label, result["status"], result.get("gaps"))
    return {gap["code"] for gap in result.get("gaps",[])}

def test_real_indexed_day_document_matches_public_acceptance(tmp_path, monkeypatch):
    from agentic_wiki.wiki_agent import WikiKnowledgeBase
    db, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(db)
    raw = _observation(target)
    for doc in raw["documents"].values():
        doc["markdown"] = target["pages"][doc["page"]]
    for query in raw["queries"]:
        for hit in query["hits"]:
            hit["excerpt"] = raw["documents"][hit["document_id"]]["markdown"]
    assert "corpus_current_page_differs" in show_gaps("RAG raw approved fixture", acceptance.check_surface(target,"rag",_capture(tmp_path,raw,name="raw")))
    wiki = tmp_path/"wiki"
    wiki.mkdir()
    for page,text in target["pages"].items():
        (wiki/page).write_text(text,encoding="utf8")
    kb = WikiKnowledgeBase(wiki,tmp_path/"sources")
    current = {doc.file:doc.markdown for doc in kb.documents}
    transformed = deepcopy(raw)
    for doc in transformed["documents"].values():
        doc.update(markdown=current[doc["page"]])
    for query in transformed["queries"]:
        for hit in query["hits"]:
            hit["excerpt"] = transformed["documents"][hit["document_id"]]["markdown"]
    assert not ({"corpus_current_page_differs", "query_current_version_differs"} & show_gaps("RAG real indexed day", acceptance.check_surface(target, "rag", _capture(tmp_path,transformed, name="actual"))))

def test_real_http_month_matches_display_api_acceptance(tmp_path, monkeypatch):
    db = _seed(tmp_path,source="pdf")
    manifest = _date_manifest(db,source="pdf",date="2026-09-15",date_kind="published")
    entry = manifest["observations"][0]
    raw = entry["capture"]["text"].replace("2026-09-15","Sep 2026").encode()
    entry["capture"].update(text=raw.decode(),bytes_base64=base64.b64encode(raw).decode(),sha256=sha256(raw).hexdigest())
    entry["field_evidence"]["publication_date"].update(excerpt="Sep 2026",date_normalization="month_midpoint",source_date_precision="month")
    stage = _ingest(db,tmp_path,manifest)
    _approve(db,tmp_path,_date_review(db,tmp_path,stage["candidate_sha256"]))
    reader = _reader(db,tmp_path)
    monkeypatch.setattr(api_server, "_registry_reader", lambda:reader)
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda:(None,None,None))
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        payload = client.get("/api/registry/pdf-intake/articles/pdf-good").json()
    assert payload["publication_date"]=="2026-09"
    target = acceptance.freeze_target(db)
    observed = _observation(target)
    expected_record = next(x for x in observed["records"] if x["entity_id"]=="pdf-good")
    expected_record["payload"] = payload
    result = acceptance.check_surface(target,"display_api",_capture(tmp_path, observed))
    assert "current_content_differs" not in show_gaps("Display actual public month",result)
    expected_record["payload"] = reader.pdf_article("pdf-good")
    wrong = acceptance.check_surface(target, "display_api", _capture(tmp_path, observed, name="raw-month"))
    assert "current_content_differs" in show_gaps("Display raw midpoint", wrong)


def test_display_acceptance_checks_nested_month_values_and_retains_internal_target():
    from climate_registry.wiki import public_http_article_dates
    from copy import deepcopy
    proof = {"source_date_precision": "month", "date_normalization": "month_midpoint", "text": "Jul 2026"}
    dates = {"publication_date": "2026-07-15", "publication_date_evidence": proof}
    raw = {**dates, "content_date": "2026-07-15", "content_date_precision": "month", "content_date_basis": "publication_date",
        "reviewed_pdf_source_dates": {"occurrences": {"one": dates}}, "occurrences": [dates]}
    facts = acceptance.content_facts(raw)
    target = {"entities": [{"entity_kind": "pdf_article", "entity_id": "pdf-good", "public_entity": ["pdf_article", "pdf-good"], "facts": facts}]}
    def compare(payload):
        return acceptance._compare_records(target, [{"entity_kind": "pdf_article", "entity_id": "pdf-good", "payload": payload}], public=True)[0]
    public = public_http_article_dates(raw)
    assert not compare(public)
    leaked = deepcopy(public)
    leaked["reviewed_pdf_source_dates"]["occurrences"]["one"]["publication_date"] = "2026-07-15"
    assert any("reviewed_pdf_source_dates" in gap.get("fields", []) for gap in compare(leaked))
    assert facts["publication_date"] == "2026-07-15"
