"""Project-local writing room. Only saved script versions enter the production workflow."""
import re
import threading
from contextlib import contextmanager

from . import codex_runtime, discussion_writer, single_run
from .store import Conflict, now, uid

# Created only when the user sends a first message. Do not put conversations in
# production events, worker prompts, project status documents or global settings.
_TABLE = """CREATE TABLE IF NOT EXISTS script_chat (
    id TEXT PRIMARY KEY, message TEXT NOT NULL, created TEXT NOT NULL,
    reply TEXT, draft_id TEXT, proposal TEXT, error TEXT)"""


def _current(store, db):
    project = dict(db.execute('SELECT * FROM project').fetchone())
    if project['legacy'] or getattr(store, 'only_project', None) or single_run.policy(db):
        raise Conflict('此项目只支持查看剧本，请在普通工作台项目中讨论')
    base = project['script_id']
    draft = None
    if project['state'] == '讨论':
        draft = db.execute("""SELECT id,content FROM scripts WHERE state='draft' AND base_script IS ?
                              ORDER BY created DESC,rowid DESC LIMIT 1""", (base,)).fetchone()
    if not draft and base:
        draft = db.execute('SELECT id,content FROM scripts WHERE id=?', (base,)).fetchone()
    return project, draft['id'] if draft else None, draft['content'] if draft else ''


def _checked(store, db, data):
    project, source, content = _current(store, db)
    if data.get('source_id', ...) != source or data.get('base_script', ...) != project['script_id']:
        raise Conflict('剧本已变化，输入内容已保留。请核对最新稿后再操作')
    return project, source, content


def _turns(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='script_chat'").fetchone():
        return []
    turns = db.execute('SELECT * FROM script_chat ORDER BY rowid DESC LIMIT 30').fetchall()
    return [dict(row) for row in reversed(turns)]


def _text(value, limit, name):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\0' in value:
        raise ValueError(f'{name}不能为空，最多 {limit} 个字符')
    return value.strip()


class Discussion:
    def __init__(self):
        self.lock = threading.RLock()
        self.active = {}

    @contextmanager
    def idle(self, pid):
        with self.lock:
            if pid in self.active:
                raise Conflict('正在回复，请等待完成或先停止本次讨论')
            yield

    def read(self, store, pid):
        with self.lock, store.connect(store.path_for(pid)) as db:
            db.execute('BEGIN')
            _, source, _ = _current(store, db)
            turns = _turns(db)
            running = self.active[pid][0] if pid in self.active else None
            for row in turns:
                if not row['reply'] and not row['error'] and row['id'] != running:
                    row['error'] = '上次回复中断，未自动重试。可重用这条消息继续。'
            return {'turns': turns, 'running': running, 'source_id': source}

    def save(self, store, pid, data):
        content = _text(data.get('content'), 60000, '剧本')
        with self.idle(pid), store.connect(store.path_for(pid), True) as db:
            project, source, previous = _checked(store, db, data)
            if content == previous.strip():
                return {'id': source, 'unchanged': True}
            if project['state'] != '讨论' and data.get('revise') is not True:
                raise Conflict('请先确认将项目转回讨论')
            sid = uid('v')
            base = project['script_id']
            store._record_draft(db, sid, content, '工作台编辑', base, base)
            return {'id': sid}

    def start(self, store, pid, data):
        rid = data.get('request_id')
        if not isinstance(rid, str) or not re.fullmatch('[a-zA-Z0-9_-]{12,80}', rid):
            raise ValueError('讨论请求编号无效')
        message = _text(data.get('message'), 30000, '消息')
        path = store.path_for(pid)
        with self.lock:
            with store.connect(path, True) as db:
                db.execute(_TABLE)
                prior = db.execute('SELECT message FROM script_chat WHERE id=?', (rid,)).fetchone()
                if prior:
                    if prior[0] != message:
                        raise Conflict('该消息编号已使用')
                    return {'id': rid}
                if pid in self.active:
                    raise Conflict('该项目已有一条消息正在回复')
                project, source, draft = _checked(store, db, data)
                turns = _turns(db)
                if (turns[-1]['id'] if turns else None) != data.get('last_id'):
                    raise Conflict('讨论记录已更新，请查看最新消息')
                db.execute('INSERT INTO script_chat(id,message,created) VALUES(?,?,?)', (rid, message, now()))
            messages = []
            for turn in turns:
                if turn['reply']:
                    messages.extend([dict(role='user', content=turn['message']),
                                     dict(role='assistant', content=turn['reply'])])
            messages.append(dict(role='user', content=message))
            spec = {k: project.get(k) for k in ('name', 'aspect', 'duration', 'api_seconds')}
            if spec['api_seconds']:
                spec['duration_mode'] = project['duration_mode']
            cancel = threading.Event()
            self.active[pid] = (rid, cancel)
            worker = threading.Thread(target=self._respond, daemon=True,
                args=(store, pid, path, rid, messages, spec, draft, source, project['script_id'], cancel))
            try:
                worker.start()
            except RuntimeError:
                self.active.pop(pid)
                raise Conflict('本次讨论未启动，请稍后重试')
            return {'id': rid}

    def stop(self, pid, rid):
        with self.lock:
            if pid not in self.active or self.active[pid][0] != rid:
                raise Conflict('本次回复已结束，请查看最新记录')
            self.active[pid][1].set()
        return {'id': rid}

    def close(self):
        with self.lock:
            for _, cancel in self.active.values():
                cancel.set()

    def _respond(self, store, pid, path, rid, messages, spec, draft, source, base, cancel):
        # No database transaction or service lock while the model is working.
        reply = proposal = error = sid = None
        try:
            options = codex_runtime.project_options(store, path)
            answer = discussion_writer.run_writer(messages, draft, spec, cancel=cancel, **options)
            reply = _text(answer['reply'], 10000, '回复')
            if answer['draft'].strip() and answer['draft'].strip() != draft.strip():
                proposal = _text(answer['draft'], 60000, '建议稿')
        except ValueError as exc:
            error = str(exc)
        except Exception:
            error = '本机写作服务暂不可用，请检查 Codex 登录后重试'
        with self.lock:
            try:
                with store.connect(path, True) as db:
                    if cancel.is_set():
                        error = '已停止回复，原稿未改动'
                    if error:
                        reply = proposal = None
                    if proposal:
                        project, current, _ = _current(store, db)
                        # Never put a producing project back in discussion implicitly.
                        # A concurrent edit or confirmation leaves the answer as a proposal.
                        if project['state'] == '讨论' and (current, project['script_id']) == (source, base):
                            sid = uid('v')
                            store._record_draft(db, sid, proposal, '剧本讨论', base, base)
                            proposal = None
                    db.execute("""UPDATE script_chat SET reply=?,draft_id=?,proposal=?,error=?
                                  WHERE id=?""", (reply, sid, proposal, error, rid))
            finally:
                self.active.pop(pid, None)
