import hashlib
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone

from fastapi.testclient import TestClient
import pytest
import api_server
from agentic_wiki.chat_evidence import EvidenceTurn
from climate_registry.publication import _approve
from test_owner_publication_dates import _seed, _reader
from test_chat_evidence import owner
import test_article_content_dates as bundles


def values_at(value, needle, path=""):
    if isinstance(value, dict):
        return [result for key, item in value.items() for result in values_at(item, needle, path + "." + key)]
    if isinstance(value, list):
        return [result for i, item in enumerate(value) for result in values_at(item, needle, f"{path}[{i}]")]
    return [path] if value == needle else []


def test_http_and_citation_for_approved_month_content_update(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    packet = bundles._bundle_snapshot()
    current = packet["tables"]["article_content_versions"][1]
    current["markdown_content"] = current["markdown_content"].replace("16 October 2026", "October 2026")
    bundle = packet["derived_display"]["content_update"]
    bundle["body_sha256"] = hashlib.sha256(current["markdown_content"].encode()).hexdigest()
    bundle["date_evidence"]["updated_date"].update(value="2026-10-15", text="October 2026",
        source_date_precision="month", date_normalization="month_midpoint")
    monkeypatch.setattr(bundles, "_bundle_snapshot", lambda: packet)
    candidate, _ = bundles._stage_complete_bundle(db)
    with sqlite3.connect(db) as connection:
        _approve(connection, candidate, {'basis': 'independent review fixture'})
        from climate_registry.display import refresh_display
        refresh_display(connection)
    reader = _reader(db, tmp_path)
    article = reader.article("good")
    assert article["content_date"] == "2026-10-15" and article["content_date_precision"] == "month"
    assert article["content_date_evidence"]["text"] == "October 2026"
    assert article["content_update"]["date_evidence"]["updated_date"]["value"] == "2026-10-15"
    monkeypatch.setattr(api_server, "_registry_reader", lambda: reader)
    monkeypatch.setattr(api_server, "_range_report_overlay", lambda: (None, None, None))
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        response = client.get("/api/registry/articles/good")
    assert response.status_code == 200, response.text
    public = response.json()
    paths = values_at(public, "2026-10-15")
    print("HTTP", response.status_code, "top level", public["content_date"], "normalized value paths", paths)
    chat = owner(tmp_path)
    chat.reader_factory = lambda: reader
    monkeypatch.setattr(api_server, "responder", chat.responder)
    query = "What flood loss reports were recently updated from 2026-10-01 to 2026-10-31?"
    with TestClient(api_server.app) as client:
        answer = client.post("/api/chat", json={"message": query})
    assert answer.status_code == 200, answer.text
    result = answer.json()
    assert any(source.get("article_id") == "good" for source in result["sources"]), result
    citation_paths = values_at(result, "2026-10-15")
    print("Chat HTTP", answer.status_code, "citation normalized value paths", citation_paths)
    from climate_registry import acceptance
    target = acceptance.freeze_target(db)
    gaps, _ = acceptance._compare_records(target, [
        {"entity_kind": row["public_entity"][0], "entity_id": row["public_entity"][1],
         "payload": public if row["public_entity"] == ["article", "good"] else row["facts"]}
        for row in target["entities"] if row["present"]], public=True)
    print("Display API date comparison gaps for article", [gap for gap in gaps if gap.get("entity") == ["article", "good"]])
    assert not [gap for gap in gaps if gap.get("entity") == ["article", "good"]]
    from copy import deepcopy
    leaked = deepcopy(public)
    leaked["content_update"]["date_evidence"]["updated_date"]["value"] = "2026-10-15"
    bad, _ = acceptance._compare_records(target, [
        {"entity_kind": row["public_entity"][0], "entity_id": row["public_entity"][1],
         "payload": leaked if row["public_entity"] == ["article", "good"] else row["facts"]}
        for row in target["entities"] if row["present"]], public=True)
    assert any(gap.get("entity") == ["article", "good"] and "content_update" in gap.get("fields", []) for gap in bad)
    assert reader.article("good")["content_update"]["date_evidence"]["updated_date"]["value"] == "2026-10-15"
    assert public["content_date"] == "2026-10"
    assert paths == [] and citation_paths == []


@pytest.mark.parametrize("modifier,expected", [("before", ["before-day"]), ("on", ["on-day"]), ("after", ["after-day"]), ("since", ["after-day", "on-day"])])
def test_normal_single_date_modifiers_keep_correct_day_and_uncertain_month(tmp_path, modifier, expected):
    def source(article_id, date, precision, literal):
        return {"article_id": article_id, "title": "Climate risk report", "summary": "Climate risk findings.",
            "source": "Fixture", "canonical_url": f"https://example.org/{article_id}",
            "publication_date": date, "content_date": date, "content_date_precision": precision,
            "content_date_basis": "publication_date", "publication_date_evidence": {
                "source_date_precision": precision, "text": literal}}
    rows = {item["article_id"]: item for item in (
        source("before-day", "2026-07-14", "day", "14 July 2026"),
        source("on-day", "2026-07-15", "day", "15 July 2026"),
        source("after-day", "2026-07-28", "day", "28 July 2026"),
        source("month", "2026-07-15", "month", "Jul 2026"))}
    class Reader:
        def public_snapshot(self, *, direct=False): return nullcontext()
        def knowledge_chronology(self): return {}
        def articles(self, **kw): return {"items": list(rows.values()), "pagination": {"pages": 1}}
        def pdf_articles_all(self): return []
        def article(self, key): return rows[key]

    chat = owner(tmp_path)
    chat.reader_factory = Reader
    chat.responder.client = object()
    turn = EvidenceTurn(chat, f"Climate reports published {modifier} 2026-07-15", None, [])
    turn.now = datetime(2026, 8, 5, 16, tzinfo=timezone.utc)
    results = turn.search_knowledge(turn.question)
    ids = [x["source"].get("article_id") for x in results]
    print(modifier, ids, turn.notes)
    assert ids == expected
    assert any("overlapping part of this window" in note for note in turn.notes)


def test_public_evidence_without_sibling_date_and_manual_month_override():
    from climate_registry.wiki import public_article_dates
    from copy import deepcopy
    evidence = {"source_date_precision": "month", "date_normalization": "month_midpoint", "value": "2026-10-15", "text": "October 2026"}
    original = {"updated_date_evidence": evidence, "content_update": {"date_evidence": {"updated_date": evidence}},
        "manual_date_overrides": {"updated_date": {"new_value": "2026-10-15", "evidence": evidence,
            "source_effective": {"updated_date": "2026-10-15", "updated_date_evidence": evidence}}}}
    snapshot = deepcopy(original)
    public = public_article_dates(original)
    assert values_at(public, "2026-10-15") == []
    assert original == snapshot
    day = {"updated_date_evidence": {"source_date_precision": "day", "value": "2026-10-15"}}
    assert public_article_dates(day) == day


def test_public_citation_acceptance_rejects_month_midpoint_in_evidence():
    from copy import deepcopy
    from climate_registry import acceptance
    from climate_registry.wiki import public_article_dates
    proof = {"source_date_precision": "month", "date_normalization": "month_midpoint", "value": "2026-10-15", "text": "October 2026"}
    facts = {"content_date": "2026-10-15", "content_date_basis": "updated_date", "content_date_precision": "month",
        "content_date_normalization": "month_midpoint", "updated_date_evidence": proof,
        "content_update": {"date_evidence": {"updated_date": proof}}}
    citation = public_article_dates({**facts, "date": "2026-10-15", "date_kind": "updated_date"})
    assert acceptance._retrieval_dates(facts, citation, public=True) == ([], [])
    leaked = deepcopy(citation)
    leaked["updated_date_evidence"]["value"] = "2026-10-15"
    leaked["content_update"]["date_evidence"]["updated_date"]["value"] = "2026-10-15"
    missing, mismatch = acceptance._retrieval_dates(facts, leaked, public=True)
    assert not missing and {"updated_date_evidence", "content_update"} <= set(mismatch)


def test_month_evidence_date_precision_alias_is_also_projected():
    from climate_registry.wiki import public_article_dates
    proof = {"date_precision": "month", "date_normalization": "month_midpoint", "value": "2026-10-15", "text": "October 2026"}
    actual = public_article_dates({"content_update": {"date_evidence": {"updated_date": proof}}})
    assert actual["content_update"]["date_evidence"]["updated_date"]["value"] == "2026-10"
    assert proof["value"] == "2026-10-15"
