"""One script, independent chapters, one final cut. No generation or provider calls."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from video_flow import chapters, engine, production_script, scheduler, stage_handoff, video_dispatch, work_context
from video_flow.store import Store, Conflict
from video_flow.task_context import Task

SCRIPT = "## 第一章 门口\n\n林安看门。\n\n她转动钥匙。\n## 第2章：门内\n门开了。\nChapter 3 Outside\n窗外天亮。"


class Chapters(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        project = self.store.create('钥匙', 12, '9:16', 0)
        self.pid, self.path = project['id'], Path(project['path'])
        self.script = self.store.save_draft(self.pid, SCRIPT)
        self.store.confirm_script(self.pid, self.script, 'first')
        self.job = self.store.claim_waiting_handoff(self.pid)['job_id']
        self.store.update_job(self.pid,self.job,'cancelled')

    def register(self):
        _, marker = production_script.compile_script(SCRIPT,self.script)
        self.ids = []
        for i,b in enumerate(marker['beats']):
            sid = self.store.add_segment(self.pid,dict(position=i+1,title='段'+str(i+1),start=i*3,end=i*3+3))
            self.store.set_segment_script(self.pid,sid,SCRIPT[b['start']:b['end']],1,self.script,b['start'])
            self.ids.append(sid)
        self.assertEqual(len(self.ids),4)
        with self.store.connect(self.path,True) as db:
            for i,sid in enumerate(self.ids):
                db.execute('INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,?,1,?,?)',
                           (str(i),sid,'镜头',f'S{i}'))
            p = db.execute('SELECT * FROM project').fetchone()
            self.scopes = production_script.manifest(db,p,marker)

    def test_source_bound_version_markers_and_shared_context(self):
        p = self.store.get(self.pid)
        root = engine.prepare(p)
        result = production_script.describe(self.store,self.pid,self.script)
        self.assertEqual([c['chapter_title'] for c in result['chapters']],['门口','门内','Outside'])
        self.assertEqual(''.join(SCRIPT[c['start']:c['end']] for c in result['chapters']),SCRIPT)
        self.assertEqual(production_script.restore_source((root/'script.md').read_text(), result),SCRIPT)
        self.register()
        self.assertEqual([s['chapter'] for s in self.scopes],[1,1,2,3])
        p = self.store.get(self.pid)
        self.assertEqual([s['chapter'] for s in p['segments']],[1,1,2,3])
        middle = work_context.read(self.store,self.pid,self.ids[2])
        self.assertEqual([s['chapter'] for s in middle['segments']],[1,2,3])
        status = (self.path/'项目状态.md').read_text()
        self.assertEqual(status.count('### 第'),3)
        self.assertIn('第2章 门内',status)
        with self.assertRaisesRegex(ValueError,'跨章'):
            self.store.set_segment_script(self.pid,self.ids[0],SCRIPT,1,self.script,0)

    def test_numbered_beats_and_legacy_marker_are_reversible(self):
        source = '全片设定\n## 第十章 雨\nB001 门外\n## 第十一章 夜\nB002 门内'
        text,record = production_script.compile_script(source,'v')
        self.assertEqual(record['beats'][1]['start'],source.index('## 第十一'))
        self.assertEqual(production_script.restore_source(text,record),source)
        self.assertEqual(chapters.split_chapters('她读到第一章。\n第一章后面的内容呢？\n## 第2章 结束'),[])
        root = engine.prepare(self.store.get(self.pid))
        old,record = production_script.compile_script(SCRIPT,self.script,chaptered=False)
        (root/'script.md').write_text(old)
        (root/'.flow-script.json').write_text(json.dumps(record))
        engine.prepare(self.store.get(self.pid))
        self.assertEqual((root/'script.md').read_text(),old)
        with self.store.connect(self.path) as db:
            self.assertEqual(production_script.verify(db,root,self.script)[1],record)

    def test_initial_only_and_no_single_run_fanout(self):
        p = self.store.get(self.pid)
        job = next(j for j in p['jobs'] if j['id']==self.job)
        task=Task()
        chapters.prepare(task,p,job)
        self.assertEqual(len(task.chapters),3)
        self.assertIn('钥匙',task.chapter_shared)
        timed = Task()
        chapters.prepare(timed,dict(p,api_seconds=7),job)
        self.assertIn('每次 API 生成 7 秒',timed.chapter_shared)
        self.assertIn('各章按戏接切，不按原片长度凑整',timed.chapter_shared)
        self.assertNotIn(f"全片 {p['duration']} 秒",timed.chapter_shared)
        self.assertEqual([c['chapter'] for c in p['chapters']],[1,2,3])
        self.assertNotIn('text',p['chapters'][0])
        for project,request in ((dict(p,single_run={'run_id':'once'}),job),
                                (dict(p,segments=[{}]),job),(p,dict(job,request_key='local:resume')),
                                (p,dict(job,request_key='handoff:first:retry:key'))):
            task=Task()
            chapters.prepare(task,project,request)
            self.assertFalse(task.chapters)

    def test_cast_and_continuous_boundary(self):
        self.register()
        config = dict(characters=[dict(id='C',name='林安',voice='中音')])
        board = dict(shots=[dict(id=f'S{i}',characters=['C'] if i in (1,2) else []) for i in range(4)])
        edges = [{'from':'S1','to':'S2','type':'continuous','action_props':'接动作，右手推门'},
                 {'from':'S2','to':'S3','type':'time_jump'}]
        with self.store.connect(self.path) as db:
            def check():
                return chapters.shared_cast(db,self.scopes,config,board,dict(handoffs=edges))
            self.assertEqual(check(),{'S0':[],'S1':['C'],'S2':['C'],'S3':[]})
            with self.assertRaisesRegex(Conflict,'主参考'):
                chapters.require_cast_refs(check()['S2'],['other'],'S2')
            edges[0]['action_props']='推门'
            with self.assertRaisesRegex(Conflict,'接动作'):
                check()
            edges[0]['action_props']='接动作，右手推门'
            config['characters'].append(dict(id='D',name='林安',voice='另一个声音'))
            board['shots'][2]['characters']=['D']
            with self.assertRaisesRegex(Conflict,'多个人物 ID'):
                check()

    def test_real_plan_keeps_shared_identity_and_all_chapter_cuts(self):
        from video_flow.production_plan import apply
        self.register()
        root = engine.prepare(self.store.get(self.pid))
        config = json.loads((root/'project.json').read_text())
        config['characters'] = [dict(id='C',name='林安',voice='中音')]
        (root/'project.json').write_text(json.dumps(config))
        board = dict(shots=[dict(id=f'S{i}',characters=['C'] if i<3 else []) for i in range(4)])
        (root/'shots.json').write_text(json.dumps(board))
        signature = hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
        brief = dict(format='竖屏',audience='青年',promise='谁开门',dramatic_engine='误会',review_route='全剧',
                     must_have=['钥匙'],forbidden=['旁白'])
        edges = [{'from':f'S{i}','to':f'S{i+1}','type':'continuous','action_props':'接动作，右手推门',
                  'character_eyeline':'看向门','time_space':'门边','visual_bridge':'门框',
                  'sound_bridge':'门铃','orientation_cue':'向右'} for i in range(3)]
        plan = dict(brief=brief,handoffs=edges)
        with self.assertRaisesRegex(Conflict,'缺少与前章'):
            apply(self.store,self.pid,self.script,dict(plan,handoffs=edges[:1]),signature,'bad')
        result = apply(self.store,self.pid,self.script,plan,signature,'full')
        self.assertEqual(result['state'],'completed')
        frozen = json.loads(self.store.event_by_id(self.pid,result['id'])['payload'])
        self.assertEqual(frozen['shared_cast'],{'S0':['C'],'S1':['C'],'S2':['C'],'S3':[]})
        self.assertEqual(json.loads((root/'workflow.json').read_text())['plan']['handoffs'],edges)

    def test_chapter_turns_never_bypass_action_dependency(self):
        self.register()
        a,b,c,d = self.ids
        root = self.path/'production'
        root.mkdir(exist_ok=True)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='视频'")
            self.assertEqual(scheduler.ready_segments(self.store,db),[a,c,d,b])
            edge = {'from':'S1','to':'S2','type':'continuous','action_props':'接动作，右手推门'}
            (root/'workflow.json').write_text(json.dumps(dict(plan=dict(handoffs=[edge]))))
            self.assertEqual(scheduler.ready_segments(self.store,db),[a,d,b])
            self.assertEqual(scheduler.ready_segments(self.store,db,exclude={a,b}),[d])

    def test_overlapping_remote_jobs_and_exactly_one_ordered_assembly(self):
        self.register()
        self.store.set_segment_concurrency(self.pid, 4)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='视频'")
            for i,sid in enumerate(self.ids):
                db.execute("""INSERT INTO jobs(id,kind,state,script_id,segment_version,segment_id,shot_id,created,updated)
                    VALUES(?,'video','queued',?,1,?,?,'now','now')""",(str(i),self.script,sid,str(i)))
        for i in range(4):
            video_dispatch.enqueue(self.store,self.pid,str(i))
        for i in (0,2,3,1):
            work = video_dispatch.claim(self.store,self.pid)
            self.assertEqual(work['job_id'],str(i))
            self.assertIsNone(video_dispatch.claim(self.store,self.pid))
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE jobs SET state='submitted',remote_id=? WHERE id=?",(f'take{i}',str(i)))
            video_dispatch.finish(self.store,self.pid,work['event_id'],work['job_id'])
        with self.store.connect(self.path,True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE state='submitted'").fetchone()[0],4)
            p = db.execute('SELECT * FROM project').fetchone()
            self.assertFalse(scheduler.preview_needed(self.store,db,p,'waiting_preview'))
            job = dict(id='review',script_id=self.script)
            for i in (3,1,2,0):
                self.assertFalse(stage_handoff.queue_edit_stage(self.store,db,p,job))
                db.execute("UPDATE jobs SET state='completed' WHERE id=?",(str(i),))
                db.execute("UPDATE segments SET stage='剪辑',version=2 WHERE id=?",(self.ids[i],))
                db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,
                    state,created,effective_version) VALUES(?,?,?,'video',?,?,1,'candidate','now',2)""",
                    (f'take{i}',self.ids[i],str(i),f'{i}.mp4',self.script))
            sid = self.ids[0]
            eid = f'advance-{sid}-v2'
            self.store.event(db,'stage_advanced',dict(id=eid,job_id=job['id'],segment_id=sid,script_id=self.script,
                segment_script_id=self.script,from_stage='视频',from_version=1,stage='剪辑',version=2),'completed',eid)
            for _ in range(2):
                self.assertTrue(stage_handoff.queue_edit_stage(self.store,db,p,job))
            self.assertEqual(db.execute("""SELECT COUNT(*) FROM events WHERE kind='local_continuation'
                AND json_extract(payload,'$.action')='assembly_preview'""").fetchone()[0],1)
            snap = json.loads(self.store.timeline_snapshot(db))
            self.assertEqual([r['engine_id'] for r in snap['shots']],['S0','S1','S2','S3'])
