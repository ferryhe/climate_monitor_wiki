"""G6 contract fixtures. These tests are not production surface acceptance."""
import hashlib
import json
import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest

from climate_registry import acceptance
from climate_registry.cli import main as registry_main
from climate_registry.acquisition_review import digest
from climate_registry.publication import _approve, export_public_snapshot, public_revision, snapshot_entity, stage_snapshot
from test_article_content_dates import _manual, ordered_source_check_fixture_clock
from test_enrichment_contract import _published_a, _stage_update, _native_contract_review
from test_owner_checks import _ingest
from test_owner_publication_dates import _seed


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _entry(target, identity="good", kind="article"):
    return next(row for row in target["entities"] if row["entity_id"] == identity and row["entity_kind"] == kind)


def _approved_update(tmp_path, monkeypatch):
    database, old = _published_a(tmp_path)
    _ingest(database, tmp_path, _manual(database))
    sha, _ = _stage_update(database)
    _native_contract_review(database, tmp_path, monkeypatch)
    return database, old, sha


def _observation(target):
    pdf_ids, calendar_ids = acceptance._pdf_identities(target)
    records = list({tuple(row["public_entity"]): {"entity_kind": row["public_entity"][0], "entity_id": row["public_entity"][1],
        "payload": deepcopy(row["facts"])} for row in target["entities"] if row["present"]}.values())
    mappings = [{"entity_kind": row["entity_kind"], "entity_id": row["entity_id"],
        "candidate_sha256": row["published_candidate_sha256"], "facts_sha256": digest(row["facts"])}
        for row in target["entities"] if row["present"]]
    documents, queries = {}, []
    for row in target["entities"]:
        if not row["present"]:
            continue
        pages = [page for page in row["pages"] if page in target["pages"]]
        if not pages:
            continue
        page = pages[0]
        content = acceptance._retrieval_page(page, target["pages"][page])
        docid = "corpus/" + page
        documents[docid] = {"page": page, "markdown": content}
        retrieval = row["retrieval_facts"]
        excerpt = retrieval.get("summary") or retrieval.get("name") or retrieval.get("title")
        if not excerpt or excerpt not in content:
            excerpt = next(line for line in content.splitlines() if line and not line.startswith("#"))
        if retrieval.get("content_update"):
            excerpt = content
        answer = " ".join(value["text"] for value in row["query_requirements"]) or excerpt
        if retrieval.get("event_id"):
            from climate_registry.meeting_sections import meeting_wiki_sections
            excerpt = next((body for _heading, body, binding in meeting_wiki_sections(content)
                if binding.get("published_candidate_sha256") == row["serving_candidate_sha256"]
                and (binding.get("entity_kind"), binding.get("entity_id")) == tuple(row["serving_entity"])), excerpt)
            answer = (retrieval.get("name") or "") + ". " + (retrieval.get("summary") or "") + "\n" + "\n".join(
                ("Deadline" if field == "deadline_date" else field.replace("_", " ").capitalize()) + ": " + str(retrieval[field]) for field in (
                    "start_date", "end_date", "deadline_date", "date_precision", "deadline_type") if retrieval.get(field))
        citation_number = {}
        if row["entity_kind"] == "pdf_article":
            answer += " [1]"
            citation_number["index"] = 1
        hit = {"entity_kind": row["serving_entity"][0], "entity_id": row["serving_entity"][1],
            "document_id": docid, "candidate_sha256": row["serving_candidate_sha256"], "excerpt": excerpt,
            "date": retrieval.get("content_date") or "", "date_kind": retrieval.get("content_date_basis"),
            "date_metadata": {key: deepcopy(retrieval.get(key)) for key in acceptance.RETRIEVAL_DATE_FIELDS}}
        queries.append({"query": "current content and what changed for " + row["entity_id"],
            "target": {key: row[key] for key in ("entity_kind", "entity_id")}, "hits": [hit], "answer": answer,
            "citations": [{**citation_number, "document_id": docid, "candidate_sha256": hit["candidate_sha256"], "excerpt": excerpt,
                **{key: deepcopy(hit[key]) for key in ("entity_kind", "entity_id", "date", "date_kind", "date_metadata")}}]})
    return {"activation": {"state": "active", "generation_id": "observed-generation",
            "registry_revision": target["registry_revision"], "mappings": mappings},
        "records": records, "pages": target["pages"], "documents": documents, "queries": queries,
        "record_totals": {kind: sum(row["entity_kind"] == kind for row in records) for kind in ("article", "pdf_article", "meeting", "pdf_meeting")},
        "corpus_document_count": len(documents),
        "article_order": target["article_order"],
        "manifest": {"registry_revision": target["registry_revision"], "pages": {key: _hash(value) for key, value in target["pages"].items()},
            "pdf_occurrence_ids": sorted(pdf_ids), "pdf_calendar_occurrence_ids": sorted(calendar_ids)}}


def _capture(tmp_path, observed, *, kind="fixture", name="capture"):
    path = tmp_path / (name + ".json")
    path.write_text(json.dumps(observed), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "observed_at": datetime.now(timezone.utc).isoformat(), "endpoint": "https://user:secret@example.org/api/registry/articles/good?token=SECRET",
        "command": "read surface; authorization=SECRET", "evidence_kind": kind}


def test_frozen_registry_and_each_surface_have_separate_results(tmp_path, monkeypatch):
    database, old, sha = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    item = _entry(target)
    assert item["published_candidate_sha256"] == sha and item["receipt_references"]
    assert item["facts"]["publication_date"] == "2026-10-02"
    assert item["facts"]["content_date"] == "2026-10-16"
    assert item["facts"]["content_date_basis"] == "updated_date"
    assert item["facts"]["summary"] == "Flood losses rose to 20 billion."
    assert item["facts"]["content_update"]["change_note"]
    assert item["comparison_baseline"]["candidate_sha256"] == old
    assert item["approval_baseline"]["candidate_sha256"] != old
    assert item["published_changes"]["status"] == "compared"
    assert item["evidence_references"]
    evidence = _capture(tmp_path, _observation(target))
    for surface in acceptance.SURFACES:
        result = acceptance.check_surface(target, surface, evidence)
        assert result["status"] == "fixture_match", (surface, result)
    report = acceptance.accept_publication(database, selection=[{"entity_kind": "article", "entity_id": "good", "candidate_sha256": sha}],
        captures={name: evidence for name in acceptance.SURFACES})
    assert report["registry_publication"]["status"] == "pass"
    assert report["local_display"]["status"] == "pass"
    assert report["status"] == "blocking"  # A fixture cannot certify a production observation.
    encoded = json.dumps(report)
    assert "SECRET" not in encoded and "secret" not in encoded and "Flood losses" not in encoded
    assert report["surfaces"]["display_api"]["observed"]["endpoint"] == "https://example.org/api/registry/articles/good"


def test_context_article_uses_the_frozen_current_summary_and_candidate(tmp_path, monkeypatch):
    from climate_registry.wiki import wiki_content_date_metadata

    database, old, current = _approved_update(tmp_path, monkeypatch)
    inventory = acceptance.freeze_target(database)
    record = _entry(inventory)["retrieval_facts"]
    frozen = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "unchecked",
        "disposition": "held", "baseline_candidate_sha256": None}])
    page = "article-good.md"
    document_id = "wiki/" + page
    markdown = acceptance._retrieval_page(page, inventory["pages"][page])
    summary = record["summary"]
    citation = {**wiki_content_date_metadata(record), "path": document_id, "document_id": document_id, "heading": "wiki", "index": 2,
        "excerpt": summary, "candidate_sha256": current}
    documents = {document_id: {"page": page, "markdown": markdown}}

    _, context = acceptance._chat_publication_sources({"citations": [citation]}, documents, frozen, {}, "")
    assert context["2"].summary == summary and context["2"].identity[1] == current
    assert context["2"].date is None
    assert context["2"].change_note == record["content_update"]["change_note"]

    forged_note = {**citation, "change_note": "The approved change was reversed."}
    _, context = acceptance._chat_publication_sources({"citations": [forged_note]}, documents, frozen, {}, "")
    assert "2" not in context

    older_proof = deepcopy(frozen)
    older_proof["article_context"][0].pop("change_note_sha256")
    older_citation = {key: value for key, value in citation.items() if key != "change_note"}
    _, context = acceptance._chat_publication_sources(
        {"citations": [older_citation]}, documents, older_proof, {}, "")
    assert context["2"].summary == summary and not context["2"].change_note

    stale = {**citation, "candidate_sha256": old, "published_candidate_sha256": old}
    _, context = acceptance._chat_publication_sources({"citations": [stale]}, documents, frozen, {}, "")
    assert "2" not in context
    for wrong_date in ({"content_date": "2026-10-20"}, {"publication_date": record["publication_date"],
            "publication_date_evidence": record["publication_date_evidence"]}):
        _, context = acceptance._chat_publication_sources(
            {"citations": [{**citation, **wrong_date}]}, documents, frozen, {}, "")
        assert "2" not in context

    false = "Flood losses rose to 30 billion."
    documents[document_id]["markdown"] = markdown.replace(summary, false)
    _, context = acceptance._chat_publication_sources(
        {"citations": [{**citation, "excerpt": false}]}, documents, frozen, {}, "")
    assert "2" not in context


@pytest.mark.parametrize(("question", "expected"), [
    ("On what date did the publisher revise When Reserves Fail?", True),
    ("What was the date When Reserves Fail was last revised?", True),
    ("《When Reserves Fail》最近一次更新是几月几日？", True),
    ("《When Reserves Fail》的发布日期是什么？", True),
    ("What did When Reserves Fail find, and when was it revised?", True),
    ("What did When Reserves Fail find when it examined local reserves?", False),
    ("When it examined reserves, what did When Reserves Fail find?", False),
    ("What time series methodology is discussed in When Reserves Fail?", False),
    ("When Reserves Fail", False),
])
def test_article_date_question_follows_the_main_interrogative(question, expected):
    from agentic_wiki.article_citations import requests_article_dates

    assert requests_article_dates(question, "When Reserves Fail") is expected


def test_single_article_date_question_requires_approved_date_and_change_note(tmp_path, monkeypatch):
    from agentic_wiki.article_citations import approved_publication_answer, publication_source
    from climate_registry.wiki import wiki_content_date_metadata

    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    record = _entry(target)["retrieval_facts"]
    observed = _observation(target)
    query, = observed["queries"]
    query["query"] = "When was the report last updated?"
    citation, = query["citations"]
    citation.update(index=1, heading="wiki", date_metadata=wiki_content_date_metadata(record))
    answer = approved_publication_answer({"1": publication_source(citation, summary=record["summary"])},
        1200, change_note_numbers={"1"}, date_question_numbers={"1"})
    assert "Last updated on 2026-10-16. [1]" in answer
    assert "Unverified in this source: publication date, revision date. [1]" in answer
    assert "Change note: " + record["content_update"]["change_note"] + " [1]" in answer
    assert "Published in 2026-10-16. [1]" not in answer
    query["answer"] = answer
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="approved"))
    assert result["status"] == "fixture_match", result
    query["query"] = "What was the date the report was last revised?"
    query["answer"] = f"Last updated on 2026-10-15. [1]\n\n{record['summary']} [1]"
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="unverified-update"))
    assert any(gap["code"] == "chat_publication_date_subject_unverified" for gap in result["gaps"]), result

    for name, changed_answer in {
        "missing_date": answer.replace("Last updated on 2026-10-16. [1]\n\n", ""),
        "wrong_date": answer.replace("2026-10-16", "2026-10-15"),
        "wrong_role": answer.replace("Last updated", "Last revised"),
        "missing_note": "\n\n".join(block for block in answer.split("\n\n") if not block.startswith("Change note:")),
    }.items():
        query["answer"] = changed_answer
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=name))
        assert result["status"] != "fixture_match", (name, result)


@pytest.mark.parametrize("surface", acceptance.SURFACES)
@pytest.mark.parametrize("change", ["date_old_summary", "summary_old_note", "body", "version", "date_basis", "manual_label"])
def test_mixed_current_fields_fail_on_each_surface(tmp_path, monkeypatch, surface, change):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observation = _observation(target)
    if surface in {"display_api", "wiki_export"}:
        record = observation["records"][0]["payload"]
        if change == "date_old_summary": record["summary"] = "Flood losses reached 10 billion."
        elif change == "summary_old_note": record["content_update"]["change_note"] = "Old initial version."
        elif change == "body": record["available_content"]["markdown"] = "Old retained body"
        elif change == "version": record["content_version_id"] = "body-a"
        elif change == "date_basis": record["content_date_basis"] = "operation_time"
        else: record["content_date_authority"] = "human_override"
    else:
        document = next(iter(observation["documents"].values()))
        document["markdown"] = document["markdown"].replace("20 billion", "10 billion")
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observation))
    assert result["status"] == "fail", result


@pytest.mark.parametrize("surface", acceptance.SURFACES)
@pytest.mark.parametrize("change", ["prepared", "missing_mapping", "old_revision", "generic_answer", "history_only"])
def test_generation_strings_generic_answers_and_history_are_not_current_proof(tmp_path, surface, change):
    database = _seed(tmp_path)
    target = acceptance.freeze_target(database)
    observation = _observation(target)
    if change == "prepared": observation["activation"]["state"] = "prepared"
    elif change == "missing_mapping": observation["activation"]["mappings"] = []
    elif change == "old_revision": observation["activation"]["registry_revision"] = "old-registry-revision"
    elif change == "generic_answer":
        observation["queries"] = [{"query": "climate", "answer": "Climate change matters.", "hits": [], "citations": []}]
    else:
        for query in observation["queries"]:
            for hit in query["hits"]: hit["role"] = "history"
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observation))
    if change in {"generic_answer", "history_only"} and surface in {"display_api", "wiki_export"}:
        assert result["status"] == "fixture_match"
    elif change in {"generic_answer", "history_only", "old_revision", "prepared"}:
        assert result["status"] == "fail", result
    else:
        assert result["status"] == "unverified", result


