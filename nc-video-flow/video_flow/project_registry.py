"""Resolve a project ID only when it identifies exactly one local database."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from contextlib import closing
from functools import lru_cache


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns


@lru_cache(maxsize=512)
def _identity(file, db_stamp, wal_stamp, *, include_scope=False):
    # Project identity is immutable. A replacement DB or an external WAL write
    # invalidates this entry, including a Finder copy with the original ID.
    def read(flags):
        with closing(sqlite3.connect(file.as_uri()+flags, uri=True, timeout=0.02)) as con:
            con.execute('BEGIN')
            ids = con.execute('SELECT id FROM project LIMIT 2').fetchall()
            key = ids[0][0] if len(ids) == 1 else None
            if include_scope:
                scope = _scope(con) if con.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone() else {}
                return key,scope
            return key
    try:
        return read('?mode=ro')
    except sqlite3.OperationalError:
        # macOS may require a writable sidecar for a cleanly checkpointed WAL
        # file. Never ignore a live WAL, rollback journal or changing database.
        def stable():
            return (wal_stamp is None and not file.with_name(file.name+'-wal').exists()
                    and not file.with_name(file.name+'-journal').exists() and _stamp(file)==db_stamp)
        if not stable():
            raise
        identity = read('?mode=ro&immutable=1')
        if not stable():
            raise
        return identity


def identities(root, name, unreadable=None):
    found = {}
    for path in sorted(root.iterdir()):
        file = path/name
        try:
            if path.is_symlink() or file.is_symlink() or not file.is_file():
                continue
            key = _identity(file, _stamp(file), _stamp(path/(name+'-wal')))
            if isinstance(key, str):
                found.setdefault(key, []).append(path)
        except (sqlite3.OperationalError, OSError):
            if unreadable is not None:
                unreadable.append(path)
        except sqlite3.Error:
            # A malformed database cannot be migrated by enumerating the root.
            continue
    return found


def _entry(file, key):
    from .store import Conflict
    if not re.fullmatch(r'p[0-9a-f]{32}', str(key)):
        raise Conflict('项目身份无效')
    parent = file.parent.parent/'.video-flow-registry'
    entry = parent/(key+'.json')
    if parent.is_symlink() or entry.is_symlink():
        raise Conflict('项目登记目录或记录不能是链接')
    return entry


def _read(entry):
    from .store import Conflict
    try:
        result = json.loads(entry.read_text(encoding='utf-8'))
        if not isinstance(result, dict) or not isinstance(result.get('instance'), list):
            raise ValueError
        return result
    except FileNotFoundError:
        return None
    except (ValueError,OSError) as exc:
        raise Conflict('项目身份登记无法核对，暂停执行') from exc


def _publish(entry, data, *, create=False):
    """Publish an immutable identity once. Run changes are serialized by BEGIN IMMEDIATE."""
    entry.parent.mkdir(mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=entry.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(data,stream)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            try:
                os.link(tmp,entry)
            except FileExistsError:
                return
        else:
            os.replace(tmp,entry)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _pin(file, key, *, enroll=False):
    from .store import Conflict
    entry = _entry(file,key)
    stat = file.stat()
    instance = [stat.st_dev, stat.st_ino, getattr(stat,'st_birthtime',None)]
    data = _read(entry)
    if data is None and enroll:
        # Enrolling an existing installation must also pin its original policy
        # before an older database can take its place, even on a read-only visit.
        stamp=_stamp(file)
        found,scope = _identity(file,stamp,_stamp(file.with_name(file.name+'-wal')),include_scope=True)
        if found!=key or stamp[:2]!=tuple(instance[:2]) or _stamp(file)[:2]!=stamp[:2]:
            raise Conflict('登记期间项目已变更')
        _publish(entry,dict(instance=instance, scope=scope),create=True)
        data = _read(entry)
    if not data or data['instance'] != instance:
        raise Conflict('原项目数据库暂不可核实或已被替换，禁止从副本继续执行')
    return entry, data


def _scope(db):
    # These records are immutable. Never infer a free slot from a restored DB.
    rows = db.execute("""SELECT id,payload FROM events WHERE id IN
                         ('single-run-policy','single-run-reservation','single-run-terminal')""")
    return {key:hashlib.sha256(payload.encode()).hexdigest() for key,payload in rows}


def verify_scope(file, db, *, record=False):
    key = db.execute('SELECT id FROM project').fetchone()[0]
    _check_scope(db, *_pin(file,key), record=record)


def _check_scope(db, entry, data, *, record=False):
    from .store import Conflict
    current = _scope(db)
    previous = data.get('scope',{})
    if not isinstance(previous,dict) or any(current.get(k)!=v for k,v in previous.items()):
        raise Conflict('单次运行或已用额度与根目录登记不符，暂停执行并保留原记录')
    if record and current != previous:
        # Publish before DB commit. A crash in between fails closed, never restoring a slot.
        _publish(entry,dict(data, scope=current))


def verify_payment(db_path, db):
    from .store import Conflict, DB_NAME
    file = Path(db_path).resolve()
    key = db.execute('SELECT id FROM project').fetchone()[0]
    if identities(file.parent.parent, DB_NAME).get(key) != [file.parent]:
        raise Conflict('提交前项目身份不唯一或不可读')
    verify_scope(file,db)


def resolve(store, project_id):
    from .store import DB_NAME, Conflict
    unavailable = []
    paths = identities(store.root, DB_NAME, unavailable).get(project_id, [])
    if len(paths)>1:
        raise Conflict('项目 ID 重复，已停止执行。请将备份移出项目根目录后再继续。')
    if not paths:
        raise FileNotFoundError('项目不存在')
    _pin(paths[0]/DB_NAME,project_id,enroll=not unavailable)
    return paths[0]


def projects(store, include_conflicts=False, pending=()):
    from .store import DB_NAME, Conflict
    selected = getattr(store, 'only_project', None)
    items = []
    unavailable = []
    for key, paths in identities(store.root, DB_NAME, unavailable).items():
        if selected and key != selected:
            continue
        if len(paths)>1 or (selected and paths[0] != store.only_path):
            if include_conflicts:
                for path in paths:
                    items.append(dict(id=key, path=str(path), name=path.name, paused=True,
                                      state='项目 ID 重复或目录已移动', identity_conflict=True, updated=''))
            continue
        path = paths[0]
        try:
            # Check the original instance before any automatic schema upgrade.
            entry,data = _pin(path/DB_NAME,key,enroll=not unavailable)
            with store.connect(path,timeout=0.02) as db:
                _check_scope(db,entry,data)
                if not include_conflicts and not store.owns_run(db):
                    continue
                item = dict(db.execute('SELECT * FROM project WHERE id=?', (key,)).fetchone())
                item.pop('budget', None)
                if include_conflicts and item['state']=='预览完成':
                    from .board_read import catalog_release
                    item['release_review']=catalog_release(db,path,item)
                if pending:
                    # Routing hint only. Recovery and writes revalidate the event in their own transaction.
                    marks = ','.join('?' for _ in pending)
                    item['_pending'] = {r[0] for r in db.execute(
                        f"SELECT DISTINCT kind FROM events WHERE state='pending' AND kind IN ({marks})",tuple(pending))}
                    if not item['_pending']:continue
            items.append(dict(item, path=str(path)))
        except Conflict as exc:
            if include_conflicts:
                items.append(dict(id=key,path=str(path),name=path.name,paused=True,
                                  state=str(exc),identity_conflict=True,updated=''))
        except (sqlite3.Error, TypeError, OSError):
            unavailable.append(path)
    if include_conflicts:
        for path in unavailable:
            if selected and path != store.only_path:continue
            items.append(dict(id=None,path=str(path),name=path.name,paused=True,identity_conflict=True,
                              state='项目库正忙或暂不可读，等待重新核对',updated=''))
    return sorted(items, key=lambda x:x['updated'], reverse=True)
