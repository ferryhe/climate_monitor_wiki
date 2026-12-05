import pytest
import copy
import json
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from fastapi.testclient import TestClient
import api_server
from agentic_wiki.chat_evidence import EvidenceTurn, window
from climate_registry.wiki import _article_date_text
from test_chat_evidence import owner

def month_fixture():
    proof = {"text": "Jul 2026", "source_date_precision": "month", "date_normalization": "month_midpoint"}
    return {"article_id": "pdf-good", "publication_date": "2026-07-15", "publication_date_evidence": proof,
        "content_date": "2026-07-15", "content_date_precision": "month", "content_date_basis": "publication_date",
        "content_date_evidence": proof, "occurrences": [{"publication_date": "2026-07-15", "publication_date_evidence": proof}]}

def test_public_pdf_route_returns_month_not_sort_day(monkeypatch):
    item = month_fixture()
    assert item['publication_date_evidence']['text'] == 'Jul 2026'
    class Stored:
        def article(self, article_id, *, pdf=False):
            assert (article_id, pdf) == ('pdf-good', True)
            return copy.deepcopy(item)
    monkeypatch.setattr(api_server, '_registry_reader', lambda: object())
    monkeypatch.setattr(api_server, 'display_snapshot', lambda _: nullcontext(Stored()))
    response = TestClient(api_server.app).get('/api/registry/pdf-intake/articles/pdf-good')
    assert response.status_code == 200
    result = response.json()
    print('public route', result['publication_date'], result['content_date'], result['occurrences'][0]['publication_date'], result['publication_date_evidence']['text'])
    assert result['publication_date'] == result['content_date'] == result['occurrences'][0]['publication_date'] == '2026-07'

def test_single_date_publication_excludes_unrelated_day(tmp_path):
    item = month_fixture()
    item.update(title='Climate risk report', publication_date='2026-07-15')
    other = dict(item, article_id='not-the-requested-day', title='Climate risk report day source',
        publication_date='2026-07-28', content_date='2026-07-28', content_date_precision='day',
        publication_date_evidence={'source_date_precision':'day', 'text':'28 July 2026'},
        content_date_evidence={'source_date_precision':'day', 'text':'28 July 2026'})
    class Reader:
        def public_snapshot(self, *, direct=False): return nullcontext()
        def knowledge_chronology(self): return {}
        def articles(self, **kwargs): return {'items': [item, other], 'pagination': {'pages': 1}}
        def pdf_articles_all(self): return []
        def article(self, key): return item if key == item['article_id'] else other
    chat = owner(tmp_path)
    chat.reader_factory = Reader
    chat.responder.client = object()
    q = 'Climate reports published on 2026-07-15'
    turn = EvidenceTurn(chat, q, None, [])
    turn.now = datetime(2026, 8, 5, 16, tzinfo=timezone.utc)
    result = turn.search_knowledge(q)
    print('single-date window', [x.date().isoformat() for x in window(q, turn.now, single_publication_date=True)], 'source dates', [x['source'].get('date') for x in result], 'notes', turn.notes)
    assert not result and any('overlapping part of this window' in note for note in turn.notes)

def test_month_content_preserves_distinct_real_publication_day():
    from climate_registry.wiki import public_article_markdown
    day = '2026-07-15'
    exact_day = _article_date_text(day, {'source_date_precision':'day', 'text':'15 July 2026'})
    approximate_month = _article_date_text(day, {'source_date_precision':'month', 'date_normalization':'month_midpoint','text':'Jul 2026'})
    internal = '# Climate risk report\n\nPublication date: ' + exact_day + '\nCurrent content date: Updated: ' + approximate_month
    internal += '\nContent date metadata: ' + json.dumps({'content_date':day, 'content_date_precision':'month', 'content_date_basis':'updated_date', 'content_date_normalization':'month_midpoint'}) + '\n'
    output = public_article_markdown(internal)
    print('same calendar day, different fields:', repr(output))
    assert 'Publication date: 2026-07-15' in output and 'Current content date: Updated: Jul 2026' in output