def test_registry_publication_failure_survives_a_display_refresh_rollback(tmp_path, monkeypatch):
    database = _seed(tmp_path)
    with sqlite3.connect(database) as db:
        pending = snapshot_entity(db, "article", "good")
        pending.setdefault("derived_display", {})["categories"] = ["Transition Risk"]
        pending_sha = stage_snapshot(db, pending)
    # A refresh failure in the approval transaction cannot be treated as a published candidate.
    def fail_refresh(*args, **kwargs):
        raise RuntimeError("display unavailable")
    monkeypatch.setattr("climate_registry.display.refresh_display", fail_refresh)
    with pytest.raises(RuntimeError):
        with sqlite3.connect(database) as db:
            _approve(db, pending_sha, {"basis": "isolated fixture"}, status="accepted_legacy")
            fail_refresh(db)
    report = acceptance.accept_publication(database, selection=[{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": pending_sha, "disposition": "approved"}])
    assert report["registry_publication"]["status"] == "fail"
    assert report["surfaces"]["display_api"]["status"] == "unverified"


def test_exact_approved_subset_checks_held_new_and_held_existing(tmp_path):
    database = _seed(tmp_path)
    initial = acceptance.freeze_target(database)
    approved = _entry(initial)["published_candidate_sha256"]
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO articles(article_id,canonical_url,source_id,first_seen,last_seen) VALUES('brand-new','https://example.org/new','s','2026-10-24','2026-10-24')")
        db.execute("INSERT INTO article_versions VALUES('v-new','brand-new','New title','New title','New summary','new-fingerprint','report-title-summary','2026-10-24','2026-10-24')")
        db.execute("UPDATE articles SET current_version_id='v-new' WHERE article_id='brand-new'")
        for identity in ("good", "brand-new"):
            snapshot = snapshot_entity(db, "article", identity)
            snapshot["derived_display"] = {"summary": "Pending " + identity}
            stage_snapshot(db, snapshot)
    selection = [{"entity_kind": "article", "entity_id": "good", "disposition": "held", "baseline_candidate_sha256": approved},
        {"entity_kind": "article", "entity_id": "brand-new", "disposition": "held", "baseline_candidate_sha256": None}]
    target = acceptance.freeze_target(database, selection)
    assert target["publication"]["status"] == "pass"
    assert _entry(target)["facts"]["summary"] == "Summary good"
    assert not _entry(target, "brand-new")["present"]
    observed = _observation(target)
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fixture_match"
    assert acceptance.check_surface(target, "wiki_export", _capture(tmp_path, observed))["status"] == "fixture_match"
    observed["records"].append({"entity_kind": "article", "entity_id": "brand-new", "payload": {"summary": "Pending brand-new"}})
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"


@pytest.mark.parametrize("source", ["native", "pdf", "linked"])
def test_pdf_provenance_relations_and_manual_dates_use_shared_target(tmp_path, source):
    database = _seed(tmp_path, source)
    result = _ingest(database, tmp_path, _manual(database, source="pdf" if source == "pdf" else "native"))
    target = acceptance.freeze_target(database)
    item = _entry(target, "pdf-good", "pdf_article") if source == "pdf" else _entry(target)
    assert item["facts"]["publication_date"] == "2026-10-02"
    assert item["source_fact_acceptance"] == "inherited_not_repeated"
    assert item["approval_baseline"]["candidate_sha256"] != result["candidate_sha256"]
    assert item["published_changes"]["summary_unchanged"]
    if source == "native":
        return
    observation = _observation(target)
    assert acceptance.check_surface(target, "wiki_export", _capture(tmp_path, observation))["status"] == "fixture_match"
    if source == "pdf":
        record = next(row["payload"] for row in observation["records"] if row["entity_kind"] == "pdf_article")
        record["occurrences"][0]["page"] = 999
        assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observation))["status"] == "fail"
    observation["manifest"]["pdf_occurrence_ids"] = []
    assert acceptance.check_surface(target, "wiki_export", _capture(tmp_path, observation))["status"] == "fail"


def test_unreachable_and_changed_revision_preserve_observed_unknown(tmp_path, monkeypatch):
    database = _seed(tmp_path)
    target = acceptance.freeze_target(database)
    result = acceptance.check_surface(target, "rag", {"path": str(tmp_path/"unreachable.json"),
        "last_observed_generation_id": "last-observed-only"})
    assert result["status"] == "unverified" and result["last_observed_generation_id"] == "last-observed-only"
    assert "generation_id" not in result
    real_freeze = acceptance.freeze_target
    def freeze_and_change(*args, **kwargs):
        frozen = real_freeze(*args, **kwargs)
        _ingest(database, tmp_path, _manual(database))
        return frozen
    monkeypatch.setattr(acceptance, "freeze_target", freeze_and_change)
    report = acceptance.accept_publication(database)
    assert report["frozen_target"]["registry_revision"] == target["registry_revision"]
    assert not report["frozen_target_is_latest"] and report["status"] == "blocking"
    assert report["gaps"][0]["code"] == "registry_revision_changed_after_freeze"


def test_public_export_is_read_and_hash_checked_but_cannot_prove_activation(tmp_path):
    database = _seed(tmp_path)
    path = tmp_path/"public-registry.json"
    export_public_snapshot(database, path)
    target = acceptance.freeze_target(database)
    before = path.read_bytes()
    result = acceptance.check_local_export(target, path)
    assert result["content_status"] == "match", result
    assert result["status"] == "unverified" and path.read_bytes() == before
    value = json.loads(before)
    value["articles"][0]["summary"] = "stale"
    path.write_text(json.dumps(value))
    assert acceptance.check_local_export(target, path)["status"] == "unverified"


def test_readonly_entrypoint_denies_business_mutations_and_only_writes_designated_report(tmp_path, monkeypatch):
    database = _seed(tmp_path)
    selection = tmp_path/"selection.json"
    target = acceptance.freeze_target(database)
    selection.write_text(json.dumps([{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": _entry(target)["published_candidate_sha256"]}]))
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    original_connect = sqlite3.connect
    writes = []
    write_actions = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_ATTACH}
    def readonly_connect(*args, **kwargs):
        assert "mode=ro" in args[0]
        connection = original_connect(*args, **kwargs)
        def authorize(action, *details):
            if action in write_actions:
                writes.append((action, details))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        connection.set_authorizer(authorize)
        return connection
    monkeypatch.setattr(sqlite3, "connect", readonly_connect)
    report = tmp_path/"acceptance.json"
    assert registry_main(["accept-publication", "--database", str(database), "--selection", str(selection), "--report", str(report)]) == 1
    assert not writes
    assert json.loads(report.read_text())["business_writes"] is False
    for path, content in before.items():
        assert path.read_bytes() == content, path
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == set(before) | {report}
    assert registry_main(["accept-publication", "--database", str(database), "--report", str(report)]) == 2


def test_rag_collector_reads_the_actual_existing_corpus_and_search(tmp_path, monkeypatch):
    from agentic_wiki.wiki_agent import WikiKnowledgeBase
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    # Existing KB construction is a fixture setup. The collector receives the loaded instance.
    wiki = tmp_path/"wiki"; wiki.mkdir()
    sources = tmp_path/"sources"; sources.mkdir()
    monkeypatch.setenv("CLIMATE_REGISTRY_DB", str(database))
    kb = WikiKnowledgeBase(wiki_dir=wiki, source_dir=sources)
    observed = acceptance.observe_rag(kb, [{"entity_kind": "article", "entity_id": "good", "query": query}
        for query in ("Flood losses 20 billion", "What changed flood loss estimate 10 billion 20 billion")])
    assert observed["queries"][0]["hits"]
    hit = observed["queries"][0]["hits"][0]
    assert "20 billion" in observed["documents"][hit["document_id"]]["markdown"]
    result = acceptance.check_surface(target, "rag", _capture(tmp_path, observed))
    assert result["status"] == "unverified"  # Loaded does not assert activated.
    assert "active_generation_not_observed" in {gap["code"] for gap in result["gaps"]}


@pytest.mark.parametrize("change", ["sha", "time", "location", "records_shape"])
def test_bad_capture_never_becomes_a_content_pass(tmp_path, change):
    target = acceptance.freeze_target(_seed(tmp_path))
    observation = _observation(target)
    capture = _capture(tmp_path, observation)
    if change == "sha": capture["sha256"] = "0" * 64
    elif change == "time": capture["observed_at"] = "2026-01-01T00:00:00"
    elif change == "location": capture["endpoint"] = ""
    else:
        capture = _capture(tmp_path, {"records": ["invalid"]})
    assert acceptance.check_surface(target, "display_api", capture)["status"] == "unverified"


def test_pdf_dates_keep_event_identity_interval_and_provenance(tmp_path):
    from test_verified_publication import _database, _pdf_pair, _check, _approve_all
    database = _database(tmp_path)
    candidate = _pdf_pair(database)
    _check(database, tmp_path, kind="meetings", ids={"target-occ"}, candidate=candidate)
    _approve_all(database)
    target = acceptance.freeze_target(database)
    item = _entry(target, "target", "pdf_meeting")
    assert item["present"] and item["facts"]["event_id"] == "target"
    assert item["facts"]["occurrence_id"] == "target-occ"
    assert item["facts"]["start_date"] == "2027-06-10" and item["facts"]["end_date"] == "2027-06-12"
    assert item["facts"]["page"] == 9 and item["facts"]["source_document_sha256"]
    observed = _observation(target)
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fixture_match"
    assert acceptance.check_surface(target, "wiki_export", _capture(tmp_path, observed))["status"] == "fixture_match"
    missing_manifest = deepcopy(observed)
    missing_manifest["manifest"]["pdf_calendar_occurrence_ids"] = []
    assert acceptance.check_surface(target, "wiki_export", _capture(tmp_path, missing_manifest))["status"] == "fail"
    next(row for row in observed["records"] if row["entity_id"] == "target")["payload"]["deadline_date"] = "2099-01-01"
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"


def test_manual_date_only_keeps_body_summary_note_and_separate_baselines(tmp_path, monkeypatch):
    database, old, sha = _approved_update(tmp_path, monkeypatch)
    before = acceptance.freeze_target(database)
    _ingest(database, tmp_path, _manual(database, fields={"publication_date": "2026-10-03"}))
    target = acceptance.freeze_target(database)
    item = _entry(target)
    assert item["facts"]["summary"] == _entry(before)["facts"]["summary"]
    assert item["facts"]["content_update"] == _entry(before)["facts"]["content_update"]
    assert item["published_changes"]["summary_unchanged"] and item["published_changes"]["content_package_unchanged"]
    assert item["source_fact_acceptance"] == "inherited_not_repeated"
    assert item["approval_baseline"]["candidate_sha256"] == sha
    assert item["comparison_baseline"]["candidate_sha256"] == old
    assert item["facts"]["publication_date"] == "2026-10-03"
    assert item["facts"]["content_date"] == "2026-10-16"


@pytest.mark.parametrize("surface", ["display_api", "wiki_export"])
def test_observed_sort_order_must_follow_g1_current_content_date(tmp_path, surface):
    target = acceptance.freeze_target(_seed(tmp_path))
    extra = deepcopy(_entry(target))
    extra["entity_id"] = "other"
    extra["public_entity"] = ["article", "other"]
    extra["facts"]["article_id"] = "other"
    extra["facts"]["publication_date"] = "2026-10-10"
    target["entities"].append(extra)
    target["article_order"] = [["article", "good"], ["article", "other"]]
    target["public_article_order"] = deepcopy(target["article_order"])
    target["display_article_order"] = target["article_order"]
    target["public_display_article_order"] = target["public_article_order"]
    observed = _observation(target)
    observed["article_order"] = list(reversed(target["article_order"]))
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == "fail" and "article_sort_order_differs" in {gap["code"] for gap in result["gaps"]}


def test_display_order_excludes_two_pdf_activities_and_requires_every_article(tmp_path):
    from climate_registry.list_projection import RegistryListProjection
    from climate_registry.owner_checks import plan_owner_check
    from test_owner_activity_dates import _human_activity
    from test_verified_publication import _approve_all, _reader
    from verified_fixtures import seed_verified_articles

    database = _seed(tmp_path, source="linked")
    with sqlite3.connect(database) as db:
        template = list(db.execute("SELECT * FROM pdf_intake_article_occurrences WHERE occurrence_id='occurrence'").fetchone())
        for identity in ("own-pdf", "activity-a", "activity-b"):
            url = "https://example.org/" + identity
            db.execute("INSERT INTO pdf_intake_articles(article_id,canonical_url,title,imported_at) VALUES(?,?,?,?)",
                (identity, url, identity, "2026-08-01T00:00:00Z"))
            row = template.copy()
            row[0], row[1], row[4] = identity, identity, url
            db.execute("INSERT INTO pdf_intake_article_occurrences VALUES(?,?,?,?,?,?,?,?,?,?)", row)
        seed_verified_articles(db, occurrence_ids={"own-pdf", "activity-a", "activity-b"})
    _approve_all(database)
    for identity, day in (("activity-a", "2026-11-04"), ("activity-b", "2026-11-06")):
        manifest = _human_activity(database, "pdf", start=day)
        planned = plan_owner_check(database, "pdf_article", identity,
            activity_dates_only=True, human_date_override=True)
        manifest["plan"] = planned["plan"]
        manifest["observations"][0]["target"] = planned["plan"]["targets"][0]
        assert _ingest(database, tmp_path, manifest)["status"] == "approved"

    target = acceptance.freeze_target(database)
    reader = _reader(database, tmp_path)
    with reader.public_snapshot(direct=True):
        projection = RegistryListProjection(reader)
        try:
            pages = [projection.articles(page=page, page_size=1, include_pdf=True) for page in (1, 2)]
            records = [{"entity_kind": "pdf_article" if item["source_kind"] == "pdf" else "article",
                "entity_id": item["article_id"], "payload": item} for page in pages for item in page["items"]]
        finally:
            projection.close()
        assert all(reader.pdf_article(identity)["is_activity"] for identity in ("activity-a", "activity-b"))
        assert {item["article_id"] for item in reader.meetings_all(base_date="2026-09-01")
            if item["name"] == "Climate risk conference"} == {"activity-a", "activity-b"}
    assert all(page["pagination"]["total"] == 2 for page in pages)
    order = [[row["entity_kind"], row["entity_id"]] for row in records]
    assert target["public_display_article_order"] == order
    assert {tuple(key) for key in order} == {("article", "good"), ("pdf_article", "own-pdf")}
    observed = {"article_order": order, "records": records, "record_totals": {"article": 1, "pdf_article": 1}}
    assert not acceptance._article_sort_gaps(target, observed, "display_api")
    observed.update(article_order=order[:1], records=records[:1])
    assert acceptance._article_sort_gaps(target, observed, "display_api") == [{"code": "article_sort_inventory_incomplete"}]


@pytest.mark.parametrize(("summary", "subject", "topic", "proved"), [
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces.",
        "dataset", "", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 "
        "— unconfirmed whether the authors consulted regional authorities.", "earlier report", "on coastal exposure", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether all provinces were covered.",
        "dataset", "", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "during the first year.", "dataset", "", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 — unconfirmed whether the authors "
        "consulted regional authorities before publication.", "earlier report", "on coastal exposure", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years.", "dataset", "", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 — unconfirmed whether the authors "
        "consulted regional authorities before the report was published.", "earlier report", "on coastal exposure", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years and reached small insurers.", "dataset", "", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 — unconfirmed whether the authors "
        "consulted regional authorities before the report was published and sought comments from insurers.",
        "earlier report", "on coastal exposure", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years and the regulators contacted insurers after publication.", "dataset", "", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years and whether the authorities consulted insurers.", "dataset", "", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years and was released on July 15, 2026.", "dataset", "", False),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "in the first two years and the release date was accurate.", "dataset", "", False),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether all provinces "
        "were covered during the first three years and the regulators contacted insurers after publication).",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether all provinces "
        "were covered during the first three years and the release date was accurate).",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether the authors "
        "consulted insurers before publication and sought comments from regulators), although the release date is provisional.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether the authors "
        "consulted insurers before publication and sought comments from regulators), although consultation is provisional.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether the authors "
        "consulted insurers before publication), although the accompanying dataset's release date is provisional.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026 (unconfirmed whether the authors "
        "consulted insurers before publication), although the release date for the earlier report on coastal exposure was not yet confirmed.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026. The accompanying dataset's release date is provisional.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although its publication date remains tentative.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has yet to confirm the release date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not yet verified the exact date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher could not confirm "
        "the release date for the earlier report on coastal exposure.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has yet to confirm "
        "the release date for the accompanying dataset.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the consultation date is still tentative.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the date of the consultation is still tentative.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has yet to confirm the consultation date.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the publisher officially confirmed the issue date.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not confirmed "
        "the release date as of this writing.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher had not verified "
        "the release date for the earlier report on coastal exposure at the time of publication.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although confirmation of the release date is still pending.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although its publication date verification remains outstanding.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not confirmed "
        "the consultation date as of this writing.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although confirmation of the consultation date is still pending.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher had not verified the release date "
        "for the earlier report on urban exposure by July 16, 2026.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not confirmed the release "
        "date announcement as of this writing.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not been able to confirm the release date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher was unable to confirm the release date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher hasn’t yet been able to independently "
        "verify the release date as of this writing.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher was still not able to verify "
        "the release date.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although its release date couldn’t yet be independently verified.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher was unable to confirm the consultation date.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not been able to confirm "
        "the release date for the accompanying dataset.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the publisher was not only able to confirm the release date "
        "but also independently corroborated it.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the publisher was not merely able to confirm the release date "
        "but also independently corroborated it.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date had not been "
        "independently verified at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date was not independently verified.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date has yet to be formally verified.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date could not have been "
        "independently confirmed.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date hasn’t yet been "
        "independently verified.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, and its release date had not been merely "
        "verified but also independently corroborated.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and its release date had now been formally established.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the consultation date had not been "
        "independently verified at press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date for the accompanying dataset "
        "had not been independently verified at press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date was still awaiting "
        "independent verification at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the exact release date remained unknown "
        "at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date awaits further formal validation.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date remained publicly undetermined.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the consultation date still awaits "
        "independent verification.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date for the accompanying dataset "
        "was still awaiting independent verification.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the release date had now been independently verified.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date was still awaiting public announcement.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date was still to be determined at press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the exact release date had not been independently "
        "corroborated at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has yet to determine the release date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the publisher has not corroborated the release date "
        "as of this writing.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date remained subject to further corroboration.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date could not be independently validated.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the consultation date was still to be determined.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although the release date for the accompanying dataset "
        "had not been independently corroborated.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the publication date had been independently corroborated.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no release date had been confirmed as of press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no confirmation of the release date at press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no exact date could be independently corroborated.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no independent verification had been received "
        "for the release date at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, without independent corroboration of the release date.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no consultation date had been confirmed as of press time.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no confirmation of the date of the consultation "
        "had been received.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no independent confirmation of the release date "
        "for the accompanying dataset at press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no release date had been confirmed "
        "for the accompanying dataset as of press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and there was no lack of confirmation of the release date.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no confirmation of the release date had been required.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was still no confirmed release date at press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was still no confirmed release date available "
        "at press time.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no firm release date was available as of press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no independently corroborated exact "
        "publication date at the time of writing.", "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no specific confirmed issue date at press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no release date was firm at press time.",
        "earlier report", "on coastal exposure", False),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no confirmed consultation date at press time.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no confirmed release date "
        "for the accompanying dataset at press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no firm release date was available "
        "for the accompanying dataset as of press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although there was no confirmed release date available "
        "for the accompanying dataset at press time.", "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, although no confirmed release date was required at press time.",
        "earlier report", "on coastal exposure", True),
    ("An earlier report on coastal exposure was released on July 15, 2026, and the publisher provided a confirmed release date at press time.",
        "earlier report", "on coastal exposure", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it was released "
        "before the report was published.", "dataset", "", False),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it covered all provinces "
        "before the report was published or whether the release date was correct.", "dataset", "", False),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether all provinces were covered "
        "during July 2026.", "dataset", "", True),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether its publication date was "
        "verified during the first year.", "dataset", "", False),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether it was released on that day.",
        "dataset", "", False),
    ("The accompanying dataset was released on July 15, 2026 — unconfirmed whether this was correct.",
        "dataset", "", False),
    ("The accompanying dataset may have been released on July 15, 2026.",
        "dataset", "", False),
])
def test_approved_artifact_date_distinguishes_source_date_and_separate_question(summary, subject, topic, proved):
    from agentic_wiki.article_citations import PublicationSource, _approved_other_date

    sources = {"1": PublicationSource("Assessment", ("pdf", "approved-revision"), "2026-07", summary)}
    assert _approved_other_date(subject, "2026-07-15", sources, ("1",), topic) is proved


@pytest.mark.parametrize("copies,precision",
    [(1, None), (1, "day"), (1, "month"), (2, "day"), (4, "day"), (0, "month")],
    ids=["undated", "short", "month", "within-budget", "over-budget", "short-month-modes"])
