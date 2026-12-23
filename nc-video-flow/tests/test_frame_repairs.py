"""Only work on the rejected shot can supersede its on-screen warning."""
import os
import unittest
from unittest.mock import patch

import test_board_read


class FrameRepairTests(unittest.TestCase):
    def setUp(self):
        fixture = test_board_read.BoardReadTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.store, self.pid = fixture.store, fixture.pid
        self.scope = dict(segment_id=fixture.seg, shot_id=fixture.shot, script_id=fixture.script, version=2)
        with self.store.connect(fixture.path, True) as db:
            db.execute("UPDATE segments SET stage='首帧',status='blocked',issue='白板过低',version=2")
            db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                          VALUES('first',?,?,'首帧','fail','白板过低',?,2,'2026-01-01T00:00:00+00:00')""",
                       (fixture.seg,fixture.shot,fixture.script))

    def job(self, kind, *, key=None, version=2, shot=True):
        with self.store.connect(self.f.path, True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,segment_id,shot_id,segment_version,created,updated,request_key)
                       VALUES(?,?,'running',?,?,?,?,datetime('now'),datetime('now'),?)""",
                       (kind,kind,self.f.script, None if kind=='codex' else self.f.seg,
                        self.f.shot if shot else None,version,key))

    def event(self, kind, body, state='completed'):
        with self.store.connect(self.f.path, True) as db:
            return self.store.event(db, kind, body, state)

    def shows(self, expected=None):
        info = self.store.progress(self.pid)
        detail = self.store.get(self.pid, include_progress=True)
        self.assertEqual(info['revision'], detail['progress']['revision'])
        for row in (info['segments'][0], detail['segments'][0]):
            self.assertEqual(row.get('repair_status'), expected)
            self.assertEqual(row.get('repair_shot_id'), self.f.shot if expected else None)
            self.assertEqual(row['status'], 'blocked')
        self.assertEqual(detail['reviews'][0]['verdict'], 'fail')
        self.assertEqual(detail['segments'][0]['issue'], '白板过低')

    def test_repair_then_new_observation_then_review(self):
        self.shows()
        self.job('art')
        self.shows('阻断问题修复中')
        self.event('art_import', {'request':self.scope})
        request = self.event('visual_request', {'request':self.scope}, 'running')
        self.shows('新候选图复审中')
        with self.store.connect(self.f.path, True) as db:
            db.execute("UPDATE jobs SET state='completed'")
            db.execute("UPDATE events SET state='completed' WHERE id=?", (request,))
        obs = self.event('visual_observation', self.scope)
        link = self.event('local_continuation', dict(observation_ids=[obs]), 'pending')
        self.shows()
        with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1'):
            self.shows('等待新图复审')
        with self.store.connect(self.f.path, True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE id=?", (link,))
        self.shows()
        self.job('codex', key='local:'+link, shot=False)
        self.shows('新候选图复审中')
        with self.store.connect(self.f.path, True) as db:
            db.execute("UPDATE jobs SET state='completed'")
        self.shows()

    def test_stale_or_unrelated_work_never_masks_a_block(self):
        self.job('art', version=1)
        self.job('codex', key='local:unrelated', shot=False)
        self.event('visual_request', dict(request=dict(self.scope,shot_id='other')), 'running')
        self.event('visual_request', dict(request=dict(self.scope,script_id='other')), 'running')
        self.shows()
        self.job('review', shot=False)
        self.shows('正在复审')
        self.event('visual_request', dict(request=self.scope), 'unknown')
        self.shows()

    def test_pauses_take_priority_over_repair(self):
        self.job('art')
        with self.store.connect(self.f.path, True) as db:
            db.execute('UPDATE segments SET paused=1')
        self.shows()
        with self.store.connect(self.f.path, True) as db:
            db.execute('UPDATE segments SET paused=0')
            db.execute('UPDATE project SET paused=1')
        self.shows()
