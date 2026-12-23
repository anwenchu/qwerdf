"""Exercise actual claim, version and evidence boundaries without encoding or submitting."""
import json
import unittest

import test_release_read
from video_flow import edit_review, source_edit, scheduler, local_claim, run_control
from video_flow.store import Conflict


class EditWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.fixtures=f=test_release_read.ReleaseReadTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store,self.pid,self.path=f.store,f.pid,f.path
        self.plan=dict(version=1,clips=[dict(shot='S001',take='one',source_sha256='a'*64,
                        **{'in':0,'out':5},reason='等对方放下水杯',keep=[dict(start=2,end=4,action='杯底触桌')])])

    def test_decisions_bound_to_job_before_launch(self):
        body=dict(kind='edit',request_key='cut-001',cut_decisions=self.plan)
        key=self.store.start_job(self.pid,body)
        self.assertEqual(key,self.store.start_job(self.pid,body))
        with self.assertRaises(Conflict):
            self.store.start_job(self.pid,dict(body,cut_decisions=dict(self.plan,other=True)))
        job=self.store.begin_local_job(self.pid,key,'edit',managed_preview=True)
        self.assertEqual(json.loads(source_edit.payload(self.store,self.pid,job)),self.plan)
        with self.assertRaisesRegex(ValueError,'时间轴'):
            source_edit.payload(self.store,self.pid,dict(job,input_snapshot='new'))
        with self.assertRaisesRegex(ValueError,'仅完整'):
            self.store.start_job(self.pid,dict(body,kind='video'))

    def test_missing_shot_rolls_back_job(self):
        plan=dict(version=1,clips=[dict(shot='wrong')])
        with self.assertRaisesRegex(Conflict,'顺序'):
            self.store.start_job(self.pid,dict(kind='edit',request_key='wrong',cut_decisions=plan))
        with self.store.connect(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind='edit'").fetchone())

    def test_recovery_cannot_publish_other_cut(self):
        # Pre-frame-based launch receipt, as originally persisted without source_fps.
        inputs=dict(cut_decisions_sha256=source_edit.signature(self.plan),
                    source_windows='951ac53ac09c4f369d80efbf87edea68c6c5e9ca84f3d4fb16f0f5a30147a4ac')
        clip=dict(self.fixtures.clip,**{'in':0,'out':5})
        m=dict(cut_decisions_sha256=inputs['cut_decisions_sha256'],cut_mode='source_decisions',clips=[clip])
        source_edit.verify(inputs,m)
        for change in (dict(cut_decisions_sha256='stale'),dict(cut_mode='rough'),
                       dict(clips=[dict(clip,placeholder=True)]),
                       dict(clips=[dict(clip,take='different')]),
                       dict(clips=[dict(clip,out=4.96)]),
                       dict(clips=[dict(self.fixtures.clip,padding=[1])])):
            with self.assertRaises(ValueError): source_edit.verify(inputs,dict(m,**change))

    def test_normalized_frame_windows_keep_original_source_and_order(self):
        first=dict(self.plan['clips'][0],**{'in':.0417,'out':1.5417})
        second=dict(first,shot='S002',take='two',source_sha256='b'*64)
        plan=dict(version=1,clips=[first,second])
        inputs=dict(cut_decisions_sha256=source_edit.signature(plan),source_fps=24,
                    source_windows=source_edit.windows(plan['clips'],24))
        clips=[dict(c,**{'in':1/24,'out':37/24},placeholder=False,padding=[]) for c in plan['clips']]
        manifest=dict(cut_decisions_sha256=inputs['cut_decisions_sha256'],cut_mode='source_decisions',
                      clips=clips,fps=24.0)
        source_edit.verify(json.loads(json.dumps(inputs)),manifest)
        for changed in (dict(clips=clips[::-1]),dict(fps=30),dict(fps=None),dict(fps=True),
                        dict(clips=[dict(clips[0],take='other'),clips[1]]),
                        dict(clips=[dict(clips[0],source_sha256='c'*64),clips[1]]),
                        dict(clips=[dict(clips[0],out=38/24),clips[1]]),
                        dict(clips=[dict(clips[0],out=1.5418),clips[1]])):
            with self.subTest(change=changed), self.assertRaises(ValueError):
                source_edit.verify(inputs,dict(manifest,**changed))

    def test_frame_alignment_uses_project_rate_and_rejects_invalid_times(self):
        clip=self.plan['clips'][0]
        for fps in (25,29.97,60):
            exact=source_edit.windows([dict(clip,out=37/fps)],fps)
            self.assertEqual(exact,source_edit.windows([dict(clip,out=37.0009/fps)],fps))
            for value in (37.0011/fps,True,None,'1',-1,float('nan'),float('inf')):
                with self.subTest(fps=fps,value=value),self.assertRaises(ValueError):
                    source_edit.windows([dict(clip,out=value)],fps)

    def _queue(self,db):
        p=db.execute('SELECT * FROM project').fetchone()
        job=dict(id='old',request_key='provisional:old',script_id='v',input_snapshot=self.store.timeline_snapshot(db))
        m=dict(self.fixtures.manifest,cut_mode='rough')
        m['clips']=[dict(self.fixtures.clip,**{'in':0,'out':5})]
        edit_review.queue(self.store,db,p,job,self.fixtures.preview,m)
        self.assertFalse(db.execute("SELECT 1 FROM events WHERE state='pending'").fetchone())
        self.store.event(db,'local_continuation',dict(action='assembly_preview'),'claimed',
                         scheduler.preview_key(self.store,db,p))
        self.assertFalse(edit_review.queue(self.store,db,p,dict(job,request_key='manual'),self.fixtures.preview,m))
        for _ in range(2):
            edit_review.queue(self.store,db,p,job,self.fixtures.preview,m)
        row,=db.execute("SELECT * FROM events WHERE state='pending'").fetchall()
        self.assertEqual(json.loads(row['payload'])['preview_asset_id'],'edit')
        return row['id']

    def test_only_one_local_review_and_no_paid_scope_or_render_loop(self):
        with self.store.connect(self.path,True) as db:
            key=self._queue(db)
            claimed=local_claim.claim(self.store,db,self.path,self.pid)
            self.assertEqual(claimed['event_id'],key)
            jid=claimed['job_id']
            db.execute("UPDATE jobs SET state='running' WHERE id=?",(jid,))
            self.store.event(db,'codex_launch',dict(job_id=jid,script_id='v',
                             run_id=run_control.run_id(db,'v')),'recorded','launch-'+jid)
        with self.assertRaises(PermissionError):
            scheduler.require_submission_scope(self.store,self.pid)
        with self.assertRaises(Conflict):
            self.store.start_job(self.pid,dict(kind='edit',request_key='extra'))
        self.store.review(self.pid,'s','剪辑','fail','4 秒切点丢了杯子落桌',version=6,script_id='v',job_id=jid)
        with self.store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM assets WHERE id='edit'").fetchone()[0],'candidate')
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind!='codex'").fetchone())
            job=db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
            scheduler.on_exit(self.store,db,self.path,job,'completed',dict(outcome='done',stage='剪辑'),
                              False,False,None,'')
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE state='pending'").fetchone())
        self.assertIn('第 1 段剪辑',self.store.progress(self.pid)['release_review']['failed'])

    def test_obsolete_cut_cannot_be_claimed(self):
        with self.store.connect(self.path,True) as db:
            key=self._queue(db)
            db.execute("UPDATE assets SET state='historical' WHERE id='edit'")
            self.assertIsNone(local_claim.claim(self.store,db,self.path,self.pid))
            self.assertEqual(db.execute("SELECT state FROM events WHERE id=?",(key,)).fetchone()[0],'superseded')

    def test_sampling_keeps_both_sides_including_short_shots(self):
        rows=edit_review.instants([dict(frame_count=n) for n in (24,2,18)],24)
        self.assertEqual([g[2:4] for g in rows],[[23,24],[25,26]])
        self.assertEqual(len(edit_review.instants([dict(frame_count=9)]*110,24)),8)
