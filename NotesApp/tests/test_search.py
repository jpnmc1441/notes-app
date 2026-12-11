import importlib
import json
import os
import sys

import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    """Import app.py against an empty, temporary notes folder."""
    monkeypatch.setenv('NOTES_APP_DIR', str(tmp_path))
    sys.modules.pop('app', None)
    module = importlib.import_module('app')
    yield module
    sys.modules.pop('app', None)


@pytest.fixture
def client(app_module):
    return app_module.app.test_client()


def make_note(client, title, body=''):
    note = client.post('/api/notes').get_json()
    return client.put(f"/api/notes/{note['id']}",
                      json={'title': title, 'body': body}).get_json()


def search(client, q):
    return client.get('/api/search', query_string={'q': q}).get_json()


def test_title_match_ranks_above_body_match(client):
    body_hit = make_note(client, 'Shopping', '<p>buy milk, milk, milk and eggs</p>')
    title_hit = make_note(client, 'Milk prices', '<p>nothing here</p>')
    # body_hit is edited last, so recency alone would put it first
    client.put(f"/api/notes/{body_hit['id']}", json={'title': 'Shopping'})
    ids = [r['id'] for r in search(client, 'milk')]
    assert ids == [title_hit['id'], body_hit['id']]


def test_all_words_must_match(client):
    make_note(client, 'Trip', '<p>flight to Paris</p>')
    make_note(client, 'Paris hotel', '<p>booked</p>')
    results = search(client, 'paris flight')
    assert [r['title'] for r in results] == ['Trip']


def test_search_is_case_insensitive_and_strips_html(client):
    make_note(client, 'Notes', '<b>Quarterly</b>&nbsp;<i>REPORT</i>')
    assert len(search(client, 'quarterly report')) == 1


def test_results_carry_terms_and_snippet_around_match(client):
    long_body = 'filler ' * 60 + 'the secret word is pineapple'
    make_note(client, 'Long', f'<p>{long_body}</p>')
    [r] = search(client, 'Pineapple')
    assert r['terms'] == ['pineapple']
    assert 'pineapple' in r['preview']
    assert r['preview'].startswith('… ')


def test_index_follows_updates_and_deletes(client):
    note = make_note(client, 'Alpha', '')
    assert len(search(client, 'alpha')) == 1
    client.put(f"/api/notes/{note['id']}", json={'title': 'Beta'})
    assert search(client, 'alpha') == []
    assert len(search(client, 'beta')) == 1
    client.delete(f"/api/notes/{note['id']}")
    assert search(client, 'beta') == []


def test_search_does_not_reopen_files(client, app_module, monkeypatch):
    make_note(client, 'Indexed', '<p>hello</p>')
    search(client, 'hello')                      # index is built by now

    def boom(*a, **k):
        raise AssertionError('search opened a file')
    monkeypatch.setattr('builtins.open', boom)
    assert len(search(client, 'hello')) == 1


def test_index_loads_existing_files_and_skips_bad_ones(tmp_path, app_module):
    note = {'id': 'abc', 'title': 'From disk', 'body': 'old text',
            'created_at': '2026-01-01', 'updated_at': '2026-01-01'}
    (tmp_path / 'abc.json').write_text(json.dumps(note), encoding='utf-8')
    (tmp_path / 'broken.json').write_text('{not json', encoding='utf-8')
    app_module.search_index.rebuild()
    client = app_module.app.test_client()
    assert [r['id'] for r in search(client, 'disk')] == ['abc']


def test_empty_query_lists_all_notes(client):
    make_note(client, 'One')
    make_note(client, 'Two')
    assert len(search(client, '   ')) == 2
    assert len(client.get('/api/notes').get_json()) == 2
