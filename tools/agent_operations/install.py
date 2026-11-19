"""Install the author's Process Launcher periodic jobs on this Linux host."""
import json
import os
from pathlib import Path
import subprocess

import yaml
from tools.chat_context import pipeline as p, background as b
from tools.agent_operations.runner import STATE


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    executable = str(p.ROOT / '.venv/bin/python')
    jobs = {}
    for name, schedule in [
        ('observer', {'type': 'daily', 'time': '11:30', 'timezone': 'Europe/Berlin'}),
        ('reflector', {'type': 'weekly', 'days_of_week': ['mon'], 'time': '03:30', 'timezone': 'Europe/Berlin'}),
        ('history', {'type': 'interval', 'every_seconds': 15}),
    ]:
        jobs[name] = {'label': name,
                      'command': [executable, '-m', 'tools.agent_operations.runner', name],
                      'cwd': str(p.ROOT), 'enabled': True, 'schedule': schedule,
                      'overlap_policy': 'skip', 'misfire_policy': 'skip', 'timeout': 2000 if name == 'history' else 4000}
    config = {'server': {'host': '127.0.0.1', 'port': 7997},
              'logging': {'dir': str(STATE / 'launcher_logs'), 'output_retention_days': 30,
                          'heartbeat_retention_days': 30},
              'storage': {'sqlite_path': str(STATE / 'launcher.db')},
              'services': {}, 'periodic_jobs': jobs}
    target = STATE / 'launcher.yaml'
    if target.exists():
        (STATE / ('launcher-before-' + b.now().replace(':', '-') + '.yaml')).write_text(target.read_text())
    target.write_text(yaml.safe_dump(config, sort_keys=False))
    unit = Path.home() / '.config/systemd/user/context-process-launcher.service'
    unit.write_text(f'''# context-agentic managed
[Unit]
Description=Context upstream Process Launcher and memory schedules
After=network-online.target context-opencode.service
Requires=context-opencode.service

[Service]
Type=simple
WorkingDirectory={p.ROOT}
ExecStart={executable} -m process_launcher start --config {target}
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
''')
    # Keep the Codex archive job. Remove only the legacy model writers.
    current = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
    if current.returncode and 'no crontab' not in current.stderr:
        raise RuntimeError('Cannot read crontab')
    (STATE / ('crontab-before-' + b.now().replace(':', '-') + '.txt')).write_text(current.stdout)
    lines = [line for line in current.stdout.splitlines()
             if not ('tools/chat_context/cron.py' in line and
                     line.rstrip().endswith((' observer', ' reflect')))]
    subprocess.run(['crontab', '-'], input='\n'.join(lines) + '\n', text=True, check=True)
    (b.STATE / 'workflow-mode.json').write_text(json.dumps({'mode': 'upstream_agentic',
        'scheduler': 'process-launcher', 'configured_at': b.now()}, indent=2) + '\n')
    subprocess.run(['systemctl', '--user', 'disable', '--now', 'context-chat-backfill.timer'], check=True)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'enable', '--now', unit.name], check=True)
    print('Installed upstream agentic periodic jobs; legacy model cron/timer disabled.')


if __name__ == '__main__':
    main()
