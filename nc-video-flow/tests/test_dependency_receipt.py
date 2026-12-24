"""Waiting for an unmade action source must leave the receiver open and preserve independent work."""
import json
import unittest

import test_action_match
from video_flow import codex_runtime, run_control, single_run


class DependencyReceiptTests(unittest.TestCase):
    def setUp(self):
        case = self.case = test_action_match.ActionMatchTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.store, self.path = case.store, case.path
        self.contract = dict(job_id=case.worker, run_id='v', script_id='v')
        self.receipt = dict(self.contract, outcome='waiting_dependency', stage='视频',
                            segment_id='b', segment_version=3, evidence_ids=['hb'], reason='等 A 剪出点前的三帧')
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'codex_launch', self.contract, 'recorded', 'launch-'+case.worker)

    def validate(self, **changes):
        with self.store.connect(self.path) as db:
            worker = db.execute('SELECT * FROM jobs WHERE id=?',(self.case.worker,)).fetchone()
            return run_control.validate_result(self.store, db, worker, dict(self.receipt, **changes))

    def test_schema_and_instructions(self):
        schema = json.loads(codex_runtime.SCHEMA.read_text())
        self.assertIn('waiting_dependency', schema['properties']['outcome']['enum'])
        self.assertTrue(codex_runtime.valid_result(self.receipt))
        for fields in (dict(segment_id=None,segment_version=None), dict(stage='首帧'),
                       dict(evidence_ids=[]), dict(evidence_ids=['hb','hb'])):
            self.assertFalse(codex_runtime.valid_result(dict(self.receipt, **fields)))
            self.assertEqual(self.validate(**fields)['outcome'], 'unknown')
        project = self.store.get(self.case.pid)
        text = codex_runtime.result_prompt(self.contract, self.path, None, project)
        self.assertIn('waiting_dependency', text)
        self.assertIn('后镜看板 shot_id', text)
        self.assertNotIn('waiting_dependency', codex_runtime.result_prompt(
            self.contract, self.path, {'limit':1}, project))

    def test_confirmed_wait_schedules_other_segments_without_blocking(self):
        self.assertEqual(self.validate(), self.receipt)
        self.store.update_job(self.case.pid, self.case.worker, 'completed', result=self.receipt, process_exit=0)
        with self.store.connect(self.path) as db:
            state = db.execute("SELECT state FROM events WHERE kind='codex_result'").fetchone()[0]
            self.assertEqual(state, 'waiting_dependency')
            self.assertNotEqual(db.execute("SELECT status FROM segments WHERE id='b'").fetchone()[0], 'blocked')
            targets = [json.loads(row[0])['segment_ids'] for row in db.execute(
                "SELECT payload FROM events WHERE kind='local_continuation' AND state='pending'")]
            self.assertEqual(targets, [['a','c']])
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')").fetchone())

    def test_explicit_block_is_never_interpreted_as_waiting(self):
        self.assertEqual(self.validate(outcome='blocked', evidence_ids=[])['outcome'], 'blocked')
        self.assertEqual(self.validate(reason='只记录事实，不靠理由文字推断')['outcome'], 'waiting_dependency')

    def test_cannot_substitute_source_engine_or_sibling_ids(self):
        for ids in (['ha'], ['B'], ['hc'], ['hb','hc'], ['unknown']):
            self.assertEqual(self.validate(evidence_ids=ids)['outcome'], 'unknown')
        self.assertEqual(self.validate(segment_id='c')['outcome'], 'unknown')
        self.assertEqual(self.validate(segment_version=2)['outcome'], 'superseded')
        self.assertEqual(self.validate(segment_version=4)['outcome'], 'unknown')
        self.case.save('workflow', plan=dict(handoffs=[]))
        self.assertEqual(self.validate()['outcome'], 'unknown')

    def test_cannot_skip_an_independent_shot_in_the_same_segment(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE shots SET segment_id='b', position=2 WHERE id='hc'")
        self.assertEqual(self.validate()['outcome'], 'unknown')
        self.case.save('workflow', plan=dict(handoffs=[self.case.edges[0],
            {'from':'B','to':'C','type':'continuous','action_props':'接动作，继续压门把'}]))
        self.assertEqual(self.validate(evidence_ids=['hb','hc'])['outcome'], 'waiting_dependency')

    def test_provider_wait_requires_its_own_receipt(self):
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,created,updated)
                       VALUES('prior','a','ha','video','submitted','v',3,'now','now')""")
        self.assertEqual(self.validate()['outcome'], 'unknown')
        result = self.validate(outcome='waiting_provider', segment_id='a', evidence_ids=['prior'])
        self.assertEqual(result['outcome'], 'waiting_provider')
        for state in ('unknown','failed','completed'):
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE jobs SET state=? WHERE id='prior'",(state,))
            self.assertEqual(self.validate()['outcome'], 'unknown')

    def test_no_wait_for_restricted_or_inactive_segments(self):
        for flags in ("status='blocked'", "paused=1", "stage='首帧'"):
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE segments SET status='pending',paused=0,stage='视频' WHERE id='b'")
                db.execute("UPDATE segments SET "+flags+" WHERE id='b'")
            self.assertEqual(self.validate()['outcome'], 'unknown')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='视频' WHERE id='b'")
            self.store.event(db,'single_run_policy',dict(run_id='v', limit='1', max_submissions=1),
                             'recorded', single_run.POLICY)
        self.assertEqual(self.validate()['outcome'], 'unknown')

    def test_pending_review_cannot_hide_an_independent_shot(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE shots SET segment_id='b', position=2 WHERE id='hc'")
            self.store.event(db, 'visual_request', dict(request=dict(segment_id='b', version=3)), 'running')
        self.assertEqual(self.validate()['outcome'], 'unknown')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='visual_request'")
            self.store.event(db, 'video_result', dict(segment_id='b', version=3, job_id='prior'), 'pending')
        self.assertEqual(self.validate()['outcome'], 'unknown')

    def test_restricted_callbacks_and_segment_workers_cannot_claim_video_wait(self):
        for index, origin in enumerate((dict(action='continue_ready',segment_ids=['a']),
                                        dict(action='continue_ready',segment_ids=['b'],segment_versions={'b':2}),
                                        dict(action='parallel_merge'),dict(action='review_download'),
                                        dict(reuse_only=True),dict(review_stop=True))):
            with self.store.connect(self.path,True) as db:
                eid = self.store.event(db,'local_continuation',origin,'claimed')
                db.execute("UPDATE jobs SET request_key=? WHERE id=?",('local:'+eid,self.case.worker))
            self.assertEqual(self.validate()['outcome'], 'unknown', index)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET segment_id='b',request_key='local:parallel-job' WHERE id=?",
                       (self.case.worker,))
        self.assertEqual(self.validate()['outcome'], 'unknown')
