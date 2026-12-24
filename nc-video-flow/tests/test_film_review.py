"""Use a genuine local claim with inert image and output bytes, no external worker."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import test_release_read
import test_screening
from video_flow import board_read, edit_review, film_review, local_claim, screening
from video_flow.task_context import Task, VisualInputsChanged
from video_flow.store import Conflict


class FilmReviewTests(unittest.TestCase):
    def setUp(self):
        f=test_release_read.ReleaseReadTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store,self.path,self.pid=f.store,f.path,f.pid
        side=self.path/'edit.json'
        side.write_text('{}')
        movie=self.path/'edit.ref'
        clip=dict(f.clip,frame_count=120,duration=5,**{'in':0,'out':5})
        self.m=dict(f.manifest,film_review=1,cut_mode='source_decisions',clips=[clip],
                    output_sha256=hashlib.sha256(movie.read_bytes()).hexdigest(),
                    manifest_sha256=hashlib.sha256(side.read_bytes()).hexdigest())
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(self.m),))
            p=db.execute('SELECT * FROM project').fetchone()
            job=dict(id='old',script_id='v',input_snapshot=self.store.timeline_snapshot(db))
            self.assertTrue(edit_review.queue(self.store,db,p,job,f.preview,self.m))
            self.assertFalse(edit_review.queue(self.store,db,p,job,f.preview,self.m))
            claim=local_claim.claim(self.store,db,self.path,self.pid)
            self.job=dict(db.execute('SELECT * FROM jobs WHERE id=?',(claim['job_id'],)).fetchone())
            self.details=json.loads(db.execute('SELECT payload FROM events WHERE id=?',(claim['event_id'],)).fetchone()[0])
        self.sample=dict(times=[0,1.25],duration=5,clips=[clip],fps=24,shots={},movie=movie)
        self.task=Task(images=['a.png'],manifest=[dict(sha256='d'*64)])
        self.enable=patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0')
        self.enable.start()
        self.addCleanup(self.enable.stop)

    def call(self,**changes):
        film_review.prepare(self.store,self.store.get(self.pid),self.job,dict(self.details,**changes),self.task,self.sample)

    def view(self):
        return self.store.get(self.pid)['release_review']

    def observe(self,*args,**kwargs):
        self.assertEqual(args,(['a.png'],[0,1.25],5))
        self.assertEqual(kwargs,dict(digests=['d'*64],model=None,effort=None,speed='standard'))
        self.assertEqual(self.view()['screening']['state'],'observing')
        return screening.validate(test_screening.report(),[0,1.25],5)

    def test_durable_feedback_on_board_and_to_editor(self):
        with patch.object(screening,'run',side_effect=self.observe) as run:
            self.call()
            self.call()
            run.assert_called_once()
        self.assertIn('先让门口的人入画',self.task.prompt)
        self.assertIn('专业复看',self.task.prompt)
        self.assertIn('原片拍到而剪掉',self.task.prompt)
        self.assertIn('不能断言动作没发生',self.task.prompt)
        self.assertIn('排演和剪辑标注',self.task.prompt)
        r=self.view()
        self.assertIn('首看疑点待复核 · 视觉美术',r['pending'])
        self.assertTrue(r['screening']['dimensions'][-1]['blocker'])
        self.assertEqual(r['failed'],['S001','第 1 段整段'])
        self.assertEqual(r['state'],'failed')
        self.assertEqual(len(r['screening']['dimensions']),8)
        self.assertEqual(r,self.store.catalog()[0]['release_review'])
        status=(self.path/'项目状态.md').read_text()
        self.assertIn('1.25 秒想划走',status)
        self.assertIn('结尾感受 · 没看到来的人。',status)
        self.assertIn('首看疑点待复核 · 视觉美术',status)
        self.assertEqual(len(self.store.events(self.pid,'film_review')),1)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(dict(self.m,output_sha256='0'*64)),))
        self.assertEqual(self.view()['screening']['state'],'unavailable')
        self.assertNotIn('首看疑点待复核 · 视觉美术',self.view()['pending'])

    def test_silent_concern_holds_acceptance_but_only_actual_cut_can_fail(self):
        report=test_screening.report()
        report['ending']='<结尾>\n'+('等' * 190)+'不想重看。'
        impression=screening.validate(report,[0,1.25],5)
        with patch.object(screening,'run',return_value=impression):
            self.call()
        status=(self.path/'项目状态.md').read_text()
        self.assertIn('结尾感受 · 结尾 等',status)
        self.assertNotIn('<结尾>',status)
        self.assertNotIn('等' * 180,status)
        self.assertIn('不想重看。',status)
        project=self.store.get(self.pid)
        av=dict(asset_id='edit',video_sha256=self.m['output_sha256'],failed=0,unverified=0,shots=1,cuts=0)
        expected='video-v1:'+hashlib.sha256(json.dumps([['a','source.ref','a'*64]]).encode()).hexdigest()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE reviews SET verdict='pass',engine_hash=?",(expected,))
            r=board_read.release_review(db,project,project['assets'],av)
            self.assertEqual((r['state'],r['failed'],r['pending']),
                             ('unverified',[],['首看疑点待复核 · 视觉美术']))
            db.execute("""INSERT INTO reviews(id,segment_id,stage,verdict,evidence,script_id,segment_version,created)
                          VALUES('cut','s','剪辑','fail','动作被剪掉','v',6,'now')""")
            self.store.event(db,'cut_finding',dict(preview_asset_id='edit',output_sha256=self.m['output_sha256']),
                             'recorded','cut-finding-cut')
            r=board_read.release_review(db,project,project['assets'],av)
            self.assertEqual((r['state'],r['failed']),('failed',['第 1 段剪辑']))
            self.assertEqual(r['pending'],['首看疑点待复核 · 视觉美术'])

    def test_unavailable_is_not_success_and_no_repeat(self):
        with patch.object(screening,'run',return_value=film_review._missing('未取得画面')) as run:
            self.call()
            self.call()
            run.assert_called_once()
        self.assertIn('独立试看',self.view()['pending'])
        self.assertIn('未取得画面',self.task.prompt)
        self.assertIn('专业复看',self.task.prompt)

    def test_missing_attachment_never_calls_model(self):
        self.sample=None
        with patch.object(screening,'run') as run:
            self.call()
            run.assert_not_called()
        self.assertEqual(self.view()['screening']['state'],'unavailable')

    def test_stale_during_review_cannot_launch_editor(self):
        def switch(*args,**kwargs):
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE assets SET state='historical' WHERE id='edit'")
            return screening.validate(test_screening.report(),[0,1.25],5)
        with patch.object(screening,'run',side_effect=switch),self.assertRaises(VisualInputsChanged):
            self.call()
        self.assertIsNone(self.view())
        with self.assertRaises(Conflict):self.store.begin_codex_launch(self.pid,self.job['id'])

    def test_manifest_change_is_terminal_before_reclaim(self):
        self.assertTrue(self.store.return_unstarted_codex(self.pid,self.job['id']))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(dict(self.m,output_sha256='f'*64)),))
            for _ in range(2):
                self.assertIsNone(local_claim.claim(self.store,db,self.path,self.pid))
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)
            row=db.execute("SELECT state,error FROM events WHERE kind='local_continuation'").fetchone()
            self.assertEqual(row['state'],'superseded')
            self.assertIn('清单',row['error'])

    def test_stale_media_never_reclaims(self):
        self.sample=None
        (self.path/'edit.ref').write_bytes(b'wrong')
        with patch.object(screening,'run') as run,self.assertRaises(VisualInputsChanged):
            self.call()
        run.assert_not_called()
        self.assertTrue(self.store.return_unstarted_codex(self.pid,self.job['id']))
        with self.store.connect(self.path,True) as db:
            self.assertIsNone(local_claim.claim(self.store,db,self.path,self.pid))
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)

    def test_rough_edit_needs_bound_observation_even_if_media_exists(self):
        self.m['cut_mode']='rough'
        self.details['cut_mode']='rough'
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(self.m),))
            db.execute("UPDATE events SET payload=? WHERE kind='local_continuation'",(json.dumps(self.details),))
        def check():
            with self.store.connect(self.path) as db:
                edit_review.check_scope(db,{'version':1},'edit:edit:source',self.path)
        with self.assertRaises(Conflict):check()
        with patch.object(screening,'run',side_effect=self.observe):self.call()
        check()
        (self.path/'edit.json').write_text('[]')
        with self.assertRaises(Conflict):check()

    def test_task_context_passes_first_look_only_to_editor(self):
        from video_flow import task_context
        def attach(project,details,task):
            task.manifest.extend(self.task.manifest)
            task.images.extend(self.task.images)
            task.requires_review_images=True
            return self.sample
        with patch.object(screening,'run',side_effect=self.observe) as watch, patch.object(
                edit_review,'attach',side_effect=attach), patch.object(task_context,'build',return_value='编剧原意'):
            task=task_context.prepare_task(self.store,self.store.get(self.pid),self.job,self.path,self.path)
        watch.assert_called_once()
        self.assertNotIn('编剧原意',str(watch.call_args))
        self.assertTrue(task.requires_review_images)
        for text in ('编剧原意','先让门口的人入画','复看定位','这是已经选剪的版本','不再导出'):
            self.assertIn(text,task.prompt)
        self.assertLess(task.prompt.index('先让门口的人入画'),task.prompt.index('复看定位'))

    def test_ineligible_no_output_or_observation(self):
        with patch.object(screening,'run') as run:
            self.call(film_review=None)
            self.call(action='unrelated')
            with patch.dict(os.environ,VIDEO_FLOW_SIMULATION='1'):self.call()
            with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='0'):self.call()
            with self.assertRaises(VisualInputsChanged):self.call(output_sha256='d'*64)
            run.assert_not_called()
        self.assertFalse(self.store.events(self.pid,'film_review'))
