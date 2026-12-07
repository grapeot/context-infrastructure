"""Import visible text from local OpenCode V2 interactive sessions, read-only."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import sqlite3

from . import background as b, pipeline as p


BACKGROUND = re.compile(r'^(?:Context (?:agentic|巡检|入口检查|服务环境检查)|Gmail Observer|Heartbeat L[12])', re.I)
INJECTED = (*p.INJECTED, '<shell ', '<subagent', 'Instructions from:', '<skill_content')


def collect(db):
    docs = {}
    stats = Counter()
    for sid, title, created in db.execute("""
        SELECT id,title,time_created FROM session_v2
        WHERE parent_id IS NULL AND fork_session_id IS NULL AND time_viewed IS NOT NULL
          AND agent IN ('build','plan') AND revert IS NULL ORDER BY id"""):
        if BACKGROUND.match(title or ''):
            continue
        messages = []
        human = False
        # Positive UI signal: the interactive composer records the agents list on
        # user messages. Unclassified/headless prompts fail closed.
        for mid, role, ts, raw in db.execute("""
            SELECT id,type,time_created,data FROM session_message
            WHERE session_id=? AND type IN ('user','assistant') ORDER BY seq,id""", (sid,)):
            msg = json.loads(raw)
            if role == 'user':
                human = isinstance(msg.get('agents'), list)
                text = msg.get('text', '')
                if not human or text.lstrip().startswith(INJECTED):
                    continue
            elif human and msg.get('finish') and msg.get('finish') != 'tool-calls':
                text = '\n\n'.join(x['text'] for x in msg.get('content', [])
                                   if x.get('type') == 'text' and isinstance(x.get('text'), str))
            else:
                continue
            if text.strip():
                messages.append(dict(id=mid, role=role, timestamp=ts/1000, text=text))
        if not any(m['role'] == 'user' for m in messages):
            continue
        doc = dict(source='opencode', session_id=sid, title=title or 'Untitled',
                   date=created/1000, messages=messages,
                   coverage='UI user text and completed assistant text only; excludes tools, files, reasoning, background and forked sessions')
        meta = {k: v for k, v in doc.items() if k != 'messages'}
        raw = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in [meta, *messages])
        docs[sid] = doc, raw.encode()
        stats.update(m['role'] for m in messages)
    return docs, stats


def sync(path):
    os.umask(0o077)
    with b.writer_lock(60):
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            docs, stats = collect(db)
        results = p.archive_records(docs) if docs else []
        report = dict(at=b.now(), sessions=len(results), messages=dict(stats),
                      versions=dict(Counter(r['status'] for r in results)))
        p.write(b.STATE/'opencode-last-run.json', p.encode(report))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', type=Path, required=True)
    print(json.dumps(sync(parser.parse_args().db)))