def test_native_pdf_summary_requires_full_http_rendering_and_the_exact_citation(tmp_path, monkeypatch, copies, precision):
    import api_server
    from fastapi.testclient import TestClient
    from agentic_wiki.wiki_agent import AgenticWikiResponder, SearchHit
    from test_owner_checks import _editorial_manifest, _review
    from test_owner_publication_dates import _approve as approve_owner, _date_manifest, _date_review
    from test_registry_publication import _pdf
    from test_verified_publication import _database

    title = "Official assessment of interregional disaster financing " * 3 + "and preparedness"
    occurrence = "pdf-article-occurrence-actual"
    page = f"registry-source-observation-{occurrence}"
    summary = ("The assessment identifies distinct risk financing needs across provinces and proposes insurance, "
        "contingent credit and contingency reserves to meet them. It also recommends support for local authorities "
        "and reports persistent gaps in access to recovery funding after severe flooding and storms, "
        "especially among small businesses in areas with limited relief infrastructure.")
    summary = " ".join([summary] * copies) if copies else (
        "Flood exposure increased in the study region. Local authorities proposed insurance "
        "and contingency reserves to cover gaps in disaster recovery funding.")
    if copies == 1:
        summary += (" The accompanying dataset and an earlier report on coastal exposure both became "
            "publicly available on July 16, 2026. An insurance workshop was held on July 20, 2026.")
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        _pdf(db, identity="pdf-good", occurrence_id=occurrence, verified=False)
    manifest = _editorial_manifest(database, kind="pdf_article", identity="pdf-good", occurrence=occurrence,
        fields={"title": title, "summary": summary},
        body=f"Climate risk findings\n{title}\n{summary}\nFlood exposure increased in the study region.")
    staged = _ingest(database, tmp_path, manifest)
    approve_owner(database, tmp_path, _review(database, tmp_path, staged["candidate_sha256"]))
    if precision:
        checked_date = _date_manifest(database, source="pdf", occurrence=occurrence, date="2026-07-15")
        if precision == "month":
            import base64

            entry = checked_date["observations"][0]
            raw = entry["capture"]["text"].replace("2026-07-15", "Jul 2026").encode()
            entry["capture"].update(text=raw.decode(), bytes_base64=base64.b64encode(raw).decode(),
                sha256=hashlib.sha256(raw).hexdigest())
            entry["field_evidence"]["publication_date"].update(
                excerpt="Jul 2026", source_date_precision="month", date_normalization="month_midpoint")
        staged = _ingest(database, tmp_path, checked_date)
        approve_owner(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))
    current_candidate = staged["candidate_sha256"]
    monkeypatch.setenv("CLIMATE_REGISTRY_DB", str(database))
    monkeypatch.setenv("CLIMATE_CHAT_ACCESS_DB", str(tmp_path / "access.sqlite"))
    monkeypatch.delenv("CLIMATE_CHAT_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    responder = AgenticWikiResponder(tmp_path / "wiki", tmp_path / "sources")
    monkeypatch.setattr(api_server, "chat_access_store", None)
    monkeypatch.setattr(api_server, "responder", responder)
    response = TestClient(api_server.app).post("/api/chat", json={"message": title, "answer_mode": "detailed"})
    assert response.status_code == 200
    body = response.json()
    cite = body["sources"][0]
    assert cite["path"] == f"wiki/{page}.md"
    selection = [{"entity_kind": "pdf_article", "entity_id": "pdf-good", "disposition": "approved",
        "candidate_sha256": current_candidate}]
    target = acceptance.freeze_target(database, selection)
    if not precision:
        assert not cite.get("publication_date") and not cite.get("publication_date_evidence")
        observed = _observation(target)
        observed["queries"][0]["answer"] = f"**{summary}** [1]"
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="undated-markdown"))
        assert result["status"] == "fixture_match", result
        return
    assert cite["published_candidate_sha256"] == current_candidate
    chunk = next(chunk for chunk in responder.kb.chunks if chunk.id == cite["evidence_id"])
    answer = body["text"]
    chunks = {chunk.id: chunk for chunk in responder.kb.chunks}
    hits = [SearchHit(chunks[source["evidence_id"]], 1, "HTTP result") for source in body["sources"]]
    baseline = responder._offline_answer(title + "?", hits, "en", "detailed")
    direct = answer.split("Direct answer:\n", 1)[1].split("\n\n", 1)[0]
    previous_budget = len(baseline)
    if precision == "month":
        from agentic_wiki.wiki_agent import _shorten

        baseline_direct = baseline.split("Direct answer:\n", 1)[1].split("\n\n", 1)[0]
        previous_budget += len(_shorten(hits[0].chunk.text, 520)) - len(baseline_direct)
        for index, hit in enumerate(hits[:8], start=1):
            corpus = "raw source" if hit.chunk.corpus == "source" else "wiki"
            label = f"- [{index}] ({corpus}) {hit.chunk.path} | {hit.chunk.heading}: "
            preview = next(line[len(label):] for line in baseline.splitlines() if line.startswith(label))
            previous_budget += len(hit.preview(420)) - len(preview)
    assert len(answer) <= previous_budget
    hit, document = {"excerpt": chunk.markdown}, {"page": f"{page}.md"}
    observed = acceptance.observe_rag(responder.kb, [{"entity_kind": "pdf_article", "entity_id": "pdf-good", "query": title}])
    observed["activation"] = _observation(target)["activation"]
    captured_query = observed["queries"][0]
    current_hit = next(hit for hit in captured_query["hits"] if hit["document_id"] == chunk.path)
    citation = {**cite, **{key: current_hit[key] for key in ("document_id", "candidate_sha256", "excerpt")}}
    captured_query.update(answer=answer, hits=[current_hit], citations=[citation])
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="current-http-answer"))
    if copies == 4:
        assert summary not in direct
        assert direct.endswith("[1] (Approved summary shortened. See the cited source for the full summary.)")
        assert acceptance._native_pdf_summary_answer(answer, hit, document) is None
        assert result["status"] != "fixture_match", result
        return

    assert direct == f"{summary} [1]"
    assert acceptance._native_pdf_summary_answer(answer, hit, document) == (summary, {"1"})
    assert result["status"] == "fixture_match", result
    if not copies:
        for mode in ("brief", "detailed", "executive"):
            question = f"What are the main findings of {title}?"
            reply = TestClient(api_server.app).post("/api/chat", json={"message": question, "answerMode": mode})
            assert reply.status_code == 200
            body = reply.json()
            assert body["answer_mode"] == mode and body["agent_mode"] == "offline"
            assert f"{summary} [1]" in body["text"]
            assert body["sources"][0]["evidence_id"] == chunk.id
            assert body["sources"][0]["content_date_precision"] == "month"
            captured_query.update(query=question, answer=body["text"])
            result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=f"native-{mode}"))
            assert result["status"] == "fixture_match", (mode, result["gaps"], body["text"])

    if copies == 1:
        from test_chat_evidence import scripted_provider

        context = f"As of today.\n\n1. **{page}** [1]\n{chunk.text}"
        assert acceptance._native_pdf_summary_answer(context, hit, document) == (summary, {"1"})
        assert acceptance._native_pdf_summary_answer(context.replace("** [1]", "** [2]"), hit, document) is None
        assert acceptance._native_pdf_summary_answer(context.replace("identifies", "does not identify"),
            hit, document) is None
        assert acceptance._native_pdf_summary_answer("Direct answer:\n [1]\n\n [1]", hit, document) is None
        assert acceptance._native_pdf_summary_answer(f"Published in 2026-07. [1]\n\n```\n> {summary} [1]\n```",
            hit, document) is None
        assert acceptance._native_pdf_summary_answer(answer.replace(summary, summary[:240] + "..."),
            hit, document) is None
        incomplete = {key: value for key, value in citation.items() if key not in {
            "content_date_evidence", "publication_date_evidence", "content_date_basis", "content_date"}}
        cited_elsewhere = {**citation, "index": 2}
        captured_query["citations"] = [incomplete, cited_elsewhere]
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="other-number"))
        assert result["status"] != "fixture_match", result
        assert any(gap["code"] == "citation_date_metadata_missing" for gap in result["gaps"])
        captured_query["answer"] = answer.replace(direct, direct + " [2]", 1)
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="both-numbers-cited"))
        assert result["status"] == "fixture_match", result
        captured_query["answer"] = answer
        for field, value in (("candidate_sha256", "f" * 64), ("document_id", "wiki/other.md")):
            captured_query["citations"] = [{**citation, field: value}, cited_elsewhere]
            result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=f"wrong-{field}"))
            assert result["status"] != "fixture_match", result

        def provider(index, request):
            if index == 0:
                return [("search_knowledge", {"query": title, "target": "wiki"})]
            if index == 1:
                return [("get_source_details", {"evidence_id": chunk.id})]
            return f"**Findings**\n\n{summary} [[cite:{chunk.id}]]"

        scripted_provider(responder.chat_evidence, monkeypatch, "openai", provider)
        response = TestClient(api_server.app).post("/api/chat", json={"message": title, "answer_mode": "detailed"})
        assert response.status_code == 200
        markdown = response.json()
        assert markdown["agent_mode"] == "openai"
        if precision == "month":
            assert markdown["text"] == f"### Approved source evidence\n\nPublished in 2026-07. [1]\n\n> {summary} [1]"
        else:
            assert markdown["text"] == f"**Findings**\n\n{summary} [1]"
        rendered_source = markdown["sources"][0]
        assert rendered_source["index"] == 1 and rendered_source["evidence_id"] == chunk.id
        complete = {**rendered_source, **{key: current_hit[key] for key in ("document_id", "candidate_sha256", "excerpt")}}
        missing_date = {key: value for key, value in complete.items() if key not in {
            "content_date_evidence", "publication_date_evidence", "content_date_basis", "content_date"}}
        second = {**complete, "index": 2}
        first_sentence, _, last_sentence = summary.partition(". ")
        wrong_review = deepcopy(complete)
        wrong_review["content_date_evidence"]["record_id"] = "f" * 64
        cases = [
            ("provider-cited", markdown["text"], [complete, second], "fixture_match"),
            ("provider-missing-date", markdown["text"], [missing_date, second], "unverified"),
            ("provider-other-paragraph", markdown["text"] + "\n\nUnrelated finding [2].", [missing_date, second], "unverified"),
            ("provider-other-claim", markdown["text"] + " Unrelated finding [2].", [missing_date, second], "unverified"),
            ("provider-other-sentence", f"{summary} Unrelated finding [2].", [missing_date, second], "fail"),
            ("provider-other-cell", f"| {summary} | [2] |", [missing_date, second], "fail"),
            ("provider-cell-cited", f"| {summary} [2] | Published in {cite['content_date']}. [2] |",
                [missing_date, second], "fixture_match"),
            ("provider-extra-unbound-cell", f"| {summary} [2] | Other observation |", [missing_date, second],
                "unverified" if precision == "month" else "fixture_match"),
            ("provider-publication-review-differs", markdown["text"], [wrong_review, second], "fail"),
            ("provider-group", f"- **{summary}** [1, 2]", [missing_date, second], "fixture_match"),
            ("provider-adjacent", f"{summary} [1][2]", [missing_date, second], "fixture_match"),
            ("provider-separate-valid", f"{first_sentence}. [1] {last_sentence} [2]", [complete, second],
                "unverified" if precision == "month" else "fixture_match"),
            ("provider-separate-date-missing", f"{first_sentence}. [1] {last_sentence} [2]", [missing_date, second], "fail"),
            ("provider-denial", markdown["text"] + "\n\nThis is false.", [complete, second], "fail"),
            ("provider-wrong-candidate", markdown["text"], [{**complete, "candidate_sha256": "f" * 64}, second], "fail"),
            ("provider-wrong-source", markdown["text"], [{**complete, "document_id": "wiki/other.md"}, second], "fail"),
            ("provider-uncited", summary, [complete, second], "fail"),
            ("provider-numeric-link", f"{summary} [2](https://example.org/other)", [complete, second], "fail"),
            ("provider-numeric-code", f"{summary} `[2]`", [complete, second], "fail"),
            ("provider-empty", "", [complete, second], "fail"),
        ]
        if precision == "month":
            cases.extend([
                ("provider-confirmed-heading", f"**Confirmed dataset release date**\n\n{summary} [1]",
                    [complete], "unverified"),
                ("provider-neutral-heading", f"Approved source\n\n> {summary} [1]", [complete], "fixture_match"),
                ("provider-question-heading", f"### Confirmed dataset release date?\n\n{summary} [1]",
                    [complete], "fixture_match"),
            ])
        for case, content, references, expected in cases:
            captured_query.update(answer=content, citations=references)
            result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=case))
            assert result["status"] == expected, (case, result)

        if precision == "month":
            request = {"message": title, "answer_mode": "detailed", "context_path": chunk.path}
            with monkeypatch.context() as offline:
                offline.setenv("CLIMATE_CHAT_PROVIDER", "offline")
                response = TestClient(api_server.app).post("/api/chat", json=request)
            assert response.status_code == 200
            offline_body = response.json()
            assert offline_body["agent_mode"] == "offline"
            assert f"Published in 2026-07. [1]\n\n> {summary} [1]" in offline_body["text"]
            assert offline_body["sources"][0]["evidence_id"] == chunk.id

            def unavailable(index, request):
                raise RuntimeError("provider unavailable")

            for model in ("openai", "anthropic"):
                with monkeypatch.context() as failure:
                    requests = scripted_provider(responder.chat_evidence, failure, model, unavailable)
                    response = TestClient(api_server.app).post("/api/chat", json=request)
                assert requests and response.status_code == 200
                failed_body = response.json()
                assert failed_body["agent_mode"] == "offline"
                assert failed_body["sources"][0]["evidence_id"] == chunk.id
                assert "Published in 2026-07. [1]" in failed_body["text"]
                assert "No synthesized final answer was returned; this response is incomplete." in failed_body["text"]
                assert f"> {summary} [1]" in failed_body["text"]

        expected_day_status = "fail" if precision == "month" else "fixture_match"
        # A month-level source supplies no exact day, including dates the answer negates or guesses.
        unsupported_day_status = "unverified" if precision == "month" else "fixture_match"
        date_cases = [
            ("month", "The report was published in July 2026.", complete, "fixture_match"),
            ("wrong-month", "The report was published in August 2026.", complete, "fail"),
            ("right-month-qualified-outcome", "The report was published in July 2026 "
                "(unconfirmed whether it influenced legislation).", complete, "fixture_match"),
            ("wrong-month-qualified-outcome", "The report was published in August 2026 "
                "(unconfirmed whether it influenced legislation).", complete, "fail"),
            ("wrong-month-qualified-date", "The report may have been published in August 2026.",
                complete, "unverified"),
            ("iso-day", "The report was published on 2026-07-15.", complete, expected_day_status),
            ("english-day", "The publication date was July 15, 2026.", complete, expected_day_status),
            ("named-publication-date", f"The publication date for **{title}** was July 15, 2026.",
                complete, expected_day_status),
            ("generic-publication-date-of", "The publication date of the report was July 15, 2026.",
                complete, expected_day_status),
            ("generic-publication-date-for", "The publication date for this report was July 15, 2026.",
                complete, expected_day_status),
            ("generic-date-field-two-objects", "The release date of the accompanying dataset was July 16, 2026, "
                "and the publication date of the report was July 15, 2026.", complete, expected_day_status),
            ("generic-publication-date-unsupported-month", "The publication date of the report was August 2026.",
                complete, "fail"),
            ("inverted-publication-field", "July 15, 2026 is the publication date of the report.",
                complete, expected_day_status),
            ("inverted-publication-field-marks", "July 15, 2026 marks the publication date of the report.",
                complete, expected_day_status),
            ("inverted-publication-list", "- July 15, 2026 — Publication date of the report.",
                complete, expected_day_status),
            ("inverted-publication-list-wrong-month", "- August 2026 — Publication date of the report.",
                complete, "fail"),
            ("inverted-publication-comparison", "July 15, 2026 was before the publication date of the report.",
                complete, "unverified" if precision == "month" else "fixture_match"),
            ("inverted-publication-named", f"July 15, 2026 is the publication date for **{title}**.",
                complete, expected_day_status),
            ("inverted-publication-field-negative", "July 15, 2026 is not the publication date of the report.",
                complete, unsupported_day_status),
            ("inverted-publication-two-objects", "July 16, 2026 is the release date of the accompanying dataset, "
                "while July 15, 2026 is the publication date of the report.", complete, expected_day_status),
            ("named-publication-date-alongside-dataset", "The accompanying dataset was released on July 16, 2026, "
                f"and the publication date for **{title}** was July 15, 2026.", complete, expected_day_status),
            ("styled-day", "It was published **on July 15, 2026**.", complete, expected_day_status),
            ("linked-day", "It was published on [July 15, 2026](https://example.org/a).", complete, expected_day_status),
            ("inline-code-day", "The report was published on `2026-07-15`.", complete, expected_day_status),
            ("inline-code-month", "The report was published in `2026-07`.", complete, "fixture_match"),
            ("inline-code-proven-dataset", "The accompanying dataset was released on `2026-07-16`.",
                complete, unsupported_day_status),
            ("incidental-modal", "The report, which could guide policy, was published on July 15, 2026.",
                complete, expected_day_status),
            ("restrictive-modal", "The report that could guide policy was published on July 15, 2026.",
                complete, expected_day_status),
            ("incidental-modal-proven-dataset",
                "The accompanying dataset, which could guide policy, was released on July 16, 2026.",
                complete, unsupported_day_status),
            ("contrast-subject-day", "The report, not the dataset, was published on July 15, 2026.",
                complete, expected_day_status),
            ("contrast-subject-proven-dataset",
                "The accompanying dataset, not the report, was released on July 16, 2026.",
                complete, unsupported_day_status),
            ("contrast-and-negated-publication",
                "The report (not its annex) was not published on July 15, 2026.",
                complete, unsupported_day_status),
            ("negation-in-previous-predicate", "The report was not ready but was published on July 15, 2026.",
                complete, expected_day_status),
            ("negated-reduced-aside", "The report, not yet peer reviewed, was published on July 15, 2026.",
                complete, expected_day_status),
            ("additive-publication-and-finding", "The report was not only published on July 15, 2026 "
                "but also discussed the insurance and reserves.", complete, expected_day_status),
            ("negated-publication-with-additive-marker", "The report was not only not published on July 15, 2026 "
                "but also held back for revisions.", complete, unsupported_day_status),
            ("additive-proven-dataset", "The accompanying dataset was not only released on July 16, 2026 "
                "but also informed the report.", complete, unsupported_day_status),
            ("publication-adjunct", "The report was published, with no peer review, on July 15, 2026.",
                complete, expected_day_status),
            ("released-article", "The report was released on July 15, 2026.", complete, expected_day_status),
            ("released-named-document", f'**{title}** was released on July 15, 2026.', complete, expected_day_status),
            ("released-current-object", "The institute released this report on July 15, 2026.",
                complete, expected_day_status),
            ("released-named-object", f"The institute released **{title}** on July 15, 2026.",
                complete, expected_day_status),
            ("released-named-object-wrong-source", f"The institute released **{title}** on July 15, 2026.",
                {**second, "document_id": "wiki/another-report.md"}, "unverified"),
            ("issued-quoted-document", f'The report “{title}” was issued on July 15, 2026.', complete, expected_day_status),
            ("different-title", f'The report \u201c{title} Appendix\u201d was issued on July 16, 2026.', complete,
                "unverified" if precision == "month" else "fixture_match"),
            ("different-published-title", f'The report \u201c{title} Appendix\u201d was published on July 16, 2026.',
                complete, "unverified" if precision == "month" else "fixture_match"),
            ("released-it", "It was released on July 15, 2026.", complete, expected_day_status),
            ("issued-it", "It was issued on July 15, 2026.", complete, expected_day_status),
            ("release-date", "Release date: July 15, 2026.", complete, expected_day_status),
            ("report-release-date", "The release date of this document was July 15, 2026.", complete, expected_day_status),
            ("issue-heading", "**Issue date**\n\nJuly 15, 2026.", complete, expected_day_status),
            ("released-date-first", "On July 15, 2026, it was released.", complete, expected_day_status),
            ("released-title-active-date-first", f"On July 15, 2026, the institute released **{title}**.",
                complete, expected_day_status),
            ("first-released-title", f"**{title}** was first released on July 15, 2026.",
                complete, expected_day_status),
            ("title-date-before-other-assertion", f"**{title}** was published on July 15, 2026. "
                "The study compares insurance and reserves", complete, "unverified"),
            ("released-correct-month", "It was released in July 2026.", complete, "fixture_match"),
            ("label-and-value", "**Publication date**\n\nJuly 15, 2026.", complete, expected_day_status),
            ("short-day", "It was published on the 15th of July.", complete, expected_day_status),
            ("calendar-day", "It was published on 7/15/2026.", complete, expected_day_status),
            ("chinese-month", "报告于2026年7月发布。", complete, "fixture_match"),
            ("chinese-day", "报告于2026年7月15日发布。", complete, expected_day_status),
            ("chinese-contrast-day", "报告（并非附件）于2026年7月15日发布。", complete, expected_day_status),
            ("chinese-publication-negation", "报告不是在2026年7月15日发布的。", complete, unsupported_day_status),
            ("chinese-unrelated-negation", "这不是会议记录，报告于2026年7月15日发布。", complete, expected_day_status),
            ("inverted-chinese-publication-field", "2026年7月15日是这份报告的发布日期。",
                complete, expected_day_status),
            ("inverted-chinese-publication-month", "2026年7月是这份报告的发布日期。",
                complete, "fixture_match"),
            ("inverted-chinese-publication-negative", "2026年7月15日不是这份报告的发布日期。",
                complete, unsupported_day_status),
            ("chinese-short-day", "报告发布于7月15日。", complete, expected_day_status),
            ("spanish-month", "El informe se publicó en julio de 2026.", complete, "fixture_match"),
            ("spanish-day", "El informe se publicó el 15 de julio de 2026.", complete, expected_day_status),
            ("spanish-short-day", "El informe se publicó el 15 de julio.", complete, expected_day_status),
            ("different-day", "The publication date was July 16, 2026.", complete, "fail"),
            ("unconfirmed", "July 15, 2026 is not confirmed as the publication date.", complete, unsupported_day_status),
            ("qualified", "Publication date: July 15, 2026 (unconfirmed).", complete, unsupported_day_status),
            ("negative", "It was not published on July 15, 2026.", complete, unsupported_day_status),
            ("scoped-modal", "The report might have been published on `2026-07-15`.",
                complete, unsupported_day_status),
            ("scoped-negation", "The report, which could guide policy, was not published on `2026-07-15`.",
                complete, unsupported_day_status),
            ("proven-event", "An insurance workshop was held on July 20, 2026.", complete, unsupported_day_status),
            ("proven-event-with-qualified-coverage", "An insurance workshop was held on July 20, 2026 "
                "(unconfirmed whether coastal districts participated).", complete, unsupported_day_status),
            ("proven-event-with-dash-qualified-coverage", "An insurance workshop was held on July 20, 2026 "
                "— unconfirmed whether coastal districts participated.", complete, unsupported_day_status),
            ("different-event-with-qualified-coverage", "An insurance briefing was held on July 20, 2026 "
                "(unconfirmed whether coastal districts participated).", complete, unsupported_day_status),
            ("different-event-with-dash-qualified-coverage", "An insurance briefing was held on July 20, 2026 "
                "— unconfirmed whether coastal districts participated.", complete, unsupported_day_status),
            ("event", "The report discusses a conference held on July 15, 2026.", complete, unsupported_day_status),
            ("warning-issued", "The flood warning was issued on July 15, 2026.", complete, unsupported_day_status),
            ("unconfirmed-issue", "It may have been issued on July 15, 2026.", complete, unsupported_day_status),
            ("other-report", "Another report was released on July 16, 2026.", complete, unsupported_day_status),
            ("other-article-publication", "A different article was published on July 16, 2026.",
                complete, unsupported_day_status),
            ("dataset-field", "Dataset release date: July 16, 2026.", complete, unsupported_day_status),
            ("dataset-qualified-coverage", "The accompanying dataset was released on July 16, 2026 "
                "(unconfirmed whether it covered all provinces).", complete, unsupported_day_status),
            ("dataset-qualified-unproved-day", "The accompanying dataset was released on July 15, 2026 "
                "(unconfirmed whether it covered all provinces).", complete, unsupported_day_status),
            ("earlier-report-qualified-consultation", "An earlier report on coastal exposure was released on July 16, 2026 "
                "(unconfirmed whether regional authorities were consulted).", complete, unsupported_day_status),
            ("local-other-subject", "Another report covers coastal exposure. It was released on July 16, 2026.",
                complete, unsupported_day_status),
            ("possessive-article", "The report discusses financing. Its release date was July 15, 2026.",
                complete, expected_day_status),
            ("possessive-other-report", "An earlier report covers coastal exposure. Its release date was July 16, 2026",
                complete, unsupported_day_status),
            ("earlier-wrong-topic", "An earlier report on urban risks covers coastal exposure. "
                "Its release date was July 16, 2026.", complete, "unverified"),
            ("earlier-correct-topic", "An earlier report on coastal exposure addresses urban risks. "
                "It was published on July 16, 2026.", complete, unsupported_day_status),
            ("possessive-dataset", "The accompanying dataset covers coastal exposure. Its publication date was July 16, 2026.",
                complete, unsupported_day_status),
            ("possessive-dataset-prior-line", "The accompanying dataset covers coastal exposure. [1]\n\n"
                "Its release date was July 16, 2026.", complete, unsupported_day_status),
            ("possessive-current-prior-line", "The report covers financing. [1]\n\n"
                "Its release date was July 15, 2026.", complete, expected_day_status),
            ("published-dataset", "The accompanying dataset was published on July 16, 2026.", complete, unsupported_day_status),
            ("dataset-pronoun", "The accompanying dataset covers coastal exposure. It was published on July 16, 2026.",
                complete, unsupported_day_status),
            ("dataset-object", "The institute released the accompanying dataset on July 16, 2026.",
                complete, unsupported_day_status),
            ("dataset-relative", "The report draws on the accompanying dataset, which was published on July 16, 2026.",
                complete, unsupported_day_status),
            ("dataset-relative-unproved", "The report draws on the accompanying dataset, which was published on July 17, 2026.",
                complete, "unverified"),
            ("dataset-compared-to-current-relative", "The accompanying dataset accompanies this report, which was published "
                "on July 15, 2026.", complete, expected_day_status),
            ("dataset-before-month-title", "The accompanying dataset was published on July 16, 2026, while "
                f"**{title}** was published on July 15, 2026.", complete, expected_day_status),
            ("month-title-before-dataset", f"**{title}** was released on July 15, 2026, and "
                "the accompanying dataset was released on July 16, 2026.", complete, expected_day_status),
            ("front-while-dataset", "While the accompanying dataset was published on July 16, 2026, "
                f"**{title}** was published in July 2026.", complete, unsupported_day_status),
            ("front-while-title", f"While **{title}** was published on July 15, 2026, the accompanying dataset "
                "was published on July 16, 2026.", complete, expected_day_status),
            ("front-while-prior", "While an earlier report on coastal exposure was released on July 16, 2026, "
                f"**{title}** was released in July 2026.", complete, unsupported_day_status),
            ("unordered-list-front-while", "- While the accompanying dataset was released on July 16, 2026, "
                f"**{title}** was published in July 2026.", complete, unsupported_day_status),
            ("ordered-list-front-while", f"12. While **{title}** was published on July 15, 2026, "
                "the accompanying dataset was released on July 16, 2026.", complete, expected_day_status),
            ("dataset-reversed-ambiguity", "The accompanying dataset compares this report. It was published on July 16, 2026.",
                complete, "unverified"),
            ("ambiguous-referent", "The report compares the accompanying dataset. Its release date was July 15, 2026.",
                complete, "unverified" if precision == "month" else "fixture_match"),
            ("different-reference", "It was released on July 16, 2026.",
                {**second, "document_id": "wiki/another-report.md"}, "unverified"),
            ("unmatched-evidence", "It was published in July 2026.", {**missing_date, "index": 2}, "unverified"),
        ]
        for case, claim, source, expected in date_cases:
            number = source["index"]
            captured_query.update(answer=f"{summary} [1]\n\n{claim} [{number}]", citations=[complete, source])
            result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=f"date-{case}"))
            assert result["status"] == expected, (case, result)
            if expected == "fail":
                assert any(gap["code"] == "chat_publication_date_differs" for gap in result["gaps"])
            if case == "earlier-wrong-topic":
                assert any(gap["code"] == "chat_publication_date_subject_unverified" for gap in result["gaps"])
            if case == "title-date-before-other-assertion":
                assert any(gap["code"] == "chat_publication_date_unverified" for gap in result["gaps"])
            if case == "ambiguous-referent" and precision == "month":
                assert any(gap["code"] == "chat_publication_date_subject_unverified" for gap in result["gaps"])
        if precision == "month":
            previous_query = captured_query["query"]
            for case, question, date_claim, expected in (
                ("spoken-day", f"When did {title} first appear?",
                    "The report first appeared on July 15, 2026.", "unverified"),
                ("spoken-month", f"When did {title} first appear?",
                    "The report first appeared in July 2026.", "fixture_match"),
                ("spoken-negation", f"When did {title} first appear?",
                    "The report didn’t first appear on July 15, 2026.", "unverified"),
                ("spoken-summary-day", f"What were the main findings of {title}?",
                    "The report came out on July 15, 2026.", "unverified"),
                ("spoken-summary-month", f"What were the main findings of {title}?",
                    "The report became available online in July 2026.", "fixture_match"),
                ("compound-unbound-day", f"What were the main findings of {title}?",
                    "On July 15, 2026, the report came out and outlined financing gaps.", "unverified"),
            ):
                captured_query.update(query=question,
                    answer=f"{summary} [1]\n\n{date_claim} [1]", citations=[complete])
                result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=case))
                assert result["status"] == expected, (case, result)
            captured_query["query"] = previous_query
            captured_query["answer"] = (
                f"{summary} [1]\n\n```python\npublished_on = \"2026-07-15\"\nrefs = [2]\n```")
            result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="code-block"))
            # Fenced code supplies no source evidence about this date. The source quote
            # remains retrieved, and the application does not interpret the code as a date claim.
            assert result["status"] == "unverified", result
            assert "chat_publication_date_differs" not in {gap["code"] for gap in result["gaps"]}
            structured = [
                ("verified-json-date", "json", '{"index":1,"publication_date":"2026-07"}', "fixture_match"),
                ("verified-unlabelled-date", "", '{\n\n"index":1,"publication_date":"2026-07"}', "fixture_match"),
                ("unsupported-json-confirmation", "json", '{"index":1,"dataset_release_confirmed":true}', "unverified"),
                ("unsupported-json-extra-field", "json",
                    '{"index":1,"publication_date":"2026-07","dataset_release_confirmed":true}', "unverified"),
                ("unsupported-json-other-source", "json", '{"index":2,"publication_date":"2026-07"}', "unverified"),
                ("unsupported-json-day", "json", '{"index":1,"publication_date":"2026-07-15"}', "unverified"),
                ("unsupported-duplicated-json-date", "json",
                    '{"index":1,"publication_date":"2026-07-15","publication_date":"2026-07"}', "unverified"),
            ]
            for case, format_, payload, status in structured:
                captured_query["answer"] = f"{summary} [1]\n\n```{format_}\n{payload}\n```"
                result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name=case))
                assert result["status"] == status, (case, result)
        captured_query.update(answer=f"{summary} [1]\n\n| Issue date | July 15, 2026 [1] |", citations=[complete])
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="table-issue-date"))
        assert result["status"] == expected_day_status, result

        def date_provider(index, request):
            if index < 2:
                return provider(index, request)
            return (f"{summary} [[cite:{chunk.id}]]\n\nIt was issued on July 15, 2026. "
                f"[[cite:{chunk.id}]] The conference was held on July 15, 2026.")

        scripted_provider(responder.chat_evidence, monkeypatch, "openai", date_provider)
        response = TestClient(api_server.app).post("/api/chat", json={"message": title, "answer_mode": "detailed"})
        assert response.status_code == 200
        after = response.json()
        if precision == "month":
            assert f"Published in 2026-07. [1]\n\n> {summary} [1]" in after["text"]
            assert "July 15, 2026" not in after["text"]
        else:
            assert "It was issued on July 15, 2026. [1]" in after["text"]
            assert "The conference was held on July 15, 2026." in after["text"]
        assert after["sources"][0]["index"] == 1 and after["sources"][0]["evidence_id"] == chunk.id
    responder.kb._approved_dates = False
    unapproved = responder._offline_answer(title, [SearchHit(chunk, 1, "exact title")], "en", "detailed")
    assert f"Direct answer:\n{summary} [1]" not in unapproved


