"""Manual local full-text search over published Plaud background transcripts."""

import argparse
from contextlib import closing
from datetime import datetime
from getpass import GetPassWarning, getpass
import hashlib
from html import escape
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unicodedata
import warnings

from . import __main__ as manual
from .background import paths, validate_segments
from .background_worker import BLOCK, MARGIN, RATE


class Rejected(ValueError):
    """A source failed admission, without exposing its contents."""


class OutsideWindow(Rejected):
    pass


def require(condition):
    if not condition:
        raise Rejected()


def regular(path):
    require(stat.S_ISREG(path.lstat().st_mode))
    return path


def object_json(raw):
    value = json.loads(raw)
    require(isinstance(value, dict))
    return value


def instant(value):
    result = datetime.fromisoformat(value)
    require(result.utcoffset() is not None)
    return result


def published(state, job, since):
    """Read only the final publication, not plans, retries or checkpoints."""
    key = job.name
    require(not job.is_symlink() and not (state / 'archive').is_symlink())
    archive = state / 'archive' / key
    require(not archive.is_symlink())
    archived = object_json(regular(archive / 'receipt.json').read_bytes())
    meta = archived['metadata']
    recorded = meta.get('start_at_ms') or meta.get('created_at_ms')
    saved = instant(archived['saved_at'])
    require(type(recorded) is int)
    # Same recording/acceptance cutoff as the background queue, even when paused.
    if saved < since or recorded < since.timestamp() * 1000:
        raise OutsideWindow()
    recording, obj, content = meta['file_id'], archived['object_id'], archived['content_version']
    require(all(isinstance(x, str) and x for x in (recording, obj)) and content is not None)
    recording.encode('utf-8')
    require(hashlib.sha256(json.dumps([recording, obj, content]).encode()).hexdigest() == key)

    receipt_raw = regular(job / 'receipt.json').read_bytes()
    receipt = object_json(receipt_raw)
    require(receipt['status'] == 'completed' and instant(receipt['finished_at']) >= max(saved, since))
    total, chunks = receipt['samples'], receipt['chunks']
    require(type(total) is int and total > 0 and type(chunks) is int and
            0 < chunks <= total <= chunks * (BLOCK + MARGIN))
    model = receipt['planned_model']
    require(isinstance(model, str) and model and receipt['route']['model_id'] == model
            and manual.HEX.fullmatch(receipt['route']['job_identity']))

    audio, source = manual.archive_source(state, key)
    require(receipt['source'] == source and
            abs(total - round(source['duration_seconds'] * RATE)) <= RATE // 10)
    raw = regular(job / 'transcript.json').read_bytes()
    hashes = receipt['artifact_sha256']
    require(hashlib.sha256(raw).hexdigest() == hashes['transcript.json'] and
            manual.sha256(regular(job / 'review.html')) == hashes['review.html'])
    doc = object_json(raw)
    require(doc['source'] == source and doc['planned_model'] == model and
            doc['timestamp_basis'] == 'original_audio_seconds' and isinstance(doc['segments'], list))
    segments = doc['segments']
    validate_segments(segments, 0, total)
    actual = receipt['actual_models']
    require(isinstance(actual, list) and all(isinstance(m, str) and m for m in actual))
    for part in segments:
        a, b = part['start_sample'], part['end_sample']
        require(type(a) is int and type(b) is int and part['model'] in actual and
                part['start_seconds'] == round(a / RATE, 3) and part['end_seconds'] == round(b / RATE, 3)
                and '\0' not in part['text'])
        part['text'].encode('utf-8')
    # Identity of the complete publication, including the transcript hash and route.
    return recording, hashlib.sha256(receipt_raw).hexdigest(), recorded, segments


def scan(state, counts):
    require(not state.is_symlink() and not (state / 'asr').is_symlink())
    root = paths(state)
    since = instant(object_json(regular(root / 'control.json').read_bytes())['enabled_at'])
    for job in sorted((root / 'runs').iterdir()):
        if not manual.HEX.fullmatch(job.name):
            continue
        try:
            require(not job.is_symlink() and job.is_dir())
            receipt = job / 'receipt.json'
            if not receipt.exists() and not receipt.is_symlink():
                counts['pending'] += 1
                continue
            row = published(state, job, since)
        except OutsideWindow:
            counts['outside_window'] += 1
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            counts['rejected'] += 1
        else:
            counts['eligible'] += 1
            yield job.name, row


def cache_dir(state, *, create=False):
    require(not state.is_symlink())
    base = state / '.cache'
    folder = base / 'search'
    for path in (base, folder):
        require(not path.is_symlink())
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
    return folder


def connect(state, *, write=False):
    db = cache_dir(state, create=write) / 'search.sqlite3'
    if write:
        try:
            os.close(os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    for path in [db, *(db.with_name(db.name + suffix) for suffix in ('-journal', '-wal', '-shm'))]:
        if path != db and not path.exists() and not path.is_symlink():
            continue
        info = regular(path).stat()
        require(info.st_nlink == 1 and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    mode = 'rw' if write else 'ro'
    return sqlite3.connect(f'{db.as_uri()}?mode={mode}', uri=True, timeout=60)


def folded(text):
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', text).casefold())


def refresh(state=manual.STATE, *, check=False):
    counts = dict(eligible=0, pending=0, outside_window=0, rejected=0)
    if check:
        for _ in scan(state, counts):
            pass
        return counts
    with closing(connect(state, write=True)) as db, db:
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS versions (archive_key TEXT PRIMARY KEY, '
                   'recording TEXT NOT NULL, version TEXT NOT NULL, recorded INTEGER NOT NULL)')
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS segments USING fts5("
                   "archive_key UNINDEXED, ordinal UNINDEXED, start_sample UNINDEXED, end_sample UNINDEXED, "
                   "granularity UNINDEXED, text UNINDEXED, folded, tokenize='trigram case_sensitive 1')")
        old = dict(db.execute('SELECT archive_key, version FROM versions'))
        updated = 0
        for key, (recording, version, recorded, segments) in scan(state, counts):
            if old.pop(key, None) == version:
                continue
            db.execute('DELETE FROM segments WHERE archive_key=?', (key,))
            db.executemany('INSERT INTO segments VALUES (?,?,?,?,?,?,?)', (
                (key, i, s['start_sample'], s['end_sample'], s['granularity'], s['text'], folded(s['text']))
                for i, s in enumerate(segments) if s['text'].strip()))
            db.execute('INSERT OR REPLACE INTO versions VALUES (?,?,?,?)', (key, recording, version, recorded))
            updated += 1
        # If files disappear or fail verification, retire their derived rows only.
        db.executemany('DELETE FROM segments WHERE archive_key=?', ((key,) for key in old))
        db.executemany('DELETE FROM versions WHERE archive_key=?', ((key,) for key in old))
        count = db.execute('SELECT count(*) FROM segments').fetchone()[0]
    return dict(counts, updated=updated, removed=len(old), segments=count)


def search(state, query, limit=30):
    needle = folded(query.strip())
    require(0 < len(needle) <= 512 and '\0' not in needle and 1 <= limit <= 100)
    sql = ('SELECT v.recording, v.archive_key, v.version, s.start_sample, s.end_sample, s.granularity, s.text '
           'FROM segments s JOIN versions v ON v.archive_key=s.archive_key WHERE instr(s.folded, ?) > 0')
    params = [needle]
    if len(needle) >= 3:
        # Quote the entire literal for FTS; short needles use the same literal predicate without FTS.
        sql += ' AND s.folded MATCH ?'
        params.append('"' + needle.replace('"', '""') + '"')
    sql += ' ORDER BY v.recorded DESC, v.archive_key, s.ordinal LIMIT ?'
    with closing(connect(state)) as db:
        db.execute('PRAGMA temp_store=MEMORY')
        return db.execute(sql, [*params, limit]).fetchall()


def render(state, rows):
    items = []
    for recording, key, version, first, last, granularity, text in rows:
        require(manual.HEX.fullmatch(key) and manual.HEX.fullmatch(version))
        start, end = first / RATE, last / RATE
        original = (state / 'archive' / key / 'original.audio').as_uri()
        media = f'{original}#t={start:.6f},{end:.6f}' if last > first else f'{original}#t={start:.6f}'
        review = (state / 'asr/background/runs' / key / 'review.html').as_uri()
        label = '切片级' if granularity == 'vad_slice' else '模型分段级'
        items.append(f'<section><p>{escape(text)}</p><p>{start:.3f}–{end:.3f} 秒 · {label}</p>'
                     f'<audio controls preload="none"><source src="{escape(media)}" type="audio/ogg"></audio>'
                     f'<p><a href="{escape(review)}">打开转写回听页</a> · '
                     f'<a href="{escape(media)}">打开原音时间位置</a></p>'
                     f'<details><summary>溯源</summary><p>录音：{escape(recording)}<br>归档：{key}'
                     f'<br>转写版本：{version}</p></details></section>')
    return ('<!doctype html>\n<html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; media-src file:; '
            'base-uri \'none\'; form-action \'none\'">'
            '<title>Plaud 本机录音搜索</title><h1>Plaud 本机录音搜索</h1>'
            '<p>未经人工校对。播放从片段起点开始；不支持时间链接时，请打开转写回听页，点对应时间。</p>'
            f'<p>本页 {len(items)} 条匹配</p>{"<hr>".join(items)}</html>\n')


def report(state, rows):
    folder = cache_dir(state)
    result = folder / 'results.html'
    data = render(state, rows)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temp.replace(result)
        finally:
            temp.unlink(missing_ok=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    refresh_parser = commands.add_parser('refresh', help='validate and incrementally refresh the private index')
    refresh_parser.add_argument('--check', action='store_true', help='report eligibility counts without writing')
    query_parser = commands.add_parser('query', help='prompt locally and write a private HTML result page')
    query_parser.add_argument('--limit', type=int, choices=range(1, 101), default=30, metavar='1–100')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == 'refresh':
            print(json.dumps(refresh(check=args.check)))
        else:
            if not sys.stdin.isatty() or not sys.stderr.isatty():
                print('Run query in your local terminal; no piped input.', file=sys.stderr)
                return 1
            with warnings.catch_warnings():
                warnings.simplefilter('error', GetPassWarning)
                query = getpass('本机查询词（不回显）：')
            rows = search(manual.STATE, query, args.limit)
            print(f'{len(rows)} matches. Open locally: {report(manual.STATE, rows).as_uri()}')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError,
            sqlite3.Error, EOFError, GetPassWarning, KeyboardInterrupt):
        print('Plaud search did not complete. Check local setup, inputs and cache; run refresh before query.',
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
