import unittest
from unittest.mock import patch

import test_art_bind
from video_flow.asset_restore import restore
from video_flow.store import Conflict


class AssetRestoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_art_bind.ArtBindTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups);self.addCleanup(self.fixture.tearDown)
        f=self.fixture
        with patch('video_flow.art_bind._approved',return_value=f.candidate):self.target=f.bind()['asset_id']
        copy=f.path/'assets'/'copy.png';copy.parent.mkdir(exist_ok=True);copy.write_bytes(b'fixture')
        self.copy=copy
        self.source=f.store.add_asset(f.pid,{'kind':'image','path':'assets/copy.png','segment_id':f.seg,
                                              'shot_id':f.shot,'segment_version':2,'script_id':f.script})
        f.image.unlink()

    def call(self,key='restore'):
        f=self.fixture
        return restore(f.store,f.pid,self.target,self.source,2,f.script,key)

    def test_restores_identical_copy_without_creating_or_overwriting_assets(self):
        f=self.fixture;count=len(f.store.get(f.pid)['assets'])
        result=self.call();self.assertEqual(f.image.read_bytes(),b'fixture')
        self.assertEqual(self.call(),result)
        self.assertEqual(len(f.store.get(f.pid)['assets']),count)
        self.assertEqual(len(f.store.events(f.pid,'asset_file_restored','completed')),1)
        with self.assertRaisesRegex(Conflict,'已存在'):self.call('another')

    def test_changed_copy_and_occupied_target_are_never_overwritten(self):
        f=self.fixture;self.copy.write_bytes(b'different')
        with self.assertRaisesRegex(Conflict,'摘要不同'):self.call()
        self.assertFalse(f.image.exists())
        self.copy.write_bytes(b'fixture');f.image.write_bytes(b'user data')
        with self.assertRaisesRegex(Conflict,'已存在'):self.call()
        self.assertEqual(f.image.read_bytes(),b'user data')
        self.assertFalse(f.store.events(f.pid,'asset_file_restored'))

    def test_paused_project_and_changed_segment_version_are_rejected(self):
        f=self.fixture;f.store.set_paused(f.pid,True)
        with self.assertRaisesRegex(Conflict,'暂停'):self.call()
        f.store.set_paused(f.pid,False)
        with self.assertRaisesRegex(Conflict,'版本已变化'):
            restore(f.store,f.pid,self.target,self.source,3,f.script,'wrong-version')
        self.assertFalse(f.image.exists())

    def test_service_endpoint_restores_without_video_generation(self):
        from types import SimpleNamespace
        from video_flow.server import Handler
        f=self.fixture;handler=Handler.__new__(Handler);handler.command='POST'
        handler.path=f'/api/projects/{f.pid}/assets/{self.target}/restore'
        handler.server=SimpleNamespace(store=f.store);handler.check_origin=lambda:None
        handler.body=lambda:{'source_id':self.source,'version':2,'script_id':f.script,'request_key':'http'}
        handler.reply=lambda status,body:(status,body)
        status,result=handler.dispatch()
        self.assertEqual((status,result['state']),(200,'completed'))
        self.assertEqual(f.image.read_bytes(),b'fixture')
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in f.store.get(f.pid)['jobs']))

    def test_interrupted_after_file_write_recovers_record_without_recopy(self):
        import os
        from video_flow.asset_restore import recover
        f=self.fixture;link=os.link
        def link_then_fail(*args,**kwargs):
            link(*args,**kwargs);raise OSError('模拟写后中断')
        with patch('video_flow.asset_restore.os.link',side_effect=link_then_fail):
            with self.assertRaises(OSError):self.call()
        event=f.store.events(f.pid,'asset_file_restored')[0]
        self.assertEqual(event['state'],'pending');self.assertEqual(f.image.read_bytes(),b'fixture')
        self.assertIn('素材恢复待核对',(f.path/'项目状态.md').read_text())
        with patch('video_flow.asset_restore.os.link',side_effect=AssertionError('恢复不得再写')):
            recover(f.store)
        self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'completed')
        self.assertEqual(self.call()['state'],'completed')

    def test_interrupted_before_write_aborts_without_creating_file(self):
        from video_flow.asset_restore import recover
        f=self.fixture
        with patch('video_flow.asset_restore.os.link',side_effect=OSError('模拟写前中断')):
            with self.assertRaises(OSError):self.call()
        event=f.store.events(f.pid,'asset_file_restored')[0];recover(f.store)
        self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'aborted')
        self.assertFalse(f.image.exists())

    def test_interrupted_write_with_changed_file_is_left_for_review(self):
        import os
        from video_flow.asset_restore import recover
        f=self.fixture;link=os.link
        def link_then_fail(*args,**kwargs):
            link(*args,**kwargs);raise OSError('模拟写后中断')
        with patch('video_flow.asset_restore.os.link',side_effect=link_then_fail):
            with self.assertRaises(OSError):self.call()
        event=f.store.events(f.pid,'asset_file_restored')[0];f.image.write_bytes(b'other bytes')
        recover(f.store)
        self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'conflict')
        self.assertEqual(f.image.read_bytes(),b'other bytes')

    def test_interrupted_write_with_changed_binding_is_left_for_review(self):
        import os
        from video_flow.asset_restore import recover
        f=self.fixture;link=os.link
        def link_then_fail(*args,**kwargs):
            link(*args,**kwargs);raise OSError('模拟写后中断')
        with patch('video_flow.asset_restore.os.link',side_effect=link_then_fail):
            with self.assertRaises(OSError):self.call()
        event=f.store.events(f.pid,'asset_file_restored')[0]
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'art_bind',{'asset_record_id':self.target,'asset_sha256':'a'*64},'completed')
        recover(f.store)
        self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'conflict')
        self.assertEqual(f.image.read_bytes(),b'fixture')

    def test_corrected_conflict_is_reconciled_without_recopy_or_stale_diagnostic(self):
        import os
        from video_flow.asset_restore import recover
        f=self.fixture;link=os.link
        def link_then_fail(*args,**kwargs):
            link(*args,**kwargs);raise OSError('模拟写后中断')
        with patch('video_flow.asset_restore.os.link',side_effect=link_then_fail):
            with self.assertRaises(OSError):self.call()
        event=f.store.events(f.pid,'asset_file_restored')[0];f.image.write_bytes(b'other');recover(f.store)
        self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'conflict')
        with f.store.connect(f.path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            diagnostic=f.store.schedule_restore_conflicts(f.pid)[0]
            f.image.write_bytes(b'fixture')
            with patch('video_flow.asset_restore.os.link',side_effect=AssertionError('对账不得复制文件')):
                recover(f.store)
            self.assertEqual(f.store.event_by_id(f.pid,event['id'])['state'],'completed')
            self.assertIsNone(f.store.claim_rollback(f.pid))
            self.assertEqual(f.store.event_by_id(f.pid,diagnostic)['state'],'superseded')
            self.assertEqual(f.store.schedule_restore_conflicts(f.pid),[])

    def test_conflict_queues_one_local_diagnostic_even_after_preview(self):
        import json,os
        f=self.fixture
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            db.execute("UPDATE project SET state='预览完成'")
            conflict=f.store.event(db,'asset_file_restored',{'request':{'asset_id':self.target}},'conflict')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            events=f.store.schedule_restore_conflicts(f.pid)
            self.assertEqual(len(events),1);self.assertEqual(f.store.schedule_restore_conflicts(f.pid),[])
            self.assertIn('素材恢复冲突待排查',(f.path/'项目状态.md').read_text())
            claim=f.store.claim_rollback(f.pid);self.assertEqual(claim['event_id'],events[0])
            payload=json.loads(f.store.event_by_id(f.pid,events[0])['payload'])
            self.assertEqual((payload['restore_id'],payload['asset_ids']),(conflict,[self.target]))
            fake=f.path/'fake-codex';fake.write_text('fixture')
            from video_flow.worker import start
            with patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=f.prod), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',side_effect=OSError('模拟不启动')):
                start(f.store,f.pid,claim['job_id'])
            spec=json.loads((f.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            for text in (conflict,self.target,'保留当前文件','禁止生成'):
                self.assertIn(text,spec['prompt'])
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in f.store.get(f.pid)['jobs']))

    def test_resolved_conflict_is_not_claimed(self):
        import os
        f=self.fixture
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            conflict=f.store.event(db,'asset_file_restored',{'request':{'asset_id':self.target}},'conflict')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            event=f.store.schedule_restore_conflicts(f.pid)[0]
            with f.store.connect(f.path,True) as db:db.execute("UPDATE events SET state='completed' WHERE id=?",(conflict,))
            self.assertIsNone(f.store.claim_rollback(f.pid))
            self.assertEqual(f.store.event_by_id(f.pid,event)['state'],'superseded')


if __name__=='__main__':unittest.main()
