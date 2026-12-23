"""Queue handoffs across an action cut. Inert local fixtures, no provider or worker."""
import json
import unittest
from unittest.mock import patch

import test_action_match
from video_flow import scheduler


class ActionScheduleTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_action_match.ActionMatchTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.store, self.path = case.store, case.path

    def pending(self, db):
        return [json.loads(e[0]) for e in db.execute(
            "SELECT payload FROM events WHERE kind='local_continuation' AND state='pending' ORDER BY rowid")]

    def test_only_followers_wait_and_same_segment_can_still_have_independent_work(self):
        with self.store.connect(self.path, True) as db:
            self.assertEqual(scheduler.ready_segments(self.store, db), ['a', 'c'])
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,created,updated)
                       VALUES('prior','a','ha','video','submitted','v',3,'now','now')""")
            self.assertEqual(scheduler.ready_segments(self.store, db), ['c'])
            project = db.execute('SELECT * FROM project').fetchone()
            decision = dict(outcome='waiting_provider', segment_id='a', evidence_ids=['prior'])
            scheduler._queue_ready(self.store, db, project, {'id': self.case.worker}, decision, {})
            self.assertEqual([p['segment_ids'] for p in self.pending(db)], [['c']])
            db.execute("UPDATE shots SET segment_id='b',position=2 WHERE id='hc'")
            self.assertEqual(scheduler.ready_segments(self.store, db), ['b'])
            db.execute("UPDATE jobs SET state='failed' WHERE id='prior'")
            db.execute("UPDATE shots SET segment_id='c',position=1 WHERE id='hc'")
            # Terminal failures still need diagnosis, not another wait for a callback.
            self.assertEqual(scheduler.ready_segments(self.store, db), ['b', 'c'])

    def test_returned_take_wakes_follower_once_even_after_stage_advance(self):
        self.case.register_take()
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE segments SET stage='剪辑',version=4 WHERE id='a'")
            db.execute("UPDATE assets SET effective_version=4 WHERE id='asset-a'")
            self.store.event(db, 'local_continuation', dict(script_id='v', action='continue_ready',
                             segment_ids=['c'], segment_versions={'c':3}), 'pending')
            self.store.event(db, 'video_result', dict(job_id='prior', result='completed',
                             segment_id='a', version=3, script_id='v'), 'claimed', 'callback')
            job = dict(id=self.case.worker, request_key='local:callback', script_id='v')
            for _ in range(2):
                scheduler.on_exit(self.store, db, self.path, job, 'completed',
                                  dict(outcome='done', stage='视频'), None, False, None, '')
            events = self.pending(db)
            self.assertEqual([p['segment_ids'] for p in events], [['c'], ['b']])
            self.assertEqual(events[1]['segment_versions'], {'b': 3})
            self.assertEqual(events[1]['action'], 'continue_ready')
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE shot_id='hb'").fetchone())

    def test_existing_preview_does_not_start_a_worker_just_to_wait(self):
        with self.store.connect(self.path, True) as db, \
                patch.object(self.store, 'needs_waiting_video_preview', return_value=False):
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,created,updated)
                       VALUES('prior','a','ha','video','submitted','v',3,'now','now')""")
            db.execute("UPDATE segments SET stage='完成' WHERE id='c'")
            project = db.execute('SELECT * FROM project').fetchone()
            job = dict(id=self.case.worker, script_id='v')
            scheduler._general(self.store, db, job, project, self.path, {}, 'completed', None, '')
            self.assertFalse(self.pending(db))
            db.execute("UPDATE segments SET stage='视频' WHERE id='c'")
            scheduler._general(self.store, db, job, project, self.path, {}, 'completed', None, '')
            self.assertEqual([p['segment_ids'] for p in self.pending(db)], [['c']])

    def test_claim_rechecks_the_source_and_does_not_reactivate_a_stale_follower(self):
        self.case.register_take()
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET state='completed' WHERE kind='codex'")
            project = db.execute('SELECT * FROM project').fetchone()
            self.assertTrue(scheduler._queue_ready(self.store, db, project, {'id': self.case.worker},
                            {'outcome':'done'}, {}, after_video='prior'))
            db.execute("UPDATE segments SET version=4 WHERE id='a'")
            self.assertNotIn('b', scheduler.ready_segments(self.store, db))
        self.assertIsNone(self.store.claim_rollback(self.case.pid))
        with self.store.connect(self.path) as db:
            self.assertFalse(self.pending(db))

    def test_missing_or_inconsistent_plan_does_not_create_a_circular_wait(self):
        self.case.edges[0]['from'] = 'C'
        self.case.save('workflow', plan=dict(handoffs=self.case.edges))
        with self.store.connect(self.path) as db:
            self.assertEqual(scheduler.ready_segments(self.store, db), ['a', 'b', 'c'])
            (self.case.root/'workflow.json').write_text('malformed')
            self.assertEqual(scheduler.ready_segments(self.store, db), ['a', 'b', 'c'])
