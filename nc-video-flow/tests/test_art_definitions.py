import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.art_definitions import apply
from video_flow.engine import prepare,write_atomic
from video_flow.store import Conflict,Store
from video_flow.storyboard_write import recover


class ArtDefinitionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.p=self.store.create('美术设定',5,'9:16',1);self.pid=self.p['id']
        self.script=self.store.save_draft(self.pid,'B001 艾米等待。');self.store.confirm_script(self.pid,self.script,'confirm')
        self.root=prepare(self.store.get(self.pid));self.file=self.root/'assets.json'
        self.items=[{'id':'C001','kind':'character','prompt':'角色','references':[]},
                    {'id':'F001','kind':'frame','prompt':'站台','references':['C001']}]
    def tearDown(self):self.tmp.cleanup()
    def sha(self):return hashlib.sha256(self.file.read_bytes()).hexdigest()
    def apply(self,items=None,key='write',expected=None,script=None):
        return apply(self.store,self.pid,script or self.script,expected or self.sha(),items or self.items,'设计美术',key)

    def test_create_and_update_preserves_candidates_and_rejects_stale_input(self):
        before=self.sha();result=self.apply(expected=before);self.assertEqual(self.apply(expected=before),result)
        data=json.loads(self.file.read_text());data['items'][0]['candidates']=[{'id':'old','file':'assets/old.png'}];data['items'][0]['selected']='old'
        self.file.write_text(json.dumps(data));current=self.sha()
        changed=[{**self.items[0],'prompt':'新角色设定'}]
        with self.assertRaisesRegex(Conflict,'已变化'):self.apply(changed,key='stale',expected=before)
        self.apply(changed,key='update',expected=current)
        item=json.loads(self.file.read_text())['items'][0]
        self.assertEqual(item['selected'],'old');self.assertEqual(item['candidates'][0]['id'],'old');self.assertEqual(item['prompt'],'新角色设定')

    def test_invalid_references_and_protected_fields_are_rejected(self):
        bad=[{**self.items[0],'references':['F001']},self.items[1]]
        with self.assertRaisesRegex(ValueError,'循环'):self.apply(bad)
        with self.assertRaisesRegex(ValueError,'不存在'):self.apply([{**self.items[0],'references':['MISSING']}])
        with self.assertRaisesRegex(ValueError,'候选'):self.apply([{**self.items[0],'selected':'fake'}])

    def test_interrupted_write_is_reconciled_from_file_not_replayed(self):
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_definitions.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.apply()
        event=self.store.events(self.pid,'creative_write')[0];self.assertEqual(event['state'],'pending')
        recover(self.store);recover(self.store)
        event=self.store.events(self.pid,'creative_write')[0];self.assertEqual(event['state'],'completed')
        self.assertEqual([i['id'] for i in json.loads(self.file.read_text())['items']],['C001','F001'])

    def test_update_only_invalidates_dependent_shots(self):
        self.apply(self.items+[{'id':'F002','kind':'frame','prompt':'其他','references':[]}])
        a=self.store.add_segment(self.pid,{'position':1,'title':'第一段','start':0,'end':2})
        b=self.store.add_segment(self.pid,{'position':2,'title':'第二段','start':2,'end':5})
        sa=self.store.add_shot(self.pid,a,{'position':1,'title':'第一镜','engine_id':'S001'})
        sb=self.store.add_shot(self.pid,b,{'position':1,'title':'第二镜','engine_id':'S002'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001']},{'id':'S002','art_refs':['F002']}]}))
        fixture=self.root/'fixture.png';fixture.write_bytes(b'fixture');path=str(fixture.relative_to(Path(self.p['path'])))
        ids=[]
        for segment,shot in ((a,sa),(b,sb)):
            ids.append(self.store.add_asset(self.pid,{'kind':'image','path':path,'segment_id':segment,'shot_id':shot,'segment_version':1,'script_id':self.script}))
            self.store.review(self.pid,segment,'分镜','pass','测试记录',version=1,script_id=self.script)
        self.apply([{**self.items[0],'prompt':'人物外观已改'}],key='change')
        state=self.store.get(self.pid);assets={x['id']:x for x in state['assets']}
        self.assertEqual(assets[ids[0]]['state'],'needs_review');self.assertEqual(assets[ids[1]]['state'],'candidate')
        latest={}
        for row in reversed(state['reviews']):latest[row['segment_id']]=row['verdict']
        self.assertEqual(latest[a],'uninspected');self.assertEqual(latest[b],'pass')

    def test_definition_change_keeps_submitted_video_but_fences_late_result(self):
        from test_store import to_video
        self.apply()
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        other=self.store.add_shot(self.pid,segment,{'position':2,'title':'另一镜','engine_id':'S002'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001']},{'id':'S002','art_refs':['F001']}]}))
        version=to_video(self.store,self.pid,segment)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'sent'})
        self.store.begin_video_submission(self.pid,job,require_storyboard=False)
        self.store.video_receipt(self.pid,job,'submitted','take1','remote1')
        queued=self.store.start_job(self.pid,{'kind':'video','segment_id':segment,'shot_id':other,'request_key':'queued'})
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
            self.store.event(db,'video_result',{'segment_id':segment,'version':version-1,'job_id':'old'},'pending')
        self.apply([{**self.items[0],'prompt':'更新角色'}],key='change')
        state=self.store.get(self.pid);current=state['segments'][0]
        self.assertEqual((current['stage'],current['version']),('首帧',version+1))
        self.assertEqual(next(x for x in state['jobs'] if x['id']==job)['state'],'submitted')
        self.assertEqual(next(x for x in state['jobs'] if x['id']==queued)['state'],'cancelled')
        self.assertEqual([x['state'] for x in self.store.events(self.pid,'local_continuation')],['pending'])
        file=self.root/'old.mp4';file.write_bytes(b'old result')
        aid=self.store.add_asset(self.pid,{'kind':'video','path':str(file.relative_to(Path(self.p['path']))),
            'segment_id':segment,'shot_id':shot,'segment_version':version,'script_id':self.script})
        self.assertEqual(next(x for x in self.store.get(self.pid)['assets'] if x['id']==aid)['state'],'historical')
        self.assertIsNone(self.store.claim_rollback(self.pid)) # stale older result is discarded
        self.assertIsNotNone(self.store.claim_rollback(self.pid)) # local art follow-up still starts

    def test_art_followup_does_not_duplicate_existing_codex_or_handoff(self):
        self.apply()
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001']}]}))
        self.apply([{**self.items[0],'prompt':'第一次修改'}],key='first')
        self.assertFalse(self.store.events(self.pid,'local_continuation')) # original script handoff remains pending
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        job=self.store.start_job(self.pid,{'kind':'codex','request_key':'active'})
        self.apply([{**self.items[0],'prompt':'第二次修改'}],key='second')
        self.assertFalse(self.store.events(self.pid,'local_continuation'))
        self.store.update_job(self.pid,job,'completed')
        self.assertEqual([e['state'] for e in self.store.events(self.pid,'local_continuation')],['pending'])

    def test_recovered_art_change_schedules_one_followup(self):
        self.apply()
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001']}]}))
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_definitions.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.apply([{**self.items[0],'prompt':'更新角色'}],key='interrupted')
        recover(self.store);recover(self.store)
        self.assertEqual([e['state'] for e in self.store.events(self.pid,'local_continuation')],['pending'])
        self.assertEqual(len(self.store.events(self.pid,'creative_write')),2)

    def test_art_followup_merges_affected_segments(self):
        self.apply(self.items+[{'id':'F002','kind':'frame','prompt':'第二帧','references':[]}])
        first=self.store.add_segment(self.pid,{'position':1,'title':'第一段','start':0,'end':2})
        second=self.store.add_segment(self.pid,{'position':2,'title':'第二段','start':2,'end':5})
        self.store.add_shot(self.pid,first,{'position':1,'title':'一','engine_id':'S001'})
        self.store.add_shot(self.pid,second,{'position':1,'title':'二','engine_id':'S002'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001']},{'id':'S002','art_refs':['F002']}]}))
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        self.apply([{**self.items[0],'prompt':'角色变更'}],key='change-a')
        self.apply([{'id':'F002','kind':'frame','prompt':'第二帧变更','references':[]}],key='change-b')
        events=self.store.events(self.pid,'local_continuation');self.assertEqual(len(events),1)
        payload=json.loads(events[0]['payload']);self.assertEqual(payload['reason'],'美术变更需重新制作')
        self.assertEqual(set(payload['segment_ids']),{first,second})


if __name__=='__main__':unittest.main()
