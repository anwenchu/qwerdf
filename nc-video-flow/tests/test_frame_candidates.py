import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_art_bind
from video_flow.frame_candidates import image_bytes


class FrameCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_art_bind.ArtBindTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups);self.addCleanup(self.fixture.tearDown)
        f=self.fixture;self.library=f.prod/'assets.json';self.data={'items':[{'id':'F001','kind':'frame',
            'candidates':[{**f.candidate,'status':'downloaded'}]}]};self.write()

    def write(self):self.library.write_text(json.dumps(self.data))

    def test_monitor_fills_second_slot_in_same_round(self):
        from types import SimpleNamespace
        from video_flow.visual_observation import monitor_frame_candidates
        f=self.fixture;stop=SimpleNamespace(wait=unittest.mock.Mock(side_effect=[False,True]))
        with patch('video_flow.visual_observation.schedule_frame_candidate',side_effect=[{'state':'running'},{'state':'running'}]) as frame, \
             patch('video_flow.visual_observation.schedule_reference_candidate',return_value=None) as reference:
            monitor_frame_candidates(f.store,stop)
        self.assertEqual(frame.call_count,2);self.assertEqual(reference.call_count,1)

    def test_monitor_does_not_launch_same_candidate_twice_in_one_round(self):
        from types import SimpleNamespace
        from video_flow.visual_observation import monitor_frame_candidates
        f=self.fixture;stop=SimpleNamespace(wait=unittest.mock.Mock(side_effect=[False,True]))
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',side_effect=lambda *args,**kwargs:{'candidate':args[6]['candidate_id']}), \
             patch('video_flow.visual_observation.threading.Thread') as thread:
            monitor_frame_candidates(f.store,stop)
        requests=f.store.events(f.pid,'visual_request','running')
        self.assertEqual(len(requests),1)
        thread.return_value.start.assert_called_once()

    def test_monitor_starts_two_distinct_candidates_in_one_round(self):
        from types import SimpleNamespace
        from video_flow.visual_observation import monitor_frame_candidates,request_observation
        from video_flow.store import Conflict
        f=self.fixture
        self.data['items'][0]['candidates'].append({**f.candidate,'id':'candidate-2','status':'downloaded'});self.write()
        self.data['items'][0]['candidates'].append({**f.candidate,'id':'candidate-3','status':'downloaded'});self.write()
        stop=SimpleNamespace(wait=unittest.mock.Mock(side_effect=[False,True]))
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',side_effect=lambda *args,**kwargs:{'candidate':args[6]['candidate_id']}), \
             patch('video_flow.visual_observation.threading.Thread') as thread:
            monitor_frame_candidates(f.store,stop)
            third={'engine_asset_id':'F001','candidate_id':'candidate-3','plan_id':f.plan}
            with self.assertRaisesRegex(Conflict,'两项图片观察'):
                request_observation(f.store,f.pid,f.seg,f.shot,2,f.script,'third',candidate=third)
        requests=f.store.events(f.pid,'visual_request','running')
        self.assertEqual(len(requests),2)
        self.assertEqual({json.loads(e['payload'])['request']['candidate']['candidate_id'] for e in requests},
                         {'candidate-1','candidate-2'})
        self.assertEqual(thread.return_value.start.call_count,2)

    def test_candidate_visible_before_binding_with_version_and_matching_bytes(self):
        f=self.fixture;state=f.store.get(f.pid);self.assertEqual(len(state['assets']),0)
        candidate=state['frame_candidates'][0]
        self.assertEqual((candidate['segment_id'],candidate['shot_id'],candidate['version'],candidate['script_id']),
                         (f.seg,f.shot,2,f.script))
        image,content=image_bytes(f.store,f.pid,candidate['plan_id'],candidate['candidate_id'])
        self.assertEqual(image,f.image);self.assertEqual(content,b'fixture')
        self.assertEqual(state['reviews'][0]['stage'],'分镜')

    def test_changed_file_and_unmatched_plan_are_not_served(self):
        f=self.fixture;c=f.store.get(f.pid)['frame_candidates'][0]
        f.image.write_bytes(b'changed')
        with self.assertRaises(FileNotFoundError):image_bytes(f.store,f.pid,c['plan_id'],c['candidate_id'])
        self.data['items'][0]['candidates'][0]['flow_plan_id']='art-plan-unknown';self.write()
        self.assertEqual(f.store.get(f.pid)['frame_candidates'],[])
        with self.assertRaises(FileNotFoundError):image_bytes(f.store,f.pid,c['plan_id'],c['candidate_id'])

    def test_missing_candidate_changes_status_signature_without_changing_library(self):
        f=self.fixture;before=f.store.get(f.pid)
        self.assertTrue(before['frame_candidates'][0]['file_present'])
        f.image.unlink();after=f.store.get(f.pid)
        self.assertFalse(after['frame_candidates'][0]['file_present'])
        self.assertNotEqual(before['frame_candidate_signature'],after['frame_candidate_signature'])

    def test_library_changes_are_reflected_and_other_versions_remain_labeled(self):
        f=self.fixture;before=f.store.get(f.pid)['frame_candidate_signature']
        with f.store.connect(f.path,True) as db:db.execute('UPDATE segments SET version=version+1 WHERE id=?',(f.seg,))
        state=f.store.get(f.pid);self.assertEqual(state['frame_candidates'][0]['version'],2)
        self.data['items'][0]['candidates'][0]['status']='rejected';self.write()
        state=f.store.get(f.pid);self.assertEqual(state['frame_candidates'],[])
        self.assertNotEqual(before,state['frame_candidate_signature'])

    def test_bad_or_missing_library_does_not_break_status(self):
        f=self.fixture;self.library.write_text('{')
        state=f.store.get(f.pid);self.assertEqual(state['frame_candidates'],[]);self.assertEqual(state['frame_candidate_signature'],'unavailable')
        self.library.unlink();self.assertEqual(f.store.get(f.pid)['frame_candidate_signature'],'missing')

    def test_automatic_observation_starts_once_and_respects_uncertain_results(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture;selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':f.plan}
        request={'candidate':selection,'segment_id':f.seg,'shot_id':f.shot,'version':2,'script_id':f.script}
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'input'}), \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'started'}) as launch:
            self.assertEqual(schedule_frame_candidate(f.store,f.pid),{'id':'started'})
            self.assertEqual(launch.call_count,1)
            with f.store.connect(f.path,True) as db:
                f.store.event(db,'visual_request',{'request':request},'unknown','uncertain')
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid))
            self.assertEqual(launch.call_count,1)
            with f.store.connect(f.path,True) as db:db.execute("UPDATE events SET state='failed' WHERE id='uncertain'")
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid))
            self.assertEqual(launch.call_count,1)

    def test_automatic_observation_respects_project_hold_and_simulation(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}), \
             patch('video_flow.visual_observation.request_observation') as launch:
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));launch.assert_not_called()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_observation') as launch:
            f.store.set_paused(f.pid,True)
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));launch.assert_not_called()

    def test_independent_observations_share_two_slots(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'visual_request',{'request':{'shot_id':'another','candidate':{'candidate_id':'other'}}},'running','first')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'input'}), \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'started'}) as launch:
            self.assertEqual(schedule_frame_candidate(f.store,f.pid),{'id':'started'})
            with f.store.connect(f.path,True) as db:
                f.store.event(db,'visual_request',{'request':{'shot_id':'third','candidate':{'candidate_id':'third'}}},'running','second')
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid))
            self.assertEqual(launch.call_count,1)

    def test_failed_observation_retries_only_after_inputs_change(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture;selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':f.plan}
        request={'candidate':selection,'segment_id':f.seg,'shot_id':f.shot,'version':2,'script_id':f.script}
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'visual_request',{'request':request,'input':{'shot_context':'before'}},'failed','failed-before')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',return_value={'shot_context':'before'}) as inputs, \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'new','state':'running'}) as launch:
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));launch.assert_not_called()
            inputs.return_value={'shot_context':'after'}
            self.assertEqual(schedule_frame_candidate(f.store,f.pid)['id'],'new')
            self.assertEqual(launch.call_count,1)
            with f.store.connect(f.path,True) as db:db.execute("UPDATE events SET state='unknown' WHERE id='failed-before'")
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));self.assertEqual(launch.call_count,1)

    def test_failed_observation_recovers_with_real_changed_project_snapshot(self):
        from video_flow.visual_observation import schedule_frame_candidate,_candidate_frame
        f=self.fixture;selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':f.plan}
        request={'candidate':selection,'segment_id':f.seg,'shot_id':f.shot,'version':2,'script_id':f.script}
        before=_candidate_frame(f.store,f.pid,f.seg,f.shot,2,f.script,selection)
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'visual_request',{'request':request,'input':before},'failed','failed-snapshot')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'new','state':'running'}) as launch:
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));launch.assert_not_called()
            project=f.prod/'project.json';data=json.loads(project.read_text());data['title']='updated fixture'
            project.write_text(json.dumps(data))
            self.assertEqual(schedule_frame_candidate(f.store,f.pid)['id'],'new')
            self.assertEqual(launch.call_count,1)

    def test_unreadable_candidate_queues_one_diagnostic_instead_of_silent_retry(self):
        from video_flow.visual_observation import schedule_frame_candidate
        from video_flow.store import Conflict
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',side_effect=Conflict('候选图片、计划或参考图已变化，需重新核对')), \
             patch('video_flow.visual_observation.request_observation') as launch:
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid))
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid))
            launch.assert_not_called()
            events=[e for e in f.store.events(f.pid,'local_continuation','pending')
                    if json.loads(e['payload']).get('reason')=='首帧候选无法观察']
            self.assertEqual(len(events),1)
            self.assertEqual(json.loads(events[0]['payload'])['candidate']['candidate_id'],'candidate-1')
            self.assertIn('首帧候选待排查',(f.path/'项目状态.md').read_text())
            claim=f.store.claim_rollback(f.pid);self.assertEqual(claim['event_id'],events[0]['id'])
            from video_flow.worker import start
            with patch('video_flow.engine.prepare',return_value=f.prod), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',side_effect=OSError('no launch')):
                start(f.store,f.pid,claim['job_id'])
            spec=json.loads((f.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('candidate-1',spec['prompt']);self.assertIn('不得重复启动结果不明',spec['prompt'])
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in f.store.get(f.pid)['jobs']))

    def test_superseded_plan_clears_diagnostic_without_hiding_missing_file(self):
        from video_flow.visual_observation import schedule_frame_candidate
        from video_flow.store import Conflict
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_observation') as launch:
            with patch('video_flow.visual_observation._candidate_frame',side_effect=Conflict('候选图片、计划或参考图已变化，需重新核对')):
                schedule_frame_candidate(f.store,f.pid)
            event=next(e for e in f.store.events(f.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='首帧候选无法观察')
            with patch('video_flow.visual_observation._candidate_frame',side_effect=Conflict('候选计划已被新的美术设定或参考图取代')):
                schedule_frame_candidate(f.store,f.pid)
            self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'superseded')
            launch.assert_not_called()

    def test_candidate_diagnostic_is_superseded_after_segment_changes(self):
        from video_flow.visual_observation import schedule_frame_candidate
        from video_flow.store import Conflict
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',side_effect=Conflict('候选图片、计划或参考图已变化，需重新核对')):
            schedule_frame_candidate(f.store,f.pid)
            event=next(e for e in f.store.events(f.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='首帧候选无法观察')
            with f.store.connect(f.path,True) as db:db.execute('UPDATE segments SET version=version+1 WHERE id=?',(f.seg,))
            self.assertIsNone(f.store.claim_rollback(f.pid))
            self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'superseded')

    def test_candidate_fixed_before_diagnostic_is_claimed_does_not_wake_codex(self):
        from video_flow.visual_observation import schedule_frame_candidate
        from video_flow.store import Conflict
        f=self.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with patch('video_flow.visual_observation._candidate_frame',side_effect=Conflict('候选图片、计划或参考图已变化，需重新核对')):
                schedule_frame_candidate(f.store,f.pid)
            event=next(e for e in f.store.events(f.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='首帧候选无法观察')
            with patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'repaired'}), \
                 patch('video_flow.visual_observation.request_observation',return_value={'id':'observing','state':'running'}):
                self.assertEqual(schedule_frame_candidate(f.store,f.pid)['id'],'observing')
            self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'superseded')
            self.assertIsNone(f.store.claim_rollback(f.pid))

    def test_recurrent_candidate_failure_after_recovery_gets_new_diagnostic(self):
        from video_flow.visual_observation import schedule_frame_candidate
        from video_flow.store import Conflict
        f=self.fixture;problem=Conflict('候选图片、计划或参考图已变化，需重新核对')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with patch('video_flow.visual_observation._candidate_frame',side_effect=problem):
                schedule_frame_candidate(f.store,f.pid);schedule_frame_candidate(f.store,f.pid)
            with patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'fixed'}), \
                 patch('video_flow.visual_observation.request_observation',return_value={'id':'observe','state':'running'}):
                schedule_frame_candidate(f.store,f.pid)
            with patch('video_flow.visual_observation._candidate_frame',side_effect=problem):
                schedule_frame_candidate(f.store,f.pid);schedule_frame_candidate(f.store,f.pid)
            events=[e for e in f.store.events(f.pid,'local_continuation') if json.loads(e['payload']).get('reason')=='首帧候选无法观察']
            self.assertEqual(len(events),2)
            self.assertEqual(sorted(e['state'] for e in events),['pending','superseded'])

    def test_disabling_automation_while_preparing_does_not_start_observation(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture
        def prepare(*args):
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0'
            return {'stable':'input'}
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',side_effect=prepare), \
             patch('video_flow.visual_observation.request_observation') as launch:
            self.assertIsNone(schedule_frame_candidate(f.store,f.pid));launch.assert_not_called()

    def test_unknown_observation_does_not_block_another_segment(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture
        with f.store.connect(f.path,True) as db:db.execute('UPDATE segments SET end=2 WHERE id=?',(f.seg,))
        segment=f.store.add_segment(f.pid,{'position':2,'title':'第二段','start':2,'end':5})
        shot=f.store.add_shot(f.pid,segment,{'position':1,'title':'二镜','engine_id':'S002'})
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':f.plan}
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE segments SET stage='首帧' WHERE id=?",(segment,))
            f.store.event(db,'visual_request',{'request':{'candidate':selection,'segment_id':f.seg,'shot_id':f.shot,
                'version':2,'script_id':f.script}},'unknown','unknown-first')
            f.store.event(db,'art_plan',{'engine_asset_id':'F002','segment_id':segment,'shot_id':shot,
                'version':1,'script_id':f.script,'plan':{'fingerprint':'second-plan'}},'recorded','plan-second')
        self.data['items'].append({'id':'F002','kind':'frame','candidates':[{'id':'candidate-2','status':'downloaded',
            'flow_plan_id':'plan-second','fingerprint':'second-plan','sha256':f.candidate['sha256']}]});self.write()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'second'}), \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'second'}) as launch:
            self.assertEqual(schedule_frame_candidate(f.store,f.pid),{'id':'second'})
            self.assertEqual(launch.call_args.args[2:4],(segment,shot))

    def test_unknown_candidate_does_not_block_another_candidate_in_same_shot(self):
        from video_flow.visual_observation import schedule_frame_candidate
        f=self.fixture;first={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':f.plan}
        self.data['items'][0]['candidates'].append({**f.candidate,'id':'candidate-2','status':'downloaded'});self.write()
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'visual_request',{'request':{'candidate':first,'segment_id':f.seg,'shot_id':f.shot,
                'version':2,'script_id':f.script}},'unknown','unknown-first')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._candidate_frame',return_value={'stable':'second'}), \
             patch('video_flow.visual_observation.request_observation',return_value={'id':'second'}) as launch:
            self.assertEqual(schedule_frame_candidate(f.store,f.pid),{'id':'second'})
            self.assertEqual(launch.call_args.kwargs['candidate']['candidate_id'],'candidate-2')
