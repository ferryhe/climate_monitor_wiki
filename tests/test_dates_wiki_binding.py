from copy import deepcopy
from hashlib import sha256

from agentic_wiki.wiki_agent import AgenticWikiResponder, WikiKnowledgeBase
from climate_registry import acceptance
from climate_registry.meeting_sections import DATES_WIKI_PAGE, meeting_wiki_sections
from climate_registry.owner_checks import approve_owner_check
from climate_registry.pdf_pipeline import _approved_pdf_scope
from climate_registry.publication import public_wiki_pages, public_wiki_snapshot
from climate_registry.wiki import render_runtime_registry
from test_owner_checks import _ingest, _manifest, _review
from test_publication_acceptance import _capture, _observation
from test_verified_publication import _database, _pdf_pair


def _approve_dates(database, tmp_path, identity, fields, body):
    manifest = _manifest(database, kind="pdf_meeting", identity=identity,
        occurrence=identity + "-occ", fields=fields, body=body)
    for field in ("start_date", "end_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][field]["excerpt"] = fields["raw_date"]
    staged = _ingest(database, tmp_path, manifest)
    sha = staged["candidate_sha256"]
    approve_owner_check(database, _review(database, tmp_path, sha), lifecycle_root=tmp_path / "runs",
        queue_dir=tmp_path / "queue", backup_dir=tmp_path / "backups", apply=True)
    return sha


def test_dates_publication_search_and_chat_bind_the_actual_current_section(tmp_path, monkeypatch):
    for key in ("CLIMATE_REGISTRY_DB", "CLIMATE_REGISTRY_STATIC_SNAPSHOT", "CLIMATE_CHAT_PROVIDER",
                "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    database = _database(tmp_path)
    _pdf_pair(database, verified_source=True)
    literal = "10–12 June 2027"
    dates = {"raw_date": literal, "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    names = {"target": "Arctic flood consultation", "source": "Coastal adaptation symposium on "
        + "regional flood adaptation and resilience in coastal communities and ports " * 4 + "in 2027"}
    shas = {key: _approve_dates(database, tmp_path, key, {"name": name, **dates}, f"{name}\n{literal}")
        for key, name in names.items()}
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    sources.mkdir()
    frozen_pages, revision = public_wiki_snapshot(database, wiki_dir=wiki)
    articles, dates = _approved_pdf_scope(database, repository_root=tmp_path / "app")
    pages = render_runtime_registry(wiki, web_database=database, pdf_database=database, fresh_generation=True,
        manifest={"pdf_occurrence_ids": sorted(articles), "pdf_calendar_occurrence_ids": sorted(dates)})
    assert pages[DATES_WIKI_PAGE] == frozen_pages[DATES_WIKI_PAGE] == public_wiki_pages(database, page=DATES_WIKI_PAGE)[DATES_WIKI_PAGE]
    sections = {meta["entity_id"]: body for _, body, meta in meeting_wiki_sections(pages[DATES_WIKI_PAGE])}
    assert len(sections) == 2 and all(names[key] in text for key, text in sections.items())
    responder = AgenticWikiResponder(wiki, sources, approved_registry_snapshot=database,
        prepared_wiki_snapshot=(pages, revision))
    kb = responder.kb
    requests = [{"entity_kind": "pdf_meeting", "entity_id": key, "query": "When is " + name + "?"}
        for key, name in names.items()]
    target = acceptance.freeze_target(database, [
        {**{key: request[key] for key in ("entity_kind", "entity_id")}, "candidate_sha256": shas[request["entity_id"]]}
        for request in requests])
    observed = acceptance.observe_rag(kb, requests)
    # The actual loaded corpus is observed here. Only the activation inputs come from the fixture contract.
    observed["activation"] = _observation(target)["activation"]
    for request, query in zip(requests, observed["queries"]):
        key = request["entity_id"]
        hit = next(hit for hit in query["hits"] if hit["entity_id"] == key)
        assert hit["candidate_sha256"] == shas[key] and hit["excerpt"] == sections[key]
        assert shas[key] not in hit["excerpt"]
        answer = responder.answer(request["query"])
        citation = next(source for source in answer["sources"] if source.get("entity_id") == key)
        assert citation["published_candidate_sha256"] == shas[key]
        assert citation["excerpt"] == sections[key] and citation["document_id"] == hit["document_id"]
        query.update(answer=answer["text"], citations=[citation], hits=[{**hit, "index": citation["index"]}])

    for surface in ("rag", "chat"):
        result = acceptance.check_surface(target, surface, _capture(tmp_path, observed, name=surface))
        assert result["status"] == "fixture_match", (surface, result["gaps"])

    brief = deepcopy(observed)
    answer = responder.answer(requests[1]["query"], answer_mode="brief")
    assert "10–12 June 2027" in answer["text"] and answer["text"].count(names["source"]) == 1
    query = brief["queries"][1]
    citation = next(source for source in answer["sources"] if source.get("entity_id") == "source")
    query.update(answer=answer["text"], citations=[citation], hits=[{**query["hits"][0], "index": citation["index"]}])
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, brief, name="brief-chat"))
    assert result["status"] == "fixture_match", result["gaps"]

    indexed = deepcopy(observed)
    query = indexed["queries"][0]
    index = query["hits"][0]["index"]
    other = index + 1
    claim = f"{names['target']} runs from June 10–12, 2027"
    named_date = f"{names['target']}\nDate(s): 2027-06-10 to 2027-06-12"
    for supported in (f"{claim} [{index}].", f"{claim}. [{index}, {other}]", f"{claim}. [{other}][{index}]",
            f"{named_date}。 [{index}]", f"{named_date} [{index}]。", f"{claim} [{index}，{other}]。",
            f"{names['target']}\nStart date: June 10, 2027 [{index}]\nEnd date: June 12, 2027 [{index}]",
            f"{index}. **{names['target']}** [{index}]\nDate(s): June 10–12, 2027\n\n{other}. **Another event** [{other}]",
            f"{index}. **{names['target']}** [{index}]\nDate(s): June 10–12, 2027 [{index}]. More details [{other}].",
            f"{index}. **{names['target']}** [{index}]\n   - **Start date:** June 10, 2027 [{index}].\n"
            f"   - **End date:** June 12, 2027 [{index}].",
            f"{names['target']}\n* **Start date:** June 10, 2027 [{index}]\n+ **End date:** June 12, 2027 [{index}]"):
        query["answer"] = supported
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, indexed, name="model-answer"))
        assert result["status"] == "fixture_match", result["gaps"]
    for wrong in (f"{claim}. [{other}] The other event is also upcoming. [{index}]",
            f"{claim}. A nearby but different event is upcoming. [{index}]",
            f"{named_date}\nDifferent event provides context [{index}].",
            f"{named_date}。不同事项提供背景 [{index}]。",
            f"{names['target']} is upcoming [{index}]. Different event\nDate(s): 2027-06-10 to 2027-06-12 [{index}].",
            f"{index}. **{names['target']}** [{index}]\nDifferent event\nDate(s): 2027-06-10 to 2027-06-12 [{other}].",
            f"{index}. **{names['target']}** [{index}]\nDate(s): June 10–12, 2027 [{other}]. More details [{index}].",
            f"{index}. **{names['target']}** [{index}]\nStart date: June 10, 2027 [{index}].\n"
            f"End date: June 12, 2027 [{other}]. More details [{index}].",
            f"{index}. **{names['target']}** [{index}]\n   - **Start date:** June 10, 2027 [{index}].\n"
            f"   - **End date:** June 12, 2027 [{other}]. More details [{index}]."):
        query["answer"] = wrong
        result = acceptance.check_surface(target, "chat", _capture(tmp_path, indexed, name="unlinked-model-answer"))
        assert any(gap["code"] == "chat_event_date_facts_missing" and gap["entity"] == ["pdf_meeting", "target"]
            for gap in result["gaps"]), result

    query["hits"][0].pop("index")
    query["answer"] = f"{claim}. [{other}]"
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, indexed, name="wrong-source-without-hit-index"))
    assert any(gap["code"] == "chat_event_date_facts_missing" for gap in result["gaps"])
    query["hits"][0]["index"] = other
    query["answer"] = f"{claim}. [{index}]"
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, indexed, name="different-search-rank"))
    assert result["status"] == "fixture_match", result["gaps"]
    query["citations"][0].pop("index")
    result = acceptance.check_surface(target, "chat",
        _capture(tmp_path, indexed, name="missing-actual-citation-index", kind="captured"))
    assert result["status"] == "unverified" and any(gap["code"] == "chat_current_citation_index_unverified"
        for gap in result["gaps"])

    from agentic_wiki.chat_evidence import EvidenceTurn
    focused = EvidenceTurn(responder.chat_evidence, "Show the full source", None, [],
        answer_mode="detailed", context_path=None)
    focused.source_only = False
    discovered = focused.search_knowledge(requests[0]["query"], target="wiki")
    first = next(entry for entry in discovered if entry["source"]["evidence_id"] == "dates:" + shas["target"])
    assert not focused.sources and "excerpt" not in first["source"]
    read = focused.get_source_details(first["source"]["evidence_id"])
    assert read["source"]["excerpt"] == sections["target"]
    assert names["source"] not in read["text"] and read["source"]["published_candidate_sha256"] == shas["target"]

    neighbor = deepcopy(observed)
    # Both meetings have the same dates. A real quote from the wrong section still fails.
    neighbor["queries"][0]["hits"][0]["excerpt"] = sections["source"]
    neighbor["queries"][0]["citations"][0]["excerpt"] = sections["source"]
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, neighbor, name="neighbor"))
    assert result["status"] == "fail" and any(gap["code"] == "retrieved_current_text_missing" for gap in result["gaps"])

    old_pages = {**pages, DATES_WIKI_PAGE: "\n".join(line for line in pages[DATES_WIKI_PAGE].splitlines()
        if not line.startswith("<!-- registry-meeting-v1")) + "\n"}
    old = WikiKnowledgeBase(wiki, sources, approved_registry_snapshot=database, prepared_wiki_snapshot=(old_pages, revision))
    assert not any(hit.chunk.date_metadata for hit in old.search(requests[0]["query"]) if hit.chunk.path.endswith(DATES_WIKI_PAGE))


