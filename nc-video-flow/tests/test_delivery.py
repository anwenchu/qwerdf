"""No provider, encoder or model. Only the download boundary is stubbed here."""
import json
import unittest
from unittest.mock import patch

import test_run_control
from test_store import to_video
from video_flow import payment, single_run
from video_flow.av_media import sha
from video_flow.store import Conflict


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        case = self.case = test_run_control.RunControlTests()
        case.setUp()
        self.addCleanup(case.doCleanups)

    def preview(self, single=True, score_status=None, **override):
        case = self.case
        case.begin(single)
        s, pid = case.s, case.pid
        segment = s.add_segment(pid, dict(position=1, title='开场', start=0, end=10))
        shot = s.add_shot(pid, segment, dict(position=1, title='递钥匙', engine_id='S001'))
        to_video(s, pid, segment)
        video = s.start_job(pid, dict(kind='video', segment_id=segment, shot_id=shot, request_key='video'))
        with s.connect(case.path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (video,)).fetchone()
            single_run.reserve(s, db, job, dict(single_run.policy(db) or {},image_count=1))
            db.execute("UPDATE jobs SET state='completed',engine_take='T1',acceptance='accepted',remote_id='R1' WHERE id=?", (video,))
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")
        self.edit = s.start_job(pid, dict(kind='edit', request_key='cut'))
        s.begin_local_job(pid, self.edit, 'edit')
        self.src = case.path / 'production' / 'source.mp4'
        self.src.parent.mkdir(exist_ok=True)
        self.src.write_bytes(b'existing take')
        self.download = dict(job_id=video, script_id=case.sid, run_id=case.contract['run_id'],
                             shot_key=shot, shot_id='S001', engine_take='T1', sha256=sha(self.src),
                             path='production/source.mp4')
        self.output = case.path / 'outputs' / ('preview-' + self.edit + '.mp4')
        self.output.write_bytes(b'existing preview')
        clip = dict(shot='S001', take='T1', source_path='source.mp4', source_sha256=sha(self.src),
                    duration=10, frame_count=250, placeholder=False, padding=[], risks=[], issues=[],
                    **{'in':0, 'out':10})
        clip.update(override)
        self.sidecar = self.output.with_suffix('.json')
        self.sidecar.write_text(json.dumps(dict(preview=True, manifest_version=2, preview_job_id=self.edit,
            output_sha256=sha(self.output), fps=25, timeline_duration=10, frame_count=250, clips=[clip],
            **({'score_status':score_status} if score_status else {}))))
        self.payload = dict(path=str(self.output.relative_to(case.path)), script_id=case.sid, issues='待听审')
        self.aid = s.finish_preview(pid, self.edit, preview=self.payload)

    def settle(self, expected='blocked', **extra):
        case = self.case
        with patch.object(payment, 'delivery_receipt', return_value=self.download) as read:
            receipt = case.result('done', stage='剪辑', evidence_ids=[self.aid], **extra)
            case.complete(receipt)
            case.complete(receipt)
            self.assertLessEqual(read.call_count, 1)
        state = case.state()
        self.assertEqual(state['state'], '预览完成')
        self.assertEqual(len(case.s.events(case.pid, 'preview_manifest')), 1)
        if expected:
            self.assertEqual(state['single_run']['terminal']['outcome'], expected, state['single_run'])
            self.assertEqual(len(case.s.events(case.pid, 'run_outcome')), 1)
            self.assertFalse(case.s.events(case.pid, 'local_continuation', 'pending'))
        else:
            self.assertFalse(case.s.events(case.pid, 'run_outcome'))

    def test_mix_state_follows_the_published_cut(self):
        self.preview(score_status='none')
        asset=next(a for a in self.case.state()['assets'] if a['id']==self.aid)
        self.assertTrue(asset['delivery']['verified'])
        self.assertEqual(asset['delivery']['score_status'],'none')

    def test_bound_and_delivered_once(self):
        self.preview()
        with self.assertRaises(Conflict):
            self.case.s.finish_preview(self.case.pid, self.edit, preview=self.payload)
        self.settle('completed')

    def test_wrong_candidate(self):
        self.preview(take='T2')
        self.settle()

    def test_placeholder_blocked(self):
        self.preview(placeholder=True, take=None)
        self.settle()

    def test_placeholder_ordinary_preview_is_viewable(self):
        self.preview(single=False, placeholder=True, take=None)
        self.settle(None)

    def test_padding_blocked(self):
        self.preview(padding=[{'start':8,'end':10}])
        self.settle()

    def test_output_replaced(self):
        self.preview()
        self.output.write_bytes(b'other')
        self.settle()

    def test_source_replaced(self):
        self.preview()
        self.src.write_bytes(b'other')
        self.settle()

    def test_manifest_replaced(self):
        self.preview()
        self.sidecar.write_text('{}')
        self.settle()

    def test_legacy_warning_cannot_be_hidden_by_blank_risk_codes(self):
        self.preview(issues=['素材不属于当前输入版本'])
        self.settle()

    def test_source_stale(self):
        self.preview(risks=['stale_input'])
        self.settle()

    def test_frame_count_mismatch(self):
        self.preview(frame_count=249)
        self.settle()

    def test_only_unrelated_payment(self):
        self.preview()
        self.download['run_id'] = 'other'
        self.settle()

    def test_single_segment_receipt_can_reference_project_preview(self):
        self.preview()
        segment = self.case.state()['segments'][0]
        self.settle('completed', segment_id=segment['id'], segment_version=segment['version'])

    def test_a_changed_manifest_invalidates_progress_and_both_navigation_routes(self):
        from video_flow import av_review, preview_cuts
        self.preview()
        s, pid = self.case.s, self.case.pid
        self.assertEqual(preview_cuts.cuts(s,pid,self.aid)['cuts'], [])
        before = s.progress(pid)
        original = json.loads(self.sidecar.read_text())
        original['clips'][0]['shot'] = 'changed'
        self.sidecar.write_text(json.dumps(original))
        self.assertNotEqual(before['revision'],s.progress(pid)['revision'])
        with self.assertRaisesRegex(ValueError,'发布记录'):
            preview_cuts.cuts(s,pid,self.aid)
        with patch.object(av_review,'review_existing',return_value=dict(video_sha256=sha(self.output),clips=[])):
            with self.assertRaisesRegex(ValueError,'发布记录'):
                av_review.for_asset(s,pid,self.aid)
