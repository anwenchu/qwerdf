"""Pre-shoot cut design and separate, read-only reports of real action matches."""
import json
from pathlib import Path

from . import action_match
from .av_media import digest, read_json
from .engine import engine_lock, project_engine_dir
from .parallel_context import image_digest, snapshot
from .store import Conflict


DESIGN_NOTICE = ('拍前设计只核对预剪、两镜分镜与已选首帧。未回片可签设计。'
                 '接动作另核前镜原片出点和后镜首帧，双边回片后的实际声画仍须审查。')


def _material(root, shot, frames):
    # Downloading or selecting a take does not change the reviewed directing instructions.
    item = {k: v for k, v in shot.items() if k != 'selected_take'}
    if item.get('first_frame'):
        item['frame_sha256'] = image_digest(root, item['first_frame'])
    selected = {}
    for aid in item.get('art_refs', []):
        frame = frames.get(aid)
        if not frame or not frame.get('selected'):
            continue
        candidates = [c for c in frame['candidates'] if c['id'] == frame['selected']]
        if (len(candidates) != 1 or candidates[0].get('status') != 'approved'
                or candidates[0]['sha256'] != image_digest(root, candidates[0]['file'])):
            raise Conflict('交接首帧已变化或未通过检查 ' + aid)
        selected[aid] = {'candidate': frame['selected'], 'sha256': candidates[0]['sha256']}
    if selected:
        item['selected_frames'] = selected
    return item


def _inspect(root, edge, by_id, frames, plan, committed, basis, evidence):
    a, b = edge['from_shot'], edge['to_shot']
    for key, shot_id in (('outgoing', a), ('incoming', b)):
        if shot_id in by_id:
            edge[key] = _material(root, by_id[shot_id][1], frames)
    if not a or not b or 'outgoing' not in edge or 'incoming' not in edge:
        edge.update(state='waiting', reason='等待相邻活动段登记真实出入镜，请先按预剪衔接')
        return
    if by_id[b][0] != by_id[a][0] + 1:
        raise Conflict('跨段出入镜缺失或与引擎片序不一致')
    out, incoming = edge['outgoing'], edge['incoming']
    if not out.get('end_state') or not incoming.get('start_state'):
        raise Conflict('请先补齐前镜结束状态和后镜起始状态')
    # An early storyboard check uses the registered paper edit. Installing the
    # real plan or selecting a frame changes the fingerprint and forces re-review.
    handoff = None
    if plan or committed:
        if not plan or not committed:
            raise Conflict('引擎制作计划与当前正式登记不一致')
        matches = [x for x in plan['handoffs'] if (x['from'], x['to']) == (a, b)]
        if len(matches) != 1:
            raise Conflict('制作计划缺少唯一的跨段交接')
        handoff = matches[0]
        edge['brief'] = plan.get('brief')
    edge['handoff'] = handoff
    fp = digest([basis, edge['left'], edge['right'], out, incoming, edge.get('brief'), handoff])
    edge['fingerprint'] = fp
    if fp in evidence:
        receipt = evidence[fp]
        edge.update(state='reviewed', reason='', event_id=receipt['id'], note=receipt['note'])
    else:
        edge.update(state='pending', reason='请总控按两镜分镜及已选首帧核对表演、视线、动作道具、光色和声桥设计，'
                    '用 boundary-review 登记拍前依据，缺原片不妨碍设计审查')


