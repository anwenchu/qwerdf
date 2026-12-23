"""Chapter boundaries are offsets in the confirmed script, never a second timeline."""
from bisect import bisect_right
from collections import defaultdict
import re

_HEADING = re.compile(
    r'^[ \t]*(?:#{1,6}[ \t]*)?(?:第[ \t]*[0-9０-９一二三四五六七八九十百千万两零〇]+[ \t]*章|chapter[ \t]+[0-9]+)'
    r'(?:[ \t　:：、·—.-]+(?P<title>[^\r\n]*))?\r?$', re.I | re.M)


def split_chapters(source):
    headings = list(_HEADING.finditer(source))
    if len(headings) < 2:
        return []
    bounds = [0, *(h.start() for h in headings[1:]), len(source)]
    return [dict(chapter=i+1, chapter_title=(h['title'] or '').strip(),
                 start=bounds[i], end=bounds[i+1], text=source[bounds[i]:bounds[i+1]])
            for i, h in enumerate(headings)]


def outlines(source):
    return [{k:v for k,v in ch.items() if k!='text'} for ch in split_chapters(source)]


def paragraph_starts(source, starts, cuts):
    """Group the heading and following action even when separated by blank lines."""
    for heading in _HEADING.finditer(source):
        body = re.compile(r'\S').search(source, heading.end())
        if body:
            starts.discard(body.start())
    return sorted(starts.union(cuts, [0]))


def require_span(chapters, start, end):
    if chapters:
        chapter = chapters[bisect_right([c['start'] for c in chapters], start)-1]
        if end > chapter['end']:
            raise ValueError('一个段落不能跨章，请在下一章标题前切段，镜头按全片连续编号')
        return chapter


def annotate(db, segments, records=None):
    """Project the bound version, including during revision or partial registration."""
    from .production_script import segment_records
    if not segments:
        return
    if records is None:
        records = segment_records(db,segments)
    versions = {}
    for row in segments:
        item = records.get(row['id']) or {}
        if type(item.get('start')) is not int:
            continue
        key = row['script_id']
        if key not in versions:
            source = db.execute('SELECT content FROM scripts WHERE id=?',(key,)).fetchone()
            versions[key] = outlines(source[0]) if source else []
        if versions[key]:
            chapter = next(c for c in reversed(versions[key]) if c['start'] <= item['start'])
            row.update(chapter=chapter['chapter'], chapter_title=chapter['chapter_title'])


def interleave(rows):
    """Within each chapter keep film order. Only change work priority, never edit order."""
    groups = defaultdict(int)
    def priority(row):
        key = row.get('chapter',1)
        groups[key] += 1
        return groups[key], key
    return sorted(rows, key=priority)


GUIDE = """多章共用一条时间线。按 production-script 的 chapters 原文区间切段，每章可多段，标题随该章首段。段号、节拍、镜号和时码全片连续。各章建议只供参考，由你统一合并，只有你写项目。
先定全片悬念、人物关系、情绪弧线，锁定同一角色 ID、声线、脸部参考、场景和道具。换装或时间跳跃写明依据。不能逐章重建演员。跨章出镜人物的每张首帧 references 须直接包含其统一角色主参考 ID，变体另加。把上一章末镜与下一章首镜纳入同一 handoffs，核对视线、走位、左右手、物件、光线与声桥。continuous 的 action_props 以“接动作”或“独立起势”开头，动作未完必须接真实尾帧。
只在本轮授权范围内按章轮流推进可做段。独立镜头逐个登记提交即可并行在途，一章等待时先做其他可做章。接动作的后镜须等前镜原片并核对，不能为抢跑改成独立。每轮最多交接 64 个请求，跨段提交后用 waiting_provider 交接，segment_id 和 segment_version 均填 null，evidence_ids 列出各段已提交的任务 ID。仍有暂停段时暂缓整片剪辑。全部恢复并具备剪辑条件后只做一次全片剪辑，按全片段号与镜序合流，通看章界前后对白、声音与动作，缺镜预览不可当成片。"""


