from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from fastapi.testclient import TestClient
import api_server
from climate_registry import acceptance
from test_chat_evidence import owner
from test_owner_publication_dates import _seed, _date_manifest, _date_review, _approve, _ingest, _reader
from test_publication_acceptance import _capture, _observation, _entry


def test_native_chat_publication_citation_capture(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    manifest = _date_manifest(db, date='2026-09-15', date_kind='published')
    entry = manifest['observations'][0]
    raw = entry['capture']['text'].replace('2026-09-15', 'Sep 2026').encode()
    entry['capture'].update(text=raw.decode(), bytes_base64=b64encode(raw).decode(), sha256=sha256(raw).hexdigest())
    entry['field_evidence']['publication_date'].update(excerpt='Sep 2026', date_normalization='month_midpoint', source_date_precision='month')
    staged = _ingest(db, tmp_path, manifest)
    _approve(db, tmp_path, _date_review(db, tmp_path, staged['candidate_sha256']))
    reader = _reader(db, tmp_path)
    monkeypatch.setattr(api_server, '_registry_reader', lambda: reader)
    monkeypatch.setattr(api_server, '_range_report_overlay', lambda: (None, None, None))
    chat = owner(tmp_path)
    chat.reader_factory = lambda: reader
    monkeypatch.setattr(api_server, 'responder', chat.responder)
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        detail = client.get('/api/registry/articles/good')
        response = client.post('/api/chat', json={'message': 'What climate reports were published from 2026-09-01 to 2026-09-30?'})
    assert detail.status_code == response.status_code == 200
    source = next(row for row in response.json()['sources'] if row.get('article_id') == 'good')
    assert (source['date'], source['content_date'], source['publication_date']) == ('2026-09',) * 3
    print('HTTP original citation date fields', {f: source.get(f) for f in ('date', 'content_date', 'publication_date', 'publication_date_evidence')})
    print('HTTP answer', response.json()['text'])
    target = acceptance.freeze_target(db)
    row = _entry(target)
    facts = row['retrieval_facts']
    baseline = acceptance._retrieval_dates(facts, source, public=True)
    assert baseline == ([], []), baseline
    mutated = deepcopy(source)
    mutated['publication_date'] = '2026-09-15'
    result = acceptance._retrieval_dates(facts, mutated, public=True)
    assert 'publication_date' in result[1]
    wrong_evidence = deepcopy(source)
    wrong_evidence['publication_date_evidence']['source_date_precision'] = 'day'
    assert 'publication_date_evidence' in acceptance._retrieval_dates(facts, wrong_evidence, public=True)[1]
    missing_evidence = deepcopy(source)
    del missing_evidence['publication_date_evidence']
    assert 'publication_date_evidence' in acceptance._retrieval_dates(facts, missing_evidence, public=True)[0]
    assert acceptance._compare_records(target, [{'entity_kind': 'article', 'entity_id': 'good', 'payload': {**detail.json(), 'publication_date': '2026-09-15'}}], public=True)[0]
    print('native real citation checks', baseline, 'after only its publication_date is reverted to internal sort value', result)
    observation = _observation(target)
    query = next(q for q in observation['queries'] if q['target'] == {'entity_kind': 'article', 'entity_id': 'good'})
    hit = query['hits'][0]
    # Supply a fixture binding for corpus membership, but use the actual HTTP date payload.
    # An article-date query's citation lacks document_id/excerpt, both required by acceptance's capture schema.
    query['citations'][0] = {**source, 'document_id': hit['document_id'], 'candidate_sha256': hit['candidate_sha256'], 'excerpt': hit['excerpt']}
    real = acceptance.check_surface(target, 'chat', _capture(tmp_path, observation, name='native-real'))
    assert real['status'] == 'fixture_match', real
    query['citations'][0]['publication_date'] = '2026-09-15'
    poisoned = acceptance.check_surface(target, 'chat', _capture(tmp_path, observation, name='native-poisoned'))
    assert poisoned['status'] == 'fail', poisoned
    print('complete Chat acceptance before/after field poisoning', real['status'], poisoned['status'], poisoned['gaps'])