def boundaries(db, root, rows, frozen, basis, target=None, *, shot_id=None):
    """Never skip across a paused/missing segment and pair unrelated shots."""
    ids = {r['id']: [] for r in rows}
    for row in db.execute('SELECT id,segment_id,engine_id FROM shots ORDER BY position,id'):
        ids[row['segment_id']].append(row)
    if shot_id is not None and not any(r['id'] == shot_id and r['engine_id'] for r in ids.get(target, [])):
        raise Conflict('当前镜头未绑定或不属于指定段落')
    board = read_json(root / 'shots.json', optional=True).get('shots', [])
    by_id = {shot['id']: (i, shot) for i, shot in enumerate(board)}
    if len(by_id) != len(board):
        raise Conflict('镜头编号重复，无法核实相邻段落')
    frames = {f['id']: f for f in read_json(root / 'assets.json', optional=True).get('items', [])
              if f.get('kind') == 'frame'}
    plan = read_json(root / 'workflow.json', optional=True).get('plan')
    committed = db.execute("""SELECT json_extract(payload,'$.plan_sha256') FROM events WHERE
        kind='production_plan' AND state='completed' AND json_extract(payload,'$.script_id')=?
        ORDER BY rowid DESC LIMIT 1""", (frozen['script']['script_id'],)).fetchone()
    if committed and plan and digest(plan) != committed[0]:
        committed = None
    evidence = {}
    for row in db.execute("""SELECT id,payload FROM events WHERE kind='boundary_review'
                             AND state='recorded' ORDER BY rowid"""):
        entry = json.loads(row['payload'])
        evidence[entry['fingerprint']] = {'id': row['id'], 'note': entry['note']}
    cuts = frozen['timeline']
    result = []
    for i, (left, right) in enumerate(zip(rows, rows[1:])):
        a, b = left['id'], right['id']
        if target and target not in (a, b):
            continue
        if shot_id is not None:
            side = ids[a][-1] if target == a else ids[b][0]
            if side['id'] != shot_id:
                continue
        edge = {'left': a, 'right': b, 'left_position': left['position'], 'right_position': right['position'],
                'review_scope': 'design',
                'from_shot': None, 'to_shot': None, 'fingerprint': None, 'state': 'pending',
                'paper': {'outgoing': cuts[i]['shots'][-1], 'incoming': cuts[i+1]['shots'][0]}}
        result.append(edge)
        if left['paused'] or right['paused']:
            edge.update(state='paused', reason='相邻段暂停，仅参照预剪，恢复后复核')
        else:
            edge.update(from_shot=ids[a][-1]['engine_id'] if ids[a] else None,
                        to_shot=ids[b][0]['engine_id'] if ids[b] else None)
            try:
                _inspect(root, edge, by_id, frames, plan, committed[0] if committed else None, basis, evidence)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
                edge['reason'] = '无法核实跨段交接 ' + str(exc)
    return result


def _actions(db, path, root):
    """Report both within-segment and cross-segment dependencies. This grants no permissions."""
    dependencies = action_match.dependencies(root)
    if not dependencies:
        return []
    shots = {r['engine_id']: r for r in db.execute('SELECT id,segment_id,engine_id FROM shots')}
    sources = {r[0] for r in db.execute("""SELECT shot_id FROM jobs WHERE kind IN ('video','video_retake')
                                          AND state IN ('completed','failed')""")}
    records = {}
    for r in db.execute("""SELECT e.id,e.payload,j.shot_id FROM events e JOIN jobs j
            ON j.id=json_extract(e.payload,'$.job_id') WHERE e.kind='action_match' AND e.state='recorded'
            AND json_valid(e.payload)
            AND j.kind='video' AND j.state NOT IN ('failed','cancelled') ORDER BY e.rowid"""):
        records[r['shot_id']] = r
    result = []
    for to_shot, handoff in dependencies.items():
        from_shot = handoff['from']
        prev, current = shots.get(from_shot), shots.get(to_shot)
        item = {'from_shot': from_shot, 'to_shot': to_shot,
                'from_segment': prev['segment_id'] if prev else None,
                'to_segment': current['segment_id'] if current else None}
        result.append(item)
        receipt = records.get(current['id']) if current else None
        item['state'] = 'stale' if receipt else 'waiting'
        if not prev or not current:
            item['reason'] = '等待前后镜完成登记'
            continue
        if prev['id'] not in sources:
            item['reason'] = f'等待前镜 {from_shot} 的同版原片，再与 {to_shot} 首帧核对接动作'
            continue
        try:
            # The paid request paths still independently check fresh media bytes.
            key, _, _ = action_match._pair(db, Path(path), root, handoff, current['id'], fresh=False)
            if not receipt:
                item.update(state='pending', reason='待实看前镜原片出点与后镜首帧，接得上才登记 --match-note')
            elif json.loads(receipt['payload'])['pair'] == key:
                item.update(state='recorded', event_id=receipt['id'],
                            reason='已登记前镜原片出点与后镜首帧对照，双边回片另审')
            else:
                item.update(state='stale', reason='前后镜对照依据已变化，需重新核对接动作')
        except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
            item['reason'] = '等待后镜首帧' if isinstance(exc, KeyError) and exc.args == ('first_frame',) else str(exc)
    return result


