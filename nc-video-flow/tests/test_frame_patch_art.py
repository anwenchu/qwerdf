"""Scoped frame repair with a previously filmed sibling. No generation or network."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import art_bind, art_import, art_plan, frame_candidates, frame_patch, storyboard_write
from video_flow.engine import write_atomic
from video_flow.store import Conflict, Store


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


class FramePatchArt(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=Store(tmp.name)
        p=self.store.create('单镜补图',10,'9:16',0)
        self.pid=p['id']
        self.path=Path(p['path'])
        self.root=self.path/'production'
        (self.root/'assets').mkdir(parents=True)
        self.library=self.root/'assets.json'
        self.board=self.root/'shots.json'
        self.old=b'original'
        self.new=b'new shot image'
        (self.root/'assets/old.png').write_bytes(self.old)
        (self.root/'assets/filmed.png').write_bytes(b'approved sibling frame')
        (self.root/'film.mp4').write_bytes(b'approved sibling take')
        self.peer=dict(id='A',first_frame='assets/filmed.png',art_refs=['F_A'],selected_take='take-a')
        self.target=dict(id='B',first_frame='assets/old.png',art_refs=['F_B','shared'],action='双手接伞')
        self.board.write_text(json.dumps(dict(shots=[self.peer,self.target])))
        (self.root/'tasks.json').write_text(json.dumps(dict(takes=[dict(id='take-a',shot_id='A',status='approved')])))
        (self.root/'workflow.json').write_text('{"plan":{}}')
        (self.root/'project.json').write_text('{}')
        self.previous=dict(id='old',file='assets/old.png',status='approved',fingerprint='approved-design',
                           sha256=digest(self.old),flow_plan_id='prior-plan')
        self.peer_art=dict(id='F_A',kind='frame',selected='approved-sibling')
        self.library.write_text(json.dumps(dict(items=[self.peer_art,dict(id='F_B',kind='frame',
                                selected='old',prompt='接伞',references=[],candidates=[self.previous])])))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET script_id='v',state='制作中'")
            db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,version)
                VALUES('s',1,'风雨',0,10,'视频','blocked','v',3)""")
            for i,shot in enumerate('AB',1):
                db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,'s',?,?,?)",
                           ('h'+shot,i,shot,shot))
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,engine_take,created,updated)
                VALUES('video-a','s','hA','video','completed','v',3,'take-a','t','t')""")
            for aid,shot,kind,file,version in (('vid','hA','video','film.mp4',3),('peer','hA','image','assets/filmed.png',2),
                                               ('old','hB','image','assets/old.png',2)):
                db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,created)
                    VALUES(?,'s',?,?,?,'v',?,'selected','t')""",(aid,shot,kind,'production/'+file,version))
            project=db.execute('SELECT * FROM project').fetchone()
            sha=self.store.storyboard_hash(db,self.path,project,'s',required=True)
            db.execute("""INSERT INTO reviews(id,segment_id,stage,verdict,evidence,script_id,segment_version,created,engine_hash)
                VALUES('r','s','分镜','pass','已审','v',1,'t',?)""",(sha,))
            _,_,_,info=frame_patch._inputs(db,self.path,'s','hB',3,'v')
            info.update(id='patch-b',segment_id='s',shot_id='hB',script_id='v',segment_script_id='v',version=3)
            self.store.event(db,'frame_patch',info,'pending',info['id'])
        mocks=(patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}),
               patch.object(art_plan,'_plan',side_effect=lambda *a:dict(fingerprint='approved-design',references=[])),
               patch.object(art_bind,'_approved',side_effect=self.approved),
               patch.object(art_import,'inspect_source',side_effect=self.source))
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        self.args=(self.store,self.pid,'s','hB',3,'v','F_B')

    def approved(self,root,asset_id):
        item=next(x for x in json.loads(self.library.read_bytes())['items'] if x['id']==asset_id)
        return next(c for c in item['candidates'] if c['id']==item['selected'])

    def source(self,*args):
        return dict(bytes=self.new,sha256=digest(self.new),extension='.png')

    def load(self,plan,key='load'):
        return art_import.create(self.store,self.pid,'frame','v','F_B',plan,'drafts/frame.png',
                                 digest(self.library.read_bytes()),key,'s','hB',3)

    def prepare(self):
        plan=art_plan.create(*self.args,'plan')
        self.assertEqual(plan['frame_patch_id'],'patch-b')
        self.assertNotIn('existing_candidates',plan)
        candidate=self.load(plan['id'])['candidate_id']
        self.assertEqual(self.approved(self.root,'F_B'),self.previous)
        replay=art_plan.create(*self.args,'plan')
        self.assertEqual([c['id'] for c in replay['existing_candidates']],[candidate])
        with self.store.connect(self.path) as db:
            rows,_=frame_candidates.list_candidates(db,dict(path=self.path))
            self.assertEqual([(c['candidate_id'],c['frame_patch_id']) for c in rows],[(candidate,'patch-b')])
        art_bind.select_candidate(*self.args,plan['id'],candidate,digest(self.library.read_bytes()),'看图核对手势','select')
        return (*self.args,digest(self.board.read_bytes()),'bind',plan['id'])

    def assert_preserved(self,patch_id='patch-b'):
        board=json.loads(self.board.read_bytes())['shots']
        library=json.loads(self.library.read_bytes())['items']
        self.assertEqual(board[0],self.peer)
        self.assertEqual(library[0],self.peer_art)
        self.assertEqual(library[1]['candidates'][0],self.previous)
        self.assertEqual(board[1]['art_refs'],self.target['art_refs'])
        self.assertEqual(board[1]['frame_history'],['assets/old.png'])
        self.assertEqual((self.root/board[1]['first_frame']).read_bytes(),self.new)
        self.assertEqual((self.root/'assets/old.png').read_bytes(),self.old)
        with self.store.connect(self.path) as db:
            self.assertEqual(tuple(db.execute('SELECT stage,version FROM segments').fetchone()),('视频',3))
            self.assertEqual(tuple(db.execute('SELECT state,engine_take FROM jobs').fetchone()),('completed','take-a'))
            states=dict(db.execute('SELECT id,state FROM assets'))
            self.assertEqual([states[k] for k in ('old','peer','vid')],['historical','selected','selected'])
            self.assertEqual(len(states),4)
            self.assertEqual(db.execute("SELECT segment_version FROM assets WHERE state='candidate'").fetchone()[0],3)
            self.assertEqual(frame_patch.require_target(db,self.path,'s','hB',3,'v')['id'],patch_id)

    def next_round(self,number):
        """Model a reviewed rejection with a fresh patch and the original binding."""
        with self.store.connect(self.path,True) as db:
            current=frame_patch.active(db,'s')
            candidate=json.loads(self.library.read_bytes())['items'][1]['candidates'][-1]
            self.assertEqual(candidate['status'],'downloaded')
            feedback=dict(sha256=candidate['sha256'],candidate_id=candidate['id'],plan_id=candidate['flow_plan_id'],
                          image_path='production/'+candidate['file'],patch_id=current['id'],
                          evidence='握伞方向不对，须将手移到伞柄外侧',review_id='review-'+str(number-1))
            db.execute("UPDATE events SET state='iterated' WHERE id=?",(current['id'],))
            entry=dict(current,id='patch-b-r'+str(number),round=number,feedback=[*current.get('feedback',[]),feedback])
            self.store.event(db,'frame_patch',entry,'pending',entry['id'])

    def test_round_has_only_one_plan_and_one_import_even_with_new_keys(self):
        plan=art_plan.create(*self.args,'plan')
        self.assertEqual(plan['frame_patch_round'],1)
        self.assertEqual(art_plan.create(*self.args,'resumed'),plan)
        first=self.load(plan['id'])
        self.new=b'second image in same round'
        with self.assertRaisesRegex(Conflict,'一张'):
            self.load(plan['id'],'new-import')
        retry=art_plan.create(*self.args,'resumed-again')
        self.assertEqual([c['id'] for c in retry['existing_candidates']],[first['candidate_id']])
        self.assertEqual(len(self.store.events(self.pid,'art_plan')),1)
        self.assertEqual(len(self.store.events(self.pid,'art_import')),1)
        (self.root/retry['existing_candidates'][0]['file']).write_bytes(b'changed')
        with self.assertRaisesRegex(Conflict,'不能重新出图'):
            art_plan.create(*self.args,'after-change')

    def test_fresh_plan_and_candidate_each_round_and_only_final_binding(self):
        plans=[]
        candidates=[]
        images=[]
        for n in range(1,4):
            if n>1:self.next_round(n)
            plan=art_plan.create(*self.args,'plan'+str(n))
            self.assertEqual(plan['frame_patch_round'],n)
            self.assertNotIn('existing_candidates',plan)
            self.assertNotIn(plan['id'],plans)
            original=self.library.read_bytes()
            for index,(old,candidate,image) in enumerate(zip(plans,candidates,images),1):
                with self.assertRaises(Conflict):
                    art_plan.create(*self.args,'plan'+str(index))
                self.new=b'unrelated'
                with self.assertRaises(Conflict):
                    self.load(old,'use-old-plan')
                self.new=image
                with self.assertRaisesRegex(Conflict,'未通过复审'):
                    self.load(plan['id'],'old-bytes')
                with self.assertRaises(Conflict):
                    art_bind.select_candidate(*self.args,old,candidate,digest(original),'旧轮次','stale')
                with self.assertRaises(Conflict):
                    art_bind.select_candidate(*self.args,plan['id'],candidate,digest(original),'旧候选','stale')
            self.assertEqual(self.library.read_bytes(),original)
            self.assertEqual(self.approved(self.root,'F_B'),self.previous)
            self.new=f'new image {n}'.encode()
            plans.append(plan['id'])
            images.append(self.new)
            candidates.append(self.load(plan['id'],'load'+str(n))['candidate_id'])
        with self.store.connect(self.path) as db:
            rows,_=frame_candidates.list_candidates(db,dict(path=self.path))
            self.assertEqual([c['frame_patch_round'] for c in rows],[1,2,3])
            self.assertEqual([c['candidate_id'] for c in rows],candidates)
        art_bind.select_candidate(*self.args,plans[-1],candidates[-1],digest(self.library.read_bytes()),'第三轮手势接上','select')
        art_bind.bind(*self.args,digest(self.board.read_bytes()),'bind',plans[-1])
        self.assert_preserved('patch-b-r3')
        self.assertEqual(len(self.store.events(self.pid,'art_bind','completed')),1)
        self.assertEqual(len(self.store.events(self.pid,'art_import','completed')),3)

    def test_old_import_retry_does_not_impersonate_the_new_round(self):
        plan=art_plan.create(*self.args,'plan')['id']
        expected=digest(self.library.read_bytes())
        args=(self.store,self.pid,'frame','v','F_B',plan,'drafts/frame.png',expected,'load','s','hB',3)
        self.assertEqual(art_import.create(*args),art_import.create(*args))
        self.next_round(2)
        with self.assertRaisesRegex(Conflict,'旧轮次'):
            art_import.create(*args)

    def test_only_one_new_binding_keeps_sibling_history_and_old_media(self):
        args=self.prepare()
        result=art_bind.bind(*args)
        self.assertEqual(art_bind.bind(*args),result)
        self.assert_preserved()
        with self.assertRaises(Conflict):
            art_bind.bind(*self.args,digest(self.board.read_bytes()),'again',args[-1])
        with self.assertRaises(Conflict):
            art_plan.create(*self.args,'another')

    def test_interrupted_binding_uses_the_same_scope_and_does_not_rewrite_files(self):
        args=self.prepare()
        def interrupted(file,content):
            write_atomic(file,content)
            raise OSError('interrupted')
        with patch.object(art_bind,'write_atomic',side_effect=interrupted),self.assertRaises(OSError):
            art_bind.bind(*args)
        after=self.board.read_bytes()
        self.assertEqual(len(self.store.events(self.pid,'art_bind','pending')),1)
        storyboard_write.recover(self.store)
        self.assertEqual(after,self.board.read_bytes())
        self.assertEqual(len(self.store.events(self.pid,'art_bind','completed')),1)
        self.assert_preserved()

    def test_patch_cannot_reuse_or_steal_frame(self):
        with self.assertRaises(Conflict):
            art_plan.create(*self.args,'reuse',True,'复用原图')
        for shot,asset in [('hA','F_A'),('hB','F_A')]:
            with self.assertRaises(Conflict):
                art_plan.create(self.store,self.pid,'s',shot,3,'v',asset,'other')
        self.new=self.old
        plan=art_plan.create(*self.args,'plan')
        with self.assertRaises(Conflict):
            self.load(plan['id'])
        self.assertEqual(self.store.events(self.pid,'art_import'),[])
        board=json.loads(self.board.read_bytes())
        board['shots'][0]['art_refs'].append('F_B')
        self.board.write_text(json.dumps(board))
        with self.assertRaises(Conflict):
            art_plan.create(*self.args,'shared')

    def test_missing_import_or_selection_receipt_fails_closed(self):
        args=self.prepare()
        for kind in ('art_import','art_frame_select'):
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE events SET state='conflict' WHERE kind=?",(kind,))
            with self.assertRaises(Conflict):
                art_bind.bind(*args)
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind=?",(kind,))
        self.assertEqual(self.store.events(self.pid,'art_bind'),[])
