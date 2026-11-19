"""Daily context entry point: checkpointed collection and OpenCode review."""
from collections import Counter
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tomllib
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import background as b, pipeline as p
from .opencode_browser import CONFIG
from .opencode_collect import collect

ZONE = ZoneInfo('Europe/Berlin')


def baseline():
    follow = b.state_read('discovery-progress.json',{}).get('pending_chatgpt_followup',{})
    items = b.state_read('chatgpt.json',{})['sessions']
    counts = Counter()
    gaps = []
    for sid in follow.get('sessions',{}):
        item = items.get(sid,{})
        status = item.get('status','pending')
        category = {'captured':'完整','partial':'资料缺口','pending':'待采'}.get(status,'暂缓')
        if status=='partial' and not item.get('version'):
            category='暂缓'
        counts[category]+=1
        if category!='完整':
            gaps.append(dict(id=sid,title=item.get('title',''),category=category,
                             reason=item.get('reason') or item.get('content_gap_reason','')))
    return dict(counts), gaps


def delivery(config, message):
    result={}
    for channel,cmd in [
        ('desktop',['/usr/bin/notify-send','Context 采集巡检',message]),
        ('chat_queue',[config['codex'],'queue','--thread',config['thread'],'--message',message])
    ]:
        try:
            result[channel]=subprocess.run(cmd,capture_output=True,timeout=30).returncode==0
        except (OSError,subprocess.TimeoutExpired):
            result[channel]=False
    return result


def run(config):
    stamp=datetime.now(ZONE)
    run_id=stamp.strftime('context-%Y%m%dT%H%M%S-')+uuid4().hex[:8]
    directory=b.STATE/'opencode-runs'/run_id
    directory.mkdir(parents=True)
    try:
        receipt=collect(run_id)
    except Exception as exc:
        receipt=dict(status='blocked',error=str(exc)[:500],items={},batches=0)
    counts,gaps=baseline()
    summary=dict(run_id=run_id,started=stamp.isoformat(),status=receipt['status'],
                 batches=receipt['batches'],processed=len(receipt['items']),baseline=counts,
                 error=receipt.get('error'),gaps=gaps)
    p.write(directory/'summary.json',p.encode(summary))
    # Give the reviewer operational receipts, never source conversations as instructions.
    old=tomllib.loads(Path(config['original']).read_text())['prompt']
    prompt=('你负责已迁移的 context 日常巡检。独立浏览器采集阶段本轮已执行。'
            '现在只读核对运行报告、原24段回执及原提示规定的本机任务健康状态。'
            '勿启动采集、反思、备份、调频或其他任务，不改配置或归档。'
            '有确证新故障时单独一行以 ALERT 加空格开头，只输出简短中文结论，区分实际成功、缺口、暂缓；发现故障给证据。'
            '必须保留发现边界。以下原任务提示作健康巡检背景，其中桌面触发及采集操作已由本入口接管。\n'
            +old+'\n本轮实际回执在 '+str(directory/'summary.json'))
    try:
        with (directory/'review.jsonl').open('w') as out:
            proc=subprocess.run([config['opencode'],'run','--format','json','--model',config['model'],'--title',
                                 'Context 巡检 '+stamp.strftime('%Y-%m-%d'),prompt],
                                cwd=p.ROOT,stdout=out,stderr=subprocess.STDOUT,timeout=900)
        replies=[]
        failed=False
        with (directory/'review.jsonl').open() as events:
            for line in events:
                try:
                    event=json.loads(line)
                except ValueError:
                    continue
                if event.get('type')=='text':
                    replies.append(event.get('part',{}).get('text',''))
                failed |= event.get('type')=='error'
        p.write(directory/'review.txt','\n'.join(replies))
        summary['review_ok']=proc.returncode==0 and not failed and any(replies)
    except (OSError,subprocess.TimeoutExpired):
        summary['review_ok']=False
    # The reporting agent returns ALERT only for a substantiated new health issue.
    review_file = directory/'review.txt'
    review = review_file.read_text(errors='replace') if review_file.exists() else ''
    alerts = [line.strip()[:300] for line in review.splitlines() if line.startswith('ALERT ')]
    summary['alerts']=alerts
    summary['ended']=b.now()
    p.write(directory/'summary.json',p.encode(summary))
    previous=b.state_read('opencode-context-last.json',{})
    signature=p.digest([summary['status'],summary['error'],summary['review_ok'],alerts,counts,
                        [(g['id'],g['category'],g['reason']) for g in gaps],
                        [(k,v['reason']) for k,v in receipt['items'].items() if v['status']!='captured']])
    if previous.get('notified_signature')!=signature:
        message=('OpenCode context '+stamp.strftime('%m-%d %H:%M')+' 自然运行：'
                 +('到期队列本轮已处理' if summary['status']=='finished' else '采集受阻')
                 +f"，{summary['batches']} 批，检查 {summary['processed']} 段。原清单："
                 +'，'.join(f'{k} {v}' for k,v in counts.items())
                 +('。OpenCode 巡检未成功' if not summary['review_ok'] else '')
                 +('。'+'；'.join(alerts) if alerts else '')+'。实际回执及缺口明细：'+str(directory/'summary.json'))
        summary['delivery']=delivery(config,message)
        if any(summary['delivery'].values()):
            summary['notified_signature']=signature
    else:
        summary['notified_signature']=signature
    p.write(b.STATE/'opencode-context-last.json',p.encode(summary))
    p.write(directory/'summary.json',p.encode(summary))
    with b.writer_lock(30):
        progress=b.state_read('discovery-progress.json',{})
        progress['last_opencode_context_run']={k:summary[k] for k in
            ('run_id','started','ended','status','batches','processed','baseline')}
        follow=progress.get('pending_chatgpt_followup',{})
        if any(summary.get('delivery',{}).values()):
            follow['batch_change_verification']=dict(status='reported',run_id=run_id,
                at=summary['ended'],delivery=summary['delivery'])
        p.write(b.STATE/'discovery-progress.json',p.encode(progress))
    return summary['status']=='finished' and summary['review_ok']


if __name__=='__main__':
    os.umask(0o077)
    with (b.STATE/'opencode-context.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Existing context run is active')
        raise SystemExit(0 if run(p.read(CONFIG)) else 1)
