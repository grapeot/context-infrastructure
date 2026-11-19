"""Loopback-only dense BGE-M3 endpoint; all model files must already be local."""
import argparse
import base64
import json
import hashlib
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

MODEL_ID = 'BAAI/bge-m3@5617a9f61b028005a4858fdac845db406aefb181'


def verify_model(model_path):
    folder = Path(model_path).resolve()
    receipt = json.loads((folder.parent.parent / 'model-install.json').read_text())
    if (receipt['repository'] != 'BAAI/bge-m3' or receipt['revision'] != MODEL_ID.split('@')[1]
            or Path(receipt['path']).resolve() != folder):
        raise ValueError('Model installation does not match the declared identity')
    files = receipt.get('files', {})
    if not {'pytorch_model.bin', 'config.json', 'tokenizer.json', 'modules.json', '1_Pooling/config.json'} <= files.keys():
        raise ValueError('Model installation verification is incomplete')
    for name, expected in files.items():
        path = (folder / name).resolve()
        if not path.is_relative_to(folder):
            raise ValueError('Invalid model file path')
        with path.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != expected:
                raise ValueError('Model installation checksum mismatch')
    return folder

def validate_request(payload, model_name):
    if payload.get('model') != model_name:
        raise ValueError('Unknown model')
    texts = payload.get('input')
    if isinstance(texts, str):
        texts = [texts]
    if not isinstance(texts, list) or not 1 <= len(texts) <= 32:
        raise ValueError('Expected 1..32 text inputs')
    if any(not isinstance(text, str) or len(text) > 32000 for text in texts):
        raise ValueError('Expected text strings of at most 32000 characters')
    encoding = payload.get('encoding_format', 'float')
    if encoding not in ('float', 'base64'):
        raise ValueError('Unsupported encoding format')
    return texts, encoding


def serve(model_path, model_name=MODEL_ID, port=7998, threads=2):
    # No Hub access, telemetry, remote code, or cloud fallback in the serving process.
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
                      HF_HUB_DISABLE_TELEMETRY='1', TOKENIZERS_PARALLELISM='false')
    model_path = verify_model(model_path)
    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    model = SentenceTransformer(str(model_path), device='cpu', local_files_only=True,
                                trust_remote_code=False)
    gate = Lock()
    metrics = dict(requests=0, texts=0, tokens=0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Request/query content must never enter access logs.

        def respond(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == '/health':
                self.respond(200, dict(status='ready', model=model_name, dimension=1024,
                                       device='cpu', threads=threads, **metrics))
            elif self.path == '/v1/models':
                self.respond(200, dict(object='list', data=[dict(id=model_name, object='model', owned_by='local')]))
            else:
                self.respond(404, dict(error='Not found'))

        def do_POST(self):
            if self.headers.get('Origin'):
                return self.respond(403, dict(error='Browser-origin requests are not supported'))
            if self.path != '/v1/embeddings':
                return self.respond(404, dict(error='Not found'))
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 2_000_000:
                    raise ValueError('Invalid body size')
                texts, encoding = validate_request(json.loads(self.rfile.read(size)), model_name)
                # Return overload promptly rather than retaining arbitrarily many private requests.
                if not gate.acquire(timeout=1):
                    return self.respond(429, dict(error=dict(message='Local inference busy')))
                try:
                    tokens = model.tokenizer(texts, truncation=False, add_special_tokens=True)['input_ids']
                    if any(len(row) > model.max_seq_length for row in tokens):
                        raise ValueError('Input exceeds model token limit; split the source')
                    batch_size = 1 if max(map(len, tokens)) > 2048 else 2
                    vectors = model.encode(texts, batch_size=batch_size, normalize_embeddings=True,
                                           show_progress_bar=False, convert_to_numpy=True)
                    count = sum(map(len, tokens))
                    metrics['requests'] += 1
                    metrics['texts'] += len(texts)
                    metrics['tokens'] += count
                finally:
                    gate.release()
                data = []
                for i, vector in enumerate(vectors):
                    value = (base64.b64encode(np.asarray(vector, dtype='<f4').tobytes()).decode()
                             if encoding == 'base64' else vector.tolist())
                    data.append(dict(object='embedding', index=i, embedding=value))
                self.respond(200, dict(object='list', data=data, model=model_name,
                                       usage=dict(prompt_tokens=count, total_tokens=count)))
            except (ValueError, TypeError, AttributeError):
                self.respond(400, dict(error=dict(message='Invalid embedding input')))
            except Exception:
                # Exception text can include user input, so return a fixed error.
                self.respond(500, dict(error=dict(message='Local embedding inference failed')))

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    print(json.dumps(dict(event='ready', model=model_name, port=port)), flush=True)
    server.serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-path', required=True)
    parser.add_argument('--port', type=int, default=7998)
    parser.add_argument('--threads', type=int, default=2)
    args = parser.parse_args()
    serve(args.model_path, port=args.port, threads=args.threads)
