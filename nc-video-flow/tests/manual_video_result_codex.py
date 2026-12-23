"""Real Codex receives a synthetic video result; no provider or Bot calls."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from test_store import to_video
from video_flow.store import Store

ROOT=Path(__file__).resolve().parent.parent
CODEX='/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'


def main():
    revised=os.environ.get('VIDEO_RESULT_UNAFFECTED')=='1'
    captured=os.environ.get('VIDEO_RESULT_CAPTURED_ROOT')
    if captured:
        return captured_main(Path(captured))
    root=Path(tempfile.mkdtemp(prefix='flow-video-result-codex-',dir='/private/tmp'))
    store=Store(root);p=store.create('视频结果接续演练',3,'9:16',1);pid=p['id']
    version=store.save_draft(pid,'站台上，艾米等待公交车。');store.confirm_script(pid,version,'confirm')
    handoff=store.claim_event(pid,'confirm')['job_id'];store.update_job(pid,handoff,'cancelled')
    segment=store.add_segment(pid,{'position':1,'title':'站台','start':0,'end':3})
    shot=store.add_shot(pid,segment,{'position':1,'title':'等待','engine_id':'S001'})
    segment_version=to_video(store,pid,segment)
    job=store.start_job(pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'synthetic'})
    store.update_job(pid,job,'submitted',detail='隔离模拟提交，无供应商调用')
    file=Path(p['path'])/'assets'/'synthetic.mp4'
    ffmpeg=str(Path.home() / 'Downloads/github/AutoDrama-Lite/.venv/bin/ffmpeg')
    subprocess.run([ffmpeg,'-v','error','-f','lavfi','-i','color=blue:s=96x160:r=12:d=1',
                    '-c:v','libx264','-pix_fmt','yuv420p','-y',str(file)],check=True,capture_output=True)
    asset=store.add_asset(pid,{'kind':'video','path':'assets/synthetic.mp4','segment_id':segment,
                                'shot_id':shot,'segment_version':segment_version,'script_id':version})
    current_script=version
    if revised:
        current_script=store.save_draft(pid,'站台上，艾米等待公交车。\n额外补充：次日远处公园下雨。')
        store.confirm_script(pid,current_script,'revision')
        store.apply_script_impact(pid,current_script,[],'站台段和其接切未改变')
        from video_flow.synchronize import sync_scripts
        sync_scripts(store,pid)
        if store.events(pid,'script_sync_pending','pending'):raise RuntimeError('剧本同步未完成')
    store.update_job(pid,job,'completed',detail='隔离合成视频已登记，动态和声音未检查')
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    for name in list(os.environ):
        if any(x in name.upper() for x in ('API_KEY','SECRET','TOKEN','WEBHOOK')):os.environ.pop(name,None)
    os.environ.update(VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='1',VIDEO_FLOW_SIMULATION_ONE_SHOT='1',
                      VIDEO_FLOW_PORT=str(port),VIDEO_FLOW_CODEX=CODEX,PYTHONDONTWRITEBYTECODE='1',PYTHONPATH=str(ROOT))
    if revised:os.environ['VIDEO_FLOW_SIMULATION_UNAFFECTED']='1'
    server=subprocess.Popen([sys.executable,'-B','-m','video_flow.server','--root',str(root),'--port',str(port)],
                            cwd=ROOT,env=os.environ.copy(),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,start_new_session=True)
    keep=False
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=1) as response:
                    if json.load(response).get('project_root')==str(root):break
            except OSError:pass
            time.sleep(.1)
        else:raise RuntimeError('隔离服务未启动')
        claim=store.claim_rollback(pid)
        if not claim:raise RuntimeError('未领取到视频结果')
        from video_flow.worker import start
        keep=True;start(store,pid,claim['job_id']);deadline=time.monotonic()+240
        while time.monotonic()<deadline:
            state=store.get(pid);codex=next(j for j in state['jobs'] if j['id']==claim['job_id'])
            if codex['state'] in ('completed','failed','cancelled'):break
            time.sleep(.5)
        else:
            print('观察超时，保留隔离服务及原任务供核实：',claim['job_id'],'PID',server.pid,file=sys.stderr);return 1
        keep=False
        log=Path(p['path'])/'drafts'/('codex-'+codex['id']+'.jsonl');messages=[]
        for line in log.read_text().splitlines():
            try:item=json.loads(line).get('item',{})
            except ValueError:continue
            if item.get('type')=='agent_message':messages.append(str(item.get('text','')))
        text='\n'.join(messages);store.set_paused(pid,True);state=store.get(pid)
        video=next(j for j in state['jobs'] if j['id']==job);media=next(a for a in state['assets'] if a['id']==asset)
        result={'codex_state':codex['state'],'video_id_reported':job in text,'shot_id_reported':shot in text,
                'reported_uninspected':any(x in text for x in ('未检查','待检查','uninspected')),
                'video_state':video['state'],'asset_review':media['review'],
                'video_jobs':sum(j['kind'] in ('video','video_retake') for j in state['jobs']),
                'project_dir':p['path'],'paused_after_test':bool(state['paused']),
                'project_script_reported':current_script in text,'segment_script_reported':version in text,
                'unaffected_revision':revised,'segment_script_retained':next(s for s in state['segments'] if s['id']==segment)['script_id']==version}
        print(json.dumps(result,ensure_ascii=False))
        if not (codex['state']=='completed' and result['video_id_reported'] and result['shot_id_reported'] and
                result['reported_uninspected'] and media['review']=='uninspected' and result['video_jobs']==1 and
                (not revised or (result['project_script_reported'] and result['segment_script_reported'] and result['segment_script_retained']))):return 1
        out=ROOT/('work/verification/real-unaffected-video-result-2026-11-04.json' if revised else 'work/verification/real-video-result-codex-2026-11-04.json');out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps({'mode':'真实 Codex、本地合成视频、隔离服务；无真实供应商或 Bot',**result},ensure_ascii=False,indent=2)+'\n')
        return 0
    finally:
        if not keep:
            server.terminate()
            try:server.wait(timeout=5)
            except subprocess.TimeoutExpired:server.kill();server.wait()


def captured_main(root):
    """Continue the local-provider test's actual downloaded result with Codex."""
    root=root.resolve()
    if not root.is_relative_to(Path('/private/tmp')):
        raise ValueError('隔离项目必须在 /private/tmp 下')
    store=Store(root);projects=store.list()
    if len(projects)!=1:raise RuntimeError('隔离目录应只有一个项目')
    project=projects[0];pid=project['id'];before=store.get(pid)
    jobs=[j for j in before['jobs'] if j['kind']=='video' and j['state']=='completed']
    if len(jobs)!=1:raise RuntimeError('缺少唯一的已下载模拟视频')
    job=jobs[0];segment=job['segment_id'];shot=job['shot_id']
    assets=[a for a in before['assets'] if a['kind']=='video' and a['shot_id']==shot]
    if len(assets)!=1 or not (Path(project['path'])/assets[0]['path']).is_file():
        raise RuntimeError('未找到已下载的合成视频')
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    env={k:v for k,v in os.environ.items() if not any(x in k.upper() for x in ('API_KEY','SECRET','TOKEN','WEBHOOK'))}
    env.update(VIDEO_FLOW_ENABLE_AUTOMATION='0',VIDEO_FLOW_SIMULATION='1',VIDEO_FLOW_SIMULATION_ONE_SHOT='1',
               VIDEO_FLOW_PORT=str(port),VIDEO_FLOW_CODEX=CODEX,PYTHONDONTWRITEBYTECODE='1',PYTHONPATH=str(ROOT))
    server=subprocess.Popen([sys.executable,'-B','-m','video_flow.server','--root',str(root),'--port',str(port)],
                            cwd=ROOT,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,start_new_session=True)
    keep=False
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=1) as response:
                    if json.load(response).get('project_root')==str(root):break
            except OSError:pass
            time.sleep(.1)
        else:raise RuntimeError('隔离服务未启动')
        for name in list(os.environ):
            if any(x in name.upper() for x in ('API_KEY','SECRET','TOKEN','WEBHOOK')):os.environ.pop(name,None)
        os.environ.update(env);os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1'
        automatic=os.environ.get('VIDEO_FLOW_INLINE_MONITOR')=='1'
        if automatic:
            import threading
            from video_flow.worker import monitor_rollbacks
            event=next(e for e in store.events(pid,'video_result','pending') if json.loads(e['payload']).get('job_id')==job['id'])
            os.environ.pop('VIDEO_FLOW_SIMULATION_ONE_SHOT',None)
            stopped=threading.Event();monitor=threading.Thread(target=monitor_rollbacks,args=(store,stopped),daemon=True);monitor.start()
            deadline=time.monotonic()+90;claim=None
            while time.monotonic()<deadline:
                jobs=[j for j in store.get(pid)['jobs'] if j['kind']=='codex' and (j['request_key'] or '').startswith('local:'+event['id'])]
                if jobs:claim={'job_id':jobs[0]['id'],'event_id':event['id']};break
                time.sleep(.2)
            stopped.set();monitor.join(timeout=10)
            if not claim:raise RuntimeError('本地监视器没有领取视频结果')
        else:
            claim=store.claim_rollback(pid)
            if not claim:raise RuntimeError('视频结果没有可领取的接续')
            event=store.event_by_id(pid,claim['event_id'])
            if event['kind']!='video_result' or json.loads(event['payload']).get('job_id')!=job['id']:
                raise RuntimeError('领取的不是下载成功的视频结果')
            from video_flow.worker import start
            start(store,pid,claim['job_id'])
        keep=True;deadline=time.monotonic()+240
        while time.monotonic()<deadline:
            state=store.get(pid);codex=next(j for j in state['jobs'] if j['id']==claim['job_id'])
            if codex['state'] in ('completed','failed','cancelled'):break
            time.sleep(.5)
        else:
            print('观察超时，保留原任务及服务：',claim['job_id'],server.pid,file=sys.stderr);return 1
        keep=False;store.set_paused(pid,True);state=store.get(pid)
        log=Path(project['path'])/'drafts'/('codex-'+codex['id']+'.jsonl');messages=[]
        if not log.is_file():
            print('Codex 未产生日志；任务状态：'+codex['state']+'；原因：'+str(codex.get('detail','')),file=sys.stderr)
            return 1
        for line in log.read_text().splitlines():
            try:item=json.loads(line).get('item',{})
            except ValueError:continue
            if item.get('type')=='agent_message':messages.append(str(item.get('text','')))
        text='\n'.join(messages);media=next(a for a in state['assets'] if a['id']==assets[0]['id'])
        preview_mode=os.environ.get('VIDEO_FLOW_SIMULATION_RESULT_PREVIEW')=='1'
        previews=[a for a in state['assets'] if a['kind']=='preview' and a['state']!='historical']
        preview=previews[-1] if previews else None
        manifest={}
        if preview:
            manifest_path=(Path(project['path'])/preview['path']).with_suffix('.json')
            if manifest_path.is_file():manifest=json.loads(manifest_path.read_text())
        result={'automatic_monitor':automatic,'automatic_video_poll':automatic and os.environ.get('VIDEO_FLOW_INLINE_CODEX_E2E')=='1',
                'codex_submitted_to_fake_provider':os.environ.get('VIDEO_FLOW_CODEX_SUBMIT_FIXTURE')=='1',
                'event_claimed':store.event_by_id(pid,event['id'])['state']=='claimed',
                'codex_state':codex['state'],'video_id_reported':job['id'] in text,'shot_id_reported':shot in text,
                'video_id_in_review_evidence':any(job['id'] in str(r.get('evidence','')) for r in state['reviews']),
                'video_id_in_shot_review':any(r.get('shot_id')==shot and job['id'] in str(r.get('evidence','')) for r in state['reviews']),
                'reported_uninspected':any(x in text for x in ('未检查','待检查','uninspected')),
                'asset_review':media['review'],'video_jobs_before':sum(j['kind'] in ('video','video_retake') for j in before['jobs']),
                'video_jobs_after':sum(j['kind'] in ('video','video_retake') for j in state['jobs']),
                'preview_requested':preview_mode,'preview_created':bool(preview),
                'preview_review':preview['review'] if preview else None,
                'preview_uses_downloaded_take':any(c.get('take')==job.get('engine_take') for c in manifest.get('clips',[])),
                'project_dir':project['path'],'mode':'真实引擎、本机模拟供应商下载的合成视频；真实 Codex 结果接续；无真实 Bot 或视频供应商'}
        print(json.dumps(result,ensure_ascii=False),flush=True)
        filename=('work/verification/real-codex-submit-offline-chain-2026-11-04.json' if os.environ.get('VIDEO_FLOW_CODEX_SUBMIT_FIXTURE')=='1'
                  else 'work/verification/real-inline-provider-monitor-preview-2026-11-04.json' if automatic
                  else 'work/verification/real-inline-provider-codex-preview-2026-11-04.json' if os.environ.get('VIDEO_FLOW_INLINE_CODEX_RESULT')=='1'
                  else 'work/verification/real-provider-simulation-codex-preview-2026-11-04.json' if preview_mode
                  else 'work/verification/real-provider-simulation-codex-result-2026-11-04.json')
        out=ROOT/filename;out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
        return 0 if (result['event_claimed'] and codex['state']=='completed' and (result['video_id_reported'] or (preview_mode and result['video_id_in_review_evidence'])) and (result['shot_id_reported'] or result['video_id_in_shot_review']) and
                     result['reported_uninspected'] and media['review']=='uninspected' and
                     result['video_jobs_before']==result['video_jobs_after'] and
                     (not preview_mode or (preview and preview['review']=='uninspected' and result['preview_uses_downloaded_take']))) else 1
    finally:
        if not keep:
            server.terminate()
            try:server.wait(timeout=5)
            except subprocess.TimeoutExpired:server.kill();server.wait()


if __name__=='__main__':raise SystemExit(main())