def _design(db, path, project, segment_id=None, shot_id=None):
    root, rows, frozen, fingerprint = snapshot(db, path, project)
    if segment_id is not None and not any(r['id'] == segment_id for r in rows):
        raise Conflict('段落已不在当前制作清单中')
    edges = boundaries(db, root, rows, frozen, fingerprint, segment_id, shot_id=shot_id)
    blocked = next((e for e in edges if e['state'] in ('pending', 'waiting')), None)
    reason = f"第 {blocked['left_position']}、{blocked['right_position']} 段 {blocked['reason']}" if blocked else ''
    return root, {'basis': fingerprint, 'edges': edges, 'ready': not blocked, 'reason': reason}


def summary(db, path, project, segment_id=None):
    result = {'review_scope': 'design', 'design_notice': DESIGN_NOTICE, 'action_matches': []}
    try:
        root, design = _design(db, path, project, segment_id)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        return dict(result, basis=None, edges=[], ready=False, design_ready=False, reason=str(exc))
    result.update(design, design_ready=design['ready'])
    try:
        result['action_matches'] = _actions(db, path, root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RuntimeError) as exc:
        result['action_match_error'] = '无法核对接动作记录 ' + str(exc)
    by_segment = {(m['from_segment'], m['to_segment']): m for m in result['action_matches']}
    for edge in result['edges']:
        edge['action_match'] = by_segment.get((edge['left'], edge['right']))
    return result


def require(db, path, project, segment_id, shot_id=None):
    """A shot only needs its own design edges. action_match.check separately fences the receiving shot."""
    try:
        _, result = _design(db, path, project, segment_id, shot_id)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise Conflict(str(exc)) from exc
    if not result['ready']:
        raise Conflict(result['reason'])


def record(store, project_id, data):
    note = data.get('note')
    if not isinstance(note, str) or not 12 <= len(''.join(note.split())) <= 4000:
        raise ValueError('请写两镜出入状态与已选首帧的拍前设计核对依据，至少 12 字。实片对照需另审')
    path = store.path_for(project_id)
    with store.connect(path) as db:
        root = project_engine_dir(dict(db.execute('SELECT * FROM project').fetchone(), path=path))
    with engine_lock(root), store.connect(path, True) as db:
        p = db.execute('SELECT * FROM project').fetchone()
        if (p['paused'] or p['id'] != project_id or project_engine_dir(dict(p, path=path)) != root
                or read_json(root / 'workflow.json', optional=True).get('hold')
                or db.execute("""SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')
                            AND request_key GLOB 'local:parallel-*'""").fetchone()
                or store.pending_storyboard_write(db)
                or db.execute("SELECT 1 FROM events WHERE kind='production_plan' AND state='pending'").fetchone()):
            raise Conflict('项目暂停或制作输入正在变更，请重新核对跨段交接')
        result = summary(db, path, p, data.get('left'))
        edge = next((e for e in result['edges'] if (e['left'], e['right']) ==
                     (data.get('left'), data.get('right'))), None)
        if not edge:
            raise Conflict(result['reason'] if not result['basis'] else '只能审查相邻段落的正向交接')
        if not edge['fingerprint']:
            raise Conflict(edge['reason'])
        if edge['fingerprint'] != data.get('fingerprint'):
            raise Conflict('跨段审查输入已变化，请重新读取 boundary-review 并复核')
        if edge['state'] != 'reviewed':
            payload = {k: edge[k] for k in ('left', 'right', 'from_shot', 'to_shot', 'fingerprint')}
            payload.update(script_id=p['script_id'], basis=result['basis'], note=note.strip(), review_scope='design')
            eid = store.event(db, 'boundary_review', payload)
            store.touch(db)
            edge.update(state='reviewed', event_id=eid, note=payload['note'], reason='')
        return edge
