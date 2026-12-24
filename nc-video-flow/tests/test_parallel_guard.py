"""Offline isolation checks for concurrent storyboard / first-frame work."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import cli, ipc
from video_flow.parallel_guard import guard_worker, isolate, serialize
from video_flow.store import Conflict, Store


A, B = 'j'+'a'*32, 'j'+'b'*32
INSTANCE = '1'*32


class GuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.project = self.store.create('并行隔离',20,'9:16',0)
        self.pid = self.project['id']
        self.root = Path(self.project['path'])
        self.engine = self.root/'production'
        self.engine.mkdir()
        with self.store.connect(self.root, True) as db:
            db.execute("UPDATE project SET state='制作中',script_id='v1'")
            for index, jid in enumerate((A,B),1):
                segment = 's'+str(index)
                db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id)
                    VALUES(?,?,?,0,10,'分镜','pending','v1')""",(segment,index,segment))
                db.execute("""INSERT INTO shots(id,segment_id,position,title,engine_id)
                    VALUES(?,?,1,'镜头',?)""", ('h'+str(index),segment,'S'+str(index)))
                db.execute("""INSERT INTO jobs(id,segment_id,kind,state,script_id,segment_version,created,updated,request_key)
                    VALUES(?,?,'codex','running','v1',1,'t','t',?)""", (jid,segment,'local:parallel-'+segment))
                self.store.event(db, 'local_continuation', dict(segment_id=segment, script_id='v1',
                                 segment_script_id='v1',segment_versions={segment:1},basis='frozen',stage='分镜'),
                                 'claimed','parallel-'+segment)
        module = patch('video_flow.parallel_context.basis', return_value='frozen')
        self.basis = module.start()
        self.addCleanup(module.stop)

    def check(self, route, jid=A, **data):
        guard_worker(self.store, self.pid, route.split('/'), data, jid)
        return data

    def test_only_live_owner_can_write(self):
        self.assertEqual(A, self.check('segments/s1/review',stage='分镜')['job_id'])
        self.assertEqual(1, self.basis.call_count)
        for route, data in (
            ('segments/s2/review',dict(stage='分镜',job_id=A)),
            ('segments/s1/review',dict(stage='分镜',job_id=B)),
            ('segments/s1/review',dict(stage='首帧',visual_job_id=B)),
            ('segments/s1/review',dict(stage='视频')),
            ('segments/s1/advance',dict(stage='首帧')),
            ('segments/s1/repair-stage',dict(stage='分镜')),
            ('segments/s1/shot-order',dict(changes={})),
            ('segments/s1/advance',dict(stage='剪辑')),
            ('segments/s1/storyboard',dict(changes={'S2':{}})),
            ('segments/s1/storyboard',dict(changes={'S1':{}},metadata={'required_beats':['B007']})),
            ('segments/s1/script',{}), ('segments/s1/art-plan',dict(shot_id='h2')),
            ('jobs/'+B,{}), ('jobs/'+A+'/submit',{}), ('jobs',dict(kind='video',segment_id='s1')),
            ('production-script',dict(starts=[0,2])), ('paper-cut',{}), ('creative-settings',{}),
            ('engine-review',{}), ('boundary-review',{}), ('art-ref-plan',{}),
            ('assets',{}), ('timeline-sync',{}), ('production-plan',{})):
            with self.subTest(route=route), self.assertRaises(PermissionError):
                self.check(route, **data)
        with self.assertRaises(PermissionError):
            self.check('paper-cut', None, job_id=A)
        self.basis.return_value = 'changed'
        with self.assertRaises(Conflict):
            self.check('segments/s1/storyboard', changes={'S1':{}})
        with self.store.connect(self.root, True) as db:
            db.execute("UPDATE jobs SET state='completed'")
        with self.assertRaises(PermissionError):
            self.check('segments/s1/shots')
        self.check('boundary-review', None)

    def test_after_advancing_only_close_own_progress(self):
        with self.store.connect(self.root,True) as db:
            db.execute("UPDATE segments SET stage='首帧' WHERE id='s1'")
            db.execute("UPDATE events SET payload=json_set(payload,'$.stage','首帧') WHERE id='parallel-s1'")
        args = self.check('jobs',kind='art',segment_id='s1',request_key='frame',
                          script_id='v1',segment_version=1)
        child = self.store.start_job(self.pid,args,require_version=True)
        self.assertEqual(A, self.check('segments/s1/advance',stage='视频')['job_id'])
        with self.store.connect(self.root,True) as db:
            db.execute("UPDATE segments SET version=2,stage='视频' WHERE id='s1'")
        with self.assertRaises(Conflict):
            self.check('jobs/'+child,state='completed')
        with self.store.connect(self.root,True) as db:
            self.store.event(db,'stage_advanced',{'job_id':A},'completed','advance-s1-v2')
        self.check('jobs/'+child,state='completed')
        with self.assertRaises(PermissionError):
            self.check('jobs/'+child,state='running')
        with self.assertRaises(PermissionError):
            self.check('jobs',kind='art',segment_id='s1',request_key='new')
        with self.assertRaises(PermissionError):
            self.check('segments/s1/repair-stage',stage='首帧')

    def test_preserves_old_ids_and_reserves_neighbour_ids_before_registration(self):
        self.check('segments/s1/shots',engine_id='R002')
        self.check('segments/s1/shots-batch',shots=[dict(engine_id='P001S003')])
        with self.assertRaises(PermissionError):
            self.check('segments/s1/shots',engine_id='P002S001')
        allocation = dict(segments=[dict(id='s1',clips=[dict(id='R002')]),
                                    dict(id='s2',clips=[dict(id='R003')])])
        with patch('video_flow.duration_plan.saved',return_value=allocation):
            self.check('segments/s1/shots',engine_id='R002')
            with self.assertRaises(PermissionError):
                self.check('segments/s1/shots-batch',shots=[dict(engine_id='R002'),dict(engine_id='R003')])

    def test_progress_and_idempotency_are_owned_per_job(self):
        jobs = []
        for index, jid in enumerate((A,B),1):
            args = dict(kind='director',segment_id='s'+str(index),request_key='开始分镜',
                        script_id='v1',segment_version=1)
            data = self.check('jobs',jid,**args)
            self.assertTrue(data['request_key'].startswith('progress:'+jid+':'))
            self.assertEqual(data, self.check('jobs',jid,**args))
            child = self.store.start_job(self.pid, data, require_version=True)
            jobs.append(child)
            self.check('jobs/'+child,jid,state='running')
        self.assertNotEqual(*jobs)
        with self.assertRaises(PermissionError):
            self.check('jobs/'+jobs[1], state='completed')
        with self.assertRaises(PermissionError):
            self.check('jobs',kind='art',segment_id='s1',request_key='progress:'+B+':spoof')
        key = 'progress:'+A+':art'
        self.assertEqual(key,self.check('jobs',kind='art',segment_id='s1',request_key=key)['request_key'])
        first = self.check('segments/s1/storyboard', changes={'S1':{}}, request_key='same')
        other = self.check('segments/s2/storyboard', B, changes={'S2':{}}, request_key='same')
        self.assertNotEqual(first['request_key'],other['request_key'])
        self.assertEqual(first,self.check('segments/s1/storyboard',changes={'S1':{}},request_key='same'))

    def test_shot_local_art_and_staging(self):
        with self.store.connect(self.root,True) as db:
            db.execute("UPDATE segments SET stage='首帧' WHERE id='s1'")
            db.execute("UPDATE events SET payload=json_set(payload,'$.stage','首帧') WHERE id='parallel-s1'")
        library = [{'id':'hero','kind':'character'},{'id':'old','kind':'frame'}, {'id':'shared','kind':'frame'}]
        (self.engine/'assets.json').write_text(json.dumps(dict(items=library)))
        board = [{'id':'S1','art_refs':['hero','old','shared']}, {'id':'S2','art_refs':['hero','shared']}]
        (self.engine/'shots.json').write_text(json.dumps(dict(shots=board)))
        frame = dict(kind='frame', id='F_S1', references=['hero'])
        self.check('art-definitions',items=[frame])
        for bad in (dict(kind='character',id='hero'),dict(frame,id='F_S2'),
                    dict(frame,id='shared'),dict(frame,references=['old'])):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.check('art-definitions',items=[frame,bad])
        self.check('segments/s1/art-plan',shot_id='h1',engine_asset_id='old')
        self.check('segments/s1/visual-observation',shot_id='h1',candidate={'engine_asset_id':'old'})
        with self.assertRaises(PermissionError):
            self.check('segments/s1/art-bind',shot_id='h1',engine_asset_id='shared')
        source = 'drafts/work-'+A
        (self.root/source).mkdir(parents=True,exist_ok=True)
        params = dict(scope='frame',shot_id='h1',segment_id='s1',engine_asset_id='old')
        self.check('art-import',source_path=source+'/a.png',**params)
        for invalid in ('drafts/work-'+B+'/a.png',source+'/../other/a.png','production/a.png'):
            with self.assertRaises(PermissionError):
                self.check('art-import',source_path=invalid,**params)

    def test_scoped_inbox_and_identity_do_not_come_from_body(self):
        paths = {self.root/'.video-flow-ipc':'write'}
        env = {'VIDEO_FLOW_INSTANCE':INSTANCE}
        self.project['jobs'] = [dict(id=B,state='running',kind='codex',request_key='local:parallel-b')]
        isolate(self.project,dict(id=A),paths,env)
        queue = ipc.job_queue(self.root,A)
        self.assertEqual('write', paths[queue])
        for name in ('.video-flow-ipc','.video-flow-user-ipc','.video-flow-ipc-'+B,'drafts/work-'+B):
            self.assertEqual('deny',paths[self.root/name])
        self.assertEqual(A,env['VIDEO_FLOW_JOB_ID'])
        fake = ipc.job_queue(self.root,B)
        fake.symlink_to(queue,target_is_directory=True)
        with self.assertRaises(ValueError):
            isolate(self.project,dict(id=B),{},env.copy())
        with patch.dict(os.environ,dict(env,VIDEO_FLOW_JOB_ID=B)), self.assertRaises(ValueError):
            ipc.client(self.root,self.pid,'/projects/'+self.pid,instance_id=INSTANCE,port=8765)
        path = '/projects/'+self.pid+'/boundary-review'
        with patch.dict(os.environ,env):
            with self.assertRaises(ValueError):
                ipc.client(self.root,self.pid,path,timeout=0)
            with patch.object(ipc, '_write_atomic',side_effect=ValueError) as write, self.assertRaises(ValueError):
                ipc.client(self.root,self.pid,path,timeout=0,instance_id=INSTANCE,port=8765)
            self.assertEqual(queue,write.call_args[0][0].parent)
        work = queue/('0'*32+'.work')
        work.write_text(json.dumps(dict(project_id=self.pid,path=path,body={'job_id':B},job_id=B,
                                        port=8765,instance_id=INSTANCE,expires=time.time()+20)))
        self.assertIn(queue,[q for p,q in ipc._queues(self.store,'*.work')])
        with patch('urllib.request.urlopen') as send:
            reply = io.BytesIO(b'{}')
            reply.status = 200
            send.return_value = reply
            ipc._process(self.root,self.pid,work,8765,INSTANCE)
            headers = {key.lower():value for key,value in send.call_args[0][0].header_items()}
        self.assertEqual(A,headers['x-video-flow-job'])
        self.assertNotIn('x-video-flow-user-ipc',headers)
        with serialize(self.pid):
            self.assertFalse(serialize(self.pid).acquire(blocking=False))
            self.assertFalse(serialize('another').locked())

    def test_real_worker_inbox_only_allows_local_progress(self):
        from video_flow.server import Server
        self.store.service_identity = dict(instance_id=INSTANCE)
        with Server(('127.0.0.1',0),self.store) as server:
            http = threading.Thread(target=server.serve_forever,daemon=True)
            http.start()
            stop = threading.Event()
            pump = threading.Thread(target=ipc.monitor,args=(self.store,server.server_port,stop),daemon=True)
            pump.start()
            try:
                # Create both mailboxes after discovery has begun. Neither an
                # arbitrary number of historical jobs nor a symlink is a peer.
                for i in range(40):
                    ipc.job_queue(self.root,'j'+format(i,'032x')).mkdir()
                ipc.job_queue(self.root,'j'+'f'*32).symlink_to(self.engine,target_is_directory=True)
                env = dict(VIDEO_FLOW_INSTANCE=INSTANCE,VIDEO_FLOW_PROJECT_ID=self.pid,
                           VIDEO_FLOW_PROJECT_PATH=str(self.root))
                child = {}
                for index,jid in enumerate((A,B),1):
                    isolate(self.project,dict(id=jid),{},env)
                    with patch.dict(os.environ,env):
                        result = cli.call('/projects/'+self.pid+'/jobs',dict(kind='director',segment_id='s'+str(index),
                                          script_id='v1',segment_version=1,request_key='same'),server.server_port)
                        child[jid] = result['id']
                self.assertNotEqual(child[A],child[B])
                with patch.dict(os.environ,env):
                    with self.assertRaisesRegex(SystemExit,'只能更新'):
                        cli.call('/projects/'+self.pid+'/jobs/'+child[A],dict(state='running'),server.server_port)
                    with self.assertRaisesRegex(SystemExit,'并行制作'):
                        cli.call('/projects/'+self.pid+'/boundary-review',{},server.server_port)
                    cli.call('/projects/'+self.pid+'/jobs/'+child[B],dict(state='running'),server.server_port)
                with self.store.connect(self.root) as db:
                    states = dict(db.execute("SELECT id,state FROM jobs WHERE kind='director'"))
                self.assertEqual(states,{child[A]:'queued',child[B]:'running'})
            finally:
                stop.set()
                pump.join()
                server.shutdown()
                http.join()

    def test_boundary_cli(self):
        path = '/projects/'+self.pid+'/boundary-review'
        args = ['cli','--port','8765','boundary-review',self.pid]
        with patch.object(cli,'call',return_value={}) as call, patch('sys.stdout',new=io.StringIO()):
            with patch.object(sys,'argv',args):
                cli.main()
            call.assert_called_once_with(path,port=8765)
            with patch.object(sys,'argv',args+['--left','s1']), patch('sys.stderr',new=io.StringIO()), self.assertRaises(SystemExit):
                cli.main()
            with patch.object(sys,'argv',args+['--left','s1','--right','s2','--fingerprint','hash','--note','接点一致']):
                cli.main()
            call.assert_called_with(path,dict(left='s1',right='s2',fingerprint='hash',note='接点一致'),8765)
