"""Creative project settings cannot mutate budgets or lose character references."""
import hashlib
import json
import subprocess
import unittest
from unittest.mock import patch

import test_creative_write as fixtures
from video_flow.context_write import apply
from video_flow.creative_write import apply as write_creative
from video_flow.engine import ENGINE,python_binary,write_atomic
from video_flow.store import Conflict
from video_flow.storyboard_write import recover


class ContextWriteTests(unittest.TestCase):
    def setUp(self):
        fixtures.CreativeWriteTests.setUp(self);self.config=self.root/'project.json'
        self.expected=hashlib.sha256(self.config.read_bytes()).hexdigest()

    def tearDown(self):fixtures.CreativeWriteTests.tearDown(self)

    def context(self,**kwargs):
        args={'script_id':self.script,'expected':self.expected,'changes':{'style':'现实主义',
              'characters':[{'id':'C001','name':'艾米','voice':'年轻女声'}]},
              'note':'设计人物与风格','request_key':'settings-1'};args.update(kwargs)
        return apply(self.store,self.pid,**args)

    def test_preserves_budget_policy_and_enables_character_creative_contract(self):
        original=json.loads(self.config.read_text());result=self.context()
        updated=json.loads(self.config.read_text())
        for key in ('auto_flow','budget','ratio','width','height','creative_policy'):
            self.assertEqual(updated[key],original[key])
        self.assertEqual(updated['characters'][0]['name'],'艾米');self.assertEqual(self.context(),result)
        actor={'id':'C001',**{key:'经过核对的测试决定' for key in ('want','fear','contradiction','relationship','speech_pattern','voice')}}
        creative={**self.content,'characters':[actor]}
        write_creative(self.store,self.pid,self.script,'missing',creative,'人物故事','creative-cast')
        proc=subprocess.run([python_binary(),str(ENGINE/'skills/nc-drama/scripts/quality.py'),'validate',str(self.root),'--stage','script'],capture_output=True,text=True)
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertFalse(self.store.get(self.pid)['reviews'])

    def test_reference_is_preserved_and_cannot_be_overwritten(self):
        data=json.loads(self.config.read_text());data['characters']=[{'id':'C001','name':'艾米','reference':'assets/old.png'}]
        self.config.write_text(json.dumps(data,ensure_ascii=False));self.expected=hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.context();self.assertEqual(json.loads(self.config.read_text())['characters'][0]['reference'],'assets/old.png')
        new_hash=hashlib.sha256(self.config.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError,'参考图'):
            self.context(expected=new_hash,request_key='bad-reference',changes={'characters':[{'id':'C001','name':'艾米','reference':'other.png'}]})

    def test_protected_fields_and_duplicate_ids_are_rejected(self):
        for changes in ({'budget':{'authorized':True}},{'auto_flow':{'authorized':True}},
                        {'characters':[{'id':'C1','name':'一'},{'id':'C1','name':'二'}]}):
            with self.assertRaises(ValueError):self.context(changes=changes)
        self.assertEqual(hashlib.sha256(self.config.read_bytes()).hexdigest(),self.expected)

    def test_interrupted_project_write_recovers_by_hash(self):
        seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.review(self.pid,seg,'分镜','pass','旧审查',version=1,script_id=self.script)
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.context_write.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.context()
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'pending')
        recover(self.store)
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'completed')
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'uninspected')
        self.assertEqual(json.loads(self.config.read_text())['characters'][0]['id'],'C001')

    def test_noop_context_does_not_count_as_new_progress(self):
        result=self.context()
        with self.store.connect(self.path) as db:before=self.store.production_fingerprint(db)
        self.context(expected=result['sha256'],request_key='same-settings')
        with self.store.connect(self.path) as db:self.assertEqual(before,self.store.production_fingerprint(db))

    def test_recovery_of_changed_style_fences_submitted_video_once(self):
        from test_store import to_video
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        (self.root/'shots.json').write_text('{"shots":[{"id":"S001","action":"等车"}]}')
        version=to_video(self.store,self.pid,segment)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'sent'})
        self.store.begin_video_submission(self.pid,job,require_storyboard=False);self.store.video_receipt(self.pid,job,'submitted','take1','remote1')
        with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.context_write.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.context()
        recover(self.store);recover(self.store)
        state=self.store.get(self.pid);self.assertEqual((state['segments'][0]['stage'],state['segments'][0]['version']),('分镜',version+1))
        self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'submitted')
        self.assertEqual(len(self.store.events(self.pid,'local_continuation')),1)

    def test_character_change_limits_versions_to_reviewed_segments(self):
        from test_store import to_video
        a=self.store.add_segment(self.pid,{'position':1,'title':'一','start':0,'end':2})
        b=self.store.add_segment(self.pid,{'position':2,'title':'二','start':2,'end':5})
        for n,seg in enumerate((a,b),1):self.store.add_shot(self.pid,seg,{'position':1,'title':'镜','engine_id':f'S00{n}'})
        va=to_video(self.store,self.pid,a);vb=to_video(self.store,self.pid,b)
        self.context(changes={'characters':[{'id':'C001','name':'艾米'}]},affected=[a])
        segments={s['id']:s for s in self.store.get(self.pid)['segments']}
        self.assertEqual((segments[a]['stage'],segments[a]['version']),('分镜',va+1))
        self.assertEqual((segments[b]['stage'],segments[b]['version']),('视频',vb))

    def test_global_style_change_ignores_narrow_scope(self):
        from test_store import to_video
        a=self.store.add_segment(self.pid,{'position':1,'title':'一','start':0,'end':2})
        b=self.store.add_segment(self.pid,{'position':2,'title':'二','start':2,'end':5})
        for n,seg in enumerate((a,b),1):self.store.add_shot(self.pid,seg,{'position':1,'title':'镜','engine_id':f'S00{n}'})
        va=to_video(self.store,self.pid,a);vb=to_video(self.store,self.pid,b)
        self.context(changes={'style':'新风格'},affected=[a])
        segments={s['id']:s for s in self.store.get(self.pid)['segments']}
        self.assertEqual((segments[a]['stage'],segments[a]['version']),('分镜',va+1))
        self.assertEqual((segments[b]['stage'],segments[b]['version']),('分镜',vb+1))

    def test_recovery_refuses_changed_scope_versions(self):
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.context_write.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.context(changes={'characters':[{'id':'C001','name':'艾米'}]},affected=[segment])
        with self.store.connect(self.path,True) as db:db.execute('UPDATE segments SET version=version+1 WHERE id=?',(segment,))
        recover(self.store)
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'conflict')


if __name__=='__main__':
    unittest.main()
