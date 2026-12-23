import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from video_flow.engine import ENGINE
from video_flow.scoped_preflight import validate


class ScopedPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.scripts=str(ENGINE/'skills/nc-drama/scripts');sys.path.insert(0,self.scripts)
        self.addCleanup(lambda:sys.path.remove(self.scripts));self.addCleanup(self.tmp.cleanup)
        (self.root/'script.md').write_text('B001 等候。\nB002 离开。\n')
        self.project={'ratio':'9:16','width':720,'height':1280,'fps':24,'target_seconds':4,'max_shot_seconds':15,
                      'audio_mode':'native','story_mode':'dialogue','characters':[],'creative_policy':None}
        shot={'id':'S001','beat_refs':['B001'],'seconds':2,'purpose':'等待','visual':'站台','action':'等待',
              'camera':'固定','start_state':'站着','end_state':'继续等待','characters':[],'dialogue':[],
              'prompt':'站台等待','edit':{'in':0,'out':2}}
        self.data={'script_sha256':hashlib.sha256((self.root/'script.md').read_bytes()).hexdigest(),
                   'required_beats':['B001','B002'],'shots':[shot,{'id':'S002','beat_refs':['B002'],'seconds':2}]}
        self.scope={'required_beats':['B001'],'start':0,'end':2}

    def test_other_unfinished_shot_does_not_block_current_segment(self):
        from check import validate as full_validate
        self.assertTrue(full_validate(self.root,self.project,self.data))
        validate(self.root,self.project,self.data,['S001'],self.scope)
        with self.assertRaisesRegex(ValueError,'全片清单'):
            validate(self.root,self.project,self.data,['S001'])

    def test_current_shot_and_global_script_are_still_checked(self):
        data=copy.deepcopy(self.data);data['shots'][0]['action']=''
        with self.assertRaisesRegex(ValueError,'S001.action'):validate(self.root,self.project,data,['S001'],self.scope)
        data=copy.deepcopy(self.data);data['required_beats']=['B001']
        with self.assertRaisesRegex(ValueError,'全片节拍'):validate(self.root,self.project,data,['S001'])
        with self.assertRaisesRegex(ValueError,'目标时长'):validate(self.root,{**self.project,'target_seconds':0},self.data,['S001'])
        with self.assertRaisesRegex(ValueError,'重复'):validate(self.root,self.project,self.data,['S001','S001'])

    def _v2_scene(self):
        from quality import STORY_FIELDS, BEAT_FIELDS, SOUND_FIELDS
        self.project.update(creative_version=2,creative_policy='enterprise-v1')
        body=dict(version=1,script_sha256=self.data['script_sha256'],characters=[],
                  story=dict.fromkeys(STORY_FIELDS,'隔离分段测试'),
                  beats=[dict(dict.fromkeys(BEAT_FIELDS,'隔离时窗测试'),id=beat)
                         for beat in self.data['required_beats']])
        (self.root/'creative.json').write_text(json.dumps(body))
        shot=self.data['shots'][0]
        cue=dict(at=.1,until=1.5,cue='车灯亮起')
        shot.update(performance=[],sound=dict.fromkeys(SOUND_FIELDS,'雨声'),end_state='灯亮，车未到',
                    prompt='站台空镜，车灯亮起，车未到',
                    cinema=dict.fromkeys(('scene','dramatic_change','staging','camera_motivation',
                                          'cut_motivation','reaction_time','screen_treatment'),'灯照进站台'),
                    execution=dict(strategy='固定机位',fallback='空镜',capability_evidence='离线测试',risk='low',cues=[cue]))
        edge={'from':'S001','to':'S002','type':'continuous','match':'车未到'}
        def check():
            (self.root/'workflow.json').write_text(json.dumps(dict(plan=dict(handoffs=[edge]))))
            validate(self.root,self.project,self.data,['S001'],self.scope)
        return shot,cue,edge,check

    def test_production_rechecks_v2_cue_clock_and_current_side_of_cut(self):
        _,cue,edge,check=self._v2_scene()
        check()  # The other segment's unfinished coverage does not hold this one up.
        cue['until']=2.4
        with self.assertRaisesRegex(ValueError,'截断'):check()
        cue['until']=1.5
        edge['match']='车已到'
        with self.assertRaisesRegex(ValueError,'S001→S002'):check()

    def test_v2_target_is_retained_duration_while_cues_keep_source_seconds(self):
        shot,cue,_,check=self._v2_scene()
        self.scope.update(start=7,end=10)
        shot.update(seconds=5,edit={'in':1,'out':4},timeline={'start':7,'end':10})
        cue.update(at=3.1,until=3.8)
        check()
        self.assertEqual(shot['seconds'],5)
        self.assertEqual(shot['edit'],{'in':1,'out':4})

    def test_v2_source_window_rejects_padding_and_implicit_out(self):
        shot,cue,_,check=self._v2_scene()
        cue.update(at=1.1,until=1.8)
        shot['edit']={'in':1}
        with self.assertRaisesRegex(ValueError,'edit.out'):
            check()
        shot['edit']['out']=3
        with self.assertRaisesRegex(ValueError,'超出可用原片'):
            check()

    def test_legacy_in_only_edit_keeps_old_duration_convention(self):
        self.data['shots'][0]['edit']={'in':1}
        validate(self.root,self.project,self.data,['S001'],self.scope)


if __name__=='__main__':unittest.main()
