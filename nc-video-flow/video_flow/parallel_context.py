"""Whole-film inputs that all segment workers must agree on before dispatch."""
import json
from functools import lru_cache
from pathlib import Path

from . import api_timing, duration_plan, paper_cut, production_script
from .av_media import digest, read_json, sha
from .engine import project_engine_dir
from .store import Conflict


@lru_cache(maxsize=128)
def _image_digest(file, stamp):
    # Scheduling can poll the same approved references many times per minute.
    return sha(file)


def image_digest(root, filename):
    file = root / filename
    if (not filename or Path(filename).is_absolute() or file.is_symlink()
            or not file.resolve().is_relative_to(root) or not file.is_file()):
        raise Conflict('共享参考或首帧文件缺失或路径无效')
    st = file.stat()
    return _image_digest(file, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


def _references(db, path, root, script_id, cast, *, only=None):
    """Ignore unselected alternatives and local frames. Check the last acceptance and actual bytes."""
    receipts = {}
    for row in db.execute("""SELECT payload FROM events WHERE kind='art_reference'
                             AND state='completed' ORDER BY rowid"""):
        item = json.loads(row[0])
        receipts[item['engine_asset_id']] = item
    assets = {r['id']: r['path'] for r in db.execute("""SELECT id,path FROM assets WHERE
              segment_id IS NULL AND kind='reference' AND state IN ('candidate','selected')
              AND script_id=?""", (script_id,))}
    shared = {}
    for item in read_json(root / 'assets.json', optional=True).get('items', []):
        aid = item['id']
        if item['kind'] == 'frame' or (only is not None and aid not in only):
            continue
        if aid in shared or item['kind'] not in ('character', 'portrait', 'location', 'prop'):
            raise Conflict('共享美术设定类型无效或编号重复 ' + aid)
        receipt = receipts.get(aid, {})
        candidates = [c for c in item.get('candidates', []) if c.get('id') == item.get('selected')]
        if (len(candidates) != 1 or not item.get('selected') or candidates[0].get('status') != 'approved'
                or receipt.get('script_id') != script_id or receipt.get('candidate_id') != item['selected']):
            raise Conflict('请先统一选定并接纳共享参考图 ' + aid)
        chosen = candidates[0]
        file = chosen['file']
        relative = str((root / file).relative_to(path.resolve()))
        if (receipt.get('asset_path') != relative or assets.get(receipt.get('asset_record_id')) != relative
                or receipt.get('asset_sha256') != chosen.get('sha256')
                or image_digest(root, file) != chosen['sha256']):
            raise Conflict('共享参考图与接纳记录不符 ' + aid)
        shared[aid] = {**{k: v for k, v in item.items() if k != 'candidates'},
                       'file': file, 'sha256': chosen['sha256']}
    for character in cast:
        ref = shared.get(character['id'], {})
        if not ref and not character.get('reference'):
            # A voice-only role has a shared performance and no visual reference.
            continue
        if ref.get('kind') != 'character' or ref['file'] != character.get('reference'):
            raise Conflict('请先统一绑定人物参考图 ' + character['id'])
    return shared


def _design(db, path, root, project, marker):
    script_id = project['script_id']
    if not paper_cut.creative_ready(db, root, script_id):
        raise Conflict('待完成并登记当前剧本的全片创作交接 creative.json')
    cfg = read_json(root / 'project.json')
    if project['api_seconds']:
        api_timing.validate_config(project, cfg)
    if not (cfg.get('style') or '').strip() or cfg.get('ratio') != project['aspect']:
        raise Conflict('请先统一全片画幅和视觉风格')
    creative = read_json(root / 'creative.json')
    if (creative.get('script_sha256') != marker['sha256'] or not creative.get('story')
            or [b['id'] for b in creative['beats']] != marker['required_beats']):
        raise Conflict('全片创作设计需覆盖当前制作稿的全部节拍')
    cast = cfg.get('characters', [])
    if [c['id'] for c in cast] != [c['id'] for c in creative['characters']]:
        raise Conflict('创作设计与全片角色表不一致')
    for actor, role in zip(cast, creative['characters']):
        if (not actor.get('description') or not actor.get('voice')
                or (role.get('voice') and actor['voice'] != role['voice'])):
            raise Conflict('请先统一角色造型和声线 ' + actor['id'])
    keys = ('ratio', 'width', 'height', 'fps', 'style', 'audio_mode', 'story_mode',
            'characters', 'tts', 'subtitles', 'bgm', 'api_seconds', 'duration_mode',
            'shot_design', 'dialogue_edit', 'continuous_takes', 'scene_direction', 'studio_direction')
    references = _references(db, path, root, script_id, cast)
    return {'settings': {k: cfg[k] for k in keys if k in cfg}, 'story': creative['story'],
            'roles': creative['characters'], 'beats': creative['beats'],
            'references': references, 'voice_only': [c['id'] for c in cast if c['id'] not in references]}


def require_cast(db, board, cast):
    # Text-only structure in held segments is not an instruction to create art
    # there. Recompute on every resume, before new work and before payment.
    held = {r[0] for r in db.execute("""SELECT h.engine_id FROM shots h
            JOIN segments s ON s.id=h.segment_id WHERE s.paused=1""")}
    visible = {cid for shot in board['shots'] if shot['id'] not in held for cid in shot.get('characters', [])}
    missing = visible.difference(actor['id'] for actor in cast if actor.get('reference'))
    if missing:
        raise Conflict('上镜角色需先统一接纳主参考图 ' + '、'.join(sorted(missing)))


def _snapshot(db, path, project):
    if not project['script_id'] or project['legacy'] or project['state'] == '讨论':
        raise Conflict('待确认正式剧本并同步制作稿')
    if db.execute("""SELECT 1 FROM events WHERE state IN ('pending','conflict') AND
                    (kind IN ('script_impact_pending','script_sync_pending','art_reference','art_ref_select')
                     OR (kind='creative_write' AND COALESCE(json_extract(payload, '$.target'),'creative.json')
                         IN ('creative.json','project.json'))) LIMIT 1""").fetchone():
        raise Conflict('全片剧本、创作或共享参考写入尚未核对')
    root = project_engine_dir(dict(project, path=path))
    if read_json(root / 'workflow.json', optional=True).get('hold'):
        raise Conflict('引擎暂停标记生效，请先核对全片状态')
    _, marker = production_script.verify(db, root, project['script_id'])
    board = read_json(root / 'shots.json', optional=True)
    if (board.get('script_sha256') != marker['sha256'] or board.get('required_beats') != marker['required_beats']
            or not isinstance(board.get('shots'), list)):
        raise Conflict('请总控先通过 storyboard --metadata 统一登记分镜板的制作稿摘要与全片节拍')
    scopes = production_script.manifest(db, project, marker)
    rows = db.execute('SELECT * FROM segments ORDER BY position,id').fetchall()
    plan = paper_cut.bound(db, project, rows, marker)
    if not plan:
        raise Conflict('需先登记与当前制作稿、段落及时间窗一致的全片预剪')
    allocation = duration_plan.saved(db, project, rows, plan)
    timeline = []
    for i, (scope, segment, cut) in enumerate(zip(scopes, rows, plan['segments'])):
        beats = scope['required_beats']
        if (scope.get('review_reason') or not cut.get('shots')
                or (cut['first'], cut['last']) != (beats[0], beats[-1])):
            raise Conflict(f"第 {scope['position']} 段节拍归属或预剪接点需先复核")
        # Advancing stages, pausing a sibling or changing models never rewrites this agreement.
        item = {k: v for k, v in scope.items() if k != 'version'}
        item.update(title=segment['title'], shots=cut['shots'])
        if cut.get('direction'):
            item['direction'] = cut['direction']
        if allocation:
            item['clips'] = allocation['segments'][i]['clips']
        timeline.append(item)
    script = {k: marker[k] for k in ('script_id', 'sha256', 'source_sha256', 'required_beats')}
    frozen = {'script': script, 'timeline': timeline, 'review': plan['review'],
              'shared': _design(db, path, root, project, marker)}
    require_cast(db,board,frozen['shared']['settings'].get('characters',[]))
    return root, rows, frozen, digest(frozen)


def snapshot(db, path, project):
    try:
        return _snapshot(db, Path(path), project)
    except Conflict:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise Conflict('无法核对全片制作稿、预剪和共享设定，请先补齐或修复 ' + str(exc)) from exc


def basis(db, path, project):
    return snapshot(db, path, project)[3]


def readiness(db, path, project):
    try:
        basis(db, path, project)
    except Conflict as exc:
        return False, str(exc)
    return True, ''


def context(db, path, project, segment_id):
    """Give each worker the same overview and the exact material on either side of its cut."""
    from .parallel_review import boundaries
    from .action_match import dependencies
    root, rows, frozen, fingerprint = snapshot(db, path, project)
    timeline = frozen['timeline']
    local = next((s for s in timeline if s['id'] == segment_id), None)
    if not local:
        raise Conflict('并行段落已不在当前制作清单中')
    source = db.execute('SELECT content FROM scripts WHERE id=?', (project['script_id'],)).fetchone()[0]
    shared = dict(frozen['shared'])
    beats = shared.pop('beats')
    if ('clips' not in local and shared['settings'].get('continuous_takes') == 1
            and not db.execute('SELECT 1 FROM shots WHERE segment_id=?', (segment_id,)).fetchone()):
        local = dict(local, take_list=duration_plan.take_list(project, local))
    try:
        edges = boundaries(db, root, rows, frozen, fingerprint, segment_id)
        actions = dependencies(root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise Conflict('无法核对本段相邻镜头及衔接 ' + str(exc)) from exc
    pending = [f"第 {e['left_position']}→{e['right_position']} 段 {e['reason']}" for e in edges if e['reason']]
    for edge in edges:
        if edge['right'] == segment_id and edge['to_shot'] in actions:
            pending.append(f"{edge['from_shot']} 到 {edge['to_shot']} 接动作，须另核前镜原片与本镜首帧")
    return {'basis': fingerprint, 'script': frozen['script'], 'shared': shared, 'review': frozen['review'],
            'timeline': [{k: v for k, v in s.items() if k not in ('shots', 'clips')} for s in timeline],
            'local': dict(local, source=source[local['source_start']:local['source_end']],
                          beats=[b for b in beats if b['id'] in local['required_beats']]),
            'active_positions': [s['position'] for s in rows if not s['paused'] and s['status'] != 'blocked'],
            'paused_positions': [s['position'] for s in rows if s['paused']],
            'boundaries': edges, 'pending_dependencies': pending}
