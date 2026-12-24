"""One review per actual cut. Published bytes stay independent of creative findings."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

from . import delivery, film_timeline, single_run
from .engine import ENGINE
from .visual_attachments import cleanup

REASON='预览实片需审剪'


def queue(store,db,project,job,asset,manifest):
    # The ordinary automatic handoff owns exactly one rough assembly. A
    # deliberate source edit gets a review, never another automatic edit.
    clips=manifest.get('clips')
    mode=manifest.get('cut_mode')
    if (project['paused'] or project['legacy'] or single_run.policy(db)
            or not manifest.get('verified') or not clips
            or mode not in ('rough','source_decisions')
            or any(c.get('placeholder') or not c.get('take') for c in clips)
            or db.execute("SELECT 1 FROM segments WHERE stage NOT IN ('剪辑','完成')").fetchone()
            or not db.execute("SELECT 1 FROM segments WHERE stage='剪辑'").fetchone()):
        return
    # The editor already handled the source edit in the rough-cut task.
    # A new native recut should publish without scheduling another viewing job.
    if mode=='source_decisions' and manifest.get('cut_version')==2 and not manifest.get('film_review'):
        return
    if mode=='rough' and not store.is_provisional_edit(job):return
    if mode=='rough' and not db.execute("""SELECT 1 FROM events WHERE kind='local_continuation'
            AND state='claimed' AND id=? AND json_extract(payload,'$.action')='assembly_preview'""",
            ('wait-cut-'+hashlib.sha256((project['script_id']+job['input_snapshot']).encode()).hexdigest(),)).fetchone():
        return
    identity=[project['script_id'],job['input_snapshot'],mode,
              [(c['shot'],c['take'],c['source_sha256'],c['in'],c['out']) for c in clips]]
    key='review-cut-'+hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
    if db.execute("SELECT 1 FROM events WHERE id=?",(key,)).fetchone():return
    store.event(db,'local_continuation',dict(action='review_edit',reason=REASON,script_id=job['script_id'],
        project_id=project['id'],preview_asset_id=asset['id'],cut_mode=mode,job_id=job['id'],
        film_review=manifest.get('film_review'),
        output_sha256=manifest['output_sha256'],manifest_sha256=manifest['manifest_sha256']),'pending',key)
    return True


def publication(db,project,details):
    aid=details['preview_asset_id']
    row=db.execute("""SELECT a.path,e.payload FROM assets a JOIN events e ON e.id='manifest-'||a.id
        WHERE a.id=? AND a.kind='preview' AND a.state IN ('candidate','selected')
          AND a.script_id=? AND e.kind='preview_manifest' AND e.state='recorded'""",
        (aid,project['script_id'])).fetchone()
    m=json.loads(row['payload']) if row else None
    if (not isinstance(m,dict) or not m.get('verified') or m.get('path')!=row['path']
            or m.get('asset_id')!=aid or m.get('script_id')!=project['script_id']
            or details.get('project_id')!=project['id'] or details.get('script_id')!=project['script_id']
            or any(m.get(k)!=details.get(k) for k in ('output_sha256','manifest_sha256','film_review'))
            or single_run.policy(db)):
        raise ValueError('本轮审剪的预览已变化，请按当前预览核对')
    if m.get('film_review')==1 and (not m.get('clips') or m.get('cut_mode')!=details.get('cut_mode')
            or any(not isinstance(c,dict) or not c.get('take') or c.get('placeholder') for c in m['clips'])):
        raise ValueError('本轮审剪缺少完整原片')
    return m


def check_scope(db,plan,request_key,path):
    from .scheduler import _origin
    from .store import Conflict
    for job in db.execute("SELECT id,request_key FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')"):
        event=_origin(db,job)
        if event.get('action')!='review_edit':continue
        if not plan or event.get('cut_mode')!='rough':
            raise Conflict('实片审剪仅允许从粗剪提交一次明确的原片选剪')
        aid=event['preview_asset_id']
        if request_key!='edit:'+aid+':source' or not db.execute(
                "SELECT 1 FROM assets WHERE id=? AND kind='preview' AND state IN ('candidate','selected')",(aid,)).fetchone():
            raise Conflict('当前粗剪已变化或请求编号不符，请重新核对原预览')
        if event.get('film_review')==1:
            try:
                m=publication(db,db.execute('SELECT * FROM project').fetchone(),event)
                delivery.verify_binding({'delivery':m}, delivery._file(path,m['path']))
                row=db.execute("""SELECT payload FROM events WHERE id=? AND kind='film_review'
                                  AND state IN ('recorded','unavailable')""",('film-review-'+aid,)).fetchone()
                evidence=json.loads(row[0]) if row else {}
                if (not evidence.get('images') or any(evidence.get(k)!=m[k] for k in
                        ('asset_id','script_id','output_sha256','manifest_sha256'))):
                    raise ValueError
            except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
                raise Conflict('本版预览或附图凭据不可核对，只能记录问题，不能选剪') from exc


def link(db,project,job_id):
    if not job_id:return None
    from .scheduler import _origin
    job=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
    details=_origin(db,job) if job else {}
    if details.get('action')!='review_edit':return None
    aid=details['preview_asset_id']
    publication(db,project,details)
    return dict(preview_asset_id=aid,job_id=job_id,output_sha256=details['output_sha256'])


def instants(clips,fps):
    """Six real frames per seam, including both immediate neighbours. At most 8 sheets."""
    if not clips or type(fps) not in (int,float) or not 0<fps<=240:
        raise ValueError('无法验证审剪时间轴')
    ends=[]
    for clip in clips:
        n=clip['frame_count']
        if type(n)!=int or n<1:raise ValueError('无法验证镜头帧数')
        ends.append(n+(ends[-1] if ends else 0))
    if len(ends)==1:
        return [[round(i*(ends[0]-1)/5) for i in range(6)]]
    spread=max(1,round(fps*.35))
    indexes=range(len(ends)-1) if len(ends)<=9 else [round(i*(len(ends)-2)/7) for i in range(8)]
    return [[max(ends[i-1] if i else 0,ends[i]-k-1) for k in (spread,spread//2,0)]
            +[min(ends[i+1]-1,ends[i]+k) for k in (0,spread//2,spread)] for i in indexes]


def _current_shots(project,clips):
    """A changed storyboard must not steer sampling of an older take."""
    from . import av_inputs
    from .av_media import read_json
    from .engine import project_engine_dir
    try:
        root=project_engine_dir(project)
        shots=read_json(root/'shots.json',optional=True).get('shots')
        if not isinstance(shots,list) or not shots:return {}
        native=read_json(root/'project.json').get('audio_mode')=='native'
        current=av_inputs.current(root)
        eligible={c['shot'] for c in clips if c.get('input_fingerprint')
                  and current.get(c['shot'])==c['input_fingerprint']}
        return {s['id']:dict(s,dialogue=s.get('dialogue') if native else [])
                for s in shots if isinstance(s,dict) and s.get('id') in eligible}
    except (OSError,KeyError,ValueError,TypeError,RecursionError):
        return {}


def _beat_frames(clip,shot,fps):
    """Map the source interval to local output frames, including constant-speed edits."""
    n=clip['frame_count']
    start=clip.get('in',0)
    if type(start) not in (int,float) or not 0<=start<math.inf:return
    end=clip.get('out',start+n/fps)
    if type(end) not in (int,float) or not start<end<math.inf:return
    decision=clip.get('decision')
    if not isinstance(decision,dict):decision={}
    execution=shot.get('execution')
    cues=execution.get('cues') if isinstance(execution,dict) else None
    from .dialogue_timing import project
    # An explicit editor mark replaces the planned line, even if the earlier
    # plan is still present. Do not spend scarce frames on both timelines.
    lines=(decision['lines'],'start','end') if 'lines' in decision else (shot.get('dialogue'),'at','until')
    for spans,a,b in ((decision.get('keep'),'start','end'),lines,(cues,'at','until')):
        if not isinstance(spans,list):continue
        for span in spans:
            if not isinstance(span,dict):continue
            left,right=span.get(a),span.get(b)
            projected=project(left,right,start,end,0,n)
            if not projected or left>=end or right<=start:continue
            lo,hi=max(0,projected[0]),min(n,projected[1])
            # Inside the action, then at its landing and the listener's reaction.
            yield min(n-1,int((lo+hi)/2+1e-8))
            yield min(n-1,max(0,math.ceil(hi-1e-8)-1))
            yield min(n-1,round(hi+.2*fps))


def story_instants(clips,fps,shots=None,*,callbacks=None):
    """Choose output frames, prioritising seams, opening, payoff and acting over extra context."""
    groups=instants(clips,fps)
    total=sum(c['frame_count'] for c in clips)
    points={0,total-1}
    guards=set()
    for group in groups:
        points.update(group[2:4])
        if len(clips)>1:
            # A flash at the seam may only last one frame. Stay in its own clip.
            guards.update((max(group[0],group[2]-1),min(group[-1],group[3]+1)))
    beats=set()
    story=set()
    # Use a view just inside each outer edge. Frame zero is often the
    # supplied still and says nothing about the first event in the film.
    inset=max(1,round(.35*fps))
    interiors={min(clips[0]['frame_count']-1,inset),total-min(clips[-1]['frame_count'],inset+1)}
    offset=0
    for clip in clips:
        n=clip['frame_count']
        interiors.update(offset+min(n-1,round(n*f)) for f in (1/3,1/2,2/3))
        shot=(shots or {}).get(clip.get('shot'),{})
        if not clip.get('placeholder') and not clip.get('padding'):
            beats.update(offset+i for i in _beat_frames(clip,shot,fps))
            for _,_,window in film_timeline.reveal_windows(clip,shot,n/fps):
                if window is None:
                    story.add(offset+n//2)
                    continue
                # See the setup, action, landing and response. The independent
                # viewer receives only the same anonymous images and timestamps.
                a,b=window
                frames=(round((a-.2)*fps),int((a+b)*fps/2),math.ceil(b*fps-1e-8)-1,round((b+.2)*fps))
                story.update(offset+max(0,min(n-1,i)) for i in frames)
        offset+=n
    # Keep the two moments together. Reserve seams and the main arc first.
    paired=set()
    for pair in callbacks or ():
        if pair and pair['setup']['window'] and pair['payoff']['window']:
            frames={min(total-1,int(sum(pair[role]['window'])*fps/2))
                    for role in ('setup','payoff')}
            if len(points | story | paired | frames)<=48:
                paired.update(frames)
    for pool in (story,paired,beats,guards,interiors,{i for g in groups for i in g}):
        remaining=48-len(points)
        if not remaining:break
        candidates=sorted(pool-points)
        if pool is interiors:
            # Reserve adjacent frames for a real seam or marked beat.
            candidates=[x for x in candidates if all(abs(x-y)>.1*fps for y in points)]
        if len(candidates)>remaining:
            # Spread scarce slots across the film, retaining a final reaction even with one slot.
            if remaining==1:
                candidates=candidates[-1:]
            else:
                step=(len(candidates)-1)/(remaining-1)
                candidates=[candidates[round(i*step)] for i in range(remaining)]
        points.update(candidates)
    return sorted(points)


def attach(project,details,task):
    """One local decoding pass; image evidence never qualifies as real-time audio."""
    from .delivery import _file
    from .av_media import sha
    asset=next((a for a in project['assets'] if a['id']==details['preview_asset_id']
                and a['state'] in ('candidate','selected') and a['kind']=='preview'),None)
    if not asset:raise ValueError('预览不再有效')
    movie=_file(Path(project['path']),asset['path'])
    binding={k:details[k] for k in ('output_sha256','manifest_sha256')}
    delivery.verify_binding({'delivery':binding},movie)
    manifest=json.loads(movie.with_suffix('.json').read_bytes())
    fps=manifest['fps']
    clips=manifest['clips']
    shots=_current_shots(project,clips)
    callbacks=film_timeline.callback_windows(manifest.get('callback_plan',[]),clips,fps,shots)
    points=story_instants(clips,fps,shots,callbacks=callbacks)
    ffmpeg=ENGINE/'.venv/bin/ffmpeg'
    folder=Path(tempfile.mkdtemp(prefix='flow-attached-observation-'))
    try:
        vf="select='"+'+'.join(f'eq(n,{n})' for n in points)+"',scale=300:432:force_original_aspect_ratio=decrease,pad=300:432:(ow-iw)/2:(oh-ih)/2,tile=3x2:padding=4"
        subprocess.run([str(ffmpeg) if ffmpeg.is_file() else os.environ.get('FFMPEG_BIN','ffmpeg'),
            '-v','error','-protocol_whitelist','file,pipe','-i',str(movie),'-an','-vf',vf,'-fps_mode','passthrough',
            '-frames:v',str((len(points)+5)//6),str(folder/'cut-%02d.png')],
            capture_output=True,timeout=60,check=True)
        delivery.verify_binding({'delivery':binding},movie)
        sheets=sorted(folder.glob('cut-*.png'))
        if len(sheets)!=(len(points)+5)//6:raise ValueError('剪点抽帧不完整')
        images=[dict(path=str(f),sha256=sha(f),preview_asset_id=asset['id'],**binding) for f in sheets]
        task.images.extend(str(f) for f in sheets)
        task.directories.append(str(folder))
        task.manifest.extend(images)
        task.requires_review_images=True
        task.prompt+='附图逐行从左到右，成片时间（秒）为 '+str([round(v/fps,3) for v in points])+'。最后不足六格留黑。先核开场、接切、动作落点、听者反应与收尾。排演与选剪时间仅辅助定位，抽样不能证明连续动作、实听或口型。长片仅选部分切点，画面未覆盖的内容保留待核。'
        return dict(times=[round(v/fps,3) for v in points],duration=sum(c['frame_count'] for c in clips)/fps,
                    clips=clips,fps=fps,shots=shots,movie=movie,callbacks=callbacks,
                    score_status=manifest.get('score_status'),
                    music_plan=manifest.get('music_plan'),bridge_plan=manifest.get('bridge_plan'))
    except BaseException:
        cleanup(folder)
        raise
