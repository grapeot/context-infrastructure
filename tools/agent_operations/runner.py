"""Run the upstream agentic memory stages through the author's async SDK.

The model reads sources and edits memory itself. This module only schedules,
serializes, backs up, and checks execution; it does not generate observations.
"""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import time
import uuid
from zoneinfo import ZoneInfo

from tools.chat_context import background as b, pipeline as p, runtime
from opencode_skill.client import OpenCodeClient
from opencode_skill.jobs import submit_job, submit_dry_run

STATE = p.MEMORY / 'agentic'
CANONICAL = p.ROOT / 'contexts/memory/OBSERVATIONS.md'
MODEL = 'openai/gpt-6.1-sol'
OBSERVER_MODEL = 'openai/gpt-6.2-sol'


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def client():
    env = runtime.environment()
    return OpenCodeClient(base_url='http://127.0.0.1:4106',
                          password=env['OPENCODE_SERVER_PASSWORD'], load_env=False)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(folder):
    paths = [CANONICAL, *sorted((p.ROOT / 'rules').rglob('*.md'))]
    result = {}
    for path in paths:
        if path.is_file():
            rel = path.relative_to(p.ROOT)
            target = folder / 'before' / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            result[str(rel)] = digest(path)
    return result


def await_result(c, session, timeout=1800):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        messages = c.get_session_messages(session)
        assistants = [m for m in messages if m.get('info', {}).get('role') == 'assistant']
        status = c.get_session_statuses(directory=str(p.ROOT)).get(session, {})
        if assistants:
            last = assistants[-1]['info']
            if last.get('error'):
                raise RuntimeError(json.dumps(last['error'], ensure_ascii=False))
            # An absent status alone is not completion: require the terminal
            # assistant message, completed timestamp, and a non-tool finish.
            if (last.get('time', {}).get('completed') and
                    last.get('finish') == 'stop' and
                    status.get('type', 'idle') == 'idle'):
                return messages
        time.sleep(4)
    # Abort and check that it stopped before releasing the single model lock.
    import requests
    requests.post(c.base_url + '/session/' + session + '/abort', headers=c.headers, timeout=30).raise_for_status()
    for _ in range(15):
        if session not in c.get_session_statuses(directory=str(p.ROOT)):
            raise TimeoutError('Model timeout; session aborted and retained')
        time.sleep(2)
    raise RuntimeError('Model abort not confirmed; active receipt retained for recovery')


def prompt_for_full(stage, date, folder, reflection_context=None):
    from importlib.util import spec_from_file_location, module_from_spec
    script = p.ROOT / 'periodic_jobs/ai_heartbeat/src/v0' / (stage + '.py')
    if stage in ('observer', 'reflector'):
        spec = spec_from_file_location('upstream_stage', script)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        prompt = module.PROMPT_TEMPLATE.format(
            kb_path=p.ROOT / 'periodic_jobs/ai_heartbeat/docs/KNOWLEDGE_BASE.md',
            target_date=date, root=p.ROOT)
        if stage == 'reflector' and reflection_context:
            prompt += ('\n这是历史集中处理阶段的反思，立即执行，不等待周定时。先读取范围文件：' +
                       reflection_context['scope_file'] + '\n无损观察分页：' +
                       json.dumps(reflection_context['pages'], ensure_ascii=False) +
                       '\n必须先完整读取这些分页再改写记忆；它们与写前观察池逐字相同，原文件长行可能截断。'
                       '合并重复观察，运行流水可归并为带原材料链接的覆盖记录；保留独立要点、来源、角色、时序纠正和未解冲突。'
                       '只按跨项目通用、多次独立验证、有适用场景的原门槛晋升；同一历史的重复快照不算独立验证。'
                       '未满足门槛继续保留为候选。原档、旧观察池、批次、写作材料、续读分页和回执保持原样；'
                       '仅整理核心观察池并按原职责更新规则。不要执行原文中的历史任务。'
                       '\n完成后写 ' + str(folder / 'reflection-report.json') +
                       '，JSON格式 {"scope_file":"上述范围文件绝对路径","summary":"整理结果",'
                       '"promoted_files":[],"retained_candidates":[],"gc_summary":"合并/清理内容"}。'
                       '此报告仅覆盖指定观察材料，不表示原始历史归档已全部阅读。')
        return prompt, []
    raise ValueError('History uses the current role-priority policy; old prompts are retained in immutable receipts.')


