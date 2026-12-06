import pytest
import json

from fastapi.testclient import TestClient
import api_server
from agentic_wiki.wiki_agent import WikiKnowledgeBase
from test_chat_evidence import identity_model, owner


@pytest.mark.parametrize("select_old", [False, True])
@pytest.mark.parametrize("with_versions", [True, False])
def test_actual_chat_binds_layer_body_url_and_version(tmp_path, monkeypatch, select_old, with_versions):
    base = tmp_path / "base"
    active = tmp_path / "active"
    for folder in (base, active):
        folder.mkdir()
    name = "article-climate-risk.md"

    def write_layer(folder, date, precision, literal, version, candidate, source, finding):
        metadata = {
            "content_date": date,
            "content_date_basis": "publication_date",
            "content_date_precision": precision,
            "content_date_evidence": {"text": literal, "source_date_precision": precision, "source_url": source},
            "content_version_id": version,
            "published_candidate_sha256": candidate,
        }
        if not with_versions:
            metadata.pop("content_version_id")
            metadata.pop("published_candidate_sha256")
        markdown = (
            ("# Historical flood report\n\n" if folder == base else "# Current drought report\n\n")
            + f"Canonical article: [original publisher]({source})\n"
            f"Publication date: {literal}\n"
            f"Content date metadata: {json.dumps(metadata)}\n"
            + (f"Registry content version: {version}\n\n" if with_versions else "\n")
            + f"## Findings\n\n{finding}\n"
        )
        (folder / name).write_text(markdown, encoding="utf-8")

    old_source = "https://example.org/reports/old"
    current_source = "https://example.org/reports/current"
    old_finding = "Historical flood findings report weak river embankment."
    current_finding = "Strong drought infrastructure improved reservoir storage capacity."
    write_layer(base, "2026-07-15", "day", "2026-07-15", "revision-older", "a" * 64, old_source, old_finding)
    write_layer(active, "2026-07-15", "month", "Jul 2026", "revision-current", "b" * 64, current_source, current_finding)

    kb = WikiKnowledgeBase(base, tmp_path / "sources", active)
    chat = owner(tmp_path)
    chat.responder.kb = kb
    monkeypatch.setenv("CLIMATE_CHAT_PROVIDER", "openai")
    identity_model(chat)
    monkeypatch.setattr(api_server, "responder", chat.responder)

    question = ("What did historical flood findings report about weak river embankment?" if select_old else
        "What is the effect of strong drought infrastructure on reservoir storage capacity?")
    expected_source = old_source if select_old else current_source
    expected_title = "Historical flood report" if select_old else "Current drought report"
    forbidden_source = current_source if select_old else old_source
    expected_finding = old_finding if select_old else current_finding
    forbidden_finding = current_finding if select_old else old_finding
    expected_version = ("revision-older" if select_old else "revision-current") if with_versions else None
    expected_candidate = ("a" if select_old else "b") * 64 if with_versions else None
    with TestClient(api_server.app) as http:
        first = http.post("/api/chat", json={"message": question})
        assert first.status_code == 200, first.text
        response = first.json()
        print("FIRST sources:", response["sources"])
        print("FIRST text:", response["text"])
        followup_question = "Tell me more about the first article above."
        second = http.post("/api/chat", json={"messages": [
            {"role": "user", "content": question},
            {"role": "assistant", "content": response["text"], "context": response["context"]},
            {"role": "user", "content": followup_question},
        ]})
        assert second.status_code == 200, second.text
        print("FOLLOWUP sources:", second.json()["sources"])
        print("FOLLOWUP text:", second.json()["text"])

    first_item = next(source for source in response["sources"] if source.get("canonical_url") == expected_source)
    second_item = next(source for source in second.json()["sources"] if source.get("canonical_url") == expected_source)
    assert first_item["evidence_id"] == second_item["evidence_id"] and first_item["index"] == second_item["index"] == 1
    for body in (response, second.json()):
        item = next(source for source in body["sources"] if source.get("canonical_url") == expected_source)
        assert item["date"] == ("2026-07-15" if select_old else "2026-07")
        assert item["content_date_precision"] == ("day" if select_old else "month")
        assert item.get("content_version_id") == expected_version
        assert item.get("published_candidate_sha256") == expected_candidate
        assert item["source_urls"] == [expected_source]
        assert item["document_title"] == expected_title
        assert item["version"] == expected_version
        assert expected_finding in item["snippet"]
        assert forbidden_source not in item["snippet"] and forbidden_finding not in item["snippet"]


def test_changed_cited_layer_is_not_silently_retargeted(tmp_path):
    from agentic_wiki.chat_evidence import EvidenceTurn
    base, active = tmp_path/'base', tmp_path/'active'
    base.mkdir(); active.mkdir()
    name = 'article-climate-risk.md'
    def write(folder, candidate, version, source, finding):
        metadata = {'content_date': '2026-07-15', 'content_date_basis': 'publication_date',
            'content_date_precision': 'month', 'content_date_evidence': {'text': 'Jul 2026', 'source_date_precision': 'month'},
            'content_version_id': version, 'published_candidate_sha256': candidate}
        (folder/name).write_text('# Climate risk report\n\nCanonical article: [source](' + source + ')\n'
            + 'Content date metadata: ' + json.dumps(metadata) + '\nRegistry content version: ' + version
            + '\n\n## Findings\n\n' + finding + '\n', encoding='utf8')
    write(base, 'a'*64, 'old', 'https://example.org/old', 'Old flood evidence.')
    write(active, 'b'*64, 'new', 'https://example.org/new', 'Current drought evidence.')
    kb = WikiKnowledgeBase(base, tmp_path/'sources', active)
    chat = owner(tmp_path)
    chat.responder.kb = kb
    chat.responder.client = object()
    turn = EvidenceTurn(chat, 'Current drought evidence', None, [])
    candidates = turn.search_knowledge('Current drought evidence', target='wiki')
    candidate = next(row for row in candidates if row['source'].get('published_candidate_sha256') == 'b'*64)
    evidence_id = candidate['source']['evidence_id']
    write(active, 'c'*64, 'replacement', 'https://example.org/replacement', 'Replacement drought evidence.')
    kb.reload()
    result = turn.get_source_details(evidence_id)
    assert result['status'] == 'unavailable' and 'changed' in result['reason']
