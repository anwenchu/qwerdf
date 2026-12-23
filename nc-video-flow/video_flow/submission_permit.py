"""A private, task-scoped handoff. No other job or run consumes its file."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import secrets
import stat

from .store import Conflict

DIRECTORY = '.video-flow-permits'
LEGACY = '.video-flow-submit-permit'


def _directory(root, create):
    directory = root / DIRECTORY
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir() or directory.resolve()!=directory:
        raise Conflict('视频许可目录无效，未提交')
    return directory


def _key(manifest):
    fields = [manifest['issuer']['instance_id'], manifest['project_id'], manifest['run_id'], manifest['job_id']]
    if not all(isinstance(item,str) and item for item in fields):
        raise Conflict('缺少工作台实例、运行或视频任务编号')
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def file_for(root, key):
    if not isinstance(key,str) or not re.fullmatch('[0-9a-f]{64}',key):
        raise Conflict('缺少本地工作流的一次性视频提交许可')
    return _directory(root,False)/(key+'.json')


def _read(file):
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>65536:
        raise Conflict('视频许可文件无效')
    value = json.loads(file.read_text(encoding='utf-8'))
    if not isinstance(value,dict):
        raise Conflict('视频许可格式无效')
    return value


@contextmanager
def issue(root, manifest, env):
    _directory(root, True)
    key = _key(manifest)
    path = file_for(root,key)
    token = secrets.token_hex(32)
    permit = {k:manifest[k] for k in ('job_id','shot_id','retake','issue_key')}
    permit.update(token=token,authorization=manifest)
    fd = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            json.dump(permit,out)
        env.update(VIDEO_FLOW_SUBMISSION_TOKEN=token, VIDEO_FLOW_PERMIT_ID=key)
        yield
    finally:
        try:
            if _read(path).get('token')==token:
                path.unlink()
        except (OSError,ValueError,TypeError):
            pass


def consume(root):
    key = os.environ.get('VIDEO_FLOW_PERMIT_ID')
    path = file_for(root,key)
    permit = _read(path)
    token = os.environ.get('VIDEO_FLOW_SUBMISSION_TOKEN','')
    if not token or not hmac.compare_digest(token,permit.get('token','')):
        raise Conflict('缺少本地工作流的一次性视频提交许可')
    path.unlink()
    if key != _key(permit['authorization']):
        raise Conflict('视频许可与工作台实例、运行或任务不符')
    return permit


def quarantine_legacy(store, project, root):
    """Only a verified prior owner, unconsumed permit and no engine trace may be isolated."""
    from .payment import _issuer, _check_job, _record, _records, digest
    from .engine import engine_lock
    path = root/LEGACY
    if not path.is_file() or path.is_symlink():
        return False
    try:
        parent=store.path_for(project['id'])
        current=_issuer(parent,project['id'])
        if current!=getattr(store,'service_identity',None) or current.get('pid')!=os.getpid():
            return False
        with engine_lock(root),store.connect(parent) as db:
            permit=_read(path)
            job=db.execute("SELECT * FROM jobs WHERE id=? AND state='unknown'",(permit['job_id'],)).fetchone()
            if not job or job['engine_take'] or job['remote_id'] or job['acceptance']!='unknown':
                return False
            saved=_record(db,job['id'])
            _check_job(db,job,saved)
            owner=saved['issuer']
            if (owner['instance_id']==current['instance_id'] or not re.fullmatch('[0-9a-f]{32}',owner['instance_id'])
                    or not re.fullmatch('[0-9a-f]{64}',permit['token']) or permit.get('authorization')!=saved
                    or any(permit[k]!=saved[k] for k in ('job_id','shot_id','retake','issue_key'))):
                return False
            entries=_records(root,'tasks.json','takes')
            if (root/'charges.json').exists() or (root/'charges.json').is_symlink():
                entries+=_records(root,'charges.json','entries')
            if any(r.get('managed_job_id')==job['id'] or r.get('request_sha256')==digest(saved) for r in entries):
                return False
            dest=_directory(root,True)/('quarantine-'+_key(saved)+'.json')
            if dest.exists() or dest.is_symlink():
                return False
            path.rename(dest)
            return True
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        # Isolation is optional. An unverifiable legacy file cannot block fresh grants.
        return False