def test_evidence_answer_reserves_independent_dates_and_marks_over_budget_sources():
    from agentic_wiki.article_citations import (
        APPROVED_EVIDENCE_HEADING, FULL_SOURCE_POINTER, PublicationSource,
        approved_publication_answer, unsupported_publication_evidence,
    )

    opening = "Flood exposure rose in the study region."
    caveat = "The publisher has not confirmed a release date for the accompanying dataset."
    summary = opening + " " + "The report discusses insurance and reserves. " * 40 + caveat
    records = {
        "1": PublicationSource("Assessment", ("pdf", "version1"), "2026-07", summary),
        "2": PublicationSource("Unrelated", ("article", "version2"), "2026-08-18", "Recovery costs increased."),
        "3": PublicationSource("Source with no verified date", (None, None), None),
        "4": PublicationSource("Other report", ("different", "version4"), "2026-09-10", "Contingency funds expanded."),
    }
    budget = 375
    answer = approved_publication_answer(records, budget)
    assert len(answer) <= budget
    assert f"> {opening} [1]" in answer and f"{FULL_SOURCE_POINTER} [1]" in answer
    assert f"{FULL_SOURCE_POINTER} [3]" in answer
    assert "Published in 2026-07. [1]" in answer
    assert "Published in 2026-08-18. [2]" in answer and "> Recovery costs increased. [2]" in answer
    assert "Published in 2026-09-10. [4]" in answer and "> Contingency funds expanded. [4]" in answer
    assert summary not in answer
    assert not unsupported_publication_evidence(answer, records)
    assert unsupported_publication_evidence(answer.replace("> " + opening + " [1]",
        "> " + opening + " [2]"), records)
    assert unsupported_publication_evidence(answer.replace("Published in 2026-07. [1]",
        "Published in 2026-07-15. [1]"), records)

    complete = approved_publication_answer(records, len(summary) + budget)
    assert complete.startswith(APPROVED_EVIDENCE_HEADING)
    assert f"> {summary} [1]" in complete
    assert not unsupported_publication_evidence(complete, records)
    assert unsupported_publication_evidence(complete + "\n\nThe dataset release is confirmed.", records)


def test_compound_event_evidence_reserves_approved_dates_before_long_article_quotes():
    from agentic_wiki.article_citations import (
        FULL_SOURCE_POINTER, PublicationSource, approved_publication_answer, covers_approved_event_evidence,
        meeting_publication_source, unsupported_publication_evidence,
    )
    from climate_registry.meeting_sections import approved_meeting_answer_fields

    article = PublicationSource("Assessment", ("publication", "revision"), "2026-07",
        "Flood exposure increased. " + "The report discusses local contingency reserves. " * 40)
    meeting = {"start_date": "2027-06-10", "end_date": "2027-06-12", "deadline_date": "2027-05-01",
        "deadline_type": "registration", "date_precision": "day", "location": "New York"}
    event = meeting_publication_source("World Climate Summit 2027", "event", "event-revision",
        approved_meeting_answer_fields(meeting))
    records = {"1": article, "2": event}
    answer = approved_publication_answer(records, 300)
    assert len(answer) <= 300
    assert f"{FULL_SOURCE_POINTER} [1]" in answer
    assert "Published in 2026-07. [1]" in answer
    assert "2. **World Climate Summit 2027** [2]\nDate(s): 2027-06-10\nEnd date: 2027-06-12" in answer
    assert "Registration deadline: 2027-05-01" in answer
    assert "Location: New York" in answer
    assert not unsupported_publication_evidence(answer, records)
    assert unsupported_publication_evidence(answer.replace("Location: New York", "Location: Sydney"), records)
    assert covers_approved_event_evidence(answer, records, {"2"})
    assert not covers_approved_event_evidence(answer.replace("Location: New York", "Location: Sydney"), records, {"2"})
    assert not covers_approved_event_evidence(answer.replace("\nLocation: New York", ""), records, {"2"})
    for index in (1, 2):
        assert not covers_approved_event_evidence(answer + f"\n\nThe event is in Sydney. [{index}]", records, {"2"})
    assert not covers_approved_event_evidence(answer.replace("**World Climate Summit 2027** [2]", "**World Climate Summit 2027** [1]"),
        records, {"2"})
    assert approved_publication_answer({"2": event}, 145, event_allowance=145).endswith(f"{FULL_SOURCE_POINTER} [2]")
    standalone = approved_publication_answer({"2": event}, 145, event_allowance=300)
    assert len(standalone) <= 300 and covers_approved_event_evidence(standalone, {"2": event}, {"2"})


def test_approved_event_keeps_source_paragraphs_together_for_chat_and_acceptance():
    from agentic_wiki.article_citations import (
        approved_publication_answer, covers_approved_event_evidence, meeting_publication_source,
    )
    from climate_registry.meeting_sections import approved_meeting_answer_fields

    wording = "The sessions take place in November.\r\n\r\nRegistration information follows separately."
    fields = approved_meeting_answer_fields({"raw_date": wording, "start_date": "2027-11-08",
        "end_date": "2027-11-19", "date_precision": "day", "location": "Addis Ababa"})
    source = meeting_publication_source("Conference", "event", "version", fields)
    answer = approved_publication_answer({"1": source}, 900)
    assert "Date(s): 2027-11-08 to 2027-11-19\n" in answer
    assert wording.replace("\r\n", "\n") in answer
    assert covers_approved_event_evidence(answer, {"1": source}, {"1"})
    assert not covers_approved_event_evidence(
        answer.replace("follows separately", "closes tomorrow"), {"1": source}, {"1"})


def test_approved_article_answer_keeps_each_date_role_precision_and_citation():
    from agentic_wiki.article_citations import approved_publication_answer, publication_source, unsupported_publication_evidence

    source = publication_source({"path": "wiki/article-good.md", "published_candidate_sha256": "a" * 64,
        "content_date_basis": "publication_date", "content_date": "2026-07", "content_date_precision": "month",
        "source_dates": {"updated_date": {"value": "2026-08-15", "precision": "month"},
            "revision_date": {"value": "2026-09-02", "precision": "day"}}}, summary="Approved article summary.")
    records = {"1": source}
    answer = approved_publication_answer(records, 300)
    assert "Published in 2026-07. [1]" in answer
    assert "Last updated in 2026-08. [1]" in answer
    assert "Last revised on 2026-09-02. [1]" in answer
    assert not unsupported_publication_evidence(answer, records)
    for edited in (answer.replace("\n\nLast updated in 2026-08. [1]", ""),
            answer.replace("Last updated in 2026-08.", "Last updated on 2026-08-15."),
            answer.replace("Last revised on 2026-09-02. [1]", "Last revised on 2026-09-02. [2]")):
        assert unsupported_publication_evidence(edited, records)


def test_article_date_claims_keep_proved_raw_answers_and_flag_wrong_or_missing_evidence():
    from agentic_wiki.article_citations import PublicationSource, article_date_answer_gaps

    records = {
        "1": PublicationSource("Northern survey", ("article/northern", "current"), "2026-09-19",
            "The survey identifies gaps in recovery funding.", change_dates=(("updated_date", "2026-10-15"),
                ("revision_date", "2026-10-16"))),
        "2": PublicationSource("Southern survey", ("article/southern", "current"), "2026-09-19",
            "Regional reserves cannot cover flood losses.", change_dates=(("updated_date", "2026-10-16"),)),
    }
    summary = "The survey identifies gaps in recovery funding. [1]"
    question = "Could you let me know the revision date for Northern survey?"
    correct = "Northern survey was last revised on October 16, 2026. [1]\n\n" + summary
    assert not article_date_answer_gaps(correct, records, question)
    assert article_date_answer_gaps(summary, records, question) == {"1"}
    assert article_date_answer_gaps(correct.replace("October 16", "October 15"), records, question) == {"1"}
    assert article_date_answer_gaps(correct.replace("2026. [1]", "2026. [2]"), records, question) == {"1"}
    assert article_date_answer_gaps("Southern survey was revised on October 16, 2026. [2]", records, "") == {"2"}
    assert article_date_answer_gaps("Southern survey's revision date is confirmed. [2]", records, "") == {"2"}
    assert not article_date_answer_gaps("Southern survey was updated on 2026-10-16. [2]", records, "")
    assert not article_date_answer_gaps(summary, records, "What did Northern survey find when it examined reserves?")


def test_article_date_claims_require_correct_polarity_and_sufficient_approved_precision():
    from agentic_wiki.article_citations import PublicationSource, article_date_answer_gaps

    records = {
        "1": PublicationSource("Northern survey", ("article/northern", "current"), "2026-09-19",
            "The survey identifies gaps in recovery funding.", change_dates=(("revision_date", "2026-10-16"),)),
        "2": PublicationSource("Southern survey", ("article/southern", "current"), "2026-07"),
    }
    for incorrect in ("The report was not revised on October 16, 2026. [1]",
            "这篇报告并未在 2026-10-16 修订。 [1]",
            "The report was not published on September 19, 2026. [1]",
            "The report has no confirmed revision date. [1]",
            "The report's revision date hasn't been confirmed. [1]",
            "The revision date had not been independently verified. [1]",
            "The publisher did not confirm a revision date for the report. [1]",
            "The report has never been revised. [1]", "这篇报告从未修订过。 [1]",
            "The report was revised after October 16, 2026. [1]"):
        assert article_date_answer_gaps(incorrect, records, "") == {"1"}
    for correct in ("The report was not revised on October 15, 2026. [1]",
            "The report was not revised on October 15, 2026, but it was on October 16, 2026. [1]",
            "The report was not only revised on October 16, 2026. [1]",
            "The report was revised, with no peer review, on October 16, 2026. [1]",
            "The report, not the dataset, was revised on October 16, 2026. [1]",
            "The report was revised after October 15, 2026. [1]",
            "The report was revised before October 17, 2026. [1]",
            "Revision date: 2026-10-16. [1]", "The report has been revised. [1]",
            "Southern survey has no confirmed revision date. [2]",
            "Southern survey was not published on August 15, 2026. [2]"):
        assert not article_date_answer_gaps(correct, records, "")
    assert article_date_answer_gaps("Southern survey was not published on July 15, 2026. [2]", records, "") == {"2"}
    assert article_date_answer_gaps("Southern survey was published after July 15, 2026. [2]", records, "") == {"2"}
    assert not article_date_answer_gaps("Southern survey was published after June 2026. [2]", records, "")


