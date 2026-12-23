"""Offline visual-queue regression tests. Never launch Codex or an observer."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from video_flow.store import Store


class VisualQueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        project = self.store.create('观察队列', 10, '9:16', 0)
        self.pid = project['id']
        self.path = Path(project['path'])
        self.script = self.store.save_draft(self.pid, '他放下信。')
        self.store.confirm_script(self.pid, self.script, 'confirm')
        self.seg = self.store.add_segment(self.pid, dict(position=1, title='放信', start=0, end=10))
        self.shots = [self.store.add_shot(self.pid, self.seg, dict(position=i, title='镜', engine_id=f'S{i:03}'))
                      for i in (1,2,3)]
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE segments SET stage='首帧',version=2")
        self.root = self.path/'production'
        self.root.mkdir()
        for name in ('shots.json','assets.json','project.json','script.md'):
            (self.root/name).write_text('{}')

    def record(self, shot, name, refs=0, reference=False):
        image = self.root/(name+'.png')
        image.write_bytes(name.encode())
        digest = hashlib.sha256(b'{}').hexdigest()
        data = dict(script_id=self.script, version=2, segment_id=self.seg, shot_id=self.shots[shot],
                    image_path='production/'+image.name, sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
                    project_sha256=digest, board_sha256=digest, library_sha256=digest, result='observation_only',
                    candidate=dict(engine_asset_id='F'+str(shot), candidate_id=name, plan_id='p'+name))
        if reference:
            data.update(scope='reference', segment_id=None, version=0, shot_id='reference:C001', script_sha256=digest)
            data['candidate']['engine_asset_id']='C001'
        data['references']=[dict(image_path=data['image_path'],sha256=data['sha256']) for _ in range(refs)]
        return data

    def put(self, db, key, data, kind='visual_observation', state='completed'):
        self.store.event(db, kind, data, state, key)

    def queue(self, db, ids, key='ready', reference=False):
        self.put(db,key,dict(project_id=self.pid,script_id=self.script,segment_ids=[] if reference else [self.seg],
                 reason='参考图观察已完成' if reference else '首帧观察已完成',observation_ids=ids),
                 'local_continuation','pending')

    def failure(self, db, info, key='fail'):
        request={k:info[k] for k in ('script_id','segment_id','shot_id','version','candidate','scope') if k in info}
        self.put(db, key, dict(request=request,input=info), 'visual_request','failed')
        self.put(db, 'retry-'+key, dict(project_id=self.pid,script_id=self.script,segment_ids=[self.seg],
                 reason='图片观察失败',failed_visual_request_id=key), 'local_continuation','pending')

    def bind(self, db, record):
        self.put(db,'bind-'+record['candidate']['candidate_id'],dict(segment_id=self.seg,script_id=self.script,
            version=2,shot_id=record['shot_id'],asset_sha256=record['sha256'],asset_path=record['image_path'],
            **record['candidate']), 'art_bind')

    def payload(self, key):
        return json.loads(self.store.event_by_id(self.pid,key)['payload'])

    def test_recovery_attaches_current_frame_but_cannot_submit_or_self_approve(self):
        from video_flow import scheduler, task_context
        data=self.record(1,'current')
        data.pop('candidate')
        data.update(asset_id='bound-image',engine_shot='S002')
        with self.store.connect(self.path,True) as db:
            self.put(db,'observed',data)
            self.put(db,'recovery',dict(project_id=self.pid, script_id=self.script,
                     segment_ids=[self.seg], reason='首帧观察已完成', reuse_only=True,
                     observation_ids=['observed']), 'local_continuation', 'pending')
        claim=self.store.claim_rollback(self.pid)
        project=self.store.get(self.pid)
        job=next(row for row in project['jobs'] if row['id']==claim['job_id'])
        with self.assertRaisesRegex(PermissionError,'原图复审'):
            scheduler.require_submission_scope(self.store,self.pid)
        task=task_context.prepare_task(self.store,project,job,self.root,self.root)
        self.addCleanup(task.cleanup)
        self.assertTrue(task.requires_review_images)
        self.assertEqual([x['asset_id'] for x in task.manifest],['bound-image'])
        self.assertIn('S002',task.prompt)
        self.assertIn('--visual-resolutions',task.prompt)
        self.assertIn('--visual-job '+job['id'],task.prompt)
        self.assertNotIn('art-import',task.prompt)
        self.assertFalse(self.store.get(self.pid)['reviews'])
        self.store.update_job(self.pid,job['id'],'completed')
        scheduler.require_submission_scope(self.store,self.pid)

    def test_current_bound_review_preempts_and_retires_obsolete_diagnostics(self):
        second=self.record(1,'second',3)
        old=self.record(2,'old-third',4)
        third=self.record(2,'third',4)
        with self.store.connect(self.path,True) as db:
            self.failure(db,second,'candidate-failed')
            self.failure(db,old,'discarded')
            self.put(db,'historical',old)
            self.bind(db,second)
            self.bind(db,third)
            for record in (second,third):
                record.pop('candidate')
            self.put(db,'bound-second',second)
            self.put(db,'bound-third',third)
            self.queue(db,['historical','bound-second','bound-third'])
        self.assertEqual(self.store.next_local_event_id(self.pid),'ready')
        first=self.store.claim_rollback(self.pid)
        self.assertEqual(first['event_id'],'ready')
        self.assertEqual(self.payload('ready')['observation_ids'],['bound-second'])
        for name in ('candidate-failed','discarded'):
            self.assertEqual(self.store.event_by_id(self.pid,'retry-'+name)['state'],'superseded')
            self.assertEqual(self.store.event_by_id(self.pid,name)['state'],'failed')
        self.assertEqual(self.store.event_by_id(self.pid,'historical')['state'],'completed')
        self.store.update_job(self.pid, first['job_id'],'completed')
        following=self.store.claim_rollback(self.pid)
        self.assertEqual(self.payload(following['event_id'])['observation_ids'],['bound-third'])
        self.assertFalse(self.store.events(self.pid,'coordination_required'))
        self.assertFalse(self.store.get(self.pid)['reviews'])

    def test_unbound_newer_candidate_and_actionable_failure_remain(self):
        old=self.record(0,'bound')
        newer=self.record(0,'alternative')
        failed=self.record(2,'needs-diagnosis')
        with self.store.connect(self.path,True) as db:
            self.bind(db,old)
            self.failure(db,failed)
            self.put(db,'alternative',newer)
            self.queue(db,['alternative'])
        active=self.store.claim_rollback(self.pid)
        self.assertEqual(active['event_id'],'ready')
        self.store.update_job(self.pid,active['job_id'],'completed')
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],'retry-fail')

    def test_changed_bytes_do_not_consume_attachment_budget_or_pass_review(self):
        changed=self.record(0,'stale',7)
        live=self.record(1,'live',4)
        with self.store.connect(self.path,True) as db:
            self.put(db,'invalidated',changed)
            self.put(db,'live',live)
            self.queue(db,['invalidated','live'])
        (self.path/changed['image_path']).write_bytes(b'other')
        claim=self.store.claim_rollback(self.pid)
        self.assertEqual(self.payload(claim['event_id'])['observation_ids'],['live'])
        self.assertEqual(len(self.store.events(self.pid,'coordination_required','pending')),1)
        self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))

    def test_expired_only_yields_no_job_and_retains_original_evidence(self):
        old=self.record(0,'old',3)
        with self.store.connect(self.path,True) as db:
            self.put(db,'historical',old)
            self.queue(db,['historical'])
            self.bind(db,self.record(0,'new'))
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,'ready')['state'],'superseded')
        self.assertEqual(self.payload('historical'),old)
        self.assertFalse(self.store.get(self.pid)['jobs'])

    def test_new_reference_candidate_is_not_a_replay_of_the_accepted_one(self):
        current=self.record(0,'current-ref',reference=True)
        with self.store.connect(self.path,True) as db:
            self.put(db,'accepted',dict(script_id=self.script,engine_asset_id='C001',candidate_id='old'),'art_reference')
            self.put(db,'ref',current)
            self.queue(db,['ref'],reference=True)
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],'ready')
        self.assertEqual(self.payload('ready')['segment_ids'],[])

    def test_reselected_candidate_can_be_reviewed_after_an_intermediate_binding(self):
        selected=self.record(0,'selected')
        with self.store.connect(self.path,True) as db:
            self.put(db,'earlier',selected)
            self.bind(db,self.record(0,'alternative'))
            self.put(db,'selected-again',dict(segment_id=self.seg,shot_id=self.shots[0],version=2,
                script_id=self.script,**selected['candidate']),'art_frame_select')
            self.queue(db,['earlier'])
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],'ready')

    def test_failed_request_with_same_bytes_but_different_shot_is_not_resolved(self):
        failed=self.record(0,'shared-bytes')
        second=self.record(1,'shared-bytes')
        with self.store.connect(self.path,True) as db:
            self.failure(db,failed)
            self.put(db,'other-shot',second)
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],'retry-fail')
