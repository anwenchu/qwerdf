"""A video-stage frame repair never advances or rewinds the actual segment."""
import json
import os
import unittest
from unittest.mock import patch

import test_work_context
from video_flow import frame_patch
from video_flow.av_media import sha
from video_flow.store import Conflict
from video_flow.visual_attachments import manifest_digest
from video_flow.visual_observation import _board_scope_digest


OLD = 'j' + 'a'*32
CURRENT = 'j' + 'b'*32
OTHER = 'j' + 'c'*32


class FramePatchReviews(unittest.TestCase):
    def setUp(self):
        base = self.base = test_work_context.WorkContextTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.sid = base.video_segment()
        self.store, self.pid, self.v = base.store, base.pid, base.v
        self.path = base.store.path_for(base.pid)
        root = self.root = self.path / 'production'
        root.mkdir(exist_ok=True)
        board = {'shots':[dict(id='S003',first_frame='3.png',art_refs=['F3']),
                          dict(id='S006',first_frame='6.png',art_refs=['F6'])]}
        for name, data in [('project', {}), ('workflow', {}), ('tasks', {'takes':[]}), ('shots', board),
                           ('assets', {'items':[dict(id=i,kind='frame') for i in ('F3','F6')]})]:
            (root / (name+'.json')).write_text(json.dumps(data))
        for name in ('3.png', '6.png', 'new.png'):
            (root / name).write_bytes(name.encode())
        self.ids = ['S003', 'S006']
        self.scope = _board_scope_digest(board, self.ids, 2, ['F3','F6'])
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET state='制作中'")
            db.execute("UPDATE segments SET status='blocked',issue='修复中',video_issue='保留' WHERE id=?", (self.sid,))
            self.target, self.sibling = [r[0] for r in db.execute(
                'SELECT id FROM shots WHERE segment_id=? ORDER BY position', (self.sid,))]
            db.execute("UPDATE assets SET path='production/6.png' WHERE id='aS006'")
            self.evidence(db, 'S006', 'aS006', self.sibling, 4, '6.png', OLD, 'oS006')
            self.replace(db, self.target, 'patch1', CURRENT, 'new')
            self.launch(db, OTHER, 'patch-other')

    def replace(self, db, shot, patch_id, job, name, **extra):
        inputs = frame_patch._inputs(db,self.path,self.sid,shot,5,self.v)[-1]
        data = dict(inputs, id=patch_id,project_id=self.pid,script_id=self.v,segment_id=self.sid,
                    segment_script_id=self.v,shot_id=shot,version=5,source_job_id='job',reason='修正接切',**extra)
        self.store.event(db, 'frame_patch', data, 'pending', patch_id)
        board = json.loads((self.root / 'shots.json').read_text())
        ref = inputs['engine_shot']
        filename = name+'.png'
        (self.root / filename).write_bytes(filename.encode())
        board['shots'][self.ids.index(ref)]['first_frame'] = filename
        (self.root / 'shots.json').write_text(json.dumps(board))
        db.execute("UPDATE assets SET state='historical' WHERE id=?", ('a'+ref,))
        db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,created)
            VALUES(?,?,?,'image',?,?,5,'candidate','t')""", (name+'asset',self.sid,shot,'production/'+filename,self.v))
        self.evidence(db,ref,name+'asset',shot,5,filename,job,'obs'+name,patch_id)

    def launch(self, db, job, patch_id, oid='obsnew'):
        key = 'observe-' + job
        self.store.event(db,'local_continuation',dict(action='frame_patch',frame_patch_id=patch_id,segment_id=self.sid,
                         observation_ids=[oid],segment_ids=[self.sid]),'claimed',key)
        db.execute("""INSERT INTO jobs(id,kind,state,script_id,request_key,created,updated)
            VALUES(?,'codex','running',?,?,'t','t')""",(job,self.v,'local:'+key))
        self.store.event(db,'codex_launch',dict(job_id=job,script_id=self.v,run_id=self.v),'recorded','launch-'+job)

    def evidence(self, db, ref, asset, shot, version, file, job, oid, patch_id=None):
        root = self.root
        image = sha(root/file)
        obs = dict(segment_id=self.sid,shot_id=shot,engine_shot=ref,version=version,script_id=self.v,
                   asset_id=asset,image_path='production/'+file,sha256=image,result='observation_only',references=[],
                   board_scope_ids=self.ids,board_scope_sha256=self.scope,board_scope_version=2,
                   project_sha256=sha(root/'project.json'),library_sha256=sha(root/'assets.json'))
        binding = dict(engine_asset_id='F'+ref[-1],candidate_id='candidate',plan_id='plan',asset_sha256=image,
                       asset_path=obs['image_path'],asset_record_id=asset,segment_id=self.sid,shot_id=shot,
                       version=version,script_id=self.v)
        if patch_id:
            binding['frame_patch_id'] = patch_id
            binding['plan_id']='plan-'+patch_id
            binding['candidate_id']='candidate-'+patch_id
            obs.update(frame_patch_id=patch_id,candidate={k:binding[k] for k in ('engine_asset_id','candidate_id','plan_id')})
            self.store.event(db,'art_plan',dict(frame_patch_id=patch_id,engine_asset_id=binding['engine_asset_id'],
                             segment_id=self.sid,shot_id=shot,version=version,script_id=self.v),'recorded',binding['plan_id'])
            self.store.event(db,'art_import',dict(frame_patch_id=patch_id,request=dict(plan_id=binding['plan_id']),
                             candidate=dict(id=binding['candidate_id'],sha256=image)),'completed')
        self.store.event(db,'art_bind',binding,'completed',('bind-' if patch_id else 'prior-')+ref)
        manifest = [dict(path=file,sha256=image,observation_id=oid,asset_id=asset)]
        if patch_id:
            original = ref[-1]+'.png'
            manifest.append(dict(path=original,sha256=sha(root/original),frame_patch_id=patch_id))
            history=frame_patch.active(db,self.sid).get('feedback')
            if history:
                manifest.append(dict(path=history[-1]['image_path'],sha256=history[-1]['sha256'],frame_patch_id=patch_id))
        digest = manifest_digest(manifest)
        for suffix, data in [('spec',dict(visual_attachment_manifest=manifest)),('attachments',dict(manifest_sha256=digest))]:
            (self.path/'drafts'/f'codex-{job}.{suffix}.json').write_text(json.dumps(dict(data,job_id=job)))
        if version == 4:
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,created,updated)
                VALUES(?,'codex','completed',?,'t','t')""",(job,self.v))
            link = dict(review_id='rS006',job_id=job,observation_id=oid,image_sha256=image,manifest_sha256=digest)
            db.executemany("UPDATE events SET payload=? WHERE id=?", [(json.dumps(obs),oid),(json.dumps(link),'lS006')])
        else:
            self.store.event(db,'visual_observation',obs,'completed',oid)
            self.launch(db,job,patch_id,oid)

    def review(self, overall=False, **updates):
        data = dict(version=5,script_id=self.v,require_engine=True,job_id=CURRENT,verdict='pass',evidence='核查了前后视线方向与手势')
        if not overall:
            data.update(shot_id=self.target,visual_job_id=CURRENT,visual_observation_id='obsnew')
        with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0'):
            return self.store.review(self.pid,self.sid,'首帧',**dict(data,**updates))

    def segment(self, db):
        return db.execute("SELECT * FROM segments WHERE id=?", (self.sid,)).fetchone()

    def problem(self):
        with self.store.connect(self.path) as db:
            p = db.execute("SELECT * FROM project").fetchone()
            return self.store.completed_frame_review_problem(db,self.path,p,self.segment(db),4)

    def test_only_patched_frame_and_cut_need_new_receipts(self):
        self.assertTrue(self.problem())
        with self.assertRaises(Conflict):
            self.review(True)
        shot = self.review()
        self.assertTrue(self.problem())
        with self.store.connect(self.path,True) as db:
            self.launch(db, 'j'+'d'*32, 'patch1')
        cut = self.review(True,job_id='j'+'d'*32)
        self.assertEqual(self.problem(), '')
        self.assertFalse(self.base.context(self.sid).get('frame_handoff'))
        with self.store.connect(self.path,True) as db:
            seg = self.segment(db)
            self.assertEqual(tuple(seg[k] for k in ('stage','version','status','issue','video_issue')),
                             ('视频',5,'blocked','修复中','保留'))
            self.assertEqual(db.execute("SELECT count(*) FROM reviews WHERE shot_id=?", (self.sibling,)).fetchone()[0],1)
            self.store.event(db,'engine_review',dict(stage='art',segment_id=self.sid,version=5,
                             script_id=self.v,segment_script_id=self.v),'completed','art-review')
            proof = frame_patch._verify_completion(self.store,db,self.path,db.execute('SELECT * FROM project').fetchone(),
                                                   frame_patch.active(db,self.sid),dict(id='j'+'d'*32))
            self.assertEqual((proof['shot_review_id'],proof['segment_review_id'],proof['asset_id']),(shot,cut,'newasset'))
            db.execute("UPDATE events SET state='completed' WHERE id='patch1'")
        self.assertEqual(self.problem(), '')
        handoff = self.base.context(self.sid)['frame_handoff']
        self.assertEqual((handoff['advance_id'],handoff['segment_review_id'],handoff['patch_id']),
                         ('advance-'+self.sid+'-v5',cut,'patch1'))
        self.assertEqual([(s['review_id'],s['version']) for s in handoff['shots']], [(shot,5),('rS006',4)])
        with self.assertRaises(Conflict):
            self.review()
        self.store.review(self.pid,self.sid,'视频','fail','新的视频问题',self.target,5,self.v)
        self.assertEqual(self.problem(),'')
        self.assertEqual(self.base.context(self.sid)['frame_handoff'],handoff)

    def test_two_repairs_in_one_video_version_preserve_the_first_and_replace_the_cut(self):
        first = self.review()
        self.review(True)
        next_job = 'j'+'e'*32
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE id='patch1'")
            self.replace(db,self.sibling,'patch2',next_job,'new6')
        with self.assertRaises(Conflict):
            self.review(True)
        second = self.review(shot_id=self.sibling,visual_job_id=next_job,job_id=next_job,visual_observation_id='obsnew6')
        self.assertTrue(self.problem())
        latest = self.review(True,job_id=next_job)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE id='patch2'")
        self.assertEqual(self.problem(),'')
        handoff = self.base.context(self.sid)['frame_handoff']
        self.assertEqual([(s['review_id'],s['version']) for s in handoff['shots']],[(first,5),(second,5)])
        self.assertEqual((handoff['segment_review_id'],handoff['patch_id']),(latest,'patch2'))

    def test_observation_before_binding_must_match_candidate_and_sha(self):
        spec = self.path / 'drafts' / f'codex-{CURRENT}.spec.json'
        data = json.loads(spec.read_text())
        manifest = data['visual_attachment_manifest']
        del manifest[0]['asset_id']
        spec.write_text(json.dumps(data))
        (self.path / 'drafts' / f'codex-{CURRENT}.attachments.json').write_text(
            json.dumps(dict(job_id=CURRENT,manifest_sha256=manifest_digest(manifest))))
        with self.store.connect(self.path,True) as db:
            binding = json.loads(db.execute("SELECT payload FROM events WHERE id='bind-S003'").fetchone()[0])
            db.execute("DELETE FROM events WHERE id='bind-S003'")
            candidate = {k:binding[k] for k in ('engine_asset_id','candidate_id','plan_id')}
            db.execute("""UPDATE events SET payload=json_set(json_remove(payload,'$.asset_id'),'$.candidate',json(?))
                          WHERE id='obsnew'""", (json.dumps(candidate),))
        with self.assertRaises(Conflict):
            self.review()
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'art_bind',binding,'completed','bind-S003')
        shot = self.review()
        self.review(True)
        self.assertEqual(self.problem(),'')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE id='patch1'")
        handoff = self.base.context(self.sid)['frame_handoff']['shots'][0]
        self.assertEqual((handoff['asset_id'],handoff['review_id']),('newasset',shot))
        for key in ('candidate_id','asset_sha256','plan_id','engine_asset_id'):
            with self.subTest(key=key):
                with self.store.connect(self.path,True) as db:
                    db.execute("UPDATE events SET payload=? WHERE id='bind-S003'",
                               (json.dumps(dict(binding,**{key:'changed'})),))
                self.assertTrue(self.problem())
                self.assertFalse(self.base.context(self.sid).get('frame_handoff'))

    def test_no_manual_foreign_or_replayed_evidence(self):
        for bad in (dict(job_id=None),dict(job_id=OTHER,visual_job_id=OTHER),dict(visual_job_id=OLD),
                    dict(require_engine=False),dict(shot_id=self.sibling),dict(version=4),
                    dict(visual_observation_id='oS003'),dict(visual_job_id=None,visual_observation_id=None)):
            with self.subTest(bad=bad), self.assertRaises(Conflict):
                self.review(**bad)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=json_set(payload,'$.frame_patch_id','wrong') WHERE id='bind-S003'")
        with self.assertRaises(Conflict):
            self.review()

    def test_review_invalidated_by_bytes_or_newer_shot_review(self):
        self.review()
        self.review(True)
        self.review()
        self.assertTrue(self.problem())
        self.review(True)
        self.assertEqual(self.problem(),'')
        for file in ('6.png','new.png'):
            with self.subTest(file=file):
                (self.root/file).write_bytes(b'wrong')
                self.assertTrue(self.problem())
                with self.assertRaises(Conflict):
                    self.review(True)
                (self.root/file).write_bytes(file.encode())
        with self.store.connect(self.path,True) as db:
            self.store.invalidate_passed_review(db,self.segment(db),'重新绑定',frame_shot_id=self.target)
            rows = list(db.execute("SELECT shot_id FROM reviews WHERE verdict='uninspected' AND segment_version=5"))
            self.assertEqual({r[0] for r in rows},{self.target,None})
        self.assertTrue(self.problem())

    def test_failed_patch_review_does_not_update_video_issues(self):
        self.review(verdict='fail')
        self.assertTrue(self.problem())
        with self.store.connect(self.path) as db:
            seg = self.segment(db)
            self.assertEqual((seg['issue'],seg['video_issue']),('修复中','保留'))
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='frame_patch_review'").fetchone()[0],1)

    def test_only_rechecked_feedback_can_replace_a_failed_round(self):
        # First review sees a candidate, not a selected or bound image.
        board=json.loads((self.root/'shots.json').read_text())
        board['shots'][0]['first_frame']='3.png'
        (self.root/'shots.json').write_text(json.dumps(board))
        spec=self.path/'drafts'/f'codex-{CURRENT}.spec.json'
        data=json.loads(spec.read_text())
        manifest=data['visual_attachment_manifest']
        del manifest[0]['asset_id']
        spec.write_text(json.dumps(data))
        (self.path/'drafts'/f'codex-{CURRENT}.attachments.json').write_text(
            json.dumps(dict(job_id=CURRENT,manifest_sha256=manifest_digest(manifest))))
        check=dict(name='scene_state',status='issue',critical=True,evidence='演员的袖口突然变成黑色')
        pending=dict(observation_id='obsnew',check='scene_state',status='pending',evidence='新图的袖口颜色与定妆对照图不一致')
        with self.store.connect(self.path,True) as db:
            db.execute("DELETE FROM events WHERE id='bind-S003'")
            db.execute("DELETE FROM assets WHERE id='newasset'")
            db.execute("UPDATE assets SET state='candidate' WHERE id='aS003'")
            db.execute("""UPDATE events SET payload=json_set(json_remove(payload,'$.asset_id'),'$.checks',json(?))
                          WHERE id='obsnew'""",(json.dumps([check]),))
        failed=self.review(verdict='fail',visual_resolutions=[pending])
        job='j'+'f'*32
        feedback=dict(patch_id='patch1',review_id=failed,candidate_id='candidate-patch1',plan_id='plan-patch1',
                      sha256=sha(self.root/'new.png'),image_path='production/new.png',resolutions=[pending])
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?",(CURRENT,))
            db.execute("UPDATE events SET state='iterated' WHERE id='patch1'")
            self.replace(db,self.target,'patch-r2',job,'better',feedback=[feedback],round=2,root_id='patch1')
        current=dict(job_id=job,visual_job_id=job,visual_observation_id='obsbetter')
        with self.assertRaisesRegex(Conflict,'resolved'):
            self.review(**current)
        with self.assertRaisesRegex(Conflict,'本轮修复候选'):
            self.review(**dict(current,visual_observation_id='obsnew'),verdict='fail')
        decision=dict(pending,status='resolved',evidence='右手腕下方恢复蓝色窄袖口，袖长与参考一致')
        passed=self.review(**current,visual_resolutions=[decision])
        self.review(True,job_id=job)
        self.assertEqual(self.problem(),'')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE id='patch-r2'")
            self.assertEqual(db.execute("SELECT verdict FROM reviews WHERE id=?",(failed,)).fetchone()[0],'fail')
        handoff=self.base.context(self.sid)['frame_handoff']
        self.assertEqual(handoff['patch_id'],'patch-r2')
        self.assertEqual([s['review_id'] for s in handoff['shots']],[passed,'rS006'])
        with self.store.connect(self.path,True) as db:
            db.execute("""UPDATE events SET payload=json_remove(payload,'$.visual_resolutions')
                          WHERE kind='review_visual_evidence' AND json_extract(payload,'$.review_id')=?""",(passed,))
        self.assertTrue(self.problem())
