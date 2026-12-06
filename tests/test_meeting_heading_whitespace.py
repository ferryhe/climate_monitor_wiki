from copy import deepcopy

from climate_registry.acceptance import _event_date_evidence
from climate_registry.wiki import _render_registry_meetings


def test_multiline_meeting_heading_preserves_source_and_event_date_acceptance(tmp_path):
    name = ("the thirtysecond session of the Conference of the Parties, the twenty-second session of the Conference\r\n"
            "of the Parties serving as the meeting of the Parties to the Kyoto Protocol and the ninth session\r\n"
            "of the Conference of the Parties serving as the meeting of the Parties to the Paris Agreement")
    source_date = ("6.\r\nAccepts with appreciation the offer to host the sessions\r\n"
                   "in Addis Ababa from Monday, 8 November, to Friday, 19 November 2027;")
    record = {"name": name, "origin": "pdf_import", "verification_status": "verified",
              "raw_date": source_date, "start_date": "2027-11-08", "end_date": "2027-11-19",
              "date_precision": "day", "event_id": "test-event", "pdf_observations": [],
              "owner_agent_verification": {"public_fields": {"name": name, "raw_date": source_date,
                  "start_date": "2027-11-08", "end_date": "2027-11-19", "date_precision": "day"}}}
    before = deepcopy(record)
    page = _render_registry_meetings([record])
    assert "## " + " ".join(name.split()) + "\n" in page
    assert "Date(s): 2027-11-08 to 2027-11-19\n" in page
    assert source_date.replace("\r\n", "\n") in page and record == before
    assert "\r" not in page
    path = tmp_path / "registry-meetings.md"
    path.write_text(page, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == page
    assert _event_date_evidence(record, {"excerpt": page}) == ([], [])

    unapproved_interval = deepcopy(record)
    unapproved_interval.update(start_date="2028-01-02", end_date="2028-01-03")
    unapproved_interval["owner_agent_verification"]["public_fields"] = {"name": name, "raw_date": source_date}
    unapproved_page = _render_registry_meetings([unapproved_interval])
    assert source_date.replace("\r\n", "\n") in unapproved_page
    assert "Date(s):" not in unapproved_page and "2028-01" not in unapproved_page

    other = deepcopy(record)
    other.update(name="Other conference", start_date="2027-10-01", end_date="2027-10-02",
                 raw_date="Other source")
    both = _render_registry_meetings([record, other])
    assert _event_date_evidence(record, {"excerpt": both}) == ([], [])
    chat_name = " ".join(name.split())
    assert _event_date_evidence(record, {"excerpt": chat_name + " runs from November 8–19, 2027."}) == ([], [])
    missing, mismatched = _event_date_evidence(record, {
        "excerpt": "## " + chat_name + "\nNo dates.\n\n" + _render_registry_meetings([other])})
    assert set(missing) == {"start_date", "end_date", "date_precision"} and not mismatched
    missing, mismatched = _event_date_evidence(record, {
        "excerpt": "Another conference runs from November 8–19, 2027."})
    assert set(missing) == {"start_date", "end_date", "date_precision"} and not mismatched

    unchecked = deepcopy(record)
    unchecked["verification_status"] = "unchecked"
    assert "Date(s):" not in _render_registry_meetings([unchecked])


def test_approved_multiline_meeting_matches_writer_snapshot_and_rag(tmp_path):
    from agentic_wiki.wiki_agent import WikiKnowledgeBase
    from climate_registry import acceptance
    from climate_registry.owner_checks import approve_owner_check
    from climate_registry.pdf_pipeline import _approved_pdf_scope
    from climate_registry.publication import public_wiki_pages, public_wiki_snapshot
    from climate_registry.read_api import RegistryReader
    from climate_registry.wiki import render_runtime_registry
    from test_owner_checks import _ingest, _manifest, _review
    from test_publication_acceptance import _capture, _observation
    from test_verified_publication import _database, _pdf_pair

    database = _database(tmp_path)
    _pdf_pair(database)
    name = "Thirty-second conference\r\nof the Parties"
    literal = "8 November, to Friday, 19 November 2027"
    source_date = "Dates as decided:\r\n" + literal
    fields = {"name": name, "raw_date": source_date, "start_date": "2027-11-08",
              "end_date": "2027-11-19", "date_precision": "day", "location": "Addis Ababa"}
    body = name + "\n" + source_date + "\nAddis Ababa"
    manifest = _manifest(database, kind="pdf_meeting", identity="target", occurrence="target-occ",
                         fields=fields, body=body)
    for field in ("start_date", "end_date", "date_precision"):
        manifest["observations"][0]["field_evidence"][field]["excerpt"] = literal
    staged = _ingest(database, tmp_path, manifest)
    approve_owner_check(database, _review(database, tmp_path, staged["candidate_sha256"]),
                        lifecycle_root=tmp_path / "runs", queue_dir=tmp_path / "queue",
                        backup_dir=tmp_path / "backups", apply=True)

    row, = RegistryReader(database, repository_root=tmp_path / "app").meetings_all(base_date="2026-12-01")
    assert row["name"] == name and row["raw_date"] == source_date
    wiki_dir, source_dir = tmp_path / "runtime", tmp_path / "sources"
    source_dir.mkdir()
    snapshot, revision = public_wiki_snapshot(database, wiki_dir=wiki_dir)
    pdf_ids, calendar_ids = _approved_pdf_scope(database, repository_root=tmp_path / "app")
    rendered = render_runtime_registry(wiki_dir, web_database=database, pdf_database=database,
        manifest={"pdf_occurrence_ids": sorted(pdf_ids), "pdf_calendar_occurrence_ids": sorted(calendar_ids)},
        fresh_generation=True)
    page = "registry-meetings.md"
    direct = public_wiki_pages(database, page=page)[page]
    assert rendered[page] == snapshot[page] == direct
    assert "\r" not in direct and "## Thirty-second conference of the Parties\n" in direct
    assert source_date.replace("\r\n", "\n") in direct
    kb = WikiKnowledgeBase(wiki_dir, source_dir, approved_registry_snapshot=database,
                           prepared_wiki_snapshot=(rendered, revision))
    observed = acceptance.observe_rag(kb, [{"entity_kind": "pdf_meeting", "entity_id": "target",
                                            "query": "When is the conference in Addis Ababa?"}])
    hit, = [hit for hit in observed["queries"][0]["hits"] if hit["document_id"].endswith(page)]
    target = acceptance.freeze_target(database, [{"entity_kind": "pdf_meeting", "entity_id": "target",
                                                   "disposition": "approved",
                                                   "candidate_sha256": staged["candidate_sha256"]}])
    assert observed["documents"][hit["document_id"]]["markdown"] == target["pages"][page]
    assert hit["excerpt"] in target["pages"][page]
    assert _event_date_evidence(row, hit) == ([], [])
    result = acceptance.check_surface(target, "rag", _capture(tmp_path, observed))
    assert not {"corpus_current_page_differs", "query_current_version_differs"} & {
        gap["code"] for gap in result["gaps"]}
    chat = _observation(target)
    chat["queries"][0]["answer"] = " ".join(name.split()) + " runs from November 8–19, 2027."
    result = acceptance.check_surface(target, "chat", _capture(tmp_path, chat))
    assert result["status"] == "fixture_match", result
