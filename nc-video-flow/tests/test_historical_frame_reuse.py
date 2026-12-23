"""A new storyboard may adopt bytes from a previously rejected take without erasing its origin."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import art_bind, art_import, art_plan
from video_flow.store import Conflict, Store
from video_flow.visual_observation import _bound_frame


class HistoricalFrameReuseTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=Store(tmp.name)
        p=self.store.create('旧图复用',5,'9:16',0)
        self.pid=p['id']
        script=self.store.save_draft(self.pid,'剧本')
        self.store.confirm_script(self.pid,script,'confirm')
        seg=self.store.add_segment(self.pid,dict(position=1,title='第一段',start=0,end=5))
        shot=self.store.add_shot(self.pid,seg,dict(position=1,title='持扇',engine_id='S001'))
        self.root=Path(p['path'])/'production'
        (self.root/'assets').mkdir(parents=True)
        (self.root/'project.json').write_text('{"ratio":"9:16","style":"test"}')
        self.board=self.root/'shots.json'
        self.board.write_text('{"shots":[{"id":"S001","action":"持扇","art_refs":[]}]}')
        self.file=self.root/'assets.json'
        self.file.write_text('{"items":[{"id":"F001","kind":"frame","prompt":"old","references":[]}]}')
        self.store.review(self.pid,seg,'分镜','pass','测试分镜',version=1,script_id=script,require_engine=True)
        self.store.set_stage(self.pid,seg,'首帧',1,require_engine=True)
        self.args=(self.store,self.pid,seg,shot,2,script,'F001')
        old=art_plan.create(*self.args,'original')
        data=b'fixture'
        sample={'bytes':data,'sha256':hashlib.sha256(data).hexdigest(),'extension':'.png'}
        with patch('video_flow.art_import.inspect_source',return_value=sample):
            result=art_import.create(self.store,self.pid,'frame',script,'F001',old['id'],'fixture.png',
                                     self.sha(self.file),'import',seg,shot,2)
        self.cid=result['candidate_id']
        self.original=self.item()['candidates'][0]
        self.image=self.root/self.original['file']
        self.store.rollback(self.pid,seg,'分镜',2,'旧图扇向不合，改交接')
        library=json.loads(self.file.read_text())
        library['items'][0]['prompt']='turn before cut'
        self.file.write_text(json.dumps(library))
        self.store.review(self.pid,seg,'分镜','pass','新分镜测试',version=3,script_id=script,require_engine=True)
        self.store.set_stage(self.pid,seg,'首帧',3,require_engine=True)
        self.args=(self.store,self.pid,seg,shot,4,script,'F001')

    @staticmethod
    def sha(file):
        return hashlib.sha256(file.read_bytes()).hexdigest()

    def item(self):
        return json.loads(self.file.read_text())['items'][0]

    def plan(self):
        return art_plan.create(*self.args,'reuse',reuse=True,note='已核对扇尖向下起幅',candidate_id=self.cid)

    def select(self,plan):
        return art_bind.select_candidate(*self.args,plan['id'],plan['candidate_id'],self.sha(self.file),
                                         '提腕后羽尖斜向右下','choose')

    def test_reuse_requires_selection_then_current_binding_and_fresh_review(self):
        previous=self.sha(self.file)
        plan=self.plan()
        self.assertEqual(previous,self.sha(self.file))
        self.assertEqual(plan['source_candidate_id'],self.cid)
        self.assertNotEqual(plan['candidate_id'],self.cid)
        self.assertEqual(plan,self.plan())
        with self.assertRaises(Conflict):
            art_bind.bind(*self.args,self.sha(self.board),'bind',plan['id'])
        with self.assertRaises(Conflict):
            self.select({**plan,'candidate_id':self.cid})
        self.select(plan)
        self.assertEqual(plan,self.plan())
        item=self.item()
        self.assertEqual(item['selected'],plan['candidate_id'])
        old,new=item['candidates']
        self.assertEqual(old,self.original)
        self.assertEqual((new['source'],new['source_candidate_id'],new['source_plan_id']),
                         ('reuse',old['id'],old['flow_plan_id']))
        self.assertEqual((new['file'],new['sha256']),(old['file'],old['sha256']))
        self.assertEqual(list((self.root/'assets').iterdir()),[self.image])
        self.assertEqual(len(self.store.events(self.pid,'art_import')),1)
        art_bind.bind(*self.args,self.sha(self.board),'bind',plan['id'])
        data=_bound_frame(*self.args[:-1])
        self.assertEqual(data['sha256'],old['sha256'])
        p=self.store.get(self.pid)
        self.assertFalse(any(r['stage']=='首帧' for r in p['reviews']))
        self.assertEqual(p['segments'][0]['media']['passed_images'],0)
        self.assertEqual(p['segments'][0]['media']['images'],1)

    def test_rejects_unverified_sources_and_incompatible_inputs(self):
        with self.assertRaises(ValueError):
            art_plan.create(*self.args,'bad',candidate_id=self.cid)
        with self.assertRaises(ValueError):
            art_plan.create(*self.args,'bad',reuse=True,candidate_id=self.cid)
        with self.assertRaises(Conflict):
            art_plan.create(*self.args,'bad',reuse=True,note='已看图',candidate_id='Awrong')
        before=self.file.read_text()
        library=json.loads(before)
        library['items'][0]['ratio']='16:9'
        self.file.write_text(json.dumps(library))
        with self.assertRaisesRegex(Conflict,'画幅'):
            self.plan()
        self.file.write_text(before)
        with self.store.connect(self.root.parent,True) as db:
            db.execute("UPDATE events SET state='conflict' WHERE kind='art_import'")
        with self.assertRaises(Conflict):
            self.plan()

    def test_rejects_changed_file_before_select_or_plan_replay(self):
        plan=self.plan()
        self.image.write_bytes(b'changed')
        with self.assertRaises(Conflict):
            self.plan()
        with self.assertRaises(Conflict):
            self.select(plan)
        self.assertEqual(self.item()['candidates'],[self.original])
        self.assertFalse(self.store.events(self.pid,'art_frame_select'))

    def test_same_inputs_reuse_original_candidate_id(self):
        library=json.loads(self.file.read_text())
        library['items'][0]['prompt']='old'
        self.file.write_text(json.dumps(library))
        plan=self.plan()
        self.assertEqual(plan['candidate_id'],self.cid)
        self.select(plan)
        self.assertEqual(len(self.item()['candidates']),1)
