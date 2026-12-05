from base64 import b64encode
from copy import deepcopy
from hashlib import sha256

from agentic_wiki.wiki_agent import WikiKnowledgeBase
from climate_registry import acceptance
from test_owner_publication_dates import _seed, _date_manifest, _date_review, _approve, _ingest
from test_publication_acceptance import _capture, _observation, _entry


def test_native_flattened_rag_month_hit_remains_acceptable(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    manifest = _date_manifest(db, date="2026-09-15", date_kind="published")
    entry = manifest["observations"][0]
    raw = entry["capture"]["text"].replace("2026-09-15", "Sep 2026").encode()
    entry["capture"].update(text=raw.decode(), bytes_base64=b64encode(raw).decode(), sha256=sha256(raw).hexdigest())
    entry["field_evidence"]["publication_date"].update(excerpt="Sep 2026", date_normalization="month_midpoint", source_date_precision="month")
    stage = _ingest(db, tmp_path, manifest)
    _approve(db, tmp_path, _date_review(db, tmp_path, stage["candidate_sha256"]))
    target = acceptance.freeze_target(db)
    selected = _entry(target)
    query_text = selected["retrieval_facts"]["summary"]

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name, content in target["pages"].items():
        (wiki / name).write_text(content, encoding="utf-8")
    kb = WikiKnowledgeBase(wiki, tmp_path / "sources")
    hit = next(hit for hit in kb.search(query_text, top_k=32, corpus="wiki") if (
        hit.chunk.date_metadata.get("published_candidate_sha256") == selected["serving_candidate_sha256"]
        and query_text in hit.chunk.markdown))
    source = hit.to_source(1)
    print("Actual RAG hit date:", hit.chunk.date, hit.chunk.date_metadata.get("content_date"))
    print("Actual native flattened source date:", source["date"], source["content_date"], source["content_date_precision"])

    result_capture = _observation(target)
    for doc in result_capture["documents"].values():
        doc["markdown"] = next(entry.markdown for entry in kb.documents if entry.file == doc["page"])
    query = next(q for q in result_capture["queries"] if q["target"] == {"entity_kind": "article", "entity_id": "good"})
    query["query"] = query_text
    query["hits"] = [{
        **source, "document_id": "corpus/" + hit.chunk.path.rsplit("/", 1)[-1],
        "candidate_sha256": source["published_candidate_sha256"], "excerpt": hit.chunk.markdown,
    }]
    native = acceptance.check_surface(target, "rag", _capture(tmp_path, result_capture, name="rag-native-flattened"))
    print("Full G6 on captured native flattened:", native["status"], native["gaps"])

    internal_capture = deepcopy(result_capture)
    internal_query = next(q for q in internal_capture["queries"] if q["target"] == query["target"])
    internal_query["hits"][0].update(
        date=hit.chunk.date, date_metadata=hit.chunk.date_metadata,
    )
    internal = acceptance.check_surface(target, "rag", _capture(tmp_path, internal_capture, name="rag-internal-control"))
    print("Full G6 on same captured RAG chunk, internal:", internal["status"], internal["gaps"])
    assert internal["status"] == "fixture_match", internal["gaps"]
    assert native["status"] == "fixture_match", native["gaps"]

    for field in ("date", "content_date"):
        polluted = deepcopy(result_capture)
        altered = next(q for q in polluted["queries"] if q["target"] == query["target"])["hits"][0]
        altered[field] = "2026-09-15"
        rejected = acceptance.check_surface(target, "rag", _capture(tmp_path, polluted, name="leak-" + field))
        assert any(gap["code"] == "retrieval_date_metadata_differs" and field in gap["fields"]
                   for gap in rejected["gaps"]), rejected

    polluted = deepcopy(result_capture)
    altered = next(q for q in polluted["queries"] if q["target"] == query["target"])["hits"][0]
    altered["content_date_evidence"]["source_url"] = "https://example.org/wrong-source"
    rejected = acceptance.check_surface(target, "rag", _capture(tmp_path, polluted, name="wrong-source"))
    assert any(gap["code"] == "retrieval_date_metadata_differs" and "content_date_evidence" in gap["fields"]
               for gap in rejected["gaps"]), rejected
