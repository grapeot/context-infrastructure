"""Explicit evaluation-model download; never opens audio or starts inference."""

import argparse
import json
import os
from urllib.request import Request, urlopen

from .__main__ import PACKAGE, STATE, read, sha256

MODELS = ('whisper-tiny', 'parakeet-tdt-0.6b-v3')
CHOICES = MODELS + ('sensevoice-small', 'qwen3-asr-0.6b', 'qwen3-asr-1.7b')
ASSETS = STATE / 'asr/evaluation/.cache/models'


def fetch(url, path, size, expected):
    if path.is_file() and sha256(path) == expected:
        return
    partial = path.with_suffix(path.suffix + '.partial')
    offset = partial.stat().st_size if partial.exists() else 0
    if offset >= size:
        if offset == size and sha256(partial) == expected:
            partial.replace(path)
            return
        partial.write_bytes(b'')
        offset = 0
    while offset < size:
        end = min(offset + 16 * 1024 * 1024, size) - 1
        headers = {'Range': f'bytes={offset}-{end}'} if size > 16 * 1024 * 1024 else {}
        for attempt in range(4):
            try:
                url_variant = url + '?download=true' if headers else url
                with urlopen(Request(url_variant, headers=headers), timeout=80) as response:
                    if headers and response.headers.get('Content-Range') != f'bytes {offset}-{end}/{size}':
                        raise OSError('Unexpected download range')
                    block = response.read(end - offset + 2)
                    if len(block) != end - offset + 1:
                        raise OSError('Incomplete download range')
                break
            except OSError:
                if attempt == 3:
                    raise
        with partial.open('ab') as handle:
            handle.write(block)
        offset = end + 1
    if sha256(partial) != expected:
        raise ValueError(f'SHA-256 check failed for {path.name}')
    partial.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', action='append', choices=CHOICES)
    args = parser.parse_args()
    os.umask(0o077)
    catalog = read(PACKAGE / 'models.json')['models']
    for model_id in dict.fromkeys(args.model or MODELS):
        model = catalog[model_id]
        repo, revision = model['repository'], model['revision']
        with urlopen(f'https://huggingface.co/api/models/{repo}/revision/{revision}?blobs=true', timeout=60) as res:
            data = json.load(res)
        if data['sha'] != revision:
            raise ValueError('Model registry revision mismatch')
        inventory = {f['rfilename']: f for f in data['siblings']}
        root = ASSETS / model_id
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        for filename, digest in model['files_sha256'].items():
            path = root / filename
            relative = path.relative_to(root)
            if '..' in relative.parts or path.resolve() != path or path.with_suffix(path.suffix + '.partial').is_symlink():
                raise ValueError('Invalid model artifact path')
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            fetch(f'https://huggingface.co/{repo}/resolve/{revision}/{filename}',
                  path, inventory[filename]['size'], digest)
        print(f'{model_id}: verified pinned files', flush=True)


if __name__ == '__main__':
    main()