def prepare(task, project, job):
    if project.get('single_run') or project.get('legacy'):
        return
    source = next((s['content'] for s in project.get('scripts',())
                   if s['id']==project.get('script_id')), '')
    chapters = split_chapters(source)
    if not chapters:
        return
    task.prompt += '\n'+GUIDE+'\n'
    key = job.get('request_key') or ''
    if (project.get('segments') or not key.startswith('handoff:') or ':retry:' in key
            or job.get('script_id') != project.get('script_id')):
        return
    task.chapters = chapters
    # All directors see the same cast notes, headings and project constraints.
    common = source[:_HEADING.search(source).start()].strip()
    titles = ' / '.join(f"第{c['chapter']}章 {c['chapter_title']}" for c in chapters)
    if project.get('api_seconds'):
        from .production_prompt import clip_timing
        duration = clip_timing(project['api_seconds'], project.get('duration_mode')) + '按全片预剪连续计时，各章按戏接切，不按原片长度凑整'
    else:
        duration = f"全片 {project['duration']} 秒" if project.get('duration') else '按剧情定时长'
    task.chapter_shared = f"{project.get('name','')}，{project.get('aspect','')}，{duration}。{titles}\n{common}"


def shared_cast(db, scopes, config, board, plan):
    """Validate chapter cuts and map each shot to its recurring on-screen cast."""
    from .store import Conflict
    chapters = {s['id']:s['chapter'] for s in scopes}
    ordered = db.execute("""SELECT h.segment_id,h.engine_id FROM shots h JOIN segments s
        ON h.segment_id=s.id ORDER BY s.position,h.position,h.id""").fetchall()
    shots = board['shots']
    if ({row['segment_id'] for row in ordered} != set(chapters)
            or [row['engine_id'] for row in ordered] != [s['id'] for s in shots]):
        raise Conflict('多章制作计划需要先按全片顺序登记各段分镜')
    cast = {actor['id']:actor for actor in config.get('characters',[])}
    edges = {(edge.get('from'),edge.get('to')):edge for edge in plan.get('handoffs',[]) if isinstance(edge,dict)}
    appears = defaultdict(set)
    names = {}
    previous = None
    for row, shot in zip(ordered,shots):
        chapter = chapters[row['segment_id']]
        for cid in shot.get('characters',[]):
            actor = cast.get(cid,{})
            name = str(actor.get('name') or '').strip().casefold()
            if not name or not str(actor.get('voice') or '').strip():
                raise Conflict(f'{cid} 缺少全片统一的人物名称或声线')
            if names.setdefault(name,cid)!=cid:
                raise Conflict(f'{name} 有多个人物 ID，请统一角色或明确区分同名人物')
            appears[cid].add(chapter)
        if previous and previous[0]!=chapter:
            edge = edges.get((previous[1],shot['id']))
            if not edge:
                raise Conflict(f"第{chapter}章首镜缺少与前章末镜的衔接")
            if edge.get('type')=='continuous' and not str(edge.get('action_props')).lstrip().startswith(('接动作','独立起势')):
                raise Conflict(f"第{chapter}章首镜请在 action_props 开头明确 接动作 或 独立起势")
        previous = chapter,shot['id']
    return {s['id']:[cid for cid in s.get('characters',[]) if len(appears[cid])>1] for s in shots}


def require_cast_refs(required, references, shot):
    from .store import Conflict
    missing = set(required).difference(references)
    if missing:
        raise Conflict(f"{shot} 首帧缺少跨章角色主参考 {', '.join(sorted(missing))}，请复用同一角色图")


def prioritize_dispatch(db, rows):
    """Keep one local writer, preferring chapters with fewer remote takes in flight."""
    if len(rows)<2:
        return rows
    segments = [dict(s) for s in db.execute('SELECT id,script_id FROM segments')]
    annotate(db,segments)
    chapters = {s['id']:s.get('chapter',1) for s in segments}
    if len(set(chapters.values()))<2:
        return rows
    active = defaultdict(int)
    queued = {}
    for job in db.execute("""SELECT id,segment_id,state FROM jobs WHERE kind='video'
            AND state IN ('queued','submitted','running')"""):
        ch = chapters.get(job['segment_id'])
        if job['state']=='queued':
            queued['video-dispatch-'+job['id']] = ch
        else:
            active[ch] += 1
    # Preserve the position of user-requested retakes and corrupt entries.
    pending = sorted((row for row in rows if row['id'] in queued),key=lambda row:active[queued[row['id']]])
    order = iter(pending)
    return [next(order) if row['id'] in queued else row for row in rows]
