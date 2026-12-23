"""Persistent project state. All writes are serialized through SQLite transactions."""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import stat
import sqlite3
import threading
import uuid
from . import run_control
from . import board_read, project_registry
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

DB_NAME = '.video-flow.sqlite3'
STAGES = ['剧本', '分镜', '首帧', '视频', '剪辑', '完成']
TERMINAL = {'completed', 'failed', 'cancelled'}
LOCAL_PENDING_WHERE = """kind IN ('rollback_requested','video_result','preview_failed','local_continuation')
    AND state='pending' AND NOT (kind='local_continuation' AND EXISTS
      (SELECT 1 FROM events b WHERE b.kind='budget_sync_pending' AND b.state='pending')
      AND COALESCE(CASE WHEN json_valid(payload) THEN json_extract(payload,'$.reason') ELSE NULL END,'')
        IN ('预算增加','预算预留释放后重新核对','预算预留已释放'))"""
LOCAL_READY_WHERE = LOCAL_PENDING_WHERE + ' AND next_attempt<=?'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def asset_file_present(root,relative,*,observed=None):
    """An optional per-read map shares a single stat with the progress fingerprint."""
    if observed is not None and relative in observed:
        return observed[relative][0]
    try:
        root=Path(root) if observed is not None else Path(root).resolve()
        source=(root/relative).resolve()
        if not source.is_relative_to(root):
            present,stamp=False,'outside'
        else:
            st=source.stat()
            present=stat.S_ISREG(st.st_mode)
            stamp=(st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
    except FileNotFoundError:present,stamp=False,'missing'
    except (OSError,RuntimeError,TypeError,ValueError):present,stamp=None,'unavailable'
    if observed is not None:observed[relative]=(present,stamp)
    return present


def uid(prefix):
    return prefix + uuid.uuid4().hex


def amount(value):
    try:
        v = Decimal(str(value))
        if not v.is_finite() or v < 0:
            raise ValueError()
        return v
    except (ValueError, InvalidOperation):
        raise ValueError('金额必须是非负数字')


SCHEMA = '''
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE project (id TEXT PRIMARY KEY, name TEXT NOT NULL, duration INTEGER NOT NULL,
 aspect TEXT NOT NULL, budget TEXT NOT NULL, state TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
 version INTEGER NOT NULL DEFAULT 1, script_id TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
 legacy INTEGER NOT NULL DEFAULT 0, engine_dir TEXT NOT NULL DEFAULT 'production', video_model TEXT, video_resolution TEXT, api_seconds INTEGER,
 duration_mode TEXT NOT NULL DEFAULT 'fixed');
CREATE TABLE scripts (id TEXT PRIMARY KEY, content TEXT NOT NULL, state TEXT NOT NULL,
 note TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, base_script TEXT);
CREATE TABLE segments (id TEXT PRIMARY KEY, position INTEGER NOT NULL, title TEXT NOT NULL,
 start REAL NOT NULL, end REAL NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL,
 script_id TEXT, version INTEGER NOT NULL DEFAULT 1, issue TEXT NOT NULL DEFAULT '', video_issue TEXT NOT NULL DEFAULT '',
 paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1)));
CREATE TABLE shots (id TEXT PRIMARY KEY, segment_id TEXT NOT NULL REFERENCES segments(id),
 position INTEGER NOT NULL, title TEXT NOT NULL, engine_id TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'pending',
 issue TEXT NOT NULL DEFAULT '');
CREATE TABLE jobs (id TEXT PRIMARY KEY, segment_id TEXT REFERENCES segments(id), shot_id TEXT REFERENCES shots(id),
 kind TEXT NOT NULL, state TEXT NOT NULL, script_id TEXT, segment_version INTEGER, remote_id TEXT,
 cost TEXT NOT NULL DEFAULT '0', created TEXT NOT NULL, updated TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
 request_key TEXT UNIQUE, issue_key TEXT, automatic INTEGER NOT NULL DEFAULT 1, engine_take TEXT,
 acceptance TEXT NOT NULL DEFAULT 'unknown', supervisor_pid INTEGER, input_snapshot TEXT, request_fingerprint TEXT);
CREATE TABLE assets (id TEXT PRIMARY KEY, segment_id TEXT REFERENCES segments(id), shot_id TEXT REFERENCES shots(id),
 kind TEXT NOT NULL, path TEXT NOT NULL, script_id TEXT, segment_version INTEGER,
 state TEXT NOT NULL, review TEXT NOT NULL DEFAULT 'uninspected', created TEXT NOT NULL, issues TEXT NOT NULL DEFAULT '',
 effective_version INTEGER);
CREATE TABLE events (id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
 created TEXT NOT NULL, updated TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, launch_attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE reviews (id TEXT PRIMARY KEY, segment_id TEXT REFERENCES segments(id), shot_id TEXT REFERENCES shots(id),
 stage TEXT NOT NULL, verdict TEXT NOT NULL, evidence TEXT NOT NULL, script_id TEXT, segment_version INTEGER NOT NULL, created TEXT NOT NULL, engine_hash TEXT);
CREATE INDEX jobs_segment ON jobs(segment_id);
CREATE INDEX assets_segment ON assets(segment_id);
'''


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._snapshot_guard = threading.Lock()
        self._migration_guard = threading.Lock()
        self._observed_supervisors = {}
        self._schema_versions = {}
        self._snapshot_errors = {}
        self._configured_runs = set()

    def refresh_snapshot(self, path):
        try:
            self.snapshot(path)
            self._snapshot_errors.pop(str(path), None)
        except (OSError, sqlite3.Error, ValueError):
            # SQLite commit is already authoritative. Do not report a committed operation as failed.
            self._snapshot_errors[str(path)] = '状态摘要暂未更新；数据库中的操作已保存'

    def monitor_snapshots(self, stop, interval=10):
        # Engine files can change independently of SQLite. Refresh the derived
        # summary on those changes as well as retrying failed writes.
        observed={}
        def fingerprint(project):
            from .engine import project_engine_dir
            try:
                root=project_engine_dir(project)
                result=[]
                for name in ('shots.json','workflow.json','creative.json','script.md'):
                    try:result.append(hashlib.sha256((root/name).read_bytes()).hexdigest())
                    except FileNotFoundError:result.append('missing')
                    except OSError:result.append('unreadable')
                with sqlite3.connect(Path(project['path'])/DB_NAME) as db:
                    assets=db.execute("SELECT id,path FROM assets WHERE kind IN ('image','video','preview') AND state IN ('candidate','selected') ORDER BY id").fetchall()
                observed={}
                result.append(tuple((asset_id,asset_file_present(project['path'],relative,observed=observed)) for asset_id,relative in assets))
                return tuple(result)
            except (OSError,ValueError,sqlite3.Error):return ('unreadable',)
        initialized=False
        def initialize():
            try: projects=self.list()
            except (OSError,sqlite3.Error,ValueError): return False
            for project in projects:
                before=fingerprint(project)
                self.refresh_snapshot(Path(project['path']))
                observed[project['path']]=before
            return True
        initialized=initialize()
        while not stop.wait(interval):
            if not initialized:
                initialized=initialize()
            try:projects=self.list()
            except (OSError,sqlite3.Error,ValueError):projects=[]
            for project in projects:
                before=fingerprint(project)
                if observed.get(project['path'])!=before:
                    self.refresh_snapshot(Path(project['path']))
                    observed[project['path']]=before
                if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1':
                    for schedule in (self.schedule_stale_storyboard,self.schedule_frame_readiness,self.schedule_missing_assets,self.schedule_missing_preview,self.schedule_restore_conflicts):
                        try:schedule(project['id'])
                        except (OSError,ValueError,sqlite3.Error):pass
            for path in list(self._snapshot_errors):
                self.refresh_snapshot(Path(path))

    def _migrate_schema(self, db):
        """Upgrade earlier local preview databases without overwriting existing records."""
        definitions = {
            'project': [('legacy', 'INTEGER NOT NULL DEFAULT 0'), ('engine_dir', "TEXT NOT NULL DEFAULT 'production'"), ('video_model','TEXT'), ('video_resolution','TEXT'), ('api_seconds','INTEGER'), ('duration_mode',"TEXT NOT NULL DEFAULT 'fixed'")],
            'shots': [('engine_id', 'TEXT')],
            'jobs': [('issue_key', 'TEXT'), ('automatic', 'INTEGER NOT NULL DEFAULT 1'), ('engine_take', 'TEXT'), ('acceptance', "TEXT NOT NULL DEFAULT 'unknown'"), ('supervisor_pid','INTEGER'), ('input_snapshot','TEXT'), ('request_fingerprint','TEXT')],
            'segments': [('video_issue', "TEXT NOT NULL DEFAULT ''"), ('paused', 'INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1))')],
            'events': [('attempts', 'INTEGER NOT NULL DEFAULT 0'), ('next_attempt', 'REAL NOT NULL DEFAULT 0'), ('launch_attempts', 'INTEGER NOT NULL DEFAULT 0')],
            'reviews': [('script_id', 'TEXT'), ('segment_version', 'INTEGER NOT NULL DEFAULT 0'), ('engine_hash','TEXT')],
            'assets': [('issues', "TEXT NOT NULL DEFAULT ''"), ('effective_version', 'INTEGER')],
            'scripts': [('base_script', 'TEXT')],
        }
        with db:
            for table, columns in definitions.items():
                actual = {row[1] for row in db.execute('PRAGMA table_info(' + table + ')')}
                if not actual:
                    raise sqlite3.DatabaseError('不是兼容的视频工作流数据库')
                for column, definition in columns:
                    if column not in actual:
                        db.execute('ALTER TABLE ' + table + ' ADD COLUMN ' + column + ' ' + definition)
                        if table == 'assets' and column == 'effective_version':
                            board_read.upgrade_media(db)
                        if table == 'scripts' and column == 'base_script':
                            # Drafts created after the last known confirmation share its baseline.
                            db.execute("""UPDATE scripts SET base_script=(SELECT script_id FROM project)
                                WHERE state='draft' AND id IN (
                                 SELECT json_extract(payload,'$.script_id') FROM events
                                 WHERE kind='script_draft' AND json_valid(payload) AND rowid>(
                                  SELECT COALESCE(MAX(rowid),0) FROM events WHERE kind IN ('script_confirmed','script_revision')))""")
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS shots_engine_id_unique ON shots(engine_id) WHERE engine_id IS NOT NULL')

    def _check_schema(self, path, db):
        # One cheap schema cookie per connection, including after external DDL.
        info = (path / DB_NAME).stat()
        with self._migration_guard:
            version = db.execute('PRAGMA schema_version').fetchone()[0]
            if self._schema_versions.get(path) != (info.st_dev, info.st_ino, version):
                self._migrate_schema(db)
                self._schema_versions[path] = (info.st_dev, info.st_ino,
                                               db.execute('PRAGMA schema_version').fetchone()[0])

    def owns_run(self, db):
        from .single_run import policy
        run = policy(db)
        if not run:
            return True
        if getattr(self,'only_project',None):
            return self.only_project == db.execute('SELECT id FROM project').fetchone()[0]
        return run['run_id'] in self._configured_runs

    def path_for(self, project_id):
        if not re.fullmatch(r'p[0-9a-f]{32}', str(project_id)):
            raise ValueError('项目 ID 无效')
        return project_registry.resolve(self, project_id)

    @contextmanager
    def connect(self, path, write=False, *, timeout=10):
        if path.is_symlink() or (path / DB_NAME).is_symlink():
            raise Conflict('项目或数据库不能是符号链接')
        db = sqlite3.connect((path / DB_NAME).resolve().as_uri() + '?mode=rw', timeout=timeout, uri=True)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        changed = False
        try:
            self._check_schema(path, db)
            if write:
                db.execute('BEGIN IMMEDIATE')
                identity = db.execute('SELECT id FROM project').fetchone()
                if not identity or self.path_for(identity[0]) != path.resolve():
                    raise Conflict('项目目录与数据库身份不一致')
                project_registry.verify_scope(path/DB_NAME,db)
            yield db
            if write:
                if db.total_changes:
                    project_registry.verify_scope(path/DB_NAME,db,record=True)
                db.commit()
                changed = db.total_changes > 0
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
        if write and changed:
            self.refresh_snapshot(path)

    def create(self, name, duration, aspect, budget, model=None, resolution=None, *, api_seconds=None, duration_mode='fixed'):
        name = str(name or '').strip()
        if not name or len(name) > 100 or name in ('.', '..') or any(c in name for c in '/\\\0'):
            raise ValueError('项目名称无效')
        if duration_mode not in ('fixed', 'dynamic'):
            raise ValueError('原片时长模式无效')
        if duration_mode == 'dynamic':
            from .api_timing import MAX_SECONDS
            if api_seconds is not None and str(api_seconds) != str(MAX_SECONDS):
                raise ValueError('动态原片的 API 上限为 15 秒')
            api_seconds = MAX_SECONDS
        if api_seconds is not None:
            if duration is not None or not re.fullmatch(r'[1-9]|1[0-5]', str(api_seconds)):
                raise ValueError('单次 API 视频时长须为 1 至 15 的整数秒，不能同时指定总片长')
            api_seconds = int(api_seconds)
            duration = 0  # No timeline yet.
        try:
            duration = int(duration)
        except (TypeError, ValueError):
            raise ValueError('时长应为秒数')
        if (api_seconds is None and not 1 <= duration <= 3600) or aspect not in ('9:16', '16:9', '1:1'):
            raise ValueError('时长或画幅无效')
        budget = str(amount(budget))
        from .settings import defaults, validate
        default_model,default_resolution=defaults()
        model,resolution=validate(model or default_model,resolution or default_resolution)
        folder = self.root / name
        n = 1
        while True:
            try:
                folder.mkdir()
                break
            except FileExistsError:
                n += 1
                folder = self.root / f'{name}-{n}'
        project_id = uid('p')
        ts = now()
        try:
            with sqlite3.connect(folder / DB_NAME) as db:
                db.executescript(SCHEMA)
                db.execute('INSERT INTO project(id,name,duration,aspect,budget,state,created,updated,video_model,video_resolution,api_seconds,duration_mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                           (project_id, name, duration, aspect, budget, '讨论', ts, ts,model,resolution,api_seconds,duration_mode))
            project_registry._pin(folder/DB_NAME,project_id,enroll=True)
            for child in ('assets', 'outputs', 'drafts'):
                (folder / child).mkdir()
            self.refresh_snapshot(folder)
        except BaseException:
            # Never delete user files or an existing directory on partial failure.
            raise
        return self.get(project_id)

    def list(self, *, pending=()):
        """Only unambiguous projects can be scheduled, migrated or claimed."""
        return project_registry.projects(self, pending=pending)

    def catalog(self):
        return project_registry.projects(self, include_conflicts=True)

    @staticmethod
    def current_segment_scripts(db,segments,*,with_chapters=False):
        from .production_script import segment_records
        records = segment_records(db,segments)
        if with_chapters:
            from .chapters import annotate
            annotate(db,segments,records)
        return {sid:(item or {}).get('excerpt','') for sid,item in records.items()}

    def annotate_storyboard_reviews(self,db,path,project,segments,reviews):
        for segment in segments:
            segment['storyboard_review_stale'] = False
            segment['storyboard_review_reason'] = ''
            if project['legacy'] or segment['stage'] not in ('分镜','首帧','视频','剪辑','完成'):
                continue
            if segment['stage'] != '分镜':
                reason = self.storyboard_review_problem(db, path, project, segment)
                segment['storyboard_review_stale'] = bool(reason)
                segment['storyboard_review_reason'] = reason
                continue
            latest = {}
            for review in reviews:
                if (review['segment_id'] == segment['id'] and review['stage'] == '分镜'
                        and review['segment_version'] == segment['version']
                        and review['script_id'] == segment['script_id']):
                    latest.setdefault(review['shot_id'], review)
            for shot_id, review in latest.items():
                if review['verdict'] != 'pass':continue
                try:
                    current = self.storyboard_hash(db, path, project, segment['id'], shot_id, required=True)
                    stale = not review['engine_hash'] or review['engine_hash'] != current
                except (ValueError,OSError):stale = True
                if stale:
                    segment['storyboard_review_stale'] = True
                    segment['storyboard_review_reason'] = '分镜或相邻交接已变化，或分镜无法核对'
                    break

    def schedule_stale_storyboard(self, project_id):
        """Queue one local continuation for actionable, newly stale storyboards."""
        state=self.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):return None
        if not any(s.get('storyboard_review_stale') for s in state['segments']):return None
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            project=dict(db.execute('SELECT * FROM project').fetchone())
            if project['paused'] or project['legacy'] or project['state']=='讨论' or not project['script_id']:
                return None
            if self.pending_storyboard_write(db):return None
            from .engine import project_engine_dir
            workflow=project_engine_dir({**project,'path':str(path)})/'workflow.json'
            if workflow.is_file():
                try:
                    if json.loads(workflow.read_text(encoding='utf-8')).get('hold'):return None
                except (OSError,ValueError,TypeError,AttributeError):return None
            if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone():return None
            if run_control.current_handoff(db):return None
            from .local_claim import next_event
            if next_event(db,ready=False):return None
            reviews=[dict(x) for x in db.execute('SELECT * FROM reviews ORDER BY rowid DESC')]
            affected=[]
            for segment in self.actionable_stale_storyboards(db,path,project,reviews=reviews):
                try:current=self.storyboard_hash(db,path,project,segment['id'],required=True)
                except (ValueError,OSError):current='unreadable'
                latest=next((r['id'] for r in reviews if r['segment_id']==segment['id'] and r['stage']=='分镜' and r['shot_id'] is None and r['script_id']==segment['script_id']),None)
                affected.append({'segment_id':segment['id'],'version':segment['version'],'script_id':segment['script_id'],
                                 'stage':segment['stage'],'current':current,'review_id':latest})
            if not affected:return None
            digest=hashlib.sha256(json.dumps(affected,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            event_id='storyboard-review-'+digest
            if db.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone():return None
            self.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                       'reason':'分镜需复审','segment_ids':[x['segment_id'] for x in affected],
                       'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',event_id)
            self.touch(db)
            return event_id

    def schedule_frame_readiness(self,project_id):
        """Queue one bounded local repair for old incomplete first-frame stages."""
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':return None
        state=self.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):return None
        ids=[s['id'] for s in state['segments'] if s.get('frame_readiness_issue')]
        if not ids:return None
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            if p['paused'] or p['legacy'] or p['state']=='讨论' or not p['script_id'] or self.pending_storyboard_write(db):return None
            if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone():return None
            if run_control.current_handoff(db):return None
            from .local_claim import next_event
            if next_event(db,ready=False):return None
            actionable=[]
            for segment in db.execute("SELECT * FROM segments WHERE stage='首帧' ORDER BY position,id"):
                if segment['paused'] or segment['id'] not in ids:continue
                if db.execute("SELECT 1 FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND state IN ('submitting','submitted','running','unknown')",(segment['id'],)).fetchone():continue
                try:
                    self.require_automatic_storyboard_inputs(db,path,p,segment)
                    self.require_downstream_shot_reviews(db,path,p,segment)
                except (Conflict,ValueError,OSError):
                    actionable.append({'id':segment['id'],'version':segment['version']})
            if not actionable:return None
            signature=hashlib.sha256(json.dumps({'segments':actionable,'script':p['script_id'],
                'board':state.get('storyboard_content_signature'),'production':self.production_fingerprint(db)},sort_keys=True).encode()).hexdigest()
            event_id='frame-readiness-'+signature
            if db.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone():return None
            self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                'reason':'首帧准备待核对','segment_ids':[x['id'] for x in actionable],
                'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',event_id)
            self.touch(db);return event_id

    def schedule_missing_assets(self,project_id):
        """Queue one local diagnosis per observed missing-file occurrence."""
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':return None
        state=self.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):return None
        current_ids = {a['id'] for a in state['assets'] if a.get('current')}
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            if p['version'] != state['version']:return None
            if p['paused'] or p['legacy'] or p['state']=='讨论' or not p['script_id'] or self.pending_storyboard_write(db):return None
            if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():return None
            if run_control.current_handoff(db):return None
            affected=[]
            for asset in db.execute("""SELECT a.id,a.segment_id,a.path,s.version AS segment_version,s.script_id AS segment_script
                FROM assets a JOIN segments s ON s.id=a.segment_id
                WHERE s.paused=0 AND a.kind IN ('image','video') AND a.state IN ('candidate','selected') ORDER BY a.id""").fetchall():
                if asset['id'] not in current_ids:continue
                status=asset_file_present(path,asset['path']);health_id='asset-health-'+hashlib.sha256(asset['id'].encode()).hexdigest()
                previous=db.execute("SELECT state,payload FROM events WHERE id=? AND kind='asset_health'",(health_id,)).fetchone()
                current='present' if status is True else 'missing' if status is False else 'unknown'
                if current=='present' and not previous:continue
                scope={'asset_id':asset['id'],'project_script':p['script_id'],
                       'segment_script':asset['segment_script'],'segment_version':asset['segment_version']}
                old_scope=json.loads(previous['payload']) if previous else None
                if previous and previous['state']==current and (current=='present' or old_scope==scope):continue
                if previous:db.execute('UPDATE events SET state=?,payload=?,updated=? WHERE id=?',(current,json.dumps(scope),now(),health_id))
                else:self.event(db,'asset_health',scope,current,health_id)
                if current!='present':affected.append(asset['id'])
            if not affected:return None
            event=None
            for row in db.execute("SELECT id,payload FROM events WHERE kind='local_continuation' AND state='pending'"):
                payload=json.loads(row['payload'])
                if payload.get('reason')=='素材文件需核对' and payload.get('script_id')==p['script_id']:
                    payload['asset_ids']=list(dict.fromkeys(payload.get('asset_ids',[])+affected));event=row['id']
                    db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event));break
            if not event:
                event=self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                    'reason':'素材文件需核对','asset_ids':affected,'fingerprint':self.production_fingerprint(db),'attempt':1},'pending')
            self.touch(db);return event

    @staticmethod
    def queue_missing_preview(db,project_id,script_id,asset_id):
        health_id='preview-health-'+str(asset_id)
        previous=db.execute("SELECT state FROM events WHERE id=? AND kind='preview_health'",(health_id,)).fetchone()
        if previous and previous['state']=='unavailable':return None
        pending=db.execute("""SELECT e.id FROM events e WHERE e.kind='local_continuation'
            AND (e.state='pending' OR (e.state='claimed' AND EXISTS (SELECT 1 FROM jobs j WHERE j.kind='codex'
                AND j.state IN ('queued','running','unknown') AND (j.request_key='local:'||e.id OR j.request_key LIKE 'local:'||e.id||':retry:%'))))
            AND json_valid(e.payload) AND json_extract(e.payload,'$.reason')='预览文件不可用'
            AND json_extract(e.payload,'$.preview_asset_id')=? LIMIT 1""",(asset_id,)).fetchone()
        if pending:
            if not previous:
                Store.event(db,'preview_health',{'asset_id':asset_id},'unavailable',health_id);Store.touch(db)
            return None
        if previous:db.execute("UPDATE events SET state='unavailable',updated=? WHERE id=?",(now(),health_id))
        else:Store.event(db,'preview_health',{'asset_id':asset_id},'unavailable',health_id)
        diagnostic=Store.event(db,'local_continuation',{'project_id':project_id,'script_id':script_id,
                    'reason':'预览文件不可用','preview_asset_id':asset_id},'pending')
        Store.touch(db);return diagnostic

    @staticmethod
    def note_preview_present(db,asset_id):
        changed=db.execute("UPDATE events SET state='present',updated=? WHERE id=? AND kind='preview_health' AND state='unavailable'",
                           (now(),'preview-health-'+str(asset_id))).rowcount
        if changed:Store.touch(db)

    def schedule_missing_preview(self,project_id):
        """Schedule local repair without depending on Bot delivery or settings."""
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':return None
        state=self.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):return None
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            if p['paused'] or p['legacy'] or p['state']=='讨论' or not p['script_id']:return None
            if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():return None
            if run_control.current_handoff(db):return None
            for asset in db.execute("SELECT id,path FROM assets WHERE kind='preview' AND state IN ('candidate','selected') AND script_id=? ORDER BY rowid DESC",(p['script_id'],)):
                if asset_file_present(path,asset['path']) is not True:
                    event=self.queue_missing_preview(db,project_id,p['script_id'],asset['id'])
                    if event:return event
                else:self.note_preview_present(db,asset['id'])
            return None

    def schedule_restore_conflicts(self,project_id):
        """Queue bounded local diagnosis when interrupted recovery cannot be reconciled."""
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':return None
        state=self.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):return None
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            if p['paused'] or p['legacy'] or p['state']=='讨论' or not p['script_id']:return None
            if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():return None
            if run_control.current_handoff(db):return None
            created=[]
            for row in db.execute("SELECT id,payload FROM events WHERE kind='asset_file_restored' AND state='conflict' ORDER BY rowid").fetchall():
                try:asset_id=json.loads(row['payload'])['request']['asset_id']
                except (ValueError,TypeError,KeyError):continue
                key=hashlib.sha256((p['script_id']+':'+row['id']).encode()).hexdigest()
                eid='asset-restore-diagnostic-'+key
                if db.execute('SELECT 1 FROM events WHERE id=?',(eid,)).fetchone():continue
                self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                    'reason':'素材恢复冲突','restore_id':row['id'],'asset_ids':[asset_id],
                    'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',eid)
                created.append(eid)
            if created:self.touch(db)
            return created

    def actionable_stale_storyboards(self, db, path, project, ids=None, reviews=None):
        segments=[dict(x) for x in db.execute('SELECT * FROM segments ORDER BY position,id')]
        if ids is not None:segments=[s for s in segments if s['id'] in ids]
        if reviews is None:reviews=[dict(x) for x in db.execute('SELECT * FROM reviews ORDER BY rowid DESC')]
        self.annotate_storyboard_reviews(db,path,project,segments,reviews)
        return [s for s in segments if not s['paused'] and s['storyboard_review_stale'] and (s['stage']=='分镜' or not db.execute(
            "SELECT 1 FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND state IN ('submitting','submitted','running','unknown')",(s['id'],)).fetchone())]

    @staticmethod
    def impact_fingerprint(db, path, project):
        """Bind a script comparison to the observed shots, assets and engine inputs."""
        from .engine import project_engine_dir
        rows={}
        for name,query in (
            ('segments','SELECT id,position,start,end,version,script_id FROM segments ORDER BY id'),
            ('shots','SELECT id,segment_id,position,title,engine_id FROM shots ORDER BY id'),
            ('assets',"SELECT id,segment_id,shot_id,kind,path,script_id,segment_version,state FROM assets WHERE kind IN ('image','video','reference') ORDER BY id")):
            rows[name]=[tuple(x) for x in db.execute(query)]
        from .production_script import segment_records
        rows['ranges']=segment_records(db,db.execute('SELECT id,script_id FROM segments'))
        engine=project_engine_dir({**dict(project),'path':str(path)})
        files={}
        for name in ('shots.json','assets.json','creative.json','project.json'):
            try:files[name]=hashlib.sha256((engine/name).read_bytes()).hexdigest()
            except FileNotFoundError:files[name]=None
            except OSError as exc:raise Conflict('无法读取剧本影响分析的创作文件') from exc
        return hashlib.sha256(json.dumps({'rows':rows,'files':files},ensure_ascii=False,sort_keys=True).encode()).hexdigest()

    @staticmethod
    def annotate_stale_video_confirmation(segments, jobs):
        for segment in segments:
            if segment['storyboard_review_stale'] and segment['stage']!='分镜' and any(
                    job['segment_id']==segment['id'] and job['kind'] in ('video','video_retake')
                    and job['state'] in ('submitting','submitted','running','unknown') for job in jobs):
                segment['storyboard_review_reason'] += '；视频仍在处理或状态不明，回退需二次确认'

    def polling_project(self, project_id):
        """Only unresolved remote work. No scripts, shot reviews, asset scans or previews."""
        path = self.path_for(project_id)
        with self.connect(path) as db:
            db.execute('BEGIN')
            project = dict(db.execute('SELECT * FROM project').fetchone())
            project['path'] = str(path)
            project['jobs'] = [dict(r) for r in db.execute("""SELECT id,kind,state FROM jobs
                WHERE kind IN ('video','video_retake') AND state IN ('submitted','running','unknown')
                ORDER BY rowid DESC""")]
            return project

    def progress(self, project_id):
        path = self.path_for(project_id)
        with self.connect(path) as db:
            db.execute('BEGIN')
            project = db.execute('SELECT * FROM project').fetchone()
            return board_read.progress(db, path, project, self._snapshot_errors.get(str(path), ''))

    def get(self, project_id, *, include_progress=False):
        from . import project_detail
        path = self.path_for(project_id)
        with self.connect(path) as db:
            db.execute('BEGIN')
            project, history = project_detail.load(self, db, path, include_progress)
        return project_detail.complete(project, path, history)

    def events(self, project_id, kind=None, state=None):
        path = self.path_for(project_id)
        with self.connect(path) as db:
            query='SELECT * FROM events WHERE 1=1'; args=[]
            if kind is not None: query+=' AND kind=?'; args.append(kind)
            if state is not None: query+=' AND state=?'; args.append(state)
            return [dict(x) for x in db.execute(query+' ORDER BY rowid DESC',args)]

    def job_status(self, project_id, job_id):
        from .worker import redact,redaction_environment
        with self.connect(self.path_for(project_id)) as db:
            row=db.execute("SELECT state,kind,detail FROM jobs WHERE id=?",(job_id,)).fetchone()
        if not row:raise FileNotFoundError('找不到任务')
        return dict(row,detail=redact(row['detail'] or '',redaction_environment()))

    def event_by_id(self, project_id, event_id):
        path = self.path_for(project_id)
        with self.connect(path) as db:
            row=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
            return dict(row) if row else None

    def snapshot(self, path):
        # Atomic derived summary, never an independent editable state source.
        with self._snapshot_guard:
            self._snapshot(path)

    def _snapshot(self, path):
        from . import status_document
        with sqlite3.connect(path / DB_NAME) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            snapshot = status_document.collect(self, db, path)
        status_document.write(path, **snapshot)

    @staticmethod
    def touch(db):
        db.execute('UPDATE project SET updated=?,version=version+1', (now(),))

    @staticmethod
    def pending_storyboard_write(db):
        blocked=db.execute("""SELECT 1 FROM events WHERE
            (kind IN ('storyboard_write','creative_write','art_bind','art_reference','art_ref_select','art_frame_select') AND state IN ('pending','conflict'))
            OR (kind='art_import' AND (state='pending' OR (state='conflict' AND
                CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload,'$.isolation_safe'),0) ELSE 0 END != 1))) LIMIT 1""").fetchone()
        if blocked:return blocked
        rows=db.execute("SELECT payload FROM events WHERE kind='art_import' AND state='conflict'").fetchall()
        if not rows:return None
        try:
            from .art_import import _isolatable
            from .engine import project_engine_dir
            database=next(row[2] for row in db.execute('PRAGMA database_list') if row[1]=='main')
            project=dict(db.execute('SELECT * FROM project').fetchone());project['path']=str(Path(database).parent)
            root=project_engine_dir(project)
            for row in rows:
                if not _isolatable(root,json.loads(row['payload']),require_before=False):return True
        except (OSError,ValueError,TypeError,KeyError,StopIteration,AttributeError):return True
        return None

    @staticmethod
    def event(db, kind, payload, state='recorded', event_id=None):
        eid = event_id or uid('e')
        ts = now()
        # Capture opt-in when the notice is created. Enabling a webhook later
        # must not replay project history or take ownership of confirmations.
        if state == 'pending' and kind in ('preview_ready','coordination_required','budget_blocked'):
            from .handoff import webhook_enabled
            if webhook_enabled():
                payload = {**payload, 'notify_bot': True}
        db.execute('INSERT INTO events(id,kind,payload,state,created,updated,error) VALUES(?,?,?,?,?,?,?)', (eid, kind, json.dumps(payload, ensure_ascii=False), state, ts, ts, ''))
        return eid

    @staticmethod
    def codex_request_key(db, prefix, event_id):
        key=prefix+event_id
        if db.execute('SELECT 1 FROM jobs WHERE request_key=?',(key,)).fetchone():
            key+=':retry:'+uuid.uuid4().hex
        return key

    @staticmethod
    def timeline_snapshot(db):
        segments=[dict(x) for x in db.execute('SELECT id,position,start,end,version,script_id FROM segments ORDER BY position,id')]
        shots=[dict(x) for x in db.execute('SELECT shots.id,shots.segment_id,shots.position,shots.engine_id FROM shots JOIN segments ON segments.id=shots.segment_id ORDER BY segments.position,shots.position,shots.id')]
        assets=[dict(x) for x in db.execute("SELECT id,segment_id,shot_id,kind,path,state FROM assets WHERE kind IN ('image','video') ORDER BY id")]
        return json.dumps({'segments':segments,'shots':shots,'assets':assets},ensure_ascii=False,sort_keys=True)

    @staticmethod
    def invalidate_previews(db):
        changed=db.execute("UPDATE assets SET state='historical' WHERE kind='preview' AND state IN ('candidate','selected')").rowcount
        if changed:
            db.execute("UPDATE project SET state='制作中' WHERE state='预览完成'")
            db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='preview_ready' AND state='pending'",(now(),))

    @staticmethod
    def invalidate_passed_review(db, segment, reason):
        """Keep review history but require a fresh review when its inputs change."""
        last=db.execute('SELECT verdict FROM reviews WHERE segment_id=? AND shot_id IS NULL AND stage=? AND segment_version=? AND script_id=? ORDER BY rowid DESC LIMIT 1',
                        (segment['id'],segment['stage'],segment['version'],segment['script_id'])).fetchone()
        if not last or last['verdict']!='pass':return
        db.execute('INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created) VALUES(?,?,?,?,?,?,?,?,?)',
                   (uid('r'),segment['id'],None,segment['stage'],'uninspected',reason,segment['script_id'],segment['version'],now()))
        db.execute("UPDATE segments SET status=CASE WHEN status='blocked' THEN status ELSE '待检查' END,issue=CASE WHEN status='blocked' THEN issue ELSE ? END WHERE id=?",
                   (reason,segment['id']))

    @staticmethod
    def invalidate_art_segment(db, segment, reason):
        """Fence submitted work when shared art changes without cancelling it."""
        if STAGES.index(segment['stage']) < STAGES.index('首帧'):
            Store.invalidate_passed_review(db,segment,reason)
            return
        db.execute("UPDATE segments SET stage='首帧',status='待检查',version=version+1,issue=?,video_issue='' WHERE id=?",
                   (reason,segment['id']))
        db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('candidate','selected')",(segment['id'],))
        db.execute("UPDATE jobs SET state='cancelled',detail='美术设定变化，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'",(now(),segment['id']))

    @staticmethod
    def invalidate_creative_segment(db,segment,reason):
        if STAGES.index(segment['stage']) <= STAGES.index('分镜'):
            Store.invalidate_passed_review(db,segment,reason)
            return
        db.execute("UPDATE segments SET stage='分镜',status='待检查',version=version+1,issue=?,video_issue='' WHERE id=?",(reason,segment['id']))
        db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('candidate','selected')",(segment['id'],))
        db.execute("UPDATE jobs SET state='cancelled',detail='创作设定变化，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'",(now(),segment['id']))

    def schedule_art_followup(self,db,project_id,segment_ids,reason='美术变更需重新制作'):
        """Wake the local worker after an art edit if no existing handoff covers it."""
        p=db.execute('SELECT * FROM project').fetchone()
        if p['paused'] or p['legacy'] or p['state']=='讨论' or not p['script_id']:return
        if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone():return
        if run_control.current_handoff(db):return
        for event in db.execute("SELECT id,payload FROM events WHERE kind='local_continuation' AND state='pending'"):
            payload=json.loads(event['payload'])
            if payload.get('reason')==reason and payload.get('script_id')==p['script_id']:
                payload['segment_ids']=list(dict.fromkeys(payload.get('segment_ids',[])+list(segment_ids)))
                payload['fingerprint']=self.production_fingerprint(db)
                db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
                return
        self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                   'fingerprint':self.production_fingerprint(db),'attempt':1,'reason':reason,
                   'segment_ids':list(segment_ids)},'pending')

    @staticmethod
    def needs_waiting_video_preview(db, script_id, allow_blocked=False):
        """Allow one bounded continuation when only remote video is holding up a preview."""
        if db.execute('SELECT 1 FROM segments WHERE paused=1').fetchone():return False
        snapshot=Store.timeline_snapshot(db)
        return bool(db.execute("""SELECT 1 WHERE
            EXISTS (SELECT 1 FROM segments)
            AND NOT EXISTS (SELECT 1 FROM segments s WHERE (?=0 AND s.stage NOT IN ('视频','剪辑','完成'))
                OR NOT EXISTS (SELECT 1 FROM shots sh WHERE sh.segment_id=s.id))
            AND NOT EXISTS (SELECT 1 FROM shots WHERE engine_id IS NULL OR TRIM(engine_id)='')
            AND NOT EXISTS (SELECT 1 FROM assets WHERE kind='preview' AND script_id=? AND state IN ('candidate','selected'))
            AND NOT EXISTS (SELECT 1 FROM jobs WHERE kind='edit' AND script_id=? AND state IN ('queued','running','unknown'))
            AND NOT EXISTS (SELECT 1 FROM jobs WHERE kind='edit' AND script_id=? AND state='failed'
                AND (input_snapshot IS NULL OR input_snapshot=?))
        """,(int(allow_blocked),script_id,script_id,script_id,snapshot)).fetchone())

    @staticmethod
    def needs_blocked_preview(db,script_id):
        """Blocked segments can still use the last video, a frame, or a placeholder."""
        if not db.execute("""SELECT 1 FROM segments WHERE status='blocked' AND stage NOT IN ('视频','剪辑','完成')
            AND issue NOT IN ('视频价格待核实，其他工作可继续','视频重做预算不足，其他工作可继续') LIMIT 1""").fetchone():return False
        return Store.needs_waiting_video_preview(db,script_id,allow_blocked=True)

    @staticmethod
    def has_segment_work(db,segment_id=None):
        """There is local work beyond merely waiting for submitted video."""
        sql="""SELECT 1 FROM segments s WHERE s.paused=0
            AND (s.stage!='剪辑' OR NOT EXISTS (SELECT 1 FROM segments WHERE paused=1)) AND (
            (s.stage IN ('剧本','分镜','首帧','剪辑') AND s.issue NOT IN ('视频价格待核实，其他工作可继续','视频重做预算不足，其他工作可继续')) OR
            (s.stage='视频' AND (
                (s.issue NOT IN ('视频价格待核实，其他工作可继续','视频重做预算不足，其他工作可继续') AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.segment_id=s.id AND j.kind IN ('video','video_retake') AND j.state IN ('queued','submitting','submitted','running','unknown')))
                OR EXISTS (SELECT 1 FROM shots sh WHERE sh.segment_id=s.id
                    AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.shot_id=sh.id AND j.kind IN ('video','video_retake') AND (j.state IN ('queued','submitting','submitted','running','unknown') OR (j.segment_version=s.version AND j.script_id=s.script_id AND j.state IN ('completed','failed'))))
                    AND NOT EXISTS (SELECT 1 FROM assets a WHERE a.shot_id=sh.id AND a.kind='video' AND a.state IN ('candidate','selected') AND a.segment_version=s.version AND a.script_id=s.script_id)
                    AND NOT EXISTS (SELECT 1 FROM events e JOIN project p
                        WHERE e.state IN ('pending','sending','accepted','delivery_unknown','delivery_rejected')
                        AND json_extract(e.payload,'$.shot_id')=sh.id AND json_extract(e.payload,'$.script_id')=p.script_id
                        AND ((e.kind='price_waiting' AND json_extract(e.payload,'$.segment_version')=s.version
                              AND json_extract(e.payload,'$.segment_script_id')=s.script_id)
                             OR (e.kind='budget_blocked' AND s.issue='视频重做预算不足，其他工作可继续'
                                 AND NOT EXISTS (SELECT 1 FROM events bw WHERE bw.kind='budget_waiting'
                                     AND json_extract(bw.payload,'$.shot_id')=sh.id
                                     AND json_extract(bw.payload,'$.script_id')=p.script_id
                                     AND json_extract(bw.payload,'$.segment_version')=s.version
                                     AND json_extract(bw.payload,'$.segment_script_id')=s.script_id))
                             OR (e.kind='budget_waiting' AND json_extract(e.payload,'$.segment_version')=s.version
                                 AND json_extract(e.payload,'$.segment_script_id')=s.script_id))))
            )))"""
        params=()
        if segment_id is not None:
            sql+=' AND s.id=?';params=(segment_id,)
        return bool(db.execute(sql+' LIMIT 1',params).fetchone())

    @staticmethod
    def can_continue_segment(db, segment):
        if not segment:return False
        if segment['status']=='blocked' and not (segment['stage']=='视频' and segment['issue'] in
                ('视频价格待核实，其他工作可继续','视频重做预算不足，其他工作可继续')):
            return False
        return Store.has_segment_work(db,segment['id'])

    @staticmethod
    def has_price_or_budget_wait(db):
        return bool(db.execute("""SELECT 1 FROM segments s JOIN project p
            WHERE s.paused=0 AND (s.issue='视频重做预算不足，其他工作可继续'
            OR EXISTS (SELECT 1 FROM events e WHERE e.kind='price_waiting' AND e.state='pending'
                AND json_extract(e.payload,'$.script_id')=p.script_id
                AND json_extract(e.payload,'$.segment_id')=s.id
                AND json_extract(e.payload,'$.segment_version')=s.version
                AND json_extract(e.payload,'$.segment_script_id')=s.script_id))
            LIMIT 1""").fetchone())

    @staticmethod
    def production_fingerprint(db):
        """Measure production progress without counting the Codex process itself."""
        queries=("SELECT id,position,start,end,stage,status,version,script_id FROM segments ORDER BY id",
                 "SELECT id,segment_id,position,engine_id FROM shots ORDER BY id",
                 "SELECT DISTINCT segment_id,shot_id,kind,path,script_id,segment_version,state,review FROM assets ORDER BY segment_id,shot_id,kind,path,script_id,segment_version,state,review",
                 "SELECT r.segment_id,r.shot_id,r.stage,r.script_id,r.segment_version,r.verdict FROM reviews r JOIN (SELECT MAX(rowid) AS latest FROM reviews GROUP BY segment_id,shot_id,stage,script_id,segment_version) x ON r.rowid=x.latest ORDER BY r.segment_id,r.shot_id,r.stage,r.script_id,r.segment_version",
                 "SELECT DISTINCT segment_id,shot_id,kind,state,issue_key FROM jobs WHERE kind!='codex' AND state!='cancelled' ORDER BY segment_id,shot_id,kind,state,issue_key")
        payload=[[tuple(row) for row in db.execute(query)] for query in queries]
        held = [s[0] for s in db.execute('SELECT id FROM segments WHERE paused=1 ORDER BY id')]
        if held:payload.append(held)
        cut_finding=db.execute("SELECT id FROM events WHERE kind='cut_finding' ORDER BY rowid DESC LIMIT 1").fetchone()
        if cut_finding:payload.append(cut_finding[0])
        segments=[dict(x) for x in db.execute('SELECT id,script_id FROM segments ORDER BY id')]
        payload.append(Store.current_segment_scripts(db,segments))
        versions={s['id']:s['script_id'] for s in segments}
        current_script=db.execute('SELECT script_id FROM project').fetchone()['script_id']
        writes={}
        for row in db.execute("SELECT kind,payload FROM events WHERE kind IN ('storyboard_write','creative_write') AND state='completed' ORDER BY rowid DESC"):
            info=json.loads(row['payload']);segment_id=info.get('segment_id')
            if row['kind']=='creative_write':
                if info.get('script_id')==current_script:writes.setdefault('creative:'+info.get('target','creative.json'),info.get('after_sha256'))
            elif segment_id in versions and info.get('script_id')==versions[segment_id]:
                writes.setdefault('storyboard:'+segment_id,info.get('after_sha256'))
        for row in db.execute("SELECT payload FROM events WHERE kind='art_ref_select' AND state='completed' ORDER BY rowid DESC"):
            info=json.loads(row['payload'])
            if info.get('script_id')==current_script and info.get('asset_id'):
                writes.setdefault('reference-selection:'+info['asset_id'],[info.get('candidate_id'),info.get('asset_sha256')])
        for row in db.execute("SELECT payload FROM events WHERE kind='art_frame_select' AND state='completed' ORDER BY rowid DESC"):
            info=json.loads(row['payload']);segment_id=info.get('segment_id')
            if segment_id in versions and info.get('script_id')==versions[segment_id] and info.get('shot_id'):
                writes.setdefault('frame-selection:'+info['shot_id'],[info.get('candidate_id'),info.get('asset_sha256')])
        segment_versions={r['id']:r['version'] for r in db.execute('SELECT id,version FROM segments')}
        for row in db.execute("SELECT payload FROM events WHERE kind='art_import' AND state='completed' ORDER BY rowid DESC"):
            info=json.loads(row['payload']);request=info.get('request',{});candidate=info.get('candidate',{})
            segment_id=request.get('segment_id');scope=request.get('scope')
            valid=(scope=='reference' and request.get('script_id')==current_script) or (
                scope=='frame' and segment_id in versions and request.get('script_id')==versions[segment_id]
                and request.get('version')==segment_versions[segment_id])
            if valid and request.get('asset_id'):
                writes.setdefault('image-import:'+scope+':'+request['asset_id'],[candidate.get('id'),candidate.get('sha256')])
        for row in db.execute("SELECT payload FROM events WHERE kind='engine_review' AND state='completed' ORDER BY rowid DESC"):
            info=json.loads(row['payload'])
            if info.get('script_id')!=current_script:
                continue
            sid = info.get('segment_id')
            if sid and info.get('version')!=segment_versions.get(sid):
                continue
            key = 'engine-review:' + str(info.get('stage')) + ':' + str(sid)
            writes.setdefault(key,info.get('result_binding') or info.get('request_fingerprint'))
        payload.append(writes)
        plan=db.execute("SELECT payload FROM events WHERE kind='production_plan' AND state='completed' AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1",(current_script,)).fetchone()
        if plan:
            info=json.loads(plan['payload']);payload.append({'production_plan':info.get('plan_sha256')})
        return hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

    @staticmethod
    def old_video_can_improve_preview(db,path,project,job):
        """Only identify a possible improvement; the consumer must verify the take."""
        segment=db.execute('SELECT * FROM segments WHERE id=?',(job['segment_id'],)).fetchone()
        shot=db.execute('SELECT engine_id FROM shots WHERE id=? AND segment_id=?',(job['shot_id'],job['segment_id'])).fetchone()
        if not segment or not shot or not shot['engine_id'] or not job['engine_take']:return False
        if (segment['version'],segment['script_id'])==(job['segment_version'],job['script_id']):return False
        try:
            from .engine import project_engine_dir
            root=path.resolve();engine=project_engine_dir({**dict(project),'path':str(path)})
            tasks=(engine/'tasks.json').resolve()
            if not tasks.is_relative_to(root) or not tasks.is_file() or tasks.stat().st_size>2*1024*1024:return False
            takes=json.loads(tasks.read_text(encoding='utf-8')).get('takes')
            if not isinstance(takes,list):return False
            matches=[take for take in takes if isinstance(take,dict) and take.get('id')==job['engine_take'] and take.get('shot_id')==shot['engine_id']]
            if len(matches)!=1 or matches[0].get('status') not in ('downloaded','approved'):return False
            media=(engine/matches[0]['file']).resolve()
            if not media.is_relative_to(root) or not media.is_file():return False
            relative=str(media.relative_to(root))
            if not db.execute("""SELECT 1 FROM assets WHERE kind='video' AND shot_id=? AND segment_id=?
                AND segment_version=? AND script_id=? AND path=? LIMIT 1""",
                (job['shot_id'],job['segment_id'],job['segment_version'],job['script_id'],relative)).fetchone():return False
        except (OSError,ValueError,TypeError,AttributeError,KeyError,RuntimeError):return False
        for asset in db.execute("""SELECT path FROM assets WHERE kind='video' AND shot_id=? AND segment_version=?
            AND script_id=? AND state IN ('candidate','selected')""",(job['shot_id'],segment['version'],segment['script_id'])):
            if asset_file_present(path,asset['path']) is True:return False
        preview=db.execute("""SELECT path FROM assets WHERE kind='preview' AND script_id=?
            AND state IN ('candidate','selected') ORDER BY rowid DESC LIMIT 1""",(project['script_id'],)).fetchone()
        if not preview or asset_file_present(path,preview['path']) is not True:return False
        try:
            root=path.resolve();manifest=(root/preview['path']).resolve().with_suffix('.json').resolve()
            if not manifest.is_relative_to(root) or not manifest.is_file() or manifest.stat().st_size>2*1024*1024:return False
            data=json.loads(manifest.read_text(encoding='utf-8'));clips=data.get('clips')
            if data.get('preview') is not True or not isinstance(clips,list):return False
            matches=[clip for clip in clips if isinstance(clip,dict) and clip.get('shot')==shot['engine_id']]
            return len(matches)==1 and matches[0].get('placeholder') is True
        except (OSError,ValueError,TypeError,AttributeError,RuntimeError):return False

    def video_result_event(self, db, job, state, path=None):
        project = db.execute('SELECT * FROM project').fetchone()
        segment = db.execute('SELECT * FROM segments WHERE id=?', (job['segment_id'],)).fetchone()
        if project['legacy'] or not segment:return
        if segment['version'] != job['segment_version'] or segment['script_id'] != job['script_id']:
            if state=='completed' and path and self.old_video_can_improve_preview(db,path,project,job):
                event_id='old-video-preview-'+job['id']
                if not db.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone():
                    preview=db.execute("""SELECT id FROM assets WHERE kind='preview' AND script_id=? AND state IN ('candidate','selected')
                        ORDER BY rowid DESC LIMIT 1""",(project['script_id'],)).fetchone()
                    self.event(db,'local_continuation',{'project_id':project['id'],'script_id':project['script_id'],
                        'reason':'旧视频可替换预览占位','job_id':job['id'],'segment_ids':[job['segment_id']],
                        'preview_asset_id':preview['id']},'pending',event_id)
            return
        # A provisional preview can contain a waiting-status explanation. A
        # terminal receipt changes that explanation even if no asset is added
        # (for example, an explicitly rejected video). Preserve the old file
        # as history and let the result continuation decide the next preview.
        self.invalidate_previews(db)
        self.event(db, 'video_result', {'segment_id':job['segment_id'], 'version':job['segment_version'],
                                        'script_id':job['script_id'], 'job_id':job['id'], 'result':state}, 'pending')
        # This callback stays pending during the hold. A verified take can
        # nevertheless unblock a different, active segment's action match.
        if (segment['paused'] and state=='completed' and not project['paused'] and project['state']!='讨论'
                and project['script_id'] and not run_control.terminal(db) and not run_control.current_handoff(db)
                and db.execute("SELECT 1 FROM events WHERE id=? AND kind='video_download_verified' AND state='recorded'",
                               ('video-download-'+job['id'],)).fetchone()):
            from .scheduler import _queue_ready
            _queue_ready(self,db,project,job,dict(outcome='done'),{},after_video=job['id'])

    def _record_draft(self, db, sid, content, note, base_script, base, restore_from=None):
        conflict = base_script != base
        if not isinstance(content, str) or not content.strip():
            raise ValueError('剧本不能为空')
        db.execute('INSERT INTO scripts(id,content,state,note,created,base_script) VALUES(?,?,?,?,?,?)',
                   (sid, content.strip(), 'conflict' if conflict else 'draft', note, now(), base_script))
        if not conflict:
            db.execute("UPDATE project SET state='讨论'")
            run_control.retire_handoffs(db)
        self.event(db, 'script_draft_conflict' if conflict else 'script_draft',
                   {'script_id':sid,'base_script':base_script,'current_script':base,'restored_from':restore_from})
        self.touch(db)

    def save_draft(self, project_id, content, note='', *, restore_from=None,base_script=...,client=False):
        path = self.path_for(project_id)
        sid = uid('v')
        with self.connect(path, True) as db:
            base = db.execute('SELECT script_id FROM project').fetchone()[0]
            if base_script is ...:
                if client and base:
                    raise Conflict('请带上开始写作时的 --base-script <正式版本ID>；当时尚未定稿请填 none。若不确定，请先查看 status 对照内容。')
                base_script=base
            if base_script is not None and (not isinstance(base_script,str) or
                    not db.execute('SELECT 1 FROM scripts WHERE id=?',(base_script,)).fetchone()):
                raise Conflict('草稿基线不属于本项目，请核对开始写作时的正式版本')
            conflict=base_script!=base
            if restore_from is not None:
                source = db.execute('SELECT content FROM scripts WHERE id=?', (restore_from,)).fetchone()
                if not source or restore_from == base:
                    raise Conflict('请选择要另存的历史剧本版本')
                content = source['content']
            self._record_draft(db, sid, content, note, base_script, base, restore_from)
        if client:
            result={'id':sid,'conflict':conflict,'base_script':base_script,'current_script':base}
            if conflict:result['message']='定稿已变化，已另存冲突稿，当前制作继续。请对照最新定稿合并后另存并重新确认。'
            return result
        return sid

    def adopt_script(self, project_id, script_id, version, automation_enabled):
        """Confirm the draft and production state the user reviewed on the board."""
        from .runtime_settings import expected_automation
        if not isinstance(script_id,str) or not script_id.strip() or type(version) is not int or version<1:
            raise ValueError('需要草稿 ID 和当前项目版本')
        # Concurrent clicks and retries of the same dialog have one local handoff.
        key = 'e' + hashlib.sha256(f'adopt:{project_id}:{script_id}:{version}'.encode()).hexdigest()[:32]
        with expected_automation(automation_enabled):
            return self.confirm_script(project_id, script_id, key, adopt_version=version)

    def confirm_script(self, project_id, script_id, request_key, *, adopt_version=None):
        if not request_key:
            raise ValueError('需要操作 ID')
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            project = db.execute('SELECT * FROM project').fetchone()
            if project['legacy']:
                raise Conflict('旧项目仍在安全核对阶段，不能启动自动制作')
            if adopt_version is not None:
                from .single_run import policy
                if getattr(self,'only_project',None) or policy(db):
                    raise Conflict('单次执行项目不支持在工作台采纳剧本')
            existing = db.execute('SELECT id,kind,payload FROM events WHERE id=?', (request_key,)).fetchone()
            if existing:
                if existing['kind'] != 'script_confirmed' or json.loads(existing['payload']).get('script_id') != script_id:
                    raise Conflict('操作 ID 已用于其他版本')
                if adopt_version is not None and (project['script_id'] != script_id or project['state']=='讨论'):
                    raise Conflict('已有新版剧本，请刷新后核对')
                return existing['id']
            if adopt_version is not None:
                if project['version'] != adopt_version or project['state'] != '讨论':
                    raise Conflict('项目状态已变化，请刷新后重新确认')
                latest = db.execute("""SELECT id FROM scripts WHERE state='draft' AND base_script IS ?
                    ORDER BY created DESC,rowid DESC LIMIT 1""", (project['script_id'],)).fetchone()
                if not latest or latest['id'] != script_id:
                    raise Conflict('只能采纳当前讨论稿，请刷新后核对最新版本')
            script = db.execute('SELECT * FROM scripts WHERE id=?', (script_id,)).fetchone()
            if script and script['state']=='conflict':
                raise Conflict('定稿已变化，冲突稿不能直接确认。请对照当前定稿合并后另存草稿。')
            if not script or script['state'] != 'draft':
                raise ValueError('剧本版本不存在')
            if script['base_script'] != project['script_id']:
                raise Conflict('草稿所依据的定稿已变化，不能覆盖新定稿。若要采用旧稿，请先用 restore-draft 另存并核对。')
            run_control.retire_handoffs(db)
            db.execute("UPDATE scripts SET state='historical' WHERE state='confirmed'")
            db.execute("UPDATE scripts SET state='confirmed' WHERE id=?", (script_id,))
            db.execute("UPDATE project SET script_id=?,state='剧本确定'", (script_id,))
            if project['script_id'] and project['script_id'] != script_id:
                db.execute("UPDATE assets SET state='needs_review' WHERE kind='reference' AND segment_id IS NULL AND state IN ('selected','candidate')")
                self.invalidate_previews(db)
            if project['script_id'] and db.execute('SELECT 1 FROM segments LIMIT 1').fetchone():
                previous = db.execute("SELECT payload FROM events WHERE kind='script_impact_pending' AND state='pending' ORDER BY rowid DESC LIMIT 1").fetchone()
                base_script = json.loads(previous['payload'])['base_script'] if previous else project['script_id']
                db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='script_impact_pending' AND state='pending'", (now(),))
                self.event(db, 'script_impact_pending', {'base_script':base_script,'script_id':script_id}, 'pending')
                db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='script_sync_pending' AND state='pending'", (now(),))
                self.event(db, 'script_sync_pending', {'script_id':script_id}, 'pending')
            # Only new confirmations opt in. Never infer that an old Bot handoff was not delivered.
            self.event(db, 'script_confirmed', {'project_id':project_id,'script_id':script_id,'dispatch':'local'}, 'pending', request_key)
            self.touch(db)
        return request_key

    def apply_script_impact(self, project_id, script_id, affected, note, expected_segments=None, expected_fingerprint=None):
        """Record Codex's comparison of a user-confirmed revision before new production."""
        if not isinstance(affected, list) or not str(note or '').strip():
            raise ValueError('需提供受影响段落列表和比较说明')
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            if p['legacy'] or p['paused'] or p['state'] == '讨论' or p['script_id'] != script_id:
                raise Conflict('项目暂停、正在讨论或剧本版本已变化')
            events = db.execute("SELECT * FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchall()
            event = next((e for e in events if json.loads(e['payload']).get('script_id') == script_id), None)
            if not event:
                raise Conflict('当前剧本没有待处理的版本比较')
            if expected_segments is not None:
                if not isinstance(expected_segments,dict) or any(not isinstance(k,str) or type(v) is not int for k,v in expected_segments.items()):
                    raise ValueError('段落版本快照格式无效')
                current={s['id']:s['version'] for s in db.execute('SELECT id,version FROM segments')}
                if current!=expected_segments:
                    raise Conflict('比较期间段落或版本已变化，请重新读取并比较剧本影响')
            if expected_fingerprint is not None and self.impact_fingerprint(db,path,p)!=expected_fingerprint:
                raise Conflict('比较期间镜头、素材或创作文件已变化，请重新读取并比较剧本影响')
            ids = list(dict.fromkeys(affected))
            segments = [db.execute('SELECT * FROM segments WHERE id=?', (x,)).fetchone() for x in ids]
            if any(s is None for s in segments):
                raise ValueError('受影响段落不存在')
            released=False
            for segment in segments:
                released=released or any(amount(row['cost'])>0 for row in db.execute("SELECT cost FROM jobs WHERE segment_id=? AND kind='video_retake' AND state='queued'",(segment['id'],)))
                db.execute("UPDATE segments SET script_id=?,version=version+1,stage=CASE WHEN stage='剧本' THEN '剧本' ELSE '分镜' END,status='pending',video_issue='',issue=? WHERE id=?",
                           (script_id, '新版剧本影响此段，原素材待核对', segment['id']))
                db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('selected','candidate')", (segment['id'],))
                db.execute("UPDATE jobs SET state='cancelled',detail='剧本变化，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'", (now(),segment['id']))
            db.execute("UPDATE events SET state='completed',updated=? WHERE id=?", (now(),event['id']))
            if ids:self.invalidate_previews(db)
            self.event(db, 'script_impact_reviewed', {'script_id':script_id,'base_script':json.loads(event['payload'])['base_script'],
                                                       'affected':ids,'note':str(note).strip()})
            if released:
                self.resume_affordable_queued_retakes(db,project_id)
                self.reconsider_budget_waits(db,project_id)
            self.touch(db)

    def revision_context(self, project_id):
        """Capture the inputs a Codex-authored script revision must compare."""
        path=self.path_for(project_id)
        with self.connect(path) as db:
            db.execute('BEGIN')
            project=db.execute('SELECT * FROM project').fetchone()
            if not project or project['legacy'] or project['state']=='讨论' or not project['script_id']:
                raise Conflict('项目尚无可修订的正式剧本')
            versions={row['id']:row['version'] for row in db.execute('SELECT id,version FROM segments')}
            return {'base_script':project['script_id'],'expected_segments':versions,
                    'expected_fingerprint':self.impact_fingerprint(db,path,project)}

    def revise_script(self, project_id, base_script, content, note, affected, expected_segments=None, expected_fingerprint=None):
        """Record a Codex-authored revision without manufacturing another user confirmation."""
        content = str(content or '').strip()
        note = str(note or '').strip()
        if not content or not note or not isinstance(affected, list) or not affected:
            raise ValueError('自主修订需提供剧本、修改说明和受影响段落')
        path = self.path_for(project_id); sid = uid('v')
        with self.connect(path, True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            if p['legacy'] or p['paused'] or p['state'] == '讨论' or p['script_id'] != base_script:
                raise Conflict('项目暂停、正在讨论或剧本版本已变化')
            from .engine import project_engine_dir
            workflow=project_engine_dir({**dict(p),'path':str(path)})/'workflow.json'
            if workflow.is_symlink():raise Conflict('无法核对引擎停止状态')
            if workflow.is_file():
                try:
                    state=json.loads(workflow.read_text(encoding='utf-8'))
                    if not isinstance(state,dict):raise ValueError('invalid workflow')
                    if state.get('hold'):raise Conflict('引擎停止标记仍生效')
                except (OSError,ValueError,TypeError) as exc:
                    if isinstance(exc,Conflict):raise
                    raise Conflict('无法核对引擎停止状态') from exc
            if db.execute("SELECT 1 FROM events WHERE kind='script_sync_pending' AND state='pending'").fetchone():
                raise Conflict('上一版剧本尚未同步到引擎')
            if db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
                raise Conflict('上一版剧本的影响范围尚未核对')
            if expected_segments is not None:
                if not isinstance(expected_segments,dict) or any(not isinstance(k,str) or type(v) is not int for k,v in expected_segments.items()):
                    raise ValueError('段落版本快照格式无效')
                current={row['id']:row['version'] for row in db.execute('SELECT id,version FROM segments')}
                if current!=expected_segments:raise Conflict('修订期间段落或版本已变化，请重新比较影响')
            if expected_fingerprint is not None and self.impact_fingerprint(db,path,p)!=expected_fingerprint:
                raise Conflict('修订期间镜头、素材或创作文件已变化，请重新比较影响')
            ids = list(dict.fromkeys(affected))
            segments = [db.execute('SELECT * FROM segments WHERE id=?', (x,)).fetchone() for x in ids]
            if any(s is None for s in segments):
                raise ValueError('受影响段落不存在')
            db.execute("UPDATE scripts SET state='historical' WHERE state='confirmed'")
            db.execute("INSERT INTO scripts(id,content,state,note,created) VALUES(?,?,?,?,?)", (sid, content, 'confirmed', note, now()))
            run_control.retire_handoffs(db)
            db.execute("UPDATE project SET script_id=?,state='制作中'", (sid,))
            db.execute("UPDATE assets SET state='needs_review' WHERE kind='reference' AND segment_id IS NULL AND state IN ('selected','candidate')")
            self.invalidate_previews(db)
            released=False
            for segment in segments:
                released=released or any(amount(row['cost'])>0 for row in db.execute("SELECT cost FROM jobs WHERE segment_id=? AND kind='video_retake' AND state='queued'",(segment['id'],)))
                db.execute("UPDATE segments SET script_id=?,version=version+1,stage=CASE WHEN stage='剧本' THEN '剧本' ELSE '分镜' END,status='pending',video_issue='',issue=? WHERE id=?",
                           (sid, '剧本已修订，下游素材待核对', segment['id']))
                db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('selected','candidate')", (segment['id'],))
                db.execute("UPDATE jobs SET state='cancelled',detail='剧本变化，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'", (now(),segment['id']))
            self.event(db, 'script_revision', {'base_script':base_script,'script_id':sid,'note':note,'affected':ids})
            self.event(db, 'script_sync_pending', {'script_id':sid}, 'pending')
            # The current Codex job is bound to base_script and must stop on
            # revision. Persist a new-version continuation even while that
            # job is active; claiming waits for both its exit and script sync.
            self.event(db,'local_continuation',{'project_id':project_id,'script_id':sid,
                'reason':'自主修订后续作','segment_ids':ids,'base_script':base_script,
                'fingerprint':self.production_fingerprint(db),'attempt':1},'pending','revision-continuation-'+sid)
            if released:
                self.resume_affordable_queued_retakes(db,project_id)
                self.reconsider_budget_waits(db,project_id)
            self.touch(db)
        return sid

    def set_paused(self, project_id, paused):
        if type(paused) is not bool:
            raise ValueError('暂停状态必须是布尔值 true 或 false')
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            if not paused and project['legacy']:
                raise Conflict('旧项目尚未完成接入核对，不能继续自动制作')
            if not paused and run_control.terminal(db):
                raise Conflict('单次执行已结束，不允许重新启动')
            if bool(project['paused'])==paused:
                return
            if not paused and project['paused']:
                from .engine import project_engine_dir
                workflow=project_engine_dir({**dict(project),'path':str(path)})/'workflow.json'
                if workflow.is_file():
                    try:hold=json.loads(workflow.read_text(encoding='utf-8')).get('hold')
                    except (OSError,ValueError,AttributeError) as exc:
                        raise Conflict('无法读取引擎停止状态，请先核对') from exc
                    if hold:
                        raise Conflict('引擎停止标记仍生效，请先核对停止原因和已有任务')
                migration=db.execute("SELECT payload FROM events WHERE kind='legacy_migrated' ORDER BY rowid DESC LIMIT 1").fetchone()
                if migration:
                    try:held_at_migration=bool(json.loads(migration['payload']).get('hold_preserved'))
                    except (ValueError,TypeError,AttributeError) as exc:raise Conflict('无法读取迁移基线，请先核对') from exc
                    if held_at_migration:
                        from .hold_reconcile import matches
                        release=db.execute("SELECT payload FROM events WHERE kind='hold_release_reconciled' ORDER BY rowid DESC LIMIT 1").fetchone()
                        try:verified=bool(release and matches(path,json.loads(release['payload'])))
                        except (ValueError,TypeError):verified=False
                        if not verified:raise Conflict('迁移时保留的引擎停止标记已被外部移除，请先核对原项目状态')
            db.execute("UPDATE project SET paused=?,state=CASE WHEN ?=0 AND state='已接入·暂停' THEN '已接入·待处理' ELSE state END", (int(bool(paused)),int(bool(paused))))
            if not paused:
                from .segment_control import resume_if_needed
                resume_if_needed(self, db, project, '用户恢复项目')
            self.event(db, 'paused' if paused else 'resumed', {})
            self.touch(db)

    def set_budget(self, project_id, value):
        new_budget = str(amount(value)); path = self.path_for(project_id)
        with self.connect(path, True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            if amount(new_budget)==amount(p['budget']):return
            increased=amount(new_budget)>amount(p['budget'])
            db.execute('UPDATE project SET budget=?', (new_budget,))
            db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='budget_sync_pending' AND state='pending'", (now(),))
            if not p['legacy']:
                self.event(db, 'budget_sync_pending', {'budget':new_budget}, 'pending')
            if increased:
                self.resume_affordable_queued_retakes(db,project_id)
                self.reconsider_budget_waits(db,project_id)
            cleared=db.execute("""UPDATE segments SET status='pending',issue=''
                WHERE issue='视频重做预算不足，其他工作可继续' AND NOT EXISTS (
                    SELECT 1 FROM jobs j WHERE j.segment_id=segments.id AND j.kind='video_retake'
                    AND j.state='queued' AND j.segment_version=segments.version AND j.script_id=segments.script_id
                    AND CASE WHEN json_valid(j.detail) THEN COALESCE(json_extract(j.detail,'$.blocked_reason'),'') ELSE j.detail END LIKE '%预算不足%')""").rowcount if increased else 0
            if increased and not db.execute("SELECT 1 FROM segments WHERE issue='视频重做预算不足，其他工作可继续' LIMIT 1").fetchone():
                db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='budget_blocked' AND state IN ('pending','delivery_unknown','delivery_rejected','accepted')", (now(),))
            if cleared and not p['legacy'] and not p['paused'] and p['state']!='讨论' and p['script_id']:
                active=db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown') LIMIT 1").fetchone()
                from .local_claim import next_event
                pending=next_event(db,ready=False)
                handoff=run_control.current_handoff(db)
                if p['state']=='预览完成':db.execute("UPDATE project SET state='制作中'")
                if not active and not pending and not handoff:
                    self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                               'fingerprint':self.production_fingerprint(db),'attempt':1,'reason':'预算增加'},'pending')
            self.event(db, 'budget_changed', {'budget':new_budget})
            self.touch(db)

    def set_video_settings(self, project_id, model, resolution):
        from .settings import validate
        model,resolution=validate(model,resolution)
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            if project['legacy']:
                raise Conflict('旧项目尚未完成接入核对')
            if db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND state IN ('queued','submitting')").fetchone():
                raise Conflict('有视频任务正排队或提交，请等待后再修改模型')
            if (project['video_model'],project['video_resolution'])==(model,resolution):
                return
            from .single_run import policy
            if policy(db):
                raise Conflict('单次执行的授权规格已固定，不能修改视频模型或分辨率')
            db.execute('UPDATE project SET video_model=?,video_resolution=?',(model,resolution))
            db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='video_settings_sync_pending' AND state='pending'",(now(),))
            self.event(db,'video_settings_sync_pending',{'model':model,'resolution':resolution},'pending')
            self.event(db,'video_settings_changed',{'model':model,'resolution':resolution})
            self.touch(db)

    @contextmanager
    def _timeline_write(self, path):
        from .engine import engine_lock, project_engine_dir, sync_duration
        from contextlib import nullcontext
        with self.connect(path) as db:
            project = dict(db.execute('SELECT * FROM project').fetchone())
        root = project_engine_dir(dict(project, path=path)) if project['api_seconds'] else None
        with (engine_lock(root) if root and root.exists() else nullcontext()):
            with self.connect(path, True) as db:
                yield db
                if root:
                    from .api_timing import validate_segments
                    spans = db.execute('SELECT position,start,end FROM segments ORDER BY position').fetchall()
                    project = db.execute('SELECT api_seconds,duration_mode FROM project').fetchone()
                    total = validate_segments(project['api_seconds'], spans)
                    db.execute('UPDATE project SET duration=? WHERE duration!=?', (total,total))
                    if root.exists():
                        sync_duration(root, total, project['api_seconds'], project['duration_mode'])

    def add_segment(self, project_id, data, require_version=False):
        path = self.path_for(project_id)
        with self._timeline_write(path) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            if p['paused'] or p['legacy']:
                raise Conflict('项目已暂停或尚未完成接入核对')
            from .segment_control import require_active
            require_active(db, None)
            if not p['script_id'] or p['state'] == '讨论':
                raise Conflict('先确认剧本')
            if db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
                raise Conflict('新版剧本影响范围尚未核对，不能创建段落')
            if require_version and (not data.get('script_id') or data['script_id']!=p['script_id']):
                raise Conflict('剧本版本已变化或未提供，请重新读取状态')
            if p['api_seconds']:
                from .paper_cut import needs_plan
                from .single_run import policy
                if needs_plan(db, p):
                    raise Conflict('先完成全片纸面分镜，用 paper-cut 一次登记预剪段落')
                if policy(db) and db.execute('SELECT 1 FROM segments').fetchone():
                    raise Conflict('单次执行只允许一个段落')
            position = int(data['position'])
            start, end = float(data['start']), float(data['end'])
            if position < 1 or not 0 <= start < end or not math.isfinite(end) or (not p['api_seconds'] and end > p['duration']):
                raise ValueError('段落顺序或时间无效')
            if db.execute('SELECT 1 FROM segments WHERE position=?', (position,)).fetchone():
                raise Conflict('段落序号已使用')
            if db.execute('SELECT 1 FROM segments WHERE (position<? AND start>?) OR (position>? AND start<?)',
                          (position, start, position, start)).fetchone():
                raise Conflict('段落序号与起始时间顺序不一致')
            sid = uid('s')
            db.execute('INSERT INTO segments(id,position,title,start,end,stage,status,script_id) VALUES(?,?,?,?,?,?,?,?)',
                       (sid, position, str(data['title']), start, end, '分镜', 'pending', p['script_id']))
            self.invalidate_previews(db)
            db.execute("UPDATE project SET state='制作中'")
            self.event(db, 'segment_created', {'segment_id': sid})
            self.touch(db)
        return sid

    def set_segment_script(self, project_id, segment_id, excerpt, version, script_id, source_start=None, shared_beat=None):
        from .production_script import BEAT, excerpt_span, segment_records
        if not isinstance(excerpt,str) or not excerpt.strip():raise ValueError('段落剧本原文不能为空')
        if shared_beat is not None and (not isinstance(shared_beat,str) or not BEAT.fullmatch(shared_beat)):
            raise ValueError('跨段节拍编号无效')
        excerpt=excerpt.strip()
        with self.connect(self.path_for(project_id),True) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
            if project['paused'] or project['legacy'] or project['state']=='讨论':
                raise Conflict('项目暂停或剧本尚在讨论')
            if not segment or version is None or segment['version']!=int(version) or segment['script_id']!=script_id:
                raise Conflict('段落或剧本版本已变化，请重新核对')
            if segment['stage'] not in ('剧本','分镜'):
                raise Conflict('请先回退到剧本或分镜再修改段落原文')
            script=db.execute('SELECT content FROM scripts WHERE id=?',(script_id,)).fetchone()
            if not script or excerpt not in script['content']:
                raise ValueError('段落原文必须来自该段绑定的剧本版本')
            start,end=excerpt_span(script['content'],excerpt,source_start)
            from .chapters import outlines, require_span
            require_span(outlines(script['content']),start,end)
            payload={'segment_id':segment_id,'script_id':script_id,'excerpt':excerpt,
                     'start':start,'end':end,'shared_beat':shared_beat}
            if (project['script_id']!=script_id and not db.execute(
                    "SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone()):
                # Re-registering an old segment after a local boundary review
                # explicitly uses current beat IDs. Keep the author's offsets.
                payload['beat_script_id']=project['script_id']
                current=db.execute('SELECT content FROM scripts WHERE id=?',(project['script_id'],)).fetchone()
                if current:
                    try:payload['beat_start']=excerpt_span(current['content'],excerpt)[0]
                    except ValueError:pass  # Manifest checks ordered coverage, including repetitions.
            if segment_records(db,[segment]).get(segment_id)==payload:return
            from .paper_cut import needs_plan
            if needs_plan(db, project) and project['script_id'] == segment['script_id']:
                raise Conflict('请通过 paper-cut 同步调整预剪与原文范围')
            self.event(db,'segment_script',payload)
            self.invalidate_passed_review(db,segment,'段落剧本原文已更新，需要重新审查整个段落')
            self.touch(db)

    def update_timeline(self, project_id, changes):
        """Atomically adjust existing segments, preserving their stable IDs."""
        if not isinstance(changes,list) or not changes:raise ValueError('需要段落调整列表')
        with self._timeline_write(self.path_for(project_id)) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            if project['paused'] or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
            from .paper_cut import needs_plan
            if needs_plan(db, project):
                raise Conflict('请用 paper-cut 重新排演和调整预剪时长')
            rows={r['id']:dict(r) for r in db.execute('SELECT * FROM segments')}
            seen=set();updates=[]
            for item in changes:
                if not isinstance(item,dict):raise ValueError('段落调整格式无效')
                sid=item.get('id');old=rows.get(sid)
                if not old or sid in seen:raise ValueError('段落不存在或重复')
                old=old.copy();seen.add(sid)
                if item.get('version')!=old['version'] or item.get('script_id')!=old['script_id']:raise Conflict('段落或剧本版本已变化')
                if old['stage'] not in ('剧本','分镜'):raise Conflict('请先将受影响段落回退到剧本或分镜')
                try:
                    position=int(item['position']);start=float(item['start']);end=float(item['end'])
                except (KeyError,TypeError,ValueError,OverflowError):raise ValueError('段落顺序或时间无效')
                if isinstance(item['position'],bool) or position!=item['position'] or position<1 or not 0<=start<end or not math.isfinite(end) or (not project['api_seconds'] and end>project['duration']):raise ValueError('段落顺序或时间无效')
                title=item.get('title')
                if not isinstance(title,str) or not title.strip():raise ValueError('段落标题不能为空')
                new={'position':position,'start':start,'end':end,'title':title.strip()}
                if any(old[k]!=v for k,v in new.items()):updates.append((old,new))
                rows[sid].update(new)
            ordered=sorted(rows.values(),key=lambda r:r['position'])
            if len({r['position'] for r in ordered})!=len(ordered) or any(a['start']>b['start'] for a,b in zip(ordered,ordered[1:])):
                raise Conflict('段落序号重复或与起始时间顺序不一致')
            for old,new in updates:
                sid=old['id']
                db.execute("UPDATE segments SET position=?,title=?,start=?,end=?,version=version+1,status='pending',issue='',video_issue='' WHERE id=?",
                           (new['position'],new['title'],new['start'],new['end'],sid))
                db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('candidate','selected')",(sid,))
                db.execute("UPDATE jobs SET state='cancelled',detail='段落调整，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'",(now(),sid))
                if any(old[k]!=new[k] for k in ('position','start','end')):
                    self.event(db,'segment_script_invalidated',{'segment_id':sid,'script_id':old['script_id'],'reason':'段落顺序或时间已调整，需重新核对原文范围'})
                self.event(db,'segment_updated',{'segment_id':sid,'old':{k:old[k] for k in new},'new':new,'version':old['version']+1})
            if updates:
                self.invalidate_previews(db);self.mark_timeline_sync(db,[old['id'] for old,_ in updates]);self.touch(db)

    def update_shot_order(self, project_id, segment_id, version, script_id, changes):
        if not isinstance(changes,list) or not changes:raise ValueError('需要镜头调整列表')
        with self.connect(self.path_for(project_id),True) as db:
            project=db.execute('SELECT * FROM project').fetchone();segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
            if project['paused'] or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
            if not segment or segment['version']!=version or segment['script_id']!=script_id:raise Conflict('段落或剧本版本已变化')
            if segment['stage'] not in ('剧本','分镜'):raise Conflict('请先回退到剧本或分镜')
            rows={r['id']:dict(r) for r in db.execute('SELECT * FROM shots WHERE segment_id=?',(segment_id,))};seen=set();updates=[]
            for item in changes:
                if not isinstance(item,dict):raise ValueError('镜头调整格式无效')
                shot=item.get('id');old=rows.get(shot)
                if not old or shot in seen:raise ValueError('镜头不存在或重复')
                old=old.copy();seen.add(shot);position=item.get('position');title=item.get('title')
                if type(position) is not int or position<1 or not isinstance(title,str) or not title.strip():raise ValueError('镜头序号或标题无效')
                new={'position':position,'title':title.strip()}
                if any(old[k]!=v for k,v in new.items()):updates.append((old,new))
                rows[shot].update(new)
            if len({r['position'] for r in rows.values()})!=len(rows):raise Conflict('镜头序号重复')
            for old,new in updates:
                db.execute('UPDATE shots SET position=?,title=? WHERE id=?',(new['position'],new['title'],old['id']))
                self.event(db,'shot_updated',{'segment_id':segment_id,'shot_id':old['id'],'old':{'position':old['position'],'title':old['title']},'new':new})
            if updates:
                db.execute("UPDATE segments SET version=version+1,status='pending',issue='',video_issue='' WHERE id=?",(segment_id,))
                db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('candidate','selected')",(segment_id,))
                db.execute("UPDATE jobs SET state='cancelled',detail='镜头顺序调整，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'",(now(),segment_id))
                self.invalidate_previews(db);self.mark_timeline_sync(db,[segment_id]);self.touch(db)

    def mark_timeline_sync(self, db, segment_ids):
        ids=set(segment_ids)
        for row in db.execute("SELECT payload FROM events WHERE kind='timeline_sync_pending' AND state='pending'"):
            ids.update(json.loads(row['payload']).get('segment_ids',[]))
        db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='timeline_sync_pending' AND state='pending'",(now(),))
        self.event(db,'timeline_sync_pending',{'reason':'段落或镜头调整后须核对引擎分镜','segment_ids':sorted(ids)},'pending')

    @staticmethod
    def segment_needs_timeline_sync(db, segment_id):
        for row in db.execute("SELECT payload FROM events WHERE kind='timeline_sync_pending' AND state='pending'"):
            ids=json.loads(row['payload']).get('segment_ids')
            if not ids or segment_id in ids:return True
        return False

    def confirm_timeline_sync(self, project_id, note, segment_id=None):
        if not isinstance(note,str) or not note.strip():raise ValueError('需要记录同步及核对说明')
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            project=dict(db.execute('SELECT * FROM project').fetchone())
            if project['paused'] or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
            pending=db.execute("SELECT id,payload FROM events WHERE kind='timeline_sync_pending' AND state='pending'").fetchall()
            if not pending:return
            ids=set()
            for event in pending:
                segments=json.loads(event['payload']).get('segment_ids')
                if not segments and segment_id:raise Conflict('旧同步记录没有段落范围，请核对全部分镜')
                ids.update(segments or [])
            if segment_id and segment_id not in ids:raise Conflict('该段落没有待同步的分镜')
            checking={segment_id} if segment_id else ids
            from .engine import project_engine_dir
            try:
                data=(project_engine_dir({**project,'path':str(path)})/'shots.json').read_bytes()
                actual=[s.get('id') for s in json.loads(data).get('shots',[])]
            except (OSError,ValueError,TypeError,AttributeError) as exc:raise Conflict('无法读取引擎分镜，请先同步') from exc
            rows=[dict(r) for r in db.execute('SELECT sh.segment_id,sh.engine_id FROM shots sh JOIN segments s ON s.id=sh.segment_id ORDER BY s.position,sh.position,sh.id')]
            target=[r['engine_id'] for r in rows if not checking or r['segment_id'] in checking]
            if checking and not checking.issubset({r['segment_id'] for r in rows}):raise Conflict('受影响段落尚未登记镜头')
            if not target or any(not item for item in target):raise Conflict('受影响段落的镜头尚未完整绑定引擎镜号')
            expected=[r['engine_id'] for r in rows if r['engine_id'] and (r['engine_id'] in actual or not checking or r['segment_id'] in checking)]
            present=set(expected)
            if [item for item in actual if item in present]!=expected:raise Conflict('引擎镜头与看板顺序不一致，请先同步')
            digest=hashlib.sha256(data).hexdigest()
            db.execute("UPDATE events SET state='completed',updated=? WHERE kind='timeline_sync_pending' AND state='pending'",(now(),))
            remaining=ids-checking
            if remaining:self.event(db,'timeline_sync_pending',{'reason':'其余段落仍须核对引擎分镜','segment_ids':sorted(remaining)},'pending')
            self.event(db,'timeline_sync_confirmed',{'sha256':digest,'note':note.strip(),'segment_ids':sorted(checking)});self.touch(db)

    def add_shot(self, project_id, segment_id, data, require_version=False):
        return self._insert_shots(project_id, segment_id, data, [data], require_version)[0]['id']

    def add_shots(self, project_id, segment_id, data):
        """Register only new board IDs. Creative fields and reviews remain separate."""
        rows = data.get('shots')
        if not isinstance(rows, list) or not rows:
            raise ValueError('请提供非空的新镜头数组')
        for index, item in enumerate(rows, 1):
            if (not isinstance(item, dict) or set(item) != {'position', 'title', 'engine_id'}
                    or type(item['position']) is not int or item['position'] > 2**63 - 1
                    or not isinstance(item['title'], str) or not item['title'].strip()
                    or not isinstance(item['engine_id'], str) or not item['engine_id']):
                raise ValueError(f'第 {index} 项只需提供整数 position、非空 title 和 engine_id')
        return self._insert_shots(project_id, segment_id, data, rows, require_version=True)

    def _insert_shots(self, project_id, segment_id, data, rows, require_version):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            project = db.execute('SELECT * FROM project').fetchone()
            if db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
                raise Conflict('新版剧本影响范围尚未核对，不能创建镜头')
            from .segment_control import require_active
            require_active(db, None)
            if project['paused'] or project['legacy'] or project['state']=='讨论':
                raise Conflict('项目已暂停或剧本尚在讨论')
            segment=db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone()
            if not segment:
                raise ValueError('段落不存在')
            if require_version and (type(data.get('version')) is not int or data['version']!=segment['version'] or data.get('script_id')!=segment['script_id']):
                raise Conflict('段落或剧本版本已变化或未提供，请重新读取状态')
            if segment['stage'] not in ('剧本','分镜'):
                raise Conflict('请先将段落回退到剧本或分镜，再添加镜头')
            created = []
            positions = {row[0] for row in db.execute('SELECT position FROM shots WHERE segment_id=?', (segment_id,))}
            if project['api_seconds']:
                from .paper_cut import current, needs_plan
                from .single_run import policy
                if policy(db) and (positions or len(rows) != 1):
                    raise Conflict('单次执行只允许一条原片')
                if needs_plan(db, project):
                    from .engine import project_engine_dir
                    from .paper_cut import creative_ready, matches
                    spans = db.execute('SELECT * FROM segments ORDER BY position').fetchall()
                    if not matches(current(db, project['script_id']), project, spans):
                        raise Conflict('先用 paper-cut 登记全片预剪，再分配原片')
                    root = project_engine_dir(dict(project,path=path))
                    if self.pending_storyboard_write(db) or not creative_ready(db,root,project['script_id']):
                        raise Conflict('先完成当前可拍剧本的 creative 交接，再分配原片')
            for item in rows:
                position = int(item['position'])
                if position < 1 or position in positions:
                    raise Conflict(f'镜头序号无效或已使用：{position}')
                positions.add(position)
                engine_id = item.get('engine_id') or None
                if engine_id and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', str(engine_id)):
                    raise ValueError('引擎镜头 ID 无效')
                if engine_id and db.execute('SELECT 1 FROM shots WHERE engine_id=?', (engine_id,)).fetchone():
                    raise Conflict(f'引擎镜头 ID 已使用：{engine_id}')
                shot = uid('h')
                db.execute('INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,?,?,?,?)',
                           (shot, segment_id, position, str(item['title']), engine_id))
                created.append({'id': shot, 'engine_id': engine_id, 'position': position})
            self.invalidate_passed_review(db,segment,'镜头列表已变化，需要重新审查整个段落')
            self.invalidate_previews(db)
            self.touch(db)
        return sorted(created, key=lambda item: item['position'])

    def rollback(self, project_id, segment_id, target, version, note='', confirm=False):
        path = self.path_for(project_id)
        if target not in STAGES:
            raise ValueError('阶段无效')
        with self.connect(path, True) as db:
            self._rollback_tx(db, segment_id, target, version, note, confirm)

    def _rollback_tx(self, db, segment_id, target, version, note, confirm, *, repair=None):
        """Share version checks and invalidation. The active repair worker owns its next step."""
        actions = board_read.allowed_actions(db, db.execute('SELECT legacy FROM project').fetchone())
        if not actions['rollback']:
            raise Conflict(actions['rollback_reason'])
        s = db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone()
        if not s:
            raise ValueError('段落不存在')
        if int(version) != s['version']:
            raise Conflict('状态已改变，请刷新后重试')
        if STAGES.index(target) >= STAGES.index(s['stage']):
            raise Conflict('只能回退到之前的阶段')
        running_video = db.execute("SELECT 1 FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND state IN ('submitting','submitted','running','unknown')", (segment_id,)).fetchone()
        if running_video and confirm is not True:
            raise Conflict('视频正在生成且无法撤回，请确认后回退')
        db.execute("UPDATE segments SET stage=?,status='pending',version=version+1,issue='',video_issue='' WHERE id=?", (target, segment_id))
        self.invalidate_previews(db)
        db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND state IN ('selected','candidate')", (segment_id,))
        db.execute("UPDATE jobs SET state='cancelled',detail='段落回退，未提交的旧版视频任务已取消',updated=? WHERE segment_id=? AND kind IN ('video','video_retake') AND state='queued'", (now(),segment_id))
        for row in db.execute("SELECT id,payload FROM events WHERE kind='rollback_requested' AND state='pending'").fetchall():
            if json.loads(row['payload']).get('segment_id') == segment_id:
                db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?", (now(), row['id']))
        if repair is None:
            self.event(db, 'rollback_requested', {'segment_id': segment_id, 'target': target, 'note': str(note), 'version': version + 1}, 'pending')
        else:
            self.event(db, 'stage_repair', repair, 'recorded', repair['id'])
        self.touch(db)

    @staticmethod
    def storyboard_hash(db, path, project, segment_id, shot_id=None, required=False):
        from .engine import project_engine_dir
        file=project_engine_dir({**dict(project),'path':str(path)})/'shots.json'
        if not file.is_file():
            if required:raise Conflict('引擎分镜尚未生成，不能记录通过审查')
            return None
        rows=db.execute('SELECT id,engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment_id,)).fetchall()
        if shot_id:rows=[r for r in rows if r['id']==shot_id]
        ids=[r['engine_id'] for r in rows]
        if not ids or any(not value for value in ids):
            if required:raise Conflict('审查对象尚未完整绑定引擎镜号')
            return None
        try:
            items=json.loads(file.read_text(encoding='utf-8')).get('shots',[])
            selected=[item for item in items if item.get('id') in ids]
        except (OSError,ValueError,TypeError,AttributeError) as exc:raise Conflict('无法读取引擎分镜，请先核对') from exc
        if [item.get('id') for item in selected]!=ids:
            if required:raise Conflict('引擎分镜与看板镜头不一致，请先同步')
            return None
        # Bind creative inputs, not fields written by normal media production.
        # Media selection, first-frame approval and audio are reviewed by their
        # own stages; changing the planned duration or action remains significant.
        output_fields={'first_frame','frame_history','art_refs','selected_take','speech','timeline'}
        def creative(item):
            return {key:value for key,value in item.items() if key not in output_fields}
        # A segment review also covers its cuts to the adjacent shots.  Changes
        # outside those boundaries must not invalidate unrelated segments.
        reviewed = [creative(item) for item in selected]
        if not shot_id:
            indexes=[i for i,item in enumerate(items) if item.get('id') in ids]
            first,last=indexes[0],indexes[-1]
            reviewed={'shots':reviewed,'previous':creative(items[first-1]) if first else None,
                      'next':creative(items[last+1]) if last+1<len(items) else None}
            # A cut may change without either shot changing. Bind only the
            # relevant plan edges; a remote scene's rewrite must not stale this one.
            config=file.parent/'project.json'
            try:
                if config.is_file() and json.loads(config.read_text(encoding='utf-8')).get('creative_version')==2:
                    source=file.parent/'workflow.json'
                    plan=(json.loads(source.read_text(encoding='utf-8')).get('plan') or {}) if source.is_file() else {}
                    reviewed['handoffs']=[edge for edge in plan.get('handoffs',[])
                                          if edge.get('from') in ids or edge.get('to') in ids]
            except (OSError,ValueError,TypeError,AttributeError) as exc:
                raise Conflict('无法核对分镜的接切计划，请检查项目和制作计划') from exc
        return 'storyboard-v2:'+hashlib.sha256(json.dumps(reviewed,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

    @staticmethod
    def storyboard_review_problem(db, path, project, segment):
        """Verify the latest approved storyboard for a downstream segment."""
        review = db.execute("""SELECT verdict,engine_hash FROM reviews
            WHERE segment_id=? AND shot_id IS NULL AND stage='分镜' AND script_id=?
              AND segment_version<? ORDER BY rowid DESC LIMIT 1""",
            (segment['id'],segment['script_id'],segment['version'])).fetchone()
        if not review or review['verdict'] != 'pass' or not review['engine_hash']:
            return '缺少可核对的分镜通过记录，需回退并重新审查'
        try:
            current=Store.storyboard_hash(db,path,project,segment['id'],required=True)
        except (ValueError,OSError):
            return '引擎分镜无法核对，需回退并重新审查'
        if current != review['engine_hash']:
            return '分镜或相邻交接在通过后发生变化，需回退并重新审查'
        return ''

    @staticmethod
    def require_downstream_shot_reviews(db,path,project,segment):
        overall=db.execute("""SELECT rowid AS seq,segment_version FROM reviews
            WHERE segment_id=? AND shot_id IS NULL AND stage='分镜' AND script_id=?
              AND segment_version<? ORDER BY rowid DESC LIMIT 1""",
            (segment['id'],segment['script_id'],segment['version'])).fetchone()
        if not overall:raise Conflict('缺少分镜整段审查，需回退并重新审查')
        for shot in db.execute('SELECT id,engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],)):
            review=db.execute("""SELECT rowid AS seq,verdict,engine_hash FROM reviews WHERE segment_id=? AND shot_id=?
                AND stage='分镜' AND script_id=? AND segment_version=? ORDER BY rowid DESC LIMIT 1""",
                (segment['id'],shot['id'],segment['script_id'],overall['segment_version'])).fetchone()
            if not review or review['verdict']!='pass' or review['seq']>overall['seq'] or not review['engine_hash']:
                raise Conflict(f"{shot['engine_id'] or '未绑定镜号'} 缺少有效逐镜分镜审查，需回退并重新审查")
            if review['engine_hash']!=Store.storyboard_hash(db,path,project,segment['id'],shot['id'],required=True):
                raise Conflict(f"{shot['engine_id'] or '未绑定镜号'} 分镜审查后已变化，需回退并重新审查")

    @staticmethod
    def video_review_hash(db,path,segment,shot_id):
        """Bind a shot review to the actual current candidate files."""
        rows=db.execute("""SELECT id,path FROM assets WHERE shot_id=? AND kind='video'
            AND state IN ('candidate','selected') AND segment_version=? AND script_id=? ORDER BY id""",
            (shot_id,segment['version'],segment['script_id'])).fetchall()
        entries=[];present=False
        for row in rows:
            digest='missing'
            try:
                file=(path/row['path']).resolve()
                if file.is_relative_to(path.resolve()) and file.is_file():
                    sha=hashlib.sha256()
                    with file.open('rb') as stream:
                        for block in iter(lambda:stream.read(1024*1024),b''):sha.update(block)
                    digest=sha.hexdigest();present=True
            except (OSError,RuntimeError):pass
            entries.append((row['id'],row['path'],digest))
        return ('video-v1:'+hashlib.sha256(json.dumps(entries,ensure_ascii=False).encode()).hexdigest()) if present else None

    @staticmethod
    def first_frame_problem(db,path,project,segment,allow_prior=False,*,review_version=None,unlinked_shot=None):
        """Check each current shot's recorded frame binding and actual bytes."""
        from .engine import project_engine_dir
        from .frame_resolutions import bound_problem
        version=review_version if review_version is not None else segment['version']-int(allow_prior)
        root=project_engine_dir({**dict(project),'path':str(path)})
        try:
            data=json.loads((root/'shots.json').read_text(encoding='utf-8'))
            board=data['shots']
            if not isinstance(board,list):raise ValueError('invalid shots')
        except (OSError,ValueError,TypeError,KeyError):
            return '无法读取引擎首帧绑定，请先核对'
        shots=db.execute('SELECT id,engine_id,position FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],)).fetchall()
        if not shots:return '该段尚无镜头，不能进入视频阶段'
        for shot in shots:
            if unlinked_shot and shot['id']!=unlinked_shot:continue
            label=shot['engine_id'] or '镜头 '+str(shot['position'])
            matches=[item for item in board if isinstance(item,dict) and item.get('id')==shot['engine_id']]
            if not shot['engine_id'] or len(matches)!=1:return str(label)+' 的引擎镜头绑定缺失或重复'
            frame=matches[0].get('first_frame')
            if not isinstance(frame,str) or not frame:return str(label)+' 尚未绑定首帧'
            try:
                file=(root/frame).resolve()
                if not file.is_relative_to(root.resolve()) or not file.is_file():raise ValueError('missing')
                asset_path=str(file.relative_to(path.resolve()))
                digest=hashlib.sha256(file.read_bytes()).hexdigest()
            except (OSError,ValueError,RuntimeError):return str(label)+' 的首帧文件缺失或不在项目内'
            rows=db.execute("""SELECT a.id,json_extract(e.payload,'$.engine_asset_id') AS engine_asset_id
                FROM assets a JOIN events e ON e.kind='art_bind' AND e.state='completed'
                AND json_extract(e.payload,'$.asset_record_id')=a.id
                WHERE a.shot_id=? AND a.segment_id=? AND a.kind='image' AND a.path=?
                AND a.script_id=? AND (a.segment_version=? OR (? AND a.segment_version<?)) AND a.state IN ('candidate','selected')
                AND json_extract(e.payload,'$.asset_sha256')=?""",
                (shot['id'],segment['id'],asset_path,segment['script_id'],segment['version'],int(allow_prior),segment['version'],digest)).fetchall()
            refs=matches[0].get('art_refs')
            if not isinstance(refs,list) or not any(row['engine_asset_id'] in refs for row in rows):
                return str(label)+' 的首帧未按当前版本绑定，或文件已变化'
            try:problem=bound_problem(db,segment,version,shot['id'],digest,unlinked=bool(unlinked_shot))
            except ValueError:return str(label)+' 的首帧分项记录不可核实'
            if problem:return str(label)+' '+problem
        return ''

    def video_review_integrity_snapshot(self,project_id):
        """Detect changed source files and identify the exact review state."""
        path=self.path_for(project_id);issues=[];entries=[]
        with self.connect(path) as db:
            for shot in db.execute("""SELECT sh.id,sh.engine_id,sh.position,s.script_id,s.stage,s.version
                FROM shots sh JOIN segments s ON s.id=sh.segment_id ORDER BY s.position,sh.position""").fetchall():
                if shot['stage'] not in ('视频','剪辑','完成'):continue
                review=db.execute("""SELECT verdict,engine_hash,segment_version FROM reviews
                    WHERE shot_id=? AND stage='视频' AND script_id=? ORDER BY rowid DESC LIMIT 1""",
                    (shot['id'],shot['script_id'])).fetchone()
                if not review or review['verdict']!='pass':continue
                if shot['stage']=='视频' and review['segment_version']!=shot['version']:continue
                target={'version':review['segment_version'],'script_id':shot['script_id']}
                current=self.video_review_hash(db,path,target,shot['id'])
                if not current or current!=review['engine_hash']:
                    label=shot['engine_id'] or '镜头 '+str(shot['position'])
                    issues.append(str(label)+'：视频文件或候选在审查后变化，需重新审查')
                    entries.append((shot['id'],review['segment_version'],review['engine_hash'],current))
        fingerprint=hashlib.sha256(json.dumps(entries,ensure_ascii=False).encode()).hexdigest() if entries else None
        return issues,fingerprint

    def video_review_integrity_issues(self,project_id):
        return self.video_review_integrity_snapshot(project_id)[0]

    @staticmethod
    def frame_visual_evidence_problem(db,path,project,segment,*,review_version=None):
        """Check that each passed shot review refers to its still-bound attached image.

        This checks provenance, current files and recorded dispositions.
        It cannot independently judge the image or approve video production.
        """
        from .engine import project_engine_dir
        from .visual_attachments import manifest_digest, matches_observation
        from .visual_observation import observation_inputs_current
        version=segment['version'] if review_version is None else review_version
        problem=Store.first_frame_problem(db,path,project,segment,allow_prior=version!=segment['version'],review_version=version)
        if problem:return problem
        root=project_engine_dir({**dict(project),'path':str(path)})
        try:
            board=json.loads((root/'shots.json').read_text(encoding='utf-8'))['shots']
            for shot in db.execute('SELECT id,engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],)):
                label=shot['engine_id'] or '未绑定镜号'
                review=db.execute("""SELECT id,verdict FROM reviews WHERE segment_id=? AND shot_id=? AND stage='首帧'
                    AND script_id=? AND segment_version=? ORDER BY rowid DESC LIMIT 1""",
                    (segment['id'],shot['id'],segment['script_id'],version)).fetchone()
                if not review or review['verdict']!='pass':return str(label)+' 缺少当前版本首帧逐镜通过记录'
                linkrow=db.execute("""SELECT payload FROM events WHERE kind='review_visual_evidence' AND state='recorded'
                    AND json_extract(payload,'$.review_id')=? ORDER BY rowid DESC LIMIT 1""",(review['id'],)).fetchone()
                if not linkrow:return str(label)+' 的首帧审查缺少附图凭据'
                link=json.loads(linkrow['payload'])
                obsrow=db.execute("SELECT payload FROM events WHERE id=? AND kind='visual_observation' AND state='completed'",(link['observation_id'],)).fetchone()
                if not obsrow:return str(label)+' 的附图观察记录缺失'
                record=json.loads(obsrow['payload'])
                if (record.get('segment_id'),record.get('shot_id'),record.get('script_id'),record.get('version'))!=(segment['id'],shot['id'],segment['script_id'],version):
                    return str(label)+' 的附图观察版本不一致'
                if not observation_inputs_current(path,root,record):return str(label)+' 的附图或相关设定已变化'
                match=[x for x in board if isinstance(x,dict) and x.get('id')==shot['engine_id']]
                if len(match)!=1 or not isinstance(match[0].get('first_frame'),str):return str(label)+' 的当前首帧无法核对'
                bound=(root/match[0]['first_frame']).resolve();observed=(path/record['image_path']).resolve()
                if not bound.is_relative_to(root.resolve()) or bound!=observed or record.get('sha256')!=link.get('image_sha256'):
                    return str(label)+' 的已绑定首帧与审查附图不同'
                job_id=link['job_id']
                if not re.fullmatch(r'j[0-9a-f]{32}',str(job_id)):return str(label)+' 的附图任务编号无效'
                job=db.execute("SELECT state FROM jobs WHERE id=? AND kind='codex'",(job_id,)).fetchone()
                if not job or job['state'] not in ('running','completed'):
                    from .scheduler import interrupted_review_recorded
                    if (not job or job['state']!='failed' or not interrupted_review_recorded(
                            db,job_id,link['observation_id'],review['id'])):
                        return str(label)+' 的附图任务状态不可核实'
                drafts=path/'drafts';specfile=drafts/('codex-'+job_id+'.spec.json');receipt=drafts/('codex-'+job_id+'.attachments.json')
                if specfile.is_symlink() or receipt.is_symlink():return str(label)+' 的附图凭据无法核对'
                spec=json.loads(specfile.read_text(encoding='utf-8'));attestation=json.loads(receipt.read_text(encoding='utf-8'))
                digest=manifest_digest(spec['visual_attachment_manifest'])
                if (spec.get('job_id')!=job_id or attestation.get('job_id')!=job_id or
                    digest!=attestation.get('manifest_sha256') or digest!=link.get('manifest_sha256') or
                    not matches_observation(spec['visual_attachment_manifest'],link['observation_id'],record)):
                    return str(label)+' 的附图凭据已变化'
        except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError):
            return '首帧附图凭据不可读取或已变化'
        return ''

    @staticmethod
    def completed_frame_review_problem(db,path,project,segment,version):
        """Require the passed segment review after all current shot reviews."""
        problem=Store.frame_visual_evidence_problem(db,path,project,segment,review_version=version)
        if problem:return problem
        row=db.execute("""SELECT rowid AS seq,verdict FROM reviews WHERE segment_id=? AND shot_id IS NULL
            AND stage='首帧' AND script_id=? AND segment_version=? ORDER BY rowid DESC LIMIT 1""",
            (segment['id'],segment['script_id'],version)).fetchone()
        if not row or row['verdict']!='pass':return '缺少首帧整段通过记录'
        newer=db.execute("""SELECT 1 FROM reviews WHERE segment_id=? AND shot_id IS NOT NULL AND stage='首帧'
            AND script_id=? AND segment_version=? AND rowid>? LIMIT 1""",
            (segment['id'],segment['script_id'],version,row['seq'])).fetchone()
        return '逐镜审查更新后整段首帧需复审' if newer else ''

    def review(self, project_id, segment_id, stage, verdict, evidence, shot_id=None, version=None, script_id=None, require_engine=False,
               visual_job_id=None, visual_observation_id=None, video_sample_job_id=None, visual_resolutions=None, *, job_id=None):
        if stage not in STAGES or verdict not in ('pass', 'fail', 'uninspected'):
            raise ValueError('审查阶段或结论无效')
        automatic_frame=(require_engine and stage=='首帧' and verdict=='pass'
                         and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                         and os.environ.get('VIDEO_FLOW_SIMULATION')!='1')
        if automatic_frame and shot_id and not visual_job_id:
            raise Conflict('自动首帧逐镜通过必须关联实际附图凭据')
        if (require_engine and stage in ('视频','剪辑') and verdict=='pass'
                and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
            raise Conflict('后台完整视听审查能力尚未验证，不能自动记录通过；请保留待检查并继续制作预览')
        if verdict != 'uninspected' and not str(evidence).strip():
            raise ValueError('审查需提供真实证据')
        if bool(visual_job_id)!=bool(visual_observation_id):raise ValueError('附图证据需要任务和观察记录 ID')
        if visual_resolutions is not None and not visual_job_id:raise ValueError('首帧异常处置必须关联实际附图')
        if visual_job_id and (stage!='首帧' or not shot_id or not re.fullmatch(r'j[0-9a-f]{32}',str(visual_job_id))):
            raise ValueError('附图证据仅支持指定镜头的首帧审查')
        if video_sample_job_id and (stage!='视频' or not shot_id or not re.fullmatch(r'j[0-9a-f]{32}',str(video_sample_job_id))):
            raise ValueError('视频抽样来源仅支持指定镜头的视频审查')
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if self.pending_storyboard_write(db):raise Conflict('创作、分镜或首帧写入结果待核对，不能审查')
            segment = db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone()
            if not segment or segment['stage'] != stage:
                raise Conflict('段落不存在或审查阶段与当前阶段不一致')
            from .segment_control import require_job
            require_job(db, 'review', segment_id)
            if version is None or not script_id:
                raise ValueError('审查必须指定被检查的段落版本和剧本版本')
            if int(version) != segment['version'] or script_id != segment['script_id']:
                raise Conflict('审查对象版本已变化，请重新检查')
            if shot_id and not db.execute('SELECT 1 FROM shots WHERE id=? AND segment_id=?', (shot_id,segment_id)).fetchone():
                raise ValueError('审查镜头不属于指定段落')
            project=db.execute('SELECT * FROM project').fetchone()
            if job_id is not None:
                from .result_evidence import active_owner
                active_owner(db,project,job_id)
            visual_link=None;video_link=None
            if visual_job_id:
                from .engine import project_engine_dir
                from .visual_attachments import manifest_digest, matches_observation
                from .visual_observation import observation_inputs_current
                job=db.execute("SELECT state,request_key FROM jobs WHERE id=? AND kind='codex'",(visual_job_id,)).fetchone()
                row=db.execute("SELECT payload FROM events WHERE id=? AND kind='visual_observation' AND state='completed'",(visual_observation_id,)).fetchone()
                if not job or job['state'] not in ('running','completed') or not row:raise Conflict('附图任务或观察记录不可核实')
                record=json.loads(row['payload'])
                if (record.get('segment_id'),record.get('shot_id'),record.get('version'),record.get('script_id'))!=(segment_id,shot_id,version,script_id):
                    raise Conflict('附图观察与当前镜头或版本不一致')
                if not observation_inputs_current(path,project_engine_dir({**dict(project),'path':str(path)}),record):
                    raise Conflict('附图观察的图片或设定已变化')
                event_key=job['request_key'] or ''
                event_id=event_key[6:].split(':retry:',1)[0] if event_key.startswith('local:') else ''
                continuation=db.execute("SELECT payload FROM events WHERE id=? AND kind='local_continuation'",(event_id,)).fetchone()
                if not continuation or visual_observation_id not in json.loads(continuation['payload']).get('observation_ids',[]):
                    raise Conflict('该观察不属于此 Codex 续作')
                try:
                    drafts=path/'drafts';specfile=drafts/('codex-'+visual_job_id+'.spec.json');receipt=drafts/('codex-'+visual_job_id+'.attachments.json')
                    if specfile.is_symlink() or receipt.is_symlink():raise ValueError()
                    spec=json.loads(specfile.read_text(encoding='utf-8'));attestation=json.loads(receipt.read_text(encoding='utf-8'))
                    manifest=spec['visual_attachment_manifest']
                    if (spec['job_id']!=visual_job_id or attestation['job_id']!=visual_job_id or
                        attestation['manifest_sha256']!=manifest_digest(manifest) or
                        not matches_observation(manifest,visual_observation_id,record)):raise ValueError()
                    visual_link={'job_id':visual_job_id,'observation_id':visual_observation_id,
                                 'manifest_sha256':attestation['manifest_sha256'],'image_sha256':record['sha256']}
                except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
                    raise Conflict('附图启动凭据不可核实') from exc
                from .frame_resolutions import findings, resolution_problem
                problem=resolution_problem(findings(db,segment,version,shot_id),record['sha256'],visual_resolutions,verdict)
                if problem:raise Conflict(problem)
                if visual_resolutions:visual_link['visual_resolutions']=visual_resolutions
            elif stage=='首帧' and verdict=='pass' and not automatic_frame:
                from .frame_resolutions import findings
                if findings(db,segment,version,shot_id):
                    problem=self.first_frame_problem(db,path,project,segment,unlinked_shot=shot_id)
                    if problem:raise Conflict(problem)
            if video_sample_job_id:
                from .video_frames import review_attachment
                try:video_link=review_attachment(db,path,project,segment,shot_id,video_sample_job_id)
                except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError) as exc:
                    raise Conflict('视频抽样来源不可核实：'+str(exc)) from exc
            if automatic_frame and not shot_id:
                problem=self.frame_visual_evidence_problem(db,path,project,segment)
                if problem:raise Conflict('整段首帧审查不能通过：'+problem)
            if stage == '分镜' and verdict == 'pass' and project['api_seconds']:
                # A held segment can already have IDs, trim points and cast. Those
                # entries alone must never earn an approval after resume.
                self.require_automatic_storyboard_inputs(db, path, project, segment)
            engine_hash=self.storyboard_hash(db,path,project,segment_id,shot_id,required=require_engine) if stage=='分镜' and verdict=='pass' else None
            if stage=='视频' and verdict=='pass' and shot_id:
                engine_hash=self.video_review_hash(db,path,segment,shot_id)
            review_id=uid('r')
            db.execute('INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created,engine_hash) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (review_id, segment_id, shot_id, stage, verdict, str(evidence), segment['script_id'], segment['version'], now(),engine_hash))
            if stage=='剪辑' and job_id:
                from .edit_review import link
                binding=link(db,project,job_id)
                if binding:
                    if verdict=='pass':raise Conflict('抽帧审剪不能代替完整视听验收')
                    self.event(db,'cut_finding',dict(binding,review_id=review_id),'recorded','cut-finding-'+review_id)
                    # A finding describes the published edit. It must not retire
                    # that edit, change a source take, or cause a render loop.
                    self.touch(db)
                    return review_id
            if visual_link:self.event(db,'review_visual_evidence',{'review_id':review_id,**visual_link},'recorded')
            if video_link:self.event(db,'review_video_samples',{'review_id':review_id,**video_link},'recorded')
            if visual_job_id and verdict=='pass':
                # The newly inserted review must refer to this shot's bound
                # image. Do not require other shots to have been reviewed yet.
                from .engine import project_engine_dir
                root=project_engine_dir({**dict(project),'path':str(path)})
                try:
                    board=json.loads((root/'shots.json').read_text(encoding='utf-8'))['shots']
                    shot=db.execute('SELECT engine_id FROM shots WHERE id=? AND segment_id=?',(shot_id,segment_id)).fetchone()
                    matches=[x for x in board if isinstance(x,dict) and x.get('id')==shot['engine_id']]
                    bound=(root/matches[0]['first_frame']).resolve() if len(matches)==1 else None
                    if not bound or not bound.is_relative_to(root.resolve()) or bound!=(path/record['image_path']).resolve():raise ValueError()
                except (OSError,ValueError,TypeError,KeyError,IndexError,AttributeError,RuntimeError) as exc:
                    raise Conflict('附图不是当前绑定的首帧，不能记录通过') from exc
            latest = {}
            for item in db.execute('SELECT shot_id,verdict,evidence FROM reviews WHERE segment_id=? AND stage=? AND segment_version=? AND script_id=? ORDER BY rowid',
                                   (segment_id, stage, segment['version'], segment['script_id'])):
                latest[item['shot_id']] = item
            failures = [item for item in latest.values() if item['verdict'] == 'fail']
            uninspected = [item for item in latest.values() if item['verdict'] == 'uninspected']
            status = 'blocked' if failures else '待检查' if uninspected else 'pending'
            issue = '；'.join(dict.fromkeys(item['evidence'] or '审查尚未完成' for item in failures+uninspected))
            if segment['stage'] in ('剪辑','完成') and segment['video_issue']:
                issue='；'.join(dict.fromkeys(x for x in (segment['video_issue'],issue) if x))
                if status=='pending':status='待检查'
            db.execute('UPDATE segments SET status=?,issue=? WHERE id=?',
                       (status, issue, segment_id))
            if issue != segment['issue']:
                self.invalidate_previews(db)
            if (verdict=='fail' and stage not in ('视频','剪辑','完成') and require_engine
                    and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                # A review can be recorded by a direct Codex session outside
                # the supervised worker. Queue local repair when no existing
                # Codex or handoff already owns the project.
                self.schedule_art_followup(db,project_id,[segment_id],reason='阶段审查未通过')
            self.touch(db)
            return review_id

    @staticmethod
    def annotate_frame_readiness(db,path,project,segments):
        for segment in segments:
            segment['frame_readiness_issue']=''
            if (segment['stage']=='首帧' and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                try:
                    Store.require_automatic_storyboard_inputs(db,path,project,segment)
                    Store.require_downstream_shot_reviews(db,path,project,segment)
                except (Conflict,ValueError,OSError):
                    segment['frame_readiness_issue']='首帧前的创作、分镜或逐镜审查需核对'

    @staticmethod
    def require_automatic_storyboard_inputs(db,path,project,segment):
        from .engine import project_engine_dir
        from .production_script import verify
        root=project_engine_dir({**dict(project),'path':str(path)})
        try:
            creative=json.loads((root/'creative.json').read_text(encoding='utf-8'))
            board=json.loads((root/'shots.json').read_text(encoding='utf-8'))
            engine_project=json.loads((root/'project.json').read_text(encoding='utf-8'))
            if not isinstance(engine_project,dict):raise ValueError()
            creative_version=engine_project.get('creative_version',1)
            if type(creative_version) is not int or creative_version not in (1,2):raise ValueError()
            if creative_version==2 and engine_project.get('creative_policy')!='enterprise-v1':raise ValueError()
            if not isinstance(creative,dict) or creative.get('version')!=1:raise ValueError()
            # The engine has one project-wide script. Unaffected segments may
            # intentionally retain an older segment script/version after an
            # impact analysis, while creative and board metadata bind the
            # current project script.
            _,marker=verify(db,root,project['script_id'],allow_legacy_without_marker=True)
            if creative.get('script_sha256')!=marker['sha256']:raise ValueError()
            rows=board['shots']
            if not isinstance(rows,list):raise ValueError()
        except (OSError,ValueError,TypeError,KeyError,AttributeError,UnicodeError) as exc:
            raise Conflict('创作交接或分镜缺失、不可读取；需补齐后继续制作') from exc
        beats=marker['required_beats']
        creative_beats=creative.get('beats')
        if (not beats or not isinstance(creative_beats,list)
                or any(not isinstance(x,dict) for x in creative_beats)
                or [x.get('id') for x in creative_beats]!=beats):
            raise Conflict('创作交接的节拍与当前剧本不一致；需同步后继续制作')
        if (board.get('script_sha256')!=marker['sha256']
                or board.get('required_beats')!=beats):
            raise Conflict('分镜的剧本摘要或节拍与当前剧本不一致；需同步后继续制作')
        selected=[]
        for shot in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],)):
            matches=[x for x in rows if isinstance(x,dict) and x.get('id')==shot['engine_id']]
            if len(matches)!=1:raise Conflict('本段镜头与引擎分镜不一致，不能继续制作')
            item=matches[0]
            selected.append(item)
            missing=[key for key in ('purpose','visual','action','camera','start_state','end_state','prompt')
                     if not isinstance(item.get(key),str) or not item[key].strip()]
            if (not isinstance(item.get('beat_refs'),list) or not item['beat_refs']
                    or any(not isinstance(x,str) or not x.strip() for x in item['beat_refs'])):missing.append('beat_refs')
            if missing:raise Conflict(f"{shot['engine_id']} 缺少分镜或提示词：{', '.join(missing)}；不能继续制作")
            refs=item['beat_refs']
            # Managed scripts check the complete ordered set (including proven
            # aliases from an unchanged older segment) in check_segment below.
            if len(set(refs))!=len(refs) or (marker['preserve'] and any(ref not in beats for ref in refs)):
                raise Conflict(f"{shot['engine_id']} 的节拍引用重复或不属于当前剧本；不能继续制作")
            if engine_project.get('creative_policy')=='enterprise-v1':
                missing=[]
                if not isinstance(item.get('performance'),list):missing.append('performance')
                for field in ('cinema','sound','execution'):
                    if not isinstance(item.get(field),dict) or not item[field]:missing.append(field)
                if missing:raise Conflict(f"{shot['engine_id']} 缺少表演、声音或执行方案：{', '.join(missing)}；不能继续制作")
        if project['api_seconds']:
            from .api_timing import dynamic, validate_config, validate_group
            try:
                validate_config(project, engine_project)
                validate_group(project['api_seconds'], segment, selected, dynamic=dynamic(project),
                               native=engine_project.get('audio_mode', 'native') == 'native')
            except ValueError as exc:
                raise Conflict(str(exc)) from exc
        if not marker['preserve']:
            from .production_script import manifest
            from .scoped_preflight import check_segment
            scopes=manifest(db,project,marker)
            scope=next((s for s in scopes if s['id']==segment['id']),None)
            check_segment(selected,scope,native=engine_project.get('audio_mode','native')=='native')
        return creative_version

    @staticmethod
    def require_engine_direction(db,path,project,segment):
        """Use the engine's own creative/direction contract for this segment."""
        import subprocess
        from .engine import ENGINE,project_engine_dir,python_binary
        root=project_engine_dir({**dict(project),'path':str(path)})
        ids=[r['engine_id'] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],))]
        if not ids or any(not x for x in ids):raise Conflict('本段镜头尚未完整绑定引擎')
        from .scoped_preflight import review_refs
        projection=review_refs(db,root,shot_ids=ids)
        code='''import json,sys
from pathlib import Path
from common import read
from quality import enabled,contract,validate_direction
root=Path(sys.argv[1]);ids=json.loads(sys.argv[2]);p=read(root/'project.json');data=read(root/'shots.json')
projection=json.load(sys.stdin)
if projection:
    from film_story import ReviewProject
    p=ReviewProject(p, projection)
shots=[x for x in data['shots'] if x.get('id') in ids]
if [x['id'] for x in shots]!=ids:raise ValueError('镜头不存在、重复或顺序有误')
if enabled(p):
    contract(root,p)
    if p.get('creative_version')==2:
        from workflow import ready
        if len(data['shots'])>1:ready(root,p,data)
        validate_direction(p,{'shots':shots},root=root)
    else:
        validate_direction(p,{'shots':shots})
'''
        from .child_environment import environment as local_environment
        env=local_environment()
        env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts')
        try:
            result=subprocess.run([python_binary(),'-c',code,str(root),json.dumps(ids)],cwd=root,env=env,
                                  input=json.dumps(projection),capture_output=True,text=True,timeout=20)
        except (OSError,subprocess.TimeoutExpired) as exc:raise Conflict('引擎表演及声音方案检查无法运行') from exc
        if result.returncode:
            detail=(result.stderr.strip().splitlines() or ['未知错误'])[-1]
            raise Conflict('引擎表演及声音方案未通过：'+detail[:500])

    def set_stage(self, project_id, segment_id, stage, version, require_engine=False, *, job_id=None):
        from .result_evidence import active_owner,record_advance
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if self.pending_storyboard_write(db):raise Conflict('创作、分镜或首帧写入结果待核对，不能推进')
            project=db.execute('SELECT * FROM project').fetchone()
            if project['paused'] or project['legacy'] or project['state']=='讨论':
                raise Conflict('项目已暂停或剧本尚在讨论，不能推进阶段')
            from .segment_control import require_active
            require_active(db, segment_id)
            owner=active_owner(db,project,job_id)
            s = db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone()
            if not s or s['version'] != int(version):
                raise Conflict('段落不存在或版本已改变')
            if stage not in STAGES or STAGES.index(stage) != STAGES.index(s['stage']) + 1:
                raise Conflict('只能前进一个阶段')
            if not (s['stage']=='视频' and stage=='剪辑') and db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
                raise Conflict('新版剧本影响范围尚未核对，不能推进制作阶段')
            if s['stage']=='分镜' and not db.execute('SELECT 1 FROM shots WHERE segment_id=? LIMIT 1',(segment_id,)).fetchone():
                raise Conflict('该段尚无镜头，不能进入首帧阶段')
            if (require_engine and s['stage']=='分镜' and stage=='首帧'
                    and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                if self.require_automatic_storyboard_inputs(db,path,project,s)==2:
                    # Reject infeasible direction before spending time on first frames.
                    self.require_engine_direction(db,path,project,s)
            if (require_engine and s['stage']=='剪辑' and stage=='完成'
                    and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                raise Conflict('后台完整视听审查能力尚未验证，不能自动标记完成；可继续查看预览')
            if require_engine and s['stage'] in ('首帧','剪辑'):
                problem=self.storyboard_review_problem(db,path,project,s)
                if problem:raise Conflict(problem)
            if require_engine and s['stage']=='首帧':
                if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1' and os.environ.get('VIDEO_FLOW_SIMULATION')!='1':
                    problem=self.frame_visual_evidence_problem(db,path,project,s)
                    if problem:raise Conflict('首帧审查凭据不完整：'+problem)
                    self.require_automatic_storyboard_inputs(db,path,project,s)
                    self.require_downstream_shot_reviews(db,path,project,s)
                    self.require_engine_direction(db,path,project,s)
                problem=self.first_frame_problem(db,path,project,s)
                if problem:raise Conflict(problem)
            review = db.execute('SELECT id,rowid AS seq,verdict,evidence,engine_hash FROM reviews WHERE segment_id=? AND shot_id IS NULL AND stage=? AND segment_version=? AND script_id=? ORDER BY rowid DESC LIMIT 1', (segment_id, s['stage'], s['version'], s['script_id'])).fetchone()
            video_to_edit=s['stage']=='视频' and stage=='剪辑'
            if not video_to_edit and (not review or review['verdict'] != 'pass'):
                raise Conflict('当前阶段尚未审核通过')
            latest_shots = {}
            for item in db.execute('SELECT id,rowid AS seq,shot_id,verdict,evidence,engine_hash FROM reviews WHERE segment_id=? AND shot_id IS NOT NULL AND stage=? AND segment_version=? AND script_id=? ORDER BY rowid',
                                   (segment_id,s['stage'],s['version'],s['script_id'])):
                latest_shots[item['shot_id']] = item
            if (require_engine and s['stage']=='分镜' and stage=='首帧'
                    and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                shots=db.execute('SELECT id,engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment_id,)).fetchall()
                missing=[shot['engine_id'] or '未绑定镜号' for shot in shots if shot['id'] not in latest_shots]
                if missing:raise Conflict('以下镜头缺少当前版本的分镜审查：'+'、'.join(missing))
            if not video_to_edit and any(item['verdict'] != 'pass' for item in latest_shots.values()):
                raise Conflict('该段有镜头审查未通过或尚未检查')
            review_stale=bool(review and any(item['seq'] > review['seq'] for item in latest_shots.values()))
            if review_stale and not video_to_edit:
                raise Conflict('镜头审查更新后需要再次审查整个段落')
            if s['stage']=='分镜':
                if require_engine and not review['engine_hash']:
                    raise Conflict('分镜审查未绑定当前引擎内容，请重新审查')
                if review['engine_hash'] and review['engine_hash']!=self.storyboard_hash(db,path,project,segment_id,required=True):
                    raise Conflict('引擎分镜在审查后发生变化，请重新审查')
                for item in latest_shots.values():
                    if require_engine and item['verdict']=='pass' and not item['engine_hash']:
                        raise Conflict('镜头审查未绑定当前引擎内容，请重新审查')
                    if item['engine_hash'] and item['engine_hash']!=self.storyboard_hash(db,path,project,segment_id,item['shot_id'],required=True):
                        raise Conflict('引擎镜头在审查后发生变化，请重新审查')
            status,issue='pending',''
            video_issue=s['video_issue']
            if video_to_edit:
                shots=db.execute('SELECT id,engine_id,position FROM shots WHERE segment_id=? ORDER BY position,id',(segment_id,)).fetchall()
                missing_video=[];changed_video=[]
                if not shots: raise Conflict('该段尚无镜头，不能进入剪辑')
                if db.execute("SELECT 1 FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND state IN ('queued','submitting','submitted','running','unknown')",(segment_id,)).fetchone():
                    raise Conflict('该段仍有未完成或状态不明的视频任务；可先生成占位整片预览')
                for shot in shots:
                    result=db.execute("SELECT 1 FROM jobs WHERE shot_id=? AND kind IN ('video','video_retake') AND state IN ('completed','failed') AND segment_version=? AND script_id=? LIMIT 1",(shot['id'],s['version'],s['script_id'])).fetchone()
                    assets=db.execute("SELECT path FROM assets WHERE shot_id=? AND kind='video' AND state IN ('candidate','selected') AND segment_version=? AND script_id=?",(shot['id'],s['version'],s['script_id'])).fetchall()
                    if not result and not assets: raise Conflict('有镜头尚无当前版本的视频结果或失败记录，不能跳过生成；旧素材可核对后登记复用')
                    def existing_video(row):
                        try:
                            candidate=(path/row['path']).resolve()
                            return candidate.is_relative_to(path.resolve()) and candidate.is_file()
                        except (OSError,RuntimeError):return False
                    if not any(existing_video(asset) for asset in assets):missing_video.append(shot)
                    shot_review=latest_shots.get(shot['id'])
                    if shot_review and shot_review['verdict']=='pass' and shot not in missing_video:
                        current_hash=self.video_review_hash(db,path,s,shot['id'])
                        if not current_hash or current_hash!=shot_review['engine_hash']:changed_video.append(shot)
                unresolved=[item for item in latest_shots.values() if item['verdict']!='pass']
                if review and review['verdict']!='pass': unresolved.append(review)
                missing_shots=[shot for shot in shots if shot['id'] not in latest_shots]
                if unresolved or missing_shots or missing_video or changed_video or not review or review_stale:
                    status='待检查'
                    issues=[item['evidence'] or '视频尚未实际检查' for item in unresolved]
                    if not review:issues.append('整段视频尚无审查记录，需复查')
                    elif review_stale:issues.append('逐镜审查更新后整段视频需重新审查')
                    issues += [str(shot['engine_id'] or ('镜头 '+str(shot['position'])))+' 的视频尚无逐镜审查记录' for shot in missing_shots]
                    issues += [str(shot['engine_id'] or ('镜头 '+str(shot['position'])))+' 缺少当前版本的视频文件，预览需使用旧版或占位' for shot in missing_video]
                    issues += [str(shot['engine_id'] or ('镜头 '+str(shot['position'])))+' 的视频文件或候选在审查后变化，需重新审查' for shot in changed_video]
                    issue='；'.join(dict.fromkeys(issues))
                    video_issue=issue
                else:video_issue=''
            elif video_issue:
                status,issue='待检查',video_issue
            board_read.carry_media(db, s)
            db.execute('UPDATE segments SET stage=?,status=?,issue=?,video_issue=?,version=version+1 WHERE id=?', (stage,status,issue,video_issue,segment_id))
            result=record_advance(self,db,project,s,stage,owner,review,latest_shots)
            self.touch(db)
            return result

    def start_job(self, project_id, data, require_version=False):
        path = self.path_for(project_id)
        kind = str(data.get('kind', ''))
        if kind not in ('script', 'director', 'art', 'video', 'video_retake', 'edit', 'review', 'codex'):
            raise ValueError('任务类型无效')
        request_key = data.get('request_key')
        if not isinstance(request_key,str) or not request_key.strip():
            raise ValueError('缺少请求 ID')
        request_data={'kind':kind,'segment_id':data.get('segment_id') or None,'shot_id':data.get('shot_id') or None}
        if data.get('segment_version') is not None or data.get('script_id') is not None:
            request_data.update(segment_version=data.get('segment_version'),script_id=data.get('script_id'))
        if data.get('match_note') is not None:
            if kind!='video':raise ValueError('接动作对照仅用于视频首拍')
            request_data['match_note']=data['match_note']
        if 'cut_decisions' in data:
            from . import source_edit
            if kind!='edit' or data.get('segment_id') or data.get('shot_id'):
                raise ValueError('仅完整时间轴剪辑任务接受选剪清单')
            request_data['cut_decisions_sha256']=source_edit.signature(data['cut_decisions'])
        if data.get('retry_of'):request_data['retry_of']=data['retry_of']
        if kind=='video_retake':
            try:
                from .pricing import normalize_image_count
                duration=str(Decimal(str(data.get('duration'))).normalize())
                image_count=normalize_image_count(data.get('image_count',0))
            except (ValueError,TypeError,ArithmeticError):
                raise ValueError('视频时长或图片数量无效')
            request_data.update(issue_key=str(data.get('issue_key') or '').strip(),automatic=data.get('automatic',True) is not False,
                                model=data.get('model'),resolution=data.get('resolution'),duration=duration,image_count=image_count)
        import hashlib
        request_fingerprint=hashlib.sha256(json.dumps(request_data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        def existing_id(db):
            existing=db.execute('SELECT * FROM jobs WHERE request_key=?',(request_key,)).fetchone()
            if not existing:return None
            fields=(existing['kind'],existing['segment_id'],existing['shot_id'])
            expected=(kind,data.get('segment_id') or None,data.get('shot_id') or None)
            if fields!=expected:raise Conflict('请求 ID 已用于其他任务')
            if existing['request_fingerprint'] and existing['request_fingerprint']!=request_fingerprint:
                raise Conflict('请求 ID 已用于不同的视频规格或问题')
            if not existing['request_fingerprint'] and (kind=='video_retake' or 'cut_decisions' in data):
                raise Conflict('旧任务缺少请求规格记录，不能安全复用请求 ID')
            return existing['id']
        def check_single_run(db):
            if kind not in ('video', 'video_retake'):
                return
            from .single_run import policy, RESERVATION
            if not policy(db):
                return
            if not self.owns_run(db):
                raise Conflict('单次项目仅允许对应的单项目服务创建视频任务')
            from .run_control import terminal
            if (kind == 'video_retake' or data.get('retry_of') or terminal(db)
                    or db.execute('SELECT 1 FROM events WHERE id=?', (RESERVATION,)).fetchone()
                    or db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND state!='cancelled'").fetchone()):
                raise Conflict('单次执行禁止重做、重试或另建视频任务')
        pricing={}
        if kind=='video_retake':
            # Official price lookup may perform network I/O. Never hold a
            # project write lock while it is in progress.
            with self.connect(path) as db:
                existing=existing_id(db)
                if existing:return existing
                check_single_run(db)
                p=db.execute('SELECT * FROM project').fetchone()
                if p['paused'] or p['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
                from .segment_control import require_active
                require_active(db, data.get('segment_id'))
                if not data.get('shot_id') or not request_data['issue_key']:
                    raise ValueError('视频重做需要镜头和稳定的问题标识')
                segment=db.execute('SELECT version,script_id FROM segments WHERE id=?',(data.get('segment_id'),)).fetchone()
                if not segment or not db.execute('SELECT 1 FROM shots WHERE id=? AND segment_id=?',(data['shot_id'],data.get('segment_id'))).fetchone():
                    raise ValueError('镜头不属于该段落')
                if require_version and (type(data.get('segment_version')) is not int or data['segment_version']!=segment['version'] or data.get('script_id')!=segment['script_id']):
                    raise Conflict('段落或剧本版本已变化或未提供，请重新读取状态')
                quote_version=(p['script_id'],segment['script_id'],segment['version'])
                if db.execute("SELECT 1 FROM jobs WHERE shot_id=? AND kind IN ('video','video_retake') AND state IN ('queued','submitting','submitted','running','unknown')",(data['shot_id'],)).fetchone():
                    raise Conflict('该镜头已有未完成或状态未知的视频任务')
            from .pricing import quote
            try:pricing=quote(data.get('model'),data.get('resolution'),data.get('duration'),data.get('image_count',0))
            except ValueError as exc:
                # Another caller may have completed this same request while
                # the lookup was running; preserve idempotent responses.
                with self.connect(path) as db:
                    existing=existing_id(db)
                    if existing:return existing
                    current=db.execute('SELECT script_id,paused,state FROM project').fetchone()
                    current_segment=db.execute('SELECT version,script_id FROM segments WHERE id=?',(data.get('segment_id'),)).fetchone()
                    if current['paused'] or current['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论') from exc
                    if not current_segment or (current['script_id'],current_segment['script_id'],current_segment['version'])!=quote_version:
                        raise Conflict('价格查询期间剧本或段落版本已变化，请重新核对') from exc
                conflict=Conflict(str(exc));conflict.price_snapshot=quote_version
                raise conflict from exc
        with self.connect(path, True) as db:
            existing=existing_id(db)
            if existing:return existing
            check_single_run(db)
            p = db.execute('SELECT * FROM project').fetchone()
            if p['paused'] or p['state'] == '讨论':
                raise Conflict('项目已暂停或剧本尚在讨论')
            from .segment_control import require_job
            require_job(db, kind, data.get('segment_id'))
            if kind=='edit':
                from .edit_review import check_scope
                check_scope(db,data.get('cut_decisions'),request_key,path)
            if kind == 'edit' and db.execute("SELECT 1 FROM jobs WHERE kind='edit' AND state IN ('queued','running','unknown')").fetchone():
                raise Conflict('已有预览剪辑任务，不能重复启动')
            seg = db.execute('SELECT * FROM segments WHERE id=?', (data.get('segment_id'),)).fetchone() if data.get('segment_id') else None
            if data.get('segment_id') and not seg:
                raise ValueError('段落不存在')
            if seg and require_version and (type(data.get('segment_version')) is not int or data['segment_version']!=seg['version'] or data.get('script_id')!=seg['script_id']):
                raise Conflict('段落或剧本版本已变化或未提供，请重新读取状态')
            if kind=='video_retake' and (not seg or (p['script_id'],seg['script_id'],seg['version'])!=quote_version):
                raise Conflict('价格查询期间剧本或段落版本已变化，请重新核对')
            shot_id = data.get('shot_id') or None
            if shot_id and not db.execute('SELECT 1 FROM shots WHERE id=? AND segment_id=?', (shot_id, data.get('segment_id'))).fetchone():
                raise ValueError('镜头不属于该段落')
            if kind in ('video', 'video_retake') and not shot_id:
                raise ValueError('视频任务需要指定镜头')
            if kind in ('video', 'video_retake') and shot_id:
                from . import retry_budget
                retry_budget.check(db,data,consume=True)
                if data.get('retry_of') and not data['retry_of'].startswith('asset:'):
                    original=db.execute('SELECT rowid,* FROM jobs WHERE id=?',(data['retry_of'],)).fetchone()
                    if not original or original['shot_id']!=shot_id or original['state']!='failed':
                        raise Conflict('原失败任务已变化，不能重试')
                    if db.execute("SELECT 1 FROM jobs WHERE rowid>? AND shot_id=? AND kind IN ('video','video_retake') AND state='completed' AND segment_version=? AND script_id=? LIMIT 1",(original['rowid'],shot_id,original['segment_version'],original['script_id'])).fetchone():
                        raise Conflict('该镜头已有更新的视频结果，旧失败任务不能直接重试')
                active = db.execute("SELECT 1 FROM jobs WHERE shot_id=? AND kind IN ('video','video_retake') AND state IN ('queued','submitting','submitted','running','unknown')", (shot_id,)).fetchone()
                if active:
                    raise Conflict('该镜头已有未完成或状态未知的视频任务')
                from .video_policy import check_kind
                check_kind(db,shot_id,kind,request_data.get('issue_key'))
            match=None
            if kind=='video':
                from . import action_match
                match=action_match.check(db,path,p,shot_id,request=data)
            confirmation=None
            if kind in ('video','video_retake'):
                from .retake import confirmation as confirm_video
                confirmation=confirm_video(db,path,data,seg)
            cost = Decimal(0)
            issue_key = str(data.get('issue_key') or '').strip() if kind == 'video_retake' else ''
            automatic = data.get('automatic', True) is not False
            if kind == 'video_retake':
                if not shot_id or not issue_key:
                    raise ValueError('视频重做需要镜头和稳定的问题标识')
                cost = amount(pricing['amount'])
                if data.get('retry_of') and data.get('plan_id') and cost != amount(data['pricing']['amount']):
                    raise Conflict('重试报价已变化，请刷新后重新确认')
                used = sum((amount(r[0]) for r in db.execute("SELECT cost FROM jobs WHERE kind='video_retake' AND state != 'cancelled'")), Decimal(0))
                if used + cost > amount(p['budget']):
                    conflict=Conflict('视频重做预算不足');conflict.budget_snapshot=(p['script_id'],seg['script_id'],seg['version'],p['budget'])
                    raise conflict
            job = uid('j')
            ts = now()
            detail_data = {'pricing': pricing}
            if confirmation:
                detail_data['retry_confirmation'] = confirmation
            detail = json.dumps(detail_data, ensure_ascii=False)
            db.execute('INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,cost,created,updated,detail,request_key,issue_key,automatic,request_fingerprint) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (job, data.get('segment_id') or None, shot_id, kind, 'queued', seg['script_id'] if seg else p['script_id'], seg['version'] if seg else None, str(cost), ts, ts, detail, request_key, issue_key, int(automatic),request_fingerprint))
            if 'cut_decisions' in data:
                source_edit.bind(self,db,job,data['cut_decisions'])
            if match:
                self.event(db,'action_match',dict(job_id=job,**match),'recorded','match-'+job)
            self.event(db, 'job_created', {'job_id': job, 'kind': kind})
            if data.get('retry_of'):
                self.event(db,'retry_link',{'job_id':job,'retry_of':data['retry_of']})
                db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='budget_waiting'
                    AND state IN ('retry_ready','pending','reconfirm') AND json_extract(payload,'$.shot_id')=?
                    AND json_extract(payload,'$.request.retry_of') IS NOT NULL""",(now(),shot_id))
                db.execute("UPDATE segments SET issue='' WHERE id=? AND issue=?",
                           (data['segment_id'],retry_budget.REFRESH))
            self.touch(db)
        return job

    def find_retry(self, project_id, original_id, request_key):
        if not isinstance(request_key,str) or not request_key.strip():raise ValueError('缺少请求 ID')
        with self.connect(self.path_for(project_id)) as db:
            job=db.execute('SELECT id FROM jobs WHERE request_key=?',(request_key,)).fetchone()
            if not job:return None
            for row in db.execute("SELECT payload FROM events WHERE kind='retry_link' ORDER BY rowid DESC"):
                link=json.loads(row['payload'])
                if link.get('job_id')==job['id']:
                    if link.get('retry_of')!=original_id:raise Conflict('请求 ID 已用于其他重试任务')
                    return job['id']
            raise Conflict('该请求 ID 缺少可核实的重试关联，请先检查已有任务')

    def note_budget_block(self, project_id, segment_id, shot_id, expected=None, request_context=None):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT script_id,version FROM segments WHERE id=?',(segment_id,)).fetchone()
            if expected is not None and (not segment or (p['script_id'],segment['script_id'],segment['version'],p['budget'])!=expected):return
            if segment and shot_id and db.execute('SELECT 1 FROM shots WHERE id=? AND segment_id=?',(shot_id,segment_id)).fetchone():
                existing_wait=db.execute("""SELECT id,payload FROM events WHERE kind='budget_waiting' AND state='pending'
                    AND json_extract(payload,'$.shot_id')=? AND json_extract(payload,'$.script_id')=?
                    AND json_extract(payload,'$.segment_version')=? AND json_extract(payload,'$.segment_script_id')=?""",
                    (shot_id,p['script_id'],segment['version'],segment['script_id'])).fetchone()
                manual=isinstance(request_context,dict) and request_context.get('retry_of')
                if manual:
                    # A later explicit user confirmation replaces the older plan for that shot.
                    same=existing_wait and json.loads(existing_wait['payload']).get('request',{}).get('request_key')==request_context['request_key']
                    if not same:
                        db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='budget_waiting'
                            AND state IN ('pending','retry_ready','reconfirm') AND json_extract(payload,'$.shot_id')=?""",
                            (now(),shot_id))
                        existing_wait=None
                if not existing_wait:
                    payload={'project_id':project_id,'script_id':p['script_id'],
                        'segment_id':segment_id,'shot_id':shot_id,'segment_version':segment['version'],
                        'segment_script_id':segment['script_id']}
                    if isinstance(request_context,dict):
                        from .worker import redact,redaction_environment
                        allowed=('model','resolution','duration','image_count','issue_key','request_key','retry_of','automatic')
                        payload['request']={key:(redact(value,redaction_environment())[:300] if isinstance(value,str) else value)
                                            for key,value in request_context.items() if key in allowed and isinstance(value,(str,int,float,bool))}
                        if manual:
                            payload['request'].update(kind=request_context['kind'],plan_id=request_context.get('plan_id'),
                                amount=(request_context.get('pricing') or {}).get('amount'),
                                confirmation_source=request_context.get('confirmation_source'))
                    self.event(db,'budget_waiting',payload,'pending')
            existing=db.execute("SELECT payload FROM events WHERE kind='budget_blocked' AND state IN ('pending','sending','accepted','delivery_unknown')").fetchall()
            if not any(json.loads(row['payload']).get('script_id')==p['script_id'] for row in existing):
                self.event(db, 'budget_blocked', {'project_id':project_id,'script_id':p['script_id'],
                                                  'segment_id':segment_id,'shot_id':shot_id}, 'pending')
            if segment_id:
                db.execute("UPDATE segments SET status='blocked',issue='视频重做预算不足，其他工作可继续' WHERE id=?", (segment_id,))
            self.touch(db)

    def note_price_wait(self, project_id, data, expected=None):
        """Remember a valid retake whose official price is temporarily unavailable."""
        from .pricing import RATES
        if data.get('kind')!='video_retake' or not isinstance(data.get('model'),str) or data['model'] not in RATES:return
        if not isinstance(data.get('resolution'),str) or data['resolution'] not in RATES[data['model']]:return
        try:
            duration=Decimal(str(data.get('duration')));images=int(data.get('image_count',0))
            if not duration.is_finite() or not 0<duration<=15 or images not in (0,1):return
        except (ValueError,TypeError,ArithmeticError):return
        with self.connect(self.path_for(project_id),True) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT * FROM segments WHERE id=?',(data.get('segment_id'),)).fetchone()
            shot=db.execute('SELECT id FROM shots WHERE id=? AND segment_id=?',(data.get('shot_id'),data.get('segment_id'))).fetchone()
            if not segment or not shot or p['paused'] or p['state']=='讨论':return
            if expected is not None and (p['script_id'],segment['script_id'],segment['version'])!=expected:return
            payload={'project_id':project_id,'script_id':p['script_id'],'segment_id':segment['id'],
                     'segment_version':segment['version'],'segment_script_id':segment['script_id'],
                     'shot_id':shot['id'],'model':data['model'],'resolution':data['resolution'],
                     'duration':str(duration),'image_count':images,'issue_key':str(data.get('issue_key') or '').strip(),
                     'request_key':str(data.get('request_key') or ''),'automatic':data.get('automatic',True) is not False}
            rows=db.execute("SELECT payload FROM events WHERE kind='price_waiting' AND state='pending'").fetchall()
            dedup={key:value for key,value in payload.items() if key!='request_key'}
            if any({key:value for key,value in json.loads(row['payload']).items() if key!='request_key'}==dedup for row in rows):return
            self.event(db,'price_waiting',payload,'pending')
            db.execute("UPDATE segments SET status='blocked',issue='视频价格待核实，其他工作可继续' WHERE id=? AND (status!='blocked' OR issue='视频价格待核实，其他工作可继续')",(segment['id'],))
            self.touch(db)

    def discard_stale_price_waits(self, project_id):
        """Retire obsolete waits even when their old price cannot be queried."""
        with self.connect(self.path_for(project_id),True) as db:
            p=db.execute('SELECT script_id FROM project').fetchone()
            changed=0
            for event in db.execute("SELECT id,payload FROM events WHERE kind='price_waiting' AND state='pending'").fetchall():
                data=json.loads(event['payload'])
                seg=db.execute('SELECT version,script_id FROM segments WHERE id=?',(data.get('segment_id'),)).fetchone()
                if not seg or p['script_id']!=data.get('script_id') or seg['version']!=data.get('segment_version') or seg['script_id']!=data.get('segment_script_id'):
                    changed+=db.execute("UPDATE events SET state='superseded',updated=? WHERE id=? AND state='pending'",(now(),event['id'])).rowcount
            if changed:self.touch(db)
            return changed

    def resolve_price_wait(self, project_id, event_id):
        with self.connect(self.path_for(project_id),True) as db:
            event=db.execute("SELECT * FROM events WHERE id=? AND kind='price_waiting' AND state='pending'",(event_id,)).fetchone()
            if not event:return False
            payload=json.loads(event['payload']);p=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT * FROM segments WHERE id=?',(payload['segment_id'],)).fetchone()
            if p['paused'] or p['state']=='讨论' or (segment and segment['paused']):return False
            if not segment or p['script_id']!=payload['script_id'] or segment['version']!=payload['segment_version'] or segment['script_id']!=payload['segment_script_id']:
                db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),event_id));self.touch(db);return False
            db.execute("UPDATE events SET state='completed',updated=? WHERE id=?",(now(),event_id))
            still_waiting=False
            for row in db.execute("SELECT payload FROM events WHERE kind='price_waiting' AND state='pending'"):
                other=json.loads(row['payload'])
                if (other.get('segment_id')==segment['id'] and other.get('script_id')==p['script_id']
                    and other.get('segment_version')==segment['version'] and other.get('segment_script_id')==segment['script_id']):
                    still_waiting=True;break
            if not still_waiting:
                db.execute("UPDATE segments SET status='pending',issue='' WHERE id=? AND issue='视频价格待核实，其他工作可继续'",(segment['id'],))
            active=db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown') LIMIT 1").fetchone()
            from .local_claim import next_event
            pending=next_event(db,ready=False,continuations_only=True) or next_event(db,ready=False)
            handoff=run_control.current_handoff(db)
            already_created=payload.get('request_key') and db.execute('SELECT 1 FROM jobs WHERE request_key=?',(payload['request_key'],)).fetchone()
            if not already_created and p['state']=='预览完成':db.execute("UPDATE project SET state='制作中'")
            if not already_created and pending and pending['kind']=='local_continuation':
                continuation=json.loads(pending['payload'])
                ids=list(continuation.get('price_event_ids') or [])
                if continuation.get('price_event_id') and continuation['price_event_id'] not in ids:ids.append(continuation['price_event_id'])
                if event_id not in ids:ids.append(event_id)
                continuation['price_event_ids']=ids
                db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(continuation,ensure_ascii=False),now(),pending['id']))
            if not already_created and not active and not pending and not handoff:
                self.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                           'fingerprint':self.production_fingerprint(db),'attempt':1,'reason':'视频价格已恢复','price_event_id':event_id},'pending')
            self.touch(db);return True

    def record_preview_failure(self, db, project_id, job, detail, asset_id=None):
        if run_control.finish_single(self,db,'failed',str(detail),job['id']):return
        p=db.execute('SELECT * FROM project').fetchone()
        if p['legacy'] or p['script_id']!=job['script_id']:return
        repeats=0
        for previous in db.execute("SELECT state,detail,input_snapshot FROM jobs WHERE kind='edit' AND state IN ('completed','failed') AND script_id=? ORDER BY rowid DESC",(job['script_id'],)):
            if previous['state']!='failed' or previous['detail']!=str(detail):break
            if job['input_snapshot'] and previous['input_snapshot'] and previous['input_snapshot']!=job['input_snapshot']:break
            repeats+=1
        if repeats < 3:
            payload={'script_id':job['script_id'],'job_id':job['id'],'reason':str(detail)}
            if asset_id:payload['asset_id']=asset_id
            existing=None
            for row in db.execute("SELECT id,payload FROM events WHERE kind='preview_failed' AND state='pending' ORDER BY rowid"):
                try:info=json.loads(row['payload'])
                except (ValueError,TypeError):continue
                if not isinstance(info,dict) or info.get('script_id')!=job['script_id'] or info.get('reason')!=str(detail):continue
                old=db.execute("SELECT input_snapshot FROM jobs WHERE id=? AND kind='edit'",(info.get('job_id'),)).fetchone()
                if old and old['input_snapshot'] and job['input_snapshot'] and old['input_snapshot']==job['input_snapshot']:
                    existing=row['id'];break
            if existing:
                db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),existing))
            else:self.event(db,'preview_failed',payload,'pending')
        elif repeats == 3:
            for previous in db.execute("SELECT id,payload FROM events WHERE kind='preview_failed' AND state='pending'").fetchall():
                try:payload=json.loads(previous['payload'])
                except (ValueError,TypeError):continue
                old=db.execute("SELECT input_snapshot FROM jobs WHERE id=? AND kind='edit'",(payload.get('job_id'),)).fetchone() if isinstance(payload,dict) else None
                same_input=not job['input_snapshot'] or not old or not old['input_snapshot'] or old['input_snapshot']==job['input_snapshot']
                if isinstance(payload,dict) and payload.get('script_id')==job['script_id'] and payload.get('reason')==str(detail) and same_input:
                    db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),previous['id']))
            self.event(db,'coordination_required',{'project_id':project_id,'script_id':job['script_id'],'job_id':job['id'],'reason':'预览同一问题连续失败三次，需核对'},'pending')

    def fail_running_preview(self, project_id, job_id, detail):
        """Record a crashed render only if this same task is still running."""
        with self.connect(self.path_for(project_id),True) as db:
            job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='edit' AND state='running'",(job_id,)).fetchone()
            if not job:return False
            db.execute("UPDATE jobs SET state='failed',detail=?,updated=? WHERE id=?",(str(detail),now(),job_id))
            self.record_preview_failure(db,project_id,job,detail)
            self.touch(db)
            return True

    @staticmethod
    def close_codex_progress(db, job_id):
        """Progress belongs to its Codex parent. Never change submitted media jobs."""
        from .worker import redact, redaction_environment
        progress=db.execute("""SELECT id,state,detail,segment_version,script_id FROM jobs
            WHERE kind IN ('script','director','art','review') AND (state IN ('queued','running')
                OR (state='unknown' AND detail LIKE '所属 Codex 待核实；原进度%'))
            AND request_key LIKE ?""",('progress:'+job_id+':%',)).fetchall()
        if progress:
            secrets=redaction_environment()
            for item in progress:
                previous=redact(item['detail'] or '',secrets).replace('\r',' ').replace('\n',' ').strip()
                if item['state']=='unknown':previous=previous.partition('；原说明：')[2]
                scope='段落 v'+str(item['segment_version']) if item['segment_version'] else '剧本 '+str(item['script_id'])
                message='所属 Codex 已结束，'+scope+' 工作结果待核实'+('；最后记录：'+previous[:240] if previous else '')
                db.execute("UPDATE jobs SET state='unknown',detail=?,updated=? WHERE id=?",(message,now(),item['id']))
        return len(progress)

    def update_job(self, project_id, job_id, state, remote_id=None, detail='', recoverable_exit=False, *, result=None, invalid_receipt=False, process_exit=None):
        if state not in ('queued', 'running', 'submitting', 'submitted', 'unknown', 'completed', 'failed', 'cancelled'):
            raise ValueError('任务状态无效')
        # Job details are exposed through the API, dashboard, snapshots and
        # reconciliation events. Sanitize before any of those are persisted.
        from .worker import redact,redaction_environment
        detail=redact(detail,redaction_environment())
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job:
                raise ValueError('任务不存在')
            if (job['kind'] in ('video','video_retake') and job['remote_id']
                    and remote_id is not None and job['remote_id'] != remote_id):
                raise Conflict('已绑定的视频远端任务编号不能替换')
            verified_exit=job['kind']=='codex' and type(process_exit) is int and state in ('completed','failed')
            if verified_exit and job['state'] in TERMINAL:return
            if job['state'] in TERMINAL and state != job['state']:
                raise Conflict('任务已结束')
            if job['kind']=='codex':
                old_result=db.execute("SELECT state FROM events WHERE id=? AND kind='codex_result'", ('result-'+job_id,)).fetchone()
                if job['state'] in TERMINAL:return
                if old_result:
                    if not verified_exit or old_result['state']!='unknown' or job['state']!='unknown':return
                    if db.execute("SELECT 1 FROM events WHERE id=?",('exit-'+job_id,)).fetchone():return
                    # A late, matching process receipt proves exit only. Do not
                    # rewrite the original unknown outcome or replay any work.
                    state='unknown'
                    detail=job['detail']
                    recoverable_exit=False
                if verified_exit:
                    self.event(db,'codex_exit',{'job_id':job_id,'script_id':job['script_id'],
                        'exit_code':process_exit},'recorded','exit-'+job_id)
            decision=None
            if job['kind']=='codex' and state=='unknown' and invalid_receipt:
                self.event(db,'codex_result',{'job_id':job_id,'outcome':'unknown','reason':detail,
                    'run_id':run_control.run_id(db,job['script_id'])},'unknown','result-'+job_id)
            if job['kind']=='codex' and state=='completed':
                try:
                    decision=run_control.validate_result(self,db,job,result)
                except (ValueError,KeyError,TypeError,AttributeError,RecursionError):
                    decision={'outcome':'unknown','reason':'回执关联的制作记录损坏，需核对原始产物',
                              'job_id':job_id,'run_id':run_control.run_id(db,job['script_id'])}
                if decision:
                    outcome=decision['outcome']
                    detail=redact(decision['reason'],redaction_environment())[:500]
                    decision={**decision,'reason':detail}
                    if 'stage' in decision:
                        decision['stage']=redact(decision['stage'],redaction_environment())
                    self.event(db,'codex_result',decision,outcome,'result-'+job_id)
                    if outcome in ('failed','blocked','unknown'):
                        state='unknown' if outcome=='unknown' else 'failed'
                        recoverable_exit=False
                    elif outcome=='superseded':
                        state='cancelled'
            if verified_exit and state=='unknown':
                from .single_run import policy
                if not policy(db):
                    state='failed'
                    detail='Codex 已退出，产物待核实。'+redact(detail,redaction_environment())[:420]
                    recoverable_exit=False
            if job['kind'] in ('script','director','art','review') and job['state']=='unknown' and state!='unknown':
                if state not in ('completed','failed','cancelled'):
                    raise Conflict('待核实任务不能直接恢复运行；先核对并记录结果')
                if not str(detail or '').strip():
                    raise ValueError('解除待核实状态需记录核对依据')
                match=re.match(r'^progress:(j[0-9a-f]{32}):',job['request_key'] or '')
                if match:
                    parent=db.execute("SELECT state FROM jobs WHERE id=? AND kind='codex'",(match.group(1),)).fetchone()
                    if not parent or parent['state'] not in TERMINAL:
                        raise Conflict('所属 Codex 仍在运行或状态不明，请先核对其状态')
                self.event(db,'progress_reconciled',{'job_id':job_id,'state':state,'evidence':str(detail).strip()})
            if job['state'] in ('submitting', 'submitted', 'running', 'unknown') and job['kind'] in ('video', 'video_retake') and state == 'cancelled':
                raise Conflict('已提交视频不能标记为取消')
            db.execute('UPDATE jobs SET state=?,remote_id=COALESCE(?,remote_id),detail=?,updated=? WHERE id=?', (state, remote_id, str(detail), now(), job_id))
            if job['kind']=='video_retake' and job['state']=='queued' and state=='cancelled':
                self.resume_affordable_queued_retakes(db,project_id)
                if amount(job['cost'])>0:self.reconsider_budget_waits(db,project_id)
            if job['kind']=='codex' and state=='unknown' and job['state']!='unknown':
                self.mark_codex_progress_unknown(db,job_id)
            stop=False
            if state in ('failed','unknown') and job['kind'] in ('codex','edit','video','video_retake','art','review','script','director'):
                stop=run_control.finish_single(self,db,decision['outcome'] if decision else state,
                    detail or '本次任务失败或结果待核实', job_id)
            if job['kind']=='codex' and state in TERMINAL and job['state'] not in TERMINAL:
                progress=self.close_codex_progress(db,job_id)
            if job['kind'] == 'codex' and state in ('completed', 'failed') and job['state'] not in TERMINAL:
                from . import scheduler
                scheduler.on_exit(self,db,path,job,state,decision,progress,stop,recoverable_exit,detail)
            if not stop and job['kind'] in ('video','video_retake') and state in ('completed','failed') and job['state'] not in TERMINAL:
                self.video_result_event(db, job, state, path)
            if job['kind']=='edit' and state=='failed' and job['state'] not in TERMINAL:
                self.record_preview_failure(db,project_id,job,detail)
            self.touch(db)

    def note_video_monitor(self, project_id, job_id, detail):
        """Update a live video's monitor message without changing its state."""
        with self.connect(self.path_for(project_id), True) as db:
            changed=db.execute("UPDATE jobs SET detail=?,updated=? WHERE id=? AND kind IN ('video','video_retake') AND state IN ('submitted','running') AND detail!=?",
                               (detail,now(),job_id,detail)).rowcount
            if changed:self.touch(db)

    def note_queued_video_block(self, project_id, job_id, reason):
        """Keep a rejected pre-submission task visible without claiming a request was sent."""
        with self.connect(self.path_for(project_id), True) as db:
            row=db.execute("SELECT detail FROM jobs WHERE id=? AND kind IN ('video','video_retake') AND state='queued'",(job_id,)).fetchone()
            if not row:return
            try:
                detail=json.loads(row['detail'])
                if not isinstance(detail,dict):raise ValueError('not an object')
                detail['blocked_reason']=str(reason)
                detail=json.dumps(detail,ensure_ascii=False)
            except (ValueError,TypeError):
                detail='未提交：'+str(reason)
            changed=db.execute("UPDATE jobs SET detail=?,updated=? WHERE id=? AND state='queued'",
                               (detail,now(),job_id)).rowcount
            if changed:self.touch(db)

    def resume_affordable_queued_retakes(self, db, project_id):
        """Reconsider budget-blocked queued work after a reservation is released."""
        project=db.execute('SELECT * FROM project').fetchone()
        committed=sum((amount(row['cost']) for row in db.execute("""SELECT cost FROM jobs
            WHERE kind='video_retake' AND state NOT IN ('queued','cancelled')""")),Decimal(0))
        available=amount(project['budget']);ready=[];still_blocked=set()
        for job in db.execute("""SELECT j.*,s.version AS current_version,s.script_id AS current_script
            FROM jobs j JOIN segments s ON s.id=j.segment_id
            WHERE j.kind='video_retake' AND j.state='queued' ORDER BY j.rowid""").fetchall():
            committed+=amount(job['cost'])
            try:detail=json.loads(job['detail'])
            except (TypeError,ValueError):continue
            if not isinstance(detail,dict) or '预算不足' not in detail.get('blocked_reason',''):continue
            if job['segment_version']!=job['current_version'] or job['script_id']!=job['current_script']:continue
            if committed>available:
                still_blocked.add(job['segment_id']);continue
            detail.pop('blocked_reason',None)
            db.execute('UPDATE jobs SET detail=?,updated=? WHERE id=?',(json.dumps(detail,ensure_ascii=False),now(),job['id']))
            db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='budget_waiting' AND state='pending'
                AND json_extract(payload,'$.shot_id')=? AND json_extract(payload,'$.segment_version')=?
                AND json_extract(payload,'$.segment_script_id')=?""",(now(),job['shot_id'],job['segment_version'],job['script_id']))
            ready.append(job)
        if not ready:return
        for segment_id in {job['segment_id'] for job in ready}-still_blocked:
            db.execute("UPDATE segments SET status='pending',issue='' WHERE id=? AND issue='视频重做预算不足，其他工作可继续'",(segment_id,))
        if not db.execute("SELECT 1 FROM segments WHERE issue='视频重做预算不足，其他工作可继续' LIMIT 1").fetchone():
            db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='budget_blocked' AND state IN ('pending','delivery_unknown','delivery_rejected','accepted')",(now(),))
        if not project['legacy'] and project['script_id'] and project['state']!='讨论':
            pending=None
            for row in db.execute("SELECT * FROM events WHERE kind='local_continuation' AND state='pending' ORDER BY rowid"):
                payload=json.loads(row['payload'])
                if payload.get('reason')=='预算预留已释放' and payload.get('script_id')==project['script_id']:
                    pending=(row,payload);break
            if pending:
                row,payload=pending
                payload['job_ids']=list(dict.fromkeys(payload.get('job_ids',[])+[job['id'] for job in ready]))
                db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),row['id']))
            else:
                self.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                           'reason':'预算预留已释放','job_ids':[job['id'] for job in ready]},'pending')

    def reconsider_budget_waits(self, db, project_id):
        """Recheck uncreated requests once when a real reservation is released."""
        rows=db.execute("""SELECT id FROM events WHERE kind='budget_waiting' AND state='pending'
            AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.shot_id=json_extract(events.payload,'$.shot_id')
                AND j.kind='video_retake' AND j.state='queued'
                AND j.segment_version=json_extract(events.payload,'$.segment_version')
                AND j.script_id=json_extract(events.payload,'$.segment_script_id'))""").fetchall()
        if not rows:return
        ids=[row['id'] for row in rows]
        for event_id in ids:
            db.execute("""UPDATE events SET state=CASE WHEN json_extract(payload,'$.request.retry_of') IS NOT NULL
                THEN 'retry_ready' ELSE 'superseded' END,updated=? WHERE id=?""",(now(),event_id))
        project=db.execute('SELECT * FROM project').fetchone()
        if project['legacy'] or project['state']=='讨论' or not project['script_id']:return
        for event in db.execute("SELECT id,payload FROM events WHERE kind='local_continuation' AND state='pending'"):
            payload=json.loads(event['payload'])
            if payload.get('reason')=='预算预留释放后重新核对' and payload.get('script_id')==project['script_id']:
                payload['budget_wait_ids']=list(dict.fromkeys(payload.get('budget_wait_ids',[])+ids))
                db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
                return
        self.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                   'reason':'预算预留释放后重新核对','budget_wait_ids':ids},'pending')

    def begin_video_submission(self, project_id, job_id, require_storyboard=True, single_run_quote=None):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if not self.owns_run(db):
                raise Conflict('单次项目仅允许对应的单项目服务占用提交机会')
            if self.pending_storyboard_write(db):raise Conflict('创作、分镜或首帧写入结果待核对，不能提交视频')
            job = db.execute('SELECT rowid AS queue_order,* FROM jobs WHERE id=?', (job_id,)).fetchone()
            p = db.execute('SELECT * FROM project').fetchone()
            if not job or job['kind'] not in ('video', 'video_retake') or job['state'] != 'queued':
                raise Conflict('视频任务不存在或已经提交')
            from .video_policy import check_kind
            check_kind(db,job['shot_id'],job['kind'],job['issue_key'],job_id)
            from .retake import verify
            verify(db,job,fresh=False)
            if p['paused']:
                raise Conflict('项目已暂停，不能提交视频')
            from .segment_control import require_active
            require_active(db, job['segment_id'])
            if p['state'] == '讨论':
                raise Conflict('剧本正在讨论，暂不提交新视频')
            from .engine import project_engine_dir
            workflow = project_engine_dir({**dict(p),'path':str(path)}) / 'workflow.json'
            if workflow.is_file():
                try:
                    hold = json.loads(workflow.read_text(encoding='utf-8')).get('hold')
                except (OSError, ValueError, AttributeError) as exc:
                    raise Conflict('无法读取引擎停止状态，不能提交视频') from exc
                if hold:
                    raise Conflict('引擎停止标记仍生效，不能提交视频')
            if db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
                raise Conflict('新版剧本影响范围尚未核对，不能提交视频')
            if db.execute("SELECT 1 FROM events WHERE kind='video_settings_sync_pending' AND state='pending'").fetchone():
                raise Conflict('视频模型设置尚未同步到引擎，不能提交视频')
            if db.execute("SELECT 1 FROM events WHERE kind='script_sync_pending' AND state='pending'").fetchone():
                raise Conflict('剧本尚未同步到引擎，不能提交视频')
            if self.segment_needs_timeline_sync(db,job['segment_id']):
                raise Conflict('调整后的段落或镜头尚未同步核对引擎分镜，不能提交视频')
            if job['kind'] == 'video_retake' and db.execute("SELECT 1 FROM events WHERE kind='budget_sync_pending' AND state='pending'").fetchone():
                raise Conflict('重做预算尚未同步到引擎，不能提交视频')
            segment = db.execute('SELECT * FROM segments WHERE id=?', (job['segment_id'],)).fetchone()
            shot = db.execute('SELECT * FROM shots WHERE id=?', (job['shot_id'],)).fetchone()
            if not segment or segment['version'] != job['segment_version'] or segment['script_id'] != job['script_id']:
                raise Conflict('段落版本已变化，旧任务不能提交')
            if job['kind'] == 'video_retake':
                # A reservation made under an older budget is not permission to
                # submit after the user lowers that budget. Already submitted
                # work still counts; queued reservations retain FIFO priority.
                costs = db.execute("""SELECT cost FROM jobs WHERE kind='video_retake' AND state!='cancelled'
                    AND (state!='queued' OR rowid<=?)""", (job['queue_order'],))
                reserved = sum((amount(row['cost']) for row in costs), Decimal(0))
                if reserved > amount(p['budget']):
                    conflict=Conflict('当前重做预算不足以提交此排队任务；请调整预算或处理更早的预留')
                    conflict.budget_snapshot=(p['script_id'],segment['script_id'],segment['version'],p['budget'])
                    raise conflict
            if segment['stage'] != '视频':
                raise Conflict('段落尚未完成分镜和首帧审查，不能提交视频')
            if (require_storyboard and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                problem=self.completed_frame_review_problem(db,path,p,segment,segment['version']-1)
                if problem:raise Conflict('提交前首帧审查凭据无效：'+problem)
                self.require_automatic_storyboard_inputs(db,path,p,segment)
                self.require_downstream_shot_reviews(db,path,p,segment)
                self.require_engine_direction(db,path,p,segment)
            if require_storyboard:
                problem=self.storyboard_review_problem(db,path,p,segment)
                if problem:raise Conflict(problem)
            if not shot or not shot['engine_id']:
                raise Conflict('镜头尚未绑定引擎镜头 ID')
            if job['kind']=='video':
                from . import action_match
                action_match.check(db,path,p,job['shot_id'],job_id=job_id)
            from .single_run import reserve
            reserve(self, db, job, single_run_quote)
            # Old queued first attempts could carry a retry label. Only retakes
            # have an engine issue key. retry_of is preserved separately.
            db.execute("UPDATE jobs SET state='submitting',issue_key=CASE WHEN kind='video' THEN '' ELSE issue_key END,updated=? WHERE id=?", (now(), job_id))
            self.event(db, 'video_submitting', {'job_id': job_id, 'shot_id': shot['id']})
            self.touch(db)
            current_job=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            return {**dict(current_job), 'engine_id': shot['engine_id']}

    def defer_unissued_video(self, db, job):
        """Only before authorization, return this exact claim to the queue."""
        from .segment_control import paused
        from .single_run import policy
        if not job or not paused(db, job['segment_id']) or policy(db):
            return False
        jid = job['id']
        if (not db.execute("""SELECT 1 FROM jobs WHERE id=? AND state='submitting'
                          AND kind IN ('video','video_retake') AND remote_id IS NULL AND engine_take IS NULL
                          AND NOT EXISTS (SELECT 1 FROM events WHERE id=?)""",
                          (jid,'video-authorization-'+jid)).fetchone()):
            return False
        db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='video_submitting'
                      AND state='recorded' AND json_extract(payload,'$.job_id')=?""", (now(), jid))
        db.execute("UPDATE jobs SET state='queued',updated=? WHERE id=?", (now(),jid))
        db.execute("""UPDATE events SET state='pending',updated=? WHERE id=?
                      AND kind='video_dispatch' AND state='claimed'""", (now(), 'video-dispatch-'+jid))
        self.touch(db)
        return True

    def validate_video_handoff(self, project_id, job_id):
        """Recheck after planning, while this process has not called the engine."""
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            job=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            if not job or job['kind'] not in ('video','video_retake') or job['state']!='submitting':
                return False
            p=db.execute('SELECT * FROM project').fetchone()
            seg=db.execute('SELECT * FROM segments WHERE id=?',(job['segment_id'],)).fetchone()
            if seg and seg['paused'] and self.defer_unissued_video(db,job):
                return False
            changed=(p['paused'] or p['state']=='讨论' or not seg or seg['paused'] or seg['stage']!='视频' or
                     seg['version']!=job['segment_version'] or seg['script_id']!=job['script_id'])
            pending=db.execute("SELECT 1 FROM events WHERE (kind IN ('script_impact_pending','script_sync_pending','video_settings_sync_pending') OR (kind='budget_sync_pending' AND ?='video_retake')) AND state='pending' LIMIT 1",(job['kind'],)).fetchone() or self.segment_needs_timeline_sync(db,job['segment_id']) or self.pending_storyboard_write(db)
            problem=self.storyboard_review_problem(db,path,p,seg) if not changed and not pending else ''
            if not changed and not pending and not problem:
                problem=self.first_frame_problem(db,path,p,seg,allow_prior=True)
            if (not changed and not pending and not problem and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'
                    and os.environ.get('VIDEO_FLOW_SIMULATION')!='1'):
                problem=self.completed_frame_review_problem(db,path,p,seg,seg['version']-1)
                if not problem:
                    try:
                        self.require_automatic_storyboard_inputs(db,path,p,seg)
                        self.require_downstream_shot_reviews(db,path,p,seg)
                        self.require_engine_direction(db,path,p,seg)
                    except (Conflict,ValueError,OSError) as exc:problem=str(exc)
            if not changed and not pending and not problem and job['kind']=='video':
                from . import action_match
                try:action_match.check(db,path,p,job['shot_id'],job_id=job_id)
                except Conflict as exc:problem=str(exc)
            if not changed and not pending and not problem:return True
            reason=('提交准备期间'+problem+'；未提交') if problem else '提交准备期间项目暂停、版本或配置变化；未提交'
            self._settle_unaccepted(db,project_id,job,reason)
            return False

    def begin_local_job(self, project_id, job_id, kind, *, managed_preview=False):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            project = db.execute('SELECT * FROM project').fetchone()
            if not job or job['kind'] != kind or job['state'] != 'queued':
                raise Conflict('任务不存在或已经启动')
            if project['paused'] or project['legacy'] or project['state'] == '讨论' or project['script_id'] != job['script_id']:
                raise Conflict('项目已暂停或剧本版本已变化')
            if db.execute("SELECT 1 FROM events WHERE kind='script_sync_pending' AND state='pending'").fetchone():
                raise Conflict('剧本尚未同步到引擎')
            if kind=='edit':
                # Avoid repeatedly invoking the renderer for the same proven
                # order mismatch, while allowing work and a retry after repair.
                reason='本地预览未完成：看板段落／镜头顺序与引擎分镜不一致，请先核对并同步，未导出预览'
                last=db.execute("SELECT state,detail FROM jobs WHERE kind='edit' AND state IN ('completed','failed') AND script_id=? ORDER BY rowid DESC LIMIT 3",(job['script_id'],)).fetchall()
                if len(last)==3 and all(row['state']=='failed' and row['detail']==reason for row in last):
                    from .engine import project_engine_dir
                    try:
                        board=json.loads((project_engine_dir({**dict(project),'path':str(path)})/'shots.json').read_text(encoding='utf-8'))
                        actual=[item['id'] for item in board['shots']]
                        expected=[row['engine_id'] for row in db.execute('SELECT shots.engine_id FROM shots JOIN segments ON shots.segment_id=segments.id ORDER BY segments.position,shots.position,shots.id')]
                    except (OSError,ValueError,TypeError,KeyError):
                        actual=expected=None
                    if actual is not None and actual!=expected:
                        raise Conflict('预览镜头顺序仍不一致；请先修复看板与引擎分镜，再重新导出')
            return self.activate_local_job(db,job,managed_preview=managed_preview)

    @staticmethod
    def is_provisional_edit(job):
        return job['request_key']=='provisional:'+job['id']

    @staticmethod
    def preview_overtaken(db,job):
        # A rejected take can change the placeholder explanation without
        # changing any asset. A result already claimed for review counts too.
        return bool(db.execute("""SELECT 1 FROM events WHERE kind='video_result' AND rowid >
            (SELECT rowid FROM events WHERE id=?) LIMIT 1""",('preview-launch-'+job['id'],)).fetchone())

    def activate_local_job(self,db,job,*,managed_preview):
        """Persist the input and launch intent inside the caller's claim transaction."""
        from .segment_control import require_job
        require_job(db, job['kind'], job['segment_id'])
        job_id=job['id']
        snapshot=self.timeline_snapshot(db)
        if managed_preview and job['kind']=='edit':
            self.event(db,'preview_launch',{'job_id':job_id,'script_id':job['script_id']},
                       'preparing','preview-launch-'+job_id)
        db.execute("UPDATE jobs SET state='running',updated=?,detail='正在生成本地预览',input_snapshot=? WHERE id=?", (now(),snapshot,job_id))
        self.touch(db)
        return {**dict(job),'state':'running','input_snapshot':snapshot}

    def begin_codex_launch(self, project_id, job_id, *, contract=None):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            project = db.execute('SELECT * FROM project').fetchone()
            if not job or job['kind'] != 'codex' or job['state'] != 'queued':
                raise Conflict('Codex 任务已启动或不存在')
            if project['paused'] or project['legacy'] or project['state']=='讨论' or project['script_id'] != job['script_id']:
                raise Conflict('项目已暂停或剧本版本已变化')
            from .local_claim import claim_allowed
            if not claim_allowed(db, job, contract):
                raise Conflict('段落范围已变化，未启动旧任务')
            from .edit_review import link
            try:
                link(db,project,job_id)
            except (ValueError,KeyError,TypeError) as exc:
                raise Conflict('审剪预览已变化，未启动旧版任务') from exc
            if contract:
                if (contract.get('run_id')!=run_control.run_id(db,job['script_id'])
                        or contract.get('job_id')!=job_id or contract.get('script_id')!=job['script_id']):
                    raise Conflict('运行范围已经变化')
                from .result_evidence import baseline
                self.event(db,'codex_launch',{**contract, 'fingerprint':self.production_fingerprint(db),
                                              'evidence_start':baseline(db)},
                           'recorded','launch-'+job_id)
            db.execute("UPDATE jobs SET state='running',detail='正在启动 Codex',updated=? WHERE id=?",(now(),job_id))
            self.touch(db)

    def return_unstarted_codex(self, project_id, job_id):
        """Return a claimed task only while it is provably still unstarted."""
        with self.connect(self.path_for(project_id),True) as db:
            return self._return_unstarted_codex(db,job_id,'启动前项目状态变化，未启动 Codex')

    def _return_unstarted_codex(self, db, job_id, detail):
        job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex' AND state='queued'",(job_id,)).fetchone()
        if not job:return False
        request=job['request_key'] or ''
        if request.startswith('handoff:'):event_id=request[8:];next_state='queued_local'
        elif request.startswith('local:'):event_id=request[6:];next_state='pending'
        else:return False
        event=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
        if not event and ':retry:' in event_id:
            event_id=event_id.rsplit(':retry:',1)[0]
            event=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
        if not event or event['state']!='claimed':return False
        project=db.execute('SELECT * FROM project').fetchone()
        if project['legacy'] or project['state']=='讨论' or project['script_id']!=job['script_id']:
            next_state='superseded'
        db.execute("UPDATE jobs SET state='cancelled',detail=?,updated=? WHERE id=?",(detail,now(),job_id))
        db.execute("UPDATE events SET state=?,error='',next_attempt=0,updated=? WHERE id=?",(next_state,now(),event_id))
        self.touch(db)
        return True

    def attach_codex_supervisor(self, project_id, job_id, pid):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            changed = db.execute("UPDATE jobs SET supervisor_pid=?,detail=?,updated=? WHERE id=? AND kind='codex' AND state='running' AND supervisor_pid IS NULL",
                                 (int(pid),'Codex 已启动，进程 '+str(pid),now(),job_id)).rowcount
            if changed != 1:
                raise Conflict('Codex 任务状态已变化，不能登记进程')
            self.touch(db)

    @staticmethod
    def mark_codex_progress_unknown(db,job_id):
        from .worker import redact,redaction_environment
        secrets=redaction_environment()
        rows=db.execute("""SELECT id,state,detail FROM jobs WHERE kind IN ('script','director','art','review')
            AND state IN ('queued','running') AND request_key LIKE ?""",('progress:'+job_id+':%',)).fetchall()
        for row in rows:
            state='运行中' if row['state']=='running' else '排队中'
            previous=redact(row['detail'] or '',secrets)
            db.execute("UPDATE jobs SET state='unknown',detail=?,updated=? WHERE id=?",
                       (f'所属 Codex 待核实；原进度{state}；原说明：{previous}',now(),row['id']))
        return len(rows)

    def restore_live_codex_progress(self, project_id, job_id):
        """Restore only progress whose previous state was saved during uncertainty."""
        with self.connect(self.path_for(project_id),True) as db:
            parent=db.execute("SELECT state FROM jobs WHERE id=? AND kind='codex'",(job_id,)).fetchone()
            if not parent or parent['state']!='running':return
            rows=db.execute("""SELECT id,detail FROM jobs WHERE kind IN ('script','director','art','review')
                AND state='unknown' AND request_key LIKE ?""",('progress:'+job_id+':%',)).fetchall()
            changed=0
            for row in rows:
                for label,state in (('运行中','running'),('排队中','queued')):
                    marker='所属 Codex 待核实；原进度'+label
                    detail=row['detail'] or ''
                    if detail==marker:previous=''
                    elif detail.startswith(marker+'；原说明：'):previous=detail[len(marker+'；原说明：'):]
                    else:continue
                    restored=('恢复前最后记录：'+previous) if previous else '已确认所属 Codex 仍在运行，等待进度更新'
                    db.execute('UPDATE jobs SET state=?,detail=?,updated=? WHERE id=?',(state,restored,now(),row['id']))
                    changed+=1
                    break
            if changed:
                self.event(db,'progress_restored',{'codex_job_id':job_id,'count':changed})
                self.touch(db)

    def finish_preview(self, project_id, job_id, asset_id=None, engine_unchanged=True, video_review_fingerprint=None, audio_issue_fingerprint=None, invalid_reason='', *, preview=None):
        from . import delivery, single_run
        path = self.path_for(project_id)
        if (asset_id is None) == (preview is None):
            raise Conflict('一次只能登记一份剪辑输出')
        if preview is None:
            with self.connect(path) as db:
                row = db.execute("SELECT path FROM assets WHERE id=? AND kind='preview'", (asset_id,)).fetchone()
                if not row:
                    raise Conflict('预览素材不存在')
                relative = row['path']
        else:
            relative = str(preview['path'])
        manifest = delivery.capture(path, relative, job_id)
        if preview is not None and any(name in preview and preview[name] != manifest.get(name)
                                       for name in ('output_sha256', 'manifest_sha256', 'preview_job_id')):
            raise Conflict('剪辑输出、任务或清单已变化，未登记预览')
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            project = db.execute('SELECT * FROM project').fetchone()
            if not job or job['kind'] != 'edit' or job['state'] != 'running':
                raise Conflict('预览任务或输出状态无效')
            if preview is not None:
                if preview.get('script_id') != job['script_id']:
                    raise Conflict('预览输出的剧本版本与剪辑任务不符')
                asset_id = uid('a')
                db.execute("""INSERT INTO assets(id,kind,path,script_id,state,review,issues,created)
                              VALUES(?, 'preview', ?, ?, 'candidate', 'uninspected', ?, ?)""",
                           (asset_id,relative,job['script_id'],str(preview.get('issues') or ''),now()))
            asset = db.execute('SELECT * FROM assets WHERE id=?', (asset_id,)).fetchone()
            if (not asset or asset['kind'] != 'preview' or asset['path'] != relative
                    or asset['script_id'] != job['script_id']):
                raise Conflict('预览任务或输出状态无效')
            if (preview and preview.get('film_review')==1 and preview.get('creative_version')==2
                    and not single_run.policy(db)):
                manifest['film_review']=1
            # A superseded input remains historical. Only compare an edit to
            # the segment windows of the snapshot that actually produced it.
            if project['api_seconds'] and job['input_snapshot'] == self.timeline_snapshot(db):
                problem = delivery.cut_problem(db, project, manifest, path)
                if problem:
                    invalid_reason = invalid_reason or problem
                    manifest.update(verified=False, note=problem)
            delivery.publish(self, db, job, asset, manifest)
            issues=[asset['issues']] if asset['issues'] else []
            if db.execute("SELECT 1 FROM events WHERE kind='timeline_sync_pending' AND state='pending'").fetchone():
                issues.append('段落或镜头调整尚未完成引擎分镜同步核对，预览可能使用旧分镜')
            for segment in db.execute("SELECT position,title,issue FROM segments WHERE issue!='' ORDER BY position,id"):
                issues.append(f"段落 {segment['position']} {segment['title']}：{segment['issue']}")
            # Jobs can appear after rendering starts. Read them while holding the
            # same write transaction used to publish the preview.
            active={}
            for row in db.execute("""SELECT s.engine_id,j.state FROM jobs j JOIN shots s ON s.id=j.shot_id
                WHERE j.kind IN ('video','video_retake') AND j.state IN ('queued','submitting','submitted','running','unknown')
                ORDER BY s.engine_id,j.rowid"""):
                active.setdefault(row['engine_id'] or '未绑定镜号',set()).add(row['state'])
            for shot,states in active.items():
                reason='状态待核实' if 'unknown' in states else '等待提交' if states=={'queued'} else '仍在处理'
                issues.append(f'{shot}：导出时视频任务{reason}，预览使用现有素材或占位，结果到达后需更新')
            if issues:
                db.execute('UPDATE assets SET issues=? WHERE id=?',('；'.join(dict.fromkeys(issues)),asset_id))
            pending_impact=db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone()
            overtaken=self.preview_overtaken(db,job)
            current=(not pending_impact and not overtaken and project['state']!='讨论' and job['script_id']==project['script_id'] and job['input_snapshot'] and
                     job['input_snapshot']==self.timeline_snapshot(db) and engine_unchanged and not invalid_reason and asset['state']!='historical')
            detail=(invalid_reason if invalid_reason else '预览已导出，尚需实际视听检查；素材 '+asset_id if current else '预览生成期间进入剧本讨论或版本、镜头顺序、素材已变化，结果保存为历史版本；素材 '+asset_id)
            if pending_impact and not invalid_reason:
                detail='新版剧本影响尚未核对，本地试看仅存为历史；素材 '+asset_id
            elif overtaken and not invalid_reason:
                detail='预览期间收到视频结果，本次输出保留为历史；素材 '+asset_id
            db.execute("UPDATE jobs SET state=?,detail=?,updated=? WHERE id=?", ('failed' if invalid_reason else 'completed',detail,now(),job_id))
            if not current:
                db.execute("UPDATE assets SET state='historical' WHERE id=?",(asset_id,))
                self.event(db,'preview_stale',{'job_id':job_id,'asset_id':asset_id,'reason':detail})
                if invalid_reason:self.record_preview_failure(db,project_id,job,detail,asset_id=asset_id)
            else:
                db.execute("UPDATE project SET state='预览完成'")
                db.execute("UPDATE assets SET state='historical' WHERE kind='preview' AND id!=? AND state IN ('candidate','selected')",(asset_id,))
                db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='local_continuation' AND state='pending'
                    AND json_extract(payload,'$.reason') IN ('预览时间轴需核对','视频审查需复核','预览对白需核对','预览实片需审剪')
                    AND COALESCE(json_extract(payload,'$.preview_asset_id'),'')!=?""",(now(),asset_id))
                db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='preview_failed' AND state='pending'",(now(),))
                db.execute("UPDATE events SET state='superseded',updated=? WHERE kind='preview_ready' AND state='pending'",(now(),))
                self.event(db, 'preview_ready', {'project_id':project_id,'script_id':job['script_id'],'asset_id':asset_id}, 'pending')
                if video_review_fingerprint:
                    key=hashlib.sha256((job['script_id']+':'+video_review_fingerprint).encode()).hexdigest()
                    event_id='preview-video-review-'+key
                    existing=db.execute('SELECT id,state,payload FROM events WHERE id=?',(event_id,)).fetchone()
                    if not existing:
                        self.event(db,'local_continuation',{'project_id':project_id,'script_id':job['script_id'],
                                   'reason':'视频审查需复核','preview_asset_id':asset_id,
                                   'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',event_id)
                    elif existing['state'] in ('pending','superseded'):
                        payload=json.loads(existing['payload']);payload['preview_asset_id']=asset_id
                        db.execute("UPDATE events SET state='pending',payload=?,updated=? WHERE id=?",(json.dumps(payload,ensure_ascii=False),now(),event_id))
                if audio_issue_fingerprint:
                    key=hashlib.sha256((job['script_id']+':'+audio_issue_fingerprint).encode()).hexdigest()
                    event_id='preview-audio-review-'+key
                    existing=db.execute('SELECT state,payload FROM events WHERE id=?',(event_id,)).fetchone()
                    if not existing:
                        self.event(db,'local_continuation',{'project_id':project_id,'script_id':job['script_id'],
                                   'reason':'预览对白需核对','preview_asset_id':asset_id,
                                   'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',event_id)
                    elif existing['state'] in ('pending','superseded'):
                        payload=json.loads(existing['payload']);payload['preview_asset_id']=asset_id
                        db.execute("UPDATE events SET state='pending',payload=?,updated=? WHERE id=?",(json.dumps(payload,ensure_ascii=False),now(),event_id))
                timing=[part for part in (asset['issues'] or '').split('；') if any(word in part for word in ('预览拼接时长','时间空隙','时间重叠'))]
                if timing:
                    key=hashlib.sha256(json.dumps([job['script_id'],self.timeline_snapshot(db),timing],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                    event_id='preview-timing-'+key
                    existing=db.execute('SELECT id,state FROM events WHERE id=?',(event_id,)).fetchone()
                    if not existing:
                        self.event(db,'local_continuation',{'project_id':project_id,'script_id':job['script_id'],
                                   'reason':'预览时间轴需核对','preview_asset_id':asset_id,
                                   'fingerprint':self.production_fingerprint(db),'attempt':1},'pending',event_id)
                    elif existing['state'] in ('pending','superseded'):
                        row=db.execute('SELECT payload FROM events WHERE id=?',(event_id,)).fetchone()
                        payload=json.loads(row['payload']);payload['preview_asset_id']=asset_id
                        db.execute("UPDATE events SET state='pending',payload=?,updated=? WHERE id=?",(json.dumps(payload,ensure_ascii=False),now(),event_id))
                if preview and preview.get('creative_version')==2:
                    from .edit_review import queue
                    if queue(self,db,project,job,asset,manifest):
                        # Check sound, timing and creative concerns in the same
                        # scoped pass. Retain the actual findings on the asset.
                        db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='local_continuation'
                                   AND state='pending' AND json_valid(payload)
                                   AND json_extract(payload,'$.reason') IN ('预览时间轴需核对','视频审查需复核','预览对白需核对')
                                   AND json_extract(payload,'$.preview_asset_id')=?""", (now(),asset_id))
            self.touch(db)
            return asset_id

    def _settle_unaccepted(self, db, project_id, job, detail, engine_take=None):
        """No send or a correlated, zero-settled refusal. Never refund a mere timeout."""
        if job['state'] not in ('queued','submitting','unknown') or job['remote_id']:
            raise Conflict('视频受理状态已变化，不能撤销费用')
        if job['engine_take'] and engine_take != job['engine_take']:
            raise Conflict('拒收凭据与原候选不符')
        db.execute("""UPDATE jobs SET state='failed',acceptance='not_accepted',cost='0',
                      engine_take=COALESCE(?,engine_take),detail=?,updated=? WHERE id=?""",
                   (engine_take,detail,now(),job['id']))
        db.execute("""UPDATE events SET state='failed',error=?,updated=? WHERE id=?
                      AND kind='video_dispatch' AND state IN ('pending','claimed','unknown')""",
                   (detail,now(),'video-dispatch-'+job['id']))
        if run_control.terminal(db):
            # A delayed rejection settles money without replacing the original stop reason.
            self.touch(db)
        elif not run_control.finish_single(self,db,'failed',detail or '视频未受理',job['id']):
            self.video_result_event(db,job,'failed')
            if job['kind']=='video_retake' and amount(job['cost'])>0:
                self.resume_affordable_queued_retakes(db,project_id)
                self.reconsider_budget_waits(db,project_id)
            self.touch(db)

    def video_receipt(self, project_id, job_id, state, engine_take=None, remote_id=None, detail=''):
        if state not in ('submitted', 'unknown', 'failed'):
            raise ValueError('提交回执状态无效')
        from .worker import redact,redaction_environment
        detail=redact(detail,redaction_environment())
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job or job['state'] not in ('submitting', 'unknown'):
                raise Conflict('任务不在等待提交回执状态')
            if ((job['remote_id'] and remote_id and job['remote_id'] != remote_id)
                    or (job['engine_take'] and engine_take and job['engine_take'] != engine_take)):
                raise Conflict('视频提交回执与原候选或远端编号不符')
            if state == 'failed':
                if job['state']=='unknown' or engine_take:
                    from .payment import verified_rejection
                    if not verified_rejection(db,path,job,engine_take):
                        raise Conflict('缺少可唯一核实的供应商拒收与结零凭据')
                self._settle_unaccepted(db,project_id,job,detail,engine_take)
                return
            if state == 'submitted' and (not engine_take or not remote_id or db.execute(
                    "SELECT 1 FROM jobs WHERE id!=? AND (engine_take=? OR remote_id=?)",
                    (job_id,engine_take,remote_id)).fetchone()):
                raise Conflict('视频提交回执缺失或已有其他任务占用')
            db.execute('UPDATE jobs SET state=?,engine_take=COALESCE(?,engine_take),remote_id=COALESCE(?,remote_id),detail=?,updated=? WHERE id=?',
                       (state, engine_take, remote_id, str(detail), now(), job_id))
            acceptance = {'submitted':'accepted','unknown':'unknown'}[state]
            db.execute('UPDATE jobs SET acceptance=? WHERE id=?', (acceptance, job_id))
            if state == 'unknown':
                run_control.finish_single(self,db,state,detail or '视频提交失败或待核实',job_id)
            self.touch(db)

    def mark_submitting_unknown(self, project_id, job_id):
        """Fence unexpected submission errors without overwriting a later receipt."""
        with self.connect(self.path_for(project_id),True) as db:
            changed=db.execute("UPDATE jobs SET state='unknown',acceptance='unknown',detail=?,updated=? WHERE id=? AND kind IN ('video','video_retake') AND state='submitting'",
                               ('提交过程意外中断，结果待核实；不会自动重复提交',now(),job_id)).rowcount
            if changed:
                from .single_run import finish_interrupted
                finish_interrupted(self,db,project_id)
                self.touch(db)
            return bool(changed)

    def add_asset(self, project_id, data):
        path = self.path_for(project_id)
        relative = Path(str(data.get('path', '')))
        actual = (path / relative).resolve()
        if relative.is_absolute() or not actual.is_relative_to(path.resolve()) or not actual.is_file():
            raise ValueError('素材必须是项目内存在的文件')
        if data.get('kind') not in ('image', 'video', 'preview', 'reference'):
            raise ValueError('素材类型无效')
        with self.connect(path, True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            segment_id = data.get('segment_id') or None
            s = db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone() if segment_id else None
            if segment_id and not s:
                raise ValueError('段落不存在')
            version = data.get('segment_version')
            shot_id = data.get('shot_id') or None
            if shot_id:
                if not s or not db.execute('SELECT 1 FROM shots WHERE id=? AND segment_id=?', (shot_id, segment_id)).fetchone():
                    raise ValueError('素材镜头不属于指定段落')
            if shot_id or (s and data['kind'] in ('image','reference')):
                if version is None or not data.get('script_id'):
                    raise ValueError('段落素材需要生成时的段落版本和剧本版本')
            if data['kind']=='reference' and not data.get('script_id'):
                raise ValueError('参考图需要生成时的剧本版本')
            if data.get('script_id') and not db.execute('SELECT 1 FROM scripts WHERE id=?',(data['script_id'],)).fetchone():
                raise ValueError('素材剧本版本不存在')
            current_script = s['script_id'] if s else p['script_id']
            if (s and version is not None and int(version) != s['version']) or (data.get('script_id') and data['script_id'] != current_script):
                state = 'historical'
            else:
                state = 'candidate'
            asset_id = uid('a')
            db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)', (asset_id, segment_id, shot_id, data['kind'], str(relative), data.get('script_id') or current_script, version, state, 'uninspected', now()))
            db.execute('UPDATE assets SET issues=? WHERE id=?', (str(data.get('issues') or ''), asset_id))
            if shot_id and data['kind']=='video':
                # Cancel only requests still on our side of the submission claim.
                for queued in db.execute("SELECT * FROM jobs WHERE shot_id=? AND kind='video' AND state='queued'",
                                         (shot_id,)).fetchall():
                    self._settle_unaccepted(db,project_id,queued,'已登记同镜头视频，首次请求未发送；如需重做请重新核价')
            if segment_id and data['kind'] in ('image','video') and state=='candidate':
                self.invalidate_previews(db)
                if (s['stage'],data['kind']) in (('首帧','image'),('视频','video')):
                    self.invalidate_passed_review(db,s,'当前阶段新增素材，需要重新审查整个段落')
            self.touch(db)
        return asset_id

    def claim_event(self, project_id, event_id, *, external=False):
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if not self.owns_run(db):
                raise Conflict('单次项目只能从已授权的单项目服务领取')
            event = db.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            if not event or event['kind'] != 'script_confirmed':
                raise ValueError('交接事件不存在')
            if event['state'] not in ('pending', 'sending', 'accepted', 'delivery_unknown'):
                raise Conflict('事件已领取或不再有效')
            p = db.execute('SELECT * FROM project').fetchone()
            payload = json.loads(event['payload'])
            if external and payload.get('dispatch')=='local':
                from .single_run import policy
                if not policy(db):
                    raise Conflict('定稿由本机自动领取，无需外部再次启动')
            # A local preview can finish before an otherwise valid new handoff is claimed.
            from .segment_control import all_paused
            if p['paused'] or all_paused(db) or p['state'] not in ('剧本确定','预览完成') or p['script_id'] != payload['script_id']:
                raise Conflict('项目已暂停或剧本版本已变化')
            active = db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone()
            if active:
                db.execute("UPDATE events SET state='queued_local',updated=? WHERE id=?", (now(), event_id))
                self.touch(db)
                return {**payload, 'queued': True}
            jid = uid('j')
            ts = now()
            db.execute('INSERT INTO jobs(id,kind,state,script_id,cost,created,updated,detail,request_key) VALUES(?,?,?,?,?,?,?,?,?)',
                       (jid, 'codex', 'queued', p['script_id'], '0', ts, ts, '交接已领取，等待启动', 'handoff:' + event_id))
            db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?", (now(), event_id))
            self.touch(db)
        return {**json.loads(event['payload']), 'job_id': jid}

    def claim_waiting_handoff(self, project_id):
        import time
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if not self.owns_run(db):
                return None
            p = db.execute('SELECT * FROM project').fetchone()
            from .segment_control import all_paused
            if p['paused'] or p['state'] == '讨论' or p['legacy'] or all_paused(db):
                return None
            if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone():
                return None
            from .single_run import policy
            # New ordinary confirmations start locally. A scoped first run still needs the explicit claim.
            event = db.execute("""SELECT * FROM events WHERE kind='script_confirmed' AND next_attempt<=?
                AND (state='queued_local' OR (state='pending' AND ? AND CASE WHEN json_valid(payload)
                    THEN json_extract(payload,'$.dispatch')='local' ELSE 0 END))
                ORDER BY rowid LIMIT 1""",(time.time(),not policy(db))).fetchone()
            if not event:
                return None
            payload = json.loads(event['payload'])
            if p['script_id'] != payload['script_id']:
                db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?", (now(), event['id']))
                return None
            jid=uid('j');ts=now()
            request_key=self.codex_request_key(db,'handoff:',event['id'])
            db.execute('INSERT INTO jobs(id,kind,state,script_id,cost,created,updated,detail,request_key) VALUES(?,?,?,?,?,?,?,?,?)',
                       (jid,'codex','queued',p['script_id'],'0',ts,ts,'本机已领取定稿，等待启动 Codex',request_key))
            db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?", (ts,event['id']))
            self.touch(db)
            return {'job_id':jid,'event_id':event['id']}

    def pending_handoffs(self):
        import time
        pending = []
        for p in self.list():
            if p['paused'] or p['legacy']:
                continue
            path = Path(p['path'])
            try:
                with self.connect(path) as db:
                    from .single_run import policy
                    if policy(db):
                        continue
                    expired=db.execute("""SELECT 1 FROM events WHERE kind IN ('script_confirmed','preview_ready','coordination_required','budget_blocked')
                        AND state='sending' AND CAST(strftime('%s',updated) AS INTEGER)<? LIMIT 1""",(int(time.time())-90,)).fetchone()
                if expired:
                    with self.connect(path,True) as db:
                        changed=db.execute("""UPDATE events SET state='delivery_unknown',error='交接回执长时间未记录，结果待核实；不会自动重发',updated=?
                            WHERE kind IN ('script_confirmed','preview_ready','coordination_required','budget_blocked') AND state='sending'
                            AND CAST(strftime('%s',updated) AS INTEGER)<?""",(now(),int(time.time())-90)).rowcount
                        if changed:self.touch(db)
                with self.connect(path) as db:
                    for row in db.execute("""SELECT * FROM events WHERE kind IN
                            ('script_confirmed','preview_ready','coordination_required','budget_blocked')
                            AND state='pending' AND next_attempt<=?
                            AND (kind!='script_confirmed' OR CASE WHEN json_valid(payload)
                                THEN json_extract(payload,'$.dispatch') IS NULL ELSE 1 END)
                            ORDER BY rowid""",(time.time(),)):
                        from .segment_control import all_paused
                        if row['kind']=='script_confirmed' and all_paused(db):continue
                        pending.append((p['id'], dict(row)))
            except (OSError,sqlite3.Error,ValueError):
                # One unavailable project must not stall other outbox events.
                continue
        return pending

    def recover_after_restart(self):
        """Do not assume a child or provider request stopped when the service restarted."""
        for project in self.list():
            if project.get('legacy'):
                continue
            path = Path(project['path'])
            with self.connect(path, True) as db:
                queued=db.execute("SELECT id FROM jobs WHERE kind='codex' AND state='queued'").fetchall()
                changed=sum(self._return_unstarted_codex(db,row['id'],'服务重启前尚未启动，交接已退回队列') for row in queued)
                unstarted=db.execute("SELECT * FROM jobs WHERE kind='edit' AND state='queued'").fetchall()
                for job in unstarted:
                    detail='服务重启前预览尚未启动，等待本地重新处理'
                    db.execute("UPDATE jobs SET state='failed',detail=?,updated=? WHERE id=?",(detail,now(),job['id']))
                    self.record_preview_failure(db,project['id'],job,detail)
                    changed+=1
                changed += db.execute("UPDATE jobs SET state='unknown',detail='服务重启，原任务状态待核实；不会重复启动',updated=? WHERE kind IN ('codex','edit') AND state IN ('queued','running')", (now(),)).rowcount
                parents=db.execute("SELECT id FROM jobs WHERE kind='codex' AND state='unknown'").fetchall()
                for parent in parents:changed+=self.mark_codex_progress_unknown(db,parent['id'])
                stranded=db.execute("""SELECT DISTINCT p.id FROM jobs p JOIN jobs c
                    ON c.request_key LIKE 'progress:'||p.id||':%'
                    WHERE p.kind='codex' AND p.state IN ('completed','failed','cancelled')
                    AND c.kind IN ('script','director','art','review') AND (c.state IN ('queued','running')
                         OR (c.state='unknown' AND c.detail LIKE '所属 Codex 待核实；原进度%'))""").fetchall()
                for parent in stranded:changed+=self.close_codex_progress(db,parent['id'])
                changed += db.execute("UPDATE jobs SET state='unknown',detail='服务重启，视频提交结果待核实；不会重复提交',updated=? WHERE kind IN ('video','video_retake') AND state='submitting'", (now(),)).rowcount
                changed += db.execute("UPDATE events SET state='delivery_unknown',error='服务重启，交接结果待核实',next_attempt=0,updated=? WHERE kind IN ('script_confirmed','preview_ready','coordination_required','budget_blocked','codex_finished') AND state='sending'", (now(),)).rowcount
                observations = db.execute("SELECT id,payload FROM events WHERE kind='visual_request' AND state='running'").fetchall()
                changed += db.execute("UPDATE events SET state='unknown',error='服务重启，原观察任务结果待核实；不会自动重新启动',updated=? WHERE kind='visual_request' AND state='running'",(now(),)).rowcount
                from .scheduler import interrupted_visual
                for observation in observations:
                    try:
                        info=json.loads(observation['payload'])
                    except (ValueError,TypeError):
                        info=None
                    if isinstance(info,dict) and isinstance(info.get('request'),dict):
                        interrupted_visual(self,db,observation['id'],info)
                if changed:
                    self.event(db,'service_recovery',{'count':changed})
                    self.touch(db)
            from .worker import recover_local_exits
            recover_local_exits(self,project['id'],on_restart=True)

    def next_local_event_id(self, project_id):
        """Observe the same ready-event ordering used by the continuation claim."""
        from .local_claim import next_event
        with self.connect(self.path_for(project_id)) as db:
            row = next_event(db)
            return row['id'] if row else None

    def claim_rollback(self, project_id):
        """Claim a local continuation. Kept as the public entry point for existing coordinators."""
        from . import local_claim
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            if not self.owns_run(db):
                return None
            return local_claim.claim(self,db,path,project_id)

    def defer_codex_launch(self, project_id, job_id, reason, delay=15, limit=3, live_lock=False):
        """Retry a known pre-launch transient only; never retry a started process."""
        import time
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job or job['kind'] != 'codex' or job['state'] != 'queued':
                raise Conflict('Codex 任务已启动或不存在，不能自动重试')
            request = job['request_key'] or ''
            if request.startswith('handoff:'):
                event_id, next_state = request[len('handoff:'):], 'queued_local'
            elif request.startswith('local:'):
                event_id, next_state = request[len('local:'):], 'pending'
            else:
                raise Conflict('找不到可恢复的交接事件')
            event = db.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            if not event and ':retry:' in event_id:
                event_id = event_id.rsplit(':retry:', 1)[0]
                event = db.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            if not event or event['state'] != 'claimed':
                raise Conflict('交接事件状态已变化，不能自动重试')
            if live_lock:
                try:
                    payload=json.loads(event['payload'])
                    if not isinstance(payload,dict):raise ValueError('invalid event')
                    current=time.time();started=payload.get('engine_lock_wait_started',current)
                    if type(started) not in (int,float) or not 0<=current-started<=120:raise ValueError('wait expired')
                    payload['engine_lock_wait_started']=started
                    db.execute("UPDATE jobs SET state='cancelled',detail=?,updated=? WHERE id=?",(reason,now(),job_id))
                    db.execute('UPDATE events SET state=?,payload=?,next_attempt=?,error=?,updated=? WHERE id=?',
                               (next_state,json.dumps(payload,ensure_ascii=False),current+delay,reason,now(),event_id))
                    self.touch(db)
                    return next_state
                except (ValueError,TypeError,OverflowError):pass
            attempts = event['launch_attempts'] + 1
            ts = now()
            db.execute("UPDATE jobs SET state='failed',detail=?,updated=? WHERE id=?", (reason, ts, job_id))
            single=run_control.finish_single(self,db,'failed',reason,job_id)
            if single:
                next_state = 'failed'
            elif attempts >= limit:
                next_state = 'failed'
                reason += '；已达到自动重试上限'
            db.execute('UPDATE events SET state=?,launch_attempts=?,next_attempt=?,error=?,updated=? WHERE id=?',
                       (next_state, attempts, time.time() + delay if next_state != 'failed' else 0, reason, ts, event_id))
            if next_state == 'failed' and not single:
                self.event(db, 'coordination_required', {'project_id':project_id, 'reason':reason}, 'pending')
            self.touch(db)
            return next_state

    def begin_handoff_delivery(self, project_id, event_id):
        import time
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            from .single_run import policy
            if policy(db):
                return False
            project=db.execute('SELECT paused,legacy,state,script_id FROM project').fetchone()
            if not project or project['paused'] or project['legacy'] or project['state']=='讨论':
                return False
            event=db.execute("SELECT * FROM events WHERE id=? AND state='pending'",(event_id,)).fetchone()
            if not event or event['kind'] not in ('script_confirmed','preview_ready','coordination_required','budget_blocked'):
                return False
            try:
                payload=json.loads(event['payload'])
                if not isinstance(payload,dict):raise ValueError('invalid event')
            except (ValueError,TypeError):
                raise Conflict('交接事件数据无效，请先检查项目记录')
            script_id=payload.get('script_id')
            stale=bool(script_id and script_id!=project['script_id'])
            if event['kind']=='script_confirmed':
                if payload.get('dispatch') is not None:return False
                stale=stale or script_id!=project['script_id']
            if event['kind']=='preview_ready':
                asset=db.execute("SELECT state,script_id,path FROM assets WHERE id=? AND kind='preview'",(payload.get('asset_id'),)).fetchone()
                stale=stale or not asset or asset['state']=='historical' or asset['script_id']!=project['script_id']
                if not stale:
                    # Legacy notifications have no manifest. For published cuts
                    # compare the actual export inputs again at delivery time.
                    record=db.execute("""SELECT CASE WHEN json_valid(payload) THEN json_extract(payload,'$.timeline_sha256') END
                          FROM events WHERE id=? AND kind='preview_manifest'""",('manifest-'+payload['asset_id'],)).fetchone()
                    pending=db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone()
                    stale=bool(pending or (record and record[0]!=hashlib.sha256(self.timeline_snapshot(db).encode()).hexdigest()))
                    if stale:
                        db.execute("UPDATE assets SET state='historical' WHERE id=?",(payload['asset_id'],))
                        db.execute("""UPDATE project SET state=? WHERE state='预览完成' AND NOT EXISTS
                            (SELECT 1 FROM assets WHERE kind='preview' AND state IN ('candidate','selected'))""",
                            ('剧本确定' if run_control.current_handoff(db) else '制作中',))
            if stale:
                db.execute("UPDATE events SET state='superseded',error='通知版本已过期，未发送',updated=? WHERE id=?",(now(),event_id))
                self.touch(db)
                return False
            if event['kind']=='preview_ready':
                if asset_file_present(path,asset['path']) is not True:
                    self.queue_missing_preview(db,project_id,project['script_id'],payload.get('asset_id'))
                    return False
                self.note_preview_present(db,payload.get('asset_id'))
                # A provisional cut stays visible locally while current video
                # requests run. Delay the Bot notification until those known
                # in-flight requests settle, so incremental previews do not
                # repeatedly wake the Bot. Unknown tasks are surfaced through
                # their own coordination path and do not hold up the preview.
                if db.execute("""SELECT 1 FROM jobs j JOIN segments s ON s.id=j.segment_id
                    WHERE j.kind IN ('video','video_retake') AND j.state IN ('queued','submitting','submitted','running')
                    AND j.segment_version=s.version AND j.script_id=s.script_id LIMIT 1""").fetchone():return False
                for review in db.execute("SELECT id,state,payload FROM events WHERE kind='local_continuation' AND state IN ('pending','claimed')"):
                    try:info=json.loads(review['payload'])
                    except (ValueError,TypeError):continue
                    if not isinstance(info,dict):continue
                    if (info.get('reason')=='旧视频可替换预览占位' and info.get('script_id')==project['script_id']
                            and info.get('preview_asset_id')==payload.get('asset_id')):
                        old=db.execute("SELECT * FROM jobs WHERE id=? AND state='completed'",(info.get('job_id'),)).fetchone()
                        if old and self.old_video_can_improve_preview(db,path,project,old):
                            if review['state']=='pending':return False
                            request='local:'+review['id']
                            if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running') AND (request_key=? OR request_key LIKE ?) LIMIT 1",(request,request+':retry:%')).fetchone():return False
                        continue
                    if info.get('reason')!='预览时间轴需核对' or info.get('script_id')!=project['script_id']:continue
                    if review['state']=='pending':
                        if info.get('preview_asset_id')==payload.get('asset_id'):return False
                        continue
                    request='local:'+review['id']
                    if db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown') AND (request_key=? OR request_key LIKE ?) LIMIT 1",(request,request+':retry:%')).fetchone():return False
            changed=db.execute("UPDATE events SET state='sending',attempts=attempts+1,updated=? WHERE id=? AND state='pending' AND next_attempt<=?",
                               (now(),event_id,time.time())).rowcount
            if changed:self.touch(db)
            return bool(changed)

    def handoff_state(self, project_id, event_id, state, error='', retry_after=0):
        import time
        path = self.path_for(project_id)
        with self.connect(path, True) as db:
            # Never overwrite a simultaneous Bot claim or superseded script version.
            db.execute("UPDATE events SET state=?,error=?,attempts=attempts+?,next_attempt=?,updated=? WHERE id=? AND state IN ('pending','sending','delivery_unknown')",
                       (state, error, int(state == 'sending'), time.time()+retry_after, now(), event_id))
            self.touch(db)

    def retry_handoff(self, project_id, event_id):
        path=self.path_for(project_id)
        with self.connect(path,True) as db:
            event=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
            project=db.execute('SELECT * FROM project').fetchone()
            if not event or event['kind'] not in ('script_confirmed','preview_ready','coordination_required','budget_blocked') or event['state']!='delivery_rejected':
                raise Conflict('只有明确被拒绝的交接通知可以手动重试')
            try:
                payload=json.loads(event['payload'])
                if not isinstance(payload,dict):raise ValueError('invalid event')
            except (ValueError,TypeError):
                raise Conflict('交接事件数据无效，请先检查项目记录')
            script_id=payload.get('script_id')
            if project['paused'] or project['legacy'] or project['state']=='讨论' or (script_id and script_id!=project['script_id']):
                raise Conflict('项目暂停或剧本版本已变化')
            if event['kind']=='script_confirmed' and script_id!=project['script_id']:
                raise Conflict('剧本交接版本已变化')
            if event['kind']=='preview_ready':
                asset=db.execute("SELECT state,script_id FROM assets WHERE id=? AND kind='preview'",(payload.get('asset_id'),)).fetchone()
                if not asset or asset['state']=='historical' or asset['script_id']!=project['script_id']:
                    raise Conflict('该预览已过期，不能重新交接')
            payload['notify_bot'] = True  # An explicit retry authorizes this rejected notice only.
            db.execute("UPDATE events SET state='pending',payload=?,error='',next_attempt=0,updated=? WHERE id=?",
                       (json.dumps(payload,ensure_ascii=False),now(),event_id))
            self.touch(db)
