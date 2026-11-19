"""Explicit local Notes sources, imported by the existing archive sync job.

Exported Markdown has no reliable chat roles. Keep it unknown, losslessly,
and let Observer establish attribution from the text rather than inventing users.
"""
import hashlib
import os
from pathlib import Path

from . import pipeline as p


def sync():
    """Caller holds background.writer_lock; absent registry is a no-op."""
    registry = p.MEMORY / 'background/notes-sources.json'
    if not registry.exists():
        return {'status': 'not_configured', 'changed': 0}
    found, errors, skipped = {}, [], []
    for source in p.read(registry).get('sources', []):
        supplied = Path(source['root'])
        root = supplied.resolve()
        if (not supplied.is_absolute() or supplied.is_symlink() or
                not root.is_relative_to((p.ROOT / 'contexts/memory/notes_ingest').resolve())):
            raise ValueError('Notes roots must be explicit private local archive directories')
        if not root.is_dir():
            errors.append({'source': source['id'], 'reason': 'registered root absent'})
            continue
        excludes = set(source.get('exclude', []))
        for parent, directories, filenames in os.walk(root, followlinks=False):
            directories[:] = sorted(d for d in directories if not d.startswith('.') and
                                    not (Path(parent) / d).is_symlink())
            for name in sorted(filenames):
                path = Path(parent) / name
                if name.startswith('.') or path.is_symlink() or path.suffix.lower() != '.md':
                    continue
                relative = path.relative_to(root).as_posix()
                if relative in excludes:
                    skipped.append({'source': source['id'], 'path': relative, 'reason': 'private exclusion'})
                    continue
                try:
                    raw = path.read_bytes()
                    text = raw.decode('utf-8')
                    # Path identity distinguishes copies; content changes yield new immutable versions.
                    sid = source['id'] + ':' + relative
                    doc = dict(source='apple_notes', session_id=sid, title=path.stem,
                               date=None, coverage='exported Markdown; roles unknown; attachments on demand',
                               note_provenance={'device': source['id'], 'original': str(path),
                                                'sha256': hashlib.sha256(raw).hexdigest()},
                               messages=[dict(id='note-text', role='unknown', text=text)])
                    if sid in found:
                        raise ValueError('Duplicate registered Notes source identity')
                    found[sid] = (doc, raw)
                except (OSError, UnicodeError) as exc:
                    errors.append({'source': source['id'], 'path': relative, 'reason': type(exc).__name__})
    results = p.archive_records(found) if found else []
    report = {'status': 'partial' if errors else 'ok', 'registered': len(results),
              'changed': sum(x['status'] == 'imported' for x in results),
              'excluded': skipped, 'errors': errors}
    p.write(registry.with_name('notes-last-run.json'), p.encode(report))
    return report


def main():
    from .background import writer_lock
    os.umask(0o077)
    with writer_lock(timeout=30):
        report = sync()
    # Details, including filenames, stay in the private report.
    print(p.encode({k: v for k, v in report.items() if k not in ('excluded', 'errors')}))


if __name__ == '__main__':
    main()
