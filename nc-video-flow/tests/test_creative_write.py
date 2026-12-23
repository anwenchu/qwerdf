"""Creative handoff writes preserve source binding and recover safely."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.creative_write import apply
from video_flow.engine import ENGINE, prepare, python_binary, write_atomic
from video_flow.store import Conflict,Store
from video_flow.storyboard_write import recover


class CreativeWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.project=self.store.create('创作交接',5,'9:16',1);self.pid=self.project['id']
        self.script=self.store.save_draft(self.pid,'B001 末班车开走了。司机看见追车的女孩，踩下刹车。车门重新打开。');self.store.confirm_script(self.pid,self.script,'confirm')
        self.root=prepare(self.store.get(self.pid));self.path=Path(self.project['path'])
        script_hash=hashlib.sha256((self.root/'script.md').read_bytes()).hexdigest()
        story={key:'经过核对的测试决定' for key in ('audience','language','viewing_promise','premise','opening_hook','escalation','climax','payoff','emotional_arc')}
        story.update(viewing_promise='女孩能追上末班车吗',expectation='司机会直接离站',effect='温情，松了一口气',
                     arc=dict(hook='B001',turn='B001',payoff='B001'))
        beat={'id':'B001',**{key:'经过核对的测试动作' for key in ('scene','objective','opposition','action','turn','consequence')}}
        self.content={'version':1,'script_sha256':script_hash,'story':story,'characters':[],'beats':[beat]}

    def tearDown(self):self.tmp.cleanup()

    def write(self,**kwargs):
        args={'script_id':self.script,'expected':'missing','content':self.content,'note':'建立创作交接','request_key':'creative-1'}
        args.update(kwargs);return apply(self.store,self.pid,**args)

    def script_report(self, binding):
        # Synthetic one-beat fixture for review persistence and recovery.
        rows={
            'hook':('末班车开走了','最后一班已发车，女孩还能上车吗'),
            'causal_escalation':('司机看见追车的女孩，踩下刹车','司机看到追车者才改变决定'),
            'emotional_payoff':('车门重新打开','重新开门让追车者有上车机会'),
            'story_engagement':('司机看见追车的女孩','目光落在乘客身上说明刹车有对象'),
            'character_agency':('踩下刹车','司机主动停车'),
            'dialogue_subtext':('车门重新打开','没有对白，开门完成邀请'),
            'audience_clarity':('末班车','末班提示错过的代价'),
            'performability':('追车的女孩','追车与刹车分先后呈现'),
            'dialogue_orality':('踩下刹车','无台词，留出动作时间'),
        }
        checks={k:{'status':'pass','evidence':[dict(ref='B001',quote=q,observation=o)]}
                for k,(q,o) in rows.items()}
        checks['story_engagement']['evidence'][0]['misreading']='公交车因故障停车'
        return dict(stage='script',binding=binding,verdict='pass',reviewer='codex',
                    summary='仅为离线审查夹具',checks=checks,findings=[])

    def test_missing_arc_rejected_before_invalidating_or_writing(self):
        self.assertEqual(json.loads((self.root/'project.json').read_text())['film_review'],1)
        del self.content['story']['arc']
        with self.assertRaisesRegex(Conflict,'story.arc'):self.write()
        self.assertFalse((self.root/'creative.json').exists())
        self.assertFalse(self.store.events(self.pid,'creative_write'))

    def test_real_engine_accepts_structure_without_faking_review(self):
        with self.store.connect(self.path) as db:before=self.store.production_fingerprint(db)
        result=self.write();self.assertEqual(self.write(),result)
        with self.store.connect(self.path) as db:after=self.store.production_fingerprint(db)
        self.assertNotEqual(before,after)
        self.write(expected=result['sha256'],request_key='same-content')
        with self.store.connect(self.path) as db:self.assertEqual(after,self.store.production_fingerprint(db))
        proc=subprocess.run([python_binary(),str(ENGINE/'skills/nc-drama/scripts/quality.py'),'validate',str(self.root),'--stage','script'],capture_output=True,text=True)
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'completed')
        self.assertFalse(self.store.get(self.pid)['reviews'])

    def test_controlled_engine_review_records_current_report_once(self):
        from video_flow.engine_review import apply as engine_review
        self.write()
        quality=ENGINE/'skills/nc-drama/scripts/quality.py'
        binding=subprocess.run([python_binary(),str(quality),'binding',str(self.root),'--stage','script'],
                               capture_output=True,text=True,check=True).stdout.strip()
        report=self.script_report(binding)
        args=(self.store,self.pid,self.script,'script','仅为隔离测试审查','script-review')
        result=engine_review(*args,report=report)
        self.assertEqual(engine_review(*args,report=report),result)
        saved=json.loads((self.root/'reviews.json').read_text())
        self.assertEqual(saved['stages']['script']['status'],'pass')
        self.assertEqual(len(json.loads((self.root/'creative-reviews.json').read_text())['history']),1)
        with self.assertRaisesRegex(Conflict,'请求 ID'):
            engine_review(self.store,self.pid,self.script,'script','不同内容','script-review',report=report)
        with self.assertRaisesRegex(Conflict,'引擎审查未完成'):
            engine_review(self.store,self.pid,self.script,'script','过期报告','stale-review',report={**report,'binding':'stale'})
        self.assertEqual(len(json.loads((self.root/'creative-reviews.json').read_text())['history']),1)
        self.store.set_paused(self.pid,True)
        with self.assertRaises(Conflict):engine_review(self.store,self.pid,self.script,'script','隔离测试','after-pause',report=report)

    def test_engine_art_review_cannot_bypass_frame_evidence(self):
        from test_store import to_video
        from video_flow.engine_review import apply as engine_review
        self.write()
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        (self.root/'shots.json').write_text('{"shots":[{"id":"S001"}]}')
        version=to_video(self.store,self.pid,segment)
        with self.assertRaisesRegex(Conflict,'首帧审查凭据不完整'):
            engine_review(self.store,self.pid,self.script,'art','不能绕过首帧','art-no-proof',
                          segment_id=segment,version=version,segment_script_id=self.script)
        self.assertFalse(self.store.events(self.pid,'engine_review'))

    def test_interrupted_review_recovers_using_real_engine_binding(self):
        from video_flow.engine_review import apply as review, recover as recover_review
        self.write()
        quality=ENGINE/'skills/nc-drama/scripts/quality.py'
        binding=subprocess.run([python_binary(),str(quality),'binding',str(self.root),'--stage','script'],
                               capture_output=True,text=True,check=True).stdout.strip()
        report=self.script_report(binding)
        result=review(self.store,self.pid,self.script,'script','隔离审查','recover-review',report=report)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='pending' WHERE id=?",(result['id'],))
        recover_review(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'completed')
        self.assertEqual(len(json.loads((self.root/'creative-reviews.json').read_text())['history']),1)

    def _fixture_with_assessment_only(self):
        from video_flow.engine_review import apply as review
        self.write()
        binding=subprocess.run([python_binary(),str(ENGINE/'skills/nc-drama/scripts/quality.py'),'binding',str(self.root),'--stage','script'],capture_output=True,text=True,check=True).stdout.strip()
        report=self.script_report(binding)
        reviews=self.root/'reviews.json';before=reviews.read_bytes()
        result=review(self.store,self.pid,self.script,'script','隔离审查依据','partial-review',report=report)
        reviews.write_bytes(before)
        with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='pending' WHERE id=?",(result['id'],))
        return result['id'],before

    def test_missing_review_is_repaired_with_real_engine_and_not_duplicated(self):
        from video_flow.engine_review import recover as recover_review
        event,before=self._fixture_with_assessment_only();recover_review(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'pending')
        self.assertNotEqual((self.root/'reviews.json').read_bytes(),before)
        recover_review(self.store);recover_review(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'completed')
        self.assertEqual(len(json.loads((self.root/'reviews.json').read_text())['history']),1)
        self.assertEqual(len(json.loads((self.root/'creative-reviews.json').read_text())['history']),1)

    def test_missing_review_is_not_repaired_when_assessment_is_stale(self):
        from video_flow.engine_review import recover as recover_review
        event,before=self._fixture_with_assessment_only()
        content=json.loads((self.root/'creative.json').read_text());content['story']['premise']='输入已变化'
        (self.root/'creative.json').write_text(json.dumps(content,ensure_ascii=False))
        recover_review(self.store);recover_review(self.store)
        self.assertEqual((self.root/'reviews.json').read_bytes(),before)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'pending')

    def test_production_plan_uses_engine_checks_and_current_storyboard(self):
        from video_flow.production_plan import apply as production_plan
        self.write()
        self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        board=self.root/'shots.json';data=json.loads(board.read_text());data['shots']=[{'id':'S001'}]
        board.write_text(json.dumps(data));sha=hashlib.sha256(board.read_bytes()).hexdigest()
        plan={'brief':{'format':'隔离测试','audience':'测试','promise':'测试','dramatic_engine':'测试',
                       'review_route':'测试','must_have':['不访问外网'],'forbidden':['真实付费']},
              'pilot_shots':['S001'],'pilot_reason':'单镜隔离夹具','batches':[],'handoffs':[]}
        result=production_plan(self.store,self.pid,self.script,plan,sha,'plan-test')
        self.assertEqual(production_plan(self.store,self.pid,self.script,plan,sha,'plan-test'),result)
        self.assertEqual(json.loads((self.root/'workflow.json').read_text())['plan'],plan)
        with self.assertRaisesRegex(Conflict,'请求 ID'):
            production_plan(self.store,self.pid,self.script,{**plan,'pilot_reason':'其他'},sha,'plan-test')
        board.write_text(board.read_text()+'\n')
        with self.assertRaisesRegex(Conflict,'分镜已变化'):
            production_plan(self.store,self.pid,self.script,plan,sha,'stale-plan')

    def test_rejects_wrong_script_beats_characters_and_stale_file(self):
        for update in ({'script_sha256':'0'*64},{'beats':[{'id':'B999'}]},{'characters':[{'id':'C1'}]}):
            with self.assertRaises(Conflict):self.write(content={**self.content,**update})
        with self.assertRaises(Conflict):self.write(expected='0'*64)
        self.assertFalse((self.root/'creative.json').exists())
        self.assertFalse(self.store.events(self.pid,'creative_write'))

    def test_crash_after_write_recovers_and_invalidates_old_review(self):
        seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.review(self.pid,seg,'分镜','pass','测试旧审查',version=1,script_id=self.script)
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.creative_write.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.write()
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'pending')
        with self.assertRaisesRegex(Conflict,'待核对'):
            self.store.review(self.pid,seg,'分镜','pass','不能跳过',version=1,script_id=self.script)
        recover(self.store)
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'completed')
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'uninspected')

    def test_crash_before_write_aborts_and_divergence_blocks(self):
        with patch('video_flow.creative_write.write_atomic',side_effect=OSError('写前中断')):
            with self.assertRaises(OSError):self.write()
        recover(self.store);self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'aborted')
        with patch('video_flow.creative_write.write_atomic',side_effect=OSError('写前中断')):
            with self.assertRaises(OSError):self.write(request_key='creative-2')
        (self.root/'creative.json').write_text('{"different":true}');recover(self.store)
        self.assertEqual(self.store.events(self.pid,'creative_write')[0]['state'],'conflict')
        self.assertIn('创作交接写入待核对',(self.path/'项目状态.md').read_text())

    def test_pause_and_hold_prevent_writes(self):
        self.store.set_paused(self.pid,True)
        with self.assertRaises(Conflict):self.write()
        self.assertFalse((self.root/'creative.json').exists())

    def test_creative_change_fences_inflight_video_and_schedules_local_review(self):
        from test_store import to_video
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        (self.root/'shots.json').write_text('{"shots":[{"id":"S001","action":"等车"}]}')
        version=to_video(self.store,self.pid,segment)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'sent'})
        self.store.begin_video_submission(self.pid,job,require_storyboard=False);self.store.video_receipt(self.pid,job,'submitted','take1','remote1')
        with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        self.write()
        state=self.store.get(self.pid);self.assertEqual((state['segments'][0]['stage'],state['segments'][0]['version']),('分镜',version+1))
        self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'submitted')
        payload=json.loads(self.store.events(self.pid,'local_continuation')[0]['payload'])
        self.assertEqual(payload['reason'],'创作设定变更需重新制作');self.assertEqual(payload['segment_ids'],[segment])
        video=self.root/'old.mp4';video.write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'video','path':str(video.relative_to(self.path)),'segment_id':segment,
                                           'shot_id':shot,'segment_version':version,'script_id':self.script})
        self.assertEqual(next(a for a in self.store.get(self.pid)['assets'] if a['id']==asset)['state'],'historical')

    def test_creative_scope_preserves_unaffected_segment(self):
        from test_store import to_video
        a=self.store.add_segment(self.pid,{'position':1,'title':'一','start':0,'end':2})
        b=self.store.add_segment(self.pid,{'position':2,'title':'二','start':2,'end':5})
        for n,seg in enumerate((a,b),1):self.store.add_shot(self.pid,seg,{'position':1,'title':'镜','engine_id':f'S00{n}'})
        va=to_video(self.store,self.pid,a);vb=to_video(self.store,self.pid,b)
        self.write(affected=[a])
        segments={s['id']:s for s in self.store.get(self.pid)['segments']}
        self.assertEqual((segments[a]['stage'],segments[a]['version']),('分镜',va+1))
        self.assertEqual((segments[b]['stage'],segments[b]['version']),('视频',vb))


if __name__=='__main__':unittest.main()
