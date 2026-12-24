"""Exercise the existing handoff without requesting any media."""
import json
import unittest
from unittest.mock import patch

import test_api_seconds
from test_scene_director import sha
from video_flow import creative_write, paper_cut, production_prompt, storyboard_write, work_context


class PaperPerformance(unittest.TestCase):
    def test_crew_uses_skills_in_its_actual_stage_prompt(self):
        with patch('video_flow.skill_text.brief', side_effect=lambda role: '['+role+']'):
            before = production_prompt.scene_craft('剧本')
            for role in ('producer','writer','director','post','art','review'):
                self.assertIn('['+role+']', before)
            self.assertIn('[post]', production_prompt.scene_craft('分镜'))
            self.assertNotIn('[writer]', production_prompt.scene_craft('首帧'))

    def test_fixed_take_inherits_only_the_chosen_performance_on_the_right_clocks(self):
        f=test_api_seconds.ApiSecondsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        pid, v, root, plan = f.project()
        cfg=root/'project.json'
        config=json.loads(cfg.read_text())
        config['characters']=[dict(id='C01', name='店员', description='卷发、旧衬衣', voice='男声，普通话。')]
        cfg.write_text(json.dumps(config))
        a,b=plan['segments'][0]['shots']
        a.update(visual='空走廊',camera='跟到转角才看见人',setup=dict(framing='走廊中景',cast={}),
                 cinema=dict(staging='转角后的保安',focus='转角后的保安'),execution=dict(cues=[]))
        b.update(setup=dict(framing='眼高近景',cast={'C01':'face'},portraits={'C01':'微偏右，左眉疤痕清楚'}),
                 visual='店员朝门站着',camera='固定',performance=[dict(character='C01',trigger='听见门响',behavior='店员放下抹布')],
                 dialogue=[dict(speaker='C01',text='谁？',at=.5,until=1.2,delivery_notes='压低声音，尾字上扬')],
                 execution=dict(cues=[dict(at=.1,until=.45,play='C01')]),
                 sound=dict(ambience='门外雨声',music='只在后期加入',music_cue=dict(at=1.25,duration=.5)))
        sid=paper_cut.apply(f.store,pid,v,plan)['segments'][0]['id']
        creative = dict(version=1,script_sha256=plan['script_sha256'],characters=config['characters'],
                        story=dict(viewing_promise='敲门的是谁',expectation='来人会回答',effect='紧张',
                                   arc=dict(hook='B001',turn='B003',payoff='B004')),
                        beats=[dict(id='B00'+str(n)) for n in range(1,5)])
        creative_write.apply(f.store,pid,v,'missing',creative,'保留四拍','handoff')
        ctx=work_context.read(f.store,pid,sid)
        self.assertEqual(ctx['reference_plan']['definitions'][1]['prompt'],'微偏右，左眉疤痕清楚')
        self.assertEqual(ctx['take_list'][sid][1]['dialogue'],b['dialogue'])
        f.store.add_shots(pid,sid,dict(version=1,script_id=v,shots=[
            dict(position=i,title=k,engine_id=k) for i,k in enumerate(['A','B'],1)]))
        board=root/'shots.json'
        changes={k:dict(seconds=10,beat_refs=['B00'+str(i)],edit={'in':1,'out':end})
                 for i,(k,end) in enumerate([('A',5.5),('B',3)],1)}
        changes['B'].update(execution=dict(strategy='原声'),sound=dict(ambience='门外细雨'))
        storyboard_write.apply(f.store,pid,sid,1,v,sha(board),changes,'沿用拍前选择','paper')
        start,reply=json.loads(board.read_text())['shots']
        self.assertNotIn('保安',start['frame_prompt'])
        self.assertIn('保安',start['prompt'])
        self.assertEqual(reply['dialogue'][0]['at'],1.5)
        self.assertEqual(reply['execution']['cues'][0]['at'],1.1)
        self.assertEqual(reply['execution']['strategy'],'原声')
        self.assertEqual(reply['sound']['music_cue']['at'],1.25)
        self.assertIn('门外细雨',reply['prompt'])
        self.assertIn('压低声音，尾字上扬',reply['prompt'])
        self.assertIn('听见门响，店员放下抹布',reply['prompt'])
        self.assertNotIn('只在后期加入',reply['prompt'])
        self.assertNotIn('谁？',reply['frame_prompt'])
        self.assertEqual(b['dialogue'][0]['at'],.5)
