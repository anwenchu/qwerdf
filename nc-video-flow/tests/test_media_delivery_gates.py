"""Exercise the installed engine's real review gates. All simulated media contain inert text."""
from contextlib import ExitStack
import json
import sys
import unittest
from unittest.mock import patch

from video_flow.engine import ENGINE
from video_flow import av_review as av
import test_av_history

SCRIPTS = ENGINE/'skills/nc-drama/scripts'


@unittest.skipUnless((ENGINE/'tests/test_production_gates.py').is_file(), 'Requires paired engine checks')
class FinalGateTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(sys,'path',[str(ENGINE/'tests'),str(SCRIPTS),*sys.path]))
        stack.enter_context(patch('subprocess.Popen',side_effect=AssertionError('unexpected process')))
        from test_production_gates import ProductionGates
        import workflow, review, status
        self.workflow, self.review, self.status = workflow, review, status
        self.case = t = ProductionGates()
        t.setUp()
        stack.callback(t.tearDown)
        t.p['auto_flow']=dict(version=1,authorized=True,retake_budget_usd='0')
        self.root = t.root
        self.out = self.root/'outputs/final-999.mp4'
        self.side = self.out.with_suffix('.json')

    def prepare(self, *, external=False):
        t = self.case
        if external:
            t.p['audio_mode']='external'
            self.workflow.save(self.root/'project.json',t.p)
            self.mix = self.root/'audio/mix.wav'
            self.mix.write_text('mix A')
            self.workflow.configure(self.root,t.p,t.data,self.workflow.state(self.root)['plan'])
            t.review()
            t.take(1)
        else:
            t.configure_four()
            t.pilot()
            t.take(3)
            t.take(4)
            self.old = t.cut([2,3,4])
        self.args = (self.root,t.p,t.data)
        self.out.write_text('immutable final')
        self.manifest = dict(preview=False,manifest_version=2,output_sha256=av.sha(self.out),
                             inputs_fingerprint=self.review.post_inputs(*self.args))
        self.workflow.save(self.side,self.manifest)
        self.entry=t.report('final','outputs/final-999.mp4')

    def check(self):
        self.workflow.inspect(*self.args,self.entry)
        self.review.record(*self.args,'post','pass','offline gate fixture',[])
        self.assertEqual(self.review.stage_status(*self.args,'post'),'pass')

    def assert_stale(self):
        with self.assertRaises(ValueError):
            self.workflow.require_final_review(*self.args)
        with self.assertRaises(ValueError):
            self.workflow.inspect(*self.args,self.entry)
        with self.assertRaises(ValueError):
            self.review.record(*self.args,'post','pass','旧片不能再次通过',[])
        state=self.status.progress(*self.args)
        self.assertNotEqual(state['stages'][-1]['review'],'pass')
        self.assertIn('需复审',state['stages'][-1]['artifact'])
        self.assertFalse(state['delivery']['accepted'])
        self.assertTrue(state['delivery']['reason'])
        self.assertTrue(self.out.is_file())

    def test_late_upstream_rejection_blocks_all_film_approval_paths(self):
        self.prepare()
        self.check()
        self.review.record(*self.args,'director','fail','人物轴线反转',[dict(severity='blocker',status='open')])
        self.assert_stale()

    def test_one_shot_existing_export_cannot_follow_a_new_script_and_same_plan(self):
        self.prepare(external=True)
        self.check()
        w=self.workflow
        (self.root/'script.md').write_text('B001 门外依然漆黑。')
        w.configure(*self.args,w.state(self.root)['plan'])
        self.assert_stale()
        # Re-checking the board does not re-approve the old movie.
        self.case.data['script_sha256']=av.sha(self.root/'script.md')
        self.case.review()
        self.assert_stale()

    def edit_and_review(self,index,out):
        from timing import sync_timeline
        self.case.data['shots'][index]['edit']['out']=out
        sync_timeline(self.case.data)
        self.workflow.save(self.root/'shots.json',self.case.data)
        for stage in ('script','art','director','preflight'):
            self.review.record(*self.args,stage,'pass','新剪点已重新核对上游',[])

    def test_unrelated_edit_never_restores_failed_pair(self):
        self.prepare()
        w,t=self.workflow,self.case
        t.cut([2,3])
        long=t.cut([2,3,4],reviewed=False)
        issue=dict(from_shot='S002',to_shot='S003',severity='blocker',status='open',message='重复递钥匙')
        w.inspect(*self.args,dict(t.report('sequence',long['file'],cut=long['id']),verdict='fail',
                                  checks={},findings=[issue]))
        self.assertFalse(w.pair_checked(*self.args,w.state(self.root),'S002','S003'))
        self.assertTrue(w.pair_checked(*self.args,w.state(self.root),'S003','S004'))
        self.edit_and_review(3,1.5)
        t.cut([3,4])
        self.assertFalse(w.pair_checked(*self.args,w.state(self.root),'S002','S003'))
        with self.assertRaisesRegex(ValueError,'S002→S003'):
            w.require_delivery(*self.args)
        t.cut([2,3])
        w.require_delivery(*self.args)

    def test_failure_with_no_pair_coordinates_survives_partial_recut(self):
        self.prepare()
        w,t=self.workflow,self.case
        t.cut([2,3])
        failed=t.cut([2,3,4],reviewed=False)
        w.inspect(*self.args,dict(t.report('sequence',failed['file'],cut=failed['id']),verdict='fail',checks={}))
        self.edit_and_review(3,1.5)
        t.cut([3,4])
        with self.assertRaisesRegex(ValueError,'S002→S003'):
            w.require_delivery(*self.args)

    def test_native_audio_reuses_unchanged_pair_in_a_longer_sequence(self):
        self.prepare()
        self.edit_and_review(3,1.5)
        self.case.cut([3,4])
        self.workflow.require_delivery(*self.args)

    def test_absolute_sound_window_checked_for_bgm_and_external_not_native(self):
        for mode in ('external','bgm','native'):
            with self.subTest(mode=mode):
                t,w=self.case,self.workflow
                w.save(self.root/'tasks.json',{'takes':[]})
                t.p['bgm']=None
                t.configure_four()
                self.args=(self.root,t.p,t.data)
                t.p.update(audio_mode='external' if mode=='external' else 'native',
                           bgm={'file':'audio/mix.wav'} if mode=='bgm' else None)
                (self.root/'audio/mix.wav').write_text('same sound')
                w.save(self.root/'project.json',t.p)
                w.configure(*self.args,t.plan)
                t.pilot();t.take(3);t.take(4)
                t.cut([2,3]);t.cut([3,4])
                self.edit_and_review(0,1.5)
                t.cut([1,2])
                if mode!='native':
                    self.assertFalse(w.pair_checked(*self.args,w.state(self.root),'S003','S004'))
                    with self.assertRaisesRegex(ValueError,'复听'):
                        w.require_delivery(*self.args)
                    t.cut([2,3]);t.cut([3,4])
                w.require_delivery(*self.args)

    def test_same_sequence_rejected_even_if_older_passed_then_can_be_rechecked(self):
        self.prepare()
        t,w = self.case,self.workflow
        repeated=t.cut([2,3,4],reviewed=False)
        (self.root/repeated['file']).write_bytes((self.root/self.old['file']).read_bytes())
        state=w.state(self.root)
        state['cuts'][-1]['sha256']=self.old['sha256']
        w.save(self.root/'workflow.json',state)
        record=t.report('sequence',repeated['file'],cut=repeated['id'])
        w.inspect(*self.args,dict(record,verdict='fail',checks={},note='S002 至 S003 重复放手'))
        self.assertFalse(w.pair_checked(*self.args,w.state(self.root),'S002','S003'))
        with self.assertRaises(ValueError):
            w.require_delivery(*self.args)
        self.assertTrue(w.pair_checked(*self.args,w.state(self.root),'S001','S002'))
        # Review time, not the sequence creation order, decides the result.
        w.inspect(*self.args,t.report('sequence',self.old['file'],cut=self.old['id']))
        w.require_delivery(*self.args)

    def test_later_different_selected_candidate_does_not_shadow_chosen_pair(self):
        self.prepare()
        t,w=self.case,self.workflow
        tasks=w.read(self.root/'tasks.json')
        tasks['takes'].append(dict(tasks['takes'][1],id='alternative'))
        w.save(self.root/'tasks.json',tasks)
        state=w.state(self.root)
        cut=dict(self.old,id='different',takes=['alternative','T3','T4'])
        cut['binding']=w.cut_binding(*self.args,state,cut['takes'])
        state['cuts'].append(cut)
        w.save(self.root/'workflow.json',state)
        w.inspect(*self.args,dict(t.report('sequence',cut['file'],cut=cut['id']),verdict='fail',checks={}))
        self.assertTrue(w.pair_checked(*self.args,w.state(self.root),'S002','S003'))

    def test_final_rereview_revokes_visible_pass(self):
        self.prepare()
        self.check()
        self.workflow.inspect(*self.args,dict(self.entry,verdict='fail',checks={},note='结尾漏词'))
        with self.assertRaises(ValueError):
            self.workflow.require_final_review(*self.args)
        self.assertNotEqual(self.review.stage_status(*self.args,'post'),'pass')
        state=self.status.progress(*self.args)
        self.assertNotIn('可交付',state['next_action'])
        self.assertNotIn('验收通过',state['stages'][-1]['artifact'])
        self.check()

    def test_replaced_output_before_approval_and_missing_v2_digest(self):
        self.prepare()
        self.out.write_text('another film')
        with self.assertRaises(ValueError):
            self.workflow.inspect(*self.args,self.entry)
        with self.assertRaises(ValueError):
            self.review.stage_fingerprint(*self.args,'post')
        self.manifest.pop('output_sha256')
        self.workflow.save(self.side,self.manifest)
        with self.assertRaises(ValueError):
            self.workflow.inspect(*self.args,self.entry)

    def test_unchanged_legacy_final_still_supported(self):
        self.prepare()
        self.workflow.save(self.side,dict(preview=False,inputs_fingerprint=self.manifest['inputs_fingerprint']))
        self.check()

    def test_external_mix_on_single_shot_is_an_input(self):
        self.prepare(external=True)
        self.check()
        self.mix.write_text('mix B')
        self.assertNotEqual(self.review.stage_status(*self.args,'post'),'pass')
        with self.assertRaises(ValueError):
            self.workflow.inspect(*self.args,self.entry)
        self.mix.unlink()
        self.assertNotEqual(self.review.stage_status(*self.args,'post'),'pass')

    def test_v2_signature_drift_after_review(self):
        self.prepare()
        self.workflow.inspect(*self.args,self.entry)
        self.workflow.save(self.side,dict(self.manifest,output_sha256='0'*64))
        with self.assertRaises(ValueError):
            self.workflow.require_final_review(*self.args)


