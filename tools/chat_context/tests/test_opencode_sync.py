import json
import sqlite3
from unittest import TestCase

from tools.chat_context.opencode_sync import collect


class OpenCodeSyncTests(TestCase):
    def test_only_viewed_interactive_text_and_no_tool_payload_in_raw(self):
        db = sqlite3.connect(':memory:')
        db.execute('create table session_v2(id,title,time_created,parent_id,fork_session_id,time_viewed,agent,revert)')
        db.execute('create table session_message(id,type,time_created,data,session_id,seq)')
        for sid, title, viewed, parent, fork in [
            ('normal','chat',1,None,None), ('background','Gmail Observer',1,None,None),
            ('child','child',1,'normal',None), ('fork','fork',1,None,'normal'),
            ('unseen','other',None,None,None), ('batch','batch',1,None,None)]:
            db.execute('insert into session_v2 values(?,?,0,?,?,?,"build",null)',
                       (sid,title,parent,fork,viewed))
            rows = [('user', {'text':'question', **({'agents':[]} if sid!='batch' else {})}),
                    ('assistant',{'finish':'stop','content':[{'type':'reasoning','text':'SECRET'},
                        {'type':'tool','text':'SECRET'},{'type':'text','text':'answer'}]}),
                    ('synthetic',{'text':'SECRET'}),('assistant',{'content':[{'type':'text','text':'SECRET'}]})]
            for i,(role,data) in enumerate(rows):
                db.execute('insert into session_message values(?,?,0,?,?,?)',
                           (str(i),role,json.dumps(data),sid,i))
        docs, counts = collect(db)
        self.assertEqual(set(docs), {'normal'})
        self.assertEqual(counts, {'user':1,'assistant':1})
        self.assertNotIn(b'SECRET',docs['normal'][1])
