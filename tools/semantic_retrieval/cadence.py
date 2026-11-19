"""User-authorized temporary cadence for the existing semantic refresh job."""
import json
from datetime import datetime, timezone
import urllib.request
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'contexts/memory/chat_context/agentic'

MARKER = STATE / 'semantic-catchup-cadence.json'


def change_interval(seconds):
    # Refresh runs in the embedding venv; YAML belongs to the existing launcher runtime.
    result = subprocess.run([str(ROOT / '.venv/bin/python'), '-m', __name__, str(seconds)],
                            cwd=ROOT, capture_output=True, text=True, check=True, timeout=120)
    return json.loads(result.stdout)


def apply_interval(seconds):
    import yaml
    if seconds not in (60, 7200):
        raise ValueError('Expected semantic cadence of 60 or 7200 seconds')
    path = STATE / 'launcher.yaml'
    original = path.read_text()
    config = yaml.safe_load(original)
    config['periodic_jobs']['semantic_refresh']['schedule']['every_seconds'] = seconds
    request = urllib.request.Request('http://127.0.0.1:7997/periodic/reload', method='POST')
    try:
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        with urllib.request.urlopen(request, timeout=30):
            pass
        with urllib.request.urlopen('http://127.0.0.1:7997/periodic', timeout=30) as response:
            actual = json.load(response)
        expected = config['periodic_jobs']
        assert len(actual) == len(expected)
        for job in actual:
            for key, value in expected[job['label']]['schedule'].items():
                assert job['declared']['schedule'][key] == value
    except Exception:
        path.write_text(original)
        with urllib.request.urlopen(request, timeout=30):
            pass
        raise
    return actual


def restore_after_catchup():
    """Called only after refresh has re-read current sources and found no pending files."""
    if not MARKER.exists():
        return
    state = json.loads(MARKER.read_text())
    if state.get('status') != 'active':
        return
    actual = change_interval(7200)
    state.update(status='restored', restored_at=datetime.now(timezone.utc).isoformat(),
                 verified_interval_seconds=7200, periodic=actual)
    temporary = MARKER.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    temporary.replace(MARKER)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('seconds', type=int, choices=[60, 7200])
    print(json.dumps(apply_interval(parser.parse_args().seconds)))
