"""Bounded, version-fenced still samples for a completed video continuation.

Samples are evidence of selected instants only, never an audiovisual review.
"""
import hashlib
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from .engine import ENGINE


def _sha(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def review_attachment(db, path, project, segment, shot_id, codex_job_id):
    """Verify launch attestation and the same current video at review time."""
    from .engine import project_engine_dir
    from .executor import read_takes
    from .visual_attachments import manifest_digest
    job=db.execute("SELECT state,request_key FROM jobs WHERE id=? AND kind='codex'",(codex_job_id,)).fetchone()
    if not job or job['state'] not in ('running','completed'):raise ValueError('Codex 任务不可核实')
    request=job['request_key'] or ''
    event_id=request[6:].split(':retry:',1)[0] if request.startswith('local:') else ''
    event=db.execute("SELECT payload FROM events WHERE id=? AND kind='video_result'",(event_id,)).fetchone()
    if not event:raise ValueError('缺少视频结果接续')
    payload=json.loads(event['payload'])
    if (payload.get('segment_id'),payload.get('version'),payload.get('script_id'),payload.get('result'))!=(segment['id'],segment['version'],segment['script_id'],'completed'):
        raise ValueError('视频事件与当前版本不符')
    video=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(payload.get('job_id'),)).fetchone()
    if not video or (video['state'],video['segment_id'],video['shot_id'],video['segment_version'],video['script_id'])!=(
            'completed',segment['id'],shot_id,segment['version'],segment['script_id']):raise ValueError('视频任务与镜头不符')
    drafts=path/'drafts';specfile=drafts/('codex-'+codex_job_id+'.spec.json');receipt=drafts/('codex-'+codex_job_id+'.attachments.json')
    if specfile.is_symlink() or receipt.is_symlink():raise ValueError('附图凭据路径无效')
    spec=json.loads(specfile.read_text(encoding='utf-8'));attestation=json.loads(receipt.read_text(encoding='utf-8'))
    manifest=spec['visual_attachment_manifest'];digest=manifest_digest(manifest)
    if spec['job_id']!=codex_job_id or attestation['job_id']!=codex_job_id or attestation['manifest_sha256']!=digest:
        raise ValueError('附图启动凭据不匹配')
    matches=[item for item in manifest if item.get('video_job_id')==video['id'] and item.get('video_take_id')==video['engine_take']]
    if len(matches)!=1:raise ValueError('附图没有唯一对应视频')
    entry=matches[0];root=project_engine_dir({**dict(project),'path':str(path)}).resolve()
    if not root.is_relative_to(path.resolve()):raise ValueError('引擎目录不属于项目')
    shot=db.execute('SELECT engine_id FROM shots WHERE id=? AND segment_id=?',(shot_id,segment['id'])).fetchone()
    takes=[t for t in read_takes(root) if t.get('id')==video['engine_take']]
    if not shot or len(takes)!=1 or takes[0].get('shot_id')!=shot['engine_id'] or takes[0].get('status') not in ('downloaded','approved'):
        raise ValueError('引擎视频不匹配')
    take=takes[0];ref=take.get('file')
    if not isinstance(ref,str) or Path(ref).is_absolute():raise ValueError('视频文件路径无效')
    file=(root/ref).resolve()
    if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size>200*1024*1024:raise ValueError('视频文件不可用')
    sha=entry.get('video_sha256')
    if not isinstance(sha,str) or take.get('sha256')!=sha or _sha(file)!=sha:raise ValueError('视频文件已变化')
    rel=str(file.relative_to(path.resolve()))
    if not db.execute("""SELECT 1 FROM assets WHERE kind='video' AND path=? AND shot_id=? AND segment_id=?
                         AND segment_version=? AND script_id=? AND state IN ('candidate','selected')""",
                      (rel,shot_id,segment['id'],segment['version'],segment['script_id'])).fetchone():
        raise ValueError('当前版本视频素材未登记')
    return {'job_id':codex_job_id,'video_job_id':video['id'],'video_take_id':video['engine_take'],
            'video_sha256':sha,'manifest_sha256':digest,'sample_sha256':entry['sha256']}


