from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
import json

from fastapi.testclient import TestClient
from fastapi import FastAPI
import api_server
from agentic_wiki.wiki_agent import WikiKnowledgeBase
from test_chat_evidence import owner


def test_two_explicit_comparators(tmp_path, monkeypatch):
    rows = {}
    for day in ('14', '15', '16'):
        date = f'2026-07-{day}'
        rows[day] = {'article_id': day, 'title': 'Climate reports', 'summary': 'Climate risk findings', 'canonical_url': f'https://example.org/{day}', 'source': 'Fixture',
                     'publication_date': date, 'content_date': date, 'content_date_basis': 'publication_date', 'content_date_precision': 'day', 'publication_date_evidence': {'source_date_precision': 'day', 'text': date}}
    rows['month'] = {'article_id': 'month', 'title': 'Climate reports', 'summary': 'Climate risk findings', 'canonical_url': 'https://example.org/month', 'source': 'Fixture',
        'publication_date': '2026-07-15', 'content_date': '2026-07-15', 'content_date_basis': 'publication_date',
        'content_date_precision': 'month', 'publication_date_evidence': {'source_date_precision': 'month', 'text': 'Jul 2026'}}
    class Reader:
        def public_snapshot(self, *, direct=False): return nullcontext()
        def knowledge_chronology(self): return {}
        def articles(self, **kw): return {'items': list(rows.values()), 'pagination': {'pages': 1}}
        def pdf_articles_all(self): return []
        def article(self, key): return rows[key]
    chat = owner(tmp_path)
    chat.reader_factory = Reader
    monkeypatch.setattr(api_server, 'responder', chat.responder)
    results = {}
    with TestClient(api_server.app) as client:
        for clause in ('after 2026-07-14 and before 2026-07-16','before 2026-07-16 and after 2026-07-14','from 2026-07-14 to 2026-07-16'):
            response = client.post('/api/chat',json={'message': 'What climate reports were published ' + clause + '?'})
            assert response.status_code == 200
            assert 'cannot be confirmed' in response.json()['text']
            results[clause] = [source['article_id'] for source in response.json()['sources']]
            print(clause, results[clause], 'window or rejection:', [l for l in response.json()['text'].splitlines() if 'range' in l or 'window (publication_date' in l])

    assert list(results.values()) == [['15'], ['15'], ['16', '15', '14']]


def test_layered_active_citation_uses_own_month_and_preserves_old_day(tmp_path, monkeypatch):
    base, active = tmp_path / 'base', tmp_path / 'active'
    base.mkdir()
    active.mkdir()
    fn = 'article-climate-risk.md'
    previous = {'content_date':'2026-07-15', 'content_date_precision':'day', 'content_date_basis':'publication_date', 'content_date_evidence': {'source_date_precision':'day', 'text':'July 15, 2026'}}
    current = {'content_date':'2026-07-15', 'content_date_precision':'month', 'content_date_basis':'publication_date', 'content_date_normalization':'month_midpoint', 'content_date_evidence': {'source_date_precision':'month', 'text':'Jul 2026'}}
    (base / fn).write_text('# Climate risk report\n\nPublication date: 2026-07-15\nContent sort date: 2026-07-15\nContent date metadata: ' + json.dumps(previous) + '\n\n## Key findings\n\nOld flood management observations.\n', encoding='utf8')
    (active / fn).write_text('# Climate risk report\n\nPublication date: Jul 2026 (normalized to 2026-07-15 for sorting)\nContent sort date: 2026-07-15\nContent date metadata: ' + json.dumps(current) + '\n\n## Key findings\n\nCurrent drought infrastructure outcomes.\n', encoding='utf8')
    kb = WikiKnowledgeBase(base, tmp_path/'sources', active)
    assert [chunk.id.rsplit(':', 1)[-1] for chunk in kb.chunks] == ['1', '2', '4', '5']
    chat = owner(tmp_path)
    chat.responder.kb = kb
    monkeypatch.setattr(api_server, 'responder', chat.responder)
    app = FastAPI()
    static = api_server.WikiStaticFiles(directory=base)
    static.all_directories = [str(active), str(base)]
    app.mount('/wiki', static)
    with TestClient(app) as client:
        detail = client.get('/wiki/' + fn)
    assert detail.status_code == 200
    assert 'Publication date: 2026-07-15' in detail.text
    assert 'Publication date: Jul 2026' in detail.text
    assert 'normalized to 2026-07-15 for sorting' not in detail.text
    print('layered Wiki', detail.text)
    with TestClient(api_server.app) as client:
        response = client.post('/api/chat',json={'message': 'What are the current drought infrastructure outcomes?'})
    assert response.status_code == 200, response.text
    citations = response.json()['sources']
    current = [row for row in citations if 'Current drought' in row.get('snippet', '') or 'Publication date: Jul 2026' in row.get('snippet', '')]
    assert len(current) == 2 and all(row['date'] == '2026-07' and row['content_date_precision'] == 'month' for row in current)
    print('layered HTTP Chat',[(source.get('snippet'), source.get('date'), source.get('content_date_precision')) for source in response.json()['sources']])
    hits = [h for h in kb.search('current drought infrastructure outcomes') if 'Current drought' in h.chunk.text]
    assert hits and all(h.to_source(1)['date'] == '2026-07' and h.to_source(1)['content_date_precision'] == 'month' for h in hits)
    old_hits = [h for h in kb.search('old flood management observations') if 'Old flood' in h.chunk.text]
    assert old_hits and all(h.to_source(1)['date'] == '2026-07-15' and h.to_source(1)['content_date_precision'] == 'day' for h in old_hits)
    print('current chunk citation',[(h.chunk.text,h.to_source(1)['date'],h.to_source(1)['content_date_precision']) for h in hits])



