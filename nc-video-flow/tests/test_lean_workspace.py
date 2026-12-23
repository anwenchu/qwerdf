"""Local dispatch, cold idle paths and scoped visual evidence, without media or workers."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from legacy_handoff import as_legacy_handoff
from video_flow import ipc, single_run, storyboard_write, synchronize, work_context
from video_flow.server import Handler
from video_flow.store import Store, Conflict


class LocalWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env=patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='1')
        env.start()
        self.addCleanup(env.stop)
        self.store=s=Store(tmp.name)
        self.pid=p=s.create('本机测试',10,'9:16',0)['id']
        self.version=s.save_draft(p,'走进屋内，再坐下。')

    def test_confirm_local_claim_once_across_restarter_and_no_external_race(self):
        s,p=self.store,self.pid
        self.assertIsNone(s.claim_waiting_handoff(p))
        s.confirm_script(p,self.version,'new')
        self.assertEqual(s.progress(p)['waiting'],'等待本机领取剧本')
        self.assertFalse(s.pending_handoffs())
        self.assertFalse(s.begin_handoff_delivery(p,'new'))
        with self.assertRaises(Conflict):
            s.claim_event(p,'new',external=True)
        s.set_paused(p,True)
        self.assertIsNone(s.claim_waiting_handoff(p))
        s.set_paused(p,False)
        with patch.object(s,'get',side_effect=AssertionError('full project read')):
            job=s.claim_waiting_handoff(p)['job_id']
            self.assertEqual(s.job_status(p,job)['state'],'queued')
        restarted=Store(s.root)
        restarted.confirm_script(p,self.version,'new')
        self.assertIsNone(restarted.claim_waiting_handoff(p))
        self.assertEqual([job],[j['id'] for j in restarted.get(p)['jobs']])

    def test_legacy_receipts_stay_external_including_unknown(self):
        s,p=self.store,self.pid
        s.confirm_script(p,self.version,'old')
        as_legacy_handoff(s,p,'old')
        self.assertEqual([(a,b['id']) for a,b in s.pending_handoffs()],[(p,'old')])
        for state in ('pending','sending','accepted','delivery_unknown'):
            with s.connect(s.path_for(p),True) as db:
                db.execute('UPDATE events SET state=? WHERE id=?',(state,'old'))
            self.assertIsNone(s.claim_waiting_handoff(p))
            self.assertEqual(s.event_by_id(p,'old')['state'],state)
        self.assertTrue(s.claim_event(p,'old',external=True)['job_id'])

    def test_scoped_run_must_still_be_started_explicitly(self):
        s,p=self.store,self.pid
        s.confirm_script(p,self.version,'scoped')
        scoped=single_run.ScopedStore(s.root,p)
        single_run.configure(scoped,p,'1')
        self.assertIsNone(s.claim_waiting_handoff(p))
        self.assertIsNone(scoped.claim_waiting_handoff(p))
        self.assertFalse(scoped.pending_handoffs())
        self.assertTrue(scoped.claim_event(p,'scoped',external=True)['job_id'])

    def test_idle_cycles_no_full_reads_or_ipc_database_lookup(self):
        s,p=self.store,self.pid
        with patch.object(s,'list',side_effect=AssertionError('empty IPC looked up projects')):
            self.assertFalse(list(ipc._queues(s)))
            ipc.recover(s)
        with patch.object(s,'get',side_effect=AssertionError('idle full project read')):
            self.assertFalse(s.polling_project(p)['jobs'])
            for monitor in (storyboard_write.monitor,synchronize.monitor):
                stop=unittest.mock.Mock()
                stop.wait.side_effect=[False,True]
                with patch.object(s,'list',wraps=s.list) as scan:
                    monitor(s,stop)
                    self.assertEqual(scan.call_count,1)

    def test_observations_scoped_and_details_on_demand(self):
        s,p=self.store,self.pid
        s.confirm_script(p,self.version,'new')
        a,b=[s.add_segment(p,dict(position=i+1,title=str(i),start=5*i,end=5*i+5)) for i in range(2)]
        shot=s.add_shot(p,a,dict(position=1,engine_id='S001',title='进屋'))
        with s.connect(s.path_for(p),True) as db:
            v=db.execute('SELECT version FROM segments WHERE id=?',(a,)).fetchone()[0]
            record=dict(version=v,segment_id=a,shot_id=shot,script_id=self.version,
                        observations=['目光明确'],uncertainties=['门外不可见'],private='不应返回',
                        candidate=dict(plan_id='plan',candidate_id='frame'))
            def add(data):return s.event(db,'visual_observation',data,'completed')
            obs=add(record)
            add(dict(record,version=v+1))
            add(dict(record,segment_id=b))
            s.event(db,'art_plan',dict(segment_id=a,script_id=self.version,version=v,
                plan={'references':[{'asset_id':'door'}]}))
            ref=add(dict(scope='reference',script_id=self.version,candidate={'engine_asset_id':'door'}))
            add(dict(scope='reference',script_id=self.version,candidate={'engine_asset_id':'car'}))
            req=s.event(db,'visual_request',dict(request=record),'unknown')
        h=object.__new__(Handler)
        h.reply=lambda code,data:data
        with patch.object(s,'get',side_effect=AssertionError('full project read')):
            index=work_context.read(s,p,a)['visual_index']
            self.assertEqual([r['id'] for r in index],[req,ref,obs])
            self.assertEqual(index[-1]['candidate_id'],'frame')
            self.assertNotIn('目光明确',json.dumps(index,ensure_ascii=False))
            with patch('video_flow.visual_observation.observation_inputs_current',return_value=True), \
                 patch('video_flow.visual_observation.observation_binding_state',return_value='current'):
                parts=['api','projects',p,'visual-observations',obs,'check']
                self.assertNotIn('observation',h._read_media(s,parts))
                result=h._read_media(s,parts[:-1]+['details'])
            self.assertTrue(result['current_version'])
            self.assertEqual(result['observation']['observations'],['目光明确'])
            self.assertNotIn('private',result['observation'])
