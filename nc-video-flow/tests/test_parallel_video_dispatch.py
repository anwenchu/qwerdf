"""Offline remote-overlap checks. The only provider is a local receipt stub."""
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from video_flow import video_dispatch as dispatch
from video_flow.store import Store, VideoSettingsPending


class ParallelVideoDispatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.pid = self.store.create('镜头并发', 50, '9:16', 0)['id']
        self.path = self.store.path_for(self.pid)
        self.engine = self.path/'production'
        self.engine.mkdir()
        # Keep two independent shots in one segment as well as other segments.
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET state='制作中',script_id='v'")
            for i in range(1,5):
                db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,version)
                    VALUES(?,?,?,?,?,'视频','待检查','v',3)""",
                    ('s'+str(i),i,'段'+str(i),0 if i==1 else i*10,(i+1)*10))
            for i, name in enumerate('ABCDE'):
                sid = 's'+str(max(1,i))
                db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,?,?,?,?)",
                           ('h'+name,sid,i+1,name,name))
                db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                    request_key,created,updated) VALUES(?,?,?,'video','queued','v',3,?,'now','now')""",
                           (name,sid,'h'+name,'take-'+name))
        env = patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'})
        env.start()
        self.addCleanup(env.stop)

    def plan(self, *edges):
        plan = dict(handoffs=[{'from':a,'to':b,'type':'location_change','action_props':'接动作，递出雨伞'}
                              for a,b in edges])
        (self.engine/'workflow.json').write_text(json.dumps({'plan':plan}))

    def enqueue(self, names):
        for name in names:
            dispatch.enqueue(self.store,self.pid,name)

    def submit(self, store, pid, name):
        # Exercise the real transaction and receipt. The remote take then
        # stays active until a separate completion, just as in executor.poll.
        store.begin_video_submission(pid,name,require_storyboard=False)
        store.video_receipt(pid,name,'submitted','take-'+name,'remote-'+name)

    def statuses(self):
        with self.store.connect(self.path) as db:
            return dict(db.execute('SELECT id,state FROM jobs'))

    def test_three_overlapping_takes_and_live_limit(self):
        self.enqueue('ABCDE')
        sent = {key:threading.Event() for key in 'ABCDE'}
        finish = dispatch.finish
        def record_receipt(store, pid, event_id, name):
            finish(store,pid,event_id,name)
            sent[name].set()
        stop = threading.Event()
        with patch('video_flow.compatibility.status',return_value={'compatible':True}), \
             patch.object(dispatch,'finish',side_effect=record_receipt), \
             patch('video_flow.executor.submit',side_effect=self.submit) as send:
            monitor = threading.Thread(target=dispatch.monitor,args=(self.store,stop,.015))
            monitor.start()
            try:
                self.assertTrue(sent['C'].wait(3))
                self.assertFalse(sent['D'].wait(.15))
                self.assertEqual(self.statuses(),dict(A='submitted',B='submitted',C='submitted',D='queued',E='queued'))
                self.store.set_segment_concurrency(self.pid,1)
                self.store.update_job(self.pid,'A','completed')
                self.store.update_job(self.pid,'B','completed')
                self.assertFalse(sent['D'].wait(.15))
                self.store.set_segment_concurrency(self.pid,2)
                self.assertTrue(sent['D'].wait(3))
                self.assertFalse(sent['E'].wait(.15))
                self.store.update_job(self.pid,'C','completed')
                self.assertTrue(sent['E'].wait(3))
                self.assertEqual(self.statuses(),dict(A='completed',B='completed',C='completed',D='submitted',E='submitted'))
            finally:
                stop.set()
                monitor.join(3)
            self.assertEqual([call.args[2] for call in send.call_args_list],list('ABCDE'))

    def test_claim_race_rechecks_limit_and_defers_without_sending(self):
        self.enqueue('AB')
        self.submit(self.store,self.pid,'A')
        work = dispatch.claim(self.store,self.pid)
        self.assertEqual(work['job_id'],'B')
        self.store.set_segment_concurrency(self.pid,1)
        with self.assertRaises(VideoSettingsPending):
            self.store.begin_video_submission(self.pid,'B',require_storyboard=False)
        with patch('video_flow.executor.submit',side_effect=self.submit):
            dispatch._run(self.store,self.pid,work)
        self.assertEqual(self.statuses()['B'],'queued')
        self.assertEqual(self.store.event_by_id(self.pid,work['event_id'])['state'],'pending')
        self.assertIsNone(dispatch.claim(self.store,self.pid))
        self.store.set_segment_concurrency(self.pid,2)
        self.assertEqual(dispatch.claim(self.store,self.pid),work)

    def test_skips_waiting_successor_and_runs_independent_later_shot(self):
        self.plan(('A','B'),('B','C'))
        self.enqueue('BCAD')
        with patch('video_flow.executor.submit',side_effect=self.submit) as send:
            for name in 'AD':
                item = dispatch.claim(self.store,self.pid)
                self.assertEqual(item['job_id'],name)
                self.assertIsNone(dispatch.claim(self.store,self.pid))  # single local writer
                dispatch._run(self.store,self.pid,item)
            self.assertIsNone(dispatch.claim(self.store,self.pid))
            self.assertEqual(self.statuses()['B'],'queued')
            self.assertEqual(self.statuses()['C'],'queued')
            self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))
            # Even if the provider exits, no usable receipt/image means the
            # successor must go to repair. It cannot inherit A's authorization.
            self.store.update_job(self.pid,'A','completed')
            item = dispatch.claim(self.store,self.pid)
            self.assertEqual(item['job_id'],'B')
            dispatch._run(self.store,self.pid,item)
            self.assertEqual(self.store.event_by_id(self.pid,item['event_id'])['state'],'failed')
            self.assertEqual(self.store.event_by_id(self.pid,'video-dispatch-repair-B')['state'],'pending')
            self.assertEqual([call.args[2] for call in send.call_args_list],['A','D'])
            self.assertEqual(self.statuses()['B'],'queued')

    def test_broken_chain_does_not_starve_independent_shot_or_wait_forever(self):
        self.plan(('B','A'),('A','B'))
        self.enqueue('ABC')
        with patch('video_flow.executor.submit',side_effect=self.submit) as send:
            first = dispatch.claim(self.store,self.pid)
            self.assertEqual(first['job_id'],'C')
            dispatch._run(self.store,self.pid,first)
            for expected in 'AB':
                item = dispatch.claim(self.store,self.pid)
                self.assertEqual(item['job_id'],expected)
                dispatch._run(self.store,self.pid,item)
                self.assertEqual(self.store.event_by_id(self.pid,item['event_id'])['state'],'failed')
            self.assertEqual(send.call_count,1)
        self.assertIsNone(dispatch.claim(self.store,self.pid))

    def test_conservative_slots_include_retake_and_unknown_without_replaying(self):
        self.enqueue('ABCDE')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET state='unknown' WHERE id='A'")
            db.execute("UPDATE jobs SET kind='video_retake',state='running' WHERE id='B'")
            db.execute("UPDATE jobs SET state='submitting' WHERE id='C'")
            db.execute("UPDATE events SET state='unknown' WHERE id='video-dispatch-A'")
        self.assertIsNone(dispatch.claim(self.store,self.pid))
        self.assertEqual(dispatch.enqueue(self.store,self.pid,'A')['state'],'unknown')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET state='completed' WHERE id='B'")
        self.assertEqual(dispatch.claim(self.store,self.pid)['job_id'],'D')
        self.assertEqual(self.statuses()['A'],'unknown')
