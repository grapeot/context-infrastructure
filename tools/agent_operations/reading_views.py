"""Lossless, bounded pages for native file tools that truncate long lines.

This is a display adapter only: message text is partitioned into exact string
segments, with original source hashes and explicit segment coordinates.
"""
import json
from pathlib import Path


def source_layout(relative, version, runs):
    """Pin each source version to its first layout, including in-flight runs."""
    for receipt in sorted(runs.glob('*/receipt.json')):
        record = json.loads(receipt.read_text())
        if record.get('stage') != 'history':
            continue
        for index, (path, sha) in enumerate(record.get('selected', [])):
            if path == relative and sha == version:
                guide = Path(record['folder']) / 'readable' / f'source_{index + 1:02d}' / 'index.json'
                if guide.exists():
                    return json.loads(guide.read_text()).get('page_layout', 'legacy-12')
    return 'wide-v1'


def create_view(source: Path, destination: Path, layout='legacy-12'):
    if layout not in ('legacy-12', 'wide-v1'):
        raise ValueError('Unknown reading layout')
    document = json.loads(source.read_text())
    destination.mkdir(parents=True, exist_ok=True)
    pages = []
    lines = []
    page_chars = page_bytes = 0

    def flush():
        nonlocal page_chars, page_bytes
        if lines:
            page = destination / f'page_{len(pages) + 1:04d}.jsonl'
            page.write_text('\n'.join(lines) + '\n')
            pages.append(str(page))
            lines.clear()
            page_chars = page_bytes = 0

    for index, message in enumerate(document.get('messages', [])):
        text = message.get('text', '')
        if not isinstance(text, str):
            raise TypeError('Normalized message text must be a string')
        count = max(1, (len(text) + 299) // 300)
        for segment in range(count):
            record = {'message_index': index, 'message_id': message.get('id'),
                      'role': message.get('role'), 'segment': segment,
                      'segments': count, 'text': text[segment * 300:(segment + 1) * 300]}
            line = json.dumps(record, ensure_ascii=False)
            # JSON permits these inside strings, but splitlines/native readers
            # treat them as line boundaries. Escape only the display encoding;
            # json.loads still restores the exact original message text.
            for separator in ('\u0085', '\u2028', '\u2029'):
                line = line.replace(separator, '\\u%04x' % ord(separator))
            if len(line) > 1900:
                raise ValueError('Display record exceeds safe native read line length')
            size_chars, size_bytes = len(line) + 1, len(line.encode()) + 1
            if layout == 'wide-v1' and lines and (page_chars + size_chars > 9000 or
                                                  page_bytes + size_bytes >= 22000):
                flush()
            lines.append(line)
            page_chars += size_chars
            page_bytes += size_bytes
            if layout == 'legacy-12' and len(lines) == 12:
                flush()
    flush()
    metadata = {key: value for key, value in document.items() if key != 'messages'}
    result = {'source': str(source), 'metadata': metadata, 'page_layout': layout,
              'message_count': len(document.get('messages', [])), 'pages': pages,
              'encoding': 'JSONL string segments; concatenate decoded text in message_index/segment order. No text omitted or rewritten.',
              'coverage': 'Same normalized snapshot coverage as source; does not recover original omissions or non-text attachments.'}
    (destination / 'index.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    return result


def verify_view(source: Path, view):
    """Verify exact message text and speaker attribution, plus native tool bounds."""
    original = json.loads(source.read_text()).get('messages', [])
    restored = [[] for _ in original]
    for page in view['pages']:
        payload = Path(page).read_text()
        assert len(payload.encode()) < 24000
        for line in payload.splitlines():
            assert len(line) <= 1900
            record = json.loads(line)
            index = record['message_index']
            assert record['message_id'] == original[index].get('id')
            assert record['role'] == original[index].get('role')
            assert record['segment'] == len(restored[index])
            restored[index].append(record['text'])
    assert [''.join(parts) for parts in restored] == [m.get('text', '') for m in original]


def cumulative_coverage(selected, folder, runs, root, current_tools=()):
    """Union successful native reads of identical pages across immutable runs.

    A claim in model text is never sufficient. Source version, generated page
    bytes, and actual tool read ranges must all match the current view.
    """
    import hashlib
    selected = dict(selected)
    expected = {}
    result = {relative: {} for relative in selected}
    for index, relative in enumerate(selected):
        guide = json.loads((folder / 'readable' / f'source_{index + 1:02d}' / 'index.json').read_text())
        expected[relative] = {Path(page).name: hashlib.sha256(Path(page).read_bytes()).hexdigest()
                              for page in guide['pages']}
    records = []
    for receipt in sorted(runs.glob('*/receipt.json')):
        record = json.loads(receipt.read_text())
        if record.get('stage') == 'history' and record.get('status') == 'completed':
            records.append(record)
    records.append({'selected': list(selected.items()), 'folder': str(folder), 'tools': current_tools})
    for record in records:
        prior_folder = Path(record['folder'])
        read_ranges = {}
        for tool in record.get('tools', []):
            args = tool.get('input', {})
            if tool.get('tool') != 'read' or tool.get('status') != 'completed' or not args.get('filePath'):
                continue
            path = Path(args['filePath'])
            path = path if path.is_absolute() else root / path
            start = max(1, args.get('offset') or 1)
            count = args.get('limit') or 2000
            read_ranges.setdefault(str(path), []).append((start, start + count))
        for index, (relative, version) in enumerate(record.get('selected', [])):
            if selected.get(relative) != version:
                continue
            guide_path = prior_folder / 'readable' / f'source_{index + 1:02d}' / 'index.json'
            if not guide_path.exists():
                continue
            guide = json.loads(guide_path.read_text())
            for filename in guide['pages']:
                page = Path(filename)
                intervals = read_ranges.get(str(page))
                if not intervals or page.name not in expected[relative] or not page.exists():
                    continue
                payload = page.read_bytes()
                if hashlib.sha256(payload).hexdigest() != expected[relative][page.name]:
                    continue
                lines = len(payload.decode().splitlines())
                if all(any(start <= line < end for start, end in intervals) for line in range(1, lines + 1)):
                    result[relative].setdefault(page.name, []).append(str(prior_folder))
    return result
