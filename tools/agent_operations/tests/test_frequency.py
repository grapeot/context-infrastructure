"""Schedule transforms preserve unrelated jobs and reject duplicate sync writers."""
from copy import deepcopy
import pytest
from tools.agent_operations.frequency import ROOT, transform


def test_switch_existing_jobs_and_preserve_unrelated_cron():
    config = {'periodic_jobs': {
        'semantic_refresh': {'schedule': {'type': 'interval', 'every_seconds': 60}},
        'private_backup': {'schedule': {'type': 'interval', 'every_seconds': 900}},
        'observer': {'schedule': {'type': 'daily', 'time': '11:30'}}}}
    observer = deepcopy(config['periodic_jobs']['observer'])
    line = f'*/15 * * * * /usr/bin/python3 {ROOT}/tools/chat_context/cron.py sync\n'
    unrelated = '3 4 * * * /usr/bin/true\n'
    result, cron = transform(config, unrelated + line, 'daily')
    assert cron.startswith(unrelated)
    assert cron.count('cron.py') == 1
    assert '0 * * * * /usr/bin/python3' in cron
    assert cron.endswith(' sync-codex\n')
    assert result['periodic_jobs']['observer'] == observer
    assert result['periodic_jobs']['semantic_refresh']['schedule']['every_seconds'] == 7200
    result, cron = transform(result, cron, 'bulk')
    assert '*/15 * * * *' in cron
    assert result['periodic_jobs']['semantic_refresh']['schedule']['every_seconds'] == 60
    assert result['periodic_jobs']['private_backup']['schedule']['every_seconds'] == 3600
    with pytest.raises(ValueError):
        transform(result, cron + line, 'daily')
