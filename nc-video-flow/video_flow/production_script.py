"""Reversible engine text and the ordered, script-derived production manifest.

Offsets are Python Unicode code-point offsets into the confirmed SQLite text,
never byte offsets or positions in the generated engine file.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

from .store import Conflict
from .chapters import outlines, paragraph_starts, require_span

BEAT = re.compile(r'\bB\d{3,}\b')

WORKER_GUIDE = """正式剧本原文与制作稿的约定（优先于旧的手工补编号说明）：
- 确认剧本后服务自动给制作稿补节拍，不改作者原文。没有编号不算阻断，不要为补编号修订或重新确认剧本。
- 段落原文用 context 的 segment_scripts.get(段落ID)，空值或缺项表示尚无有效摘录。scripts 是版本到原文的映射，通常为空，仅在尚未拆段或改稿比对时提供全文。
- 全片拆段或创作需原文时运行 production-script <项目ID> --script-id <context 顶层 script_id>。返回的 source 是该版原文，按 beats 中每拍的 source[start:end] 或 manifest 中每段的 source[source_start:source_end] 直接取文，不用正则拆制作稿。长稿按需取片段，不反复打印全稿。
- 原文无编号时，按戏剧动作检查默认分拍。若需要调整，在写该版 creative 和分镜之前用同一命令加 --starts <JSON文件> --request-key <唯一ID> 传入递增的原文字符起点数组，首项为 0。按 Python 字符下标，先核对切分后可完整还原原文。已有显式编号则沿用。creative.script_sha256 和分镜元数据使用制作稿 sha256、required_beats，不能使用 source_sha256。
- 常规 api_seconds 项目先按全稿排演和纸面分镜，用 paper-cut 建段。仅旧版目标片长或单次执行先按片序建立全部段落和时间窗，从 0 连续覆盖全稿。逐段用 segment-script 登记未加自动标记的连续原文，附 --source-start <该段原文零基起点>，保留对白、标题等全部非空内容。优先沿节拍切段；确需跨段拆同一节拍时，从后段起显式加 --shared-beat B001，每个参与段用一镜承接该节拍并按清单写 beat_part。
- 再读 production-script，manifest_error 为空后按 manifest 各段 required_beats、时间窗和相邻段推进。清单不要求其他段分镜已完成。段落原文来自它绑定的 script_id，共享制作稿来自当前正式版本。不能跨段漏拍、重复或倒序。
- beat_aliases 是已核实的旧编号到新编号映射，保留未改的分镜、首帧和视频。若某段有 review_reason，仅复核所列段的切分和衔接，回到分镜阶段后用 segment-script 重新登记原文、按当前制作稿填写共享编号并复核分镜。"""


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def beat_ids(text):
    return list(dict.fromkeys(BEAT.findall(text)))


def compile_script(source, script_id, starts=None, *, preserve=False, chaptered=True):
    """Compile by insertion only. Existing engine numbers and imported bytes survive."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError('制作稿原文不能为空')
    chapters = outlines(source) if chaptered and not preserve else []
    cuts = [c['start'] for c in chapters[1:]]
    labels = {}
    for match in BEAT.finditer(source):
        labels.setdefault(match.group(), match.start())
    generated = not labels and not preserve
    if generated:
        if starts is None:
            # One paragraph is a usable default even for a single 10 s scene.
            starts = [0] + [m.end() for m in re.finditer(r'(?:\r?\n[ \t]*){2,}(?=\S)', source)]
            if cuts:
                starts = paragraph_starts(source, set(starts), cuts)
        if (not isinstance(starts, list) or not starts or any(type(i) is not int for i in starts)
                or starts[0] != 0 or starts != sorted(set(starts)) or starts[-1] >= len(source)):
            raise ValueError('节拍起点须为从 0 开始、严格递增且在原文内的字符下标')
        if not set(cuts).issubset(starts):
            raise ValueError('每章首个节拍须从本章标题开始，首章从 0 开始')
        labels = {f'B{i:03d}': pos for i, pos in enumerate(starts, 1)}
    elif starts is not None:
        raise Conflict('保留已编号剧本及迁移项目的原有节拍，不能重新自动编号')
    # Bind any title/preamble to the first explicit beat.
    bounds = list(labels.values())
    if chapters and not generated:
        for c in chapters:
            first = next((i for i,pos in enumerate(bounds) if c['start'] <= pos < c['end']), None)
            if first is None:
                raise ValueError('多章剧本请使用全片连续节拍编号，或省略全部编号由服务分拍')
            bounds[first] = c['start']
    if bounds:
        bounds[0] = 0
    bounds.append(len(source))
    beats, chunks, inserted = [], [], 0
    for i, label in enumerate(labels):
        start, end = bounds[i:i + 2]
        piece = source[start:end]
        if not piece.strip():
            raise ValueError('节拍不可为空或仅含空白')
        # An internal boundary may split adjacent Chinese characters; isolate B
        # on both sides so the engine's word-boundary parser reads it faithfully.
        prefix = ((' ' if start and not source[start - 1].isspace() else '') + label + ' ') if generated else ''
        beats.append({'id': label, 'start': start, 'end': end, 'insert_at': start + inserted, 'prefix': prefix})
        inserted += len(prefix)
        chunks.append(prefix + piece)
    body = ''.join(chunks) if chunks else source
    suffix = '' if preserve or body.endswith('\n') else '\n'
    text = body + suffix
    if beat_ids(text) != list(labels):
        raise Conflict('节拍切分位置会改变原文中的编号，请调整切点')
    marker = {'format_version': 2, 'script_id': script_id, 'source_sha256': digest(source),
              'sha256': digest(text), 'beats': beats, 'required_beats': list(labels),
              'generated': generated, 'suffix': suffix, 'preserve': preserve}
    if chapters:
        marker['chapters'] = chapters
    return text, marker


