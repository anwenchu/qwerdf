"""Append observations for one measured signature; close only explicitly identified findings."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from uuid import uuid4

from .av_evidence import _observation, finding_id, line_conflicts, matching_line
from .engine import write_atomic


@contextmanager
def writer(folder, save):
    if not save:
        yield
        return
    folder.mkdir(parents=True,exist_ok=True)
    fd=os.open(folder/'.evidence.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def revision(folder):
    file=folder/'.evidence-revision'
    if file.is_symlink():
        raise ValueError('审片版本记录不得使用软链接')
    if not file.exists():
        return None
    if not file.is_file() or file.stat().st_size!=32:
        raise ValueError('审片版本记录无效')
    return file.read_text(encoding='ascii')


def invalidate(folder):
    # Expire every related summary before publishing evidence, including across an interrupted save.
    write_atomic(folder/'.evidence-revision',uuid4().hex)


def with_line_history(item, row):
    """Older writers retained overwritten readings in history without explicit closures."""
    if ('shot' not in item or not row or row.get('signature')!=item['signature']
            or 'line_issues' in row or not row.get('history')):
        return row
    problems={}
    for past in row['history']:
        if isinstance(past,dict) and past.get('signature')==item['signature']:
            problems.update(line_conflicts(item,past.get('lines')))
    return dict(row,line_issues=list(problems.values())) if problems else row


def _merge_lines(item, old, patch, row):
    """Preserve unanswered lines, and never erase an earlier contradiction by omission."""
    heard=old.get('lines')
    lines=list(heard) if isinstance(heard,list) else []
    opened={issue['issue_id']:issue for issue in old.get('line_issues',[])}
    opened.update(line_conflicts(item,lines))
    supplied={}
    if 'lines' in patch:
        if not isinstance(patch['lines'],list):
            raise ValueError('实听对白须为数组')
        limit=max(len(item.get('dialogue',[])),len(lines),len(patch['lines']))+1
        for position,line in enumerate(patch['lines'],1):
            index=line.get('line_index',position) if isinstance(line,dict) else position
            if type(index) is not int or not 1<=index<=limit or index in supplied:
                raise ValueError('实听对白序号无效或重复')
            if index>len(lines):
                lines.extend([None]*(index-len(lines)))
            lines[index-1]=supplied[index]=line
        row['lines']=lines
    opened.update(line_conflicts(item,lines))
    return opened,supplied


def merge(previous, patch, origin, *, save, item):
    signature=patch['signature']
    old=previous if previous and previous.get('signature')==signature else {}
    fields=('frames','audio','lines','sound','rhythm','motion','props','eyeline','space_time','sound_bridge')
    if save and not (any(patch.get(k) for k in fields) or patch.get('issues') or patch.get('resolutions')):
        raise ValueError('不能保存只有签名、没有实际观察或处理依据的审片记录')
    row={k:v for k,v in old.items() if k!='history'}
    row.update({k:v for k,v in patch.items() if k in (*fields,'signature','shot','from_shot','to_shot')})
    conflicts,supplied=_merge_lines(item,old,patch,row) if 'shot' in item else ({},{})
    opened={}
    for source in (old,patch):
        issues=source.get('issues',[])
        if not isinstance(issues,list):
            raise ValueError('审片问题须为数组')
        for finding in issues:
            if not isinstance(finding,dict) or not isinstance(finding.get('message'),str) or not finding['message'].strip():
                raise ValueError('审片问题缺少具体描述')
            opened[finding_id(signature,finding)]=finding
    closed=list(old.get('resolutions',[]))
    pending=patch.get('resolutions',[])
    if not isinstance(pending,list):
        raise ValueError('问题处理记录须为数组')
    for change in pending:
        if (not isinstance(change,dict) or not isinstance(change.get('issue_id'),str)
                or not _observation(change.get('evidence'))):
            raise ValueError('逐条解决审片问题时需要原问题编号和具体复核依据')
        key=change['issue_id']
        if key in conflicts:
            issue=conflicts[key]
            index=change.get('line_index')
            if type(index) is not int or index!=issue['line_index']:
                raise ValueError('更正实听冲突须指定原问题的对白序号 line_index')
            if issue['code']=='extra_line':
                if change.get('absent') is not True:
                    raise ValueError('确认没有计划外语音时须填写 absent 和复听依据')
                lines=list(row.get('lines') or [])
                if index<=len(lines):
                    lines[index-1]=None
                    while lines and lines[-1] is None:
                        lines.pop()
                row['lines']=lines
            elif not matching_line(item,index,supplied.get(index)):
                raise ValueError('须同时补录该句的实听原话、说话人、声源和有效时码')
            closed.append(dict(issue_id=key,line_index=index,evidence=change['evidence'],finding=conflicts.pop(key)))
            continue
        if key not in opened:
            if any(key==item['issue_id'] and change['evidence']==item['evidence'] for item in closed):
                continue
            raise ValueError('当前版本没有该未解决的审片问题')
        closed.append(dict(issue_id=key,evidence=change['evidence'],finding=opened.pop(key)))
    row.update(issues=list(opened.values()),resolutions=closed,recorded_origin=origin)
    if conflicts or 'line_issues' in row:
        row['line_issues']=list(conflicts.values())
    history=list(old.get('history',[]))
    if old and row!={k:v for k,v in old.items() if k!='history'}:
        history.append({k:v for k,v in old.items() if k!='history'})
    if history:
        row['history']=history
    return row
