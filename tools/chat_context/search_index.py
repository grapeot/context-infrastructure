"""Local full-text index; no model calls or rewriting of archived text."""
import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
from . import pipeline as p


def refresh(entries=None):
    entries = list(entries) if entries is not None else list(p.read(p.ARCHIVE / 'manifest.json').values())
    db = p.ARCHIVE / 'search.sqlite3'
    db.parent.mkdir(parents=True, exist_ok=True)
    import os
    db.touch(exist_ok=True)
    os.chmod(db, 0o600)
    with sqlite3.connect(db, timeout=60) as c:
        c.execute('CREATE TABLE IF NOT EXISTS versions (key TEXT PRIMARY KEY, sha TEXT, normalized TEXT, transcript TEXT)')
        c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5(key UNINDEXED, source UNINDEXED, session_id UNINDEXED, message_id UNINDEXED, role UNINDEXED, title, text, tokenize='trigram')")
        changed = 0
        for e in entries:
            raw = (p.ROOT / e['normalized']).read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            key = e['source'] + ':' + e['session_id']
            if c.execute('SELECT sha FROM versions WHERE key=?', (key,)).fetchone() == (sha,):
                continue
            doc = json.loads(raw)
            c.execute('DELETE FROM messages WHERE key=?', (key,))
            c.executemany('INSERT INTO messages VALUES (?,?,?,?,?,?,?)', [
                (key, e['source'], e['session_id'], m['id'], m['role'], e['title'], m.get('text', ''))
                for m in doc.get('messages', [])])
            transcript = str(Path(e['normalized']).with_name('transcript.md'))
            c.execute('INSERT OR REPLACE INTO versions VALUES (?,?,?,?)', (key, sha, e['normalized'], transcript))
            changed += 1
        count = c.execute('SELECT count(*) FROM messages').fetchone()[0]
        sessions = c.execute('SELECT count(*) FROM versions').fetchone()[0]
    return {'updated': changed, 'sessions': sessions, 'messages': count, 'index': str(db)}


def search(query, source=None, limit=10):
    # Literal substring matching also works for one/two-character Chinese terms;
    # SQLite's trigram index accelerates longer LIKE patterns.
    pattern = '%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    with sqlite3.connect(p.ARCHIVE / 'search.sqlite3') as c:
        sql = "SELECT m.source,m.session_id,m.message_id,m.role,m.title,m.text,v.transcript FROM messages m JOIN versions v ON v.key=m.key WHERE m.text LIKE ? ESCAPE '\\'"
        args = [pattern]
        if source:
            sql += ' AND m.source=?'
            args.append(source)
        sql += ' LIMIT ?'
        args.append(limit)
        return [dict(zip(['source','session_id','message_id','role','title','text','transcript'], row)) for row in c.execute(sql,args)]


if __name__ == '__main__':
    a=argparse.ArgumentParser()
    a.add_argument('action', choices=['refresh','search'])
    a.add_argument('query', nargs='?')
    a.add_argument('--source', choices=['chatgpt','codex','apple_notes','opencode'])
    a.add_argument('--limit',type=int,default=10)
    args=a.parse_args()
    print(json.dumps(refresh() if args.action=='refresh' else search(args.query,args.source,args.limit),ensure_ascii=False,indent=2))