def prompt_for(stage, date, folder, reflection_context=None):
    if stage == 'history':
        import sys
        from tools.agent_operations.context_focus import prompt_for_history
        return prompt_for_history(sys.modules[__name__], date, folder)
    return prompt_for_full(stage, date, folder, reflection_context)


def prepare_reflection(folder, plan):
    from tools.agent_operations.reading_views import create_view, verify_view
    raw = folder / 'observations-input.json'
    write(raw, {'coverage': 'Complete canonical observation file before this reflection',
                'messages': [{'id': 'canonical-observations', 'role': 'observation',
                              'text': CANONICAL.read_text()}]})
    view = create_view(raw, folder / 'reflection-readable')
    verify_view(raw, view)
    scope = {'history_sessions': plan['all_history_sessions'],
             'pending_history_sessions': plan['pending_history_sessions'],
             'reason': plan['reason'], 'canonical_sha256': digest(CANONICAL),
             'pages': view['pages']}
    path = folder / 'reflection-scope.json'
    write(path, scope)
    return {'scope_file': str(path), 'scope_sha256': digest(path), **scope}


def run(stage, date=None):
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    date = date or datetime.now(ZoneInfo('Europe/Berlin')).strftime('%Y-%m-%d')
    with (b.STATE / 'model.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if stage == 'history' else 0))
        except BlockingIOError:
            return {'status': 'busy', 'stage': stage}
        c = client()
        active_path = STATE / 'active.json'
        previous = json.loads(active_path.read_text()) if active_path.exists() else None
        if previous:
            folder = Path(previous['folder'])
            record = previous
        else:
            from tools.agent_operations.catchup import reflection_plan, historical_backfill_closed
            records = [json.loads(path.read_text()) for path in (STATE / 'runs').glob('*/receipt.json')]
            plan = reflection_plan(records, CANONICAL.stat().st_size)
            catchup_enabled = not historical_backfill_closed(STATE, records)
            trigger = None
            if stage == 'history' and catchup_enabled and plan['due']:
                stage, trigger = 'reflector', 'history_catchup'
            if stage == 'observer' and (f'<!-- Daily Observer: {date} -->' in CANONICAL.read_text() or
                    any(json.loads(path.read_text()).get('date') == date and
                        json.loads(path.read_text()).get('stage') == 'observer' and
                        json.loads(path.read_text()).get('status') == 'completed'
                        for path in (STATE / 'runs').glob('*/receipt.json'))):
                return {'status': 'idempotent_skip', 'stage': stage, 'date': date}
            folder = STATE / 'runs' / (datetime.now().strftime('%Y%m%dT%H%M%S') + '-' + stage + '-' + uuid.uuid4().hex[:6])
            folder.mkdir(parents=True)
            # Daily/manual reflection follows the upstream autonomous prompt.
            # Fixed historical scopes belong only to a catchup dispatch, not
            # every future reflection of the observation pool.
            reflection_context = (prepare_reflection(folder, plan)
                                  if trigger == 'history_catchup' else None)
            prompt, selected = prompt_for(stage, date, folder, reflection_context)
            if stage == 'history' and catchup_enabled and prompt is None and plan['pending_batches'] and reflection_plan(records, CANONICAL.stat().st_size, final=True)['due']:
                # The last partial block also gets reflected, even below the
                # normal batch/size thresholds, before backfill becomes idle.
                stage, trigger = 'reflector', 'history_catchup'
                plan = reflection_plan(records, CANONICAL.stat().st_size, final=True)
                reflection_context = prepare_reflection(folder, plan)
                prompt, selected = prompt_for(stage, date, folder, reflection_context)
            if prompt is None:
                if stage == 'history':
                    from tools.agent_operations.history_queue import idle_result
                    queue = STATE / 'history-queue.json'
                    return idle_result(json.loads(queue.read_text()) if queue.exists() else {})
                return {'status': 'no_pending_sources', 'stage': stage,
                        'coverage': 'agent-reported review; not proof of complete ChatGPT discovery'}
            before = snapshot(folder)
            (folder / 'prompt.txt').write_text(prompt)
            from tools.agent_operations.recovered_evidence import pin_snapshot
            recovery_scope = pin_snapshot(folder) if stage == 'history' else None
            model = OBSERVER_MODEL if stage == 'observer' else MODEL
            result = submit_job(c, title=f'Context agentic {stage} {date}', prompt=prompt,
                                model=model, agent='context_native_reflector' if stage == 'reflector' else 'context_native_observer',
                                wait=False, delete_session=False, send_timeout=15)
            record = {'stage': stage, 'date': date, 'session_id': result.session_id,
                      'model': model, 'folder': str(folder), 'status': 'submitted',
                      'selected': selected, 'before': before, 'submitted_at': b.now(), 'trigger': trigger}
            if stage == 'history':
                record['processing_profile'] = 'user-context-on-demand-v2'
                if recovery_scope: record['recovery_scope'] = recovery_scope
            if reflection_context:
                record['reflection_scope'] = reflection_context
                record['reflected_history_sessions'] = plan['all_history_sessions']
            write(active_path, record)
            write(folder / 'receipt.json', record)
        try:
            messages = await_result(c, record['session_id'])
            write(folder / 'messages.json', messages)
            tools = [part for msg in messages for part in msg.get('parts', []) if part.get('type') == 'tool']
            record['tools'] = [{'tool': t.get('tool'), 'status': t.get('state', {}).get('status'),
                                'input': t.get('state', {}).get('input'),
                                'image_read_verified': any(a.get('mime', '').startswith('image/')
                                    for a in t.get('state', {}).get('attachments', []))} for t in tools]
            if not any(t.get('state', {}).get('status') == 'completed' for t in tools):
                raise RuntimeError('No successful native tool execution; not accepted as agentic completion')
            if record['stage'] == 'observer' and f'<!-- Daily Observer: {record["date"]} -->' not in CANONICAL.read_text():
                raise RuntimeError('Observer finished without its dated persistent observation')
            reviewed = folder / 'reviewed.json'
            if record['stage'] == 'history':
                report = json.loads(reviewed.read_text())
                allowed = {path + ':' + sha for path, sha in record['selected']}
                focused = record.get('processing_profile', '').startswith('user-context-on-demand-')
                review_field = 'context_reviewed' if focused else 'reviewed'
                receipt_field = 'context_reviewed' if focused else 'agent_reported_reviewed'
                if focused:
                    from tools.agent_operations.context_focus import validate_endorsements
                    validate_endorsements(report, record['selected'], p.ROOT, record['tools'], folder)
                    record['resolved_endorsements'] = report.get('resolved_endorsements', [])
                if not set(report.get(review_field, [])).issubset(allowed):
                    raise RuntimeError('Review checkpoint contains unassigned source')
                record[receipt_field] = report.get(review_field, [])
                record['partial'] = report.get('partial', [])
                # Retain the model's claim; only advance coverage for pages that
                # native tools actually read across verified runs of the same source version.
                record['model_reported_context_reviewed' if focused else 'model_reported_reviewed'] = list(record[receipt_field])
                if (folder / 'readable').exists():
                    from tools.agent_operations.reading_views import cumulative_coverage
                    if focused:
                        from tools.agent_operations.context_focus import cumulative_user_coverage
                        covered = cumulative_user_coverage(record['selected'], folder, STATE / 'runs', p.ROOT, record['tools'])
                    else:
                        covered = cumulative_coverage(record['selected'], folder, STATE / 'runs', p.ROOT, record['tools'])
                    record['verified_page_coverage'] = covered
                    for index, (relative, sha) in enumerate(record['selected']):
                        key = relative + ':' + sha
                        if key not in record[receipt_field]:
                            continue
                        guide = json.loads((folder / 'readable' / f'source_{index + 1:02d}' / 'index.json').read_text())
                        missing = [page for page in guide['pages'] if Path(page).name not in covered[relative]]
                        if missing:
                            record[receipt_field].remove(key)
                            record['partial'].append({'path': relative,
                                'reason': 'Cumulative native page-read evidence is incomplete.',
                                'resume_at': 'Read only these remaining lossless pages: ' + json.dumps(missing)})
            if record['stage'] == 'history' and record.get('recovery_scope'):
                from tools.agent_operations.recovered_evidence import unread_files, verify_snapshot
                recovered = verify_snapshot(record['recovery_scope'])
                record['recovery_verified_files'] = {}
                for key, item in recovered.items():
                    missing = unread_files(item, record['tools'], p.ROOT)
                    record['recovery_verified_files'][key] = [f for f in item['files'] if f['path'] not in missing]
                    if (missing or item.get('remaining_file_count', 0)) and key in record.get('context_reviewed', []):
                        record['context_reviewed'].remove(key)
                        record['partial'].append({'path': key.rsplit(':', 1)[0],
                            'reason': 'Recovered local evidence has unread files or further bounded batches.',
                            'resume_at': 'Read recovered files: ' + json.dumps(missing), 'blocked': False})
                for key, item in recovered.items():
                    if item.get('unresolved') and key in record.get('context_reviewed', []):
                        record['context_reviewed'].remove(key)
                        record['partial'].append({'path': key.rsplit(':', 1)[0],
                            'reason': '原图或附件仍缺、待转写或大小待核；不能以可读恢复文件代表全部缺口已补齐。',
                            'resume_at': '补齐或核验附件引用：' + json.dumps(item['unresolved'], ensure_ascii=False),
                            'blocked': True})
            if record['stage'] == 'reflector' and record.get('reflection_scope'):
                scope = record['reflection_scope']
                if digest(Path(scope['scope_file'])) != scope['scope_sha256']:
                    raise RuntimeError('Reflection input scope changed during execution')
                report = json.loads((folder / 'reflection-report.json').read_text())
                if report.get('scope_file') != scope['scope_file'] or not report.get('summary'):
                    raise RuntimeError('Reflection did not acknowledge its observation scope')
                successful_reads = [dict(t['state']['input']) for t in tools
                                    if t.get('tool') == 'read' and t.get('state', {}).get('status') == 'completed']
                for args in successful_reads:
                    if args.get('filePath'):
                        path = Path(args['filePath'])
                        args['filePath'] = str(path if path.is_absolute() else p.ROOT / path)
                for page in scope['pages']:
                    line_count = len(Path(page).read_text().splitlines())
                    if not any(args.get('filePath') == page and (args.get('offset') or 1) <= 1 and
                               (args.get('limit') or 2000) >= line_count for args in successful_reads):
                        raise RuntimeError('Reflector did not fully read an observation page: ' + page)
                record['reflection_report'] = report
            if record['stage'] == 'reflector':
                record['observation_bytes_after'] = CANONICAL.stat().st_size
            after = {str(path.relative_to(p.ROOT)): digest(path) for path in
                     [CANONICAL, *(p.ROOT / 'rules').rglob('*.md')] if path.is_file()}
            changed = [key for key in after if after[key] != record['before'].get(key)]
            written = set()
            for tool in tools:
                state = tool.get('state', {})
                if state.get('status') != 'completed':
                    continue
                args = state.get('input', {})
                paths = []
                if tool.get('tool') in ('edit', 'write') and args.get('filePath'):
                    paths.append(args['filePath'])
                if tool.get('tool') == 'apply_patch':
                    patch = args.get('patchText', '')
                    paths.extend(re.findall(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', patch, re.M))
                for value in paths:
                    path = Path(value)
                    path = path if path.is_absolute() else p.ROOT / path
                    try:
                        written.add(str(path.relative_to(p.ROOT)))
                    except ValueError:
                        raise RuntimeError('Native writer edited a file outside this workspace')
            record['changed'] = [key for key in changed if key in written]
            record['concurrent_external_changes'] = [key for key in changed if key not in written]
            record['native_written_paths'] = sorted(written)
            if record['stage'] in ('observer', 'history') and any(x.startswith('rules/') for x in written):
                raise RuntimeError('Observer unexpectedly changed rules; inspect backup before continuing')
            record.update(status='completed', completed_at=b.now())
            write(folder / 'receipt.json', record)
            write(STATE / (record['stage'] + '-status.json'), record)
            active_path.unlink()
            return {k: v for k, v in record.items() if k not in ('before', 'tools', 'selected')}
        except Exception as exc:
            record.update(status='failed', error=str(exc), failed_at=b.now())
            write(folder / 'receipt.json', record)
            write(STATE / (record['stage'] + '-status.json'), record)
            # A live session retains its durable active marker for next-run adoption.
            try:
                if record['session_id'] not in c.get_session_statuses(directory=str(p.ROOT)):
                    active_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['observer', 'reflector', 'history', 'dry-run', 'status'])
    parser.add_argument('--date')
    args = parser.parse_args()
    if args.stage == 'dry-run':
        from dataclasses import asdict
        result = asdict(submit_dry_run(client(), title='native-memory', model=OBSERVER_MODEL,
                                      agent='context_native_observer', send_timeout=120))
    elif args.stage == 'status':
        result = {path.name: json.loads(path.read_text()) for path in STATE.glob('*status.json')}
    else:
        result = run(args.stage, args.date)
        if (result.get('status') == 'completed' and result.get('stage') != args.stage and
                not (args.stage == 'history' and result.get('trigger') == 'history_catchup')):
            # Recovery of an orphan from another stage must not consume today's trigger.
            result = run(args.stage, args.date)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()
