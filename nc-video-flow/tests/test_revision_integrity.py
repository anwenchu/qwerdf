"""Concurrency fences and cross-version board integrity with offline text fixtures."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from video_flow import cli, settings, worker
from video_flow.production_script import compile_script, manifest
from video_flow.scoped_preflight import check_segment,validate
from video_flow.server import Handler
from video_flow.store import Conflict,Store
from video_flow.synchronize import sync_scripts


class RevisionIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        for guard in (patch.object(settings,'ROOT',root),patch.object(worker,'ROOT',root),
                      patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_ENABLE_AUTOMATION':'1'}),
                      patch('subprocess.Popen',side_effect=AssertionError('offline only'))):
            guard.start()
            self.addCleanup(guard.stop)
        self.s=Store(root)

    def setup_project(self,parts=('甲进门。','乙还钥匙。'),*,shared=None):
        p=self.s.create('多段版本',5*len(parts),'9:16',1)
        pid=self.pid=p['id']
        self.path=Path(p['path'])
        source=''.join(('' if not i or (shared or {}).get(i) else '\n\n')+t for i,t in enumerate(parts))
        old=self.old=self.s.save_draft(pid,source)
        self.s.confirm_script(pid,old,'first')
        self.segs=[]
        self.shots=[]
        for i,part in enumerate(parts):
            seg=self.s.add_segment(pid,dict(position=i+1,start=5*i,end=5*(i+1),title=str(i+1),script_id=old),True)
            self.shots.append(self.s.add_shot(pid,seg,dict(position=1,title='镜',engine_id='S%03d'%(i+1),version=1,script_id=old),True))
            self.s.set_segment_script(pid,seg,part,1,old,source.index(part),shared_beat=(shared or {}).get(i))
            self.segs.append(seg)
        prod=self.prod=self.path/'production'
        prod.mkdir()
        content,mapping=compile_script(source,old)
        (prod/'.flow-script.json').write_text(json.dumps(mapping))
        (prod/'script.md').write_text(content)
        (prod/'project.json').write_text('{"auto_flow":{"version":1,"authorized":true}}')
        (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S%03d'%(i+1),'action':part} for i,part in enumerate(parts)]}))

    def post(self,action,data):
        h=Handler.__new__(Handler)
        h.command='POST';h.path=f'/api/projects/{self.pid}/'+action
        h.server=SimpleNamespace(store=self.s)
        h.check_origin=lambda:None
        h.reply=lambda status,body:body
        h.body=lambda:data
        return h.dispatch()

    def new_script(self,source):
        self.new=self.s.save_draft(self.pid,source)
        self.s.confirm_script(self.pid,self.new,'next')
        sync_scripts(self.s,self.pid)

    def context(self):
        p=self.s.get(self.pid)
        return {x['id']:x['version'] for x in p['segments']},p['impact_fingerprint']

    def review(self,i):
        self.s.review(self.pid,self.segs[i],'分镜','pass','检查版本',version=1,script_id=self.old,require_engine=True)
        self.s.set_stage(self.pid,self.segs[i],'首帧',1,require_engine=True)

    def preview_start(self):
        job=self.s.start_job(self.pid,dict(kind='edit',request_key='preview'))
        self.s.begin_local_job(self.pid,job,'edit',managed_preview=True)
        return job

    def finish(self,job):
        path=self.path/'outputs'/('preview-'+job+'.txt')
        path.write_text('text only')
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        script=self.s.get(self.pid)['script_id']
        path.with_suffix('.json').write_text(json.dumps(dict(preview=True,preview_job_id=job,output_sha256=digest,
            manifest_version=2,frame_count=240,timeline_duration=10,fps=24,
            clips=[dict(shot=shot,placeholder=True,duration=5,frame_count=120,risks=[],issues=[],padding=[],review='uninspected')
                for shot in ('S001','S002')])))
        self.s.finish_preview(self.pid,job,preview=dict(path=str(path.relative_to(self.path)),script_id=script,
            preview_job_id=job,output_sha256=digest))

    def test_late_writer_never_retires_new_handoff_or_switches_to_discussion(self):
        self.setup_project()
        self.new_script('甲先敲门。\n\n乙还钥匙。')
        saved=self.post('drafts',dict(content='甲进门。\n\n乙收钥匙。',base_script=self.old))
        self.assertTrue(saved['conflict'])
        now=self.s.get(self.pid)
        self.assertEqual((now['script_id'],now['state']),(self.new,'剧本确定'))
        self.assertEqual(now['scripts'][-1]['base_script'],self.old)
        self.assertEqual(self.s.event_by_id(self.pid,'next')['state'],'pending')
        with self.assertRaises(Conflict):self.s.confirm_script(self.pid,saved['id'],'late')
        with self.assertRaisesRegex(Conflict,'base-script'):
            self.post('drafts',dict(content='无基线旧客户端'))
        self.assertTrue(self.post('drafts',dict(content='过期的首次创作',base_script=None))['conflict'])
        self.assertFalse(self.post('drafts',dict(content='已核对新定稿',base_script=self.new))['conflict'])

    def test_cli_draft_binds_explicit_opening_version(self):
        self.setup_project()
        for arg,expected in ((self.old,self.old),('none',None)):
            with patch.object(sys,'argv',['cli','draft',self.pid,str(self.prod/'script.md'),'--base-script',arg]),patch.object(cli,'call',return_value={}) as send,patch('sys.stdout',io.StringIO()):
                cli.main()
            self.assertEqual(send.call_args.args[1]['base_script'],expected)

    def test_first_save_compatible_and_restore_enforces_same_baseline(self):
        self.pid=self.s.create('新剧',10,'9:16',1)['id']
        self.assertFalse(self.post('drafts',{'content':'起稿'})['conflict'])
        self.setup_project()
        self.new_script('已改稿')
        with self.assertRaisesRegex(Conflict,'base-script'):
            self.post('restore-draft',{'script_id':self.old})
        self.assertTrue(self.post('restore-draft',{'script_id':self.old,'base_script':self.old})['conflict'])
        self.assertFalse(self.post('restore-draft',{'script_id':self.old,'base_script':self.new})['conflict'])

    def test_stale_ranges_cannot_commit_impact_or_authored_revision(self):
        self.setup_project(('甲进门。甲落座。','乙还钥匙。'))
        previous=self.s.revision_context(self.pid)
        self.s.set_segment_script(self.pid,self.segs[0],'甲进门。',1,self.old)
        with self.assertRaises(Conflict):
            self.s.revise_script(self.pid,content='甲进门。\n\n乙收钥匙。',note='改台词',affected=self.segs,**previous)
        self.new_script('甲进门。甲落座。\n\n乙收钥匙。')
        before=self.context()
        self.s.set_segment_script(self.pid,self.segs[1],'甲落座。\n\n乙还钥匙。',1,self.old,shared_beat='B001')
        self.assertNotEqual(before,self.context())
        with self.assertRaises(Conflict):self.s.apply_script_impact(self.pid,self.new,self.segs,'旧快照',*before)
        self.s.apply_script_impact(self.pid,self.new,self.segs,'重新比较',*self.context())

    def test_during_impact_only_historical_preview_no_delivery(self):
        self.setup_project()
        self.new_script('甲进门。\n\n乙收钥匙。')
        self.finish(self.preview_start())
        state=self.s.get(self.pid)
        self.assertEqual(state['state'],'剧本确定')
        self.assertEqual(state['assets'][0]['state'],'historical')
        self.assertFalse(self.s.events(self.pid,'preview_ready','pending'))
        self.s.apply_script_impact(self.pid,self.new,[self.segs[1]],'第二段动作改变',*self.context())
        self.assertIn('job_id',self.s.claim_event(self.pid,'next'))

    def test_impact_before_completion_invalidates_only_if_inputs_changed(self):
        for modified in (False,True):
            with self.subTest(modified=modified):
                self.setup_project()
                self.new_script('甲进门。\n\n乙收钥匙。' if modified else '甲进门。\n\n乙还钥匙。')
                job=self.preview_start()
                self.s.apply_script_impact(self.pid,self.new,[self.segs[1]] if modified else [],'已比较',*self.context())
                self.finish(job)
                self.assertEqual(self.s.get(self.pid)['assets'][0]['state'],'historical' if modified else 'candidate')
                self.assertIn('job_id',self.s.claim_event(self.pid,'next'))

    def test_late_notice_rechecks_timeline(self):
        self.setup_project()
        self.finish(self.preview_start())
        event=self.s.events(self.pid,'preview_ready')[0]
        # A normal stage advance changes version even when the file still exists.
        self.review(0)
        self.assertFalse(self.s.begin_handoff_delivery(self.pid,event['id']))
        self.assertEqual(self.s.get(self.pid)['assets'][0]['state'],'historical')

    def scopes(self):
        with self.s.connect(self.path) as db:
            return manifest(db,db.execute('SELECT * FROM project').fetchone(),json.loads((self.prod/'.flow-script.json').read_text()))

    def test_shared_beat_survives_insertions_without_reopening_unchanged_frames(self):
        self.setup_project(('门响。','乙伸手。','甲递出钥匙。'),shared={2:'B002'})
        self.review(1);self.review(2)
        self.new_script('门响。\n\n灯亮。\n\n乙伸手。甲递出钥匙。')
        self.s.apply_script_impact(self.pid,self.new,[self.segs[0]],'第一段增加灯光',*self.context())
        self.s.set_segment_script(self.pid,self.segs[0],'门响。\n\n灯亮。',2,self.new)
        scopes=self.scopes()
        self.assertEqual(scopes[2]['shared_parts'],{'B003':{'index':2,'count':2}})
        self.assertEqual(scopes[1]['beat_aliases'],{'B002':'B003'})
        self.assertTrue(all(x['stage']=='首帧' and x['version']==2 for x in self.s.get(self.pid)['segments'][1:]))
        for i in (1,2):
            shot=dict(beat_refs=['B002'],seconds=5,beat_part=dict(index=i,count=2))
            self.assertEqual(check_segment([shot],scopes[i])[0]['beat_refs'],['B003'])
            self.assertEqual(shot['beat_refs'],['B002'])
            with self.assertRaisesRegex(Conflict,'beat_part'):
                check_segment([{**shot,'beat_part':dict(index=3-i,count=2)}],scopes[i])
        from video_flow.scoped_preflight import review_refs
        # Both halves are needed to check the reveal once. The changed first
        # segment is intentionally absent, and must not block this operation.
        board=[dict(id='S00'+str(i+1),beat_refs=['B002'],seconds=5,beat_part=dict(index=i,count=2))
               for i in (1,2)]
        (self.prod/'project.json').write_text(json.dumps(dict(film_review=1)))
        (self.prod/'shots.json').write_text(json.dumps(dict(shots=board)))
        with self.s.connect(self.path) as db:
            self.assertEqual(review_refs(db,self.prod,shot_ids=['S003']),
                             {s['id']:[['B002'],['B003']] for s in board})

    def test_deleted_earlier_beat_projects_full_segment_in_engine_only(self):
        self.setup_project(('门响。\n\n灯亮。','乙伸手。\n\n甲递出钥匙。'))
        self.new_script('门响。\n\n乙伸手。\n\n甲递出钥匙。')
        self.s.apply_script_impact(self.pid,self.new,[self.segs[0]],'删除第一段灯光',*self.context())
        self.s.set_segment_script(self.pid,self.segs[0],'门响。',2,self.new)
        scope=self.scopes()[1]
        self.assertEqual(scope['beat_aliases'],{'B003':'B002','B004':'B003'})
        shot=dict(id='S002',seconds=5,beat_refs=['B003','B004'],characters=[],dialogue=[],
                  purpose='试探',action='递出钥匙',camera='固定',visual='门边',start_state='伸手',end_state='递出',prompt='镜头',edit={'in':0,'out':5})
        with self.assertRaisesRegex(Conflict,'漏拍'):
            check_segment([{**shot,'beat_refs':['B002','B004']}],scope)
        marker=json.loads((self.prod/'.flow-script.json').read_text())
        board=dict(shots=[shot],required_beats=marker['required_beats'],script_sha256=marker['sha256'])
        config=dict(ratio='9:16',width=720,height=1280,fps=24,target_seconds=10,max_shot_seconds=15,
                    audio_mode='native',story_mode='dialogue',characters=[],creative_policy=None)
        from video_flow.engine import ENGINE
        with patch.object(sys,'path',[str(ENGINE/'skills/nc-drama/scripts'),*sys.path]):
            validate(self.prod,config,board,['S002'],scope)
        self.assertEqual(shot['beat_refs'],['B003','B004'])

    def test_projected_reveals_keep_original_review_and_generation_hashes(self):
        from video_flow.engine import ENGINE
        from video_flow.scoped_preflight import review_refs
        self.setup_project(('门响。\n\n灯亮。','乙伸手。\n\n甲递出钥匙。'))
        self.new_script('门响。\n\n乙伸手。\n\n甲递出钥匙。')
        self.s.apply_script_impact(self.pid,self.new,[self.segs[0]],'删灯光',*self.context())
        self.s.set_segment_script(self.pid,self.segs[0],'门响。',2,self.new)
        marker=json.loads((self.prod/'.flow-script.json').read_text())
        with patch.object(sys,'path',[str(ENGINE/'skills/nc-drama/scripts'),*sys.path]):
            import common, film_story, grok, quality, video
            p=dict(creative_policy='enterprise-v1',creative_version=2,film_review=1,
                   ratio='9:16',width=720,height=1280,fps=24,target_seconds=10,max_shot_seconds=15,
                   audio_mode='native',story_mode='dialogue',characters=[])
            shot=dict(id='S002',seconds=5,beat_refs=['B003','B004'],characters=[],dialogue=[],
                      purpose='试探',action='递出钥匙',camera='固定',visual='门边',start_state='伸手',
                      end_state='递出',prompt='门边，乙伸手，甲递出钥匙。',performance=[],
                      sound=dict.fromkeys(quality.SOUND_FIELDS,'雨声'),
                      cinema=dict(dict.fromkeys(('scene','dramatic_change','staging','camera_motivation',
                                  'cut_motivation','reaction_time','screen_treatment'),'门边'),
                                  focus='门边',reveal=dict(turn='乙伸手',payoff='递出钥匙')),
                      execution=dict(strategy='固定',risk='low',fallback='近景',capability_evidence='夹具',
                                     cues=[dict(at=1,until=2,cue='乙伸手'),dict(at=3,until=4,cue='甲递出钥匙')]))
            board=dict(shots=[shot],required_beats=marker['required_beats'],script_sha256=marker['sha256'])
            story=dict(dict.fromkeys(quality.STORY_FIELDS,'夹具'),expectation='门不会开',effect='松一口气',
                       arc=dict(hook='B001',turn='B002',payoff='B003'))
            creative=dict(version=1,script_sha256=marker['sha256'],story=story,characters=[],
                          beats=[dict(dict.fromkeys(quality.BEAT_FIELDS,'递钥匙'),id=b) for b in marker['required_beats']])
            for key,value in [('creative',creative),('shots',board),('project',p),('tasks',dict(takes=[])),
                              ('provider',grok.DEFAULT),('workflow',dict(plan=None))]:
                common.save(self.prod/(key+'.json'),value)
            before=(self.prod/'shots.json').read_bytes()
            with self.s.connect(self.path) as db:
                projected=film_story.ReviewProject(p,review_refs(db,self.prod,shot_ids=['S002']))
            self.assertEqual(projected.refs,{'S002':[['B003','B004'],['B002','B003']]})
            with self.assertRaisesRegex(ValueError,'节拍不符'):
                quality.validate_direction(p,board,root=self.prod)
            quality.validate_direction(projected,board,root=self.prod)
            validate(self.prod,projected,board,['S002'],self.scopes()[1])
            self.assertEqual(quality.binding(self.prod,p,board,'director'),
                             quality.binding(self.prod,projected,board,'director'))
            output=io.StringIO()
            with patch.object(sys,'argv',['video.py','plan',str(self.prod),'S002','--managed-plan']), \
                    patch.object(sys,'stdout',output),patch.object(video,'request',side_effect=AssertionError('offline')):
                video.main()
            plan=json.loads(output.getvalue())
            self.assertEqual(plan['_managed_request']['input_sha256'], common.inputs(self.prod,p,shot))
            self.assertEqual(plan['prompt'],shot['prompt'])
            self.assertEqual(before,(self.prod/'shots.json').read_bytes())
            shot['beat_refs']=['B002','B004']
            common.save(self.prod/'shots.json',board)
            with self.s.connect(self.path) as db,self.assertRaisesRegex(Conflict,'漏拍'):
                review_refs(db,self.prod,shot_ids=['S002'])

    def test_changed_shared_boundary_requires_only_adjacent_review_and_is_repairable(self):
        self.setup_project(('门响。','乙伸手。','甲递出钥匙。','落幕。'),shared={2:'B002'})
        self.new_script('门响。\n\n乙伸手。\n\n甲递出钥匙。\n\n落幕。')
        self.s.apply_script_impact(self.pid,self.new,[],'文字未改但切分有变化',*self.context())
        scopes=self.scopes()
        self.assertEqual([s['position'] for s in scopes if s.get('review_reason')],[2,3])
        with self.assertRaisesRegex(Conflict,'共享节拍'):
            check_segment([dict(beat_refs=['B002'],seconds=5)],scopes[1])
        check_segment([dict(beat_refs=['B003'],seconds=5)],scopes[-1])
        for i,part in [(1,'乙伸手。'),(2,'甲递出钥匙。')]:
            self.s.set_segment_script(self.pid,self.segs[i],part,1,self.old)
        self.assertFalse(any(s.get('review_reason') for s in self.scopes()))

    def test_shot_registration_does_not_count_as_bound(self):
        self.setup_project()
        self.review(0)
        (self.path/'assets/candidate.txt').write_text('inert file')
        self.s.add_asset(self.pid,dict(kind='image',segment_id=self.segs[0],segment_version=2,shot_id=self.shots[0],
                             script_id=self.old,path='assets/candidate.txt'))
        p=self.s.get(self.pid,include_progress=True)
        self.assertFalse(p['assets'][0]['usable'])
        media=p['segments'][0]['media']
        self.assertEqual((media['registered_images'],media['images'],media['reviewed_images']),(1,0,0))
        self.assertEqual(self.s.progress(self.pid)['segments'][0]['media'],media)
        self.assertIn('已绑定首帧 0/1',(self.path/'项目状态.md').read_text())

    def test_binding_and_review_belong_to_current_engine_image(self):
        self.setup_project()
        self.review(0)
        (self.prod/'image.txt').write_text('fixture')
        asset=self.s.add_asset(self.pid,dict(kind='image',segment_id=self.segs[0],segment_version=2,shot_id=self.shots[0],
                             script_id=self.old,path='production/image.txt'))
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'art_bind',dict(asset_record_id=asset,engine_asset_id='F001',asset_sha256='a'*64),'completed')
        def counts():
            media=self.s.progress(self.pid)['segments'][0]['media']
            return media['registered_images'],media['images'],media['reviewed_images']
        self.assertEqual(counts(),(1,0,0))
        board=self.prod/'shots.json'
        data=json.loads(board.read_text())
        data['shots'][0].update(first_frame='image.txt',art_refs=['F001'])
        board.write_text(json.dumps(data))
        self.assertEqual(counts(),(1,1,0))
        with self.s.connect(self.path,True) as db:
            db.execute("INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created) VALUES('r',?,?,'首帧','pass','测试',?,2,'t')",
                       (self.segs[0],self.shots[0],self.old))
            self.s.event(db,'review_visual_evidence',dict(review_id='r',image_sha256='a'*64),'recorded')
        self.assertEqual(counts(),(1,1,1))
        data['shots'][0]['first_frame']='other.txt'
        board.write_text(json.dumps(data))
        self.assertEqual(counts(),(1,0,0))

    def test_readonly_legacy_binding_stays_visible_without_becoming_verified(self):
        self.setup_project()
        (self.path/'assets/old.txt').write_text('legacy')
        asset=self.s.add_asset(self.pid,dict(kind='image',segment_id=self.segs[0],segment_version=1,shot_id=self.shots[0],
                             script_id=self.old,path='assets/old.txt'))
        with self.s.connect(self.path,True) as db:
            db.execute('UPDATE project SET legacy=1, paused=1')
            db.execute("UPDATE assets SET state='原有绑定' WHERE id=?",(asset,))
        media=self.s.progress(self.pid)['segments'][0]['media']
        self.assertEqual((media['images'],media['reviewed_images']),(1,0))
        self.assertIn('只读',media['generation_check'])
