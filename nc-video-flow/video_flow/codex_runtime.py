"""Build a bounded noninteractive job. The model never grants itself a transition."""
import json
import os
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
SCHEMA = BASE / 'stage_result.schema.json'
OUTCOMES = ('done','waiting_visual_review','waiting_provider','blocked','failed','unknown')
MODEL = 'gpt-6.3-astra'


def valid_result(data):
    if not isinstance(data,dict) or set(data)!=set(json.loads(SCHEMA.read_text())['required']):
        return False
    def ident(x):
        return isinstance(x,str) and bool(re.fullmatch(r'[a-zA-Z0-9_.:-]{1,200}',x))
    seg=data['segment_id'];version=data['segment_version'];ids=data['evidence_ids']
    return (all(ident(data[k]) for k in ('job_id','script_id','run_id'))
            and ((seg is None and version is None) or (ident(seg) and type(version) is int and version>0))
            and data['outcome'] in OUTCOMES and isinstance(data['stage'],str) and 0<len(data['stage'].strip())<=50
            and isinstance(ids,list) and len(ids)<=64 and all(ident(e) for e in ids)
            and isinstance(data['reason'],str) and 0<len(data['reason'].strip())<=1000)


def settings(observer=False):
    """Request a known CLI model explicitly. These values are intent, not provider attestation."""
    from .settings import public_values
    key='VIDEO_FLOW_CODEX_VISION_EFFORT' if observer else 'VIDEO_FLOW_CODEX_EFFORT'
    config=public_values(('VIDEO_FLOW_CODEX_MODEL',key))
    effort=config.get(key,'high' if observer else 'ultra')
    model=config.get('VIDEO_FLOW_CODEX_MODEL',MODEL)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}',model) or effort not in ('low','medium','high','xhigh','max','ultra'):
        raise ValueError('后台模型或推理档位配置不正确')
    return {'requested_model':model,'requested_effort':effort}


def flags(settings, paths):
    # Codex permission profiles and --sandbox are mutually exclusive. Do not set
    # --approve-for-me, which would switch back to the old workspace-write policy.
    table={':minimal':'read', **{str(k):v for k,v in paths.items()}}
    toml='{'+','.join(json.dumps(k,ensure_ascii=False)+'='+json.dumps(v) for k,v in table.items())+'}'
    return ['--ignore-user-config','--model',settings['requested_model'],
            '-c','model_reasoning_effort='+json.dumps(settings['requested_effort']),
            '-c','approval_policy="never"','-c','default_permissions="video-flow"',
            '-c','shell_environment_policy.inherit="all"',
            '-c','permissions.video-flow.filesystem='+toml,
            '-c','permissions.video-flow.network.enabled=false']


def launch_paths(project_path, engine, job_id, snapshots):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}',job_id):
        raise ValueError('无效的任务目录')
    root=Path(project_path).resolve()
    staging=root/'drafts'/('work-'+job_id)
    ipc=root/'.video-flow-ipc'
    for folder in (root/'drafts',ipc,staging):
        if folder.is_symlink() or folder.resolve()!=folder:
            raise ValueError('任务目录必须位于项目内且不能是软链接')
        folder.mkdir(mode=0o700,exist_ok=True)
    app=BASE.parent
    home=Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex').resolve()
    paths={app:'read',app/'work':'deny',app/'projects':'deny',root:'read',
           root.parent/'.video-flow-service.lock':'read',
           Path(engine).resolve()/'skills':'read',Path(engine).resolve()/'.venv':'read',
           home/'generated_images':'read',home/'skills'/'.system'/'imagegen':'read',
           staging:'write',ipc:'write'}
    paths[root/'.video-flow-user-ipc']='deny'
    paths[root.parent/'.video-flow-registry']='deny'
    for runtime in (Path('/Library/Developer/CommandLineTools'),
                    Path.home()/'.cache'/'codex-runtimes'/'codex-primary-runtime'/'dependencies'/'python'):
        if runtime.is_dir():paths[runtime.resolve()]='read'
    for folder in (root,root/'production',app,Path(engine).resolve()):
        for name in ('.env','.env.local','.env.production','.video-flow-submit-permit','.video-flow-permits'):
            paths[folder/name]='deny'
    for name in ('.video-flow.sqlite3','.video-flow.sqlite3-wal','.video-flow.sqlite3-shm'):
        paths[root/name]='deny'
    for photo in snapshots:paths[Path(photo).resolve()]='read'
    return staging,paths


def result_prompt(contract, staging, policy, project):
    prefix='本次只在指定项目制作。'
    if policy:
        prefix=(f"本次为单次执行。授权范围为 {policy.get('duration',project['duration'])} 秒、{project['aspect']}、"
                f"{project['video_model']}、{project['video_resolution']}。总视频费用至多 {policy['limit']} 美元，"
                "仅一段一镜，最多提交一次。失败、明确阻断或结果不明立即记录并停止。禁止重拍、重发或反复测试。"
                "使用已确认剧本、角色现场对白、内置 GPT Image 首帧，完成后本地导出预览。")
    return f"""
{prefix}
所有工作文件、待导入图片及 JSON 仅写入 {staging}。服务代码、引擎和其他项目文件只读。
所有变更通过工作台 CLI，统一使用 cd {json.dumps(str(BASE.parent),ensure_ascii=False)} && python3 -m video_flow.cli --port {os.environ.get('VIDEO_FLOW_PORT','8765')} --project-dir {json.dumps(project['path'],ensure_ascii=False)} 后接子命令，涉及工作文件时使用绝对路径。
禁止读取密钥、直接调用供应商、修改预算或执行策略。禁止把待检查预览写成成片验收通过。
最终按指定 JSON Schema 返回结果，run_id={contract['run_id']}，job_id={contract['job_id']}，script_id={contract['script_id']}。
stage 写实际阶段（剧本、分镜、首帧、视频、剪辑）。单段工作填写本次结束时的 segment_id 和 segment_version。预览和全片任务两者填 null，即使整片只有一段。
仅等待附图时用 waiting_visual_review，evidence_ids 填已登记的观察请求或观察记录 ID。
仅等待已请求提交的视频时用 waiting_provider，填视频任务 ID。已领取结果的已完成视频不能再等。不要为等待而持续查询。
跨阶段时 review 和 advance 都加 --job-id {contract['job_id']}，优先引用 advance 返回的 id，stage 写原阶段，segment_version 写推进后的版本。
done 仅表示本轮有可核验的新产物，填本轮在该阶段和版本新增的素材、审查或已完成写入事件 ID。复用填本轮绑定记录，不能填旧素材。预览已出请填预览素材 ID。
预览回执示例（替换为实际素材编号和结果） {json.dumps(dict(run_id=contract['run_id'],job_id=contract['job_id'],script_id=contract['script_id'],segment_id=None,segment_version=None,stage='剪辑',outcome='done',evidence_ids=['a0123456789abcdef0123456789abcdef'],reason='已导出预览，视听待核'),ensure_ascii=False)}
未解决阻断用 blocked，失败用 failed，不明用 unknown，以上三项可填空证据列表。reason 简明记录具体原因，不能包含密钥。
"""
