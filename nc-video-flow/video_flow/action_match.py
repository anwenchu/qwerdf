"""Match an interrupted action against the real preceding take before a first shoot."""
import json
from pathlib import Path
import subprocess
import tempfile

from .av_media import digest, read_json, sha
from .engine import ENGINE, project_engine_dir
from .store import Conflict
from . import visual_attachments
from .take_choice import prefer_matching


def dependencies(root):
    """Unclassified continuous cuts in new films default to checking the action."""
    modern = read_json(root/'project.json', optional=True).get('film_review') == 1
    plan = read_json(root/'workflow.json', optional=True).get('plan') or {}
    result = {}
    for edge in plan.get('handoffs') or []:
        # Explicit action continuity also applies to a location/time change
        # (e.g. cutting at the bottom of a bow). Never infer it from a cut type alone.
        props = str(edge.get('action_props', '')).lstrip()
        explicit = props.startswith(('接动作','接動作'))
        independent = props.startswith(('独立起势','獨立起勢'))
        if explicit or (modern and edge.get('type')=='continuous' and not independent):
            if edge['to'] in result:
                raise ValueError('接动作前镜不唯一')
            result[edge['to']] = edge
    return result


def _media(root, ref, limit):
    if not isinstance(ref, str) or Path(ref).is_absolute():
        raise ValueError('素材路径无效')
    file = (root/ref).resolve()
    if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size > limit*1024*1024:
        raise ValueError('素材缺失或过大')
    return file


def _pair(db, path, root, edge, shot_id, *, fresh=True):
    """Bind both sides, including cut points, to current registered assets."""
    ordered = db.execute("""SELECT h.id,h.engine_id,s.version,s.script_id,s.id AS segment
        FROM shots h JOIN segments s ON h.segment_id=s.id ORDER BY s.position,h.position,h.id""").fetchall()
    index = next((i for i, r in enumerate(ordered) if r['id']==shot_id), None)
    if not index or (ordered[index-1]['engine_id'], ordered[index]['engine_id']) != (edge['from'], edge['to']):
        raise ValueError('接动作与当前镜头顺序不符')
    prev, current = ordered[index-1:index+1]
    shots = [s for s in read_json(root/'shots.json')['shots'] if s['id'] in (edge['from'], edge['to'])]
    if [s['id'] for s in shots] != [edge['from'], edge['to']]:
        raise ValueError('前后镜分镜不匹配')
    before, after = shots
    jobs = db.execute("""SELECT j.id,j.engine_take,j.segment_version,a.path,a.id AS asset,a.state FROM jobs j JOIN assets a
        ON j.shot_id=a.shot_id AND j.segment_id=a.segment_id AND j.script_id=a.script_id
        AND j.segment_version=a.segment_version
        WHERE j.shot_id=? AND j.script_id=? AND j.state='completed' AND j.kind IN ('video','video_retake')
        AND a.kind='video' AND a.state IN ('selected','candidate')
        AND coalesce(a.effective_version,a.segment_version)=?""",
        (prev['id'],prev['script_id'],prev['version'])).fetchall()
    if not jobs:
        if db.execute("""SELECT 1 FROM jobs WHERE shot_id=? AND script_id=? AND segment_version=?
            AND state='failed' AND kind IN ('video','video_retake')""",
            (prev['id'],prev['script_id'],prev['version'])).fetchone():
            raise ValueError('前镜 '+edge['from']+' 已失败，无原片可接，记录缺口且不重发')
        raise ValueError('等待前镜 '+edge['from']+' 的同版原片')
    if db.execute("""SELECT 1 FROM jobs WHERE shot_id=? AND kind IN ('video','video_retake')
        AND state IN ('queued','submitting','submitted','running','unknown')""",(prev['id'],)).fetchone():
        raise ValueError('前镜仍有未决视频')
    takes = read_json(root/'tasks.json')['takes']
    pairs = [(j,t) for j in jobs for t in takes if t.get('shot_id')==edge['from']
             and t.get('id')==j['engine_take'] and t.get('status') in ('downloaded','approved')
             and (root/t['file']).resolve()==(path/j['path']).resolve()]
    if any(j['state']=='selected' for j in jobs):
        pairs=[(j,t) for j,t in pairs if j['state']=='selected']
    pairs=prefer_matching(pairs,dict(db.execute('SELECT video_model,video_resolution FROM project').fetchone()),
                          engine_take=before.get('selected_take'))
    if len(pairs)!=1:
        raise ValueError('前镜原片不唯一或与登记不符，请先核对选片')
    job, take = pairs[0]
    movie = _media(root, take['file'], 200)
    frame = _media(root, after['first_frame'], 25)
    from .retake import _cached_hash, _stamp
    actual = sha(movie) if fresh else _cached_hash(movie,_stamp(movie))
    if actual!=take.get('sha256'):
        raise ValueError('前镜原片已变化')
    receipt=db.execute("""SELECT payload FROM events WHERE id=? AND kind='video_download_verified'
                          AND state='recorded'""",('video-download-'+job['id'],)).fetchone()
    proof=json.loads(receipt[0]) if receipt else {}
    expected=dict(job_id=job['id'],asset_id=job['asset'],engine_take=take['id'],sha256=take['sha256'],
                  path=job['path'],shot_key=prev['id'],shot_id=prev['engine_id'],segment_id=prev['segment'],
                  segment_version=job['segment_version'],script_id=prev['script_id'])
    if any(proof.get(k)!=v for k,v in expected.items()):
        raise ValueError('前镜已登记的下载签收与原片不符')
    edit = before.get('edit') or {}
    out = edit.get('out',before.get('seconds'))
    if type(out) not in (int,float) or not 0 < out <= 120:
        raise ValueError('前镜剪出时码无效')
    # Advancing the upstream segment to editing preserves its effective asset.
    from .parallel_context import image_digest
    key = dict(previous=dict(prev,version=job['segment_version']),current=dict(current),plan=digest([edge,before,after]),
               job=job['id'],asset=job['asset'],take=take['id'],out=out,
               video_sha256=take['sha256'],frame_sha256=sha(frame) if fresh else image_digest(root,after['first_frame']))
    return key, movie, frame


