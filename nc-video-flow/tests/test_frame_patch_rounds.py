"""Real SQLite and local attachment receipts, inert media, no provider or worker."""
import json
import os
import unittest
from unittest.mock import patch

import test_frame_patch_observation
from video_flow import art_plan, frame_patch, frame_patch_rounds, result_evidence, visual_attachments
from video_flow.store import Conflict


class PatchRounds(unittest.TestCase):
    def setUp(self):
        self.f=f=test_frame_patch_observation.PatchObservationTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.s,self.path,self.pid=f.store,f.path,f.pid
        with self.s.connect(self.path,True) as db:
            db.execute("""UPDATE events SET payload=json_set(payload,'$.reason','保留手腕位置并修正伞尖方向',
                '$.finding','握伞左右不符') WHERE id='patch-b'""")
        self.reject(1)

    def reject(self,n):
        f=self.f
        if n>1:
            with self.s.connect(self.path,True) as db:
                db.execute("UPDATE events SET state='claimed' WHERE kind='local_continuation' AND state='pending'")
            f.fixture.new=b'new image '+bytes([n])
            with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='0'):
                f.plan=art_plan.create(*f.fixture.args,'plan-'+str(n))['id']
                f.cid=f.fixture.load(f.plan,'load-'+str(n))['candidate_id']
            f.observer.reset_mock()
        oid,obs=f.observe_once()
        worker='j'+str(n)*32
        with self.s.connect(self.path,True) as db:
            current=frame_patch.active(db,'s')
            f.queue(db,'s',oid)
            key=current['id']+'-'+oid
            db.execute("UPDATE events SET state='claimed' WHERE id=?",(key,))
            db.execute("""INSERT INTO jobs(id,kind,state,request_key,script_id,created,updated)
                VALUES(?,'codex','running',?,'v','t','t')""",(worker,'local:'+key))
            self.s.event(db,'codex_launch',dict(job_id=worker,script_id='v',run_id='v',
                evidence_start=result_evidence.baseline(db)),'recorded','launch-'+worker)
            obs['checks']=[dict(name='shot_match',status='issue',critical=True,evidence='伞柄在左手')]
            db.execute("UPDATE events SET payload=? WHERE id=?",(json.dumps(obs),oid))
        manifest=[dict(sha256=obs['sha256'],observation_id=oid,asset_id=None),
                  dict(sha256=current['image_sha256'],frame_patch_id=current['id'])]
        if current.get('feedback'):
            manifest.append(dict(sha256=current['feedback'][-1]['sha256'],frame_patch_id=current['id']))
        for suffix,record in [('spec',dict(visual_attachment_manifest=manifest)),
                              ('attachments',dict(manifest_sha256=visual_attachments.manifest_digest(manifest)))]:
            (self.path/'drafts'/f'codex-{worker}.{suffix}.json').write_text(json.dumps(dict(record,job_id=worker)))
        rid=self.s.review(self.pid,'s','首帧',version=3,script_id='v',job_id=worker,shot_id='hB',require_engine=True,
            visual_job_id=worker,visual_observation_id=oid,verdict='fail',evidence='本轮伞柄仍在左手，前镜是右手，请修正握伞位置',
            visual_resolutions=[dict(check='shot_match',status='pending',observation_id=oid,
                                   evidence='右手空着，前镜右手握伞，方向不连续')])
        self.result=dict(job_id=worker,script_id='v',run_id='v',segment_id='s',segment_version=3,
                         stage='首帧',outcome='blocked',reason='附图复审不通过',evidence_ids=[rid])
        self.candidate=self.path/obs['image_path']

    def finish(self, **change):
        self.s.update_job(self.pid,self.result['job_id'],'completed',process_exit=0,result=dict(self.result,**change))

    def assert_stopped(self):
        self.assertEqual([p['segment_ids'] for p in self.f.pending()],[['normal']])
        with self.s.connect(self.path) as db:
            self.assertIsNone(frame_patch.active(db,'s'))
            with self.assertRaises(Conflict):frame_patch.require_clear(db,'s')

    def test_three_total_replayed_callback_no_fourth_or_retake(self):
        for n in (1,2,3):
            if n>1:self.reject(n)
            self.finish()
            self.finish()
            with self.s.connect(self.path) as db:
                new=frame_patch.active(db,'s')
                if n<3:
                    self.assertIsNotNone(new,db.execute("SELECT issue FROM segments WHERE id='s'").fetchone()[0])
                    self.assertEqual(new['round'],n+1)
                    self.assertEqual(len(new['feedback']),n)
                    self.assertEqual(new['feedback'][-1]['review_id'],self.result['evidence_ids'][0])
                    self.assertEqual(len(self.f.pending()),1)
                    with self.assertRaises(Conflict):frame_patch.require_feedback_resolved(new,[])
                    frame_patch.require_feedback_resolved(new,[dict(x,status='resolved') for item in new['feedback']
                                                               for x in item['resolutions']])
                else:
                    self.assertIsNone(new)
                    self.assertIn('3/3',db.execute("SELECT issue FROM segments WHERE id='s'").fetchone()[0])
                    self.assertEqual([r[0] for r in db.execute("SELECT state FROM events WHERE kind='frame_patch' ORDER BY rowid")],
                                     ['iterated','iterated','failed'])
                    self.assert_stopped()
                    self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='coordination_required'").fetchone()[0],1)
                with self.assertRaises(Conflict):frame_patch.require_clear(db,'s')
                self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE kind IN ('video','video_retake')").fetchone()[0],1)
                self.assertEqual(json.loads(self.f.fixture.library.read_text())['items'][1]['selected'],'old')

    def test_explicit_migration_counts_existing_failure_once(self):
        with patch.object(frame_patch,'MAX_ROUNDS',1):
            self.finish()
        with self.s.connect(self.path,True) as db:
            args=(self.s,db,self.path,db.execute('SELECT * FROM project').fetchone(),'patch-b',self.result['job_id'])
            self.assertEqual(frame_patch_rounds.advance(*args,recover=True)['round'],2)
            with self.assertRaises(Conflict):frame_patch_rounds.advance(*args,recover=True)
            self.assertEqual(db.execute("SELECT state FROM events WHERE kind='coordination_required'").fetchone()[0],'superseded')

    def test_changed_image_no_retry(self):
        self.candidate.write_bytes(b'other bytes')
        self.finish()
        self.assert_stopped()

    def test_wrong_review_no_retry(self):
        self.finish(evidence_ids=['different'])
        self.assert_stopped()

    def test_tool_failure_no_retry(self):
        self.finish(outcome='failed')
        self.assert_stopped()

    def test_selected_image_no_retry(self):
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'art_frame_select',dict(frame_patch_id='patch-b'),'completed')
        self.finish()
        self.assert_stopped()
