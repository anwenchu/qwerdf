"""Controlled edits to creative fields of an engine project configuration."""
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .child_environment import environment
from .creative_write import digest, invalidate, source, scope_versions
from .engine import ENGINE, engine_lock, project_engine_dir, python_binary, write_atomic
from .store import Conflict

ALLOWED={'style','characters','story_mode','audio_mode','bgm'}
MUSIC_EXTENSIONS = ('.wav', '.flac', '.mp3', '.m4a', '.aac', '.ogg')


def _check_music(root, fps, bgm):
    """Validate a post-only edit against the linked renderer and the locked board."""
    if bgm is None:
        return
    if (not isinstance(bgm, dict) or set(bgm) - {'file','gain','cues'}
            or not isinstance(bgm.get('file'), str) or not bgm.get('cues')):
        raise ValueError('按镜配乐需提供本地 file 和 cues，移除配乐请用 null')
    name = Path(bgm['file'])
    if (name.is_absolute() or '..' in name.parts or (root/name).resolve() != root/name
            or not (root/name).is_file() or name.suffix.lower() not in MUSIC_EXTENSIONS):
        raise ValueError('配乐需为引擎项目内的本地音频文件')
    if (root/'shots.json').is_symlink():
        raise ValueError('无法核对当前分镜')
    code = """import json, sys, music
from pathlib import Path
from timing import shot_frames
root, fps, bgm = json.load(sys.stdin)
shots = json.loads((Path(root)/'shots.json').read_text(encoding='utf-8'))['shots']
clips = [dict(shot=s['id'],frame_count=shot_frames(s,fps)) for s in shots]
music.plan(root, dict(bgm=bgm, fps=fps), clips)"""
    try:
        result = subprocess.run([python_binary(), '-B', '-c', code], cwd=ENGINE/'skills/nc-drama/scripts',
                                input=json.dumps([str(root),fps,bgm]), env=environment(),
                                capture_output=True, text=True, timeout=10)
    except (OSError,subprocess.SubprocessError) as exc:
        raise Conflict('无法核对配乐和本版剪辑时钟') from exc
    if result.returncode:
        raise ValueError('配乐校验失败，请核对本地音轨、镜号、时长、淡化和引擎 music_cues_v1')


def _audio_digest(directory, name, snapshot=None):
    """Copy only bytes of the opened regular file, never a link or a live device."""
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
            raise ValueError('配乐须为独立的非空普通文件')
        sha = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            block = os.read(fd, min(remaining, 1024 * 1024))
            if not block:
                raise Conflict('配乐文件在导入时发生变化')
            sha.update(block)
            if snapshot is not None:
                snapshot.write(block)
            remaining -= len(block)
        if os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
            raise Conflict('配乐文件在导入时发生变化')
        return sha.hexdigest()
    finally:
        os.close(fd)


