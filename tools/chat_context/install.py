"""Install only managed local service and cron entries; preserve unrelated jobs."""
import os
from pathlib import Path
import shlex
import subprocess
import sys

from . import pipeline as p
from . import background as b
from .runtime import bootstrap

MARKER = '# context-chat-sync managed'


def main():
    os.umask(0o077)
    mode = b.state_read("workflow-mode.json", {}).get("mode")
    if mode == "upstream_agentic":
        from tools.agent_operations.install import main as native_install
        native_install()
        return
    bootstrap()
    units = Path.home() / '.config/systemd/user'
    units.mkdir(parents=True, exist_ok=True)
    target = units / 'context-opencode.service'
    if target.exists() and MARKER not in target.read_text():
        raise ValueError('Existing service is not managed by this installer')
    # systemd ExecStart quoting is independent from shell quoting.
    workdir = str(p.ROOT).replace('%', '%%')
    p.write(target, f'''{MARKER}
[Unit]
Description=Context private OpenCode worker
After=network-online.target

[Service]
Type=simple
WorkingDirectory={workdir}
ExecStart=/usr/bin/python3 -m tools.chat_context.runtime serve --hostname 127.0.0.1 --port 4106
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
''')
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    backend = b.state_read('model-backend.json', {'backend': 'opencode'})['backend']
    if backend == 'opencode':
        subprocess.run(['systemctl', '--user', 'enable', '--now', target.name], check=True)
    current = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
    if current.returncode and 'no crontab' not in current.stderr:
        raise RuntimeError('Cannot read existing crontab; refusing to replace it')
    lines = current.stdout.splitlines()
    start, end = MARKER + ' BEGIN', MARKER + ' END'
    kept = []; inside = False
    for line in lines:
        if line == start:
            inside = True
        elif line == end:
            inside = False
        elif not inside:
            kept.append(line)
    if inside:
        raise RuntimeError('Unclosed managed crontab block')
    worker = shlex.quote(str(p.ROOT / 'tools/chat_context/cron.py'))
    jobs = [start,
            '# Host timezone; daily stages also enforce Europe/Berlin due dates.',
            f'*/15 * * * * /usr/bin/python3 {worker} sync',
            f'0 * * * * /usr/bin/python3 {worker} observer',
            f'15 * * * * /usr/bin/python3 {worker} reflect', end]
    # Hourly trigger with an internal timezone gate avoids cron TZ portability bugs.
    contents = '\n'.join(kept + jobs) + '\n'
    subprocess.run(['crontab', '-'], input=contents, text=True, check=True)
    p.write(p.MEMORY / 'background/install.json', p.encode({
        'service': str(target), 'sync_interval_minutes': 15,
        'model_backend': backend, 'opencode_service_required': backend == 'opencode',
        'observer_schedule': 'daily after 08:00 Europe/Berlin',
        'reflect_schedule': 'Sunday after 09:00 Europe/Berlin',
        'cron_managed_entries': 3, 'chatgpt_scheduler': 'not_registered_yet'}))
    print('Installed context-opencode.service and 3 managed cron entries; unrelated entries preserved.')


if __name__ == '__main__':
    main()
