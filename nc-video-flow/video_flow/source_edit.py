"""Bind one explicit, source-based edit to a job. Never rewrite a shot or a take."""
import hashlib
import json

from .store import Conflict


def encode(plan):
    if (not isinstance(plan,dict) or type(plan.get('version')) is not int or plan['version'] not in (1,2)
            or not isinstance(plan.get('clips'),list) or not plan['clips']
            or any(not isinstance(c,dict) for c in plan['clips'])):
        raise ValueError('选剪清单需要 version 1 或 2 和完整的 clips 数组')
    raw=json.dumps(plan,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>1024*1024:raise ValueError('选剪清单超过 1 MiB')
    return raw


def signature(plan):
    return hashlib.sha256(encode(plan)).hexdigest()


def bind(store,db,job,plan):
    from .single_run import policy
    if policy(db):
        raise Conflict('单次项目不能另起选剪，保留原片与原交付')
    if db.execute("SELECT 1 FROM segments WHERE stage NOT IN ('剪辑','完成')").fetchone():
        raise Conflict('分段尚未进入剪辑，保留粗剪等待原片')
    expected=[r[0] for r in db.execute("""SELECT sh.engine_id FROM shots sh JOIN segments s ON s.id=sh.segment_id
                                      ORDER BY s.position,sh.position,sh.id""")]
    if [c.get('shot') for c in plan['clips']]!=expected:
        raise Conflict('选剪清单与当前看板镜头顺序不一致')
    project = dict(db.execute('SELECT * FROM project').fetchone())
    if project['api_seconds']:
        from .av_media import read_json
        from .engine import project_engine_dir
        root = project_engine_dir(dict(project, path=store.path_for(project['id'])))
        try:
            validate_cut(db, project, read_json(root / 'project.json'), read_json(root / 'shots.json'), plan['clips'], version=plan['version'])
        except (OSError, ValueError) as exc:
            raise Conflict('选剪未登记，' + str(exc)) from exc
    store.event(db,'source_edit',dict(job_id=job,decisions=plan,sha256=signature(plan),
        timeline=hashlib.sha256(store.timeline_snapshot(db).encode()).hexdigest()),'recorded','source-edit-'+job)


def payload(store,project_id,job):
    record=store.event_by_id(project_id,'source-edit-'+job['id'])
    if not record:return None
    data=json.loads(record['payload'])
    if (record['kind']!='source_edit' or data.get('job_id')!=job['id'] or record['state']!='recorded'
            or data.get('timeline')!=hashlib.sha256(job['input_snapshot'].encode()).hexdigest()
            or signature(data.get('decisions'))!=data.get('sha256')):
        raise ValueError('选剪清单或时间轴已变化，未渲染')
    return encode(data['decisions'])


def frame_rate(value):
    if type(value) not in (int,float) or not 0 < value <= 1000:
        raise ValueError('无法核实选剪帧率')
    return float(value)


def _frame(seconds,fps):
    # Match the editor's source_cut._frame, including its sub-frame tolerance.
    if type(seconds) not in (int,float) or not 0 <= seconds <= 86400:
        raise ValueError('选剪时间无效')
    pos=seconds*fps
    if abs(pos-round(pos))>.001:
        raise ValueError('选剪入出点未按任务帧率对齐')
    return round(pos)


def validate_cut(db, project, config, board, clips=None, *, rendered=False, version=1):
    """V1 is locked to paper windows. A native V2 cut redistributes real frames."""
    from .api_timing import kept_frames, validate_board
    validate_board(db, project, config, None, board)
    fps = frame_rate(config.get('fps'))
    shots = board['shots']
    if (rendered or clips is not None) and (not isinstance(clips, list) or len(clips) != len(shots) or any(
            not isinstance(clip, dict) or clip.get('shot') != shot['id'] for shot,clip in zip(shots,clips))):
        raise ValueError('剪辑须按看板顺序覆盖每段的全部镜头')
    flexible = version == 2 and clips is not None
    if flexible and config.get('audio_mode') != 'native':
        raise ValueError('按实拍调时只适用于原声项目')
    total = 0
    for index, shot in enumerate(shots):
        seconds = shot['seconds']
        frames = kept_frames(shot, fps)
        if clips is None:
            continue
        clip = clips[index]
        if clip.get('padding') or (rendered and 'padded' in (clip.get('risks') or ())):
            raise ValueError(f"{shot['id']} 不能延长末帧补时")
        start, end = clip.get('in'), clip.get('out')
        if not rendered:
            start, end = _frame(start, fps) / fps, _frame(end, fps) / fps
        if flexible and all(type(t) in (int, float) for t in (start, end)):
            frames = _frame(end-start, fps)
            total += frames
        if (any(type(t) not in (int, float) for t in (start, end))
                or not 0 <= start < end <= seconds + 1e-6
                or abs(end - start - frames / fps) > 1e-6
                or (rendered and (type(clip.get('frame_count')) is not int or clip['frame_count'] != frames))):
            raise ValueError(f"{shot['id']} 应从 {seconds} 秒原片内剪入 {frames} 帧，不能用其他镜头补时")

    if flexible and total != round(config['target_seconds'] * fps):
        raise ValueError('按实拍调时须保留全片目标时长')


def windows(clips,fps=None):
    """Hash ordered source spans. Only old launch receipts use rounded seconds."""
    try:
        if fps is None:
            rows=[[c['shot'],c['take'],c['source_sha256'],round(float(c['in']),5),round(float(c['out']),5)]
                  for c in clips]
        else:
            fps=frame_rate(fps)
            rows=[fps,[[c['shot'],c['take'],c['source_sha256'],_frame(c['in'],fps),_frame(c['out'],fps)]
                       for c in clips]]
        return hashlib.sha256(json.dumps(rows,allow_nan=False).encode()).hexdigest()
    except (KeyError,ValueError,TypeError,OverflowError) as exc:
        raise ValueError('无法核实选剪原片和入出点') from exc


def verify(inputs,manifest):
    expected=inputs.get('cut_decisions_sha256')
    if expected or manifest.get('cut_mode')=='source_decisions' or manifest.get('cut_decisions_sha256'):
        if (not expected or (manifest.get('cut_version') or 1) != inputs.get('cut_version', 1)
                or manifest.get('cut_mode')!='source_decisions'
                or expected!=manifest.get('cut_decisions_sha256')):
            raise ValueError('剪辑未采用本次指定的选剪清单，未发布')
        clips=manifest.get('clips')
        if not isinstance(clips,list) or not clips or any(
                not isinstance(c,dict) or c.get('placeholder') is not False or c.get('padding')!=[]
                for c in clips):
            raise ValueError('指定选剪中缺少实片或有补帧，未发布')
        fps=None
        if 'source_fps' in inputs:
            fps=frame_rate(inputs['source_fps'])
            if frame_rate(manifest.get('fps'))!=fps:
                raise ValueError('剪辑帧率与任务不符，未发布')
        if windows(clips,fps)!=inputs.get('source_windows'):
            raise ValueError('实际选用的原片或切点与任务不符，未发布')
