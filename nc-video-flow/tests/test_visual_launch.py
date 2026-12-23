"""Only local snapshots and fake processes. No image, video or model calls."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import worker
from video_flow.store import Store


class VisualLaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        project = self.store.create('复审启动检查', 5, '9:16', 0)
        self.project = project['id']
        self.path = Path(project['path'])
        self.production = self.path/'production'
        self.production.mkdir()
        self.script = self.store.save_draft(self.project, '初稿')
        self.store.confirm_script(self.project, self.script, 'confirm')
        self.env = patch.dict(os.environ, {'VIDEO_FLOW_ENABLE_AUTOMATION':'1',
                                          'VIDEO_FLOW_SIMULATION':'0',
                                          'VIDEO_FLOW_CODEX':str(Path(__file__).resolve())})
        self.env.start()
        self.addCleanup(self.env.stop)

    def claim_images(self, count=1):
        with self.store.connect(self.path, True) as db:
            ids=[]
            for index in range(count):
                key='fixture-'+str(index)
                data=dict(scope='reference',script_id=self.script,references=[],
                          image_path=key,sha256='a'*64)
                ids.append(self.store.event(db,'visual_observation',data,'completed',key))
            self.store.event(db,'local_continuation',
                             dict(script_id=self.script,project_id=self.project,reason='参考图观察已完成',
                                  observation_ids=ids,segment_ids=[]),'pending','review')
        return self.store.claim_rollback(self.project)

    def start(self, claim):
        with patch('video_flow.engine.prepare',return_value=self.production), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('fake launch')) as proc:
            worker.start(self.store,self.project,claim['job_id'])
        return proc

    def retry(self):
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE events SET next_attempt=0 WHERE id='review'")
        return self.store.claim_rollback(self.project)

    def spec(self, claim):
        return self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')

    @patch('video_flow.local_claim.observation_state',return_value='current')
    def test_changed_member_returns_batch_for_reselection_without_losing_valid_member(self, current):
        claim=self.claim_images(2)
        current.side_effect=lambda db,path,root,oid,record: 'superseded' if oid=='fixture-0' else 'current'
        self.start(claim).assert_not_called()
        self.assertFalse(self.spec(claim).exists())
        claimed=self.store.claim_rollback(self.project)
        event=self.store.event_by_id(self.project,claimed['event_id'])
        self.assertEqual(json.loads(event['payload'])['observation_ids'], ['fixture-1'])
        with patch('video_flow.visual_attachments.snapshot',return_value=(str(self.path),[str(self.path/'sample.png')])):
            self.start(claimed).assert_called_once()
        spec=json.loads(self.spec(claimed).read_text())
        self.assertEqual([x['observation_id'] for x in spec['visual_attachment_manifest']], ['fixture-1'])
        self.assertNotIn('fixture-0',spec['prompt'])

    @patch('video_flow.local_claim.observation_state',return_value='current')
    def test_unreadable_snapshots_never_launch_and_retry_is_bounded(self, current):
        claim = self.claim_images()
        with patch('video_flow.visual_attachments.snapshot',side_effect=OSError('fixture')):
            self.start(claim).assert_not_called()
            self.assertFalse(self.spec(claim).exists())
            self.assertIsNone(self.store.claim_rollback(self.project))
            second = self.retry()
            self.start(second).assert_not_called()
            self.assertFalse(self.spec(second).exists())
            self.assertIsNone(self.retry())
        event=self.store.event_by_id(self.project,'review')
        self.assertEqual((event['state'],event['launch_attempts']),('failed',2))
        self.assertIn('无法读取完整审查附图',event['error'])
        self.assertFalse(self.store.events(self.project,'codex_launch'))

    @patch('video_flow.local_claim.observation_state',return_value='current')
    def test_partial_snapshot_retry_keeps_only_attached_groups(self, current):
        claim = self.claim_images(2)
        def capture(path, root, info):
            if info['image_path']=='fixture-0':
                raise OSError('broken fixture')
            return str(self.path),[str(self.path/'sample.png')]
        with patch('video_flow.visual_attachments.snapshot',side_effect=capture):
            self.start(claim).assert_not_called()
            second=self.retry()
            self.start(second).assert_called_once()
        spec=json.loads(self.spec(second).read_text())
        self.assertTrue(spec['requires_review_images'])
        self.assertEqual([x['observation_id'] for x in spec['visual_attachment_manifest']], ['fixture-1'])
        self.assertIn('附图读取失败',spec['prompt'])
        self.assertIn('fixture-0',spec['prompt'])
        self.assertEqual(spec['command'].count('--image'),1)
        self.assertFalse(self.store.get(self.project)['reviews'])

    @patch('video_flow.local_claim.observation_state',return_value='current')
    def test_empty_snapshot_not_treated_as_attached(self,current):
        claim=self.claim_images()
        with patch('video_flow.visual_attachments.snapshot',return_value=(str(self.path),[])):
            self.start(claim).assert_not_called()
        self.assertFalse(self.spec(claim).exists())

    @patch('video_flow.local_claim.observation_state',return_value='current')
    def test_text_only_simulation_explicitly_skips_attachments(self,current):
        claim=self.claim_images()
        with patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_SIMULATION_ATTACH_OBSERVATION':'0'}), \
             patch('video_flow.visual_attachments.snapshot') as snapshot:
            self.start(claim).assert_called_once()
            snapshot.assert_not_called()
        spec=json.loads(self.spec(claim).read_text())
        self.assertFalse(spec['requires_review_images'])
        self.assertNotIn('--image',spec['command'])

    def test_failure_recovered_between_claim_and_launch_is_not_reprocessed(self):
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',
                             dict(project_id=self.project,script_id=self.script,reason='图片观察失败',
                                  failed_visual_request_id='failure',segment_ids=[]),'pending','diagnostic')
        with patch('video_flow.local_claim._failure_current',return_value=True):
            claim=self.store.claim_rollback(self.project)
        self.start(claim).assert_not_called()
        self.assertFalse(self.spec(claim).exists())
        self.assertIsNone(self.store.claim_rollback(self.project))
        self.assertEqual(self.store.event_by_id(self.project,'diagnostic')['state'],'superseded')
