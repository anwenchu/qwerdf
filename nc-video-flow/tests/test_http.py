from legacy_handoff import as_legacy_handoff, confirm_legacy
import json
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from video_flow.server import Server
from video_flow.store import Store

class HttpFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(self.tmp.name)
        self.server=Server(('127.0.0.1',0),self.store)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base='http://127.0.0.1:'+str(self.server.server_port)
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()
    def call(self,path,data=None,headers=None):
        content=None if data is None else json.dumps(data).encode()
        req=urllib.request.Request(self.base+path,data=content,headers=headers or {'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=3) as resp:return json.load(resp)
    def test_project_models_are_isolated_and_saved_together(self):
        config = self.call('/api/config')
        self.assertIn(config['default_codex_model'],config['codex_models'])
        body = dict(name='可换模型',api_seconds=10,aspect='9:16')
        other = self.call('/api/projects',body)
        model = 'grok-imagine-video-1.5'
        original = self.call('/api/projects',dict(body,codex_model='gpt-first',video_model=model,video_resolution='480p'))
        pid = original['id']
        url = '/api/projects/'+pid
        endpoint = url+'/model-settings'
        self.assertEqual(original['codex_model_override'],'gpt-first')
        self.store.set_paused(pid,True)
        before = self.call(url)
        expected = dict(codex_model='gpt-first',video_model=model,video_resolution='480p')
        change = dict(codex_model='gpt-next',video_model=model+'-lite',video_resolution='720p',expected=expected)
        for bad in [dict(change,codex_model='gpt bad'),dict(change,video_model='invalid'),
                    dict(change,video_resolution=[]),dict(change,codex_model=42)]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.call(endpoint,bad)
            self.assertEqual(error.exception.code,400)
        self.assertEqual(self.call(url)['version'],before['version'])
        self.assertTrue(self.call(endpoint,change)['ok'])
        updated = self.call(url)
        for key in expected:
            self.assertEqual(updated[key],change[key])
        for key in ('jobs','scripts','api_seconds','paused','state','assets'):
            self.assertEqual(updated[key],before[key])
        with self.assertRaises(urllib.error.HTTPError) as stale:
            self.call(endpoint,dict(codex_model='gpt-stale',expected=expected))
        self.assertEqual(stale.exception.code,409)
        self.assertEqual(Store(self.tmp.name).get(pid)['codex_model'],'gpt-next')
        self.assertIn('gpt-next',(Path(original['path'])/'项目状态.md').read_text())
        self.assertEqual(self.call('/api/projects/'+other['id'])['codex_model'],config['default_codex_model'])
        self.call(endpoint,dict(codex_model=''))
        reset = self.call(url)
        self.assertFalse(reset['codex_model_override'])
        self.assertEqual(reset['codex_model'],config['default_codex_model'])
        self.assertEqual(reset['video_model'],model+'-lite')
    def test_segment_switch_and_manual_cut_on_paused_project(self):
        project = self.store.create('试剪', 8, '9:16')
        pid = project['id']
        url = '/api/projects/'+pid
        script = self.store.save_draft(pid, '人物转身。')
        self.store.confirm_script(pid, script, 'confirmed')
        sid = self.store.add_segment(pid,dict(position=1,start=0,end=8,title='转身'))
        self.store.set_paused(pid, True)
        before = self.call(url)
        payload = dict(action='pause',segment_id=sid,version=before['version'])
        self.assertTrue(self.call(url+'/segment-control',payload)['paused'])
        held = self.call(url)
        self.assertTrue(held['paused'] and held['segments'][0]['paused'])
        self.assertFalse(held['segments'][0]['cut_ready'])
        for action, data in [('segment-control',payload),('segment-cut',dict(segment_ids=[sid],version=held['version']))]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.call(url+'/'+action,data)
            self.assertEqual(error.exception.code,409)
        self.assertFalse(self.call(url+'/segment-control',dict(payload,action='resume',version=held['version']))['paused'])
        after = self.call(url)
        self.assertTrue(after['paused'])
        self.assertEqual(after['jobs'],before['jobs'])

    def test_dynamic_duration_does_not_set_a_fifteen_second_timeline(self):
        self.assertIn('dynamic', self.call('/api/config')['duration_modes'])
        body = dict(name='动态短剧', duration_mode='dynamic', aspect='9:16')
        with self.assertRaises(urllib.error.HTTPError):
            self.call('/api/projects', dict(body, api_seconds=8))
        project = self.call('/api/projects', body)
        self.assertEqual((project['duration_mode'], project['api_seconds'], project['duration']), ('dynamic', 15, 0))
        self.assertEqual(self.call('/api/projects')['projects'][0]['duration_mode'], 'dynamic')

    def test_api_video_duration_is_not_a_project_limit(self):
        project=self.call('/api/projects',dict(name='新建长剧',api_seconds='10',aspect='9:16'))
        pid=project['id']
        self.assertEqual((project['api_seconds'],project['duration']),(10,0))
        script=self.store.save_draft(pid,'测试剧本')
        self.store.confirm_script(pid,script,'confirm')
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.call(f'/api/projects/{pid}/segments',dict(position=1,title='第一场',start=0,end=10,script_id=script))
        self.assertEqual(err.exception.code,409)
        from video_flow.production_script import compile_script
        plan = dict(script_sha256=compile_script('测试剧本',script)[1]['sha256'],
                    review=dict(performance='逐句试读，留足停顿', pace='切到听者的反应'),
                    segments=[dict(title='第一场',first='B001',last='B001', shots=[
                        dict(action='全景试演',cut='转近景',seconds=35),dict(action='特写试演',cut='落幕',seconds=40)])])
        response=self.call(f'/api/projects/{pid}/paper-cut',dict(script_id=script,plan=plan))
        self.assertEqual(response['duration'],75)
        listed=self.call('/api/projects')['projects'][0]
        self.assertEqual((listed['api_seconds'], listed['duration']),(10,75))

    def test_storyboard_snapshot_endpoint_returns_exact_versioned_base(self):
        import hashlib,subprocess,sys
        project=self.store.create('分镜快照',10,'9:16');pid=project['id']
        script=self.store.save_draft(pid,'测试剧本');self.store.confirm_script(pid,script,'confirm')
        segment=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        production=Path(project['path'])/'production';production.mkdir()
        board=production/'shots.json';board.write_text('{"shots":[{"id":"S001","action":"等待"}]}')
        url=f'/api/projects/{pid}/segments/{segment}/storyboard-snapshot'
        data=self.call(url,{'version':1,'script_id':script})
        self.assertEqual(data['board_sha256'],hashlib.sha256(board.read_bytes()).hexdigest())
        self.assertEqual(data['shot_ids'],['S001'])
        with self.assertRaises(urllib.error.HTTPError) as error:self.call(url,{'version':2,'script_id':script})
        self.assertEqual(error.exception.code,409)
        snap=Path(project['path'])/'drafts'/'snapshot.json';snap.write_text(json.dumps(data,ensure_ascii=False))
        changes=Path(project['path'])/'drafts'/'changes.json';changes.write_text(json.dumps({'S001':{'action':'走近车门'}},ensure_ascii=False))
        command=[sys.executable,'-m','video_flow.cli','--port',str(self.server.server_port),'storyboard',pid,segment,str(changes),
                 '--version','1','--script-id',script,'--snapshot',str(snap),'--note','测试版本化提案','--request-key','snapshot-write']
        wrong=dict(data,segment_id='not-this-segment');snap.write_text(json.dumps(wrong,ensure_ascii=False))
        denied=subprocess.run(command,capture_output=True,text=True)
        self.assertNotEqual(denied.returncode,0);self.assertIn('快照与项目、段落或版本不一致',denied.stderr)
        snap.write_text(json.dumps(data,ensure_ascii=False))
        done=subprocess.run(command,capture_output=True,text=True)
        self.assertEqual(done.returncode,0,done.stderr)
        self.assertEqual(json.loads(board.read_text())['shots'][0]['action'],'走近车门')
    def test_storyboard_snapshot_reports_unprepared_engine(self):
        project=self.store.create('引擎未准备',10,'9:16');pid=project['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(f'/api/projects/{pid}/segments/{seg}/storyboard-snapshot',{'version':1,'script_id':script})
        self.assertEqual(error.exception.code,409)
        self.assertIn('引擎项目尚未准备',json.load(error.exception)['error'])
    def test_claim_launcher_exception_returns_retryable_status_without_losing_event(self):
        import os
        from unittest.mock import patch
        project=self.store.create('启动异常接口',5,'9:16');pid=project['id']
        script=self.store.save_draft(pid,'测试');confirm_legacy(self.store,pid,script,'confirm')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}), \
             patch('video_flow.worker.start',side_effect=RuntimeError('test launcher error')):
            claim=self.call(f'/api/projects/{pid}/events/confirm/claim',{})
        state=self.call(f'/api/projects/{pid}')
        self.assertEqual(next(j for j in state['jobs'] if j['id']==claim['job_id'])['state'],'failed')
        event=self.store.event_by_id(pid,'confirm')
        self.assertEqual((event['state'],event['launch_attempts']),('queued_local',1))
        self.assertIn('启动前发生异常',event['error'])
    def test_config_reports_unverified_background_visual_review(self):
        config=self.call('/api/config')
        self.assertFalse(config['background_visual_review_verified'])
        self.assertFalse(config['background_av_review_verified'])
    def test_pause_endpoint_rejects_string_without_changing_state(self):
        project=self.call('/api/projects',{'name':'暂停参数','duration':5,'aspect':'9:16'})
        path='/api/projects/'+project['id']
        self.call(path+'/pause',{'paused':True})
        with self.assertRaises(urllib.error.HTTPError) as error:self.call(path+'/pause',{'paused':'false'})
        self.assertEqual(error.exception.code,400)
        self.assertTrue(self.call(path)['paused'])
        self.call(path+'/pause',{'paused':False})
        self.assertFalse(self.call(path)['paused'])
    def test_draft_remains_local_until_confirmed_and_supersedes_old_handoff(self):
        project=self.call('/api/projects',{'name':'讨论交接','duration':10,'aspect':'9:16'})
        pid=project['id'];root='/api/projects/'+pid
        first=self.call(root+'/drafts',{'content':'第一版讨论稿'})['id']
        self.call(root+'/drafts',{'content':'第二版讨论稿'})
        state=self.call(root)
        self.assertEqual(state['state'],'讨论')
        self.assertFalse(self.store.pending_handoffs())
        self.assertFalse(any(j['kind']=='codex' for j in state['jobs']))
        self.call(root+'/confirm',{'script_id':first,'request_key':'confirmed-first'})
        as_legacy_handoff(self.store,pid,'confirmed-first')
        self.assertEqual([e['id'] for _,e in self.store.pending_handoffs()],['confirmed-first'])
        self.call(root+'/drafts',{'content':'继续讨论修改','base_script':first})
        self.assertFalse(self.store.pending_handoffs())
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/events/confirmed-first/claim',{})
        self.assertEqual(error.exception.code,409)
        self.assertFalse(any(j['kind']=='codex' for j in self.call(root)['jobs']))
    def test_same_name_projects_do_not_overwrite_existing_directory(self):
        existing=Path(self.tmp.name)/'同名项目';existing.mkdir();(existing/'保留.txt').write_text('原有内容')
        data={'name':'同名项目','duration':60,'aspect':'9:16'}
        first=self.call('/api/projects',data);second=self.call('/api/projects',data)
        self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(Path(first['path']).name,'同名项目-2')
        self.assertEqual(Path(second['path']).name,'同名项目-3')
        self.assertEqual((existing/'保留.txt').read_text(),'原有内容')
        for project in (first,second):
            state=self.call('/api/projects/'+project['id'])
            self.assertEqual(state['state'],'讨论')
            self.assertTrue((Path(project['path'])/'项目状态.md').is_file())
            self.assertFalse(state['jobs'])
        self.assertFalse(self.store.pending_handoffs())
    def test_video_model_limits_and_credentials_are_public_without_key_values(self):
        from unittest.mock import patch
        seed = 'doubao-seedance-2-0-260128'
        fast = 'doubao-seedance-2-0-fast-260128'
        grok = 'grok-imagine-video-1.5-lite'
        with patch('video_flow.engine.environment',return_value={'ARK_API_KEY':'private-test-key'}):
            config = self.call('/api/config')
        self.assertNotIn('private-test-key',json.dumps(config))
        self.assertNotIn('pricing',config)
        for model in (grok,seed,fast):
            self.assertIn(model,config['video_models'])
            self.assertEqual(config['video_model_keys'][model],model!=grok)
            self.assertEqual(config['video_model_min_seconds'][model],1 if model==grok else 4)
        self.assertEqual(config['video_model_resolutions'][fast],['480p','720p'])
        self.assertIn('1080p',config['video_model_resolutions'][seed])
        body = dict(name='模型规格',api_seconds=4,aspect='9:16',video_model=fast,video_resolution='720p')
        for invalid in (dict(body,api_seconds=3),dict(body,video_resolution='1080p')):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.call('/api/projects',invalid)
            self.assertEqual(error.exception.code,400)
            error.exception.close()
        short = self.call('/api/projects',dict(body,name='保留短片',api_seconds=3,video_model=grok))
        endpoint = '/api/projects/'+short['id']
        with self.assertRaises(urllib.error.HTTPError) as incompatible:
            self.call(endpoint+'/model-settings',dict(video_model=seed))
        self.assertEqual(incompatible.exception.code,400)
        incompatible.exception.close()
        self.assertEqual(self.call(endpoint)['video_model'],grok)
        project = self.call('/api/projects',body)
        self.assertEqual(project['video_model'],fast)
        endpoint = '/api/projects/'+project['id']
        self.assertNotIn('budget',self.call(endpoint))
        with self.assertRaises(urllib.error.HTTPError) as removed:
            self.call(endpoint+'/budget',{'budget':10})
        self.assertEqual(removed.exception.code,404)
        removed.exception.close()

    def test_art_definitions_through_service(self):
        import hashlib
        from video_flow.engine import prepare
        p=self.store.create('美术定义接口',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'B001 艾米等待。');self.store.confirm_script(pid,script,'confirm')
        prod=prepare(self.store.get(pid));file=prod/'assets.json'
        body={'script_id':script,'expected_sha256':hashlib.sha256(file.read_bytes()).hexdigest(),
              'items':[{'id':'C001','kind':'character','prompt':'测试角色','references':[]}],
              'note':'测试美术设计','request_key':'http-art-definitions'}
        result=self.call('/api/projects/'+pid+'/art-definitions',body)
        self.assertEqual(result['state'],'completed')
        self.assertEqual(self.call('/api/projects/'+pid+'/art-definitions',body),result)
        self.assertEqual(json.loads(file.read_text())['items'][0]['id'],'C001')
    def test_automation_toggle_is_local_and_requires_boolean(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            self.assertFalse(self.call('/api/config')['automation_enabled'])
            self.assertTrue(self.call('/api/automation',{'enabled':True})['automation_enabled'])
            self.assertTrue(self.call('/api/config')['automation_enabled'])
            with self.assertRaises(urllib.error.HTTPError):self.call('/api/automation',{'enabled':'yes'})
            self.assertFalse(self.call('/api/automation',{'enabled':False})['automation_enabled'])
    def test_model_availability_through_service(self):
        from unittest.mock import patch
        data={'checked_at':'test','models':{'grok-imagine-video-1.5-lite':True,'grok-imagine-video-1.5':False}}
        with patch('video_flow.model_availability.check',return_value=data):
            self.assertEqual(self.call('/api/model-availability'),data)
            project=self.store.create('模型检查',5,'9:16')
            self.assertEqual(self.call('/api/projects/'+project['id']+'/model-availability'),data)
    def test_bot_configuration_reports_invalid_address_without_disclosing_values(self):
        from unittest.mock import patch
        from video_flow.handoff import configuration_status
        for url in ('http://bot.test/hook','https://bot.test:bad/hook','https://bot.test/hook?secret=hidden','https://bot.test/white space'):
            with self.subTest(url=url),patch('video_flow.handoff.settings',return_value=(url,'secret-value')):
                config=self.call('/api/config')
                self.assertFalse(config['bot_configured']);self.assertEqual(config['bot_status'],'invalid_url')
                self.assertNotIn('secret-value',json.dumps(config));self.assertNotIn(url,json.dumps(config))
        self.assertEqual(configuration_status('https://bot.test/hook','key'),'configured')
        self.assertEqual(configuration_status('https://bot.test/hook',''),'missing')
    def test_codex_log_tail_starts_at_complete_event(self):
        p=self.store.create('长日志',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        job=self.store.claim_event(pid,'confirm')['job_id']
        path=Path(p['path'])/'drafts'/('codex-'+job+'.jsonl')
        tail=json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'最近进度'}},ensure_ascii=False)
        path.write_text(json.dumps({'message':'x'*70000})+'\n'+tail+'\n')
        response=self.call(f'/api/projects/{pid}/jobs/{job}/log')
        self.assertTrue(response['truncated']);self.assertEqual(response['content'],tail+'\n')
        path.write_text(tail+'\n')
        response=self.call(f'/api/projects/{pid}/jobs/{job}/log')
        self.assertFalse(response['truncated']);self.assertEqual(response['content'],tail+'\n')

    def test_old_codex_log_is_redacted_when_shown_on_dashboard(self):
        from unittest.mock import patch
        p=self.store.create('旧日志脱敏',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        job=self.store.claim_event(pid,'confirm')['job_id']
        secret='test-only-secret-12345';url='https://example.invalid/private-hook'
        path=Path(p['path'])/'drafts'/('codex-'+job+'.jsonl')
        original=json.dumps({'message':secret,'url':url})+'\n';path.write_text(original)
        with patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret,'VIDEO_FLOW_BOT_WEBHOOK_URL':url}):
            shown=self.call('/api/projects/'+pid+'/jobs/'+job+'/log')['content']
        self.assertNotIn(secret,shown);self.assertNotIn(url,shown);self.assertIn('[已隐藏]',shown)
        self.assertEqual(path.read_text(),original)
    def test_autonomous_revision_requires_current_context(self):
        p=self.store.create('自主修订快照',5,'9:16');pid=p['id'];root='/api/projects/'+pid
        old=self.store.save_draft(pid,'旧剧本');self.store.confirm_script(pid,old,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        production=Path(p['path'])/'production';production.mkdir();board=production/'shots.json'
        board.write_text('{"shots":[]}')
        body={'base_script':old,'content':'新剧本','note':'修复对白','affected':[seg]}
        with self.assertRaises(urllib.error.HTTPError) as missing:self.call(root+'/revise',body)
        self.assertEqual(missing.exception.code,400)
        body['context']=self.call(root+'/revision-context')
        board.write_text('{"shots":[{"id":"S001"}]}')
        with self.assertRaises(urllib.error.HTTPError) as stale:self.call(root+'/revise',body)
        self.assertEqual(stale.exception.code,409)
        self.assertEqual(self.store.get(pid)['script_id'],old)
        body['context']=self.call(root+'/revision-context')
        self.store.rollback(pid,seg,'剧本',1,note='测试段落修改')
        with self.assertRaises(urllib.error.HTTPError) as stale_segment:self.call(root+'/revise',body)
        self.assertEqual(stale_segment.exception.code,409)
        body['context']=self.call(root+'/revision-context')
        workflow=production/'workflow.json';workflow.write_text(json.dumps({'hold':{'reason':'暂停测试'}}))
        with self.assertRaises(urllib.error.HTTPError) as held:self.call(root+'/revise',body)
        self.assertEqual(held.exception.code,409)
        workflow.write_text(json.dumps({'hold':None}))
        revised=self.call(root+'/revise',body)['id']
        self.assertEqual(self.store.get(pid)['script_id'],revised)
        self.assertTrue(any(e['kind']=='local_continuation' and '自主修订后续作' in e['payload'] for e in self.store.get(pid)['events']))

    def test_revision_context_and_revision_cli(self):
        import subprocess,sys
        p=self.store.create('自主修订 CLI',5,'9:16');pid=p['id']
        old=self.store.save_draft(pid,'旧剧本');self.store.confirm_script(pid,old,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        prefix=[sys.executable,'-m','video_flow.cli','--port',str(self.server.server_port)]
        context=subprocess.run(prefix+['revision-context',pid],capture_output=True,text=True,timeout=10,check=True)
        snapshot=Path(self.tmp.name)/'revision-context.json';snapshot.write_text(context.stdout)
        script=Path(self.tmp.name)/'revised.txt';script.write_text('修订剧本')
        result=subprocess.run(prefix+['revise',pid,str(script),'--base-script',old,'--context',str(snapshot),
                                     '--note','修复对白','--affected',seg],capture_output=True,text=True,timeout=10,check=True)
        self.assertEqual(self.store.get(pid)['script_id'],json.loads(result.stdout)['id'])

    def test_script_impact_rejects_a_stale_segment_snapshot(self):
        from test_store import to_video
        p=self.store.create('剧本影响并发',10,'9:16');pid=p['id']
        old=self.store.save_draft(pid,'原剧本');self.store.confirm_script(pid,old,'old')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        version=to_video(self.store,pid,seg)
        new=self.store.save_draft(pid,'新剧本');self.store.confirm_script(pid,new,'new')
        endpoint='/api/projects/'+pid+'/script-impact'
        body={'script_id':new,'affected':[seg],'note':'比较说明','expected_segments':{seg:version},'expected_fingerprint':self.store.get(pid)['impact_fingerprint']}
        self.store.rollback(pid,seg,'分镜',version,'用户修改')
        with self.assertRaises(urllib.error.HTTPError) as error:self.call(endpoint,body)
        self.assertEqual(error.exception.code,409)
        self.assertTrue(any(e['kind']=='script_impact_pending' and e['state']=='pending' for e in self.store.get(pid)['events']))
        import subprocess,sys
        versions=Path(self.tmp.name)/'versions.json';versions.write_text(json.dumps({seg:version+1}))
        result=subprocess.run([sys.executable,'-m','video_flow.cli','--port',str(self.server.server_port),
            'script-impact',pid,'--script-id',new,'--affected',seg,'--note','重新比较',
            '--segment-versions',str(versions),'--impact-fingerprint',self.store.get(pid)['impact_fingerprint']],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),{'ok':True})
        self.assertEqual(self.store.get(pid)['segments'][0]['script_id'],new)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(endpoint,{'script_id':new,'affected':[],'note':'缺少快照'})
        self.assertEqual(error.exception.code,400)
    def test_script_impact_rejects_changed_storyboard_without_version_change(self):
        from video_flow.engine import prepare
        p=self.store.create('分镜比较并发',10,'9:16');pid=p['id']
        old=self.store.save_draft(pid,'原剧本');self.store.confirm_script(pid,old,'old')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        prod=prepare(self.store.get(pid));board=prod/'shots.json'
        board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
        new=self.store.save_draft(pid,'新剧本');self.store.confirm_script(pid,new,'new')
        state=self.store.get(pid)
        body={'script_id':new,'affected':[seg],'note':'比较说明',
              'expected_segments':{seg:state['segments'][0]['version']},'expected_fingerprint':state['impact_fingerprint']}
        board.write_text('{"shots":[{"id":"S001","action":"新动作"}]}')
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call('/api/projects/'+pid+'/script-impact',body)
        self.assertEqual(error.exception.code,409)
        self.assertTrue(any(e['kind']=='script_impact_pending' and e['state']=='pending' for e in self.store.get(pid)['events']))
    def test_creative_settings_scope_through_service(self):
        import hashlib
        from video_flow.engine import prepare
        from test_store import to_video
        p=self.store.create('局部人物接口',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'B001 艾米等待。');self.store.confirm_script(pid,script,'confirm')
        a=self.store.add_segment(pid,{'position':1,'title':'一','start':0,'end':2})
        b=self.store.add_segment(pid,{'position':2,'title':'二','start':2,'end':5})
        for n,segment in enumerate((a,b),1):self.store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':f'S00{n}'})
        va=to_video(self.store,pid,a);vb=to_video(self.store,pid,b)
        prod=prepare(self.store.get(pid));file=prod/'project.json'
        result=self.call('/api/projects/'+pid+'/creative-settings',{'script_id':script,'expected_sha256':hashlib.sha256(file.read_bytes()).hexdigest(),
            'changes':{'characters':[{'id':'C001','name':'艾米'}]},'note':'仅第一段人物变更','request_key':'scope-http','affected':[a]})
        self.assertEqual(result['state'],'completed')
        segments={s['id']:s for s in self.store.get(pid)['segments']}
        self.assertEqual((segments[a]['stage'],segments[a]['version']),('分镜',va+1))
        self.assertEqual((segments[b]['stage'],segments[b]['version']),('视频',vb))
    def test_project_script_review_and_versioned_rollback(self):
        self.assertEqual(self.call('/api/health')['service'],'video-flow')
        project=self.call('/api/projects',{'name':'流程测试','duration':60,'aspect':'9:16'});p=project['id'];root='/api/projects/'+p
        draft=self.call(root+'/drafts',{'content':'测试剧本'})['id']
        event=self.call(root+'/confirm',{'script_id':draft,'request_key':'test-confirm'})['id']
        self.assertEqual(event,'test-confirm')
        seg=self.call(root+'/segments',{'position':1,'title':'开场','start':0,'end':5,'script_id':draft})['id']
        self.call(root+'/segments/'+seg+'/script',{'excerpt':'测试剧本','version':1,'script_id':draft})
        self.assertEqual(self.call(root)['segment_scripts'][seg],'测试剧本')
        shot=self.call(root+'/segments/'+seg+'/shots',{'position':1,'title':'镜头','engine_id':'S001','version':1,'script_id':draft})['id']
        production=Path(self.store.get(p)['path'])/'production';production.mkdir()
        (production/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','action':'模拟动作'}]}))
        self.call(root+'/segments/'+seg+'/review',{'stage':'分镜','verdict':'pass','evidence':'已检查场景接切','version':1,'script_id':draft})
        self.call(root+'/segments/'+seg+'/advance',{'stage':'首帧','version':1})
        self.call(root+'/segments/'+seg+'/rollback',{'stage':'分镜','version':2,'note':'重写'})
        actual=self.call(root);self.assertEqual(actual['segments'][0]['version'],3)
        self.assertEqual(actual['segments'][0]['stage'],'分镜');self.assertEqual(actual['shots'][0]['id'],shot)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/segments/'+seg+'/advance',{'stage':'首帧','version':3})
        self.assertEqual(error.exception.code,409)
    def test_versioned_storyboard_write_through_service(self):
        import hashlib
        p=self.store.create('分镜写入接口',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        prod=Path(p['path'])/'production';prod.mkdir();board=prod/'shots.json'
        board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
        body={'version':1,'script_id':script,'expected_sha256':hashlib.sha256(board.read_bytes()).hexdigest(),
              'changes':{'S001':{'action':'新动作'}},'note':'修复因果','request_key':'http-write'}
        result=self.call(root+'/segments/'+seg+'/storyboard',body)
        self.assertEqual(result['state'],'completed');self.assertEqual(self.call(root+'/segments/'+seg+'/storyboard',body),result)
        self.assertEqual(json.loads(board.read_text())['shots'][0]['action'],'新动作')
    def test_storyboard_rebases_independent_change_through_service(self):
        import hashlib
        p=self.store.create('分镜独立合并',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        first=self.store.add_segment(pid,{'position':1,'title':'段一','start':0,'end':5})
        second=self.store.add_segment(pid,{'position':2,'title':'段二','start':5,'end':10})
        self.store.add_shot(pid,first,{'position':1,'title':'镜一','engine_id':'S001'})
        for position,sid in enumerate(('S002','S003'),1):self.store.add_shot(pid,second,{'position':position,'title':'镜','engine_id':sid})
        prod=Path(p['path'])/'production';prod.mkdir();board=prod/'shots.json'
        original={'shots':[{'id':sid,'action':'原动作'} for sid in ('S001','S002','S003')]}
        base=json.dumps(original,ensure_ascii=False);board.write_text(base)
        body={'version':1,'script_id':script,'expected_sha256':hashlib.sha256(base.encode()).hexdigest(),
              'base_storyboard':base,'changes':{'S001':{'action':'段一修改'}},'note':'并行设计','request_key':'http-rebase'}
        original['shots'][2]['action']='段二修改';board.write_text(json.dumps(original,ensure_ascii=False))
        self.assertEqual(self.call(root+'/segments/'+first+'/storyboard',body)['state'],'completed')
        shots=json.loads(board.read_text())['shots']
        self.assertEqual([shots[0]['action'],shots[2]['action']],['段一修改','段二修改'])

    def test_storyboard_metadata_through_service(self):
        import hashlib
        p=self.store.create('分镜剧本绑定',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        text='B001 场景\n';script=self.store.save_draft(pid,text);self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        prod=Path(p['path'])/'production';prod.mkdir();board=prod/'shots.json';board.write_text('{"shots":[]}')
        script_hash=hashlib.sha256(text.encode()).hexdigest();(prod/'script.md').write_text(text)
        (prod/'.flow-script.json').write_text(json.dumps({'script_id':script,'sha256':script_hash}))
        body={'version':1,'script_id':script,'expected_sha256':hashlib.sha256(board.read_bytes()).hexdigest(),
              'changes':{},'metadata':{'script_sha256':script_hash,'required_beats':['B001']},
              'note':'绑定已核对剧本','request_key':'meta-http'}
        result=self.call(root+'/segments/'+seg+'/storyboard',body)
        self.assertEqual(result['state'],'completed');self.assertEqual(json.loads(board.read_text())['required_beats'],['B001'])
    def test_creative_handoff_through_service(self):
        import hashlib
        from video_flow.engine import prepare
        p=self.store.create('创作接口',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'B001 公交车到站');self.store.confirm_script(pid,script,'confirm')
        prod=prepare(self.store.get(pid));script_hash=hashlib.sha256((prod/'script.md').read_bytes()).hexdigest()
        content={'version':1,'script_sha256':script_hash,'characters':[],'beats':[{'id':'B001'}]}
        content['story']=dict(viewing_promise='能赶上车吗',expectation='末班车已经开走',effect='温情，最后一刻接到客人',
                              arc=dict(hook='B001',turn='B001',payoff='B001'))
        body={'script_id':script,'expected_sha256':'missing','content':content,'note':'创作交接','request_key':'creative-http'}
        result=self.call(root+'/creative',body)
        self.assertEqual(result['state'],'completed');self.assertEqual(self.call(root+'/creative',body),result)
        self.assertEqual(json.loads((prod/'creative.json').read_text())['beats'][0]['id'],'B001')
    def test_creative_settings_through_service(self):
        import hashlib
        from video_flow.engine import prepare
        p=self.store.create('人物设置接口',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'B001 艾米打开门。');self.store.confirm_script(pid,script,'confirm')
        prod=prepare(self.store.get(pid));config=prod/'project.json'
        before=json.loads(config.read_text())
        body={'script_id':script,'expected_sha256':hashlib.sha256(config.read_bytes()).hexdigest(),
              'changes':{'characters':[{'id':'C001','name':'艾米','voice':'女声'}]},
              'note':'设计人物','request_key':'settings-http'}
        result=self.call(root+'/creative-settings',body)
        self.assertEqual(result['state'],'completed');self.assertEqual(self.call(root+'/creative-settings',body),result)
        after=json.loads(config.read_text());self.assertEqual(after['characters'][0]['id'],'C001')
        self.assertEqual(after['auto_flow'],before['auto_flow'])
    def test_art_bind_through_service(self):
        import hashlib
        from unittest.mock import patch
        p=self.store.create('首帧绑定接口',5,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        prod=Path(p['path'])/'production';prod.mkdir();(prod/'assets').mkdir()
        board=prod/'shots.json';board.write_text('{"shots":[{"id":"S001","action":"等待"}]}')
        (prod/'assets.json').write_text('{"items":[{"id":"F001","kind":"frame"}]}')
        image=prod/'assets'/'fixture.png';image.write_bytes(b'fixture')
        self.store.review(pid,seg,'分镜','pass','已检查',version=1,script_id=script,require_engine=True)
        self.store.set_stage(pid,seg,'首帧',1,require_engine=True)
        plan_body={'version':2,'script_id':script,'shot_id':shot,'engine_asset_id':'F001','request_key':'plan-http'}
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            plan=self.call(root+'/segments/'+seg+'/art-plan',plan_body)
        body={**plan_body,'plan_id':plan['id'],'expected_sha256':hashlib.sha256(board.read_bytes()).hexdigest(),'request_key':'bind-http'}
        candidate={'id':'fixture','file':'assets/fixture.png','sha256':hashlib.sha256(b'fixture').hexdigest(),
                   'fingerprint':'fixture-plan','flow_plan_id':plan['id']}
        # Bind re-reads the engine plan under lock. Keep both engine calls on the
        # same offline fixture while retaining the service's reference/version checks.
        with patch('video_flow.art_bind._approved',return_value=candidate), \
             patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            result=self.call(root+'/segments/'+seg+'/art-bind',body)
        self.assertEqual(result['state'],'completed');self.assertEqual(len(self.call(root)['assets']),1)
        self.assertEqual(json.loads(board.read_text())['shots'][0]['first_frame'],'assets/fixture.png')
    def test_health_check_rejects_different_project_root(self):
        from video_flow.healthcheck import check
        self.assertEqual(check(self.base+'/api/health',self.tmp.name),0)
        with tempfile.TemporaryDirectory() as another:
            self.assertEqual(check(self.base+'/api/health',another),1)
    def test_health_check_distinguishes_refused_port_from_wrong_service(self):
        import socket
        from video_flow.healthcheck import check
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        self.assertEqual(check(f'http://127.0.0.1:{port}/api/health',self.tmp.name),2)
        self.assertEqual(check(self.base+'/api/projects',self.tmp.name),1)
    def test_old_codex_cannot_create_segment_or_shot_after_version_change(self):
        p=self.store.create('并发版本',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'旧剧本');self.store.confirm_script(pid,script,'confirm-old')
        seg=self.call(root+'/segments',{'position':1,'title':'段','start':0,'end':5,'script_id':script})['id']
        self.call(root+'/segments/'+seg+'/shots',{'position':1,'title':'原镜','version':1,'script_id':script})
        self.store.review(pid,seg,'分镜','pass','测试审查',version=1,script_id=script)
        self.store.set_stage(pid,seg,'首帧',1);self.store.rollback(pid,seg,'分镜',2)
        stale={'position':2,'title':'过期镜','version':1,'script_id':script}
        with self.assertRaises(urllib.error.HTTPError) as error:self.call(root+'/segments/'+seg+'/shots',stale)
        self.assertEqual(error.exception.code,409)
        self.assertEqual(len(self.store.get(pid)['shots']),1)
        new_script=self.store.save_draft(pid,'新剧本');self.store.confirm_script(pid,new_script,'confirm-new')
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/segments',{'position':2,'title':'过期段','start':5,'end':10,'script_id':script})
        self.assertEqual(error.exception.code,409)
        self.assertEqual(len(self.store.get(pid)['segments']),1)
    def test_storyboard_review_cannot_pass_before_engine_shots_exist(self):
        p=self.store.create('审查输入',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/segments/'+seg+'/review',{'stage':'分镜','verdict':'pass','evidence':'检查',
                                                        'version':1,'script_id':script})
        self.assertEqual(error.exception.code,409)
        self.assertFalse(self.store.get(pid)['reviews'])
    def test_old_unbound_storyboard_review_cannot_advance_via_api(self):
        p=self.store.create('旧审查',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.store.review(pid,seg,'分镜','pass','旧审查未绑定文件',version=1,script_id=script)
        production=Path(p['path'])/'production';production.mkdir()
        (production/'shots.json').write_text(json.dumps({'shots':[{'id':'S001'}]}))
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/segments/'+seg+'/advance',{'stage':'首帧','version':1})
        self.assertEqual(error.exception.code,409)
        self.call(root+'/segments/'+seg+'/review',{'stage':'分镜','verdict':'pass','evidence':'已检查最新分镜',
                                                   'version':1,'script_id':script})
        self.assertTrue(self.call(root+'/segments/'+seg+'/advance',{'stage':'首帧','version':1})['ok'])
    def test_old_segment_task_is_rejected_before_video_submission(self):
        from unittest.mock import patch
        p=self.store.create('任务版本',10,'9:16');pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        self.store.review(pid,seg,'分镜','pass','测试审查',version=1,script_id=script)
        self.store.set_stage(pid,seg,'首帧',1);self.store.rollback(pid,seg,'分镜',2)
        base={'segment_id':seg,'shot_id':shot,'segment_version':1,'script_id':script}
        with patch('video_flow.executor.submit') as submit:
            for kind in ('director','video','video_retake'):
                payload={**base,'kind':kind,'request_key':'stale-'+kind,'issue_key':'hands',
                         'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5}
                with self.subTest(kind=kind),self.assertRaises(urllib.error.HTTPError) as error:
                    self.call(root+'/jobs',payload)
                self.assertEqual(error.exception.code,409)
            submit.assert_not_called()
        self.assertFalse(self.store.get(pid)['jobs'])
    def test_timeline_and_shot_order_endpoints_apply_versioned_changes(self):
        p=self.store.create('接口排序',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        first=self.store.add_shot(pid,seg,{'position':1,'title':'一'})
        second=self.store.add_shot(pid,seg,{'position':2,'title':'二'})
        root='/api/projects/'+pid
        self.assertTrue(self.call(root+'/timeline',{'changes':[{'id':seg,'version':1,'script_id':script,
                        'position':1,'title':'新段','start':0,'end':6}]})['ok'])
        self.assertTrue(self.call(root+'/segments/'+seg+'/shot-order',{'version':2,'script_id':script,
                        'changes':[{'id':first,'position':2,'title':'一'},{'id':second,'position':1,'title':'二'}]})['ok'])
        state=self.store.get(pid);self.assertEqual(state['segments'][0]['title'],'新段')
        self.assertEqual([s['id'] for s in state['shots']],[second,first])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(root+'/timeline',{'changes':[{'id':seg,'version':1,'script_id':script,
                      'position':1,'title':'过期','start':0,'end':5}]})
        self.assertEqual(error.exception.code,409)
    def test_codex_cli_adjusts_existing_timeline_and_shots(self):
        import subprocess,sys
        p=self.store.create('CLI 排序',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        first=self.store.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
        second=self.store.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'})
        folder=Path(p['path'])/'drafts';timeline=folder/'test-timeline.json';shots=folder/'test-shots.json'
        timeline.write_text(json.dumps([{'id':seg,'version':1,'script_id':script,'position':1,
                                         'title':'调整段','start':0,'end':8}],ensure_ascii=False))
        shots.write_text(json.dumps([{'id':first,'position':2,'title':'一'},
                                     {'id':second,'position':1,'title':'二'}],ensure_ascii=False))
        base=[sys.executable,'-B','-m','video_flow.cli','--port',str(self.server.server_port)]
        for command in ([*base,'timeline',pid,str(timeline)],
                        [*base,'shot-order',pid,seg,str(shots),'--version','2','--script-id',script]):
            result=subprocess.run(command,capture_output=True,text=True,timeout=15)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertTrue(json.loads(result.stdout)['ok'])
        state=self.store.get(pid)
        self.assertEqual(state['segments'][0]['version'],3)
        self.assertEqual([s['engine_id'] for s in state['shots']],['S002','S001'])
    def test_external_client_cannot_finish_service_managed_tasks(self):
        p=self.store.create('任务状态保护',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'handoff')
        codex=self.store.claim_event(pid,'handoff')['job_id']
        edit=self.store.start_job(pid,{'kind':'edit','request_key':'edit'})
        self.store.begin_codex_launch(pid,codex)
        self.store.begin_local_job(pid,edit,'edit')
        for job in (codex,edit):
            with self.subTest(job=job):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.call('/api/projects/'+pid+'/jobs/'+job,{'state':'completed','detail':'伪造完成'})
                self.assertEqual(error.exception.code,409)
        result=self.store.get(pid)
        self.assertEqual({j['id']:j['state'] for j in result['jobs'] if j['id'] in (codex,edit)},
                         {codex:'running',edit:'running'})
        self.assertFalse(any(e['kind']=='local_continuation' for e in result['events']))
    def test_local_asset_range(self):
        p=self.store.create('播放测试',10,'9:16');path=Path(p['path'])/'assets'/'video.mp4';path.write_bytes(b'1234567890')
        a=self.store.add_asset(p['id'],{'kind':'preview','path':'assets/video.mp4'})
        req=urllib.request.Request(self.base+'/api/projects/'+p['id']+'/assets/'+a,headers={'Range':'bytes=2-5'})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status,206);self.assertEqual(r.read(),b'3456')
            self.assertEqual(r.headers['Cache-Control'],'no-store')
        with urllib.request.urlopen(self.base+'/api/projects/'+p['id']+'/assets/'+a) as r:
            self.assertEqual(r.headers['Cache-Control'],'no-store');self.assertEqual(r.read(),b'1234567890')
        with urllib.request.urlopen(self.base+'/app.js') as r:self.assertEqual(r.headers['Cache-Control'],'no-store')
        req=urllib.request.Request(self.base+'/api/projects/'+p['id']+'/assets/'+a,headers={'Range':'bytes=20-'})
        with self.assertRaises(urllib.error.HTTPError) as error:urllib.request.urlopen(req)
        self.assertEqual(error.exception.code,416)
        self.assertEqual(error.exception.headers['Content-Range'],'bytes */10')
    def test_shot_detail_supplies_speaker_names_with_dialogue(self):
        p=self.store.create('对白详情',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'对白');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        engine=Path(p['path'])/'production';engine.mkdir()
        (engine/'project.json').write_text(json.dumps({'characters':[{'id':'C001','name':'艾米'}]},ensure_ascii=False))
        (engine/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','dialogue':[{'speaker':'C001','text':'Hello','zh':'你好','at':1}],
            'cinema':{'scene':'门口','cut_motivation':'看到对方反应后切镜','staging':'面向门口'}}]},ensure_ascii=False))
        detail=self.call('/api/projects/'+pid+'/shots/'+shot)
        self.assertEqual(detail['speaker_names'],{'C001':'艾米'})
        self.assertEqual(detail['dialogue'][0]['text'],'Hello')
        self.assertEqual(detail['cinema']['cut_motivation'],'看到对方反应后切镜')
    def test_duplicate_preview_request_does_not_fail_running_job(self):
        from unittest.mock import patch
        p=self.store.create('重复预览',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        job=self.store.start_job(pid,{'kind':'edit','request_key':'preview'})
        started=threading.Event();release=threading.Event()
        def fake_render(_store,_pid,_job,started_job):
            self.assertEqual(started_job['id'],job)
            started.set();release.wait(3)
        path='/api/projects/'+pid+'/jobs/'+job+'/render'
        with patch('video_flow.executor.render_preview',side_effect=fake_render):
            try:
                self.assertTrue(self.call(path,{})['ok']);self.assertTrue(started.wait(1))
                with self.assertRaises(urllib.error.HTTPError) as error:self.call(path,{})
                self.assertEqual(error.exception.code,409)
                actual=next(j for j in self.store.get(pid)['jobs'] if j['id']==job)
                self.assertEqual(actual['state'],'running')
            finally:release.set()
    def test_unexpected_preview_crash_records_failure_and_local_recovery(self):
        import time
        from unittest.mock import patch
        p=self.store.create('预览异常',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        job=self.store.start_job(pid,{'kind':'edit','request_key':'preview-crash'})
        path='/api/projects/'+pid+'/jobs/'+job+'/render'
        with patch('video_flow.executor.render_preview',side_effect=RuntimeError('不应出现在界面的内部细节')):
            self.assertTrue(self.call(path,{})['ok'])
            for _ in range(50):
                actual=next(j for j in self.store.get(pid)['jobs'] if j['id']==job)
                if actual['state']=='failed':break
                time.sleep(.02)
        self.assertEqual(actual['state'],'failed')
        self.assertIn('意外中断',actual['detail'])
        self.assertNotIn('内部细节',actual['detail'])
        self.assertTrue(any(e['kind']=='preview_failed' and e['state']=='pending' for e in self.store.get(pid)['events']))
    def test_live_provider_change_preserves_original_request_and_review_history(self):
        from unittest.mock import patch
        grok='grok-imagine-video-1.5-lite'
        fast='doubao-seedance-2-0-fast-260128'
        p=self.call('/api/projects',dict(name='跨服务商切换',duration=5,aspect='9:16',
                                         video_model=grok,video_resolution='1080p'))
        pid=p['id'];root='/api/projects/'+pid
        script=self.store.save_draft(pid,'保留剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.store.review(pid,seg,'分镜','pass','测试审查',version=1,script_id=script)
        job=self.store.start_job(pid,dict(kind='video',segment_id=seg,shot_id=shot,request_key='original'))
        self.store.update_job(pid,job,'submitted',remote_id='original-grok-id')
        before=self.call(root)
        change=dict(video_model=fast,video_resolution='720p')
        with patch('video_flow.executor.submit') as submit:
            with patch.object(self.store,'service_identity',{'instance_id':'worker'},create=True), \
                 self.assertRaises(urllib.error.HTTPError) as forbidden:
                self.call(root+'/model-settings',change,headers={'Content-Type':'application/json','X-Video-Flow-Instance':'worker'})
            self.assertEqual(forbidden.exception.code,403)
            forbidden.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as invalid:
                self.call(root+'/model-settings',dict(change,video_resolution='1080p'))
            self.assertEqual(invalid.exception.code,400)
            invalid.exception.close()
            self.assertEqual(self.call(root)['video_model'],grok)
            self.assertTrue(self.call(root+'/model-settings',change)['ok'])
            after=self.call(root)
            submit.assert_not_called()
        for key,value in change.items():self.assertEqual(after[key],value)
        for key in ('script_id','scripts','shots','reviews','jobs','assets','paused','state'):
            self.assertEqual(after[key],before[key],key)
        self.assertEqual(after['jobs'][0]['remote_id'],'original-grok-id')
        self.assertNotIn('cost',after['jobs'][0])

    def test_generic_job_endpoint_cannot_claim_manual_video_retry(self):
        p=self.store.create('重做入口保护',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        payload={'kind':'video_retake','segment_id':seg,'shot_id':shot,'request_key':'spoof',
                 'issue_key':'test','model':'grok-imagine-video-1.5-lite','resolution':'480p',
                 'duration':5,'image_count':1,'automatic':False}
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call('/api/projects/'+pid+'/jobs',payload)
        self.assertEqual(error.exception.code,409)
        self.assertFalse(any(j['kind']=='video_retake' for j in self.store.get(pid)['jobs']))
    def test_duplicate_manual_retry_api_returns_same_task_without_second_submit(self):
        import os
        from unittest.mock import patch
        p=self.store.create('重试接口幂等',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        old=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
        self.store.update_job(pid,old,'failed')
        with self.store.connect(self.store.path_for(pid),True) as db:
            db.execute("UPDATE jobs SET acceptance='not_accepted' WHERE id=?",(old,))
        spec=dict(model=p['video_model'],resolution=p['video_resolution'],duration=5,image_count=1)
        plan={'kind':'video','segment_id':seg,'shot_id':shot,'automatic':False,'previous_job':old,
              'script_id':script,'segment_version':1,'plan_id':'a'*64,'spec':spec,**spec}
        calls=[]
        def fake_submit(store,project,job):
            calls.append(job);store.update_job(project,job,'completed')
        path='/api/projects/'+pid+'/jobs/'+old+'/retry'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.retry_plan',return_value=plan) as planner, \
             patch('video_flow.executor.submit',side_effect=fake_submit):
            from video_flow.video_dispatch import claim,_run
            first=self.call(path,{'request_key':'same','plan_id':plan['plan_id']})['id'];_run(self.store,pid,claim(self.store,pid))
            second=self.call(path,{'request_key':'same'})['id']
            self.assertEqual(first,second);self.assertEqual(calls,[first]);self.assertEqual(planner.call_count,1)

    def test_manual_retry_requires_current_plan_and_cli_deduplicates(self):
        import contextlib,io,sys
        from unittest.mock import patch
        from video_flow import cli
        from video_flow.executor import retry
        from video_flow.store import Conflict
        p=self.store.create('确认手动重试',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        old=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
        self.store.update_job(pid,old,'failed')
        spec=dict(model=p['video_model'],resolution=p['video_resolution'],duration=5,image_count=1)
        plan={'kind':'video_retake','segment_id':seg,'shot_id':shot,'automatic':False,'issue_key':'manual-issue','previous_job':old,
              'script_id':script,'segment_version':1,'plan_id':'a'*64,'spec':spec,**spec}
        with patch('video_flow.executor.retry_plan',return_value=plan):
            for stale in (None,'b'*64):
                with self.assertRaises(Conflict):
                    retry(self.store,pid,old,'same-request',expected_plan=stale)
            self.assertIsNone(self.store.find_retry(pid,old,'same-request'))
            first=retry(self.store,pid,old,'same-request',expected_plan=plan['plan_id'])
            self.assertEqual(retry(self.store,pid,old,'same-request'),first)
            self.assertEqual(next(j for j in self.store.get(pid)['jobs'] if j['id']==first)['state'],'queued')
        argv=['cli','--port','8765','retry',pid,old,'--request-key','same-request','--plan-id',plan['plan_id']]
        with patch.object(sys,'argv',argv),patch('video_flow.cli.call',return_value={'id':first}) as call, \
             contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        call.assert_called_once_with('/projects/'+pid+'/jobs/'+old+'/retry',{'request_key':'same-request','plan_id':plan['plan_id']},8765)

    def test_duplicate_retry_does_not_revive_failed_dispatch(self):
        import os
        from unittest.mock import patch
        from video_flow.video_dispatch import claim,_run
        p=self.store.create('重试不复活',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        old=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
        self.store.update_job(pid,old,'failed')
        with self.store.connect(self.store.path_for(pid),True) as db:
            db.execute("UPDATE jobs SET acceptance='not_accepted' WHERE id=?",(old,))
        spec=dict(model=p['video_model'],resolution=p['video_resolution'],duration=5,image_count=1)
        plan={'kind':'video','segment_id':seg,'shot_id':shot,'automatic':False,'previous_job':old,
              'script_id':script,'segment_version':1,'plan_id':'a'*64,'spec':spec,**spec}
        path='/api/projects/'+pid+'/jobs/'+old+'/retry'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.retry_plan',return_value=plan), \
             patch('video_flow.executor.submit',side_effect=ValueError('未启动')) as submit:
            job=self.call(path,{'request_key':'same','plan_id':plan['plan_id']})['id'];_run(self.store,pid,claim(self.store,pid))
            self.assertEqual(self.store.event_by_id(pid,'video-dispatch-'+job)['state'],'failed')
            self.assertEqual(self.call(path,{'request_key':'same'})['id'],job)
            self.assertEqual(self.store.event_by_id(pid,'video-dispatch-'+job)['state'],'failed')
            self.assertEqual(submit.call_count,1)
    def test_submit_api_reports_unknown_instead_of_claiming_success(self):
        import os
        from unittest.mock import patch
        from test_store import to_video
        p=self.store.create('提交回执',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(self.store,pid,seg)
        job=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'unknown'})
        def uncertain(store,project_id,job_id):
            store.begin_video_submission(project_id,job_id,require_storyboard=False);store.mark_submitting_unknown(project_id,job_id)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'},clear=False), \
             patch('video_flow.executor.submit',side_effect=uncertain):
            from video_flow.video_dispatch import claim,_run
            queued=self.call('/api/projects/'+pid+'/jobs/'+job+'/submit',{})
            self.assertEqual(queued['state'],'queued')
            _run(self.store,pid,claim(self.store,pid))
            response=self.call('/api/projects/'+pid+'/jobs/'+job+'/submit',{})
        self.assertFalse(response['ok']);self.assertEqual(response['state'],'unknown')
        self.assertIn('待核实',response['detail'])

    def test_stale_pending_dispatch_cannot_hide_unknown_job(self):
        import os
        from unittest.mock import patch
        p=self.store.create('未知状态',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        job=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
        path='/api/projects/'+pid+'/jobs/'+job+'/submit'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            self.assertTrue(self.call(path,{})['ok'])
            with self.store.connect(self.store.path_for(pid),True) as db:
                db.execute("UPDATE jobs SET state='unknown',detail='提交状态待核实' WHERE id=?",(job,))
            response=self.call(path,{})
            self.assertFalse(response['ok']);self.assertEqual(response['state'],'unknown')
            self.assertIn('待核实',response['detail'])

    def test_unknown_launcher_is_not_reported_as_queued_job(self):
        import os
        from unittest.mock import patch
        from video_flow.video_dispatch import claim,_launch_unknown
        p=self.store.create('启动未知',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        job=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
        path='/api/projects/'+pid+'/jobs/'+job+'/submit'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            self.call(path,{})
            work=claim(self.store,pid);_launch_unknown(self.store,pid,work['event_id'])
            response=self.call(path,{})
            self.assertFalse(response['ok']);self.assertEqual(response['state'],'unknown')
            self.assertIn('待核实',response['detail'])

    def test_corrupt_dispatch_is_not_requeued_by_submit(self):
        import os
        from unittest.mock import patch
        from video_flow.video_dispatch import claim
        p=self.store.create('损坏队列',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        job=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
        path='/api/projects/'+pid+'/jobs/'+job+'/submit'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            self.call(path,{})
            with self.store.connect(self.store.path_for(pid),True) as db:
                db.execute('UPDATE events SET payload=? WHERE id=?',('{invalid','video-dispatch-'+job))
            response=self.call(path,{})
            self.assertFalse(response['ok']);self.assertEqual(response['state'],'unknown')
            self.assertEqual(self.store.event_by_id(pid,'video-dispatch-'+job)['state'],'conflict')
            self.assertIsNone(claim(self.store,pid))

    def test_queued_submit_returns_while_background_provider_is_still_busy(self):
        import os
        from unittest.mock import patch
        from video_flow.video_dispatch import monitor
        p=self.store.create('异步提交',5,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'剧本');self.store.confirm_script(pid,script,'confirm')
        seg=self.store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(pid,seg,{'position':1,'title':'镜'})
        job=self.store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
        started=threading.Event();release=threading.Event();finished=threading.Event();stop=threading.Event()
        def slow_submit(store,project_id,job_id):
            started.set();release.wait(3);store.update_job(project_id,job_id,'completed');finished.set()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.submit',side_effect=slow_submit):
            thread=threading.Thread(target=monitor,args=(self.store,stop,.02));thread.start()
            try:
                result=self.call('/api/projects/'+pid+'/jobs/'+job+'/submit',{})
                self.assertEqual(result['state'],'queued');self.assertTrue(result['ok'])
                self.assertTrue(started.wait(2));self.assertFalse(finished.is_set())
                release.set();self.assertTrue(finished.wait(2))
                import time
                deadline=time.monotonic()+2
                while time.monotonic()<deadline and self.store.event_by_id(pid,'video-dispatch-'+job)['state']!='completed':time.sleep(.02)
                self.assertEqual(self.store.event_by_id(pid,'video-dispatch-'+job)['state'],'completed')
            finally:stop.set();release.set();thread.join(3)
    def test_rejected_handoff_can_only_be_requeued_once(self):
        p=self.store.create('交接重试',10,'9:16');pid=p['id']
        script=self.store.save_draft(pid,'测试');confirm_legacy(self.store,pid,script,'event')
        self.store.handoff_state(pid,'event','sending');self.store.handoff_state(pid,'event','delivery_rejected','Webhook 拒绝（HTTP 401）')
        path='/api/projects/'+pid+'/events/event/retry-delivery'
        self.assertTrue(self.call(path,{})['ok'])
        with self.assertRaises(urllib.error.HTTPError) as error:self.call(path,{})
        self.assertEqual(error.exception.code,409)

if __name__=='__main__':unittest.main()

class FakeCodexWorkflowTests(HttpFlowTests):
    def test_completed_codex_is_restarted_locally_without_bot(self):
        import os,time
        from unittest.mock import patch
        from video_flow.worker import monitor_rollbacks
        project=self.call('/api/projects',{'name':'本机续跑演练','duration':4,'aspect':'9:16'})
        pid=project['id'];root='/api/projects/'+pid
        script=self.call(root+'/drafts',{'content':'模拟剧本'})['id']
        self.call(root+'/confirm',{'script_id':script,'request_key':'local-event'})
        as_legacy_handoff(self.store,pid,'local-event')
        marker=Path(self.tmp.name)/'runs';release=Path(self.tmp.name)/'release';fake=Path(self.tmp.name)/'fake-codex'
        from fake_codex_fixture import install_fake
        install_fake(fake,f'''
            # Both sessions create a distinct, registered file in their own staging directory.
            data={{'kind':'reference','path':reference(),'script_id':script_id}}
            request=urllib.request.Request({(self.base+root+'/assets')!r},data=json.dumps(data).encode(),
                                           headers={{'Content-Type':'application/json'}})
            with urllib.request.urlopen(request,timeout=5) as response:
                asset=json.load(response)['id']
            counter=Path({str(marker)!r})
            n=int(counter.read_text())+1 if counter.exists() else 1
            tmp=counter.with_suffix('.tmp')
            tmp.write_text(str(n));tmp.replace(counter)
            print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"模拟续跑"}}}}),flush=True)
            if n>1:
                deadline=time.monotonic()+8
                while not Path({str(release)!r}).exists() and time.monotonic()<deadline:time.sleep(.05)
            done(asset,'美术','本轮已登记独立参考图')
        ''')
        class FastStop:
            def __init__(self):self.event=threading.Event()
            def wait(self,_):return self.event.wait(.05)
        stop=FastStop();monitor=None
        try:
            with patch.dict(os.environ,{'VIDEO_FLOW_CODEX':str(fake),'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}):
                monitor=threading.Thread(target=monitor_rollbacks,args=(self.store,stop),daemon=True);monitor.start()
                self.call(root+'/events/local-event/claim',{})
                for _ in range(200):
                    if marker.exists() and int(marker.read_text())>=2:break
                    time.sleep(.05)
                self.assertTrue(marker.exists() and int(marker.read_text())==2)
                p=self.call(root);jobs=[j for j in p['jobs'] if j['kind']=='codex']
                self.assertEqual(len(jobs),2)
                self.assertEqual(sorted(j['state'] for j in jobs),['completed','running'])
                # Stop new scheduling, not the second running child. Wait for its own receipt.
                stop.event.set();monitor.join(2);self.assertFalse(monitor.is_alive())
                release.touch()
                for _ in range(120):
                    p=self.call(root);jobs=[j for j in p['jobs'] if j['kind']=='codex']
                    if all(j['state']=='completed' for j in jobs):break
                    time.sleep(.05)
                self.assertEqual([j['state'] for j in jobs],['completed','completed'])
                self.assertEqual(int(marker.read_text()),2)
                self.assertEqual(len(p['assets']),2)
                for j in jobs:
                    relative='drafts/work-'+j['id']+'/reference.png'
                    asset=next(a for a in p['assets'] if a['path']==relative)
                    self.assertEqual(asset['script_id'],script)
                    receipt=json.loads((Path(project['path'])/'drafts'/('codex-'+j['id']+'.result.json')).read_text())
                    self.assertEqual((receipt['started'],receipt['exit_code']),(True,0))
                    self.assertEqual(receipt['result']['evidence_ids'],[asset['id']])
                self.assertFalse(any(j['kind'] in ('video','video_retake') for j in p['jobs']))
                self.assertFalse(any(e['kind']=='codex_finished' for e in p['events']))
                self.assertFalse(any(e['kind']=='coordination_required' for e in p['events']))
        finally:
            stop.event.set();release.touch()
            if monitor:monitor.join(2)

    def test_confirm_claim_fake_codex_segment_and_real_local_preview(self):
        import os,time
        from unittest.mock import patch
        project=self.call('/api/projects',{'name':'端到端模拟','duration':2,'aspect':'9:16'});pid=project['id'];root='/api/projects/'+pid
        script=self.call(root+'/drafts',{'content':'这是测试用剧本'})['id']
        self.call(root+'/confirm',{'script_id':script,'request_key':'fake-event'})
        as_legacy_handoff(self.store,pid,'fake-event')
        fake=Path(self.tmp.name)/'fake-codex'
        from fake_codex_fixture import install_fake
        from video_flow.engine import prepare
        engine=prepare(self.store.get(pid))
        shots={"shots":[{"id":"S001","seconds":2,"dialogue":[],"edit":{"in":0,"out":2}}]}
        (engine/'shots.json').write_text(json.dumps(shots))
        code=f'''
print(json.dumps({{"type":"thread.started","thread_id":"fake-thread"}}),flush=True)
base="{self.base}/api/projects/{pid}"
def call(path,data):
 r=urllib.request.Request(base+path,data=json.dumps(data).encode(),headers={{"Content-Type":"application/json"}})
 with urllib.request.urlopen(r,timeout=5) as f:return json.load(f)
def get():
 with urllib.request.urlopen(base,timeout=5) as f:return json.load(f)
seg=call('/segments',{{"position":1,"title":"模拟段","start":0,"end":2,"script_id":"{script}"}})['id']
call('/segments/'+seg+'/shots',{{"position":1,"title":"镜头","engine_id":"S001","version":1,"script_id":"{script}"}})
job=call('/jobs',{{"kind":"edit","request_key":"fake-preview"}})['id']
call('/jobs/'+job+'/render',{{}})
for _ in range(200):
 state=next(j['state'] for j in get()['jobs'] if j['id']==job)
 if state in ('completed','failed'):break
 time.sleep(.05)
if state!='completed':raise RuntimeError('preview failed')
preview=next(a for a in get()['assets'] if a['kind']=='preview' and a['script_id']==script_id)
done(preview['id'],'剪辑','已生成含占位的本地预览，尚未审看')
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"模拟预览已生成"}}}}),flush=True)
'''
        install_fake(fake,code)
        with patch.dict(os.environ,{'VIDEO_FLOW_CODEX':str(fake),'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_PORT':str(self.server.server_port)}):
            claim=self.call(root+'/events/fake-event/claim',{})
            for _ in range(250):
                p=self.call(root);job=next((j for j in p['jobs'] if j['id']==claim['job_id']),None)
                if job and job['state'] in ('completed','failed'):break
                time.sleep(.05)
            self.assertEqual(job['state'],'completed',job['detail'])
            self.assertEqual(p['state'],'预览完成')
            preview=next(a for a in p['assets'] if a['kind']=='preview')
            self.assertGreater((Path(project['path'])/preview['path']).stat().st_size,0)
            receipt=json.loads((Path(project['path'])/'drafts'/('codex-'+job['id']+'.result.json')).read_text())
            self.assertEqual((receipt['started'],receipt['exit_code']),(True,0))
            self.assertEqual(receipt['result']['evidence_ids'],[preview['id']])
            self.assertEqual(len(p['segments']),1)
            self.assertTrue(any(a['kind']=='preview' and a['review']=='uninspected' and '素材缺失' in a['issues'] for a in p['assets']))
            self.assertTrue(any(e['kind']=='preview_ready' for e in p['events']))
            with self.assertRaises(urllib.error.HTTPError):self.call(root+'/events/fake-event/claim',{})
