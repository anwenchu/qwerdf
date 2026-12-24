import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from types import SimpleNamespace

from video_flow import cli, work_context
from video_flow.server import Handler
from video_flow.store import Store


class WorkContextTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=s=Store(tmp.name)
        self.pid=p=s.create('测试',10,'9:16',0)['id']
        self.v=v=s.save_draft(p,'甲开门。乙进店。丙微笑。丁落座。戊离开。')
        s.confirm_script(p,v,'a')
        self.ids=[s.add_segment(p,dict(position=i+1,title=str(i),start=i*2,end=i*2+2)) for i in range(5)]
        for i,sid in enumerate(self.ids):
            s.add_shot(p,sid,dict(position=1,engine_id='S00'+str(i+1),title='动作'))
        self.h=h=object.__new__(Handler)
        h.server=SimpleNamespace(store=s)
        h.reply=lambda code,data:data

    def context(self,sid=''):
        path='/api/projects/'+self.pid+'/context'+('/'+sid if sid else '')
        return self.h._read_project(self.store,path,path.strip('/').split('/'))

    def test_local_neighbourhood_has_no_full_history(self):
        s,p=self.store,self.pid
        with patch.object(s,'get',side_effect=AssertionError('must not load full status')):
            before=self.context(self.ids[2])
        self.assertEqual([i['id'] for i in before['segments']],self.ids[1:4])
        self.assertEqual(len(before['shots']),3)
        self.assertEqual(before['scripts'],{})
        for i in range(10):s.save_draft(p,'无关草稿'+str(i)+'字'*2000)
        with s.connect(s.path_for(p),True) as db:
            db.executemany("""INSERT INTO assets(id,segment_id,kind,path,state,created)
                VALUES(?,?,'image','unrelated.png','historical','now')""",[(str(i),self.ids[0]) for i in range(300)])
        after=self.context(self.ids[2])
        self.assertNotIn('无关草稿',json.dumps(after,ensure_ascii=False))
        self.assertLessEqual(len(json.dumps(after)),len(json.dumps(before))+50)
        with self.assertRaises(FileNotFoundError):self.context('missing')

    def test_context_uses_bound_segment_excerpts_without_repeating_the_full_script(self):
        for i,excerpt in enumerate(['甲开门。','乙进店。','丙微笑。','丁落座。','戊离开。']):
            self.store.set_segment_script(self.pid,self.ids[i],excerpt,1,self.v)
        current=self.context(self.ids[2])
        self.assertEqual(current['scripts'],{})
        self.assertEqual(current['segment_scripts'],dict(zip(self.ids[1:4],['乙进店。','丙微笑。','丁落座。'])))
        self.assertEqual(current['segment_scripts'][current['target']],'丙微笑。')
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            self.store.event(db,'segment_script_invalidated',{'segment_id':self.ids[2],'script_id':self.v})
        self.assertEqual(self.context(self.ids[2])['segment_scripts'][self.ids[2]],'')

    def test_rewrite_fetches_only_the_compared_versions(self):
        s,p=self.store,self.pid
        s.save_draft(p,'与定稿无关的草稿')
        latest=s.save_draft(p,'修改甲的台词。')
        s.confirm_script(p,latest,'b')
        current=self.context()
        self.assertTrue(current['script_impact_pending'])
        self.assertEqual(set(current['scripts']),{latest,self.v})
        self.assertEqual(set(current['segment_versions']),set(self.ids))
        self.assertEqual(current['impact_fingerprint'],s.get(p)['impact_fingerprint'])

    def video_segment(self, *, before_binding=False):
        s,p,sid=self.store,self.pid,self.ids[2]
        s.add_shot(p,sid,dict(position=2,engine_id='S006',title='反打'))
        with s.connect(s.path_for(p),True) as db:
            db.execute("UPDATE segments SET stage='首帧',version=4 WHERE id=?",(sid,))
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,created,updated)
                          VALUES('job','codex','completed',?,'now','now')""",(self.v,))
            series=list(db.execute("SELECT * FROM shots WHERE segment_id=? ORDER BY position DESC",(sid,)))
            for shot in series:
                ref=shot['engine_id']
                db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,created)
                    VALUES(?,?,?,'image',?,?,4,'candidate','now')""",('a'+ref,sid,shot['id'],ref+'.png',self.v))
                db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                    VALUES(?,?,?,'首帧','pass','逐镜证据',?,4,'now')""",('r'+ref,sid,shot['id'],self.v))
                s.event(db,'visual_observation',dict(segment_id=sid,shot_id=shot['id'],version=4,script_id=self.v,
                    engine_shot=ref,asset_id='a'+ref,image_path=ref+'.png',sha256='1'*64,result='observation_only'),
                    'completed','o'+ref)
                s.event(db,'review_visual_evidence',dict(review_id='r'+ref,job_id='job',observation_id='o'+ref,
                    manifest_sha256='2'*64,image_sha256='1'*64),'recorded','l'+ref)
                if before_binding and ref=='S003':
                    keys = dict(engine_asset_id='F003',candidate_id='c003',plan_id='plan3')
                    db.execute("""UPDATE events SET payload=json_set(json_remove(payload,'$.asset_id'),
                        '$.candidate',json(?)) WHERE id='oS003'""",(json.dumps(keys),))
                    s.event(db,'art_bind',dict(keys,version=4,script_id=self.v,segment_id=sid,shot_id=shot['id'],
                            asset_record_id='aS003',asset_path='S003.png',asset_sha256='1'*64),'completed','bind3')
            db.execute("""INSERT INTO reviews(id,segment_id,stage,verdict,evidence,script_id,segment_version,created)
                          VALUES('all',?,'首帧','pass','整段证据',?,4,'now')""",(sid,self.v))
        s.set_stage(p,sid,'视频',4)
        return sid

    def test_video_has_exact_frame_receipt_in_shot_order_without_reopening_images(self):
        sid=self.video_segment()
        with patch('video_flow.visual_observation._image_bytes',side_effect=AssertionError('no image I/O')):
            ctx=self.context(sid)
        handoff=ctx['frame_handoff']
        self.assertEqual((handoff['version'],handoff['advance_id'],handoff['script_id'],handoff['segment_review_id']),
                         (4,f'advance-{sid}-v5',self.v,'all'))
        self.assertEqual([(s['engine_id'],s['review_id'],s['observation_id'],s['asset_id']) for s in handoff['shots']],
                         [('S003','rS003','oS003','aS003'),('S006','rS006','oS006','aS006')])
        self.assertEqual((ctx['reviews'],ctx['visual_index']),([],[]))
        self.assertNotIn('frame_handoff',self.context(self.ids[1]))

    def test_shot_only_handoff_carries_only_real_reviews(self):
        sid=self.video_segment()
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("DELETE FROM reviews WHERE id='all'")
            db.execute("""UPDATE events SET payload=json_set(json_remove(payload,'$.review_ids[0]'),
                '$.frame_scope','shots') WHERE kind='stage_advanced'""")
        receipt=self.context(sid)['frame_handoff']
        self.assertIsNone(receipt['segment_review_id'])
        self.assertEqual([s['review_id'] for s in receipt['shots']],['rS003','rS006'])
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("DELETE FROM events WHERE id='lS003'")
        self.assertIsNone(self.context(sid)['frame_handoff'])

    def test_prebinding_observation_requires_exact_unique_completed_binding(self):
        sid=self.video_segment(before_binding=True)
        ctx=self.context(sid)
        self.assertEqual([s['asset_id'] for s in ctx['frame_handoff']['shots']],['aS003','aS006'])
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            segment=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
            for field in ('candidate_id','plan_id','engine_asset_id','asset_path','asset_sha256','version',
                          'asset_record_id','segment_id','script_id','shot_id'):
                with self.subTest(field=field):
                    db.execute('SAVEPOINT broken')
                    db.execute("UPDATE events SET payload=json_set(payload,?,'other') WHERE id='bind3'",('$.'+field,))
                    self.assertIsNone(work_context._frame_handoff(db,ctx,segment))
                    db.execute('ROLLBACK TO broken')
            db.execute("UPDATE events SET payload=json_set(payload,'$.asset_id','aS006') WHERE id='oS003'")
            self.assertIsNone(work_context._frame_handoff(db,ctx,segment))
            db.execute("UPDATE events SET payload=json_remove(payload,'$.asset_id') WHERE id='oS003'")
            db.execute("UPDATE events SET state='pending' WHERE id='bind3'")
            self.assertIsNone(work_context._frame_handoff(db,ctx,segment))
            db.execute("UPDATE events SET state='completed' WHERE id='bind3'")
            binding=json.loads(db.execute("SELECT payload FROM events WHERE id='bind3'").fetchone()[0])
            self.store.event(db,'art_bind',binding,'completed','second-binding')
            row=db.execute("SELECT rowid FROM events WHERE id='second-binding'").fetchone()
            obs=json.loads(db.execute("SELECT payload FROM events WHERE id='oS003'").fetchone()[0])
            self.assertIsNone(work_context._observed_frame_id(db,obs,row[0]+1))

    def test_video_frame_handoff_rejects_stale_or_unrelated_evidence(self):
        sid=self.video_segment()
        ctx=self.context(sid)
        segment=next(s for s in ctx['segments'] if s['id']==sid)
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            for statement in (
                "DELETE FROM events WHERE kind='stage_advanced'",
                "UPDATE events SET payload=json_set(payload,'$.from_version',2) WHERE kind='stage_advanced'",
                "UPDATE events SET payload=json_set(payload,'$.segment_script_id','other') WHERE kind='stage_advanced'",
                "UPDATE events SET payload=json_set(payload,'$.script_id','other') WHERE kind='stage_advanced'",
                "UPDATE events SET payload=json_set(payload,'$.review_ids[1]','rS003') WHERE kind='stage_advanced'",
                "UPDATE reviews SET verdict='fail' WHERE id='all'",
                "UPDATE reviews SET verdict='uninspected' WHERE id='rS003'",
                "UPDATE events SET payload=json_set(payload,'$.observation_id','oS006') WHERE id='lS003'",
                "UPDATE events SET payload=json_set(payload,'$.asset_id','aS006') WHERE id='oS003'",
                "UPDATE events SET payload=json_set(payload,'$.image_sha256','changed') WHERE id='lS003'",
                "UPDATE events SET state='failed' WHERE id='oS003'",
                "UPDATE jobs SET state='failed' WHERE id='job'",
            ):
                with self.subTest(statement=statement):
                    db.execute('SAVEPOINT mutation')
                    try:
                        db.execute(statement)
                        self.assertIsNone(work_context._frame_handoff(db,ctx,segment))
                    finally:
                        db.execute('ROLLBACK TO mutation')
                        db.execute('RELEASE mutation')

    def test_cli_uses_scoped_get_and_binds_advance(self):
        with patch('video_flow.cli.call',return_value={}) as call,redirect_stdout(io.StringIO()):
            with patch.object(sys,'argv',['cli','context','p','s']):
                cli.main()
            call.assert_called_once_with('/projects/p/context/s',port=8765)
            with patch.object(sys,'argv',['cli','advance','p','s','--version','1','--stage','首帧','--job-id','j']):
                cli.main()
            self.assertEqual(call.call_args.args[1]['job_id'],'j')
