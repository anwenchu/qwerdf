from legacy_handoff import confirm_legacy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.runtime_settings import load,set_enabled
from video_flow.store import Store


class RuntimeSettingsTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def test_user_choice_survives_old_enable_and_explicit_off_wins(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(set_enabled(self.store,True),{'automation_enabled':True})
            os.environ.pop('VIDEO_FLOW_ENABLE_AUTOMATION');load(self.store)
            self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'1')
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0';load(self.store)
            self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'0')
            self.assertEqual(json.loads((Path(self.tmp.name)/'.video-flow-settings.json').read_text()),{'automation_enabled':True})
            set_enabled(self.store,False);self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'0')
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1';load(self.store)
            self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'0')
    def test_invalid_saved_settings_do_not_enable_automation(self):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
            (Path(self.tmp.name)/'.video-flow-settings.json').write_text('{bad json')
            load(self.store);self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'0')
    def test_invalid_value_and_symlink_do_not_change_state(self):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            with self.assertRaises(ValueError):set_enabled(self.store,'true')
            target=Path(self.tmp.name)/'target';target.write_text('untouched')
            (Path(self.tmp.name)/'.video-flow-settings.json').symlink_to(target)
            with self.assertRaises(ValueError):set_enabled(self.store,True)
            self.assertEqual(target.read_text(),'untouched');self.assertEqual(os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'],'0')

    def test_disabling_before_claimed_codex_launch_preserves_handoff(self):
        from video_flow.worker import start
        p=self.store.create('开关竞态',5,'9:16',1);pid=p['id']
        script=self.store.save_draft(pid,'测试');event=self.store.confirm_script(pid,script,'confirm')
        claim=self.store.claim_event(pid,event)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):start(self.store,pid,claim['job_id'])
        job=next(j for j in self.store.get(pid)['jobs'] if j['id']==claim['job_id'])
        self.assertEqual(job['state'],'cancelled')
        self.assertEqual(self.store.event_by_id(pid,event)['state'],'queued_local')

    def test_project_status_exposes_current_global_switch(self):
        p=self.store.create('状态检查',5,'9:16',1)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
            self.assertTrue(self.store.get(p['id'])['automation_enabled'])
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0'
            self.assertFalse(self.store.get(p['id'])['automation_enabled'])

    def test_switch_refreshes_project_summaries_without_changing_project_state(self):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            projects=[self.store.create(name,5,'9:16',1) for name in ('项目一','项目二')]
            self.store.set_paused(projects[0]['id'],True)
            versions={p['id']:self.store.get(p['id'])['version'] for p in projects}
            set_enabled(self.store,True)
            for p in projects:
                text=(Path(p['path'])/'项目状态.md').read_text()
                self.assertIn('全局自动制作（摘要生成时）：开启',text)
                self.assertIn('摘要生成时间：',text)
                self.assertEqual(self.store.get(p['id'])['version'],versions[p['id']])
            self.assertTrue(self.store.get(projects[0]['id'])['paused'])
            set_enabled(self.store,False)
            for p in projects:self.assertIn('全局自动制作（摘要生成时）：关闭',(Path(p['path'])/'项目状态.md').read_text())

    def test_snapshot_failure_does_not_reverse_switch_and_is_retried(self):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            p=self.store.create('摘要暂不可写',5,'9:16',1)
            with patch.object(self.store,'snapshot',side_effect=OSError('模拟写入失败')):
                self.assertEqual(set_enabled(self.store,True),{'automation_enabled':True})
            self.assertTrue(self.store.get(p['id'])['automation_enabled'])
            self.assertTrue(self.store.get(p['id'])['snapshot_warning'])
            self.store.refresh_snapshot(Path(p['path']))
            self.assertFalse(self.store.get(p['id'])['snapshot_warning'])
            self.assertIn('全局自动制作（摘要生成时）：开启',(Path(p['path'])/'项目状态.md').read_text())

    def test_webhook_dispatch_respects_live_switch_without_duplicate_wakeups(self):
        from unittest.mock import MagicMock
        from video_flow.handoff import run
        first=self.store.create('第一部',5,'9:16',1);p1=first['id']
        v1=self.store.save_draft(p1,'第一版');e1=confirm_legacy(self.store,p1,v1,'one')
        self.store.handoff_state(p1,e1,'delivery_rejected')
        self.store.retry_handoff(p1,e1)
        second=self.store.create('第二部',5,'9:16',1);p2=second['id']
        class Stop:
            calls=0
            def wait(inner,_):
                inner.calls+=1
                if inner.calls==1:return False
                if inner.calls==2:
                    self.assertEqual(self.store.event_by_id(p1,e1)['state'],'pending')
                    set_enabled(self.store,True);return False
                if inner.calls==3:
                    self.assertEqual(self.store.event_by_id(p1,e1)['state'],'accepted')
                    set_enabled(self.store,False)
                    v2=self.store.save_draft(p2,'第二版');confirm_legacy(self.store,p2,v2,'two')
                    self.store.handoff_state(p2,'two','delivery_rejected')
                    self.store.retry_handoff(p2,'two')
                    return False
                return True
        response=MagicMock();response.__enter__.return_value.status=200
        opener=MagicMock();opener.open.return_value=response
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.handoff.settings',return_value=('https://example.test/hook','test-key')), \
             patch('video_flow.handoff.urllib.request.build_opener',return_value=opener):
            run(self.store,Stop())
        opener.open.assert_called_once()
        self.assertEqual(self.store.event_by_id(p1,e1)['state'],'accepted')
        self.assertEqual(self.store.event_by_id(p2,'two')['state'],'pending')
        self.assertFalse(self.store.get(p1)['jobs']);self.assertFalse(self.store.get(p2)['jobs'])

    def test_switch_off_after_delivery_claim_keeps_unsent_event_pending(self):
        from unittest.mock import MagicMock
        from video_flow.handoff import run
        p=self.store.create('关闭竞态',5,'9:16',1);pid=p['id']
        version=self.store.save_draft(pid,'测试');event=confirm_legacy(self.store,pid,version,'confirm')
        self.store.handoff_state(pid,event,'delivery_rejected')
        self.store.retry_handoff(pid,event)
        original=self.store.begin_handoff_delivery
        def claim_then_disable(project_id,event_id):
            result=original(project_id,event_id);set_enabled(self.store,False);return result
        stop=MagicMock();stop.wait.side_effect=[False,True]
        opener=MagicMock()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch.object(self.store,'begin_handoff_delivery',side_effect=claim_then_disable), \
             patch('video_flow.handoff.settings',return_value=('https://example.test/hook','test-key')), \
             patch('video_flow.handoff.urllib.request.build_opener',return_value=opener):
            run(self.store,stop)
        opener.open.assert_not_called()
        self.assertEqual(self.store.event_by_id(pid,event)['state'],'pending')

    def test_preview_notification_waits_for_local_timing_review_and_sends_once(self):
        from unittest.mock import MagicMock
        from video_flow.handoff import deliver_once
        p=self.store.create('预览通知',10,'9:16',1);pid=p['id']
        version=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,version,'handoff')
        initial=self.store.claim_event(pid,'handoff')['job_id'];self.store.update_job(pid,initial,'cancelled')
        segment=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
        self.store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        job=self.store.start_job(pid,{'kind':'edit','request_key':'preview'});self.store.begin_local_job(pid,job,'edit')
        file=Path(p['path'])/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
        asset=self.store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':version,
            'issues':'预览拼接时长 9 秒，项目目标 10 秒，需核对剪辑范围'})
        self.store.finish_preview(pid,job,asset)
        response=MagicMock();response.__enter__.return_value.status=200
        opener=MagicMock();opener.open.return_value=response
        with patch('video_flow.handoff.urllib.request.build_opener',return_value=opener):
            deliver_once(self.store,'https://example.test/hook','fake-key')
            opener.open.assert_not_called()
            claim=self.store.claim_rollback(pid);self.assertIsNotNone(claim)
            deliver_once(self.store,'https://example.test/hook','fake-key')
            opener.open.assert_not_called()
            with self.store.connect(self.store.path_for(pid),True) as db:
                db.execute("UPDATE assets SET state='historical' WHERE id=?",(asset,))
            corrected_job=self.store.start_job(pid,{'kind':'edit','request_key':'corrected'})
            self.store.begin_local_job(pid,corrected_job,'edit')
            corrected_file=Path(p['path'])/'outputs'/'corrected.mp4';corrected_file.write_bytes(b'fixture')
            corrected=self.store.add_asset(pid,{'kind':'preview','path':'outputs/corrected.mp4','script_id':version})
            self.store.finish_preview(pid,corrected_job,corrected)
            deliver_once(self.store,'https://example.test/hook','fake-key')
            opener.open.assert_not_called()
            self.store.update_job(pid,claim['job_id'],'cancelled')
            deliver_once(self.store,'https://example.test/hook','fake-key')
            deliver_once(self.store,'https://example.test/hook','fake-key')
        opener.open.assert_called_once()
        self.assertEqual(len(self.store.events(pid,'preview_ready','accepted')),1)
        self.assertEqual(json.loads(self.store.events(pid,'preview_ready','accepted')[0]['payload'])['asset_id'],corrected)


if __name__=='__main__':unittest.main()
