"""A paid retry follows the original problem, never a moving segment version."""
import json
import os
import unittest
from unittest.mock import patch

import test_payment_intent as fixtures
from test_store import to_video
from video_flow import payment, retake, video_dispatch
from video_flow.store import Conflict


class RetakePolicyTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.IntentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store, self.pid, path, self.engine, (self.job,) = fixtures.setup(fixture.root)
        self.clip = path/'assets'/'old.mp4'
        self.clip.write_bytes(b'text fixture')
        source = {k:self.job[k] for k in ('shot_id','segment_id','segment_version','script_id')}
        self.aid = self.store.add_asset(self.pid, dict(source, kind='video', path='assets/old.mp4'))
        self.route = 'assets/'+self.aid+'/retake'
        scope = fixture.scope
        scope.enter_context(fixtures.owned_service(self.store))
        self.offline = scope.enter_context(fixtures.offline_engine(self.store,self.pid))
        self.decode = scope.enter_context(patch.object(payment,'_decodable',return_value=True))

    def plan(self):
        return fixtures.action(self.store,self.pid,self.route+'-plan',None,worker=False)[1]

    def confirm(self, plan):
        payload = dict(request_key='manual',plan_id=plan['plan_id'])
        return fixtures.action(self.store,self.pid,self.route,payload,worker=False)

    def advance_again(self):
        with patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='0'):
            self.store.rollback(self.pid,self.job['segment_id'],'分镜',self.job['segment_version'],'同一问题')
            to_video(self.store,self.pid,self.job['segment_id'],strict=True)

    def test_old_counts_follow_the_shot_even_when_stage_version_changes(self):
        old = 'user-'+self.job['shot_id']+'-v3'
        attempts = [dict(id='T'+str(i),shot_id='S001',auto_issue=old,status='failed') for i in range(2)]
        (self.engine/'tasks.json').write_text(json.dumps({'takes':attempts}))
        with self.assertRaisesRegex(Conflict,'两次'):
            self.plan()
        self.advance_again()
        with self.assertRaisesRegex(Conflict,'两次'):
            self.plan()
        self.assertEqual(self.offline['provider_stub_calls'],0)

    def test_same_problem_keeps_count_but_version_changes_still_need_new_confirmation(self):
        before = self.plan()
        self.advance_again()
        after = self.plan()
        self.assertEqual(after['issue_key'], before['issue_key'])
        self.assertNotEqual(after['plan_id'], before['plan_id'])
        with self.assertRaisesRegex(Conflict,'重新确认'):
            self.confirm(before)

    def test_legacy_manual_and_asset_retries_share_the_default_problem(self):
        key = 'user-'+self.job['shot_id']+'-v1'
        attempts = [dict(id='T'+str(i),shot_id='S001',auto_issue=issue,status='failed')
                    for i,issue in enumerate((key,'manual-j'+'1'*32))]
        (self.engine/'tasks.json').write_text(json.dumps({'takes':attempts}))
        with self.assertRaisesRegex(Conflict,'两次'):
            self.plan()

    def test_asset_inherits_its_source_problem_and_preserves_distinct_named_problems(self):
        s,p = self.store,self.pid
        with s.connect(s.path_for(p),True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,shot_id,segment_id,issue_key,engine_take,
                acceptance,created,updated) VALUES ('source','video_retake','completed',?,?,
                'bad-hands','T1','accepted','t','t')""",(self.job['shot_id'],self.job['segment_id']))
            s.event(db,'video_download_verified',{'asset_id':self.aid,'job_id':'source'},
                    'recorded','video-download-source')
        attempts = [dict(id='T1',shot_id='S001',auto_issue='bad-hands',status='downloaded'),
                    dict(id='T2',shot_id='S001',auto_issue='lip-sync',status='failed')]
        file = self.engine/'tasks.json'
        file.write_text(json.dumps({'takes':attempts}))
        self.assertEqual(self.plan()['issue_key'],'bad-hands')
        attempts[1]['auto_issue']='bad-hands'
        file.write_text(json.dumps({'takes':attempts}))
        with self.assertRaisesRegex(Conflict,'两次'):
            self.plan()

    def test_planning_needs_no_full_board_and_rechecks_changed_bytes(self):
        with patch.object(self.store,'get',side_effect=AssertionError('no board projection')):
            original = self.plan()
            self.assertEqual(self.plan(), original)
            self.assertEqual(self.decode.call_count,1)
            self.clip.write_bytes(b'new_ fixture')
            self.assertNotEqual(self.plan()['plan_id'],original['plan_id'])
            self.assertEqual(self.decode.call_count,2)

    def test_unchanged_source_decodes_once_but_both_authority_checks_read_the_file(self):
        opened = []
        original = type(self.clip).open
        def observed(path,*args,**kwargs):
            if path == self.clip and args and args[0]=='rb':
                opened.append(path)
            return original(path,*args,**kwargs)
        with patch.object(type(self.clip),'open',observed):
            self.assertEqual(self.confirm(self.plan())[0],202)
            work = video_dispatch.claim(self.store,self.pid)
            self.assertEqual(len(opened),1)
            video_dispatch._run(self.store,self.pid,work)
        self.assertEqual(len(opened),3)
        self.assertEqual(self.decode.call_count,1)
        self.assertEqual(self.offline['provider_stub_calls'],1)

    def _tamper(self, entry):
        # Force the metadata fast path to miss an actual replacement. Each authority must
        # still reject the bytes even when all prior checks and filesystem stamps agree.
        original=getattr(payment,entry)
        def replace(*args,**kwargs):
            self.clip.write_bytes(b'new_ fixture')
            return original(*args,**kwargs)
        with patch.object(retake,'_stamp',return_value=retake._stamp(self.clip)):
            self.confirm(self.plan())
            work=video_dispatch.claim(self.store,self.pid)
            with patch.object(payment,entry,side_effect=replace) as invoked:
                video_dispatch._run(self.store,self.pid,work)
            invoked.assert_called_once()
        self.assertEqual(self.offline['provider_stub_calls'],0)

    def test_signing_rechecks_bytes(self):
        self._tamper('authorize')
        self.assertFalse(self.store.events(self.pid,'video_authorization'))

    def test_final_engine_gate_rechecks_bytes(self):
        self._tamper('verify_final')
        self.assertEqual(len(self.store.events(self.pid,'video_authorization')),1)

    def test_confirmation_binds_current_spec_without_price(self):
        plan = self.plan()
        self.assertEqual(plan['spec'],{k:plan[k] for k in ('model','resolution','duration','image_count')})
        self.assertTrue({'pricing','price','amount'}.isdisjoint(plan))
        self.confirm(plan)
        with self.store.connect(self.store.path_for(self.pid)) as db:
            row=db.execute("SELECT detail FROM jobs WHERE kind='video_retake' AND state='queued'").fetchone()
        detail=json.loads(row['detail'])
        self.assertEqual(detail['spec'],plan['spec'])
        self.assertEqual(detail['retry_confirmation']['spec'],plan['spec'])
        self.assertNotIn('amount',detail['retry_confirmation'])
        self.assertEqual(self.offline['provider_stub_calls'],0)

    def test_tampered_confirmation_fails_before_provider_request(self):
        self.confirm(self.plan())
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE jobs SET detail=json_set(detail,'$.spec.duration',99) WHERE kind='video_retake'")
            job=db.execute("SELECT * FROM jobs WHERE kind='video_retake'").fetchone()
            with self.assertRaisesRegex(Conflict,'规格'):
                retake.verify(db,job)
        self.assertEqual(self.offline['provider_stub_calls'],0)

    def test_missing_source_evidence_is_rejected_on_dequeue(self):
        self.confirm(self.plan())
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE jobs SET detail=json_remove(detail,'$.retry_confirmation.asset') WHERE kind='video_retake'")
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        self.assertFalse(self.store.events(self.pid,'video_authorization'))
        self.assertEqual(self.offline['provider_stub_calls'],0)
