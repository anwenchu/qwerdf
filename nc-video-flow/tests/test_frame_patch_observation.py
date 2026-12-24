"""Exercise the actual candidate and observation queues with an offline observer."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import test_frame_patch_art
from video_flow import art_bind, art_plan, local_claim, visual_observation as visual, work_context


class PatchObservationTests(unittest.TestCase):
    def setUp(self):
        fixture=test_frame_patch_art.FramePatchArt()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store,self.pid,self.path,self.root=fixture.store,fixture.pid,fixture.path,fixture.root
        self.fixture=fixture
        self.plan=art_plan.create(*fixture.args,'plan')['id']
        self.cid=fixture.load(self.plan)['candidate_id']
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=json_set(payload,'$.project_id',?) WHERE id='patch-b'",(self.pid,))
            db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,version)
                VALUES('normal',2,'普通首帧段',10,20,'首帧','pending','v',2)""")
        self.work=[]
        self.observer=Mock(side_effect=lambda root,image,sha,**kwargs:dict(
            image_path=image,sha256=sha,result='observation_only',observations=['伞柄向右','人物双手接伞'],uncertainties=[]))
        request=visual.request_observation
        observe=visual.observe_bound_frame
        mocks=(
            patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}),
            patch.object(visual.compatibility,'status',return_value={'compatible':True}),
            patch.object(visual.compatibility,'require_compatible'),
            patch.object(visual,'request_observation',side_effect=lambda *a,**kw:request(*a,launch=self.work.append,**kw)),
            patch.object(visual,'observe_bound_frame',side_effect=lambda *a,**kw:observe(*a,observer=self.observer,**kw)),
        )
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)

    def schedule(self):
        return visual.schedule_frame_candidate(self.store,self.pid)

    def observe_once(self):
        started=self.schedule()
        self.assertIsNotNone(started)
        self.assertEqual(started['state'],'running')
        self.assertIsNone(self.schedule())
        self.assertEqual(len(self.work),1)
        self.work.pop()()
        self.observer.assert_called_once()
        request=self.store.event_by_id(self.pid,started['id'])
        self.assertEqual(request['state'],'completed',request.get('error'))
        oid=json.loads(request['payload'])['observation_id']
        return oid,json.loads(self.store.event_by_id(self.pid,oid)['payload'])

    def queue(self,db,sid,oid):
        visual._queue_observation_followup(self.store,db,self.pid,'v',sid,oid,False)

    def pending(self):
        return [json.loads(e['payload']) for e in self.store.events(self.pid,'local_continuation','pending')]

    def test_video_stage_candidate_is_observed_once_and_rechecked_at_claim(self):
        oid,info=self.observe_once()
        self.assertEqual((info['shot_id'],info['version'],info['candidate']['candidate_id']),('hB',3,self.cid))
        with self.store.connect(self.path,True) as db:
            def state(**overrides):
                return local_claim.observation_state(db,self.path,self.root,oid,dict(info,**overrides))
            self.assertEqual(state(),'current')
            for mismatch in (dict(shot_id='hA'),dict(version=2),dict(script_id='other')):
                self.assertEqual(state(**mismatch),'superseded')
            self.queue(db,'s',oid)
        followup,=self.pending()
        self.assertEqual(followup['action'],'frame_patch')
        self.assertEqual(followup['frame_patch_id'],'patch-b')
        self.assertEqual(followup['observation_ids'],[oid])
        self.assertEqual(followup['segment_versions'],{'s':3})
        self.assertEqual(followup['shot_id'],'hB')
        self.assertIsNone(self.schedule())
        self.assertEqual(self.work,[])
        (self.path/info['image_path']).write_bytes(b'changed')
        with self.store.connect(self.path,True) as db:
            self.assertEqual(state(),'stale')
            db.execute("UPDATE events SET state='completed' WHERE id='patch-b'")
            self.assertEqual(state(),'superseded')
        self.assertIsNone(self.schedule())
        self.observer.assert_called_once()

    def test_regular_and_repair_callbacks_are_never_merged(self):
        with self.store.connect(self.path,True) as db:
            self.queue(db,'normal','ordinary-1')
        oid,info=self.observe_once()
        with self.store.connect(self.path,True) as db:
            self.queue(db,'normal','ordinary-2')
            self.queue(db,'s',oid)
            self.queue(db,'normal','ordinary-2')
            for index,bad in enumerate((dict(info,shot_id='hA'),dict(info,version=2))):
                wrong=self.store.event(db,'visual_observation',bad,'completed','wrong-'+str(index))
                self.queue(db,'s',wrong)
        callbacks=self.pending()
        self.assertEqual(len(callbacks),2)
        regular,=[row for row in callbacks if not row.get('frame_patch_id')]
        targeted,=[row for row in callbacks if row.get('frame_patch_id')=='patch-b']
        self.assertEqual(regular['observation_ids'],['ordinary-1','ordinary-2'])
        self.assertEqual(regular['segment_ids'],['normal'])
        self.assertEqual(targeted['observation_ids'],[oid])
        self.assertEqual(targeted['segment_ids'],['s'])

    def test_same_candidate_keeps_its_observation_after_selection_and_binding(self):
        oid,info=self.observe_once()
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            art_bind.select_candidate(*f.args,self.plan,self.cid,test_frame_patch_art.digest(f.library.read_bytes()),
                                      '已核对接伞手势','select')
            art_bind.bind(*f.args,test_frame_patch_art.digest(f.board.read_bytes()),'bind',self.plan)
        with self.store.connect(self.path) as db:
            self.assertEqual(local_claim.observation_state(db,self.path,self.root,oid,info),'current')
        self.assertIsNone(self.schedule())
        self.assertEqual(len(self.store.events(self.pid,'visual_request')),1)
        self.observer.assert_called_once()

    def test_regular_callback_does_not_join_an_earlier_repair(self):
        oid,_=self.observe_once()
        with self.store.connect(self.path,True) as db:
            self.queue(db,'normal','ordinary')
        self.assertCountEqual([x['observation_ids'] for x in self.pending()],[[oid],['ordinary']])

    def test_uncertain_observation_is_not_reissued(self):
        original=self.schedule()
        self.assertIsNotNone(original)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='unknown' WHERE id=?",(original['id'],))
        self.assertIsNone(self.schedule())
        self.assertEqual(len(self.work),1)
        self.observer.assert_not_called()
        self.assertEqual(self.pending(),[])

    def test_closed_or_unrelated_patch_cannot_launch(self):
        for change in ("state='failed'", "state='pending',payload=json_set(payload,'$.shot_id','hA')",
                       "payload=json_set(payload,'$.shot_id','hB','$.version',4)"):
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE events SET "+change+" WHERE id='patch-b'")
            self.assertIsNone(self.schedule())
        self.assertEqual(self.work,[])
        self.assertEqual(self.store.events(self.pid,'visual_request'),[])

    def test_next_round_can_only_claim_its_own_observation(self):
        old,info=self.observe_once()
        self.assertEqual(info['frame_patch_id'],'patch-b')
        callback=self.store.events(self.pid,'local_continuation','pending')[0]
        job=dict(segment_id='s',request_key='local:'+callback['id'])
        with self.store.connect(self.path) as db:
            self.assertTrue(local_claim.claim_allowed(db,job))
        self.fixture.next_round(2)
        with self.store.connect(self.path,True) as db:
            self.assertFalse(local_claim.claim_allowed(db,job))
            self.assertEqual(local_claim.observation_state(db,self.path,self.root,old,info),'superseded')
            # An earlier, untagged observation must still be checked against its plan.
            del info['frame_patch_id']
            self.assertEqual(local_claim.observation_state(db,self.path,self.root,old,info),'superseded')
            self.queue(db,'s',old)
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,callback['id'])['state'],'superseded')
        self.assertEqual(self.pending(),[])
        self.assertIsNone(self.schedule())
        with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='0'):
            self.fixture.new=b'changed hand holding umbrella'
            second=art_plan.create(*self.fixture.args,'second-plan')['id']
            cid=self.fixture.load(second,'second-import')['candidate_id']
        self.observer.reset_mock()
        oid,info=self.observe_once()
        self.assertEqual((info['frame_patch_id'],info['candidate']['candidate_id']),('patch-b-r2',cid))
        self.assertNotEqual(oid,old)
        current,=self.pending()
        self.assertEqual(current['observation_ids'],[oid])
        self.assertEqual(current['frame_patch_id'],'patch-b-r2')
        with self.store.connect(self.path) as db:
            s=db.execute("SELECT * FROM segments WHERE id='s'").fetchone()
            index=work_context._visual_index(db,self.store.get(self.pid),s)
            self.assertEqual([item['id'] for item in index],[oid])
        self.assertIsNotNone(self.store.claim_rollback(self.pid))

    def test_late_error_does_not_block_or_wake_new_round(self):
        first=self.schedule()
        self.fixture.next_round(2)
        self.work.pop()()
        self.assertEqual(self.store.event_by_id(self.pid,first['id'])['state'],'failed')
        self.assertEqual(self.store.event_by_id(self.pid,'patch-b-r2')['state'],'pending')
        self.assertEqual(self.pending(),[])
        self.assertEqual(self.store.events(self.pid,'coordination_required'),[])

    def test_interrupted_repair_never_reissues_or_starts_general_work(self):
        started=self.schedule()
        self.store.recover_after_restart()
        self.assertEqual(self.store.event_by_id(self.pid,started['id'])['state'],'unknown')
        self.assertEqual(self.store.event_by_id(self.pid,'patch-b')['state'],'failed')
        self.assertEqual(self.pending(),[])
        self.assertIsNone(self.schedule())
        self.assertEqual(len(self.store.events(self.pid,'frame_patch')),1)