class EvidenceUpdates(unittest.TestCase):
    def setUp(self):
        h = self.hist = test_av_history.ReviewHistoryTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.case,self.root,self.movie=h.case,h.root,h.movie
        h.write(h.manifest())
        self.a = self.case.review()['clips'][0]
        self.note = dict(shot='A',signature=self.a['signature'])
        self.block = dict(time=.3,message='右手拇指重复',level='blocker')
        self.warn = dict(time=.6,message='环境底噪过高',level='warning')

    def update(self,**fields):
        return self.case.review(evidence=dict(clips=[dict(self.note,**fields)]),save=True)

    def test_open_misheard_lines_survive_partial_supplements_and_close_explicitly(self):
        wrong=dict(speaker='女儿',heard='不是',start=.2,end=.75,delivery='on_screen',
                   mouth='下颌张开两次',reaction='伸手推开钥匙')
        bad=self.update(lines=[wrong])
        self.assertEqual(bad['clips'][0]['status'],'failed')
        for fields in (dict(sound='背景有汽车鸣笛'),dict(lines=[],sound='又听到一声鸣笛'),
                       dict(lines=[dict(wrong,heard='是')])):
            self.update(**fields)
            report=self.case.review()
            self.assertEqual(report['clips'][0]['status'],'failed')
            self.assertEqual(av.saved_summary(self.root,self.movie)['failed'],1)
            self.assertIn('A',report['review_scope']['clips'])
        issue=next(i for i in report['clips'][0]['issues'] if i['code']=='evidence_dialogue')
        self.assertEqual(issue['line_index'],1)
        cached=av.saved_summary(self.root,self.movie)['findings'][0]
        self.assertEqual((cached['issue_id'],cached['line_index']),(issue['issue_id'],1))
        self.assertNotIn('heard',cached)
        correction=dict(issue_id=issue['issue_id'],line_index=1,evidence='慢速复听，前字来自旁人的背景声，女儿只说了是')
        correct=dict(wrong,heard='是')
        for lines,change in (([],correction),([wrong],correction),([correct],dict(correction,line_index=2)),
                             ([correct],dict(correction,evidence='通过'))):
            with self.assertRaises(ValueError):
                self.update(lines=lines,resolutions=[change])
        self.update(lines=[correct],resolutions=[correction])
        reopened=self.case.review()
        self.assertEqual(reopened['summary']['failed'],0)
        self.assertIn('慢速复听',str(reopened['clips'][0]['resolutions']))

    def test_supplement_one_line_cannot_clear_another_line_or_speaker(self):
        self.case.shots[0]['dialogue'].append(dict(speaker='女儿',text='给我',at=1.55,until=1.95))
        self.case.write()
        self.hist.write(self.hist.manifest())
        self.note['signature']=self.case.review()['clips'][0]['signature']
        one=dict(speaker='女儿',heard='是',start=.2,end=.45,delivery='on_screen',
                 mouth='下颌轻抬收声',reaction='转身伸手')
        two=dict(one,speaker='父亲',heard='不给',start=.6,end=.92)
        self.update(lines=[one,two])
        self.update(lines=[one])
        result=self.case.review()['clips'][0]
        failures=[i for i in result['issues'] if i['level']=='blocker']
        self.assertCountEqual([i['code'] for i in failures],['evidence_dialogue','evidence_speaker'])
        self.assertTrue(all(i['line_index']==2 for i in failures))
        first=next(i for i in failures if i['code']=='evidence_dialogue')
        fixed=dict(two,line_index=2,heard='给我',speaker='女儿')
        self.update(lines=[fixed],resolutions=[dict(issue_id=first['issue_id'],line_index=2,evidence='重听第二句，末尾是给我')])
        remaining=[i['code'] for i in self.case.review()['clips'][0]['issues'] if i['level']=='blocker']
        self.assertEqual(remaining,['evidence_speaker'])

    def test_old_history_recovers_overwritten_line_without_rewriting_it(self):
        wrong=dict(speaker='女儿',heard='不是',start=.2,end=.75,delivery='on_screen')
        previous=dict(self.note,lines=[wrong])
        entry=dict(self.note,lines=[],history=[previous],sound='背景有汽车鸣笛')
        bucket=av._cache(self.root)/av.digest(['clips',('A',)])
        bucket.mkdir(parents=True,exist_ok=True)
        source=bucket/(self.note['signature']+'.json')
        source.write_text(json.dumps(entry))
        snapshot=source.read_bytes()
        first=self.case.review()['clips'][0]
        self.assertEqual(first['status'],'failed')
        self.assertEqual(source.read_bytes(),snapshot)
        issue=next(i for i in first['issues'] if i['code']=='evidence_dialogue')
        self.update(lines=[dict(wrong,heard='是')],resolutions=[
            dict(issue_id=issue['issue_id'],line_index=1,evidence='放慢核对首句，听到女儿说是')])
        self.assertEqual(self.case.review()['summary']['failed'],0)

    def test_extra_speech_needs_explicit_recheck_and_does_not_remove_scripted_line(self):
        line=dict(speaker='女儿',heard='是',start=.2,end=.5,delivery='on_screen')
        report=self.update(lines=[line,dict(line,heard='走吧',start=.6,end=.9)])
        issue=next(i for i in report['clips'][0]['issues'] if i['code']=='evidence_extra_line')
        correction=dict(issue_id=issue['issue_id'],line_index=2,evidence='复听后半秒，原来是门边的汽车鸣笛')
        with self.assertRaises(ValueError):
            self.update(resolutions=[correction])
        self.update(resolutions=[dict(correction,absent=True)])
        self.assertEqual(self.case.review()['summary']['failed'],0)
        record=json.loads(next(av._cache(self.root).glob('*/*.json')).read_text())
        self.assertEqual(record['lines'],[line])

    def test_additional_notes_keep_open_issues_and_resolve_one_at_a_time(self):
        self.update(issues=[self.block])
        self.update(issues=[self.warn])
        self.update(issues=[self.warn])
        first=self.case.review()['clips'][0]
        self.assertEqual(first['status'],'failed')
        issues=[i for i in first['issues'] if i['code']=='evidence_finding']
        self.assertEqual(len(issues),2)
        issue=next(i for i in issues if i['level']=='blocker')
        for change in (dict(issue_id='unrelated',evidence='手指被镜面反光遮挡'),
                       dict(issue_id=issue['issue_id'],evidence='通过')):
            with self.assertRaises(ValueError):
                self.update(resolutions=[change])
        self.assertEqual(self.case.review()['clips'][0]['status'],'failed')
        self.update(resolutions=[dict(issue_id=issue['issue_id'],evidence='逐帧确认是镜中倒影，实际只有一个拇指')])
        reviewed=self.case.review()['clips'][0]
        self.assertEqual([i['message'] for i in reviewed['issues'] if i['code']=='evidence_finding'],[self.warn['message']])
        self.assertIn('镜中倒影',str(reviewed['resolutions']))
        self.assertNotEqual(reviewed['status'],'inspected')

    def test_signature_only_never_erases_a_blocker_or_hides_uninspected_rows(self):
        self.update(issues=[self.block])
        with self.assertRaises(ValueError):
            self.update()
        self.assertEqual(self.case.review()['summary']['failed'],1)
        before=self.case.review()['clips'][1]
        data=dict(shot='B',signature=before['signature'])
        report=self.case.review(evidence=dict(clips=[data]))
        self.assertEqual(report['clips'][1]['status'],'uninspected')
        self.assertIn('B',report['review_scope']['clips'])

    def test_related_preview_invalidates_saved_summary_without_decoding(self):
        self.update(issues=[self.warn])
        twin=self.movie.with_name('preview-other.mp4')
        twin.write_bytes(self.movie.read_bytes())
        twin.with_suffix('.json').write_bytes(self.movie.with_suffix('.json').read_bytes())
        av.review_existing(self.root,twin,evidence=dict(clips=[dict(self.note,issues=[self.block])]),save=True)
        with patch.object(av,'build_report',side_effect=AssertionError('decoded on status path')):
            self.assertIsNone(av.saved_summary(self.root,self.movie))
            self.assertEqual(av.saved_summary(self.root,twin)['failed'],1)
        self.assertEqual(self.case.review()['summary']['failed'],1)

    def test_concurrent_notes_survive_and_same_signature_keeps_history(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        both=Barrier(2)
        def save(finding):
            both.wait(timeout=4)
            self.update(issues=[finding])
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(save,[self.block,self.warn]))
        item=self.case.review()['clips'][0]
        self.assertEqual(item['status'],'failed')
        self.assertCountEqual([i['message'] for i in item['issues'] if i['code']=='evidence_finding'],
                              [self.block['message'],self.warn['message']])
        records=list(av._cache(self.root).glob('*/*.json'))
        self.assertEqual(len(records),1)
        self.assertEqual(len(json.loads(records[0].read_text())['history']),1)

    def test_legacy_v2_evidence_is_reused_for_matching_inputs_but_not_a_new_frame(self):
        if not (SCRIPTS/'common.py').is_file():self.skipTest('Requires paired engine')
        with patch.object(sys,'path',[str(SCRIPTS),*sys.path]):
            from common import inputs, save
            p=dict(ratio='9:16',style='sample',audio_mode='native')
            save(self.root/'project.json',p)
            shot=self.case.shots[0]
            frame=self.root/'first.txt'
            frame.write_text('original')
            shot['first_frame']=frame.name
            self.case.takes[0]['fingerprint']=inputs(self.root,p,shot)
            self.case.write()
            self.hist.write(self.hist.manifest())  # Already issued before input_fingerprint existed.
            with patch.object(av.av_inputs,'current',return_value={}):
                self.note['signature']=self.case.review()['clips'][0]['signature']
                self.update(issues=[self.block])
            self.assertEqual(self.case.review()['clips'][0]['status'],'failed')
            frame.write_text('changed')
            changed=self.case.review()['clips'][0]
            self.assertIs(changed['input_current'],False)
            self.assertEqual(changed['status'],'uninspected')

    @unittest.skipUnless((SCRIPTS/'common.py').is_file(),'Requires paired engine')
    def test_frame_replaced_in_place_and_changed_dialogue_are_not_current(self):
        with patch.object(sys,'path',[str(SCRIPTS),*sys.path]):
            from common import inputs, save
            p=dict(ratio='9:16',style='sample',audio_mode='native')
            save(self.root/'project.json',p)
            frame=self.root/'frame.txt'
            frame.write_text('first version')
            self.case.shots[0]['first_frame']=frame.name
            for shot,take in zip(self.case.shots,self.case.takes):
                take['fingerprint']=inputs(self.root,p,shot)
            self.case.write()
            manifest=self.hist.manifest()
            for clip,take in zip(manifest['clips'],self.case.takes):
                clip['input_fingerprint']=take['fingerprint']
            self.hist.write(manifest)
            initial=self.case.review()['clips'][0]
            self.assertIs(initial['input_current'],True)
            self.note['signature']=initial['signature']
            self.update(issues=[self.block])
            frame.write_text('different art')
            self.assertIsNone(av.saved_summary(self.root,self.movie))
            updated=self.case.review()['clips'][0]
            self.assertIs(updated['input_current'],False)
            self.assertFalse(updated['verifiable'])
            self.assertNotEqual(updated['signature'],initial['signature'])
            frame.write_text('first version')
            self.assertEqual(self.case.review()['clips'][0]['status'],'failed')
            self.case.shots[0]['dialogue'][0]['text']='换台词'
            save(self.root/'shots.json',dict(shots=self.case.shots))
            self.assertIs(self.case.review()['clips'][0]['input_current'],False)
            manifest['clips'][0]['input_fingerprint']='f'*64
            self.hist.write(manifest)
            self.assertFalse(self.case.review()['clips'][0]['source_traceable'])

    def test_missing_comparable_inputs_are_unknown(self):
        self.assertIsNone(self.a['input_current'])