def test_layer_citations_bind_source_version_even_when_precisions_match(tmp_path):
    base, active = tmp_path / 'base', tmp_path / 'active'
    base.mkdir(); active.mkdir()
    file = 'article-climate-risk.md'
    def layer(day, label, candidate, url):
        metadata = {'content_date': day, 'content_date_precision': 'day', 'content_date_basis': 'publication_date',
            'published_candidate_sha256': candidate, 'content_date_evidence': {'source_date_precision': 'day', 'text': day}}
        return (f'# Climate risk report\n\nCanonical article: [{label}]({url})\nPublication date: {day}\n'
            'Content date metadata: ' + json.dumps(metadata) + f'\n\n## Findings\n\n{label} evidence has unique findings.\n')
    (base/file).write_text(layer('2026-07-14', 'older', 'a'*64, 'https://example.org/old'), encoding='utf8')
    (active/file).write_text(layer('2026-07-28', 'current', 'b'*64, 'https://example.org/current'), encoding='utf8')
    kb = WikiKnowledgeBase(base, tmp_path/'sources', active)
    for label, date, candidate, url in [('older', '2026-07-14', 'a'*64, 'https://example.org/old'),
                                        ('current', '2026-07-28', 'b'*64, 'https://example.org/current')]:
        hits = [h for h in kb.search(label + ' evidence unique findings') if label + ' evidence has unique findings' in h.chunk.text]
        assert hits
        for hit in hits:
            citation = hit.to_source(1)
            assert (citation['date'], citation['published_candidate_sha256'], citation['canonical_url']) == (date, candidate, url)
    assert kb.document_catalog()[0]['display_date'] == '2026-07-28'


def test_explicit_bounds_preserve_inclusive_semantics_and_unrelated_windows():
    from agentic_wiki.chat_evidence import window
    now = datetime(2026, 8, 5, 16, tzinfo=timezone.utc)
    for query, first, last in [
        ('published after 2026-07-14 and before 2026-07-16', '2026-07-15', '2026-07-15'),
        ('published before 2026-07-16 and after 2026-07-14', '2026-07-15', '2026-07-15'),
        ('published on or after 2026-07-14 and on or before 2026-07-16', '2026-07-14', '2026-07-16'),
        ('published on or before 2026-07-16 and on or after 2026-07-14', '2026-07-14', '2026-07-16'),
        ('published on or after 2026-07-15 and on or before 2026-07-15', '2026-07-15', '2026-07-15'),
        ('published from 2026-07-14 to 2026-07-16', '2026-07-14', '2026-07-16'),
    ]:
        start, end = window(query, now, single_publication_date=True)
        assert (start.date().isoformat(), end.date().isoformat()) == (first, last)
    start, end = window('meeting after 2026-07-14 and before 2026-07-16', now)
    assert (start.date().isoformat(), end.date().isoformat()) == ('2026-07-14', '2026-07-16')
    from datetime import timedelta
    import pytest
    with pytest.raises(ValueError):
        window('published after 2026-07-14 and before 2026-07-15', now, single_publication_date=True)
    winter = datetime(2026, 11, 5, 17, tzinfo=timezone.utc)
    start, end = window('published after 2026-10-31 and before 2026-11-03', winter, single_publication_date=True)
    assert start.date().isoformat() == '2026-11-01' and start.utcoffset() == -timedelta(hours=4)
    assert end.date().isoformat() == '2026-11-02' and end.utcoffset() == -timedelta(hours=5)