def _tail(movie, out, output):
    """Three adjacent frames ending immediately before the exclusive source out."""
    binary=ENGINE/'.venv/bin/ffmpeg'
    from bisect import bisect_left
    from .video_frames import frame_times
    times=frame_times(movie)
    last=bisect_left(times,out)
    if last<3 or out-times[last-1]>.12 or max(times[last-1]-times[last-2],times[last-2]-times[last-3])>.12:
        raise ValueError('出点附近缺连续原片帧')
    vf=(f'trim=start_frame={last-3}:end_frame={last},'
        'scale=432:768:force_original_aspect_ratio=decrease,pad=432:768:(ow-iw)/2:(oh-ih)/2,'
        'tile=3x1:padding=4')
    subprocess.run([str(binary) if binary.is_file() else 'ffmpeg','-nostdin','-v','error',
                    '-protocol_whitelist','file,pipe','-f','mov','-i',str(movie),'-an','-vf',vf,
                    '-frames:v','1',str(output)],capture_output=True,check=True,timeout=30)
    return sha(output)


def attach(store, project, task, focus, *, repair=None):
    """Supply comparisons only to the ordinary production turn. Never start a job."""
    if not project.get('shots') or not project.get('path'):return
    path=Path(project['path']).resolve()
    try:
        root=project_engine_dir(project)
        needs=dependencies(root)
    except (ValueError,OSError,TypeError,AttributeError,KeyError):
        task.prompt+='\n接动作计划不可读，核对计划前不得首拍。'
        return
    if not needs:return
    targets={s['id'] for s in focus if s.get('target')}
    active={s['id'] for s in project['segments']
            if not s.get('paused') and s['stage']=='视频' and s.get('status')!='blocked'}
    attempted={j['shot_id'] for j in project['jobs'] if j['kind'] in ('video','video_retake')
               and j['state']!='cancelled' and j.get('acceptance')!='not_accepted'
               and not (j['id']==repair and j['state']=='queued')}
    for shot in project['shots']:
        edge=needs.get(shot['engine_id'])
        if (not edge or shot['id'] in attempted or shot['segment_id'] not in active
                or targets and shot['segment_id'] not in targets):
            continue
        if len(task.images)>6:
            task.prompt+='\n本轮附图已满，未附对照的接动作镜留到下轮。'
            break
        directory=None
        label=f"{edge['from']} → {edge['to']}"
        try:
            with store.connect(path) as db:
                db.execute('BEGIN')
                key,movie,frame=_pair(db,path,root,edge,shot['id'])
            item=dict(image_path=str(frame.relative_to(path)),sha256=key['frame_sha256'])
            directory,images=visual_attachments.snapshot_inputs(path,[item],lambda:True)
            tail=Path(directory)/'out.png'
            checksum=_tail(movie,key['out'],tail)
            if sha(movie)!=key['video_sha256']:raise ValueError('抽帧时原片变化')
            task.directories.append(directory)
            task.images.extend([str(tail),images[0]])
            for role,file,signature in [('out',str(tail),checksum),('first',images[0],key['frame_sha256'])]:
                task.manifest.append(dict(path=file,sha256=signature,match=digest(key),role=role,
                                          asset_id=None,observation_id=None))
            task.prompt+=(f"\n接动作 {label}，图 {len(task.images)-1} 为前镜原片 {key['out']} 秒剪出前末三帧（从左到右），"
                          f"图 {len(task.images)} 为后镜首帧。核对握持、接触位置、运动方向、视线与受力反馈。"
                          "实际能接才在该镜 job 命令加 --match-note '逐项写实见位置和如何接上'。非零剪入另核起势到入点。"
                          "错位或看不清禁止登记，记录具体缺口，优先修复未拍镜，不重发前镜。")
        except (ValueError,OSError,TypeError,AttributeError,KeyError,RuntimeError,subprocess.SubprocessError) as exc:
            visual_attachments.cleanup(directory)
            reason=str(exc) if isinstance(exc,ValueError) else '对照素材不可核实'
            task.prompt+=f'\n接动作 {label} 不可提交，{reason}。'


