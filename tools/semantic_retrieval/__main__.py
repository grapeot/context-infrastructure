"""Keep provider configuration and cache private; use current archive snapshots."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
from .documents import CATEGORIES, document_catalog

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'contexts/memory/chat_context/semantic_search'
CONFIG = STATE / 'config.json'
CLI = Path(__file__).parent / '.venv/bin/semantic-search'


def current_chat_files(source=None):
    if source and source not in ('chatgpt', 'codex', 'apple_notes'):
        return []
    manifest = json.loads((ROOT / 'contexts/ai_sessions/manifest.json').read_text())
    files = []
    archive = (ROOT / 'contexts/ai_sessions').resolve()
    for entry in manifest.values():
        if entry.get('source') not in ('chatgpt', 'codex', 'apple_notes') or source and entry['source'] != source:
            continue
        normalized = (ROOT / entry['normalized']).resolve()
        if not normalized.is_relative_to(archive):
            raise ValueError('Archive manifest path escapes private archive')
        transcript = normalized.with_name('transcript.md').resolve()
        if not transcript.is_relative_to(archive) or not transcript.is_file():
            raise ValueError('Current transcript is absent or outside archive')
        files.append(str(transcript))
    return sorted(set(files))


def current_files(source=None):
    return sorted(set(current_chat_files(source)) | set(document_catalog(ROOT, source)))


def invocation(action, config, file_list=None, query=None, top_k=10):
    # Explicit endpoint/model avoid accidentally using upstream's cloud default.
    if not config.get('base_url') or not config.get('model') or not config.get('provider'):
        raise ValueError('Embedding provider is not configured; no model request sent')
    command = [str(CLI), '--base-url', config['base_url'], '--model', config['model'],
               '--provider', config['provider'], action, '--cache-dir', str(STATE / 'cache')]
    if action in ('query', 'rebuild'):
        command += ['--file-list', str(file_list)]
    if action == 'query':
        command += ['--query', query, '--top-k', str(top_k), '--no-refresh']
    if action == 'rebuild':
        command += ['--workers', str(config.get('workers', 1)), '--batch-size', str(config.get('batch_size', 8)),
                    '--file-batch-size', str(config.get('file_batch_size', 1))]
    return command



def api_key_from_config(config):
    env_file = config.get('api_key_env_file')
    if env_file:
        from dotenv import dotenv_values
        key = dotenv_values(env_file, interpolate=False).get('OPENAI_API_KEY')
    elif config.get('api_key_file'):
        key = Path(config['api_key_file']).read_text().strip()
    elif config.get('provider') == 'local':
        key = 'local-service'
    else:
        key = None
    if not key or any(c.isspace() for c in key):
        raise ValueError('API credential is missing or invalid; save it using the local setup wizard.')
    return key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'files', 'rebuild', 'refresh', 'query', 'doctor'])
    parser.add_argument('--source', choices=['chatgpt', 'codex', 'apple_notes', *sorted(CATEGORIES)])
    parser.add_argument('--query')
    parser.add_argument('--top-k', type=int, default=10)
    args = parser.parse_args()
    if args.action == 'status':
        print(json.dumps({'component_installed': CLI.is_file(), 'provider_configured': CONFIG.is_file(),
            'current_transcripts': len(current_chat_files(args.source)),
            'current_documents': len(document_catalog(ROOT, args.source)),
            'current_files': len(current_files(args.source)),
            'cache_built': (STATE / 'cache/index.sqlite3').is_file(),
            'retrieval_verified': (STATE / 'acceptance.json').is_file()}, indent=2))
        return
    if args.action == 'files':
        print('\n'.join(current_files(args.source)))
        return
    if not CONFIG.is_file():
        parser.error('Embedding service selection/configuration is pending; no model request sent.')
    if args.action == 'refresh':
        result = subprocess.run([str(CLI.parent / 'python'), '-m', 'tools.semantic_retrieval.refresh'], cwd=ROOT)
        raise SystemExit(result.returncode)
    if args.action == 'query' and not args.query:
        parser.error('--query is required')
    config = json.loads(CONFIG.read_text())
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    # Never inherit a cloud fallback from an unrelated shell configuration.
    for key in list(env):
        if key.startswith('SEMANTIC_SEARCH_'):
            env.pop(key)
    env['SEMANTIC_SEARCH_CACHE_DIR'] = str(STATE / 'cache')
    try:
        env['OPENAI_API_KEY'] = api_key_from_config(config)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    # Explicit empty env prevents upstream's automatic .env discovery/fallback.
    with tempfile.TemporaryDirectory(prefix='request-', dir=STATE) as temp:
        empty = Path(temp) / 'empty.env'; empty.write_text('')
        listing = Path(temp) / 'files.txt'; listing.write_text('\n'.join(current_files(args.source))+'\n')
        command = invocation(args.action, config, listing, args.query, args.top_k)
        command[1:1] = ['--env-file', str(empty)]
        result = subprocess.run(command, env=env, cwd=ROOT)
    raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