def restore_source(text, marker):
    if digest(text) != marker['sha256']:
        raise Conflict('制作稿摘要与同步记录不一致')
    chunks, cursor = [], 0
    for beat in marker['beats']:
        index, prefix = beat['insert_at'], beat['prefix']
        if index < cursor or not text.startswith(prefix, index):
            raise Conflict('制作稿节拍位置不符')
        chunks.append(text[cursor:index])
        cursor = index + len(prefix)
    suffix = marker['suffix']
    if not text.endswith(suffix):
        raise Conflict('制作稿结尾与原文不符')
    chunks.append(text[cursor:len(text)-len(suffix)])
    source = ''.join(chunks)
    if digest(source) != marker['source_sha256']:
        raise Conflict('制作稿无法还原已确认原文')
    return source


def selected_starts(db, script_id):
    row = db.execute("SELECT payload FROM events WHERE kind='production_script_partition' AND state='recorded' "
                     "AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1", (script_id,)).fetchone()
    return json.loads(row['payload'])['starts'] if row else None


def verify(db, root, script_id, *, allow_legacy_without_marker=False):
    """Rebuild from the authoritative version, including any Codex-authored offsets."""
    row = db.execute('SELECT content,state FROM scripts WHERE id=?', (script_id,)).fetchone()
    if not row:
        raise Conflict('正式剧本版本不存在')
    source = row['content']
    file, record = root/'script.md', root/'.flow-script.json'
    if file.is_symlink() or record.is_symlink():
        raise Conflict('剧本及同步记录不能是符号链接')
    text = file.read_bytes().decode('utf-8')
    marker = json.loads(record.read_text(encoding='utf-8')) if record.exists() else None
    if marker is None and allow_legacy_without_marker and not record.exists():
        marker = {'script_id': script_id, 'sha256': digest(text)}
    if not isinstance(marker, dict) or marker.get('script_id') != script_id or marker.get('sha256') != digest(text):
        raise Conflict('引擎剧本与正式版本不一致')
    starts = selected_starts(db, script_id)
    if marker.get('format_version') == 2:
        expected_text, expected = compile_script(source, script_id, starts, preserve=row['state'] == 'imported',
                                                 chaptered='chapters' in marker)
        if text != expected_text or any(marker.get(k) != v for k,v in expected.items()):
            raise Conflict('制作稿或原文位置映射与正式版本不一致')
    elif ('format_version' in marker or starts is not None or text not in (source, source.rstrip() + '\n')):
        raise Conflict('引擎剧本内容与正式版本不一致')
    else:
        # Legacy imports and pre-upgrade projects may have an exact, unmarked script.
        _, expected = compile_script(source, script_id, preserve=True)
        expected.update(sha256=digest(text), suffix=text[len(source):])
    return text, expected


def excerpt_span(source, excerpt, start=None):
    if start is None:
        start = source.find(excerpt)
        if start >= 0 and source.find(excerpt, start + 1) >= 0:
            raise ValueError('段落原文出现多次，请提供 --source-start 指明字符位置')
    if type(start) is not int or start < 0 or not source.startswith(excerpt, start):
        raise ValueError('段落原文必须来自该段绑定的剧本版本，且起点须与原文一致')
    return start, start + len(excerpt)


def segment_records(db, segments):
    versions = {s['id']: s['script_id'] for s in segments}
    records = {}
    if not versions:
        return records
    for row in db.execute("SELECT kind,payload FROM events WHERE kind IN ('segment_script','segment_script_invalidated') ORDER BY rowid DESC"):
        payload = json.loads(row['payload'])
        sid = payload.get('segment_id')
        if sid in versions and sid not in records and versions[sid] == payload.get('script_id'):
            records[sid] = payload if row['kind'] == 'segment_script' else None
            if len(records) == len(versions):
                break  # The first matching row is authoritative, including invalidations.
    return records


