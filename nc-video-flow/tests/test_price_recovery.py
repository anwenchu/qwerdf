"""Legacy pricing state is history only and cannot authorize new work."""
import json
import tempfile
import unittest

from test_store import to_video
from video_flow.store import Conflict, Store


class LegacyWaitTests(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        s=self.store=Store(root.name)
        self.pid=pid=s.create('旧项目',10,'9:16')['id']
        self.script=s.save_draft(pid,'剧本')
        s.confirm_script(pid,self.script,'handoff')
        self.seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.shot=s.add_shot(pid,self.seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.path=s.path_for(pid)

    def test_restart_retires_pending_waits_without_creating_work_or_erasing_history(self):
        s,p=self.store,self.pid
        with s.connect(self.path,True) as db:
            db.execute("UPDATE project SET budget='7.5',paused=1")
            db.execute("UPDATE segments SET status='blocked',issue='视频价格待核实，其他工作可继续'")
            db.execute("UPDATE events SET state='claimed' WHERE id='handoff'")
            payload={'script_id':self.script,'shot_id':self.shot,'request':{'retry_of':'prior','amount':'1.00'}}
            for kind,state in [('price_waiting','pending'),('budget_blocked','delivery_rejected'),
                               ('budget_waiting','retry_ready'),('budget_sync_pending','pending')]:
                s.event(db,kind,payload,state,kind)
            s.event(db,'budget_waiting',payload,'completed','history')
            s.event(db,'local_continuation',dict(payload,reason='视频价格已恢复'),'pending','resume')
        s.recover_after_restart()
        s.recover_after_restart()
        for event in ('budget_waiting','price_waiting','budget_blocked','budget_sync_pending','resume'):
            self.assertEqual(s.event_by_id(p,event)['state'],'superseded')
        self.assertEqual(s.event_by_id(p,'history')['state'],'completed')
        self.assertEqual(json.loads(s.event_by_id(p,'history')['payload']),payload)
        with s.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT budget FROM project').fetchone()[0],'7.5')
        board=s.get(p)
        self.assertTrue(board['paused'])
        self.assertFalse(board['segments'][0]['issue'])
        self.assertFalse(board['jobs'])
        self.assertFalse(s.events(p,'local_continuation','pending'))
        self.assertFalse(s.events(p,'video_dispatch'))

    def test_restart_preserves_real_block_and_prior_video(self):
        s,p=self.store,self.pid
        (self.path/'assets'/'old.mp4').write_bytes(b'fixture')
        asset=s.add_asset(p,dict(kind='video',path='assets/old.mp4',shot_id=self.shot,segment_id=self.seg,
                                 segment_version=1,script_id=self.script))
        with s.connect(self.path,True) as db:
            db.execute("UPDATE segments SET status='blocked',issue='首帧复审未通过'")
            s.event(db,'price_waiting',{'shot_id':self.shot},'pending')
        s.recover_after_restart()
        board=s.get(p)
        self.assertEqual(board['segments'][0]['status'],'blocked')
        self.assertEqual(board['segments'][0]['issue'],'首帧复审未通过')
        self.assertEqual(board['assets'][0]['id'],asset)
        with self.assertRaisesRegex(Conflict,'已有视频任务或素材'):
            s.start_job(p,dict(kind='video',segment_id=self.seg,shot_id=self.shot,request_key='duplicate'))

    def test_old_price_only_confirmation_is_not_a_fresh_submission_permit(self):
        s,p=self.store,self.pid
        version=to_video(s,p,self.seg)
        intent=dict(source='board',previous_job=None,retry_of='asset:old',amount='1.00',issue_key='hands',
                    shot_id=self.shot,script_id=self.script,segment_version=version,plan_id='a'*64)
        detail=json.dumps({'pricing':{'amount':'1.00'},'retry_confirmation':intent})
        with s.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,segment_id,shot_id,script_id,segment_version,issue_key,
                          automatic,cost,detail,created,updated) VALUES
                          ('old','video_retake','queued',?,?,?,?,'hands',0,'1.00',?,'t','t')""",
                       (self.seg,self.shot,self.script,version,detail))
        with self.assertRaisesRegex(Conflict,'重新确认'):
            s.begin_video_submission(p,'old',require_storyboard=False)
        self.assertFalse(s.events(p,'video_submitting'))
        self.assertEqual(s.job_status(p,'old')['state'],'queued')

    def test_stale_wait_id_cannot_bypass_new_confirmation(self):
        s,p=self.store,self.pid
        with self.assertRaisesRegex(Conflict,'重新确认'):
            s.start_job(p,dict(kind='video',segment_id=self.seg,shot_id=self.shot,request_key='resumed',
                               retry_wait_id='old-wait'))
        self.assertFalse(s.get(p)['jobs'])