@unittest.skipUnless((SCRIPTS/'video.py').is_file(), 'Requires paired engine')
class EngineFingerprintTests(unittest.TestCase):
    def test_real_plan_authorization_and_stored_take_use_same_creation_inputs(self):
        import io
        import os
        from contextlib import redirect_stdout
        import test_payment
        from video_flow import payment
        t=test_payment.ManagedPaymentTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys,'path',[str(SCRIPTS),*sys.path]))
            stack.enter_context(patch('subprocess.Popen',side_effect=AssertionError('unexpected process')))
            stack.enter_context(patch('socket.socket',side_effect=AssertionError('network must be disabled')))
            stack.enter_context(patch.dict(os.environ,dict(XAI_API_KEY='offline-only',VIDEO_FLOW_MANAGED_ENGINE='1')))
            import common, grok, video, workflow
            stack.enter_context(patch.object(common,'load_key_file'))
            root=t.production
            p=dict(ratio='9:16',style='evening indoors',audio_mode='native',
                   auto_flow=dict(version=1,authorized=True,retake_budget_usd='0'))
            s=dict(id='S001',seconds=10,prompt='A key remains on the table as daylight fades.',first_frame='input.png')
            (root/'input.png').write_bytes(b'\x89PNG\r\n\x1a\nfixture')
            for filename in ('source.md','script.md'):
                (root/filename).write_text('offline engine fixture')
            t.config=dict(grok.DEFAULT,model=t.model,resolution='480p')
            for filename,value in [('project.json',p),('shots.json',dict(shots=[s])),('provider.json',t.config)]:
                common.save(root/filename,value)
            workflow.configure(root,p,dict(shots=[s]),dict(
                brief=dict(format='short',audience='test',promise='key',dramatic_engine='conflict',
                           review_route='local',must_have=['key'],forbidden=['words']),
                pilot_shots=['S001'],pilot_reason='opening',batches=[],handoffs=[]))
            with patch.object(sys,'argv',['video.py','plan',str(root),'S001','--managed-plan']), redirect_stdout(io.StringIO()) as out:
                video.main()
            t.body=grok.build_body(root,p,s,t.config)
            t.evidence=json.loads(out.getvalue())['_managed_request']
            permit=t.authorize()
            with patch.object(video,'require_managed_submission',return_value=permit), \
                    patch('video_flow.managed_preflight.validate'), \
                    patch.object(video,'request',return_value={'request_id':'offline-remote'}) as transport, \
                    patch.object(sys,'argv',['video.py','submit',str(root),'S001']),redirect_stdout(io.StringIO()):
                video.main()
            transport.assert_called_once_with(t.config['submit_url'],t.config,t.body)
            take=common.read(t.tasks)['takes'][0]
            self.assertEqual(take['fingerprint'],common.inputs(root,p,s))
            self.assertEqual(take['fingerprint'],permit['authorization']['evidence']['input_sha256'])
            self.assertEqual(payment.matching_take([take],permit['authorization']),take)