def _beat_slices(text, beats, start, stop):
    """A beat is identified by its full text and the exact part in this segment.

    The saved excerpt pins the old occurrence. Ordered coverage pins the new
    one, including when the same dialogue appears twice in the script.
    """
    out={}
    for beat in beats:
        left,right=beat['start'],beat['end']
        if left>=stop or right<=start:continue
        part=text[max(left,start):min(right,stop)].strip()
        if not part:continue
        body=text[left:right]
        offset=len(text[left:max(left,start)].lstrip())
        out[beat['id']]=(digest(body.strip()),offset,len(part))
    return out


def _beat_projection(db,cache,item,current):
    script_id=item.get('beat_script_id',item['script_id'])
    if script_id not in cache:
        row=db.execute('SELECT content,state FROM scripts WHERE id=?',(script_id,)).fetchone()
        if not row:return None
        text=row['content']
        _,old=compile_script(text,script_id,selected_starts(db,script_id),preserve=row['state']=='imported')
        cache[script_id]=(text,old['beats'])
    text,beats=cache[script_id]
    try:
        a,b=excerpt_span(text,item['excerpt'],item.get('beat_start') if 'beat_script_id' in item else item.get('start'))
    except ValueError:
        return None
    before=_beat_slices(text,beats,a,b)
    if list(before.values())!=list(current.values()):return None
    return {left:right for left,right in zip(before,current) if left!=right}


def manifest(db, project, marker):
    """Compute a deterministic whole-film plan from saved ranges, never from shots."""
    segments = db.execute('SELECT * FROM segments ORDER BY position,id').fetchall()
    if not segments:
        raise Conflict('请先建立全片段落清单')
    seconds = project['api_seconds']
    if seconds is not None:
        from .api_timing import validate_segments
        try:
            total = validate_segments(seconds, segments)
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        if total != project['duration']:
            raise Conflict('全片分段与计划片长不一致')
    records = segment_records(db, segments)
    source = db.execute('SELECT content FROM scripts WHERE id=?', (project['script_id'],)).fetchone()['content']
    if marker['script_id'] != project['script_id'] or digest(source) != marker['source_sha256']:
        raise Conflict('制作稿与清单版本不一致')
    scopes, owners, cursor, elapsed = [], {}, 0, 0.0
    cache={}
    for i, segment in enumerate(segments):
        sid = segment['id']
        start, end = segment['start'], segment['end']
        if (not math.isfinite(start) or not math.isfinite(end) or start >= end
                or abs(start - elapsed) > .001):
            raise Conflict(f"第 {segment['position']} 段时间窗不连续或重叠")
        elapsed = end
        item = records.get(sid)
        if (seconds is None and sid not in records and len(segments) == 1
                and segment['script_id'] == project['script_id']):
            item = {'excerpt': source.strip()}
        if not item:
            raise Conflict(f"第 {segment['position']} 段尚未登记剧本原文")
        excerpt = item['excerpt']
        while cursor < len(source) and source[cursor].isspace():
            cursor += 1
        # Unchanged segments may be bound to an earlier revision. Match at the
        # next logical position in the new source, not a stale absolute offset.
        if (not source.startswith(excerpt, cursor) or
                (segment['script_id'] == project['script_id'] and item.get('start', cursor) != cursor)):
            raise Conflict(f"第 {segment['position']} 段原文漏拍、重复、乱序或与当前剧本不符")
        stop = cursor + len(excerpt)
        try:
            chapter = require_span(marker.get('chapters'),cursor,stop)
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        slices=_beat_slices(source,marker['beats'],cursor,stop)
        required=list(slices)
        if not required:
            raise Conflict('段落没有可核对的节拍')
        overlap = [b for b in required if b in owners]
        old=item.get('beat_script_id',segment['script_id'])!=project['script_id']
        aliases=_beat_projection(db,cache,item,slices) if old else {}
        declared=item.get('shared_beat')
        extras={'beat_aliases':aliases} if aliases else {}
        if chapter:
            extras.update(chapter=chapter['chapter'], chapter_title=chapter['chapter_title'])
        if aliases is None or overlap != ([aliases.get(declared,declared)] if declared else []):
            if not old:
                raise Conflict(f"第 {segment['position']} 段跨段拆拍未正确标记 --shared-beat，或重复引用节拍")
            extras['review_reason']=f"第 {segment['position']} 段节拍切分与旧稿不一致，需复核原文和共享节拍"
            if i and (declared or overlap):
                scopes[-1]['review_reason']=f"第 {segment['position']} 段与本段的共享节拍需重新核对"
        for label in required:
            owners.setdefault(label, []).append(i)
        scopes.append({**extras,'id':sid, 'version':segment['version'], 'script_id':segment['script_id'],
                       'position':segment['position'], 'start':start, 'end':end,
                       'source_start':cursor, 'source_end':stop, 'required_beats':required, 'shared_parts':{},
                       'previous':segments[i-1]['id'] if i else None,
                       'next':segments[i+1]['id'] if i+1 < len(segments) else None})
        cursor = stop
    if source[cursor:].strip() or list(owners) != marker['required_beats']:
        raise Conflict('全片段落未完整覆盖剧本原文与节拍')
    if abs(elapsed - project['duration']) > .001:
        raise Conflict('全片时间窗未覆盖项目目标时长')
    for label, indexes in owners.items():
        if len(indexes) > 1:
            for index, owner in enumerate(indexes, 1):
                scopes[owner]['shared_parts'][label] = {'index':index, 'count':len(indexes)}
    return scopes