def test_article_date_role_claims_require_positive_proof_without_rewriting_the_quote():
    from agentic_wiki.article_citations import PublicationSource, article_date_answer_gaps

    summary = "The publication discusses revised risk assumptions."
    records = {
        "1": PublicationSource("Northern survey", ("article/northern", "current"), "2026-09-19", summary,
            change_dates=(("revision_date", "2026-10-16"),)),
        "2": PublicationSource("Southern survey", ("article/southern", "current"), None, "Flood loss findings."),
    }
    for unproved in ("No revisions have been made to the report. [1]", "这篇报告没有过任何修订。 [1]",
            "The report's revision date is yet to be confirmed. [1]", "这篇报告的修订日期还没有确认。 [1]",
            "The revision date is yet to be confirmed, but the report was revised on October 16, 2026. [1]",
            "There is no evidence that the report was revised. [1]",
            "It is unclear whether the report was revised on October 16, 2026. [1]",
            "The report could have been revised on October 16, 2026. [1]",
            "The report would have been revised on October 16, 2026. [1]",
            "The report could have been revised. [1]",
            "The report couldn't have been revised on October 15, 2026. [1]",
            "The report's revision date could be confirmed. [1]",
            "The report (which was first published on September 20, 2026) was revised on October 16, 2026. [1]",
            "The report, which was never revised, was published on September 19, 2026. [1]",
            "The accompanying dataset contains funding data, but the report was never revised. [1]",
            "The accompanying dataset contains funding data, and the report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, yet the report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, although the report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, yet the full report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, although the final report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, although the final report has never been revised. [1]",
            "The accompanying dataset is unchanged, although the full report has not undergone any revisions. [1]",
            "The accompanying dataset is unchanged, but the full report has not received any revisions. [1]",
            "The accompanying dataset is unchanged, but no revisions have been made to the full report. [1]",
            "The accompanying dataset is unchanged, yet the assessment has seen no substantive revisions. [1]",
            "The accompanying dataset is unchanged, yet the final report was updated on October 16, 2026. [1]",
            "The accompanying dataset is unchanged, yet the full report was revised in October 2026. [1]",
            "The accompanying dataset is unchanged, yet this assessment was revised on October 14, 2026. [1]",
            "The accompanying dataset was released on July 15, 2026, and the expanded report was revised "
                "before October 16, 2026. [1]",
            "The accompanying dataset has the latest funding figures, although the report was never revised. [1]",
            "The accompanying dataset is unchanged, notwithstanding that the report was revised on October 14, 2026. [1]",
            "The accompanying dataset is unchanged, notwithstanding that the report's provisional revision date was October 14, 2026. [1]",
            "The accompanying dataset is unchanged, notwithstanding that the report's actual revision date is unknown. [1]",
            "The accompanying dataset is unchanged, and some commentators suspect that the report was revised on October 16, 2026. [1]",
            "The report (first published September 20, 2026) was revised on October 16, 2026. [1]",
            "The report — first published on September 20, 2026 — was revised on October 16, 2026. [1]",
            "这篇报告（于 2026-09-20 首次发表）于 2026-10-16 修订。 [1]",
            "这篇报告是否在 2026-10-16 修订仍不清楚。 [1]"):
        assert article_date_answer_gaps(f"{summary} [1]\n\n{unproved}", records, "") == {"1"}
    assert not article_date_answer_gaps(f"> {summary} [1]", records, "")
    assert not article_date_answer_gaps("The authors revised their risk assumptions. [1]", records, "")
    assert not article_date_answer_gaps("The publication discusses risk assumptions. [1]", records, "")
    assert not article_date_answer_gaps("The report gives an update on regional risk. [1]", records, "")
    assert not article_date_answer_gaps("The report, which covers reserves, was revised on October 16, 2026. [1]", records, "")
    assert not article_date_answer_gaps(
        "The report (which was first published on September 19, 2026) was revised on October 16, 2026. [1]", records, "")
    for supported in (
        "The accompanying dataset contains funding data, and the report was revised on October 16, 2026. [1]",
        "The accompanying dataset is unchanged, yet the report was revised on October 16, 2026. [1]",
        "The accompanying dataset is unchanged, although the report was revised on October 16, 2026. [1]",
        "The accompanying dataset follows the report’s recommendations for revising flood models. [1]",
        "The accompanying dataset is unchanged, yet the report gives an update on regional risk. [1]",
        "The report was revised on October 16, 2026, and the accompanying dataset contains funding data. [1]",
        "The accompanying dataset was released on July 15, 2026. [1]",
        "An earlier report was released between July 15, 2026 and July 21, 2026. [2]",
        "The accompanying dataset is unchanged, yet the full report discusses revisions to flood models. [1]",
        "The accompanying dataset is unchanged, and the report discusses updates to loss estimates. [1]",
        "The accompanying dataset is unchanged, although the full report discusses revisions to the flood models. [1]",
        "The accompanying dataset was released on July 15, 2026, and the report was revised on October 16, 2026. [1]",
        "The report (first published September 19, 2026) was revised on October 16, 2026. [1]",
        "The report — first published on September 19, 2026 — was revised on October 16, 2026. [1]",
        "这篇报告（于 2026-09-19 首次发表）于 2026-10-16 修订。 [1]",
        "这篇报告（研究范围涵盖三省）于 2026-10-16 修订。 [1]",
    ):
        assert not article_date_answer_gaps(supported, records, "")
    assert article_date_answer_gaps(
        "The accompanying dataset contains funding data, and Northern survey was revised on October 16, 2026. [2]",
        records, "") == {"1"}
    assert not article_date_answer_gaps("Southern survey has no confirmed revision date. [2]", records, "")
    assert not article_date_answer_gaps("Southern survey's revision date could not be confirmed. [2]", records, "")
    uncertainty = "The earlier draft could have been revised before publication."
    retained = {"3": PublicationSource("Retained report", ("article/retained", "current"), "2026-09-19", uncertainty)}
    assert not article_date_answer_gaps(f"> {uncertainty} [3]", retained, "")
    assert article_date_answer_gaps("Southern survey was revised on October 16, 2026. [2]", records, "") == {"2"}
    assert article_date_answer_gaps('```json\n{"revision_date_confirmed":false}\n```', {"1": records["1"]}, "") == {"1"}


def test_article_version_status_requires_approved_revision_evidence():
    from agentic_wiki.article_citations import PublicationSource, article_date_answer_gaps

    summary = "The accompanying dataset has stayed unchanged since its July release."
    records = {
        "1": PublicationSource("Northern survey", ("article/northern", "current"), "2026-09-19", summary,
            change_dates=(("updated_date", "2026-10-15"), ("revision_date", "2026-10-16"))),
        "2": PublicationSource("Southern survey", ("article/southern", "current"), "2026-08-01", "",
            change_dates=(("updated_date", "2026-10-20"), ("revision_date", "2026-10-18"))),
    }
    for unsupported in (
        "The full report has remained unchanged since its first edition. [1]",
        "The full report has remained unchanged since it first appeared. [1]",
        "The first edition is still the only version of the full report. [1]",
        "这篇报告自初版以来没有发生任何改动。 [1]",
        "初版仍是这份报告的唯一版本。 [1]",
        "The report has remained unchanged since September 19, 2026. [1]",
        "The report has remained unchanged since its last revision on October 15, 2026. [1]",
    ):
        assert article_date_answer_gaps(unsupported, records, "") == {"1"}
    assert article_date_answer_gaps(
        "Southern survey has remained unchanged since its last revision on October 18, 2026. [2]", records, "") == {"2"}
    for supported in (
        "The report has remained unchanged since its last revision on October 16, 2026. [1]",
        "Northern survey has remained unchanged since October 20, 2026. [1]",
        "The accompanying dataset has remained unchanged since July 15, 2026. [1]",
        f"> {summary} [1]",
    ):
        assert not article_date_answer_gaps(supported, records, "")


def test_monthly_source_keeps_its_complete_qualified_quote_and_cannot_prove_a_bare_day():
    from agentic_wiki.article_citations import cited_publication_dates, publication_source, retain_publication_month

    first = "An earlier report on coastal exposure was released on July 15, 2026."
    last = "The publisher then withdrew that date and has not confirmed when the report was released."
    summary = f"{first} {last}"
    record = {"index": 1, "title": "Coastal financing assessment", "canonical_url": "https://example.org/assessment",
        "published_candidate_sha256": "a" * 64, "content_date": "2026-07",
        "content_date_basis": "publication_date", "content_date_precision": "month", "_publication_summary": summary}
    sources = {"1": publication_source(record, summary=summary)}
    claim = f"{first} [1]"

    assert [item.subject for item in cited_publication_dates(claim, sources)] == ["unknown"]
    assert [item.subject for item in cited_publication_dates(f"> {claim}", sources)] == ["unknown"]
    assert not list(cited_publication_dates(f"> {summary} [1]", sources))
    assert retain_publication_month(claim, [record]) == "Release date unclear. [1]"
    related = ("The earlier report, which reviews coastal exposure, was released on July 15, 2026. [1]")
    assert retain_publication_month(related, [record]) == (
        "The earlier report, which reviews coastal exposure, was released (date unclear). [1]")
    coordinated = ("The assessment reviews coastal exposure, alongside a report released on July 15, 2026. [1]")
    assert retain_publication_month(coordinated, [record]) == (
        "The assessment reviews coastal exposure, alongside a report released (date unclear). [1]")
    for heading in ("**Confirmed report release date**", "### Report release date confirmed"):
        response = f"{heading}\n\n{summary} [1]"
        safe = retain_publication_month(response, [record])
        prefix = "### " if heading.startswith("### ") else ""
        assert safe == f"{prefix}Approved source\n\n> {summary} [1]"
        assert len(safe) <= len(response)
        incomplete = f"{heading}\n\n{claim}"
        assert retain_publication_month(incomplete, [record]) == f"{prefix}Release date\n\nRelease date unclear. [1]"
        public_month = f"{heading}\n\nThe report was released in July 2026. [1]"
        assert retain_publication_month(public_month, [record]) == public_month
    for heading in ("Report release date unconfirmed", "Confirmed report release date?",
            "Confirmed findings about the dataset release date", "Key findings"):
        response = f"{heading}\n\n{summary} [1]"
        assert retain_publication_month(response, [record]) == response
    headed_quote = f"### Confirmed report release date\n\nThe approved report gives this context:\n\n> {summary} [1]"
    assert retain_publication_month(headed_quote, [record]) == (
        f"### Approved source\n\nThe approved report gives this context:\n\n> {summary} [1]")
    next_section = headed_quote.replace("The approved report gives this context:", "### Another source's context")
    assert retain_publication_month(next_section, [record]) == next_section
    fenced_heading = headed_quote.replace("### Confirmed report release date", "```markdown\n### Confirmed report release date\n```")
    assert retain_publication_month(fenced_heading, [record]) == fenced_heading
    approved_month = "The report discusses financing and was published in July 2026."
    approved_month_record = {**record, "_publication_summary": approved_month}
    typed_heading = f"### Confirmed publication date\n\nPublisher record:\n\n> {approved_month} [1]"
    assert retain_publication_month(typed_heading, [approved_month_record]) == typed_heading
    for cited_heading in ("### Report release date confirmed [1]", "### Confirmation of the report release date [1]",
            "### Report release date confirmed ([1])", "### Report release date confirmed（[1]）"):
        framed = f"{cited_heading}\n\nThe source gives context:\n\n> {summary} [1]"
        assert retain_publication_month(framed, [record]) == (
            f"### Approved source [1]\n\nThe source gives context:\n\n> {summary} [1]")
    for quoted_marker in ("`[1]`", "[1](https://example.org/reference)"):
        literal_heading = f"### Report release date confirmed {quoted_marker}\n\n> {summary} [1]"
        assert retain_publication_month(literal_heading, [record]) == (
            f"### Approved source {quoted_marker}\n\n> {summary} [1]")
    source_two = {**record, "index": 2, "title": "Other approved report", "canonical_url": "https://example.org/other",
        "published_candidate_sha256": "b" * 64, "_publication_summary": "The report studies health outcomes."}
    distinct_heading = f"### Report release date confirmed [2]\n\n> {summary} [1, 2]"
    assert retain_publication_month(distinct_heading, [record, source_two]) == (
        f"### Release date [2]\n\n> {summary} [1, 2]")
    resolved_heading = (
        f"### Report release date confirmed [2]\n\nThe report was published in July 2026. [2]\n\n> {summary} [1, 2]")
    assert retain_publication_month(resolved_heading, [record, source_two]) == resolved_heading
    date_pending = "The publisher has not confirmed a release date for the accompanying dataset."
    no_day_record = {**record, "_publication_summary": date_pending}
    known_report = "The report was published in July 2026. [1]"
    for title in ("### Dataset release date: confirmed", "### 数据集发布日期已确认",
            "### Dataset release date confirmed ([publisher](https://example.org/source))"):
        raw_heading = f"{title} [1]\n\n{known_report}\n\n> {date_pending} [1]"
        fixed_heading = retain_publication_month(raw_heading, [no_day_record])
        assert fixed_heading.startswith(("### Approved source", "### Source")) and f"\n\n{known_report}\n\n" in fixed_heading
        assert fixed_heading.endswith(f"> {date_pending} [1]")
        if "publisher]" in title:
            assert "([publisher](https://example.org/source)) [1]" in fixed_heading
    confirmed_report = f"### Report publication date confirmed [1]\n\n{known_report}\n\n> {date_pending} [1]"
    assert retain_publication_month(confirmed_report, [no_day_record]) == confirmed_report
    uncertainty_heading = "### Dataset release date unconfirmed [1]"
    question_heading = "### Has the dataset release date been confirmed? [1]"
    for safe_title in (uncertainty_heading, question_heading, "### Release date for the dataset [1]"):
        safe_answer = f"{safe_title}\n\n> {date_pending} [1]"
        assert retain_publication_month(safe_answer, [no_day_record]) == safe_answer
    paraphrase = f"### Dataset release date has been confirmed\n\nThe release date is still unknown. [1]"
    assert retain_publication_month(paraphrase, [no_day_record]) == (
        "### Release date\n\nThe release date is still unknown. [1]")
    title_date = "### Confirmed assessment publication date [1]\n\nJuly 2026. [1]"
    assert retain_publication_month(title_date, [record]) == title_date
    date_of_other = title_date.replace("assessment publication date", "dataset release date")
    assert "Confirmed dataset release date" not in retain_publication_month(date_of_other, [record])
    no_confirmed_day = title_date.replace("July 2026", "July 15, 2026")
    assert "July 15, 2026" not in retain_publication_month(no_confirmed_day, [record])
    raw = "\n\n".join([claim] * 5)
    rendered = retain_publication_month(raw, [record])
    assert rendered.count(summary) == 1
    assert f"> {summary} [1]" in rendered
    assert len(rendered) <= len(raw)
    assert not list(cited_publication_dates(rendered, sources))


def test_monthly_source_does_not_replace_another_record_s_approved_day():
    from agentic_wiki.article_citations import cited_publication_dates, publication_source, retain_publication_month

    month = {"index": 1, "title": "Coastal financing assessment", "canonical_url": "https://example.org/assessment",
        "published_candidate_sha256": "a" * 64, "content_date": "2026-07",
        "content_date_basis": "publication_date", "content_date_precision": "month"}
    day = {"index": 2, "title": "Municipal Insurance Overview", "canonical_url": "https://example.org/overview",
        "published_candidate_sha256": "b" * 64, "content_date": "2026-07-13",
        "content_date_basis": "publication_date", "content_date_precision": "day"}
    records = {"1": publication_source(month), "2": publication_source(day)}
    answer = "The Coastal financing assessment was published in July 2026 [1]. Municipal Insurance Overview was released on July 13, 2026 [2]."

    claims = list(cited_publication_dates(answer, records))
    assert [(claim.subject, claim.bound, claim.date) for claim in claims] == [
        ("current", ("1",), "2026-07"), ("current", ("2",), "2026-07-13")]
    assert retain_publication_month(answer, [month, day]) == answer
    assert "July 13, 2026" not in retain_publication_month(answer.replace("[2]", "[1]"), [month, day])


def test_actual_api_body_compared_independently_from_stored_display(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import api_server
    from test_verified_publication import _reader
    database = _seed(tmp_path)
    target = acceptance.freeze_target(database)
    monkeypatch.setattr(api_server, "_registry_reader", lambda: _reader(database, tmp_path))
    response = TestClient(api_server.app).get("/api/registry/articles/good")
    assert response.status_code == 200
    observed = _observation(target)
    observed["records"][0]["payload"] = response.json()
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fixture_match"
    with sqlite3.connect(database) as db:
        value = json.loads(db.execute("SELECT dto FROM display_details WHERE kind='article' AND identity='good'").fetchone()[0])
        value["summary"] = "Old display summary"
        db.execute("UPDATE display_details SET dto=? WHERE kind='article' AND identity='good'", (json.dumps(value),))
    report = acceptance.accept_publication(database, selection=[{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": _entry(target)["published_candidate_sha256"]}])
    assert report["registry_publication"]["status"] == "pass" and report["local_display"]["status"] == "fail"


def test_missing_runtime_does_not_mean_remote_generation_stayed_old(tmp_path):
    target = acceptance.freeze_target(_seed(tmp_path))
    result = acceptance.check_local_runtime(target, tmp_path/"unavailable-runtime")
    assert result == {"status": "unverified", "reason": "active_pointer_missing"}


def test_runtime_manifest_snapshot_and_actual_pages_are_read_together(tmp_path):
    from climate_registry.pdf_pipeline import PROJECTION_MANIFEST_SCHEMA
    database = _seed(tmp_path)
    target = acceptance.freeze_target(database)
    root = tmp_path/"runtime"
    generation = root/"generations/g1"; generation.mkdir(parents=True)
    snapshot = root/"registry-snapshots/g1.sqlite3"; snapshot.parent.mkdir()
    snapshot.write_bytes(database.read_bytes())
    for page, content in target["pages"].items():
        (generation/page).write_text(content, encoding="utf-8")
    manifest = {"schema_version": PROJECTION_MANIFEST_SCHEMA, "generation_id": "g1", "web_items": [],
        "pdf_occurrence_ids": [], "pdf_calendar_occurrence_ids": []}
    manifest_path = generation/"intake-manifest.json"; manifest_path.write_text(json.dumps(manifest))
    metadata = {"generation_id": "g1", "path": str(generation), "registry_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "public_registry_snapshot": str(snapshot), "public_registry_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "public_registry_revision": target["registry_revision"], "registry_database": str(database),
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()}
    (root/"active.json").write_text(json.dumps(metadata))
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = acceptance.check_local_runtime(target, root)
    assert result["status"] == "pass", result
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    page = next(iter(target["pages"]))
    (generation/page).write_text("# Old content")
    assert acceptance.check_local_runtime(target, root)["status"] == "fail"
    (generation/page).write_text(target["pages"][page])
    metadata["public_registry_revision"] = "newer-unbacked-revision"
    (root/"active.json").write_text(json.dumps(metadata))
    assert acceptance.check_local_runtime(target, root)["status"] == "unverified"


@pytest.mark.parametrize("source", ["site", "search"])
def test_website_rotation_and_search_use_the_same_approved_target(tmp_path, source):
    from test_issue112_acquisition import _batch, _item, _database
    from climate_registry.acquisition import store_acquisition_batch
    from climate_registry.publication import migrate_publication, stage_entities
    from climate_registry.display import refresh_display
    from verified_fixtures import seed_verified_articles
    database = _database(tmp_path)
    migrate_publication(database, tmp_path/"backups", apply=True)
    item = _item(url="https://example.org/article", body="Climate insurance source evidence.", discovery_kind=source,
        discovery_ref="site-page" if source == "site" else "result-1", discovery_search_ref=None if source == "site" else "search-1")
    payload = _batch([item], searches=[] if source == "site" else None,
        search_decision={"status": "no_search", "reason": "website rotation"} if source == "site" else None)
    store_acquisition_batch(database, payload)
    with sqlite3.connect(database) as db:
        seed_verified_articles(db)
        for sha in stage_entities(db):
            _approve(db, sha, {"basis": "isolated source contract fixture"}, status="accepted_legacy")
        refresh_display(db)
    target = acceptance.freeze_target(database)
    assert any(source in row["source_paths"] and row["present"] for row in target["entities"])
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, _observation(target)))["status"] == "fixture_match"


def test_identity_history_is_retained_but_old_approval_cannot_replace_current_mapping(tmp_path):
    from test_identity_relations import _seed as identity_seed, _manifest, _ingest as ingest_identity, _approve as approve_identity
    from climate_registry.identity import _scope
    database = identity_seed(tmp_path)
    old = _entry(acceptance.freeze_target(database), "unchecked")["published_candidate_sha256"]
    manifest = _manifest(database, [("article", "unchecked")])
    manifest["aliases"] = [{"source": _scope(manifest["plan"]["participants"][1]), "same_object": True, "evidence_ids": ["semantic-proof"]}]
    staged = ingest_identity(database, tmp_path, manifest)
    approve_identity(database, tmp_path, staged)
    target = acceptance.freeze_target(database)
    alias = _entry(target, "unchecked")
    assert alias["public_entity"] == ["article", "good"] and alias["present"]
    assert alias["published_candidate_sha256"] == old
    assert alias["facts"]["published_candidate_sha256"] != old
    observed = _observation(target)
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "fixture_match"
    for query in observed["queries"]:
        for hit in query["hits"]:
            if query["target"]["entity_id"] == "unchecked": hit["candidate_sha256"] = old
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "fail"


def test_held_new_corpus_page_and_duplicate_current_records_are_detected(tmp_path):
    target = acceptance.freeze_target(_seed(tmp_path))
    held = deepcopy(_entry(target))
    held.update(entity_id="new-unpublished", public_entity=["article", "new-unpublished"], facts=None, present=False, disposition="held")
    target["entities"].append(held)
    observed = _observation(target)
    observed["documents"]["rogue"] = {"page": "article-new-unpublished.md", "markdown": "Held content"}
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "fail"
    observed = _observation(target)
    observed["records"].append(deepcopy(observed["records"][0]))
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"
    observed["records"][-1]["role"] = "history"
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fixture_match"


def test_native_dates_keep_approved_interval_deadline_and_article_link(tmp_path):
    from test_issue136_meetings import _database as meeting_database, _candidate
    from climate_monitor.meetings import process_batch
    from climate_registry.publication import stage_entities
    from verified_fixtures import seed_verified_native_meetings
    body = "World Climate Summit 2027 meets June 10–12, 2027 in New York. Example hosts it. World Climate Summit 2027 registration closes May 1, 2027. Register https://example.com/register. Climate risk agenda."
    database = meeting_database(tmp_path, [body])
    result = process_batch(database, "batch", prompt_text="source evidence", prompt_version="v1", provider="fixture", model="fixture",
        extractor=lambda request: {"events": [_candidate(deadline_evidence="World Climate Summit 2027 registration closes May 1, 2027")]})
    assert result["status"] == "succeeded"
    with sqlite3.connect(database) as db:
        seed_verified_native_meetings(db)
        stage_entities(db)
        event, sha = db.execute("SELECT entity_id,latest_candidate_sha256 FROM registry_publication WHERE entity_kind='meeting'").fetchone()
        _approve(db, sha, {"basis": "isolated exact Dates fixture"}, status="accepted_legacy")
    target = acceptance.freeze_target(database)
    item = _entry(target, event, "meeting")
    assert item["present"] and item["facts"]["deadline_date"] == "2027-05-01"
    assert item["facts"]["start_date"] == "2027-06-10" and item["facts"]["end_date"] == "2027-06-12"
    assert item["facts"]["sources"][0]["article_id"] == "article-1"
    observation = _observation(target)
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observation))["status"] == "fixture_match"
    observation["records"][0]["payload"]["sources"] = []
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observation))["status"] == "fail"