def test_dates_unapproved_overlay_and_reserved_source_lines_cannot_supply_identity(tmp_path, monkeypatch):
    from climate_registry.wiki import _render_registry_meetings

    monkeypatch.delenv("CLIMATE_REGISTRY_DB", raising=False)
    sha = "a" * 64
    fake = "<!-- registry-meeting-v1 pdf_meeting injected " + "b" * 64 + " -->"
    event = {"origin": "pdf_import", "name": "Test event", "event_id": "trusted", "raw_date": "June 2027",
        "record_reference": {"entity_kind": "pdf_meeting", "entity_id": "trusted", "candidate_sha256": sha},
        "summary": "Source summary\n## Fake section\n" + fake}
    page = _render_registry_meetings([event])
    _, body, reference = meeting_wiki_sections(page)[0]
    assert reference["entity_id"] == "trusted" and "## Fake section" in body and fake not in body
    assert len(meeting_wiki_sections(page)) == 1
    assert all(not meta for _, _, meta in meeting_wiki_sections(_render_registry_meetings([event, event])))
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    (wiki / DATES_WIKI_PAGE).write_text(page, encoding="utf-8")
    kb = WikiKnowledgeBase(wiki, sources)
    assert all(not chunk.date_metadata for chunk in kb.chunks)


def test_dates_same_title_preserves_both_approved_events_in_search_and_chat(tmp_path, monkeypatch):
    for key in ("CLIMATE_REGISTRY_DB", "CLIMATE_REGISTRY_STATIC_SNAPSHOT", "CLIMATE_CHAT_PROVIDER",
                "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    database = _database(tmp_path)
    _pdf_pair(database, verified_source=True)
    name = "Annual Arctic Flood Resilience Forum"
    for identity, month, literal in (("target", "06", "10–12 June 2027"), ("source", "09", "10–12 September 2027")):
        fields = {"name": name, "raw_date": literal, "start_date": f"2027-{month}-10",
            "end_date": f"2027-{month}-12", "date_precision": "day"}
        _approve_dates(database, tmp_path, identity, fields, f"{name}\\n{literal}")
    responder = AgenticWikiResponder(tmp_path / "wiki", tmp_path / "sources", approved_registry_snapshot=database,
        prepared_wiki_snapshot=public_wiki_snapshot(database))
    question = f"Compare both dates for the {name}, June and September 2027"
    hits = [hit for hit in responder.kb.search(question) if hit.chunk.heading == name]
    assert {hit.chunk.date_metadata["entity_id"] for hit in hits} == {"source", "target"}
    answer = responder.answer(question, answer_mode="brief")
    assert {source["entity_id"] for source in answer["sources"] if source.get("entity_id")} == {"source", "target"}
    assert all(month + " 2027" in answer["text"] for month in ("June", "September"))

    controlled = responder.answer(f"Compare both meeting dates for the {name}, June and September 2027", answer_mode="brief")
    assert controlled["text"].startswith("### Approved source evidence")
    citations = {source["entity_id"]: source for source in controlled["sources"] if source.get("entity_id")}
    selected = {"entity_kind": "pdf_meeting", "entity_id": "target"}
    frozen = acceptance.freeze_target(database, [{**selected,
        "candidate_sha256": citations["target"]["published_candidate_sha256"]}])
    observed = acceptance.observe_rag(responder.kb, [{**selected, "query": question}])
    observed["activation"] = _observation(frozen)["activation"]
    query, = observed["queries"]
    current = next(hit for hit in query["hits"] if hit.get("entity_id") == "target")
    query.update(answer=controlled["text"], citations=list(citations.values()), hits=[current])
    result = acceptance.check_surface(frozen, "chat", _capture(tmp_path, observed, name="same-name-peer"))
    assert result["status"] == "fixture_match", result["gaps"]

    query["citations"] = [citations["target"], {**citations["source"],
        "published_candidate_sha256": citations["target"]["published_candidate_sha256"]}]
    wrong = acceptance.check_surface(frozen, "chat", _capture(tmp_path, observed, name="same-name-wrong-peer"))
    assert wrong["status"] != "fixture_match"


def test_context_dates_page_must_match_one_complete_current_capture():
    dates = "# Meetings and key dates\n\n## Annual forum\nDate(s): 2027-06-10\n"
    target = {"meeting_context_page_sha256": sha256(dates.encode()).hexdigest()}
    document = {"page": DATES_WIKI_PAGE, "role": "current", "complete": True, "markdown": dates}

    assert acceptance._captured_dates_context(target, {"dates": document}) == dates
    assert not acceptance._captured_dates_context(target, {"dates": document, "copy": dict(document)})
    for invalid in ({"role": "history"}, {"complete": False}, {"markdown": dates.replace("06-10", "06-11")}):
        assert not acceptance._captured_dates_context(target, {"dates": {**document, **invalid}})
