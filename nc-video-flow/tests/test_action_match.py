"""Real local queue and attachment receipts, inert bytes. Never launch a worker or encoder."""
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import action_match, cli, visual_attachments
from video_flow.av_media import sha
from video_flow.store import Conflict, Store
from video_flow.task_context import Task


NOTE='前镜右手握住门把向左压，本镜右手仍在同一位置，视线沿门缝向左。'


class ActionMatchTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=Store(tmp.name)
        project=self.store.create('动作衔接',12,'9:16',0)
        self.path=Path(project['path']).resolve()
        self.pid=project['id']
        self.worker='j'+'d'*32
        self.root=self.path/'production'
        self.root.mkdir()
        self.frame=self.root/'b.png'
        self.frame.write_bytes(b'inert first frame')
        self.movie=self.root/'a.mp4'
        self.movie.write_bytes(b'inert take A')
        self.edges=[dict(type='continuous',action_props='接动作，握门把',**{'from':'A','to':'B'}),
                    dict(type='continuous',action_props='独立起势，另一人回头',**{'from':'B','to':'C'})]
        self.shots=[dict(id='A',seconds=4,edit={'in':.25,'out':3.75}),
                    dict(id='B',seconds=4,first_frame='b.png'),dict(id='C',seconds=4)]
        self.save('project',film_review=1)
        self.save('workflow',plan=dict(handoffs=self.edges))
        self.save('shots',shots=self.shots)
        self.save('tasks',takes=[dict(id='take-a',shot_id='A',file='a.mp4',
                                      status='downloaded',sha256=sha(self.movie))])
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET script_id='v',state='制作中'")
            for i,name in enumerate('abc',1):
                db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,version)
                           VALUES(?,?,?,?,?,'视频','待检查','v',3)""",(name,i,name,(i-1)*4,i*4))
                db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,?,1,?,?)",
                           ('h'+name,name,name,name.upper()))
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,created,updated)
                       VALUES(?,'codex','running','v','now','now')""",(self.worker,))
        self.task=Task()
        self.addCleanup(self.task.cleanup)

    def save(self,name,**content):
        (self.root/(name+'.json')).write_text(json.dumps(content))

    def register_take(self):
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                       engine_take,created,updated) VALUES('prior','a','ha','video','completed','v',3,
                       'take-a','now','now')""")
            db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,state,script_id,segment_version,path,created)
                       VALUES('asset-a','a','ha','video','candidate','v',3,'production/a.mp4','now')""")
            self.store.event(db,'video_download_verified',dict(job_id='prior',shot_id='A',asset_id='asset-a',engine_take='take-a',
                sha256=sha(self.movie),shot_key='ha',segment_id='a',segment_version=3,script_id='v',
                path='production/a.mp4'),'recorded','video-download-prior')

    def start(self,name='b',note=NOTE):
        return self.store.start_job(self.pid,dict(kind='video',segment_id=name,shot_id='h'+name,
            script_id='v',segment_version=3,request_key='first-'+name,match_note=note),require_version=True)

    def begin(self,job):
        return self.store.begin_video_submission(self.pid,job,require_storyboard=False)

    def attach(self,repair=None):
        def tail(movie,out,file):
            self.assertEqual((movie,out),(self.movie,3.75))
            file.write_bytes(b'three inert samples before cut')
            return sha(file)
        with patch.object(action_match,'_tail',side_effect=tail) as extract:
            action_match.attach(self.store,self.store.get(self.pid),self.task,[dict(id='b',target=True)],repair=repair)
            extract.assert_called_once()
        self.assertEqual([i['role'] for i in self.task.manifest],['out','first'])
        self.assertEqual(Path(self.task.images[1]).read_bytes(),self.frame.read_bytes())
        self.assertIn('3.75',self.task.prompt)
        self.assertIn('--match-note',self.task.prompt)
        visual_attachments.validate_launch(dict(visual_attachment_manifest=self.task.manifest,
            visual_attachment_dirs=self.task.directories,command=['codex','--image',*self.task.images,'-']))

    def receipt(self,manifest,signature=None):
        prefix=self.path/'drafts'/('codex-'+self.worker)
        prefix.with_suffix('.spec.json').write_text(json.dumps(dict(
            job_id=self.worker,visual_attachment_manifest=manifest)))
        prefix.with_suffix('.attachments.json').write_text(json.dumps(dict(
            job_id=self.worker,manifest_sha256=signature or visual_attachments.manifest_digest(manifest))))

    def queue(self):
        self.register_take()
        self.attach()
        self.receipt(self.task.manifest)
        return self.start()

    def test_independent_shot_can_start_before_upstream_while_dependent_waits(self):
        with self.assertRaisesRegex(Conflict,'等待前镜 A'):self.start()
        with patch.object(action_match,'_tail') as extract:
            action_match.attach(self.store,self.store.get(self.pid),self.task,[])
            extract.assert_not_called()
        self.assertIn('等待前镜 A',self.task.prompt)
        self.assertFalse(self.task.images)
        self.assertEqual(self.begin(self.start('c',None))['engine_id'],'C')
        self.assertFalse(self.store.events(self.pid,'action_match'))
        self.assertFalse(any(j['shot_id']=='hb' for j in self.store.get(self.pid)['jobs']))

    def test_legacy_cuts_require_explicit_action_modern_unknown_continuity_is_conservative(self):
        self.edges[1]['action_props']='门口'
        self.save('workflow',plan=dict(handoffs=self.edges))
        self.assertEqual(set(action_match.dependencies(self.root)),{'B','C'})
        self.save('project')
        self.assertEqual(set(action_match.dependencies(self.root)),{'B'})

    def test_same_turn_needs_attested_pair_in_order_and_observation(self):
        self.register_take()
        with self.assertRaisesRegex(Conflict,'match-note'):self.start(note=None)
        self.attach()
        with self.assertRaises(Conflict):self.start()
        self.receipt(self.task.manifest,'0'*64)
        with self.assertRaises(Conflict):self.start()
        for manifest in (self.task.manifest[:1],self.task.manifest[::-1]):
            self.receipt(manifest)
            with self.assertRaises(Conflict):self.start()
        self.receipt(self.task.manifest)
        self.frame.write_bytes(b'different from the attachment')
        with self.assertRaisesRegex(Conflict,'接动作'):self.start()
        self.frame.write_bytes(Path(self.task.images[1]).read_bytes())
        job=self.start()
        self.assertEqual(self.start(),job)
        with self.assertRaises(Conflict):self.start(note='另一套动作与握法')
        records=self.store.events(self.pid,'action_match')
        self.assertEqual(len(records),1)
        data=json.loads(records[0]['payload'])
        self.assertEqual((data['job_id'],data['worker'],data['note']),(job,self.worker,NOTE))
        self.assertEqual(data['pair']['frame_sha256'],sha(self.frame))
        self.assertEqual(data['pair']['video_sha256'],sha(self.movie))
        self.assertEqual(data['pair']['out'],3.75)
        self.assertEqual(self.begin(job)['state'],'submitting')

    def test_new_bytes_changed_trim_or_upstream_version_block_queued_job(self):
        job=self.queue()
        for file in (self.movie,self.frame):
            old=file.read_bytes()
            file.write_bytes(b'changed')
            with self.assertRaisesRegex(Conflict,'接动作'):self.begin(job)
            file.write_bytes(old)
        self.shots[0]['edit']['out']=3.6
        self.save('shots',shots=self.shots)
        with self.assertRaisesRegex(Conflict,'接动作'):self.begin(job)
        self.shots[0]['edit']['out']=3.75
        self.save('shots',shots=self.shots)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET version=version+1 WHERE id='a'")
        with self.assertRaisesRegex(Conflict,'接动作'):self.begin(job)
        self.assertEqual(self.store.job_status(self.pid,job)['state'],'queued')
        self.assertFalse(self.store.events(self.pid,'video_submitting'))

    def test_removed_dependency_and_new_dependency_do_not_reuse_old_authority(self):
        job=self.queue()
        independent=self.start('c',None)
        self.edges[0]['action_props']='独立起势，人物进门'
        self.edges[1]['action_props']='接动作，转头'
        self.save('workflow',plan=dict(handoffs=self.edges))
        for candidate in (job,independent):
            with self.assertRaisesRegex(Conflict,'接动作'):self.begin(candidate)

    def test_last_handoff_rechecks_after_queue_and_settles_unsent(self):
        job=self.queue()
        self.begin(job)
        with patch.dict(os.environ,VIDEO_FLOW_SIMULATION='1'), \
                patch.object(self.store,'storyboard_review_problem',return_value=''), \
                patch.object(self.store,'first_frame_problem',return_value=''):
            self.assertTrue(self.store.validate_video_handoff(self.pid,job))
            self.frame.write_bytes(b'changed between plan and handoff')
            self.assertFalse(self.store.validate_video_handoff(self.pid,job))
        with self.store.connect(self.path) as db:
            row=db.execute("SELECT state,acceptance,cost,detail FROM jobs WHERE id=?",(job,)).fetchone()
        self.assertEqual((row['state'],row['acceptance'],row['cost']),('failed','not_accepted','0'))
        self.assertIn('接动作',row['detail'])

    def test_forged_current_media_cannot_replace_the_registered_original(self):
        self.register_take()
        self.movie.write_bytes(b'new bytes and new digest')
        self.save('tasks',takes=[dict(id='take-a',shot_id='A',file='a.mp4',
                                      status='downloaded',sha256=sha(self.movie))])
        with self.assertRaisesRegex(Conflict,'下载签收'):self.start()

    def test_same_queued_job_can_recheck_after_repair_without_replaying_submission(self):
        from video_flow.video_dispatch import enqueue
        job=self.queue()
        self.frame.write_bytes(b'new frame')
        with self.assertRaises(Conflict):self.begin(job)
        self.task.cleanup()
        self.task=Task()
        self.addCleanup(self.task.cleanup)
        self.attach(repair=job)
        self.receipt(self.task.manifest)
        with self.assertRaises(Conflict):enqueue(self.store,self.pid,job,match_note='已通过')
        result=enqueue(self.store,self.pid,job,match_note=NOTE)
        self.assertEqual(result['state'],'pending')
        self.assertEqual([r['state'] for r in self.store.events(self.pid,'action_match')],['recorded','superseded'])
        self.assertEqual(len(self.store.events(self.pid,'job_created')),1)
        self.assertEqual(self.begin(job)['id'],job)

    def test_confirmed_retry_reuses_only_a_matching_receipt(self):
        job=self.queue()
        with self.store.connect(self.path,True) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            def previous():
                return action_match.check(db,self.path,project,'hb',request={'retry_of':job})
            self.assertEqual(previous()['note'],NOTE)
            self.frame.write_bytes(b'replaced')
            self.assertIsNone(previous())

    def test_picking_another_take_changes_the_actual_continuity_reference(self):
        from video_flow import take_choice
        self.register_take()
        self.attach()
        with self.store.connect(self.path) as db:
            old = action_match._pair(db,self.path,self.root,self.edges[0],'hb')[0]
        other = self.root/'replacement.mp4'
        other.write_bytes(b'another local take')
        data = json.loads((self.root/'tasks.json').read_text())
        data['takes'].append(dict(id='second',shot_id='A',file=other.name,status='downloaded',sha256=sha(other)))
        self.save('tasks',**data)
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                engine_take,created,updated) VALUES('j2','a','ha','video_retake','completed','v',3,'second','now','now')""")
            db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,state,script_id,segment_version,path,created)
                VALUES('a2','a','ha','video','candidate','v',3,'production/replacement.mp4','now')""")
            self.store.event(db,'video_download_verified',dict(job_id='j2',shot_id='A',asset_id='a2',
                engine_take='second',sha256=sha(other),shot_key='ha',segment_id='a',segment_version=3,
                script_id='v',path='production/replacement.mp4'),'recorded','video-download-j2')
        take_choice.choose(self.store,self.pid,'ha',dict(asset_id='a2',version=3,previous=None))
        with self.store.connect(self.path) as db:
            new,movie,_ = action_match._pair(db,self.path,self.root,self.edges[0],'hb')
        self.assertEqual((old['take'],new['take'],movie),('take-a','second',other))

    def test_carrying_same_source_into_edit_preserves_comparison(self):
        job=self.queue()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET version=4,stage='剪辑' WHERE id='a'")
            db.execute("UPDATE assets SET effective_version=4 WHERE id='asset-a'")
        self.assertEqual(self.begin(job)['id'],job)

    def test_cli_forwards_match_note(self):
        args=['cli','job',self.pid,'--kind','video','--segment','b','--shot','hb','--segment-version','3',
              '--script-id','v','--request-key','first-b','--match-note',NOTE]
        with patch('sys.argv',args),patch('sys.stdout',new_callable=StringIO), \
                patch.object(cli,'call',return_value={}) as call:
            cli.main()
        self.assertEqual(call.call_args.args[1]['match_note'],NOTE)