def _managed_music(db, path, script_id, root, fps, bgm):
    """Import a soundtrack from the sole running coordinator without giving it engine write access."""
    source = bgm.get('file') if isinstance(bgm, dict) else None
    if not isinstance(source, str) or Path(source).parts[:1] != ('drafts',):
        _check_music(root, fps, bgm)
        return bgm
    jobs = db.execute("SELECT id,script_id,segment_id FROM jobs WHERE kind='codex' AND state='running'").fetchall()
    if len(jobs) != 1 or jobs[0]['segment_id'] is not None or jobs[0]['script_id'] != script_id:
        raise Conflict('仅当前正式剧本正在运行的总控任务可导入配乐')
    work = 'work-' + jobs[0]['id']
    name = Path(source)
    ext = name.suffix.lower()
    if (name.parent.parts != ('drafts', work) or str(name) != source or ext not in MUSIC_EXTENSIONS
            or '\\' in source or '\0' in source):
        raise ValueError('配乐须为本轮 drafts/work-任务ID/ 下的音频文件')
    # Open each component without following links. A worker can still edit its
    # draft, so validate and publish the same private snapshot under the engine lock.
    with ExitStack() as stack:
        def directory(folder, parent=None):
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        snapshot = stack.enter_context(tempfile.NamedTemporaryFile(dir=root, suffix=ext))
        try:
            current = directory(work, directory(path/'drafts'))
            sha = _audio_digest(current, name.name, snapshot)
            snapshot.flush()
        except OSError as exc:
            raise ValueError('无法读取本轮配乐，不能使用链接') from exc
        # Explicitly exclude playlists and external resources before the renderer probes the track.
        probe = ENGINE/'.venv/bin/ffprobe'
        binary = os.environ.get('FFPROBE_BIN') or (str(probe) if probe.is_file() else 'ffprobe')
        try:
            check = subprocess.run([binary, '-v', 'error', '-protocol_whitelist', 'file',
                                    '-format_whitelist', 'wav,flac,mp3,mov,aac,ogg',
                                    '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', snapshot.name],
                                   env=environment(), capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Conflict('无法读取配乐音轨') from exc
        if check.returncode or b'audio' not in check.stdout.splitlines():
            raise ValueError('本轮配乐不是可识别的本地音频')
        _check_music(root, fps, dict(bgm, file=Path(snapshot.name).name))
        output = 'score-' + sha + ext
        try:
            (root/'audio').mkdir(mode=0o700, exist_ok=True)
            destination = directory(root/'audio')
            try:
                os.link(snapshot.name, output, dst_dir_fd=destination)
            except FileExistsError:
                if _audio_digest(destination, output) != sha:
                    raise Conflict('同名配乐内容不同，保留原文件')
        except OSError as exc:
            raise ValueError('配乐目录或文件不可用，不能使用链接') from exc
        return dict(bgm, file='audio/' + output)


def apply(store, project_id, script_id, expected, changes, note, request_key, affected=None, *, clear_paused_music=False):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要项目设置文件的 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录修改原因')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if not isinstance(changes,dict) or not changes or set(changes)-ALLOWED:raise ValueError('只允许修改风格、人物、叙事／声音模式或配乐')
    if 'bgm' in changes and (len(changes)!=1 or affected is not None):
        raise ValueError('配乐需单独按全片镜序登记，不与其他设置混写')
    if clear_paused_music and changes != {'bgm': None}:
        raise ValueError('暂停时仅可单独撤下配乐')
    if 'style' in changes and (not isinstance(changes['style'],str) or not changes['style'].strip()):raise ValueError('风格不能为空')
    if 'story_mode' in changes and changes['story_mode'] not in ('dialogue','narrated','mixed'):raise ValueError('叙事模式无效')
    if 'audio_mode' in changes and changes['audio_mode'] not in ('native','external','narration'):raise ValueError('声音模式无效')
    if 'characters' in changes:
        chars=changes['characters']
        if not isinstance(chars,list) or any(not isinstance(c,dict) for c in chars):raise ValueError('人物必须为对象列表')
        ids=[c.get('id') for c in chars]
        if any(not isinstance(i,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',i) for i in ids) or len(set(ids))!=len(ids):raise ValueError('人物 ID 无效或重复')
        if any(not isinstance(c.get('name'),str) or not c['name'].strip() for c in chars):raise ValueError('每个人物需要名称')
    request={'script_id':script_id,'expected':expected,'changes':changes,'note':note.strip()}
    if clear_paused_music:
        request['clear_paused_music']=True
    if affected is not None:request['affected']=affected
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    eid='context-write-'+digest(request_key.encode());path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status);file=root/'project.json'
    def current_source(db):
        # An explicit local music removal must not wake the paid scheduler.
        if clear_paused_music:
            if not db.execute('SELECT paused FROM project').fetchone()[0]:
                raise Conflict('项目已恢复，需重新核对当前配乐')
            if db.execute("""SELECT 1 FROM jobs WHERE state IN
                          ('queued','running','submitting','submitted','unknown') LIMIT 1""").fetchone():
                raise Conflict('仍有任务未结束，暂不能撤下配乐')
            return source(db,path,script_id,allow_paused=True)
        return source(db,path,script_id)
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                payload=json.loads(existing['payload'])
                if payload.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同的创作设置')
                if existing['state']=='completed':return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
                raise Conflict('该请求尚未完成或已中止，请先核对记录')
            actual_root,_,_,project=current_source(db)
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有创作或分镜写入结果待核对')
            if file.is_symlink():raise Conflict('引擎项目设置不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected or json.loads(raw)!=project:raise Conflict('引擎项目设置已变化，请重新读取')
            applied=dict(changes)
            if 'bgm' in applied:
                if isinstance(applied['bgm'], dict) and applied['bgm'].get('cues') == '@director':
                    from .scene_direction import score_cues
                    from .av_media import read_json
                    shots = read_json(root/'shots.json')['shots']
                    applied['bgm'] = dict(applied['bgm'], cues=score_cues(shots))
                applied['bgm'] = _managed_music(db, path, script_id, root, project.get('fps'), applied['bgm'])
            if 'characters' in applied:
                old_cast=project.get('characters',[])
                if not isinstance(old_cast,list) or any(not isinstance(c,dict) or not isinstance(c.get('id'),str) for c in old_cast):raise Conflict('现有人物设置格式无效')
                old_by_id={c['id']:c for c in old_cast}
                if len(old_by_id)!=len(old_cast):raise Conflict('现有人物 ID 重复')
                updated=[]
                for item in applied['characters']:
                    entry=dict(item);old=old_by_id.get(entry['id'],{})
                    if 'reference' in entry and entry['reference']!=old.get('reference'):raise ValueError('人物参考图由美术流程管理，不能在此修改')
                    if 'reference' in old:entry['reference']=old['reference']
                    else:entry.pop('reference',None)
                    updated.append(entry)
                applied['characters']=updated
            before={key:{'exists':key in project,'value':project.get(key)} for key in applied}
            if affected is not None:scope_versions(db,affected)
            global_change=any(key in applied and applied[key]!=project.get(key) for key in ('style','story_mode','audio_mode'))
            effective=None if global_change else affected
            versions=scope_versions(db,effective)
            updated={**project,**applied};unchanged=updated==project
            after=(json.dumps(updated,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            payload={'fingerprint':fingerprint,'script_id':script_id,'before_sha256':expected,
                     'after_sha256':expected if unchanged else digest(after),'note':note.strip(),
                     'before':before,'after':applied,'target':'project.json','affected':effective,'scope_versions':versions}
            store.event(db,'creative_write',payload,'completed' if unchanged else 'pending',eid);store.touch(db)
            if unchanged:return {'id':eid,'state':'completed','sha256':expected}
        with store.connect(path,True) as db:
            _,_,_,current=current_source(db)
            if current!=project or digest(file.read_bytes())!=expected:raise Conflict('写入前引擎项目设置已变化')
            if scope_versions(db,effective)!=versions:raise Conflict('受影响段落版本已变化')
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
            if 'bgm' in applied:
                store.invalidate_previews(db)
            else:
                invalidate(store,db,project_id,effective)
            store.touch(db)
    return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
