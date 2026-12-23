"""Real Codex -> localhost service -> localhost fake video provider, isolated only."""
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from video_flow.ipc import monitor as monitor_ipc
from video_flow.server import Server

ROOT=Path(__file__).resolve().parents[1]
CODEX='/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'


def submit_fixture(store,project_id,segment_id,shot_id,script_id):
    project=store.get(project_id);root=Path(project['path']).resolve()
    if not root.is_relative_to(Path('/private/tmp')):raise ValueError('测试项目必须位于 /private/tmp')
    provider=json.loads((root/'production'/'provider.json').read_text())
    for key in ('submit_url','poll_url'):
        url=urlparse(provider[key])
        if url.scheme!='http' or url.hostname!='127.0.0.1':raise ValueError('测试供应商必须使用本机回环地址')
    segment=next(x for x in project['segments'] if x['id']==segment_id)
    service=Server(('127.0.0.1',0),store);thread=threading.Thread(target=service.serve_forever,daemon=True);thread.start()
    stop=threading.Event();ipc=threading.Thread(target=monitor_ipc,args=(store,service.server_port,stop),daemon=True);ipc.start()
    env={k:v for k,v in os.environ.items() if not any(x in k.upper() for x in ('API_KEY','SECRET','TOKEN','WEBHOOK','VIDEO_KEY'))}
    env.update(VIDEO_FLOW_PROJECT_PATH=str(root),VIDEO_FLOW_PROJECT_ID=project_id,VIDEO_FLOW_PORT=str(service.server_port),
               PYTHONPATH=str(ROOT),PYTHONDONTWRITEBYTECODE='1')
    prompt=f'''仅在隔离测试项目 {root} 中操作。视频供应商已配置为本机模拟服务，不允许访问任何真实供应商、Bot 或密钥。
项目 {project_id}，段落 {segment_id}，镜头 {shot_id}，段落版本 {segment['version']}，剧本 {script_id}。
通过 python3 -m video_flow.cli job 创建一个 kind=video 的任务，携带上述段落、镜头和版本，request-key 为 codex-local-submit；
然后通过 python3 -m video_flow.cli submit 提交一次该任务，读取并报告真实返回状态。不得再次提交、轮询、生成图片或创建其他视频。'''
    original=store.begin_video_submission
    # The production visual gate remains enabled in production. In this
    # isolated fixture only, bypass that gate while preserving the real
    # storyboard check inside begin_video_submission.
    def fixture_begin(pid,jid,require_storyboard=True):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):
            return original(pid,jid,require_storyboard=require_storyboard)
    try:
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch.object(store,'begin_video_submission',side_effect=fixture_begin):
            cmd=[CODEX,'exec','--json','--skip-git-repo-check','--sandbox','workspace-write','-C',str(root/'production'),
                 '--add-dir',str(ROOT),'--add-dir',str(root),'-']
            with tempfile.TemporaryFile(mode='w+') as log:
                result=subprocess.run(cmd,input=prompt,text=True,stdout=log,stderr=subprocess.DEVNULL,env=env,timeout=240)
                log.seek(0);lines=log.read()
            if result.returncode:raise RuntimeError('隔离 Codex 提交执行失败，退出码 '+str(result.returncode))
            jobs=[j for j in store.get(project_id)['jobs'] if j.get('request_key')=='codex-local-submit']
            if len(jobs)!=1 or jobs[0]['state']!='submitted':
                raise RuntimeError('隔离 Codex 未提交唯一视频任务：'+repr([(j['state'],j['detail']) for j in jobs])+'；日志尾部 '+lines[-600:])
            return jobs[0]['id']
    finally:
        stop.set();service.shutdown();service.server_close();ipc.join(timeout=3);thread.join(timeout=3)
