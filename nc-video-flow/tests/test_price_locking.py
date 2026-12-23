import json
import os
import tempfile
import threading
import unittest
from offline_video_transport import confirmed_reservations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_flow.store import Conflict, Store


@confirmed_reservations
class PriceLockingTests(unittest.TestCase):
    def setup_project(self,root):
        store=Store(root);p=store.create('价格并发',10,'9:16',1);pid=p['id']
        script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
        seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        data={'kind':'video_retake','segment_id':seg,'shot_id':shot,'request_key':'one','issue_key':'hand',
              'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1}
        return store,pid,seg,data

    def test_script_revision_releases_queued_reservation_for_other_segment(self):
        from video_flow.executor import submit
        for mode in ('confirmed','autonomous'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as root:
                store,pid,affected,data=self.setup_project(root);path=store.path_for(pid)
                other=store.add_segment(pid,{'position':2,'title':'未变段','start':5,'end':10})
                shot=store.add_shot(pid,other,{'position':1,'title':'镜','engine_id':'S002'})
                with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                    first=store.start_job(pid,data)
                    second=store.start_job(pid,{**data,'segment_id':other,'shot_id':shot,'request_key':'two'})
                store.set_budget(pid,'0.15')
                with store.connect(path,True) as db:
                    db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                    db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
                    db.execute("UPDATE segments SET stage='视频'")
                with patch('video_flow.executor._submit_claimed') as provider:
                    with self.assertRaisesRegex(Conflict,'预算不足'):submit(store,pid,second)
                    provider.assert_not_called()
                old=store.get(pid)['script_id']
                if mode=='confirmed':
                    new=store.save_draft(pid,'新版剧本');store.confirm_script(pid,new,'new')
                    store.apply_script_impact(pid,new,[affected],'仅第一段变化')
                else:store.revise_script(pid,old,'新版剧本','仅第一段变化',[affected])
                state=store.get(pid);jobs={j['id']:j for j in state['jobs']}
                self.assertEqual(jobs[first]['state'],'cancelled')
                self.assertEqual(jobs[second]['state'],'queued')
                self.assertNotIn('预算不足',jobs[second]['detail'])
                self.assertTrue(any('预算预留已释放' in e['payload'] for e in store.events(pid,'local_continuation','pending')))

    def test_price_recovery_is_not_hidden_by_budget_sync_wait(self):
        from video_flow.worker import claim_next_continuation
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root);path=store.path_for(pid)
            state=store.get(pid);segment=next(s for s in state['segments'] if s['id']==seg);script=state['script_id']
            with store.connect(path,True) as db:
                db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
                store.event(db,'budget_sync_pending',{'budget':'1'},'pending','budget')
                store.event(db,'local_continuation',{'script_id':script,'reason':'预算增加'},'pending','budget-wait')
                store.event(db,'price_waiting',{'segment_id':seg,'script_id':script,'segment_version':segment['version'],
                            'segment_script_id':segment['script_id']},'pending','price')
            self.assertTrue(store.resolve_price_wait(pid,'price'))
            claim=claim_next_continuation(store,pid)
            self.assertNotEqual(claim['event_id'],'budget-wait')
            info=json.loads(store.event_by_id(pid,claim['event_id'])['payload'])
            self.assertEqual(info['price_event_id'],'price')
            self.assertEqual(store.event_by_id(pid,'budget-wait')['state'],'pending')

    def test_slow_price_does_not_block_pause_and_does_not_create_job(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root);entered=threading.Event();release=threading.Event();paused=threading.Event();errors=[]
            def quote(*_):entered.set();release.wait(3);return {'amount':'0.11'}
            def create():
                try:store.start_job(pid,data)
                except Exception as exc:errors.append(exc)
            def pause():store.set_paused(pid,True);paused.set()
            with patch('video_flow.pricing.quote',side_effect=quote):
                worker=threading.Thread(target=create);worker.start()
                try:
                    self.assertTrue(entered.wait(1))
                    pauser=threading.Thread(target=pause);pauser.start()
                    self.assertTrue(paused.wait(1),'价格查询不应持有写锁')
                finally:
                    release.set();worker.join(4)
                    if 'pauser' in locals():pauser.join(4)
            self.assertTrue(errors and isinstance(errors[0],Conflict))
            self.assertFalse(any(j['kind']=='video_retake' for j in store.get(pid)['jobs']))

    def test_failed_frame_fence_releases_budget_for_other_shots(self):
        from test_store import to_video
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            second=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
            to_video(store,pid,seg)
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                job=store.start_job(pid,data)
            store.begin_video_submission(pid,job,require_storyboard=False)
            store.note_budget_block(pid,seg,second)
            with patch.object(store,'storyboard_review_problem',return_value=''), \
                 patch.object(store,'first_frame_problem',return_value='首帧文件缺失'):
                self.assertFalse(store.validate_video_handoff(pid,job))
            result=next(j for j in store.get(pid)['jobs'] if j['id']==job)
            self.assertEqual((result['state'],result['acceptance'],result['cost']),('failed','not_accepted','0'))
            self.assertFalse(store.events(pid,'budget_waiting','pending'))
            self.assertTrue(any('预算预留释放后重新核对' in e['payload'] for e in store.events(pid,'local_continuation','pending')))

    def test_lowered_budget_fences_queued_retakes_in_order(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            other=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                first=store.start_job(pid,data)
                second=store.start_job(pid,{**data,'shot_id':other,'request_key':'two'})
            store.set_budget(pid,'0.15')
            # Model an already synchronized engine; this test exercises the
            # service reservation fence without creating any provider request.
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                db.execute("UPDATE segments SET stage='视频' WHERE id=?",(seg,))
            from video_flow.executor import submit
            with patch('video_flow.executor._submit_claimed') as provider:
                with self.assertRaisesRegex(Conflict,'预算不足'):
                    submit(store,pid,second)
                provider.assert_not_called()
            blocked=next(j for j in store.get(pid)['jobs'] if j['id']==second)
            self.assertEqual(blocked['state'],'queued')
            self.assertIn('预算不足',blocked['detail'])
            self.assertEqual(store.get(pid)['segments'][0]['status'],'blocked')
            self.assertEqual(store.begin_video_submission(pid,first,require_storyboard=False)['id'],first)
            with self.assertRaisesRegex(Conflict,'预算不足'):
                store.begin_video_submission(pid,second,require_storyboard=False)
            store.set_budget(pid,'0.22')
            self.assertTrue(store.events(pid,'local_continuation','pending'))
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
            self.assertEqual(store.begin_video_submission(pid,second,require_storyboard=False)['id'],second)

    def test_background_budget_wait_does_not_start_unhelpful_diagnostic(self):
        from video_flow.video_dispatch import enqueue,claim,_run
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            with store.connect(store.path_for(pid),True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            other=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                store.start_job(pid,data)
                job=store.start_job(pid,{**data,'shot_id':other,'request_key':'two'})
            store.set_budget(pid,'0.15')
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                db.execute("UPDATE segments SET stage='视频' WHERE id=?",(seg,))
            event=enqueue(store,pid,job)['id']
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
                 patch('video_flow.executor._submit_claimed') as provider:
                _run(store,pid,claim(store,pid));provider.assert_not_called()
            self.assertEqual(store.event_by_id(pid,event)['state'],'failed')
            self.assertTrue(store.events(pid,'budget_waiting','pending'))
            self.assertFalse(any('视频提交前检查未通过' in e['payload'] for e in store.events(pid,'local_continuation','pending')))
            store.set_budget(pid,'0.22')
            self.assertTrue(any('预算预留已释放' in e['payload'] for e in store.events(pid,'local_continuation','pending')))

    def test_released_reservation_unblocks_later_queued_retakes(self):
        from video_flow.executor import submit
        for outcome in ('rejected','cancelled'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root:
                store,pid,seg,data=self.setup_project(root)
                other=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
                with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                    first=store.start_job(pid,data)
                    second=store.start_job(pid,{**data,'shot_id':other,'request_key':'two'})
                store.set_budget(pid,'0.15')
                with store.connect(store.path_for(pid),True) as db:
                    db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                    db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
                    db.execute("UPDATE segments SET stage='视频' WHERE id=?",(seg,))
                with patch('video_flow.executor._submit_claimed') as provider:
                    with self.assertRaisesRegex(Conflict,'预算不足'):submit(store,pid,second)
                    provider.assert_not_called()
                if outcome=='rejected':
                    store.begin_video_submission(pid,first,require_storyboard=False)
                    store.video_receipt(pid,first,'failed',detail='测试：供应商明确拒绝')
                else:
                    store.update_job(pid,first,'cancelled')
                state=store.get(pid);queued=next(j for j in state['jobs'] if j['id']==second)
                self.assertEqual(queued['state'],'queued')
                self.assertNotIn('预算不足',queued['detail'])
                self.assertEqual(state['segments'][0]['status'],'pending')
                self.assertTrue(any(e['state']=='pending' and e['kind'] in ('video_result','local_continuation') for e in state['events']))
                pending=store.events(pid,'local_continuation','pending')
                self.assertEqual(len(pending),1)
                with store.connect(store.path_for(pid),True) as db:
                    db.execute("UPDATE project SET state='预览完成'")
                    db.execute("UPDATE events SET state='superseded' WHERE kind='video_result' AND state='pending'")
                if outcome=='rejected':
                    claim=store.claim_rollback(pid)
                    self.assertEqual(claim['event_id'],pending[0]['id'])
                    from video_flow.worker import start
                    project_dir=store.path_for(pid);fake=project_dir/'fake-codex';fake.write_text('fixture')
                    production=project_dir/'production';production.mkdir()
                    with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                         patch('video_flow.engine.prepare',return_value=production), \
                         patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                         patch('video_flow.worker.threading.Thread'):
                        start(store,pid,claim['job_id'])
                    spec=json.loads((project_dir/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
                    self.assertIn(second,spec['prompt'])
                    self.assertIn('不得新建重复任务',spec['prompt'])
                else:
                    self.assertEqual(store.begin_video_submission(pid,second,require_storyboard=False)['id'],second)
                    self.assertIsNone(store.claim_rollback(pid))
                    self.assertEqual(len(store.events(pid,'local_continuation','superseded')),1)

    def test_budget_increase_resumes_only_when_queued_reservation_is_affordable(self):
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            other=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                store.start_job(pid,data)
                second=store.start_job(pid,{**data,'shot_id':other,'request_key':'two'})
            store.set_budget(pid,'0.15')
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
                db.execute("UPDATE segments SET stage='视频' WHERE id=?",(seg,))
            with self.assertRaisesRegex(Conflict,'预算不足'):submit(store,pid,second)
            store.set_budget(pid,'0.16')
            state=store.get(pid)
            self.assertEqual(state['segments'][0]['status'],'blocked')
            self.assertIn('预算不足',next(j for j in state['jobs'] if j['id']==second)['detail'])
            self.assertFalse(store.events(pid,'local_continuation','pending'))
            store.set_budget(pid,'0.22')
            state=store.get(pid)
            self.assertEqual(state['segments'][0]['status'],'pending')
            self.assertNotIn('预算不足',next(j for j in state['jobs'] if j['id']==second)['detail'])
            event=store.events(pid,'local_continuation','pending')[0]
            self.assertIn(second,json.loads(event['payload'])['job_ids'])
            self.assertIsNone(store.claim_rollback(pid)) # budget sync must finish first
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
                db.execute("UPDATE project SET state='预览完成'")
            self.assertEqual(store.claim_rollback(pid)['event_id'],event['id'])

    def test_rollback_during_lookup_rejects_stale_request(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root);entered=threading.Event();release=threading.Event();errors=[]
            def quote(*_):entered.set();release.wait(3);return {'amount':'0.11'}
            def create():
                try:store.start_job(pid,data)
                except Exception as exc:errors.append(exc)
            with patch('video_flow.pricing.quote',side_effect=quote):
                worker=threading.Thread(target=create);worker.start()
                try:
                    self.assertTrue(entered.wait(1));store.rollback(pid,seg,'剧本',1)
                finally:release.set();worker.join(4)
            self.assertTrue(errors and isinstance(errors[0],Conflict))
            self.assertFalse(any(j['kind']=='video_retake' for j in store.get(pid)['jobs']))

    def test_existing_request_does_not_need_another_price_lookup(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):first=store.start_job(pid,data)
            with patch('video_flow.pricing.quote',side_effect=ValueError('暂不可用')) as quote:
                self.assertEqual(store.start_job(pid,data),first);quote.assert_not_called()

    def test_parallel_retakes_cannot_reserve_same_budget_twice(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root);store.set_budget(pid,'0.15')
            other=store.add_shot(pid,seg,{'position':2,'title':'另一镜','engine_id':'S002'})
            requests=[data,{**data,'shot_id':other,'request_key':'two'}]
            barrier=threading.Barrier(2);created=[];errors=[]
            def quote(*_):barrier.wait(timeout=3);return {'amount':'0.11'}
            def reserve(request):
                try:created.append(store.start_job(pid,request))
                except Exception as exc:errors.append(exc)
            with patch('video_flow.pricing.quote',side_effect=quote):
                workers=[threading.Thread(target=reserve,args=(request,)) for request in requests]
                for worker in workers:worker.start()
                for worker in workers:worker.join(5)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(len(created),1);self.assertEqual(len(errors),1)
            self.assertIsInstance(errors[0],Conflict);self.assertIn('预算不足',str(errors[0]))
            jobs=[j for j in store.get(pid)['jobs'] if j['kind']=='video_retake']
            self.assertEqual(len(jobs),1);self.assertEqual(jobs[0]['cost'],'0.11')

    def test_failed_lookup_after_rollback_is_not_recorded_as_current_price_wait(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root);entered=threading.Event();release=threading.Event();errors=[]
            def quote(*_):
                entered.set();release.wait(3);raise ValueError('价格待核实：暂不可用')
            def create():
                try:store.start_job(pid,data)
                except Exception as exc:errors.append(exc)
            with patch('video_flow.pricing.quote',side_effect=quote):
                worker=threading.Thread(target=create);worker.start()
                try:
                    self.assertTrue(entered.wait(1));store.rollback(pid,seg,'剧本',1)
                finally:release.set();worker.join(4)
            self.assertTrue(errors and isinstance(errors[0],Conflict))
            self.assertIn('版本已变化',str(errors[0]))
            self.assertFalse(store.events(pid,'price_waiting','pending'))

    def test_late_price_and_budget_notices_cannot_block_new_state(self):
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            with patch('video_flow.pricing.quote',side_effect=ValueError('价格待核实：暂不可用')):
                with self.assertRaises(Conflict) as error:store.start_job(pid,data)
            snapshot=error.exception.price_snapshot
            store.rollback(pid,seg,'剧本',1)
            store.note_price_wait(pid,data,snapshot)
            self.assertFalse(store.events(pid,'price_waiting','pending'))
        with tempfile.TemporaryDirectory() as root:
            store,pid,seg,data=self.setup_project(root)
            with patch('video_flow.pricing.quote',return_value={'amount':'2'}):
                with self.assertRaises(Conflict) as error:store.start_job(pid,data)
            snapshot=error.exception.budget_snapshot
            store.set_budget(pid,3)
            store.note_budget_block(pid,seg,data['shot_id'],snapshot)
            self.assertFalse(store.events(pid,'budget_blocked','pending'))
            self.assertNotEqual(store.get(pid)['segments'][0]['status'],'blocked')