def check_frozen_plan(db, mapping, scopes):
    """Only authored changes invalidate a plan. Advancing a stage increments version."""
    row = db.execute("SELECT payload FROM events WHERE kind='production_plan' AND state='completed' "
                     "AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1",
                     (mapping['script_id'],)).fetchone()
    saved = json.loads(row['payload']) if row else {}
    if 'manifest' not in saved:
        return  # Pre-upgrade plans remain subject to the live coverage checks.
    def comparable(items):
        return [{k:v for k,v in s.items() if k!='version'} for s in items]
    if (saved.get('source_sha256') != mapping['source_sha256'] or saved.get('script_sha256') != mapping['sha256']
            or comparable(saved['manifest']) != comparable(scopes)):
        raise Conflict('分段范围、时间或节拍归属发生变化，请重新登记制作计划')


def describe(store, project_id, script_id, starts=None, request_key=None):
    """Read the current contract, optionally freeze a partition before creative work."""
    from .creative_write import source
    from .engine import engine_lock, project_engine_dir
    from .synchronize import sync_scripts

    path = store.path_for(project_id)
    if starts is not None:
        root = project_engine_dir(store.get(project_id))
        if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 200:
            raise ValueError('指定节拍需要唯一请求 ID')
        eid = 'production-script-' + digest(request_key)
        with engine_lock(root), store.connect(path, True) as db:
            prior = db.execute('SELECT payload FROM events WHERE id=?', (eid,)).fetchone()
            payload = {'script_id':script_id, 'starts':starts}
            if prior:
                if json.loads(prior['payload']) != payload:
                    raise Conflict('请求 ID 已用于其他分拍')
            else:
                _, _, previous_hash, _ = source(db, path, script_id)
                row = db.execute('SELECT content,state FROM scripts WHERE id=?', (script_id,)).fetchone()
                compile_script(row['content'], script_id, starts, preserve=row['state'] == 'imported')
                from .paper_cut import current
                if current(db, script_id) or selected_starts(db, script_id) is not None or store.pending_storyboard_write(db):
                    raise Conflict('本版分拍已固定或创作写入待核对')
                for name in ('creative.json','shots.json'):
                    file = root/name
                    if file.exists() and json.loads(file.read_text(encoding='utf-8')).get('script_sha256') == previous_hash:
                        raise Conflict('本版已有创作或分镜，请沿用已绑定节拍')
                store.event(db, 'production_script_partition', payload, 'recorded', eid)
                store.event(db, 'script_sync_pending', {'script_id':script_id}, 'pending')
                store.touch(db)
        sync_scripts(store, project_id)
    with store.connect(path) as db:
        db.execute('BEGIN')
        project = db.execute('SELECT * FROM project').fetchone()
        if project['script_id'] != script_id or project['state'] == '讨论':
            raise Conflict('正式剧本版本已变化')
        root = project_engine_dir({'path':path, 'engine_dir':project['engine_dir']})
        _, marker = verify(db, root, script_id)
        # Use the verified SQLite snapshot even for legacy files with normalized endings.
        original = db.execute('SELECT content FROM scripts WHERE id=?', (script_id,)).fetchone()[0]
        try:
            scopes, error = manifest(db, project, marker), ''
        except Conflict as exc:
            scopes, error = [], str(exc)
        from .paper_cut import bound
        from .duration_plan import saved
        plan = bound(db, project, scopes, marker)
        allocation = saved(db, project, scopes, plan) if plan else None
        # A single snapshot tells the planner which proposed slots were actually
        # registered, including after an interrupted batch. No per-segment reads.
        registered = {}
        if plan:
            for row in db.execute('SELECT segment_id,position,engine_id FROM shots ORDER BY segment_id,position,id'):
                registered.setdefault(row['segment_id'], []).append(
                    dict(position=row['position'], engine_id=row['engine_id']))
        return {**marker, 'source':original, 'manifest':scopes, 'manifest_error':error,
                'registered_shots':registered,
                'paper_cut':plan, 'duration_plan':allocation and allocation['segments'],
                'project_version':project['version']}
