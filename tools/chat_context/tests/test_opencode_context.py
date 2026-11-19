import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from tools.chat_context import background as b, opencode_collect as c, pipeline as p


class ContextMigrationTests(unittest.TestCase):
    def test_two_batches_resume_original_checkpoint_with_independent_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/'background'
            baseline = {str(i): {} for i in range(8)}
            rows = [dict(id=sid,title='example',url='https://chatgpt.com/c/'+sid) for sid in baseline]
            visited = []
            def collect_one(ws,item,run,wait):
                sid=item['id']
                visited.append(sid)
                if sid=='1':
                    return 'partial','missing attachment'
                db=b.state_read('chatgpt.json',{})
                db['sessions'][sid]['status']='captured'
                p.write(state/'chatgpt.json',p.encode(db))
                return 'captured',''
            with patch.object(b,'STATE',state), patch.object(p,'ROOT',Path(tmp)), \
                 patch.object(p,'ARCHIVE',Path(tmp)/'archive'),patch.object(p,'MEMORY',Path(tmp)/'memory'), \
                 patch.object(c.browser,'window',return_value=nullcontext(None)), \
                 patch.object(c.browser,'wait_sidebar',return_value=rows),patch.object(c,'collect_one',collect_one):
                b.discover(rows)
                db=b.state_read('chatgpt.json',{})
                db['sessions']['0']['status']='captured'
                p.write(state/'chatgpt.json',p.encode(db))
                p.write(state/'discovery-progress.json',p.encode({'pending_chatgpt_followup':{'sessions':baseline}}))
                report=c.collect('fixture')
                self.assertEqual((report['status'],report['batches']),('finished',2))
                self.assertCountEqual(visited,list('1234567'))
                self.assertEqual(b.state_read('chatgpt.json',{})['sessions']['1']['status'],'partial')
                self.assertEqual(c.collect('fixture'),report)
                self.assertEqual(len(visited),7)
