"""Offline repair authorization and duplicate suppression. No real service, model or media."""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_art_bind
from video_flow import cli, ipc
from video_flow.server import Handler
from video_flow.store import Conflict


class StageRepairTests(unittest.TestCase):
    def setUp(self):
        ctx=ExitStack()
        self.addCleanup(ctx.close)
        tmp=Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        ctx.enter_context(patch('video_flow.worker.ROOT',tmp))
        ctx.enter_context(patch('video_flow.settings.ROOT',tmp))
        ctx.enter_context(patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}))
        ctx.enter_context(patch('subprocess.Popen',side_effect=AssertionError('no programs')))
        self.c=c=test_art_bind.ArtBindTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.addCleanup(c.tearDown)
        with c.store.connect(c.path,True) as db:
            c.store.event(db,'local_continuation',dict(project_id=c.pid,script_id=c.script,
                reason='用户恢复项目',segment_ids=[c.seg]),'pending','local-test')
        self.job=c.store.claim_rollback(c.pid)['job_id']
        c.store.begin_codex_launch(c.pid,self.job,contract=dict(run_id=c.script,job_id=self.job,script_id=c.script))
        self.data=dict(job_id=self.job,project_script_id=c.script,script_id=c.script,version=2,
                       stage='分镜',reason='S001 动作与审核版本不符，需重新检查接切')
        self.handler=h=Handler.__new__(Handler)
        h.command='POST'
        h.path=f'/api/projects/{c.pid}/segments/{c.seg}/repair-stage'
        h.server=SimpleNamespace(store=c.store)
        h.check_origin=lambda:None
        h.reply=lambda status,body:(status,body)

    def post(self,**change):
        self.handler.body=lambda:{**self.data,**change}
        return self.handler.dispatch()

    def stale(self):
        board=json.loads(self.c.file.read_text())
        board['shots'][0]['action']='突然离场'
        self.c.file.write_text(json.dumps(board))

    def video(self):
        c=self.c
        with patch('video_flow.art_bind._approved',return_value=c.candidate):c.bind()
        c.store.review(c.pid,c.seg,'首帧','pass','原始测试记录',None,2,c.script)
        c.store.set_stage(c.pid,c.seg,'视频',2,require_engine=True)
        self.data.update(version=3,stage='首帧',reason='S001 首帧文件内容被替换，需要复核')

    def test_repair_reuses_transaction_no_requeue_or_retake(self):
        self.stale()
        status,result=self.post()
        self.assertEqual((status,result['version'],result['stage']),(200,3,'分镜'))
        self.assertEqual(self.post(),(status,result))
        c=self.c
        records=c.store.events(c.pid,'stage_repair','recorded')
        self.assertEqual(len(records),1)
        self.assertIn('分镜',json.loads(records[0]['payload'])['evidence'])
        self.assertFalse(c.store.events(c.pid,'rollback_requested'))
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))
        self.assertEqual([(j['kind'],j['state']) for j in c.store.get(c.pid)['jobs']],[('codex','running')])

    def test_user_request_cannot_be_superseded_by_worker(self):
        self.stale()
        c=self.c
        with c.store.connect(c.path,True) as db:
            c.store.event(db,'rollback_requested',dict(segment_id=c.seg,target='首帧',version=2,note='用户意见'),'pending')
        with self.assertRaisesRegex(Conflict,'用户回退'):self.post()
        self.assertEqual(len(c.store.events(c.pid,'rollback_requested','pending')),1)
        self.assertFalse(c.store.events(c.pid,'stage_repair'))

    def test_verified_image_does_not_allow_rollback_but_real_change_does(self):
        self.video()
        with self.assertRaisesRegex(Conflict,'阻断'):self.post()
        self.c.image.write_bytes(b'changed')
        status,result=self.post()
        self.assertEqual((status,result['stage'],result['version']),(200,'首帧',4))
        self.assertFalse(self.c.store.events(self.c.pid,'video_dispatch'))

    def test_confirm_wrong_scope_old_version_unknown_job_and_inactive_owner_rejected(self):
        self.stale()
        for changes in (dict(confirm=False),dict(confirm=True),dict(stage='剧本'),dict(stage='视频'),
                        dict(version=True),dict(version=1),dict(project_script_id='old'),
                        dict(script_id='other'),dict(job_id='other'),dict(reason='')):
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.post(**changes)
        self.c.store.update_job(self.c.pid,self.job,'cancelled')
        with self.assertRaises(Conflict):self.post()
        self.assertFalse(self.c.store.events(self.c.pid,'stage_repair'))

    def test_all_inflight_and_unknown_videos_require_the_dashboard(self):
        self.video()
        c=self.c
        video=c.store.start_job(c.pid,dict(kind='video',segment_id=c.seg,shot_id=c.shot,request_key='active'))
        c.image.write_bytes(b'changed')
        for state in ('submitting','submitted','running','unknown'):
            with c.store.connect(c.path,True) as db:
                db.execute("UPDATE jobs SET state=? WHERE id=?",(state,video))
            with self.subTest(state=state),self.assertRaisesRegex(Conflict,'确认'):self.post()
        self.assertFalse(c.store.events(c.pid,'stage_repair'))
        self.assertEqual(c.store.get(c.pid)['segments'][0]['version'],3)

    def test_paused_hold_automation_disabled_and_terminal_are_not_bypassed(self):
        c=self.c
        self.stale()
        guard=c.prod/'workflow.json'
        guard.write_text('{"hold":true}')
        with self.assertRaises(Conflict):self.post()
        guard.write_text('{}')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}),self.assertRaises(Conflict):self.post()
        with c.store.connect(c.path,True) as db:db.execute('UPDATE project SET paused=1')
        with self.assertRaises(Conflict):self.post()
        with c.store.connect(c.path,True) as db:
            db.execute('UPDATE project SET paused=0')
            c.store.event(db,'run_outcome',{},'completed','single-run-terminal')
        with self.assertRaises(Conflict):self.post()
        self.assertFalse(c.store.events(c.pid,'stage_repair'))

    def test_only_scoped_cli_route_is_admitted(self):
        c=self.c
        with patch.object(sys,'argv',['cli','repair-stage',c.pid,c.seg,'--job',self.job,'--stage','分镜',
                          '--project-script-id',c.script,'--script-id',c.script,'--version','2','--reason',self.data['reason']]),              patch.object(cli,'call',return_value={}) as send,patch('sys.stdout',io.StringIO()):
            cli.main()
        self.assertEqual(send.call_args.args[:2],(self.handler.path[4:],self.data))
        self.assertTrue(ipc._production_write_allowed('segments/s/repair-stage'))
        self.assertFalse(ipc._production_write_allowed('segments/s/rollback'))
