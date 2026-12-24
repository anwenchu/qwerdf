"""A frame observation is evidence of viewing. Findings need a separate disposition."""
import json


def findings(db, segment, version, shot_id=None, *, decisions=None):
    """Only critical findings require answers. Retain already answered minor notes."""
    from .visual_observation import valid_checks
    rows = db.execute("""SELECT id,payload FROM events
        WHERE kind='visual_observation' AND state='completed' AND json_valid(payload)
        AND json_extract(payload,'$.segment_id')=? AND json_extract(payload,'$.script_id')=?
        AND json_extract(payload,'$.version')=? AND (? IS NULL OR json_extract(payload,'$.shot_id')=?)
        ORDER BY rowid""", (segment['id'],segment['script_id'],version,shot_id,shot_id))
    # Older versions required answers even for explicitly noncritical issues.
    # Keep those decisions verifiable without requiring them on new reviews.
    answered = [(d.get('observation_id'), d.get('check')) for d in decisions
                if isinstance(d, dict)] if isinstance(decisions, list) else []
    results = {}
    for row in rows:
        record = json.loads(row['payload'])
        if record.get('scope') == 'reference':
            continue
        checks = record.get('checks', [])
        if not valid_checks(checks):
            raise ValueError('首帧分项观察无法核实，请复查原始记录')
        for check in checks:
            if check.get('critical') is False and (row['id'],check['name']) not in answered:
                continue
            if check['status'] == 'issue' or (check['status'] == 'unknown' and check.get('critical')):
                results[row['id'],check['name']] = (record.get('sha256'),check['evidence'])
    return results


def resolution_problem(issues, digest, decisions, verdict):
    """Decisions for a previous candidate do not clear defects on the current image."""
    if decisions is None:
        decisions = []
    if not isinstance(decisions,list) or len(decisions)>len(issues):
        return '首帧异常处置需逐项对应本镜头、本版本的观察记录'
    pending = {key for key,(image,_) in issues.items() if image==digest}
    seen, notes = set(), set()
    for item in decisions:
        if (not isinstance(item,dict) or set(item)!={'observation_id','check','status','evidence'}
                or not all(isinstance(v,str) and v.strip() for v in item.values())):
            return '异常处置需提供 observation_id、check、status 和具体 evidence'
        key = item['observation_id'],item['check']
        if key not in issues or key in seen:
            return '异常处置重复或未对应本镜头当前版本的关键异常'
        seen.add(key)
        image, finding = issues[key]
        state = item['status']
        if state=='resolved':
            if not image or image==digest:
                return '同一图片不能声明已修复，请附新图复核，或说明原图复核排除依据'
        elif state in ('dismissed','pending'):
            if image!=digest:
                return '复核排除或待核记录必须对应当前附图'
            if state=='pending' and verdict=='pass':
                return '仍有待核项，不能通过首帧审查'
        else:
            return '异常处置状态仅支持 dismissed、resolved、pending'
        note = ''.join(c for c in item['evidence'].casefold() if c.isalnum())
        original = ''.join(c for c in finding.casefold() if c.isalnum())
        if (len(item['evidence'])>1000 or len(note)<8 or note==original or note in notes
                or len(set(note))<4 or note in ('已检查确认没有问题','已复核确认没有问题','已处理确认没有问题')):
            return '请逐项说明可见部位、对照细节和判断依据，不能照抄问题或重复结论'
        notes.add(note)
        pending.discard(key)
    if verdict=='pass' and pending:
        return '首帧关键异常尚未逐项复核：'+'、'.join(f'{obs}/{name}' for obs,name in sorted(pending))
    return ''


def bound_problem(db, segment, version, shot_id, digest, *, unlinked=False):
    """Recompute at stage/submit time so later observations invalidate a stale pass."""
    issues = findings(db,segment,version,shot_id)
    if not any(image==digest for image,_ in issues.values()):
        return ''
    if unlinked:
        return resolution_problem(issues,digest,None,'pass')
    review = db.execute("""SELECT id,verdict FROM reviews WHERE segment_id=? AND shot_id=?
        AND stage='首帧' AND script_id=? AND segment_version=? ORDER BY rowid DESC LIMIT 1""",
        (segment['id'],shot_id,segment['script_id'],version)).fetchone()
    if not review or review['verdict']!='pass':
        return resolution_problem(issues,digest,None,'pass')
    link = db.execute("""SELECT payload FROM events WHERE kind='review_visual_evidence' AND state='recorded'
        AND json_extract(payload,'$.review_id')=? ORDER BY rowid DESC LIMIT 1""",(review['id'],)).fetchone()
    record = json.loads(link['payload']) if link else {}
    decisions = record.get('visual_resolutions') if record.get('image_sha256')==digest else None
    if decisions:
        issues = findings(db,segment,version,shot_id,decisions=decisions)
    return resolution_problem(issues,digest,decisions,'pass')
