"""Non-rendering regression cases for renderer provenance and local review history."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import test_av_review
from video_flow import av_review as av
from video_flow.dialogue_audio import dialogue_window


class ReviewHistoryTests(unittest.TestCase):
    def setUp(self):
        case=self.case=test_av_review.ReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.root,self.movie=case.root,case.video
        self.rows=case.rows

    def manifest(self):
        rows=deepcopy(self.rows)
        for row,take in zip(rows,self.case.takes):
            row.update(source_path=take['file'],source_sha256=take['sha256'],risks=[],issues=[],padding=[],
                       frame_count=25,review='uninspected',placeholder_kind=None,out=2)
        return dict(preview=True,output_sha256=av.sha(self.movie),manifest_version=2,
                    fps=25,frame_count=100,clips=rows)

    def write(self,data):
        self.movie.with_suffix('.json').write_text(json.dumps(data))

    def save(self,title):
        before=self.case.review()
        evidence={}
        for key,ids in (('clips',('shot',)),('cuts',('from_shot','to_shot'))):
            evidence[key]=[dict({k:r[k] for k in ids},signature=r['signature'],
                            issues=[dict(level='warning',time=.1,message=title)]) for r in before[key]]
        return self.case.review(evidence=evidence,save=True)

    def test_padded_and_stale_but_traceable_source_is_never_evidence_of_full_motion(self):
        data=self.manifest()
        data['clips'][1].update(risks=['padded','stale_input'],padding=[dict(start=.75,end=1)],
                                issues=['视频短于计划，预览以末帧占位补足','素材不属于当前输入版本'])
        data['clips'][3].update(risks=['unverified_input'],issues=['无法核实素材输入版本'])
        self.write(data)
        r=self.case.review()
        b,d=r['clips'][1],r['clips'][3]
        self.assertTrue(b['source_traceable'])
        self.assertFalse(b['motion_complete'])
        self.assertFalse(b['input_current'])
        self.assertFalse(b['verifiable'])
        self.assertIsNone(d['input_current'])
        self.assertFalse(d['verifiable'])
        self.assertEqual(b['review'],'uninspected')
        self.assertEqual(b['manifest_issues'],data['clips'][1]['issues'])
        self.assertEqual([(i['code'],i['time']) for i in b['issues']],
                         [('manifest_padded',1.75),('manifest_stale_input',1)])
        self.assertFalse(r['cuts'][0]['verifiable'])
        self.assertFalse(r['cuts'][1]['verifiable'])
        self.assertFalse(r['automatic_approval'])

    def test_v2_preview_hash_duration_original_and_padding_are_checked(self):
        data=self.manifest()
        self.write(dict(data,output_sha256='old'))
        with self.assertRaisesRegex(ValueError,'摘要'):self.case.review()
        self.write(dict(data,frame_count=97))
        with self.assertRaisesRegex(ValueError,'帧数'):self.case.review()
        data['clips'][0]['padding']=[dict(start=.7,end=1.2)]
        self.write(data)
        with self.assertRaisesRegex(ValueError,'区间'):self.case.review()
        data['clips'][0].update(padding=[],source_path='other.txt')
        self.write(data)
        self.assertFalse(self.case.review()['clips'][0]['source_traceable'])

    def test_v2_pilot_uses_own_manifest_without_searching_old_previews(self):
        pilot=self.movie.with_name('pilot.mp4')
        pilot.write_bytes(b'inert pilot content')
        cut=dict(kind='pilot',file='outputs/pilot.mp4',sha256=av.sha(pilot),shots=['B','C'],
                 takes=['take-B','take-C'],manifest_version=2,fps=25,clips=self.manifest()['clips'][1:3])
        self.case.workflow['cuts']=[cut]
        self.case.write()
        with patch.object(av.Path,'glob',side_effect=AssertionError('wrong manifest source')):
            self.assertEqual([r['shot'] for r in av.build_report(self.root,pilot)['clips']],['B','C'])
        cut['clips'].reverse()
        self.case.write()
        with self.assertRaisesRegex(ValueError,'顺序'):av.build_report(self.root,pilot)

    def test_a_b_a_returns_the_original_evidence_and_retimes_only_downstream_items(self):
        original=self.save('旧版可见两次递钥匙')
        self.rows[1]['duration']=.75
        self.case.write()
        changed=self.case.review()
        scope=changed['review_scope']
        self.assertEqual(scope['clips'],['B'])
        self.assertEqual(scope['cuts'],[['A','B'],['B','C']])
        self.assertEqual(scope['retimed_clips'],['C','D'])
        self.assertEqual(scope['retimed_cuts'],[['C','D']])
        self.assertNotIn('旧版可见两次递钥匙',str(changed['clips'][1]))
        replacement=dict(shot='B',signature=changed['clips'][1]['signature'],
                         issues=[dict(level='warning',time=.2,message='新版遮住钥匙')])
        self.case.review(evidence=dict(clips=[replacement]),save=True)
        self.rows[1]['duration']=1
        self.case.write()
        restored=self.case.review()
        self.assertEqual(original['clips'][1]['issues'],restored['clips'][1]['issues'])
        self.assertNotIn('新版遮住钥匙',str(restored))
        self.assertEqual(restored['review_scope']['cuts'],[])

    def test_legacy_evidence_is_read_only_even_after_saving_new_observations(self):
        a=self.case.review()['clips'][0]
        folder=av._cache(self.root)
        folder.mkdir(parents=True)
        old=folder/(av.digest(['clips',('A',)])+'.json')
        payload=json.dumps(dict(shot='A',signature=a['signature'],
                                issues=[dict(level='warning',time=.2,message='旧记录')]))
        old.write_text(payload)
        self.assertIn('旧记录',str(self.case.review()['clips'][0]['issues']))
        self.save('新版记录')
        self.assertEqual(old.read_text(),payload)
        self.assertIn('新版记录',str(self.case.review()['clips'][0]['issues']))

    def test_lightweight_summary_has_no_private_measurements_and_expires_on_change(self):
        self.assertIsNone(av.saved_summary(self.root,self.movie))
        saved=self.save('检查道具连续性')
        with patch.object(av,'build_report',side_effect=AssertionError('must not decode')), \
             patch.object(av,'sha',side_effect=AssertionError('must not read movie')):
            hit=av.saved_summary(self.root,self.movie,expected_sha256=saved['video_sha256'])
            self.assertEqual(hit['issues'],7)
            self.assertIn('检查道具连续性',str(hit['findings']))
            self.assertNotIn('transcript',str(hit))
            self.assertNotIn('mouth_samples',str(hit))
            self.assertIsNone(av.saved_summary(self.root,self.movie,expected_sha256='wrong'))
            (self.root/'A.txt').write_bytes(b'changed')
            self.assertIsNone(av.saved_summary(self.root,self.movie))
            av._summary_file(self.root,self.movie).write_text('{broken')
            self.assertIsNone(av.saved_summary(self.root,self.movie))

    def test_resaving_changed_manifest_does_not_replace_published_review(self):
        side=self.movie.with_suffix('.json')
        published=av.sha(side)
        self.save('原清单')
        self.assertIsNotNone(av.saved_summary(self.root,self.movie,expected_manifest=published))
        side.write_text(side.read_text()+'\n')
        self.save('重新保存的其他清单')
        with patch.object(av,'sha',side_effect=AssertionError('polling must not hash files')):
            self.assertIsNone(av.saved_summary(self.root,self.movie,expected_manifest=published))

    def test_previous_timing_summary_expires_but_observations_survive(self):
        self.save('实听末句')
        path=av._summary_file(self.root,self.movie)
        old=json.loads(path.read_text())
        old['line_history_version']=1
        path.write_text(json.dumps(old))
        self.assertIsNone(av.saved_summary(self.root,self.movie))
        self.assertIn('实听末句',str(self.case.review()['clips'][0]['issues']))

    def test_legacy_risks_and_shared_dialogue_window(self):
        self.rows[0].update(issues=['视频短于计划，预览以末帧占位补足','素材不属于当前输入版本'])
        self.case.shots[0]['dialogue'][0].update(at=.6,until=1.7)
        self.case.write()
        item=self.case.review()['clips'][0]
        self.assertFalse(item['verifiable'])
        self.assertCountEqual(item['risks'],['padded','stale_input'])
        planned=dialogue_window(self.case.shots[0]['dialogue'][0],0,1,1)
        self.assertEqual((planned['start'],planned['end'],planned['trimmed']),(0,.7,True))
        self.assertTrue(all(item['dialogue'][0][k]==v for k,v in planned.items()))
