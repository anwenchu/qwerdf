"""Real scheduling, evidence and stage handoffs on a local three-segment project."""
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from unittest.mock import patch

import test_parallel_context
from video_flow import parallel, result_evidence, run_control, task_context, worker, work_context
from video_flow.store import Conflict


class ParallelTests(unittest.TestCase):
    def setUp(self):
        t = self.t = test_parallel_context.ParallelContextTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.s, self.pid, self.path = t.store, t.pid, t.path
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'local_continuation',dict(project_id=t.pid,script_id='v1',
                        action='continue_ready',reason='仅继续未阻断段落',segment_ids=t.ids,
                        segment_versions={s:1 for s in t.ids}),'pending')

    def claim(self):
        claim = worker.claim_next_continuation(self.s,self.pid)
        if not claim:return
        with self.s.connect(self.path) as db:
            return dict(db.execute('SELECT * FROM jobs WHERE id=?',(claim['job_id'],)).fetchone())

    def start(self, job):
        self.s.begin_codex_launch(self.pid,job['id'],contract=dict(job_id=job['id'],script_id='v1',run_id='v1'))

    def finish(self, job):
        sid = job['segment_id']
        with self.s.connect(self.path,True) as db:
            event = self.s.event(db,'storyboard_write',dict(script_id='v1',segment_id=sid,
                        version=1,after_sha256='new-'+sid),'completed')
        result = dict(job_id=job['id'],script_id='v1',run_id='v1',outcome='done',stage='分镜',
                      segment_id=sid,segment_version=1,reason='已核对当前分镜',evidence_ids=[event])
        self.s.update_job(self.pid,job['id'],'completed',result=result,process_exit=0)
        self.assertEqual(self.s.event_by_id(self.pid,'result-'+job['id'])['state'],'done')

    def test_three_concurrent_claims_merge_once_in_any_exit_order(self):
        with ThreadPoolExecutor(6) as pool:
            jobs = list(filter(None,pool.map(lambda _:self.claim(), range(6))))
        self.assertCountEqual([j['segment_id'] for j in jobs],self.t.ids)
        for j in jobs:self.start(j)
        p = self.s.get(self.pid)
        self.assertCountEqual(p['parallel']['active'],self.t.ids)
        self.assertEqual(p['parallel']['waiting'],[])
        for j in jobs:
            task = task_context.prepare_task(self.s,p,j,self.t.root,self.t.root)
            self.assertIn('仅用 drafts/work-'+j['id'],task.prompt)
            self.assertIn('全片共享上下文',task.prompt)
            self.assertIn('低沉',task.prompt)
            self.assertIn('伞尖向下',task.prompt)
            self.assertIn('shared_context',work_context.read(self.s,self.pid,j['segment_id']))
        with self.s.connect(self.path) as db:
            for j in jobs:
                self.assertEqual(result_evidence.active_owner(db,p,j['id'],j['segment_id']),j['id'])
            with self.assertRaises(Conflict):
                result_evidence.active_owner(db,p,jobs[0]['id'],jobs[1]['segment_id'])
            with self.assertRaisesRegex(Conflict,'并行制作'):
                parallel.require_payment(db,self.path,p,self.t.a)
        for j in reversed(jobs):
            self.assertIsNone(self.claim())
            self.finish(j)
        merge = self.claim()
        self.assertIsNone(merge['segment_id'])
        event = self.s.event_by_id(self.pid,merge['request_key'][6:])
        self.assertEqual(json.loads(event['payload'])['action'],'parallel_merge')
        self.assertIn('boundary-review',task_context.prepare_task(self.s,self.s.get(self.pid),merge,
                                                                 self.t.root,self.t.root).prompt)
        self.assertIsNone(self.claim())

    def test_live_limit_changes_and_stale_version(self):
        self.s.set_segment_concurrency(self.pid,2,3)
        first,second = self.claim(),self.claim()
        self.start(first)
        self.start(second)
        self.assertIsNone(self.claim())
        self.s.set_segment_concurrency(self.pid,1,2)
        self.finish(first)
        self.assertIsNone(self.claim())
        self.assertEqual(self.s.progress(self.pid)['parallel']['waiting'],[self.t.c])
        self.s.set_segment_concurrency(self.pid,3,1)
        third = self.claim()
        self.assertEqual(third['segment_id'],self.t.c)
        with self.s.connect(self.path,True) as db:
            db.execute('UPDATE segments SET version=2 WHERE id=?',(self.t.c,))
        with self.assertRaises(Conflict):self.start(third)

    def test_receipt_cannot_claim_a_sibling(self):
        a,b = self.claim(),self.claim()
        self.start(a)
        self.start(b)
        with self.s.connect(self.path) as db:
            receipt = dict(job_id=a['id'],script_id='v1',run_id='v1',outcome='blocked',stage='分镜',
                           segment_id=b['segment_id'],segment_version=1,reason='受阻',evidence_ids=[])
            self.assertEqual(run_control.validate_result(self.s,db,a,receipt)['outcome'],'unknown')

    def test_delayed_child_does_not_block_peers_or_allow_early_merge(self):
        a = self.claim()
        with self.s.connect(self.path,True) as db:
            db.execute("""UPDATE events SET next_attempt=5000000000 WHERE state='pending'
                      AND json_extract(payload,'$.segment_id')=?""",(self.t.b,))
        c = self.claim()
        self.assertEqual(c['segment_id'],self.t.c)
        for j in (a,c):
            self.start(j)
            self.finish(j)
        self.assertIsNone(self.claim())

    def test_missing_reference_keeps_one_coordinator(self):
        (self.t.root/'assets/actor.png').write_bytes(b'changed')
        self.assertIsNone(self.claim()['segment_id'])
        self.assertIsNone(self.claim())
        self.assertEqual(self.s.get(self.pid)['parallel']['phase'],'preparing')

    def test_changed_common_files_stop_launch(self):
        a = self.claim()
        self.t.save('project',dict(self.t.config,style='阳光下'))
        with self.assertRaisesRegex(Conflict,'共享设定'):self.start(a)
        self.assertIsNone(self.claim())

    def test_serial_and_restricted_callbacks_do_not_fan_out(self):
        with self.s.connect(self.path,True) as db:
            db.execute("""UPDATE events SET payload=json_set(payload,'$.reuse_only',1)
                        WHERE kind='local_continuation'""")
        self.assertIsNone(self.claim()['segment_id'])
        self.assertIsNone(self.claim())

    def test_serial_limit_before_dispatch(self):
        self.s.set_segment_concurrency(self.pid,1)
        self.assertIsNone(self.claim()['segment_id'])
        self.assertIsNone(self.claim())

    def test_paused_segment_never_gets_a_lease(self):
        with self.s.connect(self.path,True) as db:db.execute('UPDATE segments SET paused=1 WHERE position=2')
        self.assertEqual([self.claim()['segment_id'] for _ in range(2)],[self.t.a,self.t.c])
        self.assertIsNone(self.claim())
        self.assertNotIn(self.t.b,self.s.get(self.pid)['parallel']['waiting'])

    def test_fill_three_slots_in_one_pass(self):
        def fake_start(store,pid,jid):
            self.start(dict(id=jid))
        with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}), patch.object(
                worker,'start_claimed',side_effect=fake_start) as launch:
            worker._start_group(self.s,self.pid,self.s.claim_rollback(self.pid))
            self.assertEqual(launch.call_count,3)
        self.assertCountEqual(self.s.progress(self.pid)['parallel']['active'],self.t.ids)

    def test_adopt_idempotently_and_bind_review_to_exact_material(self):
        before = self.s.get(self.pid)
        parallel.adopt(self.s,self.pid)
        parallel.adopt(self.s,self.pid)
        after = self.s.get(self.pid)
        for key in ('segments','scripts','shots','reviews','assets','jobs'):
            self.assertEqual(after[key],before[key])
        self.assertEqual(len(after['parallel']['edges']),2)
        with self.s.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='parallel_adopted'").fetchone()[0],1)
            with self.assertRaises(Conflict):
                parallel.require_payment(db,self.path,after,self.t.a)
        self.t.record(self.t.summary()['edges'][0])
        with self.s.connect(self.path) as db:
            parallel.require_payment(db,self.path,after,self.t.a)
        self.t.shots[0]['end_state']='另一只手'
        self.t.save('shots',dict(shots=self.t.shots))
        with self.s.connect(self.path) as db:
            with self.assertRaises(Conflict):
                parallel.require_payment(db,self.path,after,self.t.a)

    def test_migrate_after_exclusive_job_then_delegate_both_frames_before_old_video(self):
        from video_flow.av_media import digest
        t=self.t
        parallel.adopt(self.s,self.pid)
        plan = dict(handoffs=[{'from':'S1','to':'S2'}, {'from':'S2','to':'S3'}])
        t.save('workflow',dict(plan=plan))
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'production_plan',dict(script_id='v1',plan_sha256=digest(plan)),'completed')
            db.execute("UPDATE segments SET stage=CASE WHEN position=1 THEN '视频' ELSE '首帧' END")
            db.execute("""UPDATE events SET payload=? WHERE kind='local_continuation'""",
                       (json.dumps(dict(script_id='v1',project_id=self.pid,reason='仅继续未阻断段落',
                                 action='continue_ready',segment_ids=[t.a],segment_versions={t.a:1})),))
        merge = self.claim()
        self.assertTrue(merge['request_key'].startswith('local:merge-'))
        self.start(merge)
        first = t.record(t.summary()['edges'][0])
        last = t.record(t.summary()['edges'][1])
        result = dict(job_id=merge['id'],script_id='v1',run_id='v1',outcome='done',stage='分镜',
                      segment_id=None,segment_version=None,reason='衔接复审完成',
                      evidence_ids=[first['event_id'],last['event_id']])
        self.s.update_job(self.pid,merge['id'],'completed',result=result,process_exit=0)
        self.assertEqual(self.s.event_by_id(self.pid,'result-'+merge['id'])['state'],'done')
        frames = [self.claim(), self.claim()]
        self.assertEqual([j['segment_id'] for j in frames],[t.b,t.c])
        for j in frames:
            task = task_context.prepare_task(self.s,self.s.get(self.pid),j,t.root,t.root)
            self.assertIn('F_<引擎镜号>',task.prompt)
        self.assertIsNone(self.claim())

    def test_shared_metadata_first_and_no_blind_overwrite_on_neighbor_insert(self):
        from video_flow import storyboard_write
        import hashlib
        t = self.t
        file = t.root/'shots.json'
        file.write_text('{"shots":[]}')
        with self.s.connect(self.path,True) as db:
            db.execute('DELETE FROM shots')
        def save(sid, original, changes, key, **kwargs):
            return storyboard_write.apply(self.s,self.pid,sid,1,'v1',
                    hashlib.sha256(original.encode()).hexdigest(),changes,'实排两侧动作并核对顺序',key,
                    base_storyboard=original,**kwargs)
        metadata = dict(script_sha256=t.marker['sha256'],required_beats=t.marker['required_beats'])
        self.assertEqual(self.s.get(self.pid)['parallel']['phase'],'preparing')
        save(t.a,file.read_text(),{},'shared',metadata=metadata)
        jobs = [self.claim() for i in range(3)]
        for j in jobs:self.start(j)
        for sid,shot in zip(t.ids,t.shots):
            self.s.add_shots(self.pid,sid,dict(version=1,script_id='v1',shots=[
                            dict(position=1,engine_id=shot['id'],title='动作')]))
        original = file.read_text()
        def changes(index):
            s = dict(t.shots[index])
            return {s.pop('id'):s}
        save(t.b,original,changes(1),'b')
        with self.assertRaises(Conflict):
            save(t.a,original,changes(0),'a-stale')
        save(t.c,file.read_text(),changes(2),'c')
        save(t.a,file.read_text(),changes(0),'a')
        self.assertEqual(json.loads(file.read_text()),dict(metadata,shots=t.shots))
        with self.s.connect(self.path) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            for j in jobs:
                parallel.require_current(db,self.path,p,db.execute('SELECT * FROM jobs WHERE id=?',(j['id'],)).fetchone())

    def test_frame_merge_waits_for_observation_and_its_callback(self):
        from video_flow.local_claim import next_event
        t=self.t
        with self.s.connect(self.path,True) as db:
            merge = self.s.event(db,'local_continuation',dict(script_id='v1',action='parallel_merge',
                        segment_ids=[t.a,t.b],stage='首帧'),'pending')
            request = self.s.event(db,'visual_request',dict(request=dict(segment_id=t.b)),'running')
            self.assertIsNone(next_event(db))
            db.execute("UPDATE events SET state='completed' WHERE id=?",(request,))
            callback=self.s.event(db,'local_continuation',dict(script_id='v1',reason='首帧观察已完成',
                        segment_ids=[t.b]),'pending')
            self.assertEqual(next_event(db)['id'],callback)
            db.execute("UPDATE events SET state='claimed' WHERE id=?",(callback,))
            self.assertEqual(next_event(db)['id'],merge)

    def test_coordinator_receipts_validate_each_bound_advance_once(self):
        self.s.set_segment_concurrency(self.pid,1)
        job = self.claim()
        self.start(job)
        evidence = []
        with self.s.connect(self.path,True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            for sid in (self.t.a,self.t.b):
                segment = db.execute("SELECT * FROM segments WHERE id=?",(sid,)).fetchone()
                data = result_evidence.record_advance(self.s,db,p,segment,'首帧',job['id'],None,{})
                evidence.append(data['id'])
                db.execute("UPDATE segments SET version=2,stage='首帧' WHERE id=?",(sid,))
            receipt = dict(job_id=job['id'],script_id='v1',run_id='v1',stage='分镜',outcome='done',
                      segment_id=self.t.a,segment_version=2,reason='两段都已推进',evidence_ids=evidence)
            def check(expected):
                self.assertEqual(run_control.validate_result(self.s,db,job,receipt)['outcome'],expected)
            check('done')
            receipt.update(segment_id=None,segment_version=None)
            check('done')
            db.execute("UPDATE jobs SET segment_id=? WHERE id=?",(self.t.a,job['id']))
            check('unknown')
            db.execute("UPDATE jobs SET segment_id=null WHERE id=?",(job['id'],))
            db.execute("""UPDATE events SET payload=json_set(payload,'$.job_id','other') WHERE id=?""",(evidence[1],))
            check('unknown')
            db.execute("""UPDATE events SET payload=json_set(payload,'$.job_id',?) WHERE id=?""",(job['id'],evidence[1]))
            db.execute("UPDATE segments SET version=3 WHERE id=?",(self.t.b,))
            check('unknown')

    def test_merge_can_report_repaired_first_segment_and_both_edges(self):
        t = self.t
        parallel.adopt(self.s,self.pid)
        job = self.claim()
        self.start(job)
        cuts = [t.record(edge)['event_id'] for edge in t.summary()['edges']]
        with self.s.connect(self.path,True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            first=db.execute('SELECT * FROM segments WHERE id=?',(t.a,)).fetchone()
            advance=result_evidence.record_advance(self.s,db,p,first,'首帧',job['id'],None,{})
            db.execute("UPDATE segments SET stage='首帧',version=2 WHERE id=?",(t.a,))
            receipt=dict(job_id=job['id'],script_id='v1',run_id='v1',stage='分镜',outcome='done',
                         segment_id=t.a,segment_version=2,reason='两处接点核实，仅第一段需要重新推进',
                         evidence_ids=[advance['id'],*cuts])
            self.assertEqual(run_control.validate_result(self.s,db,job,receipt)['outcome'],'done')
            db.execute('UPDATE jobs SET segment_id=? WHERE id=?',(t.a,job['id']))
            self.assertEqual(run_control.validate_result(self.s,db,job,receipt)['outcome'],'unknown')
