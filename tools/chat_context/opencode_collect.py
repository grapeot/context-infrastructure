"""Process the original durable queue using the independent Chrome profile."""
import argparse
import json
import os
import tempfile
import time
from pathlib import Path

from . import background as b, pipeline as p
from . import opencode_browser as browser


PAGE_SCRIPT = Path(__file__).with_name('opencode_page.js').read_text()


def read_page(ws, sid, move):
    script = PAGE_SCRIPT
    return browser.evaluate(ws, '(' + script + ')(' + json.dumps([sid, move]) + ')') or {}


def open_chat(ws, sid):
    url = 'https://chatgpt.com/c/' + sid
    clicked = browser.evaluate(ws, """(()=>{const sid=""" + json.dumps(sid) + """;
      if(location.pathname.endsWith('/c/'+sid))return true;
      const a=[...document.querySelectorAll('[data-sidebar-chatgpt-conversation-key] a[href]')]
        .find(a=>new URL(a.href).origin===location.origin && new URL(a.href).pathname.endsWith('/c/'+sid));
      if(a){a.click();return true}return false})()""")
    if not clicked:
        browser.call(ws, 'Page.navigate', {'url':url})


def collect_one(ws, item, run, wait_budget):
    sid = item['id']
    if not browser.SID.fullmatch(sid):
        raise ValueError('Invalid source ID')
    open_chat(ws, sid)
    time.sleep(1)
    page = read_page(ws, sid, 'top')
    if not page.get('messages'):
        with b.writer_lock(30):
            b.observe_browser(sid,'waiting',run,'Independent Chrome: awaiting conversation body')
        for delay in (30,60,90):
            if wait_budget[0] < delay:
                break
            time.sleep(delay)
            wait_budget[0] -= delay
            page = read_page(ws,sid,'top')
            if page.get('messages'):
                break
    if not page.get('messages'):
        return 'failed','网页未返回可核验正文，保留待重试'
    with b.writer_lock(30):
        b.observe_browser(sid,'readable',run,'Independent Chrome: identified conversation body')
    gaps = set()
    previous = None
    since = time.monotonic()
    deadline = since + 150
    while time.monotonic() < deadline:
        page = read_page(ws,sid,'top')
        first = page.get('messages',[])[:1]
        if not page.get('top') or not first or first != previous:
            since = time.monotonic()
        elif time.monotonic()-since >= 12:
            break
        previous = first
        time.sleep(0.7)
    else:
        gaps.add('开头加载未稳定')
    seen = {}
    previous_ids = set()
    bottom = None
    bottom_since = time.monotonic()
    deadline = bottom_since + 600
    while time.monotonic() < deadline:
        page = read_page(ws,sid,'down')
        rows = page.get('messages',[])
        ids = {row['id'] for row in rows}
        if not rows:
            gaps.add('部分正文未加载')
            break
        if previous_ids and not previous_ids.intersection(ids):
            gaps.add('相邻分页缺少重叠消息')
        previous_ids = ids
        for row in rows:
            seen[row['id']] = row
        gaps.update(page['gaps'])
        end = rows[-1] if page['bottom'] else None
        if end is None or end != bottom:
            bottom_since = time.monotonic()
        elif time.monotonic()-bottom_since >= 3:
            break
        bottom = end
        time.sleep(0.5)
    else:
        gaps.add('未核验末尾')
    if not seen:
        return 'failed','网页正文未加载'
    prior_reason = item.get('content_gap_reason') or item.get('reason','')
    if item['status']=='partial' and any(word in prior_reason.lower() for word in
            ('image','attachment','附件','图片','文件')):
        gaps.add('已有附件缺口，尚无补齐证据')
    if {r['role'] for r in seen.values()} != {'user','assistant'}:
        gaps.add('未核验双方正文')
    data = dict(session_id=sid,title=item['title'],source_url='https://chatgpt.com/c/'+sid,
                capture_method='browser_dom',messages=list(seen.values()))
    with tempfile.TemporaryDirectory(dir=b.STATE) as scratch:
        source = Path(scratch)/'raw.json'
        p.write(source,p.encode(data))
        with b.writer_lock(30):
            b.ingest_capture(source,bool(gaps))
    return ('partial','、'.join(sorted(gaps))) if gaps else ('captured','')


def collect(run):
    report = dict(run_id=run,started_at=b.now(),batches=0,items={},status='running')
    path = b.STATE/'opencode-runs'/run/'receipt.json'
    if path.exists():
        report = p.read(path)
        if report['status']=='finished':
            return report
    p.write(path,p.encode(report))
    wait_budget = [300]
    try:
        with browser.window() as ws:
            rows = browser.wait_sidebar(ws)
            if not rows:
                raise RuntimeError('浏览器侧栏不可读，请核对专用浏览器登录')
            with b.writer_lock(30):
                b.discover(rows)
            report['sidebar_count'] = len(rows)
            holds_path = p.MEMORY/'agentic/on-demand-attachments.json'
            holds = {r['normalized'] for r in p.read(holds_path)['sessions']} if holds_path.exists() else set()
            while True:
                with b.writer_lock(30):
                    batch = b.chatgpt_batch(run)
                if not batch['sessions']:
                    break
                report['batches'] += 1
                for item in batch['sessions']:
                    sid = item['id']
                    version = item.get('version','')
                    normalized = str((p.ARCHIVE/'chatgpt'/p.safe_id(sid)/version/'normalized.json').relative_to(p.ROOT))
                    if normalized in holds and item['status']=='partial' and not (
                        item.get('updatedAt') and item.get('captured_at') and
                        item['updatedAt'] > b.datetime.fromisoformat(item['captured_at']).timestamp()):
                        status, reason = 'partial','已登记按需附件，保留现有版本'
                    else:
                        try:
                            status,reason = collect_one(ws,item,run,wait_budget)
                        except (ValueError, RuntimeError) as exc:
                            status,reason = 'failed',str(exc)
                    if status!='captured':
                        with b.writer_lock(30):
                            b.mark_chatgpt(sid,status,reason,run)
                    report['items'][sid] = dict(status=status,reason=reason,title=item['title'])
                    p.write(path,p.encode(report))
                    if status=='failed' and not browser.sidebar(ws):
                        raise RuntimeError('网页读取入口不可用，剩余项留待续采')
        report['status']='finished'
    except Exception as exc:
        report.update(status='blocked',error=str(exc)[:500])
    report['ended_at']=b.now()
    p.write(path,p.encode(report))
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--run-id',required=True)
    args=parser.parse_args()
    if not browser.SID.fullmatch(args.run_id):
        parser.error('invalid run id')
    os.umask(0o077)
    result=collect(args.run_id)
    print(json.dumps({k:v for k,v in result.items() if k!='items'},ensure_ascii=False))
