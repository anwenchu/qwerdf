"""Read-only first-shoot guidance. The payment path verifies each gate again."""
from . import video_policy


def video_shots(db, review):
    dependencies = {m['to_shot']: m for m in review['action_matches']}
    pending = {}
    for edge in review['edges']:
        if edge['state'] in ('waiting','pending'):
            for key in ('from_shot','to_shot'):
                if edge[key]:
                    pending[edge[key]] = edge['reason']
    error = review.get('action_match_error') or (not review.get('basis') and review.get('reason'))
    result = []
    for row in db.execute("""SELECT h.id AS shot_id,h.engine_id,h.segment_id,s.position,s.status,s.issue,
        (SELECT j.state FROM jobs j WHERE j.shot_id=h.id AND j.kind IN ('video','video_retake')
          AND j.state IN ('queued','submitting','submitted','running','unknown') ORDER BY j.rowid DESC LIMIT 1) live,
        EXISTS(SELECT 1 FROM assets a WHERE a.shot_id=h.id AND a.kind='video'
          AND a.state IN ('candidate','selected') AND a.script_id=s.script_id
          AND coalesce(a.effective_version,a.segment_version)=s.version) available
        FROM shots h JOIN segments s ON s.id=h.segment_id WHERE s.paused=0 AND s.stage='视频'
        ORDER BY s.position,h.position,h.id"""):
        engine = row['engine_id']
        match = dependencies.get(engine)
        item = {k:row[k] for k in ('shot_id','engine_id','segment_id','position')}
        item['previous'] = match['from_shot'] if match else None
        if row['live']=='unknown':
            state,reason = 'blocked','视频请求结果未知，禁止重复提交'
        elif row['live']:
            state,reason = 'inflight','已排队或生成中，请等原任务'
        elif row['available']:
            state,reason = 'done','已有视频素材，按实片另审'
        elif video_policy.needs_retake(db,row['shot_id']):
            state,reason = 'blocked','已有视频历史，核对原任务和素材，不自动重发'
        elif row['status']=='blocked':
            state,reason = 'blocked',row['issue'] or '本段受阻'
        elif error or not engine:
            state,reason = 'blocked',error or '缺少引擎镜号'
        elif match and match['state'] in ('waiting','stale'):
            state,reason = 'waiting',match['reason']
        elif engine in pending:
            state,reason = 'design',pending[engine]
        elif match:
            state,reason = 'match',match['reason']
        else:
            state,reason = 'ready','无前镜原片依赖，仍须通过常规首拍预检'
        result.append(dict(item,state=state,reason=reason))
    return result


def brief(store, project, task, focus):
    """Show the actual start points, with selected images for the relevant design checks."""
    from pathlib import Path
    from . import parallel_review, visual_attachments
    from .engine import project_engine_dir
    targets = {s['id'] for s in focus if s.get('target')}
    shots = [s for s in project.get('parallel',{}).get('video_shots',[])
             if not targets or s['segment_id'] in targets]
    if not shots:
        return
    task.prompt += '\n本轮视频调度依据如下。只处理授权的目标镜，先做可执行镜，逐镜复查最新状态。'
    review = set()
    for s in shots[:64]:
        name = s['engine_id']
        if s['state'] in ('ready','design') and not s['previous']:
            note = '无前镜原片依赖，所涉设计通过且首拍预检合格即可提交'
        elif s['state'] in ('design','match'):
            note = f"须实看 {s['previous']} 原片出点对照，通过才可接拍"
        else:
            note = s['reason']
        if s['state']=='design':
            review.add(name)
            note = '先审本镜触及的拍前设计。' + note
        task.prompt += f"\n{name}（看板镜头 {s['shot_id']}）{note}。"
    if not review:
        return
    path = Path(project['path'])
    root = project_engine_dir(project)
    with store.connect(path) as db:
        db.execute('BEGIN')
        edges = parallel_review.summary(db,path,project)['edges']
    for edge in edges:
        if (edge['state']!='pending' or not edge['fingerprint']
                or not review.intersection((edge['from_shot'],edge['to_shot']))):
            continue
        label = f"{edge['from_shot']} → {edge['to_shot']}"
        task.prompt += f"\n拍前设计 {label}。核对 boundary-review 最新摘要 {edge['fingerprint']}。"
        try:
            items = [dict(image_path=str((root/side['first_frame']).relative_to(path)),
                          sha256=side['frame_sha256']) for side in (edge['outgoing'],edge['incoming'])]
            if len(task.images)>6:
                raise ValueError('附图已满')
            directory,images = visual_attachments.snapshot_inputs(path,items,lambda: True)
        except (ValueError,OSError,KeyError,TypeError):
            task.prompt += '本轮未能附齐两侧首帧，补核所需画面前不得签通过。'
            continue
        task.directories.append(directory)
        task.images.extend(images)
        for item,image in zip(items,images):
            task.manifest.append(dict(path=image,sha256=item['sha256'],design=edge['fingerprint'],
                                      asset_id=None,observation_id=None))
        task.prompt += (f"图 {len(task.images)-1}、{len(task.images)} 依次是两镜已选首帧，仅作设计对照。"
                        "前镜末态须查分镜与预剪，不得把首帧当末帧。")
        if edge['from_shot'] in review:
            from .frame_patch import design_receiver
            try:
                with store.connect(path) as db:
                    db.execute('BEGIN')
                    receiver=design_receiver(db,root,edge)
            except (OSError,ValueError,KeyError,TypeError):
                receiver=None
            if receiver:
                task.manifest[-1]['design_receiver']=receiver
                task.prompt += (f" 两镜均未拍。若已核实仅后镜 {receiver['engine_id']} 的首帧有误，可就这处接点登记该镜的"
                                f"视频逐镜问题并申请定向修复（段 {receiver['segment']}，镜 {receiver['id']}，"
                                f"版本 {receiver['version']}，剧本 {receiver['script_id']}）。"
                                "只限该项，不能因前镜未拍推断后镜有错，也不能据此提交后镜视频。")
