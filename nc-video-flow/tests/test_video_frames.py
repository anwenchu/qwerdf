import hashlib
import json
import subprocess
import tempfile
import unittest
import shutil
from pathlib import Path
from unittest.mock import patch

from video_flow.engine import ENGINE
from video_flow.video_frames import snapshot
from video_flow.visual_attachments import cleanup, validate_launch


class VideoFramesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.prod=self.root/'production';self.prod.mkdir()
        self.source=self.prod/'take.mp4'
        subprocess.run([str(ENGINE/'.venv/bin/ffmpeg'),'-v','error','-f','lavfi','-i','color=red:s=120x200:r=6:d=2',
                        '-c:v','libx264','-pix_fmt','yuv420p','-y',str(self.source)],check=True,capture_output=True)
        self.sha=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.take={'id':'t1','status':'downloaded','shot_id':'S001','file':'take.mp4','sha256':self.sha}
        (self.prod/'tasks.json').write_text(json.dumps({'takes':[self.take]}))
        self.project={'path':str(self.root),'segments':[{'id':'s','version':2,'script_id':'v'}],
                      'shots':[{'id':'h','segment_id':'s','engine_id':'S001'}],
                      'jobs':[{'id':'j','kind':'video','state':'completed','engine_take':'t1','segment_id':'s',
                               'shot_id':'h','segment_version':2,'script_id':'v'}],
                      'assets':[{'kind':'video','path':'production/take.mp4','segment_id':'s','shot_id':'h',
                                 'segment_version':2,'script_id':'v','state':'candidate'}]}

    def tearDown(self):self.tmp.cleanup()

    def test_real_contact_sheet_and_attachment_manifest(self):
        directory,image,meta=snapshot(self.project,self.prod,'j')
        try:
            self.assertEqual(meta['source_sha256'],self.sha)
            self.assertEqual(meta['take_id'],'t1')
            self.assertIs(meta['audio_track'],False)
            self.assertTrue(Path(image).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
            # Adjacent identical frames must remain visibly separate.
            raw=subprocess.run([str(ENGINE/'.venv/bin/ffmpeg'),'-v','error','-i',image,'-f','rawvideo',
                                '-pix_fmt','rgb24','-frames:v','1','-'],check=True,capture_output=True).stdout
            width=1104
            def pixel(x,y):return tuple(raw[(y*width+x)*3:(y*width+x)*3+3])
            self.assertGreater(pixel(100,100)[0],200)
            self.assertEqual(pixel(368,100),(0,0,0))
            self.assertGreater(pixel(400,100)[0],200)
            spec={'command':['codex','--image',image,'-'],'visual_attachment_dirs':[directory],
                  'visual_attachment_manifest':[{'path':image,'sha256':meta['sha256'],'video_job_id':'j'}]}
            validate_launch(spec)
            Path(image).write_bytes(b'changed')
            with self.assertRaises(ValueError):validate_launch(spec)
        finally:cleanup(directory)

    def test_rejects_stale_or_unregistered_video(self):
        self.project['segments'][0]['version']=3
        with self.assertRaises(ValueError):snapshot(self.project,self.prod,'j')
        self.project['segments'][0]['version']=2
        self.project['assets'].clear()
        with self.assertRaises(ValueError):snapshot(self.project,self.prod,'j')

    def test_audio_stream_presence_does_not_imply_speech(self):
        subprocess.run([str(ENGINE/'.venv/bin/ffmpeg'),'-v','error','-f','lavfi','-i','color=red:s=120x200:r=6:d=2',
                        '-f','lavfi','-i','sine=frequency=440:duration=2','-c:v','libx264','-c:a','aac',
                        '-pix_fmt','yuv420p','-shortest','-y',str(self.source)],check=True,capture_output=True)
        self.take['sha256']=hashlib.sha256(self.source.read_bytes()).hexdigest()
        (self.prod/'tasks.json').write_text(json.dumps({'takes':[self.take]}))
        directory,_,meta=snapshot(self.project,self.prod,'j')
        try:self.assertIs(meta['audio_track'],True)
        finally:cleanup(directory)

    def test_rejects_changed_or_foreign_file(self):
        self.source.write_bytes(b'changed')
        with self.assertRaises(ValueError):snapshot(self.project,self.prod,'j')
        self.take['file']='../outside.mp4'
        (self.prod/'tasks.json').write_text(json.dumps({'takes':[self.take]}))
        with self.assertRaises(ValueError):snapshot(self.project,self.prod,'j')

    def test_completed_video_continuation_attaches_samples_without_approving(self):
        from video_flow.worker import start
        self.project.update(id='p',state='制作中',paused=False)
        self.project['jobs'].append({'id':'codex-job','kind':'codex','state':'queued','script_id':'v',
                                     'request_key':'local:event'})
        (self.root/'drafts').mkdir()
        event={'kind':'video_result','payload':json.dumps({'segment_id':'s','script_id':'v','job_id':'j','result':'completed'})}
        project=self.project
        class StubStore:
            def get(self,pid):return project
            def event_by_id(self,pid,eid):return event
            def begin_codex_launch(self,pid,jid,*,contract):
                assert contract['job_id']==jid
            def update_job(self,*args,**kwargs):pass
        prepared=snapshot(self.project,self.prod,'j')
        with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.engine.prepare',return_value=self.prod),patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.codex_runtime.project_options',return_value=dict(model='gpt-preview')), \
             patch('video_flow.video_frames.snapshot',return_value=prepared), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('test')):
            start(StubStore(),'p','codex-job')
        spec=json.loads((self.root/'drafts/codex-codex-job.spec.json').read_text())
        self.assertEqual(spec['command'][spec['command'].index('--model')+1],'gpt-preview')
        self.assertIn('--image',spec['command'])
        self.assertEqual(spec['visual_attachment_manifest'][0]['video_sha256'],self.sha)
        self.assertIn('不能据此判断动态、对白、口型或整段质量通过',spec['prompt'])
        self.assertIn('没有音轨',spec['prompt'])
        self.assertIn('音轨存在不代表有声音或对白正确',spec['prompt'])
        self.assertFalse(Path(spec['visual_attachment_dir']).exists())

    def test_review_source_requires_matching_attestation_and_current_video(self):
        from test_store import to_video
        from video_flow.engine import prepare
        from video_flow.store import Store,Conflict
        from video_flow.visual_attachments import manifest_digest
        store=Store(self.root/'projects');p=store.create('抽样凭据',2,'9:16',1);pid=p['id']
        script=store.save_draft(pid,'B001 测试');store.confirm_script(pid,script,'confirm')
        with store.connect(Path(p['path']),True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
        segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
        shot=store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        production=prepare(store.get(pid));version=to_video(store,pid,segment)
        video=store.start_job(pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'synthetic'})
        file=production/'synthetic.mp4';shutil.copyfile(self.source,file)
        (production/'tasks.json').write_text(json.dumps({'takes':[{'id':'t1','status':'downloaded','shot_id':'S001',
                                                                 'file':file.name,'sha256':self.sha}]}))
        # A downloaded video belongs to a submitted request. Importing one before
        # submission correctly cancels the queued first take and emits a failure.
        with store.connect(Path(p['path']),True) as db:
            db.execute("UPDATE jobs SET state='submitted',engine_take='t1' WHERE id=?",(video,))
            db.execute("UPDATE events SET state='superseded' WHERE kind='local_continuation' AND state='pending'")
        store.add_asset(pid,{'kind':'video','path':'production/synthetic.mp4','segment_id':segment,'shot_id':shot,
                             'segment_version':version,'script_id':script})
        store.update_job(pid,video,'completed');claim=store.claim_rollback(pid);codex=claim['job_id']
        store.begin_codex_launch(pid,codex)
        manifest=[{'path':'/tmp/sample.png','sha256':'a'*64,'video_job_id':video,'video_take_id':'t1','video_sha256':self.sha}]
        drafts=Path(p['path'])/'drafts';spec=drafts/('codex-'+codex+'.spec.json');receipt=drafts/('codex-'+codex+'.attachments.json')
        spec.write_text(json.dumps({'job_id':codex,'visual_attachment_manifest':manifest}))
        receipt.write_text(json.dumps({'job_id':codex,'manifest_sha256':manifest_digest(manifest)}))
        def review():store.review(pid,segment,'视频','uninspected','抽样，声音未检查',shot,version,script,video_sample_job_id=codex)
        def fingerprint():
            with store.connect(Path(p['path'])) as db:
                return store.production_fingerprint(db)
        store.review(pid,segment,'视频','uninspected','临时预览，等待原片核对',shot,version,script)
        before=fingerprint()
        review();record=store.get(pid)['reviews'][0]
        self.assertEqual(record['video_sample_evidence']['video_job_id'],video)
        verified=fingerprint()
        self.assertNotEqual(before,verified)
        review()
        self.assertEqual(verified,fingerprint())
        receipt.write_text(json.dumps({'job_id':codex,'manifest_sha256':'bad'}))
        with self.assertRaisesRegex(Conflict,'来源不可核实'):review()
        other=[{**manifest[0],'video_job_id':'another-video'}]
        spec.write_text(json.dumps({'job_id':codex,'visual_attachment_manifest':other}))
        receipt.write_text(json.dumps({'job_id':codex,'manifest_sha256':manifest_digest(other)}))
        with self.assertRaisesRegex(Conflict,'没有唯一对应视频'):review()
        spec.write_text(json.dumps({'job_id':codex,'visual_attachment_manifest':manifest}))
        receipt.write_text(json.dumps({'job_id':codex,'manifest_sha256':manifest_digest(manifest)}))
        # Rejecting an actual take should not prevent looking at the following
        # unshot frame. Preserve the verdict on live review and legacy resume.
        store.review(pid,segment,'视频','fail','已拍动作晚到',shot,version,script,video_sample_job_id=codex)
        def state():
            seg=store.get(pid)['segments'][0]
            return seg['status'],seg['issue']
        self.assertEqual(state(),('待检查','已拍动作晚到'))
        with store.connect(Path(p['path']),True) as db:
            db.execute("UPDATE segments SET status='blocked' WHERE id=?",(segment,))
        store.set_paused(pid,True)
        store.set_paused(pid,False)
        self.assertEqual(state(),('待检查','已拍动作晚到'))
        self.assertEqual(store.get(pid)['reviews'][0]['verdict'],'fail')
        store.review(pid,segment,'视频','fail','整段阻断',version=version,script_id=script)
        store.set_paused(pid,True)
        store.set_paused(pid,False)
        self.assertEqual(state()[0],'blocked')
        file.write_bytes(b'changed')
        with self.assertRaisesRegex(Conflict,'文件已变化'):review()
        self.assertEqual(len(store.events(pid,'review_video_samples')),3)


if __name__=='__main__':unittest.main()
