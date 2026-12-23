"""Versioned storyboard writes and interrupted-write reconciliation."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.engine import engine_lock
from video_flow.store import Conflict,Store
from video_flow.storyboard_write import apply,recover,snapshot


class StoryboardWriteTests(unittest.TestCase):
    def test_actual_script_sync_and_unaffected_segment_reach_frame_gate(self):
        import os
        from video_flow.engine import prepare
        from video_flow.synchronize import sync_scripts
        from video_flow.creative_write import apply as write_creative
        from video_flow.production_plan import apply as plan_write
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('完整剧本同步',10,'9:16',1);pid=p['id']
            old=store.save_draft(pid,'B001 艾米等车。\nB002 贝拉在公园走路。');store.confirm_script(pid,old,'old')
            prod=prepare(store.get(pid));path=Path(p['path'])
            config=prod/'project.json'
            config.write_text(json.dumps(dict(json.loads(config.read_text()),creative_version=2)))
            first=store.add_segment(pid,{'position':1,'title':'等车','start':0,'end':5})
            second=store.add_segment(pid,{'position':2,'title':'公园','start':5,'end':10})
            store.set_segment_script(pid,first,'B001 艾米等车。',1,old)
            shot=store.add_shot(pid,first,{'position':1,'title':'等车','engine_id':'S001'})
            store.add_shot(pid,second,{'position':1,'title':'公园','engine_id':'S002'})
            board=prod/'shots.json';board.write_text(json.dumps({'shots':[{'id':'S001'},{'id':'S002'}]}))
            new=store.save_draft(pid,'B001 艾米等车。\nB002 贝拉在公园跑步。');store.confirm_script(pid,new,'new')
            store.apply_script_impact(pid,new,[second],'仅第二段动作改变')
            store.set_segment_script(pid,second,'B002 贝拉在公园跑步。',2,new)
            sync_scripts(store,pid)
            self.assertFalse(store.events(pid,'script_sync_pending','pending'))
            script=(prod/'script.md').read_bytes();digest=hashlib.sha256(script).hexdigest()
            self.assertEqual(json.loads((prod/'.flow-script.json').read_text())['script_id'],new)
            story={key:'测试文本' for key in ('audience','language','viewing_promise','premise','opening_hook','escalation','climax','payoff','emotional_arc')}
            story.update(expectation='车要停站',effect='落空',arc=dict(hook='B001',turn='B001',payoff='B002'))
            beats=[{'id':bid,**{key:'测试内容' for key in ('scene','objective','opposition','action','turn','consequence')}} for bid in ('B001','B002')]
            cast=json.loads((prod/'project.json').read_text()).get('characters',[])
            creative={'version':1,'script_sha256':digest,'story':story,'characters':cast,'beats':beats}
            write_creative(store,pid,new,'missing',creative,'同步项目创作交接','creative',affected=[second])
            fields={'seconds':5,'purpose':'交代等车','visual':'站台空车道','action':'公交驶过','camera':'中景',
                    'start_state':'车道无车','end_state':'公交已离开','prompt':'公交驶过，不停车',
                    'characters':[],'performance':[],
                    'cinema':dict.fromkeys(('scene','dramatic_change','staging','camera_motivation',
                                            'cut_motivation','reaction_time','screen_treatment'),'站台空镜'),
                    'sound':dict.fromkeys(('ambience','foreground','music','silence','bridge'),'车声'),
                    'execution':{'strategy':'固定机位','fallback':'用空车道','risk':'low','capability_evidence':'隔离夹具',
                                 'cues':[{'at':1,'until':4,'cue':'公交驶过'}]},'beat_refs':['B001']}
            fields['cinema'].update(staging='公交驶过',focus='公交驶过',reveal=dict(hook='公交驶过',turn='公交驶过'))
            expected=hashlib.sha256(board.read_bytes()).hexdigest()
            apply(store,pid,first,1,old,expected,{'S001':fields},'补齐首段设计','board',
                  metadata={'script_sha256':digest,'required_beats':['B001','B002']})
            edge=dict.fromkeys(('time_space','character_eyeline','action_props','visual_bridge',
                                'sound_bridge','orientation_cue'),'车道与公园的空间切换')
            edge.update({'from':'S001','to':'S002','type':'continuous','match':'公交仍在原地'})
            brief=dict.fromkeys(('format','audience','promise','dramatic_engine','review_route'),'离线引擎测试')
            brief.update(must_have=['车声'],forbidden=['旁白'])
            def plan(key):
                plan_write(store,pid,new,dict(brief=brief,handoffs=[edge]),hashlib.sha256(board.read_bytes()).hexdigest(),key)
            plan('wrong-end')
            store.review(pid,first,'分镜','pass','测试逐镜文本',shot_id=shot,version=1,script_id=old,require_engine=True)
            store.review(pid,first,'分镜','pass','测试整段文本',version=1,script_id=old,require_engine=True)
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                with self.assertRaisesRegex(Conflict,'S001→S002'):
                    store.set_stage(pid,first,'首帧',1,require_engine=True)
                # A real location change does not require the two pictures to match.
                edge['type']='location_change'
                del edge['match']
                plan('location-cut')
                with self.assertRaisesRegex(Conflict,'审查后发生变化'):
                    store.set_stage(pid,first,'首帧',1,require_engine=True)
                store.review(pid,first,'分镜','pass','测试按地点切换复核接点',version=1,script_id=old,require_engine=True)
                store.set_stage(pid,first,'首帧',1,require_engine=True)
            segment=next(s for s in store.get(pid)['segments'] if s['id']==first)
            self.assertEqual((segment['stage'],segment['script_id']),('首帧',old))
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in store.get(pid)['jobs']))

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.p=self.store.create('写入测试',10,'9:16',1);self.pid=self.p['id'];self.path=Path(self.p['path'])
        self.script=self.store.save_draft(self.pid,'测试剧本');self.store.confirm_script(self.pid,self.script,'confirm')
        self.seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.shot=self.store.add_shot(self.pid,self.seg,{'position':1,'title':'镜','engine_id':'S001'})
        other=self.store.add_segment(self.pid,{'position':2,'title':'另一段','start':5,'end':10})
        self.store.add_shot(self.pid,other,{'position':1,'title':'另一镜','engine_id':'S002'})
        self.prod=self.path/'production';self.prod.mkdir();self.file=self.prod/'shots.json'
        self.file.write_text(json.dumps({'shots':[{'id':'S001','action':'原动作','first_frame':'old.png'},
                                                  {'id':'S002','action':'其他镜'}]},ensure_ascii=False))
        self.expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.store.review(self.pid,self.seg,'分镜','pass','已检查原动作',version=1,script_id=self.script,require_engine=True)

    def tearDown(self):self.tmp.cleanup()

    def write(self,**kwargs):
        args={'version':1,'script_id':self.script,'expected':self.expected,'changes':{'S001':{'action':'新动作'}},
              'note':'修复动作因果','request_key':'request-1'};args.update(kwargs)
        return apply(self.store,self.pid,self.seg,**args)

    def test_segment_snapshot_is_exact_and_does_not_allow_stale_write(self):
        base=snapshot(self.store,self.pid,self.seg,1,self.script)
        self.assertEqual(base['shot_ids'],['S001'])
        self.assertEqual(base['board_sha256'],hashlib.sha256(base['base_storyboard'].encode()).hexdigest())
        self.assertEqual(base['segment_script'],'')  # No excerpt yet, never substitute the full script.
        self.store.set_segment_script(self.pid,self.seg,'测试',1,self.script)
        with self.assertRaisesRegex(Conflict,'段落范围已变化'):
            self.write(expected=base['board_sha256'],base_storyboard=base['base_storyboard'],scope_sha256=base['scope_sha256'])
        base=snapshot(self.store,self.pid,self.seg,1,self.script)
        self.assertEqual((base['segment_script'],base['source_start'],base['source_end']),('测试',0,2))
        self.write(expected=base['board_sha256'],base_storyboard=base['base_storyboard'])
        with self.assertRaisesRegex(Conflict,'本段或相邻镜头已变化'):
            self.write(expected=base['board_sha256'],base_storyboard=base['base_storyboard'],request_key='old-proposal')
        self.assertEqual(json.loads(self.file.read_text())['shots'][0]['action'],'新动作')

    def test_segment_snapshot_checks_version_and_pause(self):
        with self.assertRaisesRegex(Conflict,'版本已变化'):
            snapshot(self.store,self.pid,self.seg,2,self.script)
        self.store.set_paused(self.pid,True)
        with self.assertRaisesRegex(Conflict,'暂停'):
            snapshot(self.store,self.pid,self.seg,1,self.script)

    def test_independent_shot_change_rebases_without_overwriting(self):
        second=next(s for s in self.store.get(self.pid)['segments'] if s['id']!=self.seg)
        self.store.add_shot(self.pid,second['id'],{'position':2,'title':'远处镜头','engine_id':'S003'})
        initial=json.loads(self.file.read_text());initial['shots'].append({'id':'S003','action':'远处原动作'})
        base=json.dumps(initial,ensure_ascii=False);self.file.write_text(base);self.expected=hashlib.sha256(base.encode()).hexdigest()
        changed=json.loads(base);changed['shots'][2]['action']='另一段新动作';self.file.write_text(json.dumps(changed,ensure_ascii=False))
        result=self.write(base_storyboard=base)
        actual=json.loads(self.file.read_text())
        self.assertEqual(actual['shots'][0]['action'],'新动作')
        self.assertEqual(actual['shots'][2]['action'],'另一段新动作')
        self.assertEqual(self.write(base_storyboard=base),result)
        event=self.store.event_by_id(self.pid,result['id']);payload=json.loads(event['payload'])
        self.assertNotEqual(payload['before_sha256'],self.expected)

    def test_rebase_rejects_neighbor_or_shared_changes_and_invalid_base(self):
        base=self.file.read_text()
        for changed in (
            {'shots':[{'id':'S001','action':'原动作','first_frame':'old.png'},{'id':'S002','action':'相邻改变'}]},
            {'shots':json.loads(base)['shots'],'required_beats':['B001']},
            {'shots':list(reversed(json.loads(base)['shots']))},
        ):
            self.file.write_text(json.dumps(changed,ensure_ascii=False))
            with self.assertRaises(Conflict):self.write(base_storyboard=base)
        with self.assertRaises(ValueError):self.write(base_storyboard=base+' ')

    def test_preserves_media_and_other_shots_and_is_idempotent(self):
        with self.store.connect(self.path) as db:before=self.store.production_fingerprint(db)
        result=self.write();data=json.loads(self.file.read_text())['shots']
        with self.store.connect(self.path) as db:after=self.store.production_fingerprint(db)
        self.assertNotEqual(before,after)
        self.write(expected=result['sha256'],request_key='same-content')
        with self.store.connect(self.path) as db:self.assertEqual(after,self.store.production_fingerprint(db))
        self.assertEqual((data[0]['action'],data[0]['first_frame'],data[1]['action']),('新动作','old.png','其他镜'))
        self.assertEqual(self.write(),result)
        event=self.store.event_by_id(self.pid,result['id']);self.assertEqual(event['state'],'completed')
        payload=json.loads(event['payload']);self.assertEqual(payload['before']['S001']['action']['value'],'原动作')
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'uninspected')
        with self.assertRaises(Conflict):self.write(changes={'S001':{'action':'不同修改'}})

    def test_stale_version_hash_foreign_shot_and_media_fields_are_rejected(self):
        for kwargs in ({'version':2},{'expected':'0'*64},{'changes':{'S002':{'action':'越界'}}},
                       {'changes':{'S001':{'first_frame':'overwrite.png'}}}):
            with self.assertRaises(ValueError):self.write(**kwargs)
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(),self.expected)
        self.assertFalse(self.store.events(self.pid,'storyboard_write'))

    def test_identical_values_do_not_invalidate_review_or_rewrite_file(self):
        before=self.file.read_bytes()
        result=self.write(changes={'S001':{'action':'原动作'}},request_key='unchanged')
        self.assertEqual(result['sha256'],self.expected);self.assertEqual(self.file.read_bytes(),before)
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'pass')

    def test_creates_missing_registered_shot_in_dashboard_order(self):
        self.file.write_text('{"shots":[{"id":"S002","action":"保留"}]}')
        expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        result=self.write(expected=expected,changes={'S001':{'action':'新镜头','seconds':5}})
        data=json.loads(self.file.read_text())['shots']
        self.assertEqual([x['id'] for x in data],['S001','S002'])
        self.assertEqual(data[1]['action'],'保留')
        payload=json.loads(self.store.event_by_id(self.pid,result['id'])['payload'])
        self.assertEqual(payload['created'],['S001'])

    def test_creation_rejects_unregistered_existing_shots(self):
        self.file.write_text('{"shots":[{"id":"UNKNOWN","action":"历史镜"}]}')
        expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with self.assertRaisesRegex(Conflict,'顺序不一致'):
            self.write(expected=expected)
        self.assertEqual(json.loads(self.file.read_text())['shots'][0]['id'],'UNKNOWN')

    def test_metadata_must_match_synced_script_and_does_not_approve_review(self):
        script=b'B001 first\nB002 second\n'
        with self.store.connect(self.path,True) as db:db.execute('UPDATE scripts SET content=? WHERE id=?',(script.decode(),self.script))
        (self.prod/'script.md').write_bytes(script)
        script_hash=hashlib.sha256(script).hexdigest()
        (self.prod/'.flow-script.json').write_text(json.dumps({'script_id':self.script,'sha256':script_hash}))
        metadata={'script_sha256':script_hash,'required_beats':['B001','B002']}
        self.write(changes={},metadata=metadata)
        data=json.loads(self.file.read_text())
        self.assertEqual(data['script_sha256'],script_hash);self.assertEqual(data['required_beats'],['B001','B002'])
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'uninspected')

    def test_metadata_rejects_wrong_script_or_beats_without_writing(self):
        script=b'B001 first\nB002 second\n';(self.prod/'script.md').write_bytes(script)
        with self.store.connect(self.path,True) as db:db.execute('UPDATE scripts SET content=? WHERE id=?',(script.decode(),self.script))
        actual=hashlib.sha256(script).hexdigest()
        (self.prod/'.flow-script.json').write_text(json.dumps({'script_id':self.script,'sha256':actual}))
        for metadata in ({'script_sha256':'0'*64},{'required_beats':['B002','B001']},{'unsafe':'value'}):
            with self.assertRaises(ValueError):self.write(changes={},metadata=metadata)
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(),self.expected)
        self.assertFalse(self.store.events(self.pid,'storyboard_write'))

    def test_unaffected_segment_can_sync_metadata_for_current_project_script(self):
        new=self.store.save_draft(self.pid,'B001 最新剧本')
        self.store.confirm_script(self.pid,new,'confirm-new')
        self.store.apply_script_impact(self.pid,new,[],'本段及相邻接切未变化')
        script='B001 最新剧本'.encode();digest=hashlib.sha256(script).hexdigest()
        (self.prod/'script.md').write_bytes(script)
        (self.prod/'.flow-script.json').write_text(json.dumps({'script_id':new,'sha256':digest}))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending' AND state='pending'")
        result=self.write(changes={},metadata={'script_sha256':digest,'required_beats':['B001']},request_key='global-meta')
        board=json.loads(self.file.read_text())
        self.assertEqual(board['script_sha256'],digest);self.assertEqual(board['required_beats'],['B001'])
        self.assertEqual(json.loads(self.store.event_by_id(self.pid,result['id'])['payload'])['script_id'],self.script)
        self.assertEqual(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['script_id'],self.script)

    def test_metadata_rejects_script_and_marker_changed_outside_service(self):
        script=b'B001 forged\n';(self.prod/'script.md').write_bytes(script)
        actual=hashlib.sha256(script).hexdigest()
        (self.prod/'.flow-script.json').write_text(json.dumps({'script_id':self.script,'sha256':actual}))
        with self.assertRaisesRegex(Conflict,'内容与正式版本不一致'):
            self.write(changes={},metadata={'script_sha256':actual,'required_beats':['B001']})
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(),self.expected)

    def test_engine_lock_prevents_write(self):
        with engine_lock(self.prod):
            with self.assertRaises(ValueError):self.write()
        self.assertFalse(self.store.events(self.pid,'storyboard_write'))

    def test_crash_after_file_write_recovers_without_replay(self):
        from video_flow.engine import write_atomic
        def write_then_crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.storyboard_write.write_atomic',side_effect=write_then_crash):
            with self.assertRaises(OSError):self.write()
        self.assertEqual(self.store.events(self.pid,'storyboard_write')[0]['state'],'pending')
        with self.assertRaisesRegex(Conflict,'待核对'):
            self.store.review(self.pid,self.seg,'分镜','pass','不能通过',version=1,script_id=self.script,require_engine=True)
        recover(self.store)
        self.assertEqual(self.store.events(self.pid,'storyboard_write')[0]['state'],'completed')
        self.assertEqual(json.loads(self.file.read_text())['shots'][0]['action'],'新动作')
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'uninspected')

    def test_crash_before_write_aborts_and_diverged_file_stays_blocked(self):
        with patch('video_flow.storyboard_write.write_atomic',side_effect=OSError('模拟写前中断')):
            with self.assertRaises(OSError):self.write()
        recover(self.store);self.assertEqual(self.store.events(self.pid,'storyboard_write')[0]['state'],'aborted')
        with patch('video_flow.storyboard_write.write_atomic',side_effect=OSError('再次中断')):
            with self.assertRaises(OSError):self.write(request_key='request-2')
        self.file.write_text('{"shots":[]}');recover(self.store)
        self.assertEqual(self.store.events(self.pid,'storyboard_write')[0]['state'],'conflict')
        with self.assertRaisesRegex(Conflict,'待核对'):self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.assertIn('分镜写入待核对',(self.path/'项目状态.md').read_text())


if __name__=='__main__':unittest.main()
