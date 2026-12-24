"""Patch comparisons must never displace candidate observation references."""
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

import test_frame_patch_art
from video_flow import action_match, frame_patch, frame_patch_task, visual_attachments
from video_flow.task_context import Task, VisualAttachmentUnavailable


class PatchAttachments(unittest.TestCase):
    def setUp(self):
        f=self.f=test_frame_patch_art.FramePatchArt()
        f.setUp()
        self.addCleanup(f.doCleanups)
        def item(name):
            path=f.root/'assets'/(name+'.png')
            path.write_bytes(name.encode())
            return dict(image_path=str(path.relative_to(f.path)),sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        self.record=dict(item('new'),references=[dict(item(str(i)),asset_id=str(i)) for i in range(7)],
                         shot_id='hB',segment_id='s',version=3,script_id='v',
                         candidate=dict(plan_id='plan',candidate_id='candidate',engine_asset_id='F_B'))
        self.feedback=[dict(item(f'failed{i}'),review_id=f'review{i}',patch_id=f'patch{i}',candidate_id=f'candidate{i}',
                            plan_id=f'plan{i}',evidence=f'第{i}次门把手仍然偏高',
                            resolutions=[dict(observation_id=f'old-observation-{i}',check='scene_state',status='pending',
                                              evidence='门把手高于前镜肩线')]) for i in (1,2)]
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'art_plan',dict(frame_patch_id='patch-b'),'recorded','plan')
            f.store.event(db,'art_import',dict(frame_patch_id='patch-b',request=dict(plan_id='plan'),
                          candidate=dict(id='candidate')),'completed','import')
            f.store.event(db,'visual_observation',self.record,'completed','obs')
            self.patch=dict(frame_patch.active(db,'s'),neighbour=dict(item('other'),id='C'),
                            finding='门把高度不一致',reason='修正门把位置')

    def prepare(self,tail=False,review=True):
        movie=self.f.root/'film.mp4'
        def sample(movie,out,path):
            path.write_bytes(b'tail')
            return hashlib.sha256(b'tail').hexdigest()
        if tail:
            self.patch.update(source=True,tail_sha256=hashlib.sha256(b'tail').hexdigest())
        key=dict(previous=dict(engine_id='A'),out=3,video_sha256=hashlib.sha256(movie.read_bytes()).hexdigest())
        task=Task()
        self.task=task
        self.addCleanup(task.cleanup)
        with patch.object(frame_patch,'validate_scope',return_value=self.patch), \
             patch.object(frame_patch,'_action',return_value=(key,movie,None)), \
             patch.object(action_match,'_tail',side_effect=sample), \
             patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
            frame_patch_task.prepare(self.f.store,self.f.store.get(self.f.pid),dict(id='job'),
                                     dict(segment_id='s',observation_ids=['obs'] if review else []),task)
        return dict(command=['codex','--image',*task.images,'-'],visual_attachment_dirs=task.directories,
                    visual_attachment_manifest=task.manifest,requires_review_images=task.requires_review_images)

    def test_rounds_keep_all_feedback_and_attach_only_latest_failed_image_last(self):
        for number in (2,3):
            history=self.feedback[:number-1]
            self.patch.update(round=number,feedback=history)
            for review in (False,True):
                with self.subTest(number=number,review=review):
                    spec=self.prepare(tail=True,review=review)
                    visual_attachments.validate_launch(spec)
                    rows=self.task.manifest
                    self.assertEqual(len(rows),12 if review else 4)
                    frame_patch.require_comparisons(self.patch,rows)
                    truncated=dict(spec,command=['codex','--image',*self.task.images[:-1],'-'],
                                   visual_attachment_manifest=rows[:-1])
                    with self.assertRaisesRegex(ValueError,'附图清单无效'):
                        visual_attachments.validate_launch(truncated)
                    self.assertEqual([r['frame_patch_role'] for r in rows[-4:]],['original','tail','neighbour','previous'])
                    self.assertEqual(rows[-1]['sha256'],history[-1]['sha256'])
                    self.assertEqual(rows[-1]['frame_patch_id'],self.patch['id'])
                    self.assertEqual(Path(rows[-1]['path']).read_bytes(),f'failed{number-1}'.encode())
                    self.assertIn(f'第 {number} 轮',self.task.prompt)
                    self.assertEqual('最后一轮' in self.task.prompt,number==3)
                    for previous in history:
                        self.assertIn(previous['evidence'],self.task.prompt)
                        self.assertIn(previous['resolutions'][0]['observation_id'],self.task.prompt)
                    if review:
                        self.assertTrue(visual_attachments.matches_observation(rows,'obs',self.record))
                        self.assertIn('保留原 observation_id 和 check',self.task.prompt)
                        self.assertIn('--visual-observation obs --verdict fail',self.task.prompt)
                        self.assertIn('evidence_ids',self.task.prompt)
                        self.assertIn('--verdict pass',self.task.prompt)
                    else:
                        self.assertIn('图 4 的上轮未通过候选为编辑基准',self.task.prompt)
                        self.assertNotIn('art-select',self.task.prompt)

    def test_broken_history_or_changed_previous_image_cannot_start_iteration(self):
        for number,count in ((2,0),(3,1),(1,1),(4,2),(True,0)):
            self.patch.update(round=number,feedback=self.feedback[:count])
            with self.assertRaises(VisualAttachmentUnavailable):
                self.prepare()
        self.patch.update(round=2,feedback=self.feedback[:1])
        (self.f.path/self.feedback[0]['image_path']).write_bytes(b'changed')
        for review in (False,True):
            with self.assertRaisesRegex(ValueError,'图片已变化'):
                self.prepare(review=review)

    def test_previous_comparison_may_not_displace_original_or_cut_evidence(self):
        self.patch.update(round=2,feedback=self.feedback[:1])
        spec=self.prepare(tail=True)
        rows=self.task.manifest
        for bad in (rows[:-1],rows[:-2]+rows[-1:]+rows[-2:-1],rows[:8]+rows[-1:],
                    rows[:-1]+[dict(rows[-1],frame_patch_round=1)],rows+[rows[-1]],
                    [dict(r,frame_patch_round=4) if 'frame_patch_id' in r else r for r in rows]):
            command=['codex','--image',*[item['path'] for item in bad],'-']
            with self.assertRaisesRegex(ValueError,'附图清单无效'):
                visual_attachments.validate_launch(dict(spec,command=command,visual_attachment_manifest=bad))

    def test_full_observation_and_separate_patch_evidence(self):
        for tail in (False,True):
            spec=self.prepare(tail)
            manifest=spec['visual_attachment_manifest']
            self.assertEqual(len(manifest),11 if tail else 10)
            self.assertTrue(visual_attachments.matches_observation(manifest,'obs',self.record))
            visual_attachments.validate_launch(spec)
            Path(manifest[-1]['path']).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'附图已变化'):
                visual_attachments.validate_launch(spec)

    def test_only_one_review_and_its_own_ordered_comparisons_can_exceed_eight(self):
        spec=self.prepare(True)
        with self.assertRaises(ValueError):
            visual_attachments.validate_launch(dict(spec,requires_review_images=False))
        rows=spec['visual_attachment_manifest']
        for bad in (rows[:8]+rows[:1],rows[:9],rows[:8]+rows[-2:],rows+rows[-1:],
                    rows[:8]+rows[:1]+rows[8:],rows[:-1]+[dict(rows[-1],frame_patch_id='another')],
                    rows[:-1]+[dict(rows[-1],for_observation='another')],
                    [dict(rows[0],observation_id='foreign')]+rows[1:]):
            command=['codex','--image',*[item['path'] for item in bad],'-']
            with self.assertRaisesRegex(ValueError,'附图清单无效'):
                visual_attachments.validate_launch(dict(spec,command=command,visual_attachment_manifest=bad))
