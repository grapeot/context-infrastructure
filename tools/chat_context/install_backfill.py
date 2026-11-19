"""Enable temporary accelerated catch-up without changing the daily cron jobs."""
import os
from pathlib import Path
import subprocess

from . import background as b
from . import pipeline as p

MARKER = '# context-chat-backfill managed'


def main():
    os.umask(0o077)
    units = Path.home() / '.config/systemd/user'
    units.mkdir(parents=True, exist_ok=True)
    root = str(p.ROOT).replace('%', '%%')
    backend = b.state_read('model-backend.json', {'backend': 'opencode'})['backend']
    dependency = ('After=context-opencode.service\nRequires=context-opencode.service'
                  if backend == 'opencode' else 'After=network-online.target')
    sources = {
        'context-chat-backfill.service': f'''{MARKER}
[Unit]
Description=Context accelerated historical extraction
{dependency}

[Service]
Type=oneshot
WorkingDirectory={root}
ExecStart=/usr/bin/python3 -m tools.chat_context.backfill --max-batches 20 --max-seconds 900 --interval 2 --stop-timer-when-drained
TimeoutStartSec=infinity
UMask=0077
NoNewPrivileges=yes
''',
        'context-chat-backfill.timer': f'''{MARKER}
[Unit]
Description=Resume bounded Context historical catch-up

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min
Unit=context-chat-backfill.service

[Install]
WantedBy=timers.target
'''}
    for name, content in sources.items():
        target = units / name
        if target.exists() and MARKER not in target.read_text():
            raise ValueError('Refusing to replace unmanaged unit: ' + name)
        p.write(target, content)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'enable', '--now', 'context-chat-backfill.timer'], check=True)
    subprocess.run(['systemctl', '--user', 'start', '--no-block', 'context-chat-backfill.service'], check=True)
    p.write(b.STATE / 'backfill-install.json', p.encode({'at': b.now(),
        'max_batches_per_slice': 20, 'max_seconds_between_batches': 900,
        'concurrent_model_tasks': 1, 'pause_between_slices_seconds': 120,
        'auto_disable_on_queue_drained': True, 'daily_cron_preserved': True,
        'backend': backend}))
    print('Accelerated catch-up enabled and started.')


if __name__ == '__main__':
    main()
