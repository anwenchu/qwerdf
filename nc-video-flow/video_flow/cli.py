"""CLI for Codex and Grok Bot to use the local project service."""
import argparse
import errno
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid


def call(path, body=None, port=8765):
    instance_id = os.environ.get('VIDEO_FLOW_INSTANCE')
    if os.environ.get('VIDEO_FLOW_JOB_ID') and not instance_id:
        raise SystemExit('段落任务缺少服务实例，未提交请求')
    root = os.environ.get('VIDEO_FLOW_PROJECT_PATH')
    match = re.match(r'^/projects/(p[0-9a-f]{32})(?:/|$)', path)
    def file_request():
        try:
            from .ipc import client
            return client(root, match.group(1), path, body, port=port, instance_id=instance_id,
                          timeout=190 if path.endswith('/av-review') else 100 if path.endswith(('/submit','/retry','/retake','/retry-plan','/retake-plan')) else 50 if path.endswith(('/engine-review','/production-plan','/art-import')) else 30)
        except (ValueError, TimeoutError, OSError) as exc:
            raise SystemExit(str(exc))
    if instance_id:
        # Production workers never send writes directly to an old HTTP service
        # that may ignore instance headers after a restart on the same port.
        if not root or not match or match.group(1) != os.environ.get('VIDEO_FLOW_PROJECT_ID'):
            raise SystemExit('生产助手仅能访问当前项目')
        return file_request()
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(f'http://127.0.0.1:{port}/api{path}', data=data, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=180 if path.endswith('/av-review') else 90 if path.endswith(('/submit','/retry','/retake','/retry-plan','/retake-plan')) else 45 if path.endswith(('/engine-review','/production-plan','/art-import')) else 20 if path.endswith('/model-availability') else 10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            message = json.load(exc).get('error', str(exc))
        except (ValueError, OSError):
            message = str(exc)
        raise SystemExit(message)
    except (urllib.error.URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        # Only these connect failures prove that no HTTP request was sent.
        # A timeout, reset, or other failure can occur after the server has
        # performed the action, so falling back would risk executing it twice.
        if not isinstance(exc, urllib.error.URLError) or not isinstance(reason, OSError) or reason.errno not in (errno.EPERM, errno.EACCES, errno.ECONNREFUSED):
            raise SystemExit('本地请求结果不明；请先核对项目状态，不要重复提交')
        if root and match:
            return file_request()
        raise SystemExit('无法连接本地项目服务；沙箱环境可使用 --project-dir 指定项目目录')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=int(os.environ.get('VIDEO_FLOW_PORT', '8765')))
    p.add_argument('--project-dir', help='沙箱无法连接本机服务时使用的项目目录')
    sub = p.add_subparsers(dest='command', required=True)
    from .production_prompt import STAGES
    guide = sub.add_parser('guide', help='离线查看某个制作阶段的操作说明')
    guide.add_argument('project')
    guide.add_argument('--stage', choices=STAGES, required=True)
    guide.add_argument('--duration-mode', choices=('dynamic', 'fixed'), default='fixed')
    guide.add_argument('--api-seconds', type=int, choices=range(1,16), help='项目单条原片秒数，仅用于离线说明')
    sub.add_parser('list')
    baseline=sub.add_parser('hold-baseline');baseline.add_argument('project')
    reconcile=sub.add_parser('hold-reconcile');reconcile.add_argument('project');reconcile.add_argument('--note',required=True)
    show = sub.add_parser('status'); show.add_argument('project')
    scope = sub.add_parser('context',help='当前段、相邻交接和所需依据。改稿待比较时返回两版正文')
    scope.add_argument('project'); scope.add_argument('segment',nargs='?')
    progress = sub.add_parser('progress', help='轻量进度，含当前任务、段落、可用素材计数和等待原因')
    progress.add_argument('project')
    revision_context=sub.add_parser('revision-context');revision_context.add_argument('project')
    models = sub.add_parser('model-availability');models.add_argument('project')
    draft = sub.add_parser('draft'); draft.add_argument('project'); draft.add_argument('file'); draft.add_argument('--note', default='')
    restore = sub.add_parser('restore-draft', help='把历史版本另存为当前定稿下的草稿，暂不确认')
    restore.add_argument('project'); restore.add_argument('script'); restore.add_argument('--note', default='')
    for command in (draft,restore):
        command.add_argument('--base-script',help='打开编辑时的正式剧本 ID，当时未定稿请填 none')
    confirm = sub.add_parser('confirm'); confirm.add_argument('project'); confirm.add_argument('script'); confirm.add_argument('--request-key')
    revise = sub.add_parser('revise'); revise.add_argument('project'); revise.add_argument('file'); revise.add_argument('--base-script', required=True); revise.add_argument('--context',required=True,help='修改前 revision-context 生成的 JSON 文件'); revise.add_argument('--note', required=True); revise.add_argument('--affected', nargs='+', required=True)
    creative = sub.add_parser('creative'); creative.add_argument('project'); creative.add_argument('file'); creative.add_argument('--script-id',required=True); creative.add_argument('--expected-sha256',required=True,help='已有文件 SHA256；尚不存在时写 missing'); creative.add_argument('--note',required=True); creative.add_argument('--request-key',required=True)
    engine_review=sub.add_parser('engine-review');engine_review.add_argument('project');engine_review.add_argument('--script-id',required=True);engine_review.add_argument('--stage',required=True,choices=['script','director','art','preflight']);engine_review.add_argument('--report',help='script/director 的真实审查 JSON');engine_review.add_argument('--segment');engine_review.add_argument('--version',type=int);engine_review.add_argument('--segment-script-id');engine_review.add_argument('--note',required=True);engine_review.add_argument('--request-key',required=True)
    plan=sub.add_parser('production-plan');plan.add_argument('project');plan.add_argument('file',help='真实制作计划 JSON');plan.add_argument('--script-id',required=True);plan.add_argument('--expected-board-sha256',required=True);plan.add_argument('--request-key',required=True)
    context = sub.add_parser('creative-settings'); context.add_argument('project'); context.add_argument('file',help='JSON 对象，仅包含 style、characters、story_mode 或 audio_mode。按镜配乐单独提交 bgm'); context.add_argument('--script-id',required=True); context.add_argument('--expected-sha256',required=True); context.add_argument('--note',required=True); context.add_argument('--request-key',required=True)
    creative.add_argument('--affected',nargs='*',default=None,help='已核对受影响段落；省略表示全部')
    context.add_argument('--affected',nargs='*',default=None,help='已核对受影响段落；省略表示全部，全局风格和声音设置始终影响全部')
    definitions = sub.add_parser('art-definitions'); definitions.add_argument('project'); definitions.add_argument('file',help='美术资产定义 JSON 数组'); definitions.add_argument('--script-id',required=True); definitions.add_argument('--expected-sha256',required=True); definitions.add_argument('--note',required=True); definitions.add_argument('--request-key',required=True)
    refplan = sub.add_parser('art-ref-plan'); refplan.add_argument('project'); refplan.add_argument('--script-id',required=True); refplan.add_argument('--engine-asset',required=True); refplan.add_argument('--request-key',required=True); refplan.add_argument('--reuse',action='store_true'); refplan.add_argument('--note',default='')
    refselect = sub.add_parser('art-ref-select'); refselect.add_argument('project'); refselect.add_argument('--script-id',required=True); refselect.add_argument('--engine-asset',required=True); refselect.add_argument('--plan-id',required=True); refselect.add_argument('--candidate',required=True); refselect.add_argument('--expected-sha256',required=True); refselect.add_argument('--note',required=True); refselect.add_argument('--request-key',required=True)
    artimport = sub.add_parser('art-import'); artimport.add_argument('project'); artimport.add_argument('--scope',required=True,choices=['frame','reference']); artimport.add_argument('--script-id',required=True); artimport.add_argument('--engine-asset',required=True); artimport.add_argument('--plan-id',required=True); artimport.add_argument('--source-path',required=True,help='项目内相对路径'); artimport.add_argument('--expected-sha256',required=True); artimport.add_argument('--request-key',required=True); artimport.add_argument('--segment'); artimport.add_argument('--shot'); artimport.add_argument('--version',type=int)
    refaccept = sub.add_parser('art-ref-accept'); refaccept.add_argument('project'); refaccept.add_argument('--script-id',required=True); refaccept.add_argument('--engine-asset',required=True); refaccept.add_argument('--plan-id',required=True); refaccept.add_argument('--expected-sha256',required=True,help='当前 project.json SHA256'); refaccept.add_argument('--request-key',required=True)
    impact = sub.add_parser('script-impact'); impact.add_argument('project'); impact.add_argument('--script-id', required=True); impact.add_argument('--note', required=True); impact.add_argument('--affected', nargs='*', default=[]); impact.add_argument('--segment-versions',required=True,help='比较时全部段落 ID 到版本号的 JSON 文件');impact.add_argument('--impact-fingerprint',required=True,help='比较前 status 返回的 impact_fingerprint')
    seg = sub.add_parser('segment'); seg.add_argument('project'); seg.add_argument('--position', type=int, required=True); seg.add_argument('--title', required=True); seg.add_argument('--start', type=float, required=True); seg.add_argument('--end', type=float, required=True); seg.add_argument('--script-id',required=True)
    timeline = sub.add_parser('timeline'); timeline.add_argument('project'); timeline.add_argument('file',help='JSON 段落调整数组，包含 id、version、script_id、position、title、start、end')
    timeline_sync = sub.add_parser('timeline-sync'); timeline_sync.add_argument('project'); timeline_sync.add_argument('--note',required=True,help='记录实际同步和时间、衔接核对的证据'); timeline_sync.add_argument('--segment',help='仅完成该段核对，其他段继续等待')
    shots = sub.add_parser('shots', help='一次登记同段新镜头，不写分镜内容')
    shots.add_argument('project'); shots.add_argument('segment')
    shots.add_argument('file', help='非空 JSON 数组，每项含 position、title、engine_id')
    shots.add_argument('--version', type=int, required=True); shots.add_argument('--script-id', required=True)
    reorder = sub.add_parser('shot-order'); reorder.add_argument('project'); reorder.add_argument('segment'); reorder.add_argument('file',help='JSON 镜头调整数组，包含 id、position、title'); reorder.add_argument('--version',type=int,required=True); reorder.add_argument('--script-id',required=True)
    board = sub.add_parser('storyboard'); board.add_argument('project'); board.add_argument('segment'); board.add_argument('file',help='JSON 对象：引擎镜号映射到要修改的创作字段'); board.add_argument('--metadata',help='可选 JSON 对象：script_sha256 和 required_beats'); board.add_argument('--base-storyboard',help='可选：计算 expected-sha256 时保存的原始 shots.json 副本'); board.add_argument('--snapshot',help='storyboard-snapshot 输出的完整 JSON 文件'); board.add_argument('--version',type=int,required=True); board.add_argument('--script-id',required=True); board.add_argument('--expected-sha256'); board.add_argument('--note',required=True); board.add_argument('--request-key',required=True)
    board_snapshot=sub.add_parser('storyboard-snapshot');board_snapshot.add_argument('project');board_snapshot.add_argument('segment');board_snapshot.add_argument('--version',type=int,required=True);board_snapshot.add_argument('--script-id',required=True)
    plan = sub.add_parser('art-plan'); plan.add_argument('project'); plan.add_argument('segment'); plan.add_argument('--shot',required=True); plan.add_argument('--engine-asset',required=True); plan.add_argument('--version',type=int,required=True); plan.add_argument('--script-id',required=True); plan.add_argument('--request-key',required=True); plan.add_argument('--reuse',action='store_true',help='已实际检查旧图后登记复用'); plan.add_argument('--note',default='',help='复用时必填，记录查看原图后的接切依据')
    plan.add_argument('--candidate', help='配合 --reuse 指定同镜已导入的历史候选，选择时使用返回的 candidate_id')
    bind = sub.add_parser('art-bind'); bind.add_argument('project'); bind.add_argument('segment'); bind.add_argument('--shot',required=True,help='看板镜头 ID'); bind.add_argument('--engine-asset',required=True,help='已审核的引擎首帧资产 ID'); bind.add_argument('--version',type=int,required=True); bind.add_argument('--script-id',required=True); bind.add_argument('--plan-id',required=True); bind.add_argument('--expected-sha256',required=True,help='当前 shots.json 的 SHA256'); bind.add_argument('--request-key',required=True)
    artselect = sub.add_parser('art-select'); artselect.add_argument('project'); artselect.add_argument('segment'); artselect.add_argument('--shot',required=True); artselect.add_argument('--engine-asset',required=True); artselect.add_argument('--version',type=int,required=True); artselect.add_argument('--script-id',required=True); artselect.add_argument('--plan-id',required=True); artselect.add_argument('--candidate',required=True,help='指定历史图时填 art-plan 返回的 candidate_id，可能与原候选 ID 不同'); artselect.add_argument('--expected-sha256',required=True,help='当前 assets.json 的 SHA256'); artselect.add_argument('--note',required=True); artselect.add_argument('--request-key',required=True)
    visual = sub.add_parser('visual-observe'); visual.add_argument('project'); visual.add_argument('segment'); visual.add_argument('--shot',required=True); visual.add_argument('--version',type=int,required=True); visual.add_argument('--script-id',required=True); visual.add_argument('--request-key',required=True); visual.add_argument('--engine-asset'); visual.add_argument('--candidate'); visual.add_argument('--plan-id')
    visual_check = sub.add_parser('visual-check',help='核对观察记录、当前版本和首帧绑定'); visual_check.add_argument('project'); visual_check.add_argument('observation')
    visual_check.add_argument('--details',action='store_true',help='展开该条观察及未决问题')
    frame_evidence = sub.add_parser('frame-evidence',help='核对本段当前首帧的逐镜附图凭据'); frame_evidence.add_argument('project'); frame_evidence.add_argument('segment')
    visual_ref=sub.add_parser('visual-reference');visual_ref.add_argument('project');visual_ref.add_argument('--script-id',required=True);visual_ref.add_argument('--engine-asset',required=True);visual_ref.add_argument('--candidate',required=True);visual_ref.add_argument('--plan-id',required=True);visual_ref.add_argument('--request-key',required=True)
    repair = sub.add_parser('repair-stage',help='运行中的 Codex 修复服务已核实的分镜或首帧阻断')
    repair.add_argument('project'); repair.add_argument('segment')
    repair.add_argument('--job',required=True); repair.add_argument('--project-script-id',required=True)
    repair.add_argument('--script-id',required=True); repair.add_argument('--version',type=int,required=True)
    repair.add_argument('--stage',choices=('分镜','首帧'),required=True); repair.add_argument('--reason',required=True)
    repair.add_argument('--shot',help='视频接切问题对应的未拍镜头 ID')
    repair.add_argument('--review-id',help='本轮发现接切问题的逐镜视频审查 ID')
    rollback = sub.add_parser('rollback'); rollback.add_argument('project'); rollback.add_argument('segment'); rollback.add_argument('--stage',required=True); rollback.add_argument('--version',type=int,required=True); rollback.add_argument('--note',default=''); rollback.add_argument('--confirm',action='store_true',help='在途视频请通过本地看板弹窗确认；命令行确认不被服务接受')
    segment_script=sub.add_parser('segment-script'); segment_script.add_argument('project'); segment_script.add_argument('segment'); segment_script.add_argument('file'); segment_script.add_argument('--version',type=int,required=True); segment_script.add_argument('--script-id',required=True)
    segment_script.add_argument('--source-start',type=int,help='该段原文首字符在绑定剧本中的零基位置')
    segment_script.add_argument('--shared-beat',help='接续上一段拆开的节拍，如 B001')
    paper=sub.add_parser('paper-cut',help='按导演排演与剪点，一次登记全片预剪段落')
    paper.add_argument('project'); paper.add_argument('file')
    paper.add_argument('--script-id',required=True); paper.add_argument('--replace-version', type=int)
    boundary = sub.add_parser('boundary-review', help='查看相邻段落交接，或登记一组接点的跨段审查')
    boundary.add_argument('project')
    boundary.add_argument('--left', metavar='SEG')
    boundary.add_argument('--right', metavar='SEG')
    boundary.add_argument('--fingerprint', metavar='HASH')
    boundary.add_argument('--note', metavar='TEXT')
    production_script=sub.add_parser('production-script',help='查看制作稿及全片清单，或在创作前指定分拍位置')
    production_script.add_argument('project');production_script.add_argument('--script-id',required=True)
    production_script.add_argument('--starts',help='递增字符起点数组的 JSON 文件，首项为 0')
    production_script.add_argument('--request-key')
    shot = sub.add_parser('shot'); shot.add_argument('project'); shot.add_argument('segment'); shot.add_argument('--position', type=int, required=True); shot.add_argument('--title', required=True); shot.add_argument('--engine-id'); shot.add_argument('--version',type=int,required=True); shot.add_argument('--script-id',required=True)
    rev = sub.add_parser('review'); rev.add_argument('project'); rev.add_argument('segment'); rev.add_argument('--stage', required=True); rev.add_argument('--verdict', choices=['pass','fail','uninspected'], required=True); rev.add_argument('--evidence', default=''); rev.add_argument('--shot'); rev.add_argument('--version', type=int, required=True); rev.add_argument('--script-id', required=True); rev.add_argument('--visual-job'); rev.add_argument('--visual-observation'); rev.add_argument('--video-sample-job')
    rev.add_argument('--visual-resolutions',help='逐项处置当前首帧异常的 JSON 数组文件')
    advance = sub.add_parser('advance'); advance.add_argument('project'); advance.add_argument('segment'); advance.add_argument('--stage', required=True); advance.add_argument('--version', type=int, required=True)
    rev.add_argument('--job-id')
    advance.add_argument('--job-id')
    asset = sub.add_parser('asset'); asset.add_argument('project'); asset.add_argument('--kind', choices=['image','video','reference','preview'], required=True); asset.add_argument('--path', required=True); asset.add_argument('--segment'); asset.add_argument('--shot'); asset.add_argument('--segment-version', type=int); asset.add_argument('--script-id')
    restore = sub.add_parser('asset-restore'); restore.add_argument('project'); restore.add_argument('asset'); restore.add_argument('--source',required=True); restore.add_argument('--version',type=int,required=True); restore.add_argument('--script-id',required=True); restore.add_argument('--request-key',required=True)
    job = sub.add_parser('job'); job.add_argument('project'); job.add_argument('--kind', required=True); job.add_argument('--segment'); job.add_argument('--shot'); job.add_argument('--segment-version',type=int); job.add_argument('--script-id'); job.add_argument('--request-key', required=True); job.add_argument('--issue-key'); job.add_argument('--model'); job.add_argument('--resolution'); job.add_argument('--duration', type=float); job.add_argument('--image-count', type=int, default=0)
    job.add_argument('--match-note',help='接续动作首拍时填写本轮前镜出点和本镜首帧的实见对照')
    job_update = sub.add_parser('job-update'); job_update.add_argument('project'); job_update.add_argument('job'); job_update.add_argument('--state', required=True); job_update.add_argument('--remote-id'); job_update.add_argument('--detail', default='')
    check_job=sub.add_parser('job-reconcile',help='核对 Codex 或本地剪辑退出凭据，不启动任务')
    check_job.add_argument('project');check_job.add_argument('job')
    submit = sub.add_parser('submit'); submit.add_argument('project'); submit.add_argument('job')
    submit.add_argument('--match-note',help='只在未提交的排队任务重新核对接动作时填写')
    for name in ('retry','retake'):
        preview_plan=sub.add_parser(name+'-plan',help='只读查看单镜视频规格')
        confirm=sub.add_parser(name,help='用户明确确认已显示的单镜计划')
        for item in (preview_plan,confirm):
            item.add_argument('project')
            item.add_argument('target',metavar='JOB' if name=='retry' else 'ASSET')
        confirm.add_argument('--request-key',required=True)
        confirm.add_argument('--plan-id',required=True)
    preview = sub.add_parser('preview'); preview.add_argument('project'); preview.add_argument('--request-key')
    preview.add_argument('--decisions',help='按原片候选、摘要、逐帧入出点与动作保护清单剪辑')
    av = sub.add_parser('av-review', help='只读复核原有预览的镜头、切点和对白，不生成素材')
    av.add_argument('project'); av.add_argument('asset')
    retain = sub.add_parser('retain-cut',help='本机读取实片复核表，填写后保留本版剪辑，不重导出')
    retain.add_argument('project'); retain.add_argument('asset')
    retain.add_argument('--evidence',help='填写本版复核表内每项 at（成片秒数）和 evidence（实见实听依据）后提交 JSON')
    claim = sub.add_parser('claim'); claim.add_argument('project'); claim.add_argument('event')
    a=p.parse_args(); project=getattr(a,'project',None); root=f'/projects/{project}' if project else None
    if a.project_dir: os.environ['VIDEO_FLOW_PROJECT_PATH'] = a.project_dir
    if a.command=='guide':
        from .production_prompt import guide as stage_guide
        print(stage_guide(a.project, a.stage, api_seconds=a.api_seconds, duration_mode=a.duration_mode))
        return
    if a.command=='list': result=call('/projects',port=a.port)
    elif a.command=='hold-baseline': result=call(root+'/hold-baseline',{},a.port)
    elif a.command=='hold-reconcile': result=call(root+'/hold-reconcile',{'note':a.note},a.port)
    elif a.command=='status': result=call(root,port=a.port)
    elif a.command=='context':
        if a.segment and not re.fullmatch(r'[A-Za-z0-9_-]+',a.segment):p.error('无效的段落 ID')
        result=call(root+'/context'+('/'+a.segment if a.segment else ''),port=a.port)
    elif a.command=='progress': result=call(root+'/progress',port=a.port)
    elif a.command=='boundary-review':
        fields = dict(left=a.left, right=a.right, fingerprint=a.fingerprint, note=a.note)
        if any(value is not None for value in fields.values()):
            if not all(value and value.strip() for value in fields.values()):
                p.error('登记跨段审查需同时提供 --left、--right、--fingerprint、--note')
            result=call(root+'/boundary-review',fields,a.port)
        else:
            result=call(root+'/boundary-review',port=a.port)
    elif a.command=='revision-context': result=call(root+'/revision-context',port=a.port)
    elif a.command=='model-availability': result=call(root+'/model-availability',port=a.port)
    elif a.command in ('draft','restore-draft'):
        payload={'note':a.note}
        if a.base_script is not None:payload['base_script']=None if a.base_script=='none' else a.base_script
        if a.command=='draft':
            with open(a.file,encoding='utf-8') as f:payload['content']=f.read()
        else:payload['script_id']=a.script
        result=call(root+('/drafts' if a.command=='draft' else '/restore-draft'),payload,a.port)
    elif a.command=='confirm': result=call(root+'/confirm',{'script_id':a.script,'request_key':a.request_key or 'e'+uuid.uuid4().hex},a.port)
    elif a.command=='revise':
        with open(a.file,encoding='utf-8') as f: content=f.read()
        with open(a.context,encoding='utf-8') as f: context=json.load(f)
        result=call(root+'/revise',{'base_script':a.base_script,'content':content,'note':a.note,'affected':a.affected,'context':context},a.port)
    elif a.command=='creative':
        with open(a.file,encoding='utf-8') as f: content=json.load(f)
        result=call(root+'/creative',{'script_id':a.script_id,'expected_sha256':a.expected_sha256,'content':content,'note':a.note,'request_key':a.request_key,'affected':a.affected},a.port)
    elif a.command=='creative-settings':
        with open(a.file,encoding='utf-8') as f: changes=json.load(f)
        result=call(root+'/creative-settings',{'script_id':a.script_id,'expected_sha256':a.expected_sha256,'changes':changes,'note':a.note,'request_key':a.request_key,'affected':a.affected},a.port)
    elif a.command=='art-definitions':
        with open(a.file,encoding='utf-8') as f: items=json.load(f)
        result=call(root+'/art-definitions',{'script_id':a.script_id,'expected_sha256':a.expected_sha256,'items':items,'note':a.note,'request_key':a.request_key},a.port)
    elif a.command=='art-ref-plan': result=call(root+'/art-ref-plan',{'script_id':a.script_id,'engine_asset_id':a.engine_asset,'request_key':a.request_key,'reuse':a.reuse,'note':a.note},a.port)
    elif a.command=='art-ref-select': result=call(root+'/art-ref-select',{'script_id':a.script_id,'engine_asset_id':a.engine_asset,'plan_id':a.plan_id,'candidate_id':a.candidate,'expected_sha256':a.expected_sha256,'note':a.note,'request_key':a.request_key},a.port)
    elif a.command=='art-import': result=call(root+'/art-import',{'scope':a.scope,'script_id':a.script_id,'engine_asset_id':a.engine_asset,'plan_id':a.plan_id,'source_path':a.source_path,'expected_sha256':a.expected_sha256,'request_key':a.request_key,'segment_id':a.segment,'shot_id':a.shot,'version':a.version},a.port)
    elif a.command=='art-ref-accept': result=call(root+'/art-ref-accept',{'script_id':a.script_id,'engine_asset_id':a.engine_asset,'plan_id':a.plan_id,'expected_sha256':a.expected_sha256,'request_key':a.request_key},a.port)
    elif a.command=='script-impact':
        with open(a.segment_versions,encoding='utf-8') as f: versions=json.load(f)
        result=call(root+'/script-impact',{'script_id':a.script_id,'note':a.note,'affected':a.affected,'expected_segments':versions,'expected_fingerprint':a.impact_fingerprint},a.port)
    elif a.command=='segment': result=call(root+'/segments',{'position':a.position,'title':a.title,'start':a.start,'end':a.end,'script_id':a.script_id},a.port)
    elif a.command=='timeline':
        with open(a.file,encoding='utf-8') as f: changes=json.load(f)
        result=call(root+'/timeline',{'changes':changes},a.port)
    elif a.command=='timeline-sync': result=call(root+'/timeline-sync',{'note':a.note,'segment_id':a.segment},a.port)
    elif a.command=='shots':
        with open(a.file, encoding='utf-8') as f: rows=json.load(f)
        result=call(root+f'/segments/{a.segment}/shots-batch', {'version':a.version,'script_id':a.script_id,'shots':rows}, a.port)
    elif a.command=='shot-order':
        with open(a.file,encoding='utf-8') as f: changes=json.load(f)
        result=call(root+f'/segments/{a.segment}/shot-order',{'version':a.version,'script_id':a.script_id,'changes':changes},a.port)
    elif a.command=='storyboard-snapshot': result=call(root+f'/segments/{a.segment}/storyboard-snapshot',{'version':a.version,'script_id':a.script_id},a.port)
    elif a.command=='storyboard':
        with open(a.file,encoding='utf-8') as f: changes=json.load(f)
        metadata=None
        if a.metadata:
            with open(a.metadata,encoding='utf-8') as f: metadata=json.load(f)
        base=None;expected=a.expected_sha256;scope_sha256=None
        if a.snapshot:
            if expected or a.base_storyboard:raise SystemExit('--snapshot 不能与 --expected-sha256 或 --base-storyboard 同时使用')
            with open(a.snapshot,encoding='utf-8') as f: snap=json.load(f)
            if not isinstance(snap,dict) or (snap.get('project_id'),snap.get('segment_id'),snap.get('version'),snap.get('script_id'))!=(a.project,a.segment,a.version,a.script_id):
                raise SystemExit('快照与项目、段落或版本不一致，请重新读取')
            expected=snap.get('board_sha256');base=snap.get('base_storyboard')
            scope_sha256=snap.get('scope_sha256')
            if not scope_sha256:raise SystemExit('快照缺少段落范围摘要，请重新读取')
            if not isinstance(expected,str) or not isinstance(base,str):raise SystemExit('快照缺少原始分镜或摘要')
        else:
            if not expected:raise SystemExit('请提供 --snapshot 或 --expected-sha256')
            if a.base_storyboard:
                with open(a.base_storyboard,'rb') as f:base=f.read().decode('utf-8')
        result=call(root+f'/segments/{a.segment}/storyboard',{'version':a.version,'script_id':a.script_id,'expected_sha256':expected,'changes':changes,'metadata':metadata,'base_storyboard':base,'scope_sha256':scope_sha256,'note':a.note,'request_key':a.request_key},a.port)
    elif a.command=='art-plan': result=call(root+f'/segments/{a.segment}/art-plan',{'shot_id':a.shot,'engine_asset_id':a.engine_asset,'version':a.version,'script_id':a.script_id,'request_key':a.request_key,'reuse':a.reuse,'note':a.note,**({'candidate_id':a.candidate} if a.candidate is not None else {})},a.port)
    elif a.command=='art-bind': result=call(root+f'/segments/{a.segment}/art-bind',{'shot_id':a.shot,'engine_asset_id':a.engine_asset,'version':a.version,'script_id':a.script_id,'plan_id':a.plan_id,'expected_sha256':a.expected_sha256,'request_key':a.request_key},a.port)
    elif a.command=='art-select': result=call(root+f'/segments/{a.segment}/art-select',{'shot_id':a.shot,'engine_asset_id':a.engine_asset,'version':a.version,'script_id':a.script_id,'plan_id':a.plan_id,'candidate_id':a.candidate,'expected_sha256':a.expected_sha256,'note':a.note,'request_key':a.request_key},a.port)
    elif a.command=='visual-observe':
        candidate={'engine_asset_id':a.engine_asset,'candidate_id':a.candidate,'plan_id':a.plan_id} if any((a.engine_asset,a.candidate,a.plan_id)) else None
        result=call(root+f'/segments/{a.segment}/visual-observation',{'shot_id':a.shot,'version':a.version,'script_id':a.script_id,'request_key':a.request_key,'candidate':candidate},a.port)
    elif a.command=='visual-check': result=call(root+f'/visual-observations/{a.observation}/'+('details' if a.details else 'check'),port=a.port)
    elif a.command=='frame-evidence': result=call(root+f'/segments/{a.segment}/frame-evidence',port=a.port)
    elif a.command=='visual-reference': result=call(root+'/visual-reference',{'script_id':a.script_id,'engine_asset_id':a.engine_asset,'candidate_id':a.candidate,'plan_id':a.plan_id,'request_key':a.request_key},a.port)
    elif a.command=='rollback': result=call(root+f'/segments/{a.segment}/rollback',{'stage':a.stage,'version':a.version,'note':a.note,'confirm':a.confirm},a.port)
    elif a.command=='repair-stage':
        result=call(root+f'/segments/{a.segment}/repair-stage',
                    dict(job_id=a.job,project_script_id=a.project_script_id,script_id=a.script_id,
                         version=a.version,stage=a.stage,reason=a.reason,
                         **(dict(shot_id=a.shot,review_id=a.review_id) if a.shot or a.review_id else {})),a.port)
    elif a.command=='segment-script':
        with open(a.file,encoding='utf-8',newline='') as f: excerpt=f.read()
        result=call(root+f'/segments/{a.segment}/script',{'excerpt':excerpt,'version':a.version,'script_id':a.script_id,
                    'source_start':a.source_start,'shared_beat':a.shared_beat},a.port)
    elif a.command=='paper-cut':
        with open(a.file,encoding='utf-8') as f:plan=json.load(f)
        result=call(root+'/paper-cut',{'script_id':a.script_id,'plan':plan,'replace_version':a.replace_version},a.port)
    elif a.command=='production-script':
        starts=None
        if a.starts:
            with open(a.starts,encoding='utf-8') as f:starts=json.load(f)
            if not isinstance(starts,list):raise SystemExit('--starts 需要 JSON 数组')
        result=call(root+'/production-script',{'script_id':a.script_id,'starts':starts,'request_key':a.request_key},a.port)
    elif a.command=='shot': result=call(root+f'/segments/{a.segment}/shots',{'position':a.position,'title':a.title,'engine_id':a.engine_id,'version':a.version,'script_id':a.script_id},a.port)
    elif a.command=='production-plan':
        with open(a.file,encoding='utf-8') as f:plan=json.load(f)
        result=call(root+'/production-plan',{'script_id':a.script_id,'plan':plan,'expected_board_sha256':a.expected_board_sha256,'request_key':a.request_key},a.port)
    elif a.command=='engine-review':
        report=None
        if a.report:
            with open(a.report,encoding='utf-8') as f:report=json.load(f)
        result=call(root+'/engine-review',{'script_id':a.script_id,'stage':a.stage,'note':a.note,'request_key':a.request_key,'report':report,'segment_id':a.segment,'version':a.version,'segment_script_id':a.segment_script_id},a.port)
    elif a.command=='review':
        body={'stage':a.stage,'verdict':a.verdict,'evidence':a.evidence,'shot_id':a.shot,'version':a.version,
              'script_id':a.script_id,'visual_job_id':a.visual_job,'visual_observation_id':a.visual_observation,
              'video_sample_job_id':a.video_sample_job}
        if a.job_id:body['job_id']=a.job_id
        if a.visual_resolutions:
            with open(a.visual_resolutions,encoding='utf-8') as f:body['visual_resolutions']=json.load(f)
        result=call(root+f'/segments/{a.segment}/review',body,a.port)
    elif a.command=='advance':
        body={'stage':a.stage,'version':a.version}
        if a.job_id:body['job_id']=a.job_id
        result=call(root+f'/segments/{a.segment}/advance',body,a.port)
    elif a.command=='asset': result=call(root+'/assets',{'kind':a.kind,'path':a.path,'segment_id':a.segment,'shot_id':a.shot,'segment_version':a.segment_version,'script_id':a.script_id},a.port)
    elif a.command=='asset-restore': result=call(root+'/assets/'+a.asset+'/restore',{'source_id':a.source,'version':a.version,'script_id':a.script_id,'request_key':a.request_key},a.port)
    elif a.command=='job':
        if a.segment and (a.segment_version is None or not a.script_id):p.error('段落任务需要 --segment-version 和 --script-id')
        result=call(root+'/jobs',{'kind':a.kind,'segment_id':a.segment,'shot_id':a.shot,'segment_version':a.segment_version,'script_id':a.script_id,'request_key':a.request_key,'issue_key':a.issue_key,'match_note':a.match_note,'model':a.model,'resolution':a.resolution,'duration':a.duration,'image_count':a.image_count,'automatic':True},a.port)
    elif a.command=='job-update': result=call(root+f'/jobs/{a.job}',{'state':a.state,'remote_id':a.remote_id,'detail':a.detail},a.port)
    elif a.command=='job-reconcile': result=call(root+f'/jobs/{a.job}/reconcile',{},a.port)
    elif a.command=='submit': result=call(root+f'/jobs/{a.job}/submit',{'match_note':a.match_note} if a.match_note else {},a.port)
    elif a.command in ('retry-plan','retake-plan','retry','retake'):
        route='jobs' if a.command.startswith('retry') else 'assets'
        body=None if a.command.endswith('-plan') else {'request_key':a.request_key,'plan_id':a.plan_id}
        result=call(root+f'/{route}/{a.target}/{a.command}',body,a.port)

    elif a.command=='av-review':
        result=call(root+f'/assets/{a.asset}/av-review',port=a.port)
    elif a.command=='retain-cut':
        if not re.fullmatch(r'[A-Za-z0-9_-]+',a.asset):p.error('无效的预览 ID')
        if a.evidence:
            with open(a.evidence,encoding='utf-8') as f: record=json.load(f)
            if not isinstance(record,dict) or record.get('action')!='retain_cut':p.error('请使用完整的本版复核表')
            result=call(root+f'/assets/{a.asset}/av-review',record,a.port)
        else:
            release=call(root+'/progress',port=a.port).get('release_review') or {}
            if release.get('asset_id')!=a.asset or not release.get('cut_check'):
                p.error('请检查当前预览、首看和已保存的完整视听证据，存在失败或没有待复核项时不可提交')
            result=release['cut_check']['form']
    elif a.command=='preview':
        request_key=a.request_key or 'preview-'+uuid.uuid4().hex
        payload={'kind':'edit','request_key':request_key}
        if a.decisions:
            with open(a.decisions,'rb') as f: raw=f.read(1024*1024+1)
            if len(raw)>1024*1024:raise SystemExit('选剪清单超过 1 MiB')
            payload['cut_decisions']=json.loads(raw)
        created=call(root+'/jobs',payload,a.port)
        try:
            call(root+'/jobs/'+created['id']+'/render',{},a.port)
        except SystemExit as exc:
            raise SystemExit(f'{exc}；预览任务 ID：{created["id"]}，请求 ID：{request_key}。先核对任务状态，再决定是否重试。') from exc
        result=created
    elif a.command=='claim': result=call(root+f'/events/{a.event}/claim',{},a.port)
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
