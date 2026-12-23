import hashlib
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from video_flow import engine_review, production_plan, storyboard_write
from video_flow.store import Conflict, Store


class ProductionPlanRecoveryTests(unittest.TestCase):
    def test_recovered_plan_schedules_local_continuation_once(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('恢复后继续',10,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            initial=store.claim_event(pid,'confirm')['job_id'];store.update_job(pid,initial,'cancelled')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
            root=Path(project['path'])/'production';root.mkdir();board=root/'shots.json';board.write_text('{}')
            plan={'brief':'plan'};encoded=json.dumps(plan,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()
            (root/'workflow.json').write_text(json.dumps({'plan':plan}))
            with store.connect(Path(project['path']),True) as db:
                before=store.production_fingerprint(db)
                store.event(db,'production_plan',{'script_id':script,'plan_sha256':hashlib.sha256(encoded).hexdigest(),
                    'workflow_before_sha256':'missing','expected_board_sha256':hashlib.sha256(board.read_bytes()).hexdigest()},'pending','plan-event')
            with patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.object(production_plan.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
                production_plan.recover(store);production_plan.recover(store)
            self.assertEqual(store.event_by_id(pid,'plan-event')['state'],'completed')
            self.assertEqual(len(store.events(pid,'local_continuation','pending')),1)
            with store.connect(Path(project['path'])) as db:self.assertNotEqual(before,store.production_fingerprint(db))
            self.assertEqual(store.claim_rollback(pid)['event_id'],store.events(pid,'local_continuation')[0]['id'])

    def test_recovery_monitor_continues_other_handler_after_read_error(self):
        stop=Mock();stop.wait.side_effect=[False,True]
        with patch.object(storyboard_write,'recover',side_effect=OSError('temporary')), \
             patch.object(production_plan,'recover') as recover_plan, \
             patch.object(engine_review,'recover') as recover_review, \
             patch('video_flow.art_reference.recover_selections') as recover_references, \
             patch('video_flow.art_bind.recover_selections') as recover_frames, \
             patch('video_flow.art_import.recover') as recover_imports:
            store=Mock()
            store.list.side_effect=lambda *,pending:[{'_pending':set(pending)}]
            storyboard_write.monitor(store,stop,0)
        recover_plan.assert_called_once()
        recover_review.assert_called_once()
        recover_references.assert_called_once()
        recover_frames.assert_called_once()
        recover_imports.assert_called_once()

    def test_retry_refuses_changed_workflow_after_spawn_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('计划并发',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            board=root/'shots.json';board.write_text('{}');sha=hashlib.sha256(board.read_bytes()).hexdigest()
            with patch.object(store,'get',return_value={}), \
                 patch.object(production_plan,'project_engine_dir',return_value=root), \
                 patch.object(production_plan,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.object(production_plan.subprocess,'Popen',side_effect=OSError('failed')) as spawn:
                with self.assertRaisesRegex(Conflict,'未启动'):
                    production_plan.apply(store,project['id'],'script',{'brief':'example'},sha,'same')
                (root/'workflow.json').write_text('{"plan":"changed"}')
                with self.assertRaisesRegex(Conflict,'制作计划已变化'):
                    production_plan.apply(store,project['id'],'script',{'brief':'example'},sha,'same')
                self.assertEqual(spawn.call_count,1)

    def test_repeated_spawn_failure_for_same_request_is_bounded(self):
        for module in (production_plan,engine_review):
            with self.subTest(module=module.__name__),tempfile.TemporaryDirectory() as directory:
                store=Store(directory);project=store.create('启动失败',10,'9:16',1)
                root=Path(project['path'])/'production';root.mkdir()
                board=root/'shots.json';board.write_text('{}');sha=hashlib.sha256(board.read_bytes()).hexdigest()
                args=(store,project['id'],'script',{'brief':'example'},sha,'same') if module is production_plan else (
                    store,project['id'],'script','script','证据','same',{'stage':'script','verdict':'pass','reviewer':'codex'})
                with patch.object(store,'get',return_value={}), \
                     patch.object(module,'project_engine_dir',return_value=root), \
                     patch.object(module,'engine_lock',side_effect=lambda _:nullcontext()), \
                     patch.object(module,'source',return_value=(root,None,None,None)), \
                     patch.object(module.subprocess,'Popen',side_effect=OSError('failed')) as spawn:
                    with self.assertRaisesRegex(Conflict,'未启动'):module.apply(*args)
                    with self.assertRaisesRegex(Conflict,'已重试一次'):module.apply(*args)
                    with self.assertRaises(Conflict):module.apply(*args)
                    self.assertEqual(spawn.call_count,2)

    def test_new_request_id_cannot_bypass_not_started_retry(self):
        for module in (production_plan,engine_review):
            with self.subTest(module=module.__name__),tempfile.TemporaryDirectory() as directory:
                store=Store(directory);project=store.create('请求去重',10,'9:16',1)
                root=Path(project['path'])/'production';root.mkdir()
                board=root/'shots.json';board.write_text('{}');sha=hashlib.sha256(board.read_bytes()).hexdigest()
                def call(key):
                    if module is production_plan:return module.apply(store,project['id'],'script',{'brief':'example'},sha,key)
                    return module.apply(store,project['id'],'script','script','证据',key,{'stage':'script','verdict':'pass','reviewer':'codex'})
                process=Mock(args=['python'],returncode=0);process.communicate.return_value=('ok','')
                with patch.object(store,'get',return_value={}), \
                     patch.object(module,'project_engine_dir',return_value=root), \
                     patch.object(module,'engine_lock',side_effect=lambda _:nullcontext()), \
                     patch.object(module,'source',return_value=(root,None,None,None)), \
                     patch.object(module.subprocess,'Popen',side_effect=[OSError('failed'),process]) as spawn:
                    with self.assertRaisesRegex(Conflict,'未启动'):call('original')
                    with self.assertRaisesRegex(Conflict,'原请求 ID'):call('new')
                    self.assertEqual(spawn.call_count,1)
                    self.assertEqual(call('original')['state'],'completed')
                    self.assertEqual(spawn.call_count,2)

    @unittest.skipUnless((production_plan.ENGINE/'skills/nc-drama/scripts/workflow.py').is_file(),'需要本机短剧引擎')
    def test_real_engine_writes_valid_plan(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('真实引擎有效计划',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            (root/'project.json').write_text('{}');(root/'provider.json').write_text('{}')
            (root/'script.md').write_text('剧本');(root/'source.md').write_text('需求')
            board=root/'shots.json';board.write_text('{"shots":[{"id":"S001"}]}')
            sha=hashlib.sha256(board.read_bytes()).hexdigest()
            plan={'brief':{'format':'短剧','audience':'观众','promise':'反转','dramatic_engine':'冲突',
                           'review_route':'逐镜检查','must_have':['对白'],'forbidden':['旁白']},
                  'pilot_shots':['S001'],'pilot_reason':'检查对白','batches':[],'handoffs':[]}
            with patch.object(store,'get',return_value={}), \
                 patch.object(production_plan,'project_engine_dir',return_value=root), \
                 patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.dict('os.environ',{'PYTHONDONTWRITEBYTECODE':'1'}):
                result=production_plan.apply(store,project['id'],'script',plan,sha,'valid-plan')
                self.assertEqual(production_plan.apply(store,project['id'],'script',plan,sha,'valid-plan'),result)
            self.assertEqual(result['state'],'completed')
            self.assertEqual(json.loads((root/'workflow.json').read_text())['plan'],plan)
            self.assertEqual(len(store.events(project['id'],'production_plan')),1)
            # Simulate the process writing successfully before its receipt was saved.
            with store.connect(Path(project['path']),True) as db:
                db.execute("UPDATE events SET state='pending' WHERE id=?",(result['id'],))
            with patch.object(production_plan,'source',return_value=(root,None,None,None)):
                production_plan.recover(store)
            self.assertEqual(store.event_by_id(project['id'],result['id'])['state'],'completed')
            # A matching plan with an expired engine binding is not enough.
            with store.connect(Path(project['path']),True) as db:
                db.execute("UPDATE events SET state='pending' WHERE id=?",(result['id'],))
            (root/'provider.json').write_text('{"changed":true}')
            with patch.object(production_plan,'source',return_value=(root,None,None,None)):
                production_plan.recover(store)
            self.assertEqual(store.event_by_id(project['id'],result['id'])['state'],'pending')
            # A different plan must never be mistaken for the interrupted result.
            state=json.loads((root/'workflow.json').read_text());state['plan']['pilot_reason']='changed'
            (root/'workflow.json').write_text(json.dumps(state,ensure_ascii=False))
            with patch.object(production_plan,'source',return_value=(root,None,None,None)):
                production_plan.recover(store)
            self.assertEqual(store.event_by_id(project['id'],result['id'])['state'],'pending')

    @unittest.skipUnless((production_plan.ENGINE/'skills/nc-drama/scripts/workflow.py').is_file(),'需要本机短剧引擎')
    def test_real_engine_rejects_invalid_plan_without_writing_workflow(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('真实引擎无效计划',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            (root/'project.json').write_text('{}');board=root/'shots.json';board.write_text('{"shots":[]}')
            sha=hashlib.sha256(board.read_bytes()).hexdigest()
            with patch.object(store,'get',return_value={}), \
                 patch.object(production_plan,'project_engine_dir',return_value=root), \
                 patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.dict('os.environ',{'PYTHONDONTWRITEBYTECODE':'1'}):
                with self.assertRaisesRegex(Conflict,'制作计划未完成'):
                    production_plan.apply(store,project['id'],'script',{'brief':'invalid'},sha,'invalid-plan')
            self.assertEqual(store.events(project['id'],'production_plan')[0]['state'],'conflict')
            self.assertFalse((root/'workflow.json').exists())

    def test_review_spawn_failure_can_retry_but_timeout_cannot(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('审查恢复',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            report={'stage':'script','verdict':'pass','reviewer':'codex'}
            process=Mock(args=['python'],returncode=0);process.communicate.return_value=('ok','')
            with patch.object(store,'get',return_value={}), \
                 patch.object(engine_review,'project_engine_dir',return_value=root), \
                 patch.object(engine_review,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch.object(engine_review.subprocess,'Popen',side_effect=[OSError('failed'),process]) as spawn:
                with self.assertRaisesRegex(Conflict,'未启动'):
                    engine_review.apply(store,project['id'],'script','script','实际核对','same',report)
                self.assertEqual(store.events(project['id'],'engine_review')[0]['state'],'not_started')
                self.assertEqual(engine_review.apply(store,project['id'],'script','script','实际核对','same',report)['state'],'completed')
                self.assertEqual(spawn.call_count,2)
            timed=Mock(args=['python'],returncode=-9)
            timed.communicate.side_effect=[subprocess.TimeoutExpired('python',30),('','')]
            with patch.object(store,'get',return_value={}), \
                 patch.object(engine_review,'project_engine_dir',return_value=root), \
                 patch.object(engine_review,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch.object(engine_review.subprocess,'Popen',return_value=timed) as spawn:
                with self.assertRaisesRegex(Conflict,'结果不明'):
                    engine_review.apply(store,project['id'],'script','script','其他核对','timeout',report)
                with self.assertRaisesRegex(Conflict,'不能重复写入'):
                    engine_review.apply(store,project['id'],'script','script','其他核对','timeout',report)
                self.assertEqual(spawn.call_count,1)

    def test_review_recovery_note_does_not_store_known_key(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('审查密钥脱敏',10,'9:16',1);root=Path(project['path'])/'production';root.mkdir()
            report={'stage':'script','verdict':'pass','reviewer':'codex'};secret='test-api-key-12345678'
            with patch.object(store,'get',return_value={}),patch.object(engine_review,'project_engine_dir',return_value=root), \
                 patch.object(engine_review,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret}), \
                 patch.object(engine_review.subprocess,'Popen',side_effect=OSError('failed')):
                with self.assertRaises(Conflict):engine_review.apply(store,project['id'],'script','script','依据 '+secret,'sensitive',report)
            payload=store.events(project['id'],'engine_review')[0]['payload']
            self.assertNotIn(secret,payload);self.assertNotIn('recovery_note',json.loads(payload))

    def test_review_retry_does_not_overwrite_changed_review_files(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('审查文件变化',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            report={'stage':'script','verdict':'pass','reviewer':'codex'}
            with patch.object(store,'get',return_value={}), \
                 patch.object(engine_review,'project_engine_dir',return_value=root), \
                 patch.object(engine_review,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch.object(engine_review.subprocess,'Popen',side_effect=OSError('failed')) as spawn:
                with self.assertRaisesRegex(Conflict,'未启动'):
                    engine_review.apply(store,project['id'],'script','script','依据','same',report)
                (root/'creative-reviews.json').write_text('{"history": []}')
                with self.assertRaisesRegex(Conflict,'审查文件已变化'):
                    engine_review.apply(store,project['id'],'script','script','依据','same',report)
                self.assertEqual(spawn.call_count,1)

    def test_review_recovery_requires_both_exact_files_and_current_engine_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('审查恢复对账',10,'9:16',1);pid=project['id']
            root=Path(project['path'])/'production';root.mkdir()
            report={'stage':'script','verdict':'pass','reviewer':'codex','findings':[]}
            payload={'stage':'script','script_id':'v','report_sha256':engine_review._json_digest(report),
                     'note_sha256':hashlib.sha256('依据'.encode()).hexdigest(),
                     'review_files_before':{'creative-reviews.json':'missing','reviews.json':'missing'}}
            with store.connect(Path(project['path']),True) as db:store.event(db,'engine_review',payload,'pending','review')
            (root/'creative-reviews.json').write_text(json.dumps({'history':[dict(report,at='now')]}))
            with patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch.object(engine_review.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as check:
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'pending')
                (root/'reviews.json').write_text(json.dumps({'stages':{'script':{'status':'pass','reviewer':'codex','findings':[],'note':'错误'}}}))
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'pending')
                (root/'reviews.json').write_text(json.dumps({'stages':{'script':{'status':'pass','reviewer':'codex','findings':[],'note':'依据'}}}))
                check.return_value=SimpleNamespace(returncode=1)
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'pending')
                check.return_value=SimpleNamespace(returncode=0)
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'completed')

    def test_verified_assessment_completes_missing_review_once(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('单侧审查恢复',10,'9:16',1);pid=project['id']
            root=Path(project['path'])/'production';root.mkdir();reviews=root/'reviews.json'
            reviews.write_text(json.dumps({'stages':{},'history':[]}));before=hashlib.sha256(reviews.read_bytes()).hexdigest()
            report={'stage':'script','verdict':'pass','reviewer':'codex','findings':[]}
            (root/'creative-reviews.json').write_text(json.dumps({'history':[dict(report,at='now')]}))
            payload={'stage':'script','script_id':'v','report_sha256':engine_review._json_digest(report),
                     'note_sha256':hashlib.sha256('依据'.encode()).hexdigest(),'recovery_note':'依据',
                     'review_files_before':{'creative-reviews.json':'missing','reviews.json':before}}
            with store.connect(Path(project['path']),True) as db:store.event(db,'engine_review',payload,'pending','review')
            def run(command,**kwargs):
                if kwargs.get('input'):
                    self.assertIn('assessment_status',command[2])
                    self.assertEqual(json.loads(kwargs['input'])['note'],'依据')
                    reviews.write_text(json.dumps({'stages':{'script':{'status':'pass','reviewer':'codex','findings':[],'note':'依据'}}}))
                return SimpleNamespace(returncode=0)
            with patch.object(engine_review,'source',return_value=(root,None,None,None)),patch.object(engine_review.subprocess,'run',side_effect=run) as invoke:
                engine_review.recover(store)
                event=store.event_by_id(pid,'review');self.assertEqual(event['state'],'pending')
                self.assertTrue(json.loads(event['payload'])['record_repair_attempted'])
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'completed')
                self.assertEqual(invoke.call_count,2)

    def test_missing_review_repair_is_not_repeated_after_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('单侧审查失败',10,'9:16',1);pid=project['id']
            root=Path(project['path'])/'production';root.mkdir();reviews=root/'reviews.json';reviews.write_text('{}')
            report={'stage':'script','verdict':'pass','reviewer':'codex','findings':[]}
            (root/'creative-reviews.json').write_text(json.dumps({'history':[dict(report,at='now')]}))
            payload={'stage':'script','script_id':'v','report_sha256':engine_review._json_digest(report),
                     'note_sha256':hashlib.sha256('依据'.encode()).hexdigest(),'recovery_note':'依据',
                     'review_files_before':{'creative-reviews.json':'missing','reviews.json':hashlib.sha256(reviews.read_bytes()).hexdigest()}}
            with store.connect(Path(project['path']),True) as db:store.event(db,'engine_review',payload,'pending','review')
            with patch.object(engine_review,'source',return_value=(root,None,None,None)),patch.object(engine_review.subprocess,'run',return_value=SimpleNamespace(returncode=1)) as invoke:
                engine_review.recover(store);engine_review.recover(store)
                self.assertEqual(invoke.call_count,1)
                self.assertEqual(store.event_by_id(pid,'review')['state'],'pending')

    def test_missing_review_repair_rejects_altered_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('审查依据变更',10,'9:16',1);pid=project['id']
            root=Path(project['path'])/'production';root.mkdir();reviews=root/'reviews.json';reviews.write_text('{}')
            report={'stage':'script','verdict':'pass','reviewer':'codex','findings':[]}
            (root/'creative-reviews.json').write_text(json.dumps({'history':[dict(report,at='now')]}))
            payload={'stage':'script','script_id':'v','report_sha256':engine_review._json_digest(report),
                     'note_sha256':hashlib.sha256('原依据'.encode()).hexdigest(),'recovery_note':'不同依据',
                     'review_files_before':{'creative-reviews.json':'missing','reviews.json':hashlib.sha256(reviews.read_bytes()).hexdigest()}}
            with store.connect(Path(project['path']),True) as db:store.event(db,'engine_review',payload,'pending','review')
            with patch.object(engine_review,'source',return_value=(root,None,None,None)),patch.object(engine_review.subprocess,'run') as invoke:
                engine_review.recover(store)
                invoke.assert_not_called()
                self.assertEqual(store.event_by_id(pid,'review')['state'],'pending')

    def test_scoped_review_recovery_respects_segment_version_and_shot_order(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);project=store.create('范围审查',10,'9:16',1);pid=project['id'];path=Path(project['path'])
            root=path/'production';root.mkdir()
            script=store.save_draft(pid,'隔离测试');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
            with store.connect(path,True) as db:
                db.execute("UPDATE segments SET stage='首帧',script_id=? WHERE id=?",(script,segment))
                version=db.execute('SELECT version FROM segments WHERE id=?',(segment,)).fetchone()['version']
                payload={'stage':'art','script_id':script,'segment_id':segment,'segment_script_id':script,'version':version,
                         'shots':['S001'],'note_sha256':hashlib.sha256('依据'.encode()).hexdigest(),
                         'review_files_before':{'reviews.json':'missing'}}
                store.event(db,'engine_review',payload,'pending','scoped')
            review={'stage':'art','shots':['S001'],'status':'pass','reviewer':'codex','findings':[],'note':'依据'}
            (root/'reviews.json').write_text(json.dumps({'scoped_stages':{'art:S001':review}}))
            with patch.object(engine_review,'source',return_value=(root,None,None,None)), \
                 patch.object(store,'completed_frame_review_problem',return_value=None), \
                 patch.object(engine_review.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
                with store.connect(path,True) as db:db.execute('UPDATE segments SET version=version+1 WHERE id=?',(segment,))
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'scoped')['state'],'pending')
                with store.connect(path,True) as db:db.execute('UPDATE segments SET version=? WHERE id=?',(version,segment))
                engine_review.recover(store)
                self.assertEqual(store.event_by_id(pid,'scoped')['state'],'completed')

    def test_spawn_failure_can_retry_same_request_but_timeout_cannot(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory)
            project=store.create('制作计划',10,'9:16',1)
            root=Path(project['path'])/'production';root.mkdir()
            board=root/'shots.json';board.write_text('{}')
            sha=hashlib.sha256(board.read_bytes()).hexdigest()
            process=Mock(args=['python'],returncode=0)
            process.communicate.return_value=('ok','')
            with patch.object(store,'get',return_value={}), \
                 patch.object(production_plan,'project_engine_dir',return_value=root), \
                 patch.object(production_plan,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.object(production_plan.subprocess,'Popen',side_effect=[OSError('failed'),process]) as spawn:
                with self.assertRaisesRegex(Conflict,'未启动'):
                    production_plan.apply(store,project['id'],'script',{'brief':'example'},sha,'same')
                self.assertEqual(store.events(project['id'],'production_plan')[0]['state'],'not_started')
                result=production_plan.apply(store,project['id'],'script',{'brief':'example'},sha,'same')
                self.assertEqual(result['state'],'completed')
                self.assertEqual(spawn.call_count,2)
            timed=Mock(args=['python'],returncode=-9)
            timed.communicate.side_effect=[subprocess.TimeoutExpired('python',30),('','')]
            with patch.object(store,'get',return_value={}), \
                 patch.object(production_plan,'project_engine_dir',return_value=root), \
                 patch.object(production_plan,'engine_lock',side_effect=lambda _:nullcontext()), \
                 patch.object(production_plan,'source',return_value=(root,None,None,None)), \
                 patch.object(production_plan.subprocess,'Popen',return_value=timed) as spawn:
                with self.assertRaisesRegex(Conflict,'结果不明'):
                    production_plan.apply(store,project['id'],'script',{'brief':'other'},sha,'timeout')
                with self.assertRaisesRegex(Conflict,'不能重复写入'):
                    production_plan.apply(store,project['id'],'script',{'brief':'other'},sha,'timeout')
                self.assertEqual(spawn.call_count,1)
                self.assertEqual([e['state'] for e in store.events(project['id'],'production_plan')].count('pending'),1)


if __name__=='__main__':unittest.main()