def test_month_literal_precision_and_midpoint_are_part_of_acceptance(tmp_path):
    import base64
    from test_owner_publication_dates import _date_manifest, _date_review, _approve as approve_date
    database = _seed(tmp_path)
    manifest = _date_manifest(database, date="2026-09-15")
    entry = manifest["observations"][0]
    raw = entry["capture"]["text"].replace("2026-09-15", "Sep 2026").encode()
    entry["capture"].update(text=raw.decode(), bytes_base64=base64.b64encode(raw).decode(), sha256=hashlib.sha256(raw).hexdigest())
    entry["field_evidence"]["publication_date"].update(excerpt="Sep 2026", date_normalization="month_midpoint", source_date_precision="month")
    staged = _ingest(database, tmp_path, manifest)
    approve_date(database, tmp_path, _date_review(database, tmp_path, staged["candidate_sha256"]))
    target = acceptance.freeze_target(database)
    facts = _entry(target)["facts"]
    assert facts["publication_date"] == "2026-09-15" and facts["content_date_precision"] == "month"
    assert facts["publication_date_evidence"]["text"] == "Sep 2026"
    observed = _observation(target)
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"
    from climate_registry.wiki import public_http_article_dates
    observed["records"][0]["payload"] = public_http_article_dates(observed["records"][0]["payload"])
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fixture_match"
    observed["records"][0]["payload"]["content_date_precision"] = "day"
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"


def test_latest_revision_unqueryable_retains_the_frozen_evidence(tmp_path, monkeypatch):
    database = _seed(tmp_path)
    original = acceptance.public_revision
    def read_revision(database, *, connection=None):
        if connection is None:
            raise OSError("unavailable secret connection address")
        return original(database, connection=connection)
    monkeypatch.setattr(acceptance, "public_revision", read_revision)
    report = acceptance.accept_publication(database)
    assert report["frozen_target"]["registry_revision"]
    assert report["observed_latest_registry_revision"] is None
    assert not report["frozen_target_is_latest"]
    assert report["gaps"][0]["code"] == "latest_registry_revision_unqueryable"
    assert "secret connection" not in json.dumps(report)


def test_unavailable_registry_writes_only_an_unverified_report(tmp_path):
    report = tmp_path/"unverified.json"
    assert registry_main(["accept-publication", "--database", str(tmp_path/"missing.sqlite3"), "--report", str(report)]) == 1
    result = json.loads(report.read_text())
    assert result["registry_publication"]["status"] == "unverified" and result["status"] == "blocking"
    assert all(row["status"] == "unverified" for row in result["surfaces"].values())
    assert not (tmp_path/"missing.sqlite3").exists()


def test_partial_inventory_cannot_prove_an_absent_held_entity(tmp_path):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    observed.pop("record_totals")
    result = acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))
    assert result["status"] == "unverified"
    assert "absence_inventory_incomplete:article" in {gap["code"] for gap in result["gaps"]}
    observed = _observation(target)
    observed.pop("corpus_document_count")
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "unverified"


@pytest.mark.parametrize("endpoint,expected", [
    ("https://user:secret@localhost:8000/api/registry/articles/good?token=SECRET", "https://localhost:8000/api/registry/articles/good"),
    ("http://[::1]:8000/api/registry/articles/good", "http://[::1]:8000/api/registry/articles/good"),
    ("/private/corpus/generation.json", "local-surface-sha256:" + _hash("/private/corpus/generation.json")),
])
def test_sanitized_observation_location_preserves_service_port_and_hides_private_paths(tmp_path, endpoint, expected):
    target = acceptance.freeze_target(_seed(tmp_path))
    capture = _capture(tmp_path, _observation(target))
    capture["endpoint"] = endpoint
    result = acceptance.check_surface(target, "display_api", capture)
    assert result["status"] == "fixture_match"
    assert result["observed"]["endpoint"] == expected


def test_default_inventory_never_claims_pending_rows_were_published(tmp_path):
    from test_verified_publication import _database
    from climate_registry.publication import stage_entities
    database = _database(tmp_path)
    with sqlite3.connect(database) as db:
        stage_entities(db)
    target = acceptance.freeze_target(database)
    publication = target["publication"]
    assert publication["status"] == "unverified" and publication["mode"] == "inventory"
    assert publication["coverage"]["selected_count"] == 0
    assert publication["coverage"]["unpublished_count"] == len(target["entities"]) > 0
    assert all(row["disposition"] == "inventory" and row["publication_state"] == "unpublished"
        and not row["selected_for_acceptance"] and row["source_fact_acceptance"] == "not_published" for row in target["entities"])


def test_default_inventory_separates_pending_and_unselected_from_exact_acceptance(tmp_path):
    database = _seed(tmp_path)
    with sqlite3.connect(database) as db:
        snapshot = snapshot_entity(db, "article", "good")
        snapshot["derived_display"] = {"categories": ["Transition Risk"]}
        stage_snapshot(db, snapshot)
    inventory = acceptance.freeze_target(database)
    assert inventory["publication"]["status"] == "unverified"
    assert inventory["publication"]["coverage"]["pending_candidate_count"] >= 1
    assert _entry(inventory)["publication_state"] == "published" and _entry(inventory)["pending_candidate"]
    target = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": _entry(inventory)["published_candidate_sha256"]}])
    assert target["publication"]["status"] == "pass" and target["publication"]["mode"] == "exact_selection"
    assert target["publication"]["coverage"]["selected_count"] == 1
    assert any(row["entity_id"] == "unchecked" for row in target["publication"]["coverage"]["unselected"])


@pytest.mark.parametrize("change", ["missing_citations", "wrong_citation", "empty_current_hits", "empty_excerpt"])
def test_accessible_chat_content_mismatches_fail_but_unqueryable_stays_unknown(tmp_path, change):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    query = observed["queries"][0]
    if change == "missing_citations": query.pop("citations")
    elif change == "wrong_citation": query["citations"][0]["document_id"] = "old-document"
    elif change == "empty_current_hits": query["hits"] = []
    else: query["hits"][0]["excerpt"] = ""
    assert acceptance.check_surface(target, "chat", _capture(tmp_path, observed))["status"] == "fail"
    query["status"] = "unqueryable"
    assert acceptance.check_surface(target, "chat", _capture(tmp_path, observed))["status"] == "unverified"
    observed["queries"] = []
    assert acceptance.check_surface(target, "chat", _capture(tmp_path, observed))["status"] == "unverified"


@pytest.mark.parametrize("path,metadata,expected", [
    ("wiki/article-other.md", {}, {"entity_kind": "article", "entity_id": "other"}),
    ("wiki/registry-meetings.md", {"entity_kind": "meeting", "entity_id": "actual-event"}, {"entity_kind": "meeting", "entity_id": "actual-event"}),
    ("wiki/registry-source-observation-occurrence-7.md", {}, {"entity_kind": None, "entity_id": None, "occurrence_id": "occurrence-7"}),
])
def test_rag_collection_never_stamps_requested_identity_onto_unrelated_hit(path, metadata, expected):
    from types import SimpleNamespace
    document = SimpleNamespace(path=path, file=Path(path).name, markdown="# Actual other document")
    chunk = SimpleNamespace(path=path, markdown="Actual other document", date_metadata=metadata)
    kb = SimpleNamespace(documents=[document], public_registry_revision="observed-revision",
        search=lambda query: [SimpleNamespace(chunk=chunk)])
    request = {"entity_kind": "article", "entity_id": "requested-good", "query": "climate risk"}
    observed = acceptance.observe_rag(kb, [request])
    hit = observed["queries"][0]["hits"][0]
    assert observed["queries"][0]["target"] == {"entity_kind": "article", "entity_id": "requested-good"}
    assert all(hit[key] == value for key, value in expected.items())
    assert hit["entity_id"] != "requested-good"


def test_existing_registry_module_is_the_only_acceptance_cli(tmp_path):
    import subprocess
    import sys
    database = _seed(tmp_path)
    report = tmp_path/"cli-report.json"
    result = subprocess.run([sys.executable, "-m", "climate_registry", "accept-publication", "--database", str(database),
        "--report", str(report)], capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "blocking" and payload["registry_publication_status"] == "unverified"
    assert payload["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
    assert json.loads(report.read_text())["command"] == "python -m climate_registry accept-publication"
    assert not hasattr(acceptance, "main")


@pytest.mark.parametrize("change", ["prepared", "wrong_candidate", "wrong_content"])
def test_observed_wrong_activation_or_existing_mapping_fails_missing_stays_unverified(tmp_path, change):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    if change == "prepared": observed["activation"]["state"] = "prepared"
    elif change == "wrong_candidate": observed["activation"]["mappings"][0]["candidate_sha256"] = "0" * 64
    else: observed["activation"]["mappings"][0]["facts_sha256"] = "0" * 64
    result = acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))
    assert result["status"] == "fail", result
    if change == "prepared": observed["activation"].pop("state")
    elif change == "wrong_candidate": observed["activation"]["mappings"][0].pop("candidate_sha256")
    else: observed["activation"]["mappings"][0].pop("facts_sha256")
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "unverified"


@pytest.mark.parametrize("kind", ["pdf_article", "pdf_meeting"])
def test_unknown_pdf_or_dates_hit_identity_requires_unique_observed_page_and_candidate(tmp_path, kind):
    if kind == "pdf_article":
        target = acceptance.freeze_target(_seed(tmp_path, source="pdf"))
    else:
        from test_verified_publication import _database, _pdf_pair, _check, _approve_all
        database = _database(tmp_path)
        candidate = _pdf_pair(database)
        _check(database, tmp_path, kind="meetings", ids={"target-occ"}, candidate=candidate)
        _approve_all(database)
        target = acceptance.freeze_target(database)
    observed = _observation(target)
    query = next(row for row in observed["queries"] if row["target"]["entity_kind"] == kind)
    hit = query["hits"][0]
    sha = hit.pop("candidate_sha256")
    hit.update(entity_kind=None, entity_id=None)
    result = acceptance.check_surface(target, "rag", _capture(tmp_path, observed))
    assert result["status"] == "unverified", result
    assert "retrieved_identity_unverified" in {gap["code"] for gap in result["gaps"]}
    hit["candidate_sha256"] = sha
    result = acceptance.check_surface(target, "rag", _capture(tmp_path, observed))
    assert result["status"] == ("fixture_match" if kind == "pdf_article" else "unverified"), result
    hit["candidate_sha256"] = "0" * 64
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "fail"


def test_unknown_hit_with_observed_old_page_content_still_fails(tmp_path):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    hit = observed["queries"][0]["hits"][0]
    hit.update(entity_kind=None, entity_id=None, candidate_sha256=None)
    observed["documents"][hit["document_id"]]["markdown"] = "# Old page content"
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed))["status"] == "fail"


@pytest.mark.parametrize("surface", ["rag", "chat"])
def test_unchanged_current_page_excerpt_cannot_verify_substantive_update(tmp_path, monkeypatch, surface):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    query = observed["queries"][0]
    unchanged = "# Title good"
    assert unchanged in next(iter(target["pages"].values()))
    query["hits"][0]["excerpt"] = unchanged
    query["citations"][0]["excerpt"] = unchanged
    query["answer"] = unchanged
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == "fail", result
    gaps = [gap for gap in result["gaps"] if gap["code"] == "approved_content_coverage_missing"]
    assert any(set(gap["requirements"]) == {"current_content", "change_note"} for gap in gaps)


@pytest.mark.parametrize("answer", [
    "Flood losses have climbed to 20 billion. The flood-loss estimate has risen from 10 billion to 20 billion.",
    "The revised estimate is $20 billion, double the earlier $10 billion [1].",
])
def test_faithful_synthesized_paraphrase_uses_current_citations_without_copying_excerpt(tmp_path, monkeypatch, answer):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    query = observed["queries"][0]
    query["answer"] = answer
    assert query["hits"][0]["excerpt"] not in answer
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == "fixture_match", result
    assert result["content_coverage"][0]["answered"] == ["change_note", "current_content"]


@pytest.mark.parametrize("answer", [
    "Climate risk remains important for insurers.",
    "We cannot verify that flood losses have increased to 20 billion. We cannot verify that the flood-loss estimate increased from 10 billion to 20 billion.",
    "Flood losses have not increased to 20 billion. The flood-loss estimate increased from 10 billion to 20 billion.",
    "Flood losses increased to 10 billion. The flood-loss estimate increased from 20 billion to 10 billion.",
    "The revised estimate is $10 billion, double the earlier $20 billion [1].",
])
def test_generic_negated_or_reversed_answer_cannot_borrow_a_correct_current_citation(tmp_path, monkeypatch, answer):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    observed["queries"][0]["answer"] = answer
    assert acceptance.check_surface(target, "chat", _capture(tmp_path, observed))["status"] == "fail"


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("field,value", [
    ("date", "2026-10-02"), ("date_kind", "publication_date"),
    ("content_date", "2026-10-02"), ("content_date_basis", "publication_date"),
    ("content_date_precision", "month"), ("content_date_authority", "operation_time"),
    ("content_version_id", "body-a"), ("published_candidate_sha256", "0" * 64),
])
def test_actual_retrieval_date_or_version_metadata_cannot_hide_behind_current_page(tmp_path, monkeypatch, surface, field, value):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    hit = observed["queries"][0]["hits"][0]
    if field in {"date", "date_kind"}: hit[field] = value
    else: hit["date_metadata"][field] = value
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == "fail", result
    assert any(gap["code"] == "retrieval_date_metadata_differs" and field in gap["fields"] for gap in result["gaps"])


@pytest.mark.parametrize("surface", ["rag", "chat"])
def test_missing_actual_retrieval_metadata_remains_unverified(tmp_path, monkeypatch, surface):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    hit = observed["queries"][0]["hits"][0]
    for field in ("date", "date_kind", "date_metadata"): hit.pop(field)
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == "unverified", result
    assert "retrieval_date_metadata_missing" in {gap["code"] for gap in result["gaps"]}


def test_actual_chat_source_date_metadata_is_independent_from_correct_rag_metadata(tmp_path, monkeypatch):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    citation = observed["queries"][0]["citations"][0]
    citation["date_metadata"]["content_date_basis"] = "publication_date"
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == "fail" and "citation_date_metadata_differs" in {gap["code"] for gap in result["gaps"]}
    for field in ("date", "date_kind", "date_metadata"): citation.pop(field)
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == "unverified" and "citation_date_metadata_missing" in {gap["code"] for gap in result["gaps"]}


def test_rag_collector_preserves_actual_chunk_date_and_all_source_metadata():
    from types import SimpleNamespace
    metadata = {"published_candidate_sha256": "a" * 64, "content_date": "2026-10-02", "content_date_basis": "publication_date",
        "content_date_precision": "month", "content_date_authority": "source", "content_version_id": "body-a"}
    chunk = SimpleNamespace(path="wiki/article-good.md", markdown="Actual old metadata", date="2026-10-02", date_metadata=metadata)
    kb = SimpleNamespace(documents=[SimpleNamespace(path=chunk.path, file="article-good.md", markdown=chunk.markdown)],
        public_registry_revision="observed", search=lambda query: [SimpleNamespace(chunk=chunk)])
    observed = acceptance.observe_rag(kb, [{"entity_kind": "article", "entity_id": "good", "query": "current update"}])
    hit = observed["queries"][0]["hits"][0]
    assert hit["date"] == "2026-10-02" and hit["date_metadata"] == metadata
    assert hit["date_kind"] == "publication_date"


def test_exact_linked_pdf_selection_binds_canonical_serving_without_fabricating_pdf_approval(tmp_path):
    from test_verified_publication import _reader
    database = _seed(tmp_path, source="linked")
    pdf = _reader(database, tmp_path).pdf_article("pdf-good")
    sha = pdf["published_candidate_sha256"]
    target = acceptance.freeze_target(database, [{"entity_kind": "pdf_article", "entity_id": "pdf-good",
        "candidate_sha256": sha, "candidate_basis": "canonical_serving"}])
    assert target["publication"]["status"] == "pass", target["publication"]
    item = target["entities"][0]
    assert item["published_candidate_sha256"] == sha == item["serving_candidate_sha256"]
    assert item["publication_entity"] == item["serving_entity"] == ["article", "good"]
    assert item["original_publication_candidate_sha256"] is None and item["original_receipt_references"] == []
    assert item["serving_receipt_references"] and item["occurrence_ownership"] == {"occurrence": "good"}
    assert item["pages"] == ["article-good.md"] and "registry-source-observation-occurrence.md" not in target["pages"]
    observed = _observation(target)
    for surface in acceptance.SURFACES:
        assert acceptance.check_surface(target, surface, _capture(tmp_path, observed))["status"] == "fixture_match"
    observed["records"][0]["payload"]["core_article_id"] = "wrong-owner"
    assert acceptance.check_surface(target, "display_api", _capture(tmp_path, observed))["status"] == "fail"


