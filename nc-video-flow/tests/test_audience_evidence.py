"""Viewer inferences use real, ordered lines. The checker makes no taste claims."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from video_flow.engine import ENGINE, python_binary
from video_flow.engine_review import apply
from video_flow.production_script import compile_script

SCRIPTS = ENGINE / 'skills/nc-drama/scripts'
spec = importlib.util.spec_from_file_location('audience', SCRIPTS / 'audience.py')
audience = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audience)


def evidence(ref, quote, observation, **extra):
    return {'status': 'pass', 'evidence': [dict(ref=ref, quote=quote, observation=observation, **extra)]}


class AudienceEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'script.md'
        text, _ = compile_script('门外传来两声敲门。\n\n她拔了门铃。\n\n敲门声从柜子里响起。', 'v1')
        self.path.write_text(text, encoding='utf-8')
        self.checks = {
            'hook': evidence('B001', '两声敲门', '引出访客是谁的疑问'),
            'causal_escalation': evidence('B002', '拔了门铃', '她试图切断声音'),
            'emotional_payoff': evidence('B003', '柜子里响起', '以为危险在门外，却已在屋里'),
            'story_engagement': evidence('B002', '她拔了门铃', '切断门铃仍然有声音',
                                         misreading='电铃卡住导致响声重复'),
        }

    def check(self):
        audience.validate_audience(self.root, {'creative_version': 2},
                                   {'stage': 'script', 'verdict': 'pass', 'checks': self.checks})

    def test_reversible_auto_beats_and_single_beat(self):
        self.check()
        self.path.write_text('B001 两声敲门，她拔了门铃，敲门声从柜子里响起。', encoding='utf-8')
        for check in self.checks.values():
            check['evidence'][0]['ref'] = 'B001'
        self.check()

    def test_reversed_chain_and_wrong_beat_are_rejected(self):
        self.checks['hook'] = evidence('B003', '柜子里响起', '提前揭底')
        with self.assertRaisesRegex(ValueError, 'causal_escalation'):
            self.check()
        self.checks['hook'] = evidence('B001', '柜子里响起', '偷用后文作铺垫')
        with self.assertRaisesRegex(ValueError, 'B001'):
            self.check()

    def test_missing_counter_reading_or_copy_paste(self):
        item = self.checks['story_engagement']['evidence'][0]
        item.pop('misreading')
        with self.assertRaisesRegex(ValueError, 'misreading'):
            self.check()
        item.update(misreading='铃声没停', observation='引出访客是谁的疑问')
        with self.assertRaisesRegex(ValueError, '重复'):
            self.check()

    def test_unverified_reporting_and_old_projects_still_work(self):
        report = dict(stage='script', verdict='pass')
        for project in ({}, {'creative_version': 1}):
            audience.validate_audience(self.root, project, report)
        for override in ({'stage': 'director'}, {'verdict': 'fail'}):
            audience.validate_audience(self.root, {'creative_version': 2}, dict(report, **override))

    def test_director_failure_is_actionable_without_unconfirmed_writes(self):
        from test_creative_write import CreativeWriteTests
        fixture = CreativeWriteTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root = fixture.root
        fixture.write()
        shot = dict(id='S001',characters=[],seconds=3,performance=[],dialogue=[],
                    start_state='车门紧闭',end_state='车门打开',prompt='司机站着。',
                    cinema=dict.fromkeys(('scene','dramatic_change','staging','camera_motivation',
                            'cut_motivation','reaction_time','screen_treatment'),'车门'),
                    sound=dict.fromkeys(('ambience','foreground','music','silence','bridge'),'街声'),
                    execution=dict(strategy='固定',risk='low',fallback='近景',capability_evidence='测试',cues=[]))
        (root/'shots.json').write_text(json.dumps({'shots':[shot]}))
        report = dict(stage='director',verdict='pass',reviewer='codex',summary='动作遗漏测试')
        files = [root/n for n in ('creative-reviews.json','reviews.json')]
        def contents():
            return [f.read_bytes() if f.exists() else None for f in files]
        before=contents()
        with self.assertRaisesRegex(ValueError,'导演排演未通过.*S001.*没有排演动作'):
            apply(fixture.store,fixture.pid,fixture.script,'director','核对动作','no-motion',report)
        self.assertEqual(contents(),before)
        row,=fixture.store.events(fixture.pid,'engine_review')
        self.assertEqual(row['state'],'rejected')

    def test_engine_rejection_leaves_no_pass_or_unknown_write(self):
        from test_creative_write import CreativeWriteTests
        fixture = CreativeWriteTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root = fixture.root
        cfg = root / 'project.json'
        cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), creative_version=2)))
        fixture.write()
        binding = subprocess.check_output([python_binary(), str(SCRIPTS/'quality.py'), 'binding',
                                           str(root), '--stage', 'script'], text=True).strip()
        keys = ('hook', 'causal_escalation', 'character_agency', 'dialogue_subtext', 'emotional_payoff',
                'audience_clarity', 'performability', 'story_engagement', 'dialogue_orality')
        checks = {key: evidence('B001', '无效的外来引文', key+' 仅用于隔离测试') for key in keys}
        report = dict(stage='script', binding=binding, verdict='pass', reviewer='codex',
                      summary='仅测试拒收行为', checks=checks, findings=[])
        review = root/'creative-reviews.json'
        before = review.read_bytes() if review.exists() else None
        with self.assertRaisesRegex(ValueError, '观众证据未通过'):
            apply(fixture.store, fixture.pid, fixture.script, 'script', '测试引文', 'bad-cue', report)
        self.assertEqual(before, review.read_bytes() if review.exists() else None)
        row, = fixture.store.events(fixture.pid, 'engine_review')
        self.assertEqual(row['state'], 'rejected')
        with self.assertRaisesRegex(ValueError, '已被拒收'):
            apply(fixture.store, fixture.pid, fixture.script, 'script', '测试引文', 'bad-cue', report)
        # Fix only the cited evidence, and use a fresh key. Altering the
        # persisted cue afterwards must invalidate even an unchanged binding.
        quote = (root/'script.md').read_text().split('B001', 1)[1].strip()
        for item in checks.values():
            item['evidence'][0]['quote'] = quote
        checks['story_engagement']['evidence'][0]['misreading'] = '车辆因故障停车'
        result = apply(fixture.store, fixture.pid, fixture.script, 'script', '复核测试', 'corrected', report)
        self.assertEqual(result['state'], 'completed')
        checker = """from pathlib import Path
from common import read
from quality import assessment_status
r=Path('.')
print(assessment_status(r,read(r/'project.json'),read(r/'shots.json'),'script'))"""
        def status():
            return subprocess.check_output([python_binary(), '-B', '-c', checker], cwd=root,
                                           env={'PYTHONPATH': str(SCRIPTS)}, text=True).strip()
        self.assertEqual(status(), 'pass')
        data = json.loads(review.read_text())
        data['history'][-1]['checks']['hook']['evidence'][0]['quote'] = '故意篡改的引文'
        review.write_text(json.dumps(data))
        self.assertEqual(status(), 'stale')