def test_old_registry_day_layer_does_not_expose_month_sort_metadata(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from types import SimpleNamespace
    month_metadata = {'content_date':'2026-07-15', 'content_date_precision':'month', 'content_date_basis':'publication_date', 'content_date_normalization':'month_midpoint'}
    day_metadata = {'content_date':'2026-06-21', 'content_date_precision':'day', 'content_date_basis':'publication_date'}
    base, active = tmp_path / 'base', tmp_path / 'active'
    base.mkdir()
    active.mkdir()
    file = 'article-climate-risk.md'
    (base / file).write_text('# Climate risk report\n\nPublication date: 2026-06-21\nContent date metadata: ' + json.dumps(day_metadata) + '\n', encoding='utf8')
    (active / file).write_text('# Climate risk report\n\nPublication date: Jul 2026 (normalized to 2026-07-15 for sorting)\nContent sort date: 2026-07-15\nContent date metadata: ' + json.dumps(month_metadata) + '\n', encoding='utf8')
    monkeypatch.setattr(api_server, 'responder', SimpleNamespace(kb=SimpleNamespace(registry_database=None)))
    app = FastAPI()
    static = api_server.WikiStaticFiles(directory=base)
    static.all_directories = [str(active), str(base)]
    app.mount('/wiki', static)
    with TestClient(app) as client:
        response = client.get('/wiki/' + file)
        head = client.head('/wiki/' + file)
    assert head.status_code == 200 and not head.content and int(head.headers['content-length']) == len(response.content)
    from agentic_wiki.wiki_agent import WikiKnowledgeBase
    kb = WikiKnowledgeBase(base, tmp_path / 'sources', active)
    text = '\n'.join([doc.markdown for doc in kb.documents] + [chunk.text for chunk in kb.chunks])
    assert '2026-07-15' not in text and '2026-06-21' in text
    print('layered Wiki', response.status_code, repr(response.text))
    assert response.status_code == 200 and '## Activated intake projection' in response.text
    assert 'Content sort date: 2026-07-15' not in response.text
    assert '"content_date": "2026-07-15"' not in response.text and 'Publication date: 2026-06-21' in response.text


def test_http_keeps_distinct_exact_publication_and_monthly_update():
    from api_server import _http_article_dates
    source = {"publication_date": "2026-07-15", "publication_date_evidence": {"source_date_precision": "day", "text": "15 July 2026"},
        "updated_date": "2026-07-15", "updated_date_evidence": {"source_date_precision": "month", "text": "Jul 2026"},
        "content_date": "2026-07-15", "content_date_precision": "month", "content_date_basis": "updated_date",
        "occurrences": [{"publication_date": "2026-07-15", "publication_date_evidence": {"source_date_precision": "day", "text": "15 July 2026"}}]}
    out = _http_article_dates(source)
    assert out["publication_date"] == out["occurrences"][0]["publication_date"] == "2026-07-15"
    assert out["updated_date"] == out["content_date"] == "2026-07"
    assert source["content_date"] == "2026-07-15"


def test_legacy_wiki_normalizes_publication_only_when_same_field_is_proven_monthly():
    from climate_registry.wiki import public_article_markdown
    metadata = {"content_date": "2026-07-15", "content_date_precision": "month", "content_date_basis": "publication_date",
        "content_date_evidence": {"source_date_precision": "month", "text": "Jul 2026"}}
    raw = "Publication date: 2026-07-15\nContent date metadata: " + json.dumps(metadata)
    assert "Publication date: Jul 2026" in public_article_markdown(raw)
    metadata["content_date_basis"] = "updated_date"
    raw = "Publication date: 2026-07-15\nContent date metadata: " + json.dumps(metadata)
    assert "Publication date: 2026-07-15" in public_article_markdown(raw)


@pytest.mark.parametrize("word,date,expected", [("since", "2026-07-15", True), ("after", "2026-07-28", False), ("since", "2026-07-28", True), ("on", "2026-07-15", False)])
def test_single_publication_date_respects_range_words(tmp_path, word, date, expected):
    from contextlib import nullcontext
    item = {"article_id": "day", "title": "Climate risk report", "summary": "Climate risk findings.", "source": "Fixture", "canonical_url": "https://example.org/climate-risk",
        "publication_date": "2026-07-28", "content_date": "2026-07-28", "content_date_precision": "day",
        "content_date_basis": "publication_date", "publication_date_evidence": {"source_date_precision": "day", "text": "28 July 2026"}}
    class Reader:
        def public_snapshot(self, *, direct=False): return nullcontext()
        def knowledge_chronology(self): return {}
        def articles(self, **kwargs): return {"items": [item], "pagination": {"pages": 1}}
        def pdf_articles_all(self): return []
        def article(self, key): return item
    chat = owner(tmp_path)
    chat.reader_factory = Reader
    chat.responder.client = object()
    turn = EvidenceTurn(chat, f"Climate reports published {word} {date}", None, [])
    turn.now = datetime(2026, 8, 5, 16, tzinfo=timezone.utc)
    result = turn.search_knowledge(turn.question)
    assert bool(result) is expected, turn.notes
    if result: assert result[0]["source"]["date"] == "2026-07-28"