def snapshot(project, production, job_id):
    """Return a temporary contact sheet and its source identifiers, or raise.

    Caller must clean the returned directory using visual_attachments.cleanup.
    """
    from .executor import read_takes
    root=Path(project['path']).resolve();production=Path(production).resolve()
    if not production.is_relative_to(root):raise ValueError('视频引擎目录不属于项目')
    job=next((j for j in project['jobs'] if j['id']==job_id and j['kind'] in ('video','video_retake')),None)
    if not job or job['state']!='completed' or not job.get('engine_take'):raise ValueError('视频任务尚未明确完成')
    segment=next((s for s in project['segments'] if s['id']==job['segment_id']),None)
    shot=next((s for s in project['shots'] if s['id']==job['shot_id'] and s['segment_id']==job['segment_id']),None)
    if not segment or not shot or (segment['version'],segment['script_id'])!=(job['segment_version'],job['script_id']):
        raise ValueError('视频所属段落版本已变化')
    takes=[t for t in read_takes(production) if t.get('id')==job['engine_take']]
    if len(takes)!=1 or takes[0].get('status') not in ('downloaded','approved') or takes[0].get('shot_id')!=shot['engine_id']:
        raise ValueError('视频引擎结果不匹配')
    take=takes[0];ref=take.get('file')
    if not isinstance(ref,str) or Path(ref).is_absolute():raise ValueError('视频文件路径无效')
    source=(production/ref).resolve()
    if not source.is_relative_to(production) or not source.is_file() or source.stat().st_size>200*1024*1024:
        raise ValueError('视频文件缺失或过大')
    expected=take.get('sha256')
    if not isinstance(expected,str) or len(expected)!=64 or _sha(source)!=expected:raise ValueError('视频文件摘要不匹配')
    relative=str(source.relative_to(root))
    if not any(a['kind']=='video' and a['path']==relative and a['shot_id']==shot['id'] and
               a['segment_id']==segment['id'] and a['segment_version']==segment['version'] and
               a['script_id']==segment['script_id'] and a['state'] in ('candidate','selected') for a in project['assets']):
        raise ValueError('视频未登记为当前版本素材')
    def binary(name):
        local=ENGINE/'.venv/bin'/name
        return str(local) if local.is_file() else name
    probe=subprocess.run([binary('ffprobe'),'-v','error','-protocol_whitelist','file,pipe','-show_entries',
                          'format=duration:stream=codec_type','-of','json',str(source)],capture_output=True,text=True,timeout=20)
    try:
        metadata=json.loads(probe.stdout);duration=float(metadata['format']['duration'])
    except (ValueError,TypeError,KeyError):raise ValueError('无法读取视频时长') from None
    if probe.returncode or not math.isfinite(duration) or not 0.1<=duration<=120:raise ValueError('视频时长无效')
    streams=metadata.get('streams')
    audio_track=(any(s.get('codec_type')=='audio' for s in streams)
                 if isinstance(streams,list) and all(isinstance(s,dict) and isinstance(s.get('codec_type'),str) for s in streams)
                 and any(s.get('codec_type')=='video' for s in streams) else None)
    directory=Path(tempfile.mkdtemp(prefix='flow-attached-observation-'))
    try:
        output=directory/'video-samples.png'
        # Six samples at uniform spacing; the model must not infer intervening motion.
        filters=f'fps=6/{duration:.6f},scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2,tile=3x2:margin=6:padding=6:color=black'
        result=subprocess.run([binary('ffmpeg'),'-hide_banner','-loglevel','error','-protocol_whitelist','file,pipe',
                               '-i',str(source),'-vf',filters,'-frames:v','1','-y',str(output)],
                              capture_output=True,timeout=40)
        if result.returncode or not output.is_file() or output.stat().st_size>25*1024*1024:
            raise ValueError('视频抽帧失败')
        if _sha(source)!=expected:raise ValueError('抽帧期间视频已变化')
        return str(directory),str(output),{'job_id':job_id,'take_id':take['id'],'source_sha256':expected,
                                          'duration':duration,'audio_track':audio_track,'sha256':_sha(output)}
    except BaseException:
        shutil.rmtree(directory,ignore_errors=True)
        raise
