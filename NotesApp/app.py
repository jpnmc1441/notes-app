import os
import sys
import json
import uuid
import re
import html
import webbrowser
import threading
from datetime import datetime, timezone
from flask import Flask, request, jsonify, render_template, abort


def _resource(rel):
    """Resolve a bundled resource path for both normal Python and frozen exe."""
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _notes_dir():
    """Return (and create) the notes storage directory.

    NOTES_APP_DIR overrides the location (used by the tests).

    When running as a frozen Windows exe the notes live in
    %APPDATA%\\Notes\\notes so they survive updates and avoid
    writing into Program Files (which requires elevation).
    """
    if os.environ.get('NOTES_APP_DIR'):
        path = os.environ['NOTES_APP_DIR']
    elif getattr(sys, 'frozen', False) and os.name == 'nt':
        path = os.path.join(os.environ['APPDATA'], 'Notes', 'notes')
    else:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'notes')
    os.makedirs(path, exist_ok=True)
    return path


app = Flask(__name__, template_folder=_resource('templates'))
NOTES_DIR = _notes_dir()


def note_path(note_id):
    return os.path.join(NOTES_DIR, f"{note_id}.json")


def read_note(note_id):
    path = note_path(note_id)
    if not os.path.exists(path):
        return None
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def write_note(note):
    with open(note_path(note['id']), 'w', encoding='utf-8') as f:
        json.dump(note, f, ensure_ascii=False, indent=2)


def strip_html(content):
    text = re.sub(r'<[^>]+>', ' ', content or '')
    text = html.unescape(text)
    return ' '.join(text.split())


# ── Search index ─────────────────────────────────────
#
# Every note's searchable text is kept in memory so a query doesn't have to
# open and parse every JSON file. The index is built from disk on first use
# and kept current by the create / update / delete routes.
# GUESS: the app is the only thing writing to the notes folder. Notes copied
# in by hand while the app is running show up after a restart.

TITLE_WEIGHT = 10        # one title hit outranks this many body hits
TITLE_WORD_BONUS = 5     # query word is a whole word / word start in the title
BODY_HIT_CAP = 5         # extra body occurrences stop counting after this
SNIPPET_LEN = 120
SNIPPET_LEAD = 12       # characters of context shown before the first match


def tokenize(q):
    return [t for t in re.split(r'\s+', (q or '').lower()) if t]


class SearchIndex:
    def __init__(self, notes_dir):
        self.notes_dir = notes_dir
        self._entries = None          # id -> entry dict
        self._lock = threading.Lock()

    def _entry(self, note):
        body_text = strip_html(note.get('body', ''))
        title = note.get('title', '') or ''
        return {
            'summary': {
                'id': note['id'],
                'title': title,
                'preview': body_text[:SNIPPET_LEN],
                'created_at': note['created_at'],
                'updated_at': note['updated_at'],
            },
            'title_lc': title.lower(),
            'body': body_text,
            'body_lc': body_text.lower(),
        }

    def _ensure(self):
        if self._entries is not None:
            return
        entries = {}
        for filename in os.listdir(self.notes_dir):
            if not filename.endswith('.json'):
                continue
            try:
                with open(os.path.join(self.notes_dir, filename), 'r', encoding='utf-8') as f:
                    note = json.load(f)
                entries[note['id']] = self._entry(note)
            except (OSError, ValueError, KeyError):
                continue      # skip unreadable or malformed files
        self._entries = entries

    def rebuild(self):
        with self._lock:
            self._entries = None
            self._ensure()

    def upsert(self, note):
        with self._lock:
            self._ensure()
            self._entries[note['id']] = self._entry(note)

    def remove(self, note_id):
        with self._lock:
            self._ensure()
            self._entries.pop(note_id, None)

    def summaries(self):
        with self._lock:
            self._ensure()
            items = [e['summary'] for e in self._entries.values()]
        items.sort(key=lambda n: n.get('updated_at', ''), reverse=True)
        return items

    @staticmethod
    def _score(entry, terms, phrase):
        score = 0
        for t in terms:
            in_title = t in entry['title_lc']
            body_hits = entry['body_lc'].count(t)
            if not in_title and not body_hits:
                return 0                       # every word must match somewhere
            if in_title:
                score += TITLE_WEIGHT
                if re.search(r'(?<!\w)' + re.escape(t), entry['title_lc']):
                    score += TITLE_WORD_BONUS
            score += min(body_hits, BODY_HIT_CAP)
        if len(terms) > 1 and phrase in entry['title_lc']:
            score += TITLE_WEIGHT              # whole phrase in title
        elif len(terms) > 1 and phrase in entry['body_lc']:
            score += 2
        return score

    @staticmethod
    def _snippet(entry, terms):
        body, body_lc = entry['body'], entry['body_lc']
        positions = [body_lc.find(t) for t in terms if t in body_lc]
        if not positions:
            return body[:SNIPPET_LEN]
        start = max(0, min(positions) - SNIPPET_LEAD)
        if start:
            # don't cut a word in half
            space = body.find(' ', start)
            start = space + 1 if 0 <= space < min(positions) else start
        snippet = body[start:start + SNIPPET_LEN]
        return ('… ' if start else '') + snippet

    def search(self, q):
        terms = tokenize(q)
        if not terms:
            return self.summaries()
        phrase = ' '.join(terms)
        with self._lock:
            self._ensure()
            entries = list(self._entries.values())
        scored = []
        for e in entries:
            s = self._score(e, terms, phrase)
            if s:
                result = dict(e['summary'])
                result['preview'] = self._snippet(e, terms)
                result['score'] = s
                result['terms'] = terms
                scored.append(result)
        # best score first, most recently edited breaks ties
        scored.sort(key=lambda r: r['updated_at'], reverse=True)
        scored.sort(key=lambda r: r['score'], reverse=True)
        return scored


search_index = SearchIndex(NOTES_DIR)


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/notes', methods=['GET'])
def list_notes():
    return jsonify(search_index.summaries())


@app.route('/api/notes', methods=['POST'])
def create_note():
    now = datetime.now(timezone.utc).isoformat()
    note = {
        'id': str(uuid.uuid4()),
        'title': 'New Note',
        'body': '',
        'created_at': now,
        'updated_at': now,
    }
    write_note(note)
    search_index.upsert(note)
    return jsonify(note), 201


@app.route('/api/notes/<note_id>', methods=['GET'])
def get_note(note_id):
    note = read_note(note_id)
    if not note:
        abort(404)
    return jsonify(note)


@app.route('/api/notes/<note_id>', methods=['PUT'])
def update_note(note_id):
    note = read_note(note_id)
    if not note:
        abort(404)
    data = request.get_json()
    note['title'] = data.get('title', note['title'])
    note['body'] = data.get('body', note['body'])
    note['updated_at'] = datetime.now(timezone.utc).isoformat()
    write_note(note)
    search_index.upsert(note)
    return jsonify(note)


@app.route('/api/notes/<note_id>', methods=['DELETE'])
def delete_note(note_id):
    path = note_path(note_id)
    if not os.path.exists(path):
        abort(404)
    os.remove(path)
    search_index.remove(note_id)
    return '', 204


@app.route('/api/search')
def search_notes():
    return jsonify(search_index.search(request.args.get('q', '')))


def open_browser():
    webbrowser.open('http://127.0.0.1:5000')


if __name__ == '__main__':
    threading.Timer(1.2, open_browser).start()
    app.run(debug=False, port=5000, use_reloader=False)
