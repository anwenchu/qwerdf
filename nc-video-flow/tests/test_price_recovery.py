import json
import os
import tempfile
import unittest
from offline_video_transport import confirmed_reservations
from unittest.mock import Mock, patch

from video_flow.pricing import monitor_waiting_prices
from video_flow.store import Store


class PriceRecoveryTests(unittest.TestCase):
    def setup_project(self,root):
        s=Store(root);p=s.create('价格恢复',10,'9:16',1);pid=p['id']
        script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'handoff')
        job=s.claim_event(pid,'handoff')['job_id'];s.update_job(pid,job,'cancelled')
        seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        data={'kind':'video_retake','segment_id':seg,'shot_id':shot,'model':'grok-imagine-video-1.5-lite',
              'resolution':'480p','duration':5,'image_count':1,'issue_key':'test','request_key':'original-request'}
        return s,pid,seg,data

    def monitor_once(self,store):
        stop=Mock();stop.wait.side_effect=[False,True]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}),patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
            monitor_waiting_prices(store,stop)

    def test_price_recovery_queues_local_codex_once_without_video(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root)
            s.note_price_wait(pid,data);s.note_price_wait(pid,data)
            self.assertEqual(len(s.events(pid,'price_waiting','pending')),1)
            self.assertEqual(s.get(pid)['segments'][0]['status'],'blocked')
            self.monitor_once(s);self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'price_waiting','completed')),1)
            self.assertEqual(len(s.events(pid,'local_continuation','pending')),1)
            price=s.events(pid,'price_waiting','completed')[0]
            self.assertEqual(json.loads(price['payload'])['issue_key'],'test')
            self.assertEqual(json.loads(price['payload'])['request_key'],'original-request')
            self.assertEqual(json.loads(s.events(pid,'local_continuation','pending')[0]['payload'])['price_event_id'],price['id'])
            self.assertEqual(s.get(pid)['segments'][0]['status'],'pending')
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in s.get(pid)['jobs']))

    def test_paused_or_stale_work_is_not_resumed(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root);s.note_price_wait(pid,data)
            s.set_paused(pid,True);self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'price_waiting','pending')),1)
            s.set_paused(pid,False)
            # A user rollback changes the segment version before prices recover.
            s.rollback(pid,seg,'剧本',1)
            self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'price_waiting','superseded')),1)
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in s.get(pid)['jobs']))

    def test_old_unpriceable_wait_cannot_block_current_version(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root)
            s.note_price_wait(pid,{**data,'duration':4,'request_key':'old'})
            s.rollback(pid,seg,'剧本',1)
            s.note_price_wait(pid,{**data,'request_key':'current'})
            def quoted(_model,_resolution,duration,_images):
                if str(duration)=='4':raise ValueError('旧规格价格无法查询')
                return {'amount':'0.11'}
            stop=Mock();stop.wait.side_effect=[False,True]
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}),patch('video_flow.pricing.quote',side_effect=quoted) as quote:
                monitor_waiting_prices(s,stop)
            self.assertEqual(len(s.events(pid,'price_waiting','superseded')),1)
            self.assertEqual(len(s.events(pid,'price_waiting','completed')),1)
            self.assertEqual(s.get(pid)['segments'][0]['status'],'pending')
            self.assertEqual(quote.call_count,1)
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in s.get(pid)['jobs']))

    def test_one_unavailable_model_is_checked_once_per_scan_and_does_not_block_other(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root)
            second=s.add_shot(pid,seg,{'position':2,'title':'镜二','engine_id':'S002'})
            third=s.add_shot(pid,seg,{'position':3,'title':'镜三','engine_id':'S003'})
            s.note_price_wait(pid,{**data,'request_key':'one'})
            s.note_price_wait(pid,{**data,'shot_id':second,'request_key':'two'})
            s.note_price_wait(pid,{**data,'shot_id':third,'model':'grok-imagine-video-1.5','request_key':'three'})
            def quote(model,*_args):
                if model.endswith('-lite'):raise ValueError('价格待核实：无法读取或识别官方价格')
                return {'amount':'0.4'}
            stop=Mock();stop.wait.side_effect=[False,True]
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}),patch('video_flow.pricing.quote',side_effect=quote) as check:
                monitor_waiting_prices(s,stop)
            self.assertEqual(check.call_count,2)
            self.assertEqual(len(s.events(pid,'price_waiting','pending')),2)
            self.assertEqual(len(s.events(pid,'price_waiting','completed')),1)

    def test_waiting_only_for_price_does_not_loop_codex_or_wake_bot(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('仅等待价格',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'handoff')
            codex=s.claim_event(pid,'handoff')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            s.note_price_wait(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,
                                   'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5})
            s.update_job(pid,codex,'completed')
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertFalse(s.events(pid,'coordination_required','pending'))
            self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'local_continuation','pending')),1)

    @confirmed_reservations
    def test_already_created_request_is_not_rescheduled_when_price_recovers(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root);s.note_price_wait(pid,data)
            # Another caller has already created this exact request before the monitor runs.
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                job=s.start_job(pid,data)
            self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'price_waiting','completed')),1)
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertEqual([j['id'] for j in s.get(pid)['jobs'] if j['kind']=='video_retake'],[job])

    def test_multiple_recovered_prices_share_one_continuation_with_contexts(self):
        with tempfile.TemporaryDirectory() as root:
            s,pid,seg,data=self.setup_project(root)
            other=s.add_shot(pid,seg,{'position':2,'title':'第二镜','engine_id':'S002'})
            s.note_price_wait(pid,data)
            s.note_price_wait(pid,{**data,'shot_id':other,'request_key':'second','issue_key':'other'})
            self.monitor_once(s)
            self.assertEqual(len(s.events(pid,'price_waiting','completed')),2)
            continuations=s.events(pid,'local_continuation','pending');self.assertEqual(len(continuations),1)
            context=json.loads(continuations[0]['payload'])
            self.assertEqual(set(context['price_event_ids']),{e['id'] for e in s.events(pid,'price_waiting','completed')})
