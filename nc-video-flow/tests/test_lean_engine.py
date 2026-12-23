"""Real paired engine, inert text fixtures only. No model, network or media encoding."""
from contextlib import ExitStack
from collections import Counter
import copy
import sys
import unittest
from unittest.mock import patch

from video_flow.engine import ENGINE


class LeanEngineTests(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(sys,'path',[str(ENGINE/'tests'),str(ENGINE/'skills/nc-drama/scripts'),*sys.path]))
        stack.enter_context(patch('subprocess.Popen',side_effect=AssertionError('unexpected process')))
        from test_production_gates import ProductionGates
        import workflow, status, quality, common
        self.w,self.status,self.quality,self.common=workflow,status,quality,common
        self.t=t=ProductionGates()
        t.setUp()
        stack.callback(t.tearDown)
        t.p['auto_flow']=dict(version=1,authorized=True,retake_budget_usd='20')
        t.configure_four()
        self.args=t.root,t.p,t.data

    def test_auto_plan_needs_handoffs_but_not_legacy_batches_or_pilot(self):
        t,w=self.t,self.w
        plan={k:t.plan[k] for k in ('brief','handoffs')}
        w.configure(*self.args,plan)
        w.ready(*self.args)
        self.assertEqual(w.require_submission(*self.args,t.data['shots'][3],False,'.1'),'auto-flow')
        with self.assertRaisesRegex(ValueError,'相邻'):
            w.configure(*self.args,dict(plan,handoffs=[]))
        del t.p['auto_flow']
        with self.assertRaisesRegex(ValueError,'样片'):
            w.configure(*self.args,plan)

    def test_automatic_status_never_suggests_style_confirmation_or_retake_authority(self):
        # Isolate next-step selection from upstream completeness.
        with patch.object(self.status,'stage_status',side_effect=lambda *args:'pending' if args[-1]=='post' else 'pass'),patch.object(self.status,'count_good',side_effect=[0,4,0,0,0]):
            result=self.status.progress(*self.args)
        self.assertNotIn('风格确认',result['next_action'])
        self.assertFalse(result['budget']['policy']['authorized'])
        self.assertEqual(result['budget']['policy']['limit_usd'],'20')
        self.assertIn('看板',result['next_action'])

    def test_plain_prompt_and_old_suffix_are_equivalent_only_when_valid(self):
        q=self.quality
        t=self.t
        s=t.data['shots'][0]
        original=s['prompt']
        old=copy.deepcopy(s)
        old['prompt']+='\n\n'+q.prompt_block(t.p,old)
        self.assertEqual(q.generation_prompt(t.p,old),q.generation_prompt(t.p,s))
        self.assertEqual(old['prompt'].count(q.MARKER),1)
        old['sound']={'ambience':'changed'}
        with self.assertRaisesRegex(ValueError,'损坏或过期'):q.generation_prompt(t.p,old)
        with self.assertRaisesRegex(ValueError,'正文遗漏原台词'):
            q.generation_prompt(t.p,dict(s,dialogue=[{'text':'missing'}]))
        self.assertEqual(s['prompt'],original)

    def test_automatic_take_uses_actual_cast_speech_and_product_range(self):
        t,w=self.t,self.w
        plan=copy.deepcopy(t.plan)
        plan['brief']['product_shots']=['S002']
        w.configure(*self.args,plan)
        first=t.take(1,False)
        report=t.report('take',first['file'],take=first['id'])
        for name in ('performance','dialogue_lips','product_operation'):report['checks'].pop(name)
        w.inspect(*self.args,report)
        original=report['checks'].pop('audio')
        with self.assertRaisesRegex(ValueError,'audio'):w.inspect(*self.args,report)
        report['checks']['audio']=original
        second=t.take(2,False)
        with self.assertRaisesRegex(ValueError,'product_operation'):
            w.inspect(*self.args,dict(report,take=second['id'],media=second['file']))
        with self.assertRaisesRegex(ValueError,'产品'):
            w.configure(*self.args,dict(plan,brief=dict(plan['brief'],product_shots=['missing'])))

    def test_unknown_speaking_scope_cannot_waive_lips(self):
        t,w=self.t,self.w
        wf=w.state(t.root)
        def checks(lines):
            return w.required_checks(t.p,wf,'take',[dict(id='S001',characters=['C1'],dialogue=lines)])
        self.assertIn('performance',checks([]))
        self.assertIn('dialogue_lips',checks([dict(text='hello')]))
        self.assertIn('dialogue_lips',checks([dict(text='hello',delivery='unknown')]))
        self.assertNotIn('dialogue_lips',checks([dict(text='hello',delivery='offscreen_in_scene')]))
        self.assertIn('product_operation',checks([]))
        self.assertIn('dialogue_lips',w.required_checks(t.p,wf,'take',[dict(id='S001')]))

    def test_delivery_hashes_each_movie_once_and_detects_later_changes(self):
        t,w=self.t,self.w
        for i in range(1,5):t.take(i)
        cut=t.cut([1,2,3,4])
        from builtins import open as original
        counts=Counter()
        def track(path,*args,**kwargs):
            if str(path).endswith('.mp4'):counts[str(path)]+=1
            return original(path,*args,**kwargs)
        with patch('builtins.open',side_effect=track):
            w.require_delivery(*self.args)
        self.assertEqual(len(counts),5)
        self.assertEqual(set(counts.values()),{1})
        (t.root/cut['file']).write_bytes(b'different')
        with self.assertRaisesRegex(ValueError,'拼接'):w.require_delivery(*self.args)

    def test_replacement_during_review_must_not_reuse_cached_digest(self):
        t,w=self.t,self.w
        for i in range(1,5):t.take(i)
        cut=t.cut([1,2,3,4])
        real=w._reviewed_cut
        def replace(*args,**kwargs):
            result=real(*args,**kwargs)
            (t.root/cut['file']).write_bytes(b'replaced')
            return result
        with patch.object(w,'_reviewed_cut',side_effect=replace):
            with self.assertRaises(ValueError):w.require_delivery(*self.args)
