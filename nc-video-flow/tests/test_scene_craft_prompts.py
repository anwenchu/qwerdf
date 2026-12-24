"""Exercise the actual stage routes without model, art or video requests."""
import json
import subprocess
import tempfile
import unittest

import test_parallel_context
from video_flow import (discussion_writer, parallel_context, parallel_prompt, production_prompt,
                        screening, task_context)
from video_flow.av_media import sha
from video_flow.store import Conflict


class SceneCraftTests(unittest.TestCase):
    job = dict(id='job', script_id='v1')
    project = dict(id='p', path='/unused', api_seconds=8, duration_mode='dynamic')

    def test_isolated_writer_gets_the_method_without_service_access(self):
        message = dict(role='user', content='逐字保留，先讨论台词。')
        text = discussion_writer._prompt([message], '他说“我去”。', self.project)
        brief, data = text.rsplit('\n', 1)
        self.assertIn('尾音', brief)
        self.assertIn('抢话', brief)
        self.assertIn('只换接话早晚', brief)
        self.assertEqual(json.loads(data)['messages'], [message])
        for term in ('禁止使用工具', '保真转写', '逐字台词', '跨场呼应', '短戏不强塞', '听到哪个词'):
            self.assertIn(term, brief)
        for term in ('scene-craft.md', 'callbacks', self.project['path']):
            self.assertNotIn(term, text)

    def test_short_checklist_and_guide_both_teach_the_current_role(self):
        stages = {
            '剧本': ('按对象试读', '换接话早晚', '仅 film_review=1', 'creative.story.callbacks', 'setup_cue', 'payoff_cue',
                   'change', '前后两拍', 'action、cut'),
            '分镜': ('字头排到收声', 'bridge_seconds', 'delivery_notes', 'gap_to_next', 'delivery_literal_in_prompt',
                   '说者、听者或物件', '交接证据', 'setup_cue', 'payoff_cue', 'screen_plan.callbacks',
                   'screen_plan.coverage', '上镜末帧', '换焦',
                   'screen_plan.exchanges', '余量不等于反应已演出'),
            '首帧': ('透窗和倒影', '识别物', '镜面、影子', '未附图', '主光来源', '实际出图提示', '临时伤妆'),
            '视频': ('起句与气口', '谁先动', '尾音', '省略', '不能凭抽帧', '不重拍', '不新增首拍依赖'),
            '剪辑': ('bridge_seconds', 'bridge_plan', '切前两帧', 'bgm.cues', 'music_plan', '并看两处实片', '环境声', '试换一个切点', '--plan-only', 'callback_plan', '不猜时标',
                   '无配乐、先入和后入', '字幕跨切不能证明声音跨切'),
        }
        self.assertEqual(tuple(stages), production_prompt.STAGES)
        for stage, checks in stages.items():
            with self.subTest(stage=stage):
                focus = [dict(stage=stage, target=True, id='s1', version=1, script_id='v1')]
                task = production_prompt.build(self.project, self.job, '/unused', '/engine',
                                               stage=stage, focus=focus)
                guide = production_prompt.guide('p', stage, api_seconds=8, duration_mode='dynamic')
                for text in (task, guide):
                    self.assertEqual(text.count('references/scene-craft.md'), 1)
                    for term in ('保真转写', *checks):
                        self.assertIn(term, text)
                    if stage in ('剧本', '分镜'):
                        self.assertIn('ref、剧本原文 quote 和 observation', text)
                if stage != '剧本':
                    self.assertNotIn('可写 creative.story.callbacks', task)
                self.assertIn('禁止自动重拍', task)

    def test_scene_design_precedes_first_shoot_and_uses_existing_handoffs(self):
        writer=discussion_writer._prompt([dict(role='user',content='请写一场门外的戏')], '', self.project)
        self.assertIn('固定物',writer)
        self.assertIn('谁只闻其声',writer)
        self.assertNotIn('freeze_at',writer)
        for stage, terms in {
            '剧本':('固定地标','可见结果'),
            '分镜':('handoffs[].match','画面左右','land:true','落定秒','edit.freeze_at','edit.black_at'),
            '首帧':('画外人','空位','items[].prompt'),
            '视频':('画外人','落点','实际请求'),
            '剪辑':('picture_frames','实际入点')
        }.items():
            text=production_prompt.scene_craft(stage)
            for word in terms:
                self.assertIn(word,text)
            self.assertNotIn('加急',text)
        self.assertIn('action、cut',production_prompt._paper_instructions('p','s'))

    def test_new_project_uses_the_same_first_frame_as_the_engine(self):
        from video_flow import art_plan, compatibility, engine
        from video_flow.store import Store
        if 'shot_design_v1' not in compatibility.status()['features']:
            self.skipTest('requires paired shot design engine')
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            project_id = store.create('夜班', 5, '9:16', 1)['id']
            script = store.save_draft(project_id, 'B001 值班员听见门外敲门声。')
            store.confirm_script(project_id, script, 'confirm')
            root = engine.prepare(store.get(project_id))
            config = json.loads((root/'project.json').read_text())
            self.assertEqual(config.get('shot_design'), 1)
            self.assertTrue(config['subtitles']['burn'])
            frame = dict(id='F1', kind='frame', prompt='值班员一人，门关着。', references=[])
            (root/'assets.json').write_text(json.dumps(dict(items=[frame])))
            plan = art_plan._plan(root, 'F1')
            planned = plan['prompt']
            self.assertIn('画外人不入镜', planned)
            self.assertIn('不叠字幕', planned)
            self.assertEqual(planned.count(frame['prompt']), 1)
            direct = json.loads(subprocess.check_output([
                engine.python_binary(), '-B', str(engine.ENGINE/'skills/nc-drama/scripts/art.py'),
                'plan', str(root), 'F1'], cwd=root, env=engine.environment(provider=False)))
            self.assertEqual(direct['prompt'], planned)
            self.assertEqual(direct['fingerprint'], plan['fingerprint'])

    def test_design_the_obstacle_and_payoff_before_shooting(self):
        writer = discussion_writer._prompt([dict(role='user', content='写一场戏')], '', self.project)
        self.assertIn('先让观众看到障碍', writer)
        for stage, words in {
            '剧本': ('障碍','改选'),
            '分镜': ('步数','伸手够到','sound.clean','score_configured','结果声'),
            '首帧': ('间距','最宽'),
            '视频': ('提前响起','改变了主意'),
            '剪辑': ('score_status','dialogue_edit','实听 lines 优先')
        }.items():
            for word in words:
                self.assertIn(word,production_prompt.scene_craft(stage))

    def test_parallel_roles_receive_the_same_pair_but_cannot_rewrite_it(self):
        fixture = test_parallel_context.ParallelContextTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        project = fixture.store.get(fixture.pid)
        old = fixture.read(parallel_context.basis)
        pair = dict(setup='B001', payoff='B003', setup_cue='推门', payoff_cue='递给乙一条毛巾',
                    change='从开门迎客到发现对方冒雨来访，主动递毛巾')
        fixture.save('project', dict(fixture.config, film_review=1))
        fixture.creative['story']['callbacks'] = [pair]
        fixture.save('creative', fixture.creative)
        with fixture.store.connect(fixture.path, True) as db:
            fixture.store.event(db, 'creative_write', dict(script_id='v1', target='creative.json',
                                after_sha256=sha(fixture.root/'creative.json')), 'completed')
        basis = fixture.read(parallel_context.basis)
        self.assertNotEqual(basis, old)
        for stage, sid, focus in (('分镜', fixture.a, '说者、听者或物件'), ('首帧', fixture.c, '镜面、影子')):
            job = dict(self.job, segment_id=sid, segment_version=1)
            details = dict(basis=basis, stage=stage, segment_script_id='v1')
            args = (fixture.store, project, job, fixture.root)
            text = parallel_prompt.worker(*args, details, engine='/custom')
            for term in (focus, '/custom/skills/', pair['change'], '外段按共享计划只读比对', '禁用付费视频'):
                self.assertIn(term, text)
            if stage == '分镜':
                self.assertIn('screen_plan.exchanges', text)
                self.assertIn('screen_plan.callbacks', text)
            self.assertNotIn('可写 creative.story.callbacks', text)
            with self.assertRaises(Conflict):
                parallel_prompt.worker(*args, dict(details, basis=old))

    def test_restricted_reviews_and_first_impression_remain_separate(self):
        bound = task_context._bound_review(self.project, self.job, '/unused', '/engine')
        self.assertIn('镜面、影子', bound)
        self.assertIn('禁止生成', bound)
        edited = task_context._continuation(None, 'p', dict(action='review_edit',
                    preview_asset_id='cut', cut_mode='source_decisions'))
        for term in ('专业复看', '不代填首看反馈', '不再导出', '只能 fail 或 uninspected'):
            self.assertIn(term, edited)
        first = screening._prompt([0, 1], 2)
        for term in ('scene-craft.md', 'callbacks', 'callback_plan', '专业复看', '跨场呼应'):
            self.assertNotIn(term, first)
