"""Read projections only. No render, video service or network."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from video_flow import board_read
from video_flow.store import Store


class ReleaseReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        item = self.store.create('诊断回放',5,'9:16',0)
        self.pid = item['id']
        self.path = Path(item['path'])
        self.preview = dict(id='edit',kind='preview',state='candidate',script_id='v',path='edit.ref',file_present=True)
        self.clip = dict(shot='S001',take='one',source_sha256='a'*64,placeholder=False,padding=[])
        self.manifest = dict(asset_id='edit',script_id='v',path='edit.ref',verified=True,clips=[self.clip],
                             output_sha256='b'*64, manifest_sha256='c'*64)
        self.av = dict(asset_id='edit',video_sha256='b'*64,failed=0,unverified=0,shots=1,cuts=0)
        (self.path/'edit.ref').touch()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET script_id='v',state='预览完成'")
            db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,version)
                          VALUES('s',1,'门口',0,5,'剪辑','待检查','v',6)""")
            db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES('h','s',1,'门口','S001')")
            db.execute("""INSERT INTO assets(id,kind,state,script_id,path,created)
                          VALUES('edit','preview','candidate','v','edit.ref','now')""")
            db.execute("""INSERT INTO assets(id,kind,state,segment_id,shot_id,script_id,segment_version,
                          effective_version,path,created) VALUES('a','video','candidate','s','h','v',5,6,'source.ref','now')""")
            self.store.event(db,'video_download_verified',dict(asset_id='a',engine_take='one',sha256='a'*64,
                shot_key='h',segment_id='s',segment_version=5,script_id='v',path='source.ref'),'recorded','src')
            self.store.event(db,'preview_manifest',self.manifest,'recorded','manifest-edit')
            for ident,shot in [('shot','h'),('segment',None)]:
                db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                              VALUES(?,'s',?,'视频','fail','test','v',5,'now')""",(ident,shot))
            self.store.touch(db)

    def result(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(self.manifest),))
            return board_read.release_review(db,dict(script_id='v'),[self.preview],self.av)

    def test_failed_rough_cut_consistent_on_every_surface(self):
        detail = self.store.get(self.pid,include_progress=True)
        r = detail['release_review']
        self.assertEqual((r['label'],r['cut_mode']),('审查未通过','rough'))
        self.assertEqual(r['failed'],['S001','第 1 段整段'])
        self.assertEqual(r,detail['progress']['release_review'])
        self.assertEqual(r,self.store.progress(self.pid)['release_review'])
        self.assertEqual(r,self.store.catalog()[0]['release_review'])
        self.assertEqual(detail['state'],'预览完成')
        self.assertIn('粗剪预览 · 审查未通过',(self.path/'项目状态.md').read_text())

    def test_wrong_take_hash_or_version_does_not_inherit_failure(self):
        for field,value in [('take','other'),('source_sha256','f'*64)]:
            old=self.clip[field]
            self.clip[field]=value
            self.assertEqual(self.result()['label'],'待视听核验')
            self.clip[field]=old
        self.manifest['script_id']='new'
        self.assertEqual(self.result()['state'],'unverified')
        self.preview['state']='historical'
        self.assertIsNone(self.result())

    def test_complete_evidence_never_means_approval(self):
        expected='video-v1:'+hashlib.sha256(json.dumps([['a','source.ref','a'*64]]).encode()).hexdigest()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE reviews SET verdict='pass', engine_hash=?",(expected,))
        self.assertEqual(self.result()['label'],'待视听核验')
        self.manifest['cut_mode']='source_decisions'
        self.assertEqual(self.result()['label'],'待成片验收')
        self.av['unverified']=1
        self.assertEqual(self.result()['state'],'unverified')
        self.av['failed']=1
        self.assertEqual(self.result()['state'],'failed')
        self.av=None
        self.assertEqual(self.result()['state'],'unverified')
        self.clip['placeholder']=True
        self.assertEqual(self.result()['state'],'failed')