def _receipt(db, job_id):
    return db.execute("""SELECT id,payload FROM events WHERE kind='action_match' AND state='recorded'
                         AND json_valid(payload) AND json_extract(payload,'$.job_id')=?""",(job_id,)).fetchone()


def check(db, path, project, shot_id, *, request=None, job_id=None):
    """Fence job creation, queued submission and final handoff with the same pairing."""
    try:
        root=project_engine_dir(dict(project,path=str(path)))
        shot=db.execute('SELECT engine_id FROM shots WHERE id=?',(shot_id,)).fetchone()
        edge=dependencies(root).get(shot['engine_id'])
        if job_id:
            receipt=_receipt(db,job_id)
            if not edge and not receipt:return
            if not edge or not receipt:raise ValueError('接动作要求已变化或无对照记录')
        elif not edge:
            if request.get('match_note'):raise ValueError('当前镜不需要接动作凭据')
            return
        key,_,_=_pair(db,path,root,edge,shot_id)
        if job_id:
            if json.loads(receipt['payload'])['pair']!=key:raise ValueError('核对后前后镜已变化')
            return
        if request.get('retry_of'):
            # A confirmed retry of a provably unsent request can keep the exact same comparison.
            previous=_receipt(db,request['retry_of'])
            if previous:
                original=json.loads(previous['payload'])
                if original.get('pair')==key:
                    return {k:original[k] for k in ('pair','worker','manifest_sha256','note')}
            # Only the user's existing retry path may reserve this job. The
            # submission fence still demands a fresh attested comparison.
            return None
        note=request.get('match_note')
        from .av_evidence import _observation
        if not _observation(note) or len(note)>1500:
            raise ValueError('需要本轮出点与首帧的具体对照记录 --match-note')
        workers=db.execute("SELECT id FROM jobs WHERE kind='codex' AND state='running' AND script_id=?",
                           (project['script_id'],)).fetchall()
        if len(workers)!=1:raise ValueError('缺少同版制作任务')
        worker=workers[0]['id']
        manifest,signature=visual_attachments.launched_manifest(path,worker)
        images=[i for i in manifest if i.get('match')==digest(key)]
        if [i.get('role') for i in images]!=['out','first'] or images[1]['sha256']!=key['frame_sha256']:
            raise ValueError('本轮未附当前两镜对照')
        return dict(pair=key,worker=worker,manifest_sha256=signature,note=note.strip())
    except (ValueError,OSError,TypeError,AttributeError,KeyError,RuntimeError) as exc:
        raise Conflict('接动作核对未完成，未提交。'+str(exc)) from exc


def refresh(store, db, path, project, job, note):
    """Only an explicitly unsent queue entry can be rebound during diagnosis."""
    if (job['kind']!='video' or job['state']!='queued' or job['engine_take'] or job['remote_id']
            or job['acceptance']=='accepted' or db.execute("""SELECT 1 FROM events WHERE id=?
            OR (kind='video_submitting' AND state!='superseded' AND json_valid(payload) AND json_extract(payload,'$.job_id')=?)""",
            ('video-authorization-'+job['id'],job['id'])).fetchone()):
        raise Conflict('不能为可能已提交的视频补接动作凭据')
    if not db.execute("""SELECT 1 FROM segments WHERE id=? AND script_id=? AND version=? AND stage='视频'""",
                      (job['segment_id'],job['script_id'],job['segment_version'])).fetchone():
        raise Conflict('排队任务版本已变化')
    record=check(db,path,project,job['shot_id'],request={'match_note':note})
    if not record:raise Conflict('本镜无接动作凭据，不能补录')
    old=_receipt(db,job['id'])
    if old:
        db.execute("UPDATE events SET state='superseded' WHERE id=?",(old['id'],))
    store.event(db,'action_match',dict(job_id=job['id'],**record))