def test_absorbed_pdf_keeps_original_candidate_and_receipt_distinct_from_serving_core(tmp_path):
    from climate_registry.display import refresh_display
    from verified_fixtures import seed_verified_articles
    database = _seed(tmp_path, source="same_url")
    original = _entry(acceptance.freeze_target(database), "pdf-good", "pdf_article")
    sha = original["published_candidate_sha256"]
    with sqlite3.connect(database) as db:
        db.execute("UPDATE pdf_intake_articles SET core_article_id='good',confirmation_basis='exact_url_eligible_detail' WHERE article_id='pdf-good'")
        seed_verified_articles(db, occurrence_ids={"core:good", "occurrence"})
        snapshot = snapshot_entity(db, "article", "good")
        core_sha = stage_snapshot(db, snapshot)
        _approve(db, core_sha, {"basis": "isolated exact approved occurrence owner"}, status="accepted_legacy")
        refresh_display(db)
    target = acceptance.freeze_target(database, [{"entity_kind": "pdf_article", "entity_id": "pdf-good", "candidate_sha256": sha}])
    item = target["entities"][0]
    assert target["publication"]["status"] == "pass", target["publication"]
    assert item["original_publication_candidate_sha256"] == item["published_candidate_sha256"] == sha != core_sha
    assert item["serving_candidate_sha256"] == core_sha
    assert item["original_receipt_references"] == original["receipt_references"]
    assert item["serving_receipt_references"] != item["original_receipt_references"]


def test_round2_unknown_held_identity_cannot_complete_an_exact_approved_subset(tmp_path):
    database = _seed(tmp_path)
    current = _entry(acceptance.freeze_target(database))
    selection = [{"entity_kind": "article", "entity_id": "good", "candidate_sha256": current["published_candidate_sha256"]},
        {"entity_kind": "article", "entity_id": "typo-not-in-registry", "disposition": "held", "baseline_candidate_sha256": None}]
    target = acceptance.freeze_target(database, selection)
    assert target["publication"]["status"] != "pass", target["publication"]


def _round2_article_date_relation(tmp_path):
    from test_identity_relations import _seed as identity_seed, _manifest, _ingest as ingest_identity, _approve as approve_identity
    from test_verified_publication import _pdf_pair, _check, _approve_all, _reader
    from climate_registry.identity import _body, _scope
    from climate_registry.publication import _public_article_dto
    database = identity_seed(tmp_path)
    body = "Title good. Summary good. Same climate report landing and download. Conference 2027 announcement analysis."
    with sqlite3.connect(database) as db:
        sha = _hash(body)
        db.execute("INSERT INTO article_content_versions VALUES('body-good','good',?,?,?,'text/html',NULL,'fixture','v1','2026-10-01T00:00:00Z')", (sha, body, sha))
        db.execute("UPDATE articles SET current_content_version_id='body-good' WHERE article_id='good'")
    event = _pdf_pair(database)
    _check(database, tmp_path, ids={"core:good"}, body=body)
    _check(database, tmp_path, kind="meetings", ids={"target-occ"}, candidate=event)
    _approve_all(database)
    manifest = _manifest(database, [("pdf_meeting", "target")])
    manifest["disposition"] = "article_linked_to_dates"
    manifest["relations"] = [{"article_body": _body(manifest["plan"]["participants"][0]["snapshot"]),
        "event": _scope(manifest["plan"]["participants"][1]), "evidence_ids": ["semantic-proof"]}]
    staged = ingest_identity(database, tmp_path, manifest)
    approve_identity(database, tmp_path, staged)
    actual = _public_article_dto(_reader(database, tmp_path).article("good"))
    assert actual["publisher"] and actual["article_event_relations"][0]["article_body"]["content_version_id"] == "body-good"
    target = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": actual["published_candidate_sha256"]}])
    return target, actual


@pytest.mark.parametrize("surface", ["display_api", "wiki_export"])
@pytest.mark.parametrize("change", ["none", "publisher_missing", "publisher_wrong", "relation_missing", "relation_body", "relation_event", "relation_facts"])
def test_round2_native_publisher_and_complete_body_bound_relation_are_compared(tmp_path, surface, change):
    target, actual = _round2_article_date_relation(tmp_path)
    observed = _observation(acceptance.freeze_target(target["_database"]))
    observed["records"][0]["payload"] = deepcopy(actual)
    payload = observed["records"][0]["payload"]
    if change == "publisher_missing": payload.pop("publisher")
    elif change == "publisher_wrong": payload["publisher"] = "Wrong current publisher"
    elif change == "relation_missing": payload.pop("article_event_relations")
    elif change == "relation_body": payload["article_event_relations"][0]["article_body"]["content_version_id"] = "body-old"
    elif change == "relation_event": payload["article_event_relations"][0]["event"]["entity_id"] = "wrong-event"
    elif change == "relation_facts": payload["article_event_relations"][0]["facts"]["start_date"] = "2099-01-01"
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == ("fixture_match" if change == "none" else "fail"), result


def _round2_qualified_update(tmp_path, monkeypatch):
    from test_article_content_dates import _bundle_snapshot
    from test_enrichment_contract import _insert_body, CONTENT_SCOPE
    database, _ = _published_a(tmp_path)
    packet = _bundle_snapshot()
    summary = "The flood loss estimate remains uncertain at 20 billion."
    note = "The flood loss estimate increased from 10 billion to 20 billion but remains unconfirmed."
    body = "Flood losses reached 20 billion. " + summary + " " + note + " Updated: 16 October 2026"
    bundle = packet["derived_display"]["content_update"]
    bundle.update(summary=summary, summary_sha256=_hash(summary), body_sha256=_hash(body), change_note=note)
    with sqlite3.connect(database) as db:
        _insert_body(db, "body-b", body, "2026-10-16T01:00:00Z")
        snapshot = snapshot_entity(db, "article", "good")
        snapshot["derived_display"] = {"summary": summary, "content_update": bundle}
        stage_snapshot(db, snapshot, enrichment_scope=CONTENT_SCOPE)
    _native_contract_review(database, tmp_path, monkeypatch)
    return acceptance.freeze_target(database)


@pytest.mark.parametrize("answer,expected", [
    ("The revised estimate is $20 billion, double the earlier $10 billion [1].", "fail"),
    ("The flood loss estimate remains uncertain at 20 billion. The flood loss estimate increased from 10 billion to 20 billion but remains unconfirmed.", "fixture_match"),
    ("Flood losses are now estimated at 20 billion, up from 10 billion, but the estimate remains uncertain and unconfirmed.", "fixture_match"),
])
def test_round2_quantitative_paraphrase_preserves_approved_qualifications(tmp_path, monkeypatch, answer, expected):
    target = _round2_qualified_update(tmp_path, monkeypatch)
    observed = _observation(target)
    observed["queries"][0]["answer"] = answer
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == expected, result


@pytest.mark.parametrize("answer,expected", [
    ("Flood losses are now estimated at 20 billion, up from 10 billion.", "fixture_match"),
    ("Flood losses are now estimated at 10 billion, up from 20 billion.", "fail"),
    ("Flood losses are not now estimated at 20 billion, up from 10 billion.", "fail"),
    ("The revised estimate is $20 billion, double the earlier $10 billion [1].", "fixture_match"),
    ("Climate change remains important for the economy.", "fail"),
])
def test_round2_supported_numeric_transition_does_not_require_the_approved_token_phrase(tmp_path, monkeypatch, answer, expected):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    observed["queries"][0]["answer"] = answer
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == expected, result


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("page_state,expected", [
    ("current", "fixture_match"), ("contaminated", "fail"), ("missing", "unverified"),
    ("partial", "unverified"), ("history_only", "unverified"), ("current_with_history", "fixture_match"),
])
def test_round3_unhit_shared_dates_page_is_independently_checked(tmp_path, surface, page_state, expected):
    from test_verified_publication import _pdf_pair
    from verified_fixtures import seed_verified_pdf_meetings
    from climate_registry.publication import stage_entities
    from climate_registry.display import refresh_display
    database = _seed(tmp_path)
    _pdf_pair(database, verified_source=True)
    with sqlite3.connect(database) as db:
        seed_verified_pdf_meetings(db)
        for candidate in stage_entities(db, entities={("pdf_meeting", "target"), ("pdf_meeting", "source")}):
            identity = db.execute("SELECT entity_id FROM registry_candidates WHERE candidate_sha256=?", (candidate,)).fetchone()[0]
            if identity == "target":
                _approve(db, candidate, {"basis": "isolated approved Dates fixture"}, status="accepted_legacy")
        refresh_display(db)
        held = json.loads(db.execute("SELECT item_json FROM pdf_intake_calendar_items WHERE event_id='source'").fetchone()[0])
    current = _entry(acceptance.freeze_target(database))
    target = acceptance.freeze_target(database, [
        {"entity_kind": "article", "entity_id": "good", "candidate_sha256": current["published_candidate_sha256"]},
        {"entity_kind": "pdf_meeting", "entity_id": "source", "disposition": "held", "baseline_candidate_sha256": None},
    ])
    page = "registry-meetings.md"
    assert target["publication"]["status"] == "pass" and page in target["pages"] and not target["absent_pages"]
    assert not _entry(target, "source", "pdf_meeting")["present"]
    observed = _observation(target)
    assert all(hit["entity_kind"] == "article" for query in observed["queries"] for hit in query["hits"])
    contaminated = target["pages"][page] + "\n## Held observation\n" + held["occurrence_id"] + "\n" + held["summary"]
    if page_state != "missing":
        document = {"page": page, "markdown": contaminated if page_state in {"contaminated", "history_only"} else target["pages"][page]}
        if page_state == "history_only": document["role"] = "history"
        if page_state == "partial": document.update(markdown=target["pages"][page][:60], complete=False)
        observed["documents"]["corpus/dates-current-or-history"] = document
    if page_state == "current_with_history":
        observed["documents"]["history/dates-older"] = {"page": page, "markdown": contaminated, "role": "history"}
    observed["corpus_document_count"] = len(observed["documents"])
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == expected, result


@pytest.mark.parametrize("surface", ["display_api", "wiki_export"])
@pytest.mark.parametrize("list_state,expected", [
    ("current", "fixture_match"), ("reversed", "fail"), ("partial_order", "unverified"),
    ("missing_totals", "unverified"), ("partial_records", "unverified"),
])
def test_round3_single_selected_update_keeps_full_public_sort_context(tmp_path, monkeypatch, surface, list_state, expected):
    from verified_fixtures import seed_verified_articles
    from climate_registry.publication import stage_entities
    from climate_registry.display import refresh_display
    database, _, candidate = _approved_update(tmp_path, monkeypatch)
    with sqlite3.connect(database) as db:
        seed_verified_articles(db, occurrence_ids={"core:unchecked"})
        for sha in stage_entities(db, entities={("article", "unchecked")}):
            _approve(db, sha, {"basis": "isolated unrelated published article"}, status="accepted_legacy")
        refresh_display(db)
    full = acceptance.freeze_target(database)
    assert full["article_order"] == [["article", "good"], ["article", "unchecked"]]
    assert _entry(full)["facts"]["content_date"] == "2026-10-16" and not _entry(full, "unchecked")["facts"]["content_date"]
    target = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "good", "candidate_sha256": candidate}])
    assert target["article_order"] == [["article", "good"]] and len(target["entities"]) == 1
    observed = _observation(full)
    if list_state == "reversed": observed["article_order"] = list(reversed(observed["article_order"]))
    elif list_state == "partial_order": observed["article_order"] = target["article_order"]
    elif list_state == "missing_totals": observed.pop("record_totals")
    elif list_state == "partial_records": observed["records"] = [row for row in observed["records"] if row["entity_id"] != "unchecked"]
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == expected, result


@pytest.mark.parametrize("framing,expected", [
    ("{claim}.", "fixture_match"),
    ("The current report states that {claim}.", "fixture_match"),
    ("It is incorrect to say that {claim}.", "fail"),
    ("The claim that {claim} is incorrect.", "fail"),
    ("There is insufficient evidence to conclude that {claim}.", "fail"),
    ("There is a lack of reliable evidence that {claim}.", "fail"),
    ("The assertion that {claim} is unsupported.", "fail"),
    ("It is possible that {claim}.", "fail"),
    ("Reports merely allege that {claim}.", "fail"),
    ("It is inaccurate to report that {claim}.", "fail"),
    ("{claim}. This statement is incorrect.", "fail"),
])
def test_round4_answer_must_assert_the_approved_proposition(tmp_path, monkeypatch, framing, expected):
    database, _, _ = _approved_update(tmp_path, monkeypatch)
    target = acceptance.freeze_target(database)
    observed = _observation(target)
    requirements = _entry(target)["query_requirements"]
    observed["queries"][0]["answer"] = " ".join(framing.format(claim=row["text"].rstrip(".")) for row in requirements)
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == expected, result


def _round4_dates_target(tmp_path, source, precision="day"):
    from climate_registry.publication import stage_entities
    from climate_registry.display import refresh_display
    from verified_fixtures import seed_verified_native_meetings, seed_verified_pdf_meetings
    start, end, literal = ("2027-06-10", "2027-06-12", "June 10–12, 2027") if precision == "day" else ("2027-06", None, "June 2027")
    if source == "native":
        from test_issue136_meetings import _database as meeting_database, _candidate
        from climate_monitor.meetings import process_batch
        name = "World Climate Summit 2027"
        body = f"{name} meets {literal} in New York. Example hosts it. {name} registration closes May 1, 2027. Register https://example.com/register. Climate risk agenda."
        database = meeting_database(tmp_path, [body])
        candidate = _candidate(start_date=start, end_date=end, date_precision=precision, raw_time_text=literal,
            date_evidence=literal, deadline_evidence=f"{name} registration closes May 1, 2027")
        result = process_batch(database, "batch", prompt_text="source evidence", prompt_version="v1", provider="fixture", model="fixture",
            extractor=lambda request: {"events": [candidate]})
        assert result["status"] == "succeeded"
        kind = "meeting"
        with sqlite3.connect(database) as db:
            seed_verified_native_meetings(db)
            identity = db.execute("SELECT event_id FROM climate_events").fetchone()[0]
    else:
        from test_verified_publication import _database, DOC
        database = _database(tmp_path)
        kind, identity = "pdf_meeting", "target"
        with sqlite3.connect(database) as db:
            item = {"event_id": identity, "occurrence_id": "target-occ", "name": "IAIS Annual Conference 2027", "kind": "event",
                "start_date": start, "end_date": end, "raw_date": literal, "date_precision": precision,
                "deadline_date": "2027-05-01", "deadline_type": "registration", "summary": "Registration closes May 1, 2027.",
                "page": 9, "source_document_sha256": DOC, "source_urls": ["https://example.org/target"]}
            db.execute("INSERT INTO pdf_intake_calendar_items VALUES(?,?,?,?,?,'event',?,?,?,?,?,?,NULL,?)",
                (item["occurrence_id"], identity, DOC, 9, item["name"], literal, precision, start, end, item["summary"], "c" * 64, json.dumps(item)))
            seed_verified_pdf_meetings(db)
    with sqlite3.connect(database) as db:
        for sha in stage_entities(db, entities={(kind, identity)}):
            _approve(db, sha, {"basis": "isolated approved event date facts"}, status="accepted_legacy")
        refresh_display(db)
    current = _entry(acceptance.freeze_target(database), identity, kind)
    target = acceptance.freeze_target(database, [{"entity_kind": kind, "entity_id": identity,
        "candidate_sha256": current["published_candidate_sha256"]}])
    assert target["publication"]["status"] == "pass" and current["facts"]["deadline_date"] == "2027-05-01"
    return target


@pytest.mark.parametrize("source", ["native", "pdf"])
@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("change,expected", [
    ("current", "fixture_match"), ("natural", "fixture_match"), ("text_only", "fixture_match"), ("name_only", "unverified"),
    ("hit_missing_deadline", "unverified"), ("hit_start", "fail"), ("hit_end", "fail"), ("hit_deadline", "fail"),
    ("hit_precision", "fail"), ("citation_missing_dates", "unverified"), ("citation_deadline", "fail"),
    ("answer_no_interval", "unverified"), ("answer_no_deadline", "unverified"),
    ("answer_interval", "fail"), ("answer_deadline", "fail"), ("answer_denied", "fail"), ("hit_basis", "fail"),
])
def test_round4_dates_require_actual_interval_and_deadline(tmp_path, source, surface, change, expected):
    target = _round4_dates_target(tmp_path, source)
    entity = next(row for row in target["entities"] if row["present"])
    facts = entity["facts"]
    observed = _observation(target)
    query = observed["queries"][0]
    hit, citation = query["hits"][0], query["citations"][0]
    name = facts["name"]
    for item in (hit, citation):
        item["date_metadata"].update({field: facts[field] for field in ("start_date", "end_date", "deadline_date", "date_precision", "deadline_type")})
    query["answer"] = f"{name}. Start date: 2027-06-10. End date: 2027-06-12. Deadline: 2027-05-01. Deadline type: registration. Date precision: day."
    if facts.get("summary"): query["answer"] += " " + facts["summary"]
    if change in {"natural", "text_only"}:
        query["answer"] = f"{name} runs from June 10 to June 12, 2027. Registration closes May 1, 2027."
        if change == "text_only":
            for item in (hit, citation): item["date_metadata"] = {}
            assert all("Registration deadline: 2027-05-01" in item["excerpt"] for item in (hit, citation))
    elif change == "name_only":
        for item in (hit, citation): item.update(excerpt=name, date_metadata={})
        query["answer"] = name
    elif change == "hit_missing_deadline":
        for item in (hit, citation): item["excerpt"] = name
        hit["date_metadata"].pop("deadline_date")
    elif change == "hit_basis": hit["date_kind"] = "publication_date"
    elif change.startswith("hit_"):
        field = {"hit_start": "start_date", "hit_end": "end_date", "hit_deadline": "deadline_date", "hit_precision": "date_precision"}[change]
        hit["date_metadata"][field] = "month" if field == "date_precision" else "2027-06-20"
    elif change == "citation_missing_dates":
        if surface == "chat":
            for item in (hit, citation): item["excerpt"] = name
        citation["date_metadata"] = {}
    elif change == "citation_deadline": citation["date_metadata"]["deadline_date"] = "2027-05-20"
    elif change == "answer_no_interval": query["answer"] = f"{name}. Registration closes May 1, 2027."
    elif change == "answer_no_deadline": query["answer"] = f"{name} runs from June 10 to June 12, 2027."
    elif change == "answer_interval": query["answer"] = f"{name} runs from June 20 to June 22, 2027. Registration closes May 1, 2027."
    elif change == "answer_deadline": query["answer"] = f"{name} runs from June 10 to June 12, 2027. Registration closes May 20, 2027."
    elif change == "answer_denied": query["answer"] += " These statements are incorrect."
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    if surface == "rag" and change.startswith(("citation_", "answer_")):
        expected = "fixture_match"  # A RAG result does not validate a Chat answer/citation.
    assert result["status"] == expected, result


@pytest.mark.parametrize("source", ["native", "pdf"])
@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("midpoint", [False, True])
def test_round4_event_month_literal_is_not_a_source_stated_midpoint(tmp_path, source, surface, midpoint):
    target = _round4_dates_target(tmp_path, source, precision="month")
    facts = target["entities"][0]["facts"]
    observed = _observation(target)
    query = observed["queries"][0]
    for item in (query["hits"][0], query["citations"][0]):
        item["date_metadata"].update({field: facts[field] for field in ("start_date", "end_date", "deadline_date", "date_precision", "deadline_type")})
        if midpoint: item["date_metadata"].update(start_date="2027-06-15", date_precision="day")
    query["answer"] = f"{facts['name']} takes place in June 2027. Registration closes May 1, 2027."
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == ("fail" if midpoint else "fixture_match"), result


