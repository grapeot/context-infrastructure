"""Owned stdio Codex app-server; independent ephemeral thread for every extraction."""
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid

from . import background as b, pipeline as p


class AppServer:
    def __init__(self, config=None):
        self.config = config or {}
        self.folder = b.STATE / 'model-runs' / ('appserver-' + uuid.uuid4().hex)
        self.folder.mkdir(parents=True, mode=0o700)
        self.workdir = tempfile.TemporaryDirectory(prefix='context-appserver-')
        self.messages = queue.Queue()
        self.pending = []
        self.sequence = 0
        binary = self.config.get('binary') or shutil.which('codex')
        if not binary:
            raise RuntimeError('Codex binary unavailable')
        command = [binary, 'app-server', '--listen', 'stdio://',
                   '-c', 'project_doc_max_bytes=0', '-c', 'web_search="disabled"']
        # This server has no tools, including user-configured MCP servers.
        import tomllib
        user_config = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
        settings = tomllib.loads(user_config.read_text()) if user_config.exists() else {}
        for name in settings.get('mcp_servers', {}):
            if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                raise ValueError('Unsupported MCP config key; refusing to start with tools enabled')
            command.extend(['-c', 'mcp_servers.' + name + '.enabled=false'])
        for feature in ('shell_tool', 'unified_exec', 'apps', 'browser_use', 'computer_use',
                        'multi_agent', 'hooks', 'memories', 'image_generation', 'remote_plugin'):
            command.extend(['--disable', feature])
        self.stderr = (self.folder / 'stderr.log').open('w')
        self.events = (self.folder / 'events.jsonl').open('w')
        env = dict(os.environ)
        env.pop('CODEX_THREAD_ID', None)
        started = time.monotonic()
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.stderr, text=True, bufsize=1, cwd=self.workdir.name,
            env=env, start_new_session=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.initialized = self.request('initialize', {'clientInfo': {
                'name': 'context_private_extractor', 'title': 'Context private extractor', 'version': '1.0'},
                'capabilities': {'experimentalApi': False}}, timeout=60)
            self.send({'method': 'initialized', 'params': {}})
        except Exception:
            self.close()
            raise
        self.startup_seconds = time.monotonic() - started

    def _read(self):
        try:
            for line in self.process.stdout:
                self.events.write(line)
                self.events.flush()
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.messages.put(None)

    def send(self, message):
        self.process.stdin.write(p.encode(message).replace('\n', ' ') + '\n')
        self.process.stdin.flush()

    def receive(self, timeout):
        if timeout <= 0:
            raise TimeoutError('Codex app-server deadline exceeded')
        try:
            message = self.messages.get(timeout=max(0.001, timeout))
        except queue.Empty:
            raise TimeoutError('Codex app-server response timed out: ' + str(self.folder))
        if message is None:
            raise RuntimeError('Codex app-server exited: ' + str(self.folder))
        if 'id' in message and 'method' in message:
            # Never approve tools or elicitation on behalf of historical sources.
            self.send({'id': message['id'], 'error': {'code': -32601,
                       'message': 'Text-only client does not authorize tool or approval requests'}})
            raise RuntimeError('Unexpected server request: ' + str(message['method']))
        return message

    def request(self, method, params, timeout=60):
        self.sequence += 1
        ident = self.sequence
        self.send({'id': ident, 'method': method, 'params': params})
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(deadline - time.monotonic())
            if message.get('id') == ident:
                if 'error' in message:
                    raise RuntimeError('Codex RPC error: ' + p.encode(message['error']))
                return message['result']
            self.pending.append(message)

    def generate(self, prompt, title, schema):
        started = time.monotonic()
        params = {'cwd': self.workdir.name, 'ephemeral': True, 'sandbox': 'read-only',
                  'config': {'service_tier': None}, 'approvalPolicy': 'never'}
        if self.config.get('model'):
            params['model'] = self.config['model']
        thread = self.request('thread/start', params)
        thread_id = thread['thread']['id']
        model_id = thread.get('model')
        config = dict(self.config)
        turn_params = {'threadId': thread_id, 'input': [
            {'type': 'text', 'text': prompt, 'text_elements': []}], 'outputSchema': schema}
        if config.get('effort'):
            turn_params['effort'] = config['effort']
        turn = self.request('turn/start', turn_params)
        turn_id = turn['turn']['id']
        deadline = time.monotonic() + config.get('timeout_seconds', 900)
        text, usage, actions, first_delta = None, None, [], None
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Codex app-server turn deadline exceeded')
                message = self.pending.pop(0) if self.pending else self.receive(deadline - time.monotonic())
                method = message.get('method')
                data = message.get('params', {})
                if data.get('threadId') not in (None, thread_id):
                    continue
                if method == 'thread/tokenUsage/updated':
                    usage = data['tokenUsage'].get('last')
                if method == 'item/agentMessage/delta' and first_delta is None:
                    first_delta = time.monotonic() - started
                if method == 'item/completed':
                    item = data.get('item', {})
                    if item.get('type') == 'agentMessage':
                        text = item.get('text')
                    elif item.get('type') not in ('reasoning', 'userMessage'):
                        actions.append(item.get('type'))
                if method == 'turn/completed':
                    if data.get('turn', {}).get('status') != 'completed':
                        raise RuntimeError('Codex turn did not complete: ' + p.encode(data.get('turn')))
                    break
            if actions or text is None:
                raise RuntimeError('Unexpected tool activity or missing final output')
            result = json.loads(text)
            if not isinstance(result, dict):
                raise ValueError('App-server response must be an object')
            normalized_usage = None if usage is None else {
                'input_tokens': usage.get('inputTokens'), 'cached_input_tokens': usage.get('cachedInputTokens'),
                'output_tokens': usage.get('outputTokens'), 'reasoning_output_tokens': usage.get('reasoningOutputTokens')}
            run = {'backend': 'codex_appserver', 'model': model_id or config.get('model'),
                   'session_id': thread_id, 'usage': normalized_usage, 'tool_activity': actions,
                   'logs': str(self.folder), 'elapsed_seconds': time.monotonic() - started,
                   'first_delta_seconds': first_delta, 'ephemeral': True}
            p.write(self.folder / (thread_id + '-result.json'), p.encode({'result': result, 'run': run}))
            return result, run
        except Exception:
            try:
                self.request('turn/interrupt', {'threadId': thread_id, 'turnId': turn_id}, timeout=10)
            except Exception:
                self.close()
            raise
        finally:
            # Unload each independent thread; never grow history across chats.
            try:
                self.request('thread/unsubscribe', {'threadId': thread_id}, timeout=10)
            except Exception:
                pass

    def close(self):
        if getattr(self, 'process', None):
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait()
            self.reader.join(timeout=2)
            self.process.stdin.close()
            self.process.stdout.close()
        self.events.close()
        self.stderr.close()
        self.workdir.cleanup()
