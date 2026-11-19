"""Read the dedicated Chrome window through its loopback debugging endpoint."""
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

from websockets.sync.client import connect

from . import background as b
from . import pipeline as p

CONFIG = b.STATE / 'opencode-context.json'
SID = re.compile(r'[a-zA-Z0-9_-]+')
SIDEBAR = """Array.from(document.querySelectorAll(
 '[data-sidebar-chatgpt-conversation-key] a[data-interactive-row-link]'
)).filter(a=>a.getBoundingClientRect().width && a.innerText.trim())
.map(a=>({title:a.innerText.trim(),url:a.href,
   time:a.closest('[data-sidebar-chatgpt-conversation-key]')?.querySelector('time[datetime]')?.dateTime}))"""


def tabs(profile):
    if profile.stat().st_uid != os.getuid() or profile.stat().st_mode & 0o077:
        raise ValueError('Dedicated Chrome profile must be private')
    port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
    opener = build_opener(ProxyHandler({}))
    with opener.open(f'http://127.0.0.1:{port}/json/list', timeout=5) as res:
        return [row for row in json.load(res) if row['type'] == 'page'
                and urlsplit(row['url']).netloc == 'chatgpt.com'
                and row['webSocketDebuggerUrl'].startswith(f'ws://127.0.0.1:{port}/')]


def window():
    config = p.read(CONFIG)
    trial = Path(config['browser_profile'])
    profile = trial if trial.is_dir() else Path(config['permanent_browser_profile'])
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        found = tabs(profile)
    except (OSError, IndexError):
        found = []
    if not found:
        subprocess.Popen(['/usr/bin/google-chrome', '--user-data-dir=' + str(profile),
                          '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                          '--no-first-run', 'https://chatgpt.com/'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(30):
            time.sleep(1)
            try:
                found = tabs(profile)
            except (OSError, IndexError):
                continue
            if found:
                break
    if not found:
        raise RuntimeError('Independent Chrome unavailable; check graphical login and browser profile')
    for row in found:
        ws = connect(row['webSocketDebuggerUrl'], proxy=None, open_timeout=5, max_size=32<<20)
        if sidebar(ws) or row is found[-1]:
            return ws
        ws.close()



def call(ws, method, params):
    ws.send(json.dumps(dict(id=1, method=method, params=params)))
    while True:
        msg = json.loads(ws.recv(timeout=30))
        if msg.get('id') == 1:
            if 'error' in msg:
                raise RuntimeError(method + ' failed')
            return msg['result']


def evaluate(ws, js):
    reply = call(ws, 'Runtime.evaluate', dict(expression=js, returnByValue=True))
    if 'exceptionDetails' in reply:
        raise RuntimeError('Page changed during inspection')
    return reply['result'].get('value')


def sidebar(ws):
    items = {}
    for row in evaluate(ws, SIDEBAR) or []:
        url = urlsplit(row['url'])
        sid = url.path.rsplit('/', 1)[-1]
        if url.scheme == 'https' and url.netloc == 'chatgpt.com' and '/c/' in url.path and SID.fullmatch(sid):
            item = dict(id=sid, title=row['title'], url=row['url'])
            if row.get('time'):
                try:
                    item['updatedAt'] = b.datetime.fromisoformat(row['time']).timestamp()
                except ValueError:
                    pass
            items[sid] = item
    return list(items.values())


def wait_sidebar(ws):
    for delay in (0,30,60,90):
        if delay:
            time.sleep(delay)
        rows = sidebar(ws)
        if rows:
            return rows
    return []


if __name__ == '__main__':
    with window() as ws:
        found = wait_sidebar(ws)
        print(json.dumps({'visible_sidebar_links': len(found)}))
        raise SystemExit(0 if found else 1)
