import sqlite3
from base64 import b64encode
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from inspect import signature

from fastapi.testclient import TestClient
import pytest
import api_server
from agentic_wiki.chat_evidence import EvidenceTurn
from climate_registry import acceptance
from test_article_content_dates import _manual
from test_chat_evidence import owner
from test_owner_publication_dates import _seed, _date_manifest, _date_review, _approve, _ingest, _reader


def date_paths(value, value_to_find, path=''):
    if isinstance(value, dict):
        return [match for key, item in value.items() for match in date_paths(item, value_to_find, f'{path}.{key}')]
    if isinstance(value, list):
        return [match for index, item in enumerate(value) for match in date_paths(item, value_to_find, f'{path}[{index}]')]
    return [path] if value == value_to_find else []


def test_native_month_replaced_by_exact_human_override(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    manifest = _date_manifest(db, date='2026-09-15', date_kind='published')
    entry = manifest['observations'][0]
    raw = entry['capture']['text'].replace('2026-09-15', 'Sep 2026').encode()
    entry['capture'].update(text=raw.decode(), bytes_base64=b64encode(raw).decode(), sha256=sha256(raw).hexdigest())
    entry['field_evidence']['publication_date'].update(excerpt='Sep 2026', date_normalization='month_midpoint', source_date_precision='month')
    stage = _ingest(db, tmp_path, manifest)
    _approve(db, tmp_path, _date_review(db, tmp_path, stage['candidate_sha256']))
    reader = _reader(db, tmp_path)
    old = reader.article('good')
    assert old['publication_date'] == '2026-09-15' and old['publication_date_evidence']['source_date_precision'] == 'month'
    _ingest(db, tmp_path, _manual(db, fields={'publication_date': '2026-09-28'}))
    internal = reader.article('good')
    assert internal['publication_date'] == '2026-09-28' and internal['publication_date_evidence']['source_date_precision'] == 'day'
    monkeypatch.setattr(api_server, '_registry_reader', lambda: reader)
    monkeypatch.setattr(api_server, '_range_report_overlay', lambda: (None, None, None))
    chat = owner(tmp_path)
    chat.reader_factory = lambda: reader
    monkeypatch.setattr(api_server, 'responder', chat.responder)
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        detail = client.get('/api/registry/articles/good')
        answer = client.post('/api/chat', json={'message': 'What climate reports were published from 2026-09-01 to 2026-09-30?'})
    assert detail.status_code == answer.status_code == 200
    payload = detail.json()
    citations = answer.json()['sources']
    assert any(source.get('article_id') == 'good' for source in citations)
    print('detail', detail.status_code, 'current', payload['publication_date'], 'old midpoint paths', date_paths(payload, '2026-09-15'), 'independent source_effective', payload['manual_date_overrides']['publication_date']['source_effective'])
    print('chat', answer.status_code, 'old midpoint paths', date_paths(citations, '2026-09-15'), 'article ids', [source.get('article_id') for source in citations])
    target = acceptance.freeze_target(db)
    public_parameter = 'public' in signature(acceptance._compare_records).parameters
    detail_paths = date_paths(payload, '2026-09-15')
    assert detail_paths == [] and date_paths(citations, '2026-09-15') == []
    assert 'old_value' not in payload['manual_date_overrides']['publication_date']
    assert payload['manual_date_overrides']['publication_date']['source_effective']['publication_date'] == '2026-09'
    assert internal['manual_date_overrides']['publication_date']['old_value'] == '2026-09-15'
    gaps, _ = acceptance._compare_records(target, [
        {'entity_kind': row['public_entity'][0], 'entity_id': row['public_entity'][1],
         'payload': payload if row['public_entity'] == ['article', 'good'] else row['facts']}
        for row in target['entities'] if row['present']], **({'public': True} if public_parameter else {}))
    scoped_gaps = [gap for gap in gaps if gap.get('entity') == ['article', 'good']]
    print('display acceptance gaps for leaked public article', scoped_gaps)
    assert not scoped_gaps
    eligible = next(row for row in target['entities'] if row['public_entity'] == ['article', 'good'])
    if public_parameter:
        comparison = acceptance._retrieval_dates(eligible['retrieval_facts'], citations[0], public=True)
        print('Chat date acceptance report for leaked citation', comparison)
        assert 'manual_date_overrides' not in comparison[0] + comparison[1]
        from copy import deepcopy
        leaked = deepcopy(payload)
        leaked['manual_date_overrides']['publication_date']['old_value'] = '2026-09-15'
        bad, _ = acceptance._compare_records(target, [
            {'entity_kind': row['public_entity'][0], 'entity_id': row['public_entity'][1],
             'payload': leaked if row['public_entity'] == ['article', 'good'] else row['facts']}
            for row in target['entities'] if row['present']], public=True)
        assert any('manual_date_overrides' in gap.get('fields', []) for gap in bad if gap.get('entity') == ['article', 'good'])
        bad_citation = deepcopy(citations[0])
        bad_citation['manual_date_overrides']['publication_date']['old_value'] = '2026-09-15'
        assert 'manual_date_overrides' in acceptance._retrieval_dates(eligible['retrieval_facts'], bad_citation, public=True)[1]


def test_inclusive_publication_boundary(tmp_path):
    rows = {}
    for day in ('14', '15', '16'):
        when = f'2026-07-{day}'
        rows[day] = {'article_id': day, 'title': 'Climate reports', 'summary': 'Climate risk', 'canonical_url': f'https://example.org/{day}', 'source': 'Fixture',
                     'publication_date': when, 'content_date': when, 'content_date_basis': 'publication_date', 'content_date_precision': 'day', 'publication_date_evidence': {'source_date_precision': 'day', 'text': when}}
    class Reader:
        def public_snapshot(self, *, direct=False): return nullcontext()
        def knowledge_chronology(self): return {}
        def articles(self, **kw): return {'items': list(rows.values()), 'pagination': {'pages': 1}}
        def pdf_articles_all(self): return []
        def article(self, key): return rows[key]
    chat = owner(tmp_path)
    chat.reader_factory = Reader
    chat.responder.client = object()
    observed = {}
    for modifier in ('before', 'on or before', 'on', 'on or after', 'since'):
        turn = EvidenceTurn(chat, f'Climate reports published {modifier} 2026-07-15', None, [])
        turn.now = datetime(2026, 8, 5, 16, tzinfo=timezone.utc)
        results = turn.search_knowledge(turn.question)
        observed[modifier] = [result['source'].get('article_id') for result in results]
        print(modifier, observed[modifier], turn.notes[0])
    public_parameter = 'public' in signature(acceptance._compare_records).parameters
    if public_parameter:
        assert observed == {'before': ['14'], 'on or before': ['15', '14'], 'on': ['15'], 'on or after': ['16', '15'], 'since': ['16', '15']}
    else:
        assert all(not values for values in observed.values())


def test_exact_day_fifteenth_remains_in_source_and_internal_history(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    manifest = _date_manifest(db, date='2026-09-15', date_kind='published')
    manifest['observations'][0]['field_evidence']['publication_date']['date_precision'] = 'day'
    stage = _ingest(db, tmp_path, manifest)
    _approve(db, tmp_path, _date_review(db, tmp_path, stage['candidate_sha256']))
    reader = _reader(db, tmp_path)
    before = reader.article('good')
    assert before['publication_date_evidence']['source_date_precision'] == 'day'
    with sqlite3.connect(db) as connection:
        frozen = connection.execute('SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?', (stage['candidate_sha256'],)).fetchone()[0]
    _ingest(db, tmp_path, _manual(db, fields={'publication_date': '2026-09-28'}))
    internal = reader.article('good')
    decision = internal['manual_date_overrides']['publication_date']
    assert decision['old_value'] == '2026-09-15'
    with sqlite3.connect(db) as connection:
        assert connection.execute('SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?', (stage['candidate_sha256'],)).fetchone()[0] == frozen
    monkeypatch.setattr(api_server, '_registry_reader', lambda: reader)
    monkeypatch.setattr(api_server, '_range_report_overlay', lambda: (None, None, None))
    api_server._clear_registry_list_cache()
    with TestClient(api_server.app) as client:
        response = client.get('/api/registry/articles/good')
    assert response.status_code == 200
    public = response.json()['manual_date_overrides']['publication_date']
    assert 'old_value' not in public
    assert public['source_effective']['publication_date'] == '2026-09-15'
    assert public['source_effective']['publication_date_evidence']['source_date_precision'] == 'day'
    from copy import deepcopy
    target = acceptance.freeze_target(db)
    payload = response.json()
    records = [{'entity_kind': row['public_entity'][0], 'entity_id': row['public_entity'][1],
        'payload': payload if row['public_entity'] == ['article', 'good'] else row['facts']}
        for row in target['entities'] if row['present']]
    assert not [gap for gap in acceptance._compare_records(target, records, public=True)[0] if gap.get('entity') == ['article', 'good']]
    changed = deepcopy(records)
    next(row for row in changed if row['entity_id'] == 'good')['payload']['manual_date_overrides']['publication_date']['source_effective']['publication_date'] = '2026-09'
    assert any('manual_date_overrides' in gap.get('fields', []) for gap in acceptance._compare_records(target, changed, public=True)[0])


def test_equal_values_do_not_conflate_previous_day_override_with_month_source(tmp_path):
    db = _seed(tmp_path)
    manifest = _date_manifest(db, date='2026-09-15', date_kind='published')
    entry = manifest['observations'][0]
    raw = entry['capture']['text'].replace('2026-09-15', 'Sep 2026').encode()
    entry['capture'].update(text=raw.decode(), bytes_base64=b64encode(raw).decode(), sha256=sha256(raw).hexdigest())
    entry['field_evidence']['publication_date'].update(excerpt='Sep 2026', date_normalization='month_midpoint', source_date_precision='month')
    staged = _ingest(db, tmp_path, manifest)
    _approve(db, tmp_path, _date_review(db, tmp_path, staged['candidate_sha256']))
    first = _ingest(db, tmp_path, _manual(db, fields={'publication_date': '2026-09-15'}))
    reader = _reader(db, tmp_path)
    assert reader.article('good')['publication_date_evidence']['source_date_precision'] == 'day'
    _ingest(db, tmp_path, _manual(db, fields={'publication_date': '2026-09-28'}))
    decision = reader.article('good')['manual_date_overrides']['publication_date']
    assert decision['old_value'] == '2026-09-15'
    assert decision['source_effective']['publication_date_evidence']['source_date_precision'] == 'month'
    with sqlite3.connect(db) as connection:
        assert connection.execute('SELECT snapshot_json FROM registry_candidates WHERE candidate_sha256=?', (first['candidate_sha256'],)).fetchone()
    from climate_registry.wiki import public_article_dates
    projected = public_article_dates({'manual_date_overrides': {'publication_date': decision}})['manual_date_overrides']['publication_date']
    assert 'old_value' not in projected and projected['source_effective']['publication_date'] == '2026-09'


def test_inclusive_boundaries_keep_local_midnight_and_dst():
    from datetime import timedelta
    from agentic_wiki.chat_evidence import window
    now = datetime(2026, 11, 3, 17, tzinfo=timezone.utc)
    start, end = window('published on or before 2026-11-01', now, single_publication_date=True)
    assert end.date().isoformat() == '2026-11-01' and end.hour == 23 and end.utcoffset() == -timedelta(hours=5)
    start, end = window('published on or after 2026-11-01', now, single_publication_date=True)
    assert start.date().isoformat() == '2026-11-01' and start.hour == 0 and start.utcoffset() == -timedelta(hours=4)
    start, end = window('published before 2026-11-01', now, single_publication_date=True)
    assert end.date().isoformat() == '2026-10-31' and end.utcoffset() == -timedelta(hours=4)
    leap_now = datetime(2024, 3, 4, 17, tzinfo=timezone.utc)
    start, end = window('published on or before 2024-02-29', leap_now, single_publication_date=True)
    assert end.date().isoformat() == '2024-02-29'
    near_midnight = datetime(2026, 7, 15, 2, tzinfo=timezone.utc)
    start, end = window('published on or before 2026-07-15', near_midnight, single_publication_date=True)
    assert end.date().isoformat() == '2026-07-14' and end.hour == 22
    with pytest.raises(ValueError):
        window('published on or after 2026-07-15', near_midnight, single_publication_date=True)
    start, end = window('meeting on or before 2026-07-15', near_midnight)
    assert start.date().isoformat() == '2026-07-01' and end.date().isoformat() == '2026-07-14'


def test_unproven_old_midpoint_not_exposed_and_other_exact_days_unchanged():
    from copy import deepcopy
    from climate_registry.wiki import public_article_dates
    decision = {'old_value': '2026-09-15', 'new_value': '2026-09-28', 'evidence': {'source_date_precision': 'day'}}
    original = {'manual_date_overrides': {'publication_date': decision}}
    frozen = deepcopy(original)
    public = public_article_dates(original)['manual_date_overrides']['publication_date']
    assert 'old_value' not in public and original == frozen
    decision['old_value'] = '2026-09-14'
    assert public_article_dates(original)['manual_date_overrides']['publication_date']['old_value'] == '2026-09-14'
