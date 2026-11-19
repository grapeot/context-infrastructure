"""Bounded sequential catch-up; shares the daily worker's model and writer locks."""
import argparse
import fcntl
import os
import subprocess
import time
from urllib.error import HTTPError

from . import background as b
from . import pipeline as p
from . import worker
from .harness import ModelRateLimited


def run(max_batches=20, max_seconds=900, interval=2):
    if b.state_read("workflow-mode.json", {}).get("mode") == "upstream_agentic":
        return {"status": "disabled", "reason": "Native history schedule owns catch-up"}
    if max_batches < 1 or max_seconds <= 0 or interval < 0:
        raise ValueError('Invalid backfill limits')
    b.STATE.mkdir(parents=True, exist_ok=True)
    with (b.STATE / 'backfill.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy', 'reason': 'another catch-up process is running'}
        previous = b.state_read('backfill-status.json', {})
        if previous.get('next_allowed_at', 0) > time.time():
            return previous
        started = time.monotonic()
        state = {'status': 'running', 'started_at': b.now(), 'pid': os.getpid(),
                 'completed_this_run': 0, 'validation_failures': 0,
                 'completed_total': previous.get('completed_total', 0),
                 'max_batches': max_batches, 'max_seconds': max_seconds}
        p.write(b.STATE / 'backfill-status.json', p.encode(state))
        for _ in range(max_batches):
            if time.monotonic() - started >= max_seconds:
                state['status'] = 'slice_finished'
                break
            try:
                result = worker.run_due('observer', force=True)
            except ValueError as exc:
                # Observer deferred the invalid batch without sealing a receipt.
                state.update(validation_failures=state['validation_failures'] + 1,
                             last_validation_error=str(exc))
            except Exception as exc:
                limited = isinstance(exc, ModelRateLimited) or (isinstance(exc, HTTPError) and exc.code == 429)
                state.update(status='rate_limited' if limited else 'retry_wait',
                             error=str(exc), error_type=type(exc).__name__,
                             next_allowed_at=time.time() + (1800 if limited else 600))
                break
            else:
                state['last_result'] = result
                if result['status'] in ('finalized', 'unchanged'):
                    state['completed_this_run'] += 1
                    state['completed_total'] += 1
                elif result['status'] == 'empty':
                    state['status'] = 'held' if result.get('held_sessions') else 'queue_drained'
                    break
                else:
                    state['status'] = result['status']
                    break
            state['updated_at'] = b.now()
            p.write(b.STATE / 'backfill-status.json', p.encode(state))
            time.sleep(interval)  # Yield model lock between batches for weekly work.
        else:
            state['status'] = 'slice_finished'
        state['finished_at'] = b.now()
        p.write(b.STATE / 'backfill-status.json', p.encode(state))
        return state


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--max-batches', type=int, default=20)
    parser.add_argument('--max-seconds', type=float, default=900)
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--stop-timer-when-drained', action='store_true')
    args = parser.parse_args()
    result = run(args.max_batches, args.max_seconds, args.interval)
    if result['status'] == 'queue_drained' and args.stop_timer_when_drained:
        stopped = subprocess.run(['systemctl', '--user', 'disable', '--now',
                                  'context-chat-backfill.timer'], capture_output=True, text=True)
        result['timer_stopped'] = stopped.returncode == 0
        p.write(b.STATE / 'backfill-status.json', p.encode(result))
    print(p.encode(result), flush=True)


if __name__ == '__main__':
    main()