@pytest.mark.parametrize("source", ["article", "qualified_article", "native_dates", "pdf_dates"])
@pytest.mark.parametrize("withdrawal", ["", " This is false.", " This is untrue."])
def test_round5_correct_claims_cannot_be_withdrawn_by_a_trailing_denial(tmp_path, monkeypatch, source, withdrawal):
    if source == "article":
        database, _, _ = _approved_update(tmp_path, monkeypatch)
        target = acceptance.freeze_target(database)
    elif source == "qualified_article":
        target = _round2_qualified_update(tmp_path, monkeypatch)
    else:
        target = _round4_dates_target(tmp_path, "native" if source == "native_dates" else "pdf")
    observed = _observation(target)
    query = observed["queries"][0]
    if source.endswith("_dates"):
        facts = next(row for row in target["entities"] if row["present"])["facts"]
        for item in (query["hits"][0], query["citations"][0]):
            item["date_metadata"].update({field: facts[field] for field in acceptance.EVENT_DATE_FIELDS})
    query["answer"] = query["answer"].rstrip().rstrip(".") + "." + withdrawal
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == ("fail" if withdrawal else "fixture_match"), result


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("copy_role", ["single", "current", "history"])
def test_round5_current_corpus_page_body_has_one_document_identity(tmp_path, surface, copy_role):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    original_id, original = next(iter(observed["documents"].items()))
    if copy_role != "single":
        duplicate_id = "other-corpus/" + original_id
        assert duplicate_id != original_id
        observed["documents"][duplicate_id] = {**deepcopy(original), "role": copy_role}
    observed["corpus_document_count"] = len(observed["documents"])
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == ("fail" if copy_role == "current" else "fixture_match"), result


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("mode", ["mixed", "unrelated_only", "unobserved_query"])
def test_round6_real_search_unrelated_report_is_not_selected_target_evidence(tmp_path, monkeypatch, surface, mode):
    from agentic_wiki.wiki_agent import WikiKnowledgeBase
    database = _seed(tmp_path)
    current = _entry(acceptance.freeze_target(database))
    target = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": current["published_candidate_sha256"]}])
    wiki, sources = tmp_path/"wiki", tmp_path/"sources"
    wiki.mkdir(); sources.mkdir()
    for page, markdown in target["pages"].items():
        (wiki/page).write_text(markdown, encoding="utf-8")
    (wiki/"2026-10-05.md").write_text("# Climate Monitor 2026-10-05\n\n## Summary\nSummary good from the archived report.\n", encoding="utf-8")
    monkeypatch.delenv("CLIMATE_REGISTRY_DB", raising=False)
    monkeypatch.delenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT", raising=False)
    kb = WikiKnowledgeBase(wiki_dir=wiki, source_dir=sources)
    observed = acceptance.observe_rag(kb, [{"entity_kind": "article", "entity_id": "good", "query": "Summary good"}])
    observed["activation"] = _observation(target)["activation"]  # Fixture activation only; search/content came from the actual KB.
    query = observed["queries"][0]
    report_hits = [hit for hit in query["hits"] if observed["documents"][hit["document_id"]]["page"] == "2026-10-05.md"]
    assert report_hits and any(hit["entity_id"] == "good" for hit in query["hits"])
    assert all(hit["entity_id"] is None and hit["candidate_sha256"] is None for hit in report_hits)
    if mode == "unrelated_only": query["hits"] = report_hits
    query["answer"] = "Summary good"
    query["citations"] = [{key: deepcopy(hit[key]) for key in (
        "document_id", "candidate_sha256", "excerpt", "date", "date_kind", "date_metadata")} for hit in query["hits"]]
    if mode == "unobserved_query": observed["queries"] = []
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == ("fixture_match" if mode == "mixed" else "unverified"), result
    assert all(hit["entity_id"] is None for hit in report_hits)  # Never borrow the overlapping target words as identity.


@pytest.mark.parametrize("source", ["native", "pdf"])
@pytest.mark.parametrize("mode,expected", [
    ("combined", "fixture_match"), ("split", "fixture_match"), ("complete_then_partial", "fixture_match"),
    ("missing_deadline", "unverified"), ("conflict_then_complete", "fail"), ("missing_citation_dates", "unverified"),
    ("conflicting_citation_dates", "fail"), ("wrong_current_candidate", "fail"),
])
def test_round6_event_answer_date_fields_aggregate_only_after_valid_query_evidence(tmp_path, source, mode, expected):
    target = _round4_dates_target(tmp_path, source)
    facts = target["entities"][0]["facts"]
    observed = _observation(target)
    original = observed["queries"][0]
    for item in (original["hits"][0], original["citations"][0]):
        item["date_metadata"].update({field: facts[field] for field in acceptance.EVENT_DATE_FIELDS})
    interval = f"{facts['name']} runs from June 10 to June 12, 2027."
    deadline = f"{facts['name']}. Registration closes May 1, 2027."
    first, second = deepcopy(original), deepcopy(original)
    first.update(query="What is the approved event interval?", answer=interval)
    second.update(query="What is the approved registration deadline?", answer=deadline)
    combined = deepcopy(original)
    combined["answer"] = interval + " Registration closes May 1, 2027."
    observed["queries"] = [first, second]
    if mode == "combined": observed["queries"] = [combined]
    elif mode == "complete_then_partial": observed["queries"] = [combined, first]
    elif mode == "missing_deadline": observed["queries"] = [first]
    elif mode == "conflict_then_complete":
        first["answer"] = interval + " Registration closes May 20, 2027."
        observed["queries"] = [first, combined]
    elif mode == "missing_citation_dates":
        for item in (second["hits"][0], second["citations"][0]): item["excerpt"] = facts["name"]
        second["citations"][0]["date_metadata"] = {}
    elif mode == "conflicting_citation_dates": second["citations"][0]["date_metadata"]["deadline_date"] = "2027-05-20"
    elif mode == "wrong_current_candidate": second["hits"][0]["candidate_sha256"] = "0" * 64
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == expected, result
    if expected == "fixture_match":
        assert not any(gap["code"] == "chat_event_date_facts_missing" for gap in result["gaps"])
    if mode == "missing_deadline":
        missing = next(gap for gap in result["gaps"] if gap["code"] == "chat_event_date_facts_missing")
        assert set(missing["fields"]) == {"deadline_date", "deadline_type"}
    if mode == "conflict_then_complete":
        assert any(gap["code"] == "chat_event_date_facts_differs" for gap in result["gaps"])


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("copy_kind", ["single", "current_copy", "history_copy", "unrelated"])
def test_round7_selected_body_is_unique_across_current_page_names(tmp_path, surface, copy_kind):
    target = acceptance.freeze_target(_seed(tmp_path))
    observed = _observation(target)
    original = next(iter(observed["documents"].values()))
    if copy_kind != "single":
        observed["documents"]["corpus/article-legacy.md"] = {
            "page": "article-legacy.md", "markdown": "# A distinct unrelated body\n" if copy_kind == "unrelated" else original["markdown"],
            "role": "history" if copy_kind == "history_copy" else "current"}
    observed["corpus_document_count"] = len(observed["documents"])
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == ("fail" if copy_kind == "current_copy" else "fixture_match"), result


@pytest.mark.parametrize("actual", ["unknown", "omitted", "concrete_precision", "concrete_interval"])
def test_round7_unknown_interval_precision_is_optional_matching_evidence(actual):
    facts = {"event_id": "deadline-event", "name": "Climate Consultation Deadline", "date_precision": "unknown",
        "start_date": None, "end_date": None, "deadline_date": "2027-05-01", "deadline_type": "consultation"}
    metadata = {field: facts[field] for field in acceptance.EVENT_DATE_FIELDS}
    if actual == "omitted": metadata.pop("date_precision")
    elif actual == "concrete_precision": metadata["date_precision"] = "day"
    elif actual == "concrete_interval": metadata["start_date"] = "2027-05-01"
    missing, mismatched = acceptance._event_date_evidence(facts, {"date_metadata": metadata,
        "excerpt": "Deadline: 2027-05-01\nDeadline type: consultation"})
    assert not missing
    assert bool(mismatched) == actual.startswith("concrete"), (missing, mismatched)


def _round7_native_deadline_target(tmp_path):
    from test_issue136_meetings import _database as meeting_database, _candidate
    from climate_monitor.meetings import process_batch
    from climate_registry.publication import stage_entities
    from climate_registry.display import refresh_display
    from verified_fixtures import seed_verified_native_meetings
    body = "Example opens World Climate Summit 2027. Registration closes May 1, 2027. Climate risk agenda."
    database = meeting_database(tmp_path, [body])
    candidate = _candidate(event_type="deadline", date_precision="unknown", start_date=None, end_date=None,
        raw_time_text=None, date_evidence=None, location=None, online_url=None, deadline_evidence="May 1, 2027")
    result = process_batch(database, "batch", prompt_text="source evidence", prompt_version="v1", provider="fixture", model="fixture",
        extractor=lambda request: {"events": [candidate]})
    assert result["status"] == "succeeded"
    with sqlite3.connect(database) as db:
        seed_verified_native_meetings(db)
        identity = db.execute("SELECT event_id FROM climate_events").fetchone()[0]
        for sha in stage_entities(db, entities={("meeting", identity)}):
            _approve(db, sha, {"basis": "isolated native deadline-only fixture"}, status="accepted_legacy")
        refresh_display(db)
    current = _entry(acceptance.freeze_target(database), identity, "meeting")
    return acceptance.freeze_target(database, [{"entity_kind": "meeting", "entity_id": identity,
        "candidate_sha256": current["published_candidate_sha256"]}])


@pytest.mark.parametrize("surface", ["rag", "chat"])
@pytest.mark.parametrize("change,expected", [("matching", "fixture_match"), ("precision", "fail"), ("interval", "fail"),
    ("wrong_deadline", "fail"), ("missing_deadline", "unverified")])
def test_round7_native_deadline_only_unknown_interval_keeps_precise_deadline_checks(tmp_path, surface, change, expected):
    target = _round7_native_deadline_target(tmp_path)
    entity = target["entities"][0]; facts = entity["facts"]
    assert facts["date_precision"] == "unknown" and facts["start_date"] is None and facts["end_date"] is None
    assert not any(row.get("field") == "date_precision" for row in entity["query_requirements"])
    observed = _observation(target); query = observed["queries"][0]
    for item in (query["hits"][0], query["citations"][0]):
        item["date_metadata"].update({field: facts[field] for field in acceptance.EVENT_DATE_FIELDS})
    query["answer"] = f"{facts['name']}. Deadline: 2027-05-01. Deadline type: registration."
    metadata = query["hits"][0]["date_metadata"]
    if change == "precision": metadata["date_precision"] = "day"
    elif change == "interval": metadata["start_date"] = "2027-05-01"
    elif change == "wrong_deadline": metadata["deadline_date"] = "2027-05-20"
    elif change == "missing_deadline":
        for item in (query["hits"][0], query["citations"][0]): item.update(excerpt=facts["name"], date_metadata={"date_precision": "unknown"})
    result = acceptance.check_surface(target, surface, _capture(tmp_path, observed))
    assert result["status"] == expected, result


@pytest.mark.parametrize("corpus", ["wiki", "source"])
@pytest.mark.parametrize("mode", ["faithful", "approved_uncertainty", "denied", "unsupported_qualification", "unmatched_source_title"])
def test_round7_actual_offline_brief_framing_preserves_approved_claim_stance(tmp_path, monkeypatch, corpus, mode):
    from agentic_wiki.wiki_agent import AgenticWikiResponder, WikiChunk, SearchHit
    if mode == "approved_uncertainty": target = _round2_qualified_update(tmp_path, monkeypatch)
    else:
        database, _, _ = _approved_update(tmp_path, monkeypatch)
        target = acceptance.freeze_target(database)
    observed = _observation(target); query = observed["queries"][0]
    original = deepcopy(query["hits"][0]); title = _entry(target)["facts"]["title"]
    title = "Unmatched source title" if mode == "unmatched_source_title" else title
    rendered_hits, actual_hits, citations = [], [], []
    for index, requirement in enumerate(_entry(target)["query_requirements"]):
        text = requirement["text"]
        assert text in target["pages"]["article-good.md"]
        rendered_text = "It is possible that " + text if mode == "unsupported_qualification" else text
        chunk = WikiChunk(id=str(index), title=title, path=original["document_id"], heading="Approved content", type="article",
            date=original["date"], text=rendered_text, markdown=text, links=[], corpus=corpus, date_metadata=deepcopy(original["date_metadata"]))
        rendered_hits.append(SearchHit(chunk=chunk, score=1.0, reason="current fixture source"))
        actual_hits.append({**deepcopy(original), "excerpt": text})
        citations.append({key: deepcopy(actual_hits[-1][key]) for key in (
            "document_id", "candidate_sha256", "excerpt", "date", "date_kind", "date_metadata")})
    responder = object.__new__(AgenticWikiResponder)
    query["answer"] = responder._offline_answer(query["query"], rendered_hits, "en", "brief")
    assert f"- [1] ({'raw source' if corpus == 'source' else 'wiki'}) {title}: " in query["answer"]
    if mode == "denied": query["answer"] += "\nThis is false."
    query["hits"], query["citations"] = actual_hits, citations
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == ("fixture_match" if mode in {"faithful", "approved_uncertainty"} else "fail"), result


def _round8_real_offline_observation(tmp_path, monkeypatch, *, updated=False, raw_source=False):
    from agentic_wiki.wiki_agent import WikiKnowledgeBase, AgenticWikiResponder
    if updated: database, _, _ = _approved_update(tmp_path, monkeypatch)
    else: database = _seed(tmp_path)
    current = _entry(acceptance.freeze_target(database))
    target = acceptance.freeze_target(database, [{"entity_kind": "article", "entity_id": "good",
        "candidate_sha256": current["published_candidate_sha256"]}])
    wiki, sources = tmp_path/"wiki", tmp_path/"sources"
    wiki.mkdir(); sources.mkdir()
    for page, markdown in target["pages"].items(): (wiki/page).write_text(markdown, encoding="utf-8")
    if raw_source:
        (sources/"archive-notes.md").write_text("# Archive notes\n\n## Summary\nSummary good from an unrelated retained raw source.\n", encoding="utf-8")
    monkeypatch.delenv("CLIMATE_REGISTRY_DB", raising=False)
    monkeypatch.delenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT", raising=False)
    kb = WikiKnowledgeBase(wiki_dir=wiki, source_dir=sources)
    question = "Flood losses 20 billion" if updated else "Summary good"
    hits = kb.search(question)
    observed = acceptance.observe_rag(kb, [{"entity_kind": "article", "entity_id": "good", "query": question}])
    query = observed["queries"][0]
    assert [(hit["document_id"], hit["excerpt"]) for hit in query["hits"]] == [(hit.chunk.path, hit.chunk.markdown) for hit in hits]
    current_hits = [hit for hit in hits if hit.chunk.path in observed["documents"] and observed["documents"][hit.chunk.path]["page"] == "article-good.md"]
    assert current_hits and all(hit.chunk.title == "article-good" for hit in current_hits)
    assert target["pages"]["article-good.md"].startswith("# Title good\n")
    if raw_source: assert any(hit.chunk.corpus == "source" for hit in hits)
    observed["activation"] = _observation(target)["activation"]  # Fixture activation; every source/hit/answer is from actual local interfaces.
    responder = object.__new__(AgenticWikiResponder)
    query["answer"] = responder._offline_answer(question, hits, "en", "brief")
    query["citations"] = [{"index": index + 1, **{key: deepcopy(hit[key]) for key in (
        "document_id", "candidate_sha256", "excerpt", "date", "date_kind", "date_metadata")}} for index, hit in enumerate(query["hits"])]
    assert "(wiki) article-good:" in query["answer"]
    if raw_source: assert "(raw source)" in query["answer"]
    return target, observed


@pytest.mark.parametrize("raw_source", [False, True])
@pytest.mark.parametrize("mode", ["native", "unframed", "denied", "qualified", "unmatched_title", "other_bullet_only",
    "wrong_index", "wrong_citation", "wrong_version"])
def test_round8_real_kb_offline_brief_credits_only_its_current_source_claim(tmp_path, monkeypatch, raw_source, mode):
    target, observed = _round8_real_offline_observation(tmp_path, monkeypatch, raw_source=raw_source)
    assert acceptance.check_surface(target, "rag", _capture(tmp_path, observed, name="rag-control"))["status"] == "fixture_match"
    query = observed["queries"][0]; summary = _entry(target)["facts"]["summary"]
    if mode == "unframed": query["answer"] = summary
    elif mode == "denied": query["answer"] += "\nThis is false."
    elif mode == "qualified": query["answer"] = query["answer"].replace(summary, "It is possible that " + summary)
    elif mode == "unmatched_title": query["answer"] = query["answer"].replace("(wiki) article-good:", "(wiki) Unmatched-title:")
    elif mode == "other_bullet_only":
        import re
        query["answer"] = re.sub(r"(?m)^- \[\d+\] \(wiki\)[^\n]*(?:\n|$)", "", query["answer"])
        if raw_source: assert summary in query["answer"]  # A different raw-source bullet cannot stand in for the current Wiki hit.
    elif mode == "wrong_index":
        import re
        query["answer"] = re.sub(r"(?m)^- \[\d+\] \(wiki\)", "- [999] (wiki)", query["answer"])
    elif mode == "wrong_citation":
        for citation in query["citations"]:
            if citation["document_id"] in observed["documents"]: citation["candidate_sha256"] = "0" * 64
    elif mode == "wrong_version":
        for hit in query["hits"]:
            if hit["document_id"] in observed["documents"]: hit["candidate_sha256"] = "0" * 64
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    assert result["status"] == ("fixture_match" if mode in {"native", "unframed"} else "fail"), result
    if mode in {"native", "unframed"}: assert result["content_coverage"][0]["answered"] == ["current_content"]


def test_native_article_brief_exempts_only_the_identical_approved_preview(tmp_path, monkeypatch):
    target, observed = _round8_real_offline_observation(tmp_path, monkeypatch, raw_source=True)
    query, = observed["queries"]
    answer = query["answer"]
    source = next(citation for citation in query["citations"] if citation["document_id"].endswith("/article-good.md"))
    assert acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="verified-brief"))["status"] == "fixture_match"

    query["answer"] = answer + f"\n\nThe report was revised on December 1, 2027. [{source['index']}]"
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="appended-claim"))
    assert any(gap["code"] == "chat_publication_date_subject_unverified" for gap in result["gaps"]), result

    query["answer"] = answer.replace("(wiki) article-good:", "(wiki) article-good: Last revised on December 1, 2027.")
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed, name="altered-brief"))
    assert result["status"] != "fixture_match", result


def test_round8_real_updated_brief_credits_visible_summary_without_inventing_truncated_note(tmp_path, monkeypatch):
    target, observed = _round8_real_offline_observation(tmp_path, monkeypatch, updated=True)
    assert _entry(target)["facts"]["content_date"] == "2026-10-16"
    rag = acceptance.check_surface(target, "rag", _capture(tmp_path, observed, name="updated-rag"))
    assert rag["status"] == "fixture_match", rag
    query = observed["queries"][0]
    summary, note = (_entry(target)["facts"]["content_update"][field] for field in ("summary", "change_note"))
    assert summary in query["answer"] and note not in query["answer"]
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, observed))
    coverage = result["content_coverage"][0]["answered"]
    assert "current_content" in coverage, result
    assert "change_note" not in coverage and result["status"] == "fail", result
    assert any(gap["code"] == "approved_content_coverage_missing" and gap["coverage"] == "answered"
        and gap["requirements"] == ["change_note"] for gap in result["gaps"])
