from offline_video_transport import confirmed_reservations
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from video_flow.importer import import_legacy
from video_flow.store import Store, Conflict, DB_NAME

class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.project=self.root/'old';self.project.mkdir()
        (self.project/'assets').mkdir();(self.project/'videos').mkdir();(self.project/'outputs').mkdir()
        (self.project/'assets'/'f.png').write_bytes(b'frame');(self.project/'videos'/'v.mp4').write_bytes(b'video')
        values={
          'project.json':{'title':'旧项目','target_seconds':10,'ratio':'9:16','budget':{'authorized':True,'limit_usd':'8.5'}},
          'shots.json':{'shots':[{'id':'S001','seconds':5,'timeline':{'start':0,'end':5},'beat_refs':['B001'],'first_frame':'assets/f.png','purpose':'开场'},
                                 {'id':'S002','seconds':5,'timeline':{'start':5,'end':10},'beat_refs':['B002'],'purpose':'回应'}]},
          'assets.json':{'items':[]},
          'tasks.json':{'takes':[{'id':'T1','shot_id':'S001','status':'downloaded','file':'videos/v.mp4'},
                                  {'id':'T2','shot_id':'S002','status':'submission_unknown'}]},
          'workflow.json':{'hold':{'reason':'unknown'}}, 'reviews.json':{'preflight':'fail'}}
        for name,data in values.items():(self.project/name).write_text(json.dumps(data))
        (self.project/'script.md').write_text('旧剧本')
        self.before={x.name:hashlib.sha256(x.read_bytes()).hexdigest() for x in self.project.iterdir() if x.is_file()}
        self.store=Store(self.root)
    def tearDown(self):self.tmp.cleanup()
    def test_import_is_non_destructive_paused_and_keeps_unknown(self):
        p=import_legacy(self.store,self.project)
        self.assertTrue(p['legacy']);self.assertTrue(p['paused'])
        self.assertEqual([s['engine_id'] for s in p['shots']],['S001','S002'])
        self.assertEqual(len(p['segments']),2);self.assertEqual({j['state'] for j in p['jobs']},{'completed','unknown'})
        self.assertEqual(len(p['assets']),2)
        for name,digest in self.before.items():self.assertEqual(hashlib.sha256((self.project/name).read_bytes()).hexdigest(),digest)
        with self.assertRaises(Conflict):self.store.set_paused(p['id'],False)
        self.assertEqual(import_legacy(self.store,self.project)['id'],p['id'])
    def test_lock_is_not_removed_if_already_present(self):
        lock=self.project/'.operation.lock';lock.write_text('12345')
        with self.assertRaises(Conflict):import_legacy(self.store,self.project)
        self.assertEqual(lock.read_text(),'12345');self.assertFalse((self.project/DB_NAME).exists())

    def test_original_engine_directory_is_resolved_without_copying(self):
        from video_flow.engine import project_engine_dir
        p=import_legacy(self.store,self.project)
        self.assertEqual(project_engine_dir(p),self.project.resolve())
        self.assertFalse((self.project/'production').exists())
        for value in ('../outside','/tmp/outside','nested/other'):
            with self.assertRaises(ValueError): project_engine_dir({**p,'engine_dir':value})
        target=self.root/'outside';target.mkdir();(self.project/'production').symlink_to(target,target_is_directory=True)
        with self.assertRaises(ValueError):project_engine_dir({**p,'engine_dir':'production'})

    def test_existing_engine_poll_indexes_media_in_original_directory(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.executor import poll
        p=import_legacy(self.store,self.project); pid=p['id']
        job=next(j for j in p['jobs'] if j['engine_take']=='T2')
        tasks=json.loads((self.project/'tasks.json').read_text())
        tasks['takes'][1].update(status='submitted',remote_id='remote2')
        (self.project/'tasks.json').write_text(json.dumps(tasks))
        with self.store.connect(self.project,True) as db:
            db.execute('UPDATE project SET legacy=0')  # Isolated migration fixture; source hold stays untouched.
            db.execute("UPDATE jobs SET state='submitted',remote_id='remote2' WHERE id=?",(job['id'],))
        def run(cmd,**kwargs):
            current=json.loads((self.project/'tasks.json').read_text())
            take=current['takes'][1]
            if cmd[2]=='video_flow.poll_remote': take['status']='remote_succeeded'
            elif cmd[2]=='video_flow.download_remote':
                (self.project/'videos'/'v2.mp4').write_bytes(b'test-video')
                take.update(status='downloaded',file='videos/v2.mp4',sha256=hashlib.sha256(b'test-video').hexdigest())
            else: raise AssertionError('unexpected operation')
            (self.project/'tasks.json').write_text(json.dumps(current))
            return SimpleNamespace(returncode=0,stdout='',stderr='')
        with patch('video_flow.executor.subprocess.run',side_effect=run), \
             patch('video_flow.payment._decodable',return_value=True), patch('video_flow.executor.environment',return_value={}):
            poll(self.store,pid,job['id'])
        result=self.store.get(pid)
        self.assertEqual(next(j for j in result['jobs'] if j['id']==job['id'])['state'],'completed')
        self.assertTrue(any(a['path']=='videos/v2.mp4' and a['review']=='uninspected' for a in result['assets']))
        self.assertEqual(json.loads((self.project/'workflow.json').read_text())['hold'],{'reason':'unknown'})
        self.assertFalse((self.project/'production').exists())

if __name__=='__main__':unittest.main()

class LegacySyncTests(ImportTests):
    def test_missing_downloaded_video_is_rechecked_when_file_appears_or_disappears(self):
        from video_flow.legacy_sync import sync
        video=self.project/'videos'/'v.mp4';video.unlink()
        p=import_legacy(self.store,self.project);pid=p['id']
        job=next(j for j in p['jobs'] if j['engine_take']=='T1')
        self.assertEqual(job['state'],'unknown');self.assertIn('文件缺失',job['detail'])
        sync(self.store,pid)
        video.write_bytes(b'video returns without changes to source json')
        sync(self.store,pid)
        state=self.store.get(pid);job=next(j for j in state['jobs'] if j['engine_take']=='T1')
        self.assertEqual(job['state'],'completed')
        self.assertTrue(any(a['path']=='videos/v.mp4' and a['review']=='uninspected' for a in state['assets']))
        video.unlink();sync(self.store,pid)
        state=self.store.get(pid);job=next(j for j in state['jobs'] if j['engine_take']=='T1')
        self.assertEqual(job['state'],'unknown');self.assertIn('文件缺失',job['detail'])
        self.assertTrue(state['paused']);self.assertTrue(state['legacy'])

    def test_source_changes_sync_without_touching_source_or_rewriting_history(self):
        from video_flow.legacy_sync import sync
        p=import_legacy(self.store,self.project)
        sync(self.store,p['id'])
        events=len(self.store.get(p['id'])['events'])
        sync(self.store,p['id'])
        self.assertEqual(len(self.store.get(p['id'])['events']),events)
        tasks=json.loads((self.project/'tasks.json').read_text())
        tasks['takes'][1].update(status='downloaded',file='videos/v2.mp4',remote_id='remote2')
        (self.project/'videos'/'v2.mp4').write_bytes(b'new')
        (self.project/'tasks.json').write_text(json.dumps(tasks))
        sync(self.store,p['id'])
        q=self.store.get(p['id'])
        self.assertFalse(any(j['state']=='unknown' for j in q['jobs']))
        self.assertTrue(any(a['path']=='videos/v2.mp4' and a['review']=='uninspected' for a in q['assets']))
        self.assertTrue(q['legacy']);self.assertTrue(q['paused'])
        (self.project/'script.md').write_text('来源剧本修改')
        sync(self.store,p['id']); q=self.store.get(p['id'])
        self.assertEqual(q['state'],'旧项目·剧本变化待核对')
        self.assertEqual(len(q['scripts']),2)
    def test_reordered_source_is_not_silently_remapped(self):
        from video_flow.legacy_sync import sync
        p=import_legacy(self.store,self.project)
        data=json.loads((self.project/'shots.json').read_text());data['shots'].reverse()
        (self.project/'shots.json').write_text(json.dumps(data))
        sync(self.store,p['id']); q=self.store.get(p['id'])
        self.assertEqual(q['state'],'旧项目·分镜变化待核对')
        self.assertEqual([x['engine_id'] for x in q['shots']],['S001','S002'])

    def test_changed_timing_is_reported_instead_of_silently_using_old_ranges(self):
        from video_flow.legacy_sync import sync
        p=import_legacy(self.store,self.project)
        data=json.loads((self.project/'shots.json').read_text());data['shots'][0]['timeline']['end']=4
        (self.project/'shots.json').write_text(json.dumps(data))
        sync(self.store,p['id']);q=self.store.get(p['id'])
        self.assertEqual(q['state'],'旧项目·分段时间变化待核对')
        self.assertEqual(q['segments'][0]['end'],5)

class MigrationTests(ImportTests):
    def test_migration_preserves_provider_and_existing_takes(self):
        from video_flow.migrate import migrate
        from video_flow.settings import provider_config
        config=provider_config('doubao-seedance-2-0-260128','720p')
        provider=self.project/'provider.json'
        provider.write_text(json.dumps(config))
        project=import_legacy(self.store,self.project)
        current=migrate(self.store,project['id'],'用户要求旧项目接入')
        self.assertEqual(json.loads(provider.read_text()),config)
        self.assertEqual(current['video_model'],config['model'])
        self.assertEqual(current['video_resolution'],config['resolution'])
        self.assertEqual([(j['id'],j['state']) for j in project['jobs']],[(j['id'],j['state']) for j in current['jobs']])
        self.assertTrue(current['paused'])
        self.assertFalse(self.store.events(project['id'],'video_dispatch'))

    def test_old_hold_baseline_is_extended_only_while_original_source_is_intact(self):
        from video_flow.migrate import migrate
        from video_flow.hold_reconcile import capture
        p=import_legacy(self.store,self.project);pid=p['id'];migrate(self.store,pid,'用户要求接入')
        capture(self.store,pid)
        with self.store.connect(self.project,True) as db:
            row=db.execute("SELECT id,payload FROM events WHERE kind='hold_baseline' ORDER BY rowid DESC LIMIT 1").fetchone()
            old=json.loads(row['payload']);old.pop('workflow_hash');old.pop('history_hash')
            db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(old),row['id']))
        self.assertFalse(self.store.get(pid)['hold_reconcile']['baseline_recorded'])
        capture(self.store,pid)
        self.assertTrue(self.store.get(pid)['hold_reconcile']['baseline_recorded'])
        self.assertEqual(len(self.store.events(pid,'hold_baseline')),2)

    def test_verified_hold_release_reconciliation_preserves_unknown_tasks_and_pause(self):
        from video_flow.migrate import migrate
        from video_flow.hold_reconcile import capture,reconcile
        p=import_legacy(self.store,self.project);pid=p['id'];migrate(self.store,pid,'用户要求接入旧项目')
        capture(self.store,pid);capture(self.store,pid)
        self.assertEqual(len(self.store.events(pid,'hold_baseline')),1)
        self.assertTrue(self.store.get(pid)['hold_reconcile']['baseline_recorded'])
        workflow=json.loads((self.project/'workflow.json').read_text())
        old=workflow.pop('hold');workflow.setdefault('history',[]).append({'event':'release','old_hold':old,'user_evidence':'用户明确要求继续','at':'test'})
        (self.project/'workflow.json').write_text(json.dumps(workflow))
        reconcile(self.store,pid,'核对引擎解除记录及原项目文件')
        current=self.store.get(pid)
        self.assertEqual(current['source_conflict'],'');self.assertTrue(current['paused'])
        self.assertTrue(current['hold_reconcile']['release_verified'])
        self.assertEqual(sum(j['state']=='unknown' for j in current['jobs']),1)
        original=(self.project/'shots.json').read_bytes()
        (self.project/'shots.json').write_text('{"shots": []}')
        self.assertTrue(self.store.get(pid)['source_conflict'])
        with self.assertRaises(Conflict):self.store.set_paused(pid,False)
        (self.project/'shots.json').write_bytes(original)
        self.store.set_paused(pid,False)
        self.assertFalse(self.store.get(pid)['paused'])
        self.assertEqual(sum(j['state']=='unknown' for j in self.store.get(pid)['jobs']),1)

    def test_release_reconciliation_refuses_missing_evidence_and_changed_source(self):
        from video_flow.migrate import migrate
        from video_flow.hold_reconcile import capture,reconcile
        p=import_legacy(self.store,self.project);pid=p['id'];migrate(self.store,pid,'用户要求接入')
        capture(self.store,pid)
        workflow=json.loads((self.project/'workflow.json').read_text())
        old=workflow.pop('hold');workflow['history']=[{'event':'release','old_hold':old,'user_evidence':''}]
        (self.project/'workflow.json').write_text(json.dumps(workflow))
        with self.assertRaisesRegex(Conflict,'缺少真实依据'):
            reconcile(self.store,pid,'核对测试')
        workflow['history'][0]['user_evidence']='用户明确要求继续'
        workflow['plan']={'unexpected':'change'}
        (self.project/'workflow.json').write_text(json.dumps(workflow))
        with self.assertRaisesRegex(Conflict,'工作流或原有历史'):
            reconcile(self.store,pid,'核对测试')
        workflow.pop('plan');(self.project/'workflow.json').write_text(json.dumps(workflow))
        (self.project/'shots.json').write_text('{"shots": []}')
        with self.assertRaisesRegex(Conflict,'来源已变化'):
            reconcile(self.store,pid,'核对测试')
        self.assertTrue(self.store.get(pid)['paused'])
        self.assertFalse(self.store.events(pid,'hold_release_reconciled'))

    def test_external_removal_of_preserved_hold_requires_reconciliation(self):
        from video_flow.migrate import migrate
        p=import_legacy(self.store,self.project)
        migrate(self.store,p['id'],'用户要求接入旧项目')
        workflow=json.loads((self.project/'workflow.json').read_text())
        workflow['hold']=None
        (self.project/'workflow.json').write_text(json.dumps(workflow))
        current=self.store.get(p['id'])
        self.assertIn('停止标记已被外部移除',current['source_conflict'])
        self.assertTrue(current['paused'])
        with self.assertRaisesRegex(Conflict,'停止标记已被外部移除'):
            self.store.set_paused(p['id'],False)
        self.assertTrue(self.store.get(p['id'])['paused'])
        self.assertEqual(sum(j['state']=='unknown' for j in self.store.get(p['id'])['jobs']),1)

    def test_held_migrated_project_reports_source_changes_without_overwriting(self):
        from video_flow.migrate import migrate
        p=import_legacy(self.store,self.project)
        migrated=migrate(self.store,p['id'],'用户要求接入旧项目')
        self.assertEqual(migrated['source_conflict'],'')
        shots=json.loads((self.project/'shots.json').read_text())
        shots['shots'][0]['purpose']='外部修改'
        (self.project/'shots.json').write_text(json.dumps(shots,ensure_ascii=False))
        current=self.store.get(p['id'])
        self.assertIn('来源文件发生变化',current['source_conflict'])
        self.assertTrue(current['paused'])
        self.assertEqual(current['engine_hold']['reason'],'unknown')
        self.assertEqual(json.loads((self.project/'shots.json').read_text())['shots'][0]['purpose'],'外部修改')
        self.assertEqual(current['shots'][0]['title'],'开场')

    @confirmed_reservations
    def test_migrate_preserves_source_hold_unknown_and_pauses(self):
        from video_flow.migrate import migrate
        from video_flow.engine import prepare
        p=import_legacy(self.store,self.project)
        result=migrate(self.store,p['id'],'用户要求旧项目接入')
        self.assertFalse(result['legacy']);self.assertTrue(result['paused']);self.assertEqual(result['engine_dir'],'.')
        self.assertEqual(next(x for x in result['scripts'] if x['id']==result['script_id'])['state'],'imported')
        self.assertEqual(sum(j['state']=='unknown' for j in result['jobs']),1)
        policy=json.loads((self.project/'project.json').read_text())['auto_flow']
        self.assertEqual(policy['same_issue_limit'],2)
        self.assertNotIn('retake_budget_usd',policy)
        self.assertNotIn('budget',json.loads(self.store.events(p['id'],'legacy_migrated')[0]['payload']))
        for name,digest in self.before.items():
            if name!='project.json':self.assertEqual(hashlib.sha256((self.project/name).read_bytes()).hexdigest(),digest)
        self.assertEqual(json.loads((self.project/'workflow.json').read_text())['hold'],{'reason':'unknown'})
        self.assertEqual(prepare(result),self.project.resolve())
        self.assertEqual((self.project/'script.md').read_text(),'旧剧本')
        self.assertEqual((self.project/'.video-flow-pre-migration-project.json').read_bytes(),
                         json.dumps({'title':'旧项目','target_seconds':10,'ratio':'9:16','budget':{'authorized':True,'limit_usd':'8.5'}}).encode())
        self.assertEqual(result['engine_hold']['reason'],'unknown')
        with self.assertRaisesRegex(Conflict,'停止标记'):
            self.store.set_paused(p['id'],False)
        # Simulate a hold appearing after a project had already resumed.
        with self.store.connect(self.project,True) as db:
            db.execute('UPDATE project SET paused=0')
        shot=result['shots'][0]
        with self.assertRaisesRegex(Conflict,'已有视频任务或素材'):
            self.store.start_job(p['id'],{'kind':'video','segment_id':shot['segment_id'],'shot_id':shot['id'],
                                         'request_key':'duplicate'})
        task=self.store.start_job(p['id'],{'kind':'video_retake','segment_id':shot['segment_id'],'shot_id':shot['id'],
                 'request_key':'hold-test','issue_key':'test','model':result['video_model'],'resolution':result['video_resolution'],'duration':5,'image_count':1})
        with self.assertRaisesRegex(Conflict,'停止标记'):self.store.begin_video_submission(p['id'],task,require_storyboard=False)
        self.store.set_paused(p['id'],True)
        self.assertEqual(migrate(self.store,p['id'],'用户要求旧项目接入')['id'],p['id'])

    def test_migrate_refuses_changed_shot_order(self):
        from video_flow.migrate import migrate
        p=import_legacy(self.store,self.project)
        data=json.loads((self.project/'shots.json').read_text());data['shots'].reverse()
        (self.project/'shots.json').write_text(json.dumps(data))
        with self.assertRaises(Conflict):migrate(self.store,p['id'],'用户要求接入')
        self.assertTrue(self.store.get(p['id'])['legacy'])
        self.assertNotIn('auto_flow',json.loads((self.project/'project.json').read_text()))

    def test_failed_write_rolls_back_original_config(self):
        from unittest.mock import patch
        from video_flow.migrate import migrate
        from video_flow.engine import write_atomic
        p=import_legacy(self.store,self.project)
        def fail_marker(path,content):
            if Path(path).name=='.flow-script.json':raise OSError('模拟写入故障')
            write_atomic(path,content)
        with patch('video_flow.migrate.write_atomic',side_effect=fail_marker):
            with self.assertRaises(OSError):migrate(self.store,p['id'],'用户要求接入')
        self.assertEqual(hashlib.sha256((self.project/'project.json').read_bytes()).hexdigest(),self.before['project.json'])
        self.assertTrue(self.store.get(p['id'])['legacy'])
        self.assertFalse((self.project/'.flow-script.json').exists())
