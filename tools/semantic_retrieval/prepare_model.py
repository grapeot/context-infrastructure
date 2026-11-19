"""Download official pinned BGE-M3 files and verify every file against Hub metadata."""
import hashlib
import json
from pathlib import Path
import time
import urllib.request

REVISION = '5617a9f61b028005a4858fdac845db406aefb181'
SELECTED = {'config.json', 'pytorch_model.bin', 'modules.json', 'sentence_bert_config.json',
            'config_sentence_transformers.json', 'tokenizer.json', 'tokenizer_config.json',
            'special_tokens_map.json', 'sentencepiece.bpe.model', '1_Pooling/config.json'}


def matches(path, entry):
    if not path.is_file():
        return False
    if entry.get('lfs', {}).get('sha256'):
        with path.open('rb') as handle:
            return hashlib.file_digest(handle, 'sha256').hexdigest() == entry['lfs']['sha256']
    content = path.read_bytes()
    git_blob = b'blob ' + str(len(content)).encode() + b'\0' + content
    return hashlib.sha1(git_blob).hexdigest() == entry['blobId']


def main():
    root = Path(__file__).resolve().parents[2] / 'contexts/memory/chat_context/semantic_search'
    url = f'https://huggingface.co/api/models/BAAI/bge-m3/revision/{REVISION}?blobs=true'
    with urllib.request.urlopen(url, timeout=60) as response:
        meta = json.load(response)
    assert meta['sha'] == REVISION
    folder = root / 'models' / REVISION
    folder.mkdir(parents=True, exist_ok=True)
    fingerprints = {}
    for entry in meta['siblings']:
        name = entry['rfilename']
        if name not in SELECTED:
            continue
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not matches(target, entry):
            print('Downloading', name, flush=True)
            for attempt in range(4):
                try:
                    partial = target.with_suffix(target.suffix + '.part')
                    url = f'https://huggingface.co/BAAI/bge-m3/resolve/{REVISION}/{name}'
                    with urllib.request.urlopen(url, timeout=90) as response, partial.open('wb') as output:
                        while chunk := response.read(4 * 1024 * 1024):
                            output.write(chunk)
                    if not matches(partial, entry):
                        raise ValueError('Model file checksum mismatch')
                    partial.replace(target)
                    break
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(3)
        with target.open('rb') as handle:
            fingerprints[name] = hashlib.file_digest(handle, 'sha256').hexdigest()
    assert {'pytorch_model.bin', 'config.json', 'tokenizer.json', 'modules.json', '1_Pooling/config.json'} <= fingerprints.keys()
    receipt = dict(repository='BAAI/bge-m3', revision=REVISION, path=str(folder), files=fingerprints)
    temporary = root / 'model-install.tmp'
    temporary.write_text(json.dumps(receipt, indent=2))
    temporary.replace(root / 'model-install.json')
    print(json.dumps(dict(status='verified', revision=REVISION, files=len(fingerprints))), flush=True)


if __name__ == '__main__':
    main()
