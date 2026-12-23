"""User-controlled local automation preference; no credentials are stored."""
from contextlib import contextmanager
import json
import os
import sqlite3
import threading
from pathlib import Path

from .engine import write_atomic

_lock=threading.Lock()


def file_for(store):return store.root/'.video-flow-settings.json'


def load(store):
    """A saved user choice wins over an old enable flag; explicit off stays off."""
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='0':return
    file=file_for(store)
    if file.is_symlink():
        os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0';return
    try:data=json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:return
    except (OSError,ValueError,TypeError):
        os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0';return
    if isinstance(data,dict) and type(data.get('automation_enabled')) is bool:
        os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1' if data['automation_enabled'] else '0'
    else:os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0'


def require_enabled():
    from .store import Conflict
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':
        raise Conflict('自动制作已关闭或处于模拟模式，未签发视频付款许可')


@contextmanager
def expected_automation(enabled):
    """Keep the displayed choice stable until the adoption commits."""
    from .store import Conflict
    if type(enabled) is not bool:
        raise ValueError('需要提供页面显示的自动制作状态')
    with _lock:
        if enabled != (os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1'):
            raise Conflict('自动制作开关已变化，请刷新后重新确认')
        yield


@contextmanager
def issuing():
    # The commit of the authorization event is the irreversible handoff boundary.
    # Never hold this lock while planning, checking prices or contacting a provider.
    with _lock:
        require_enabled()
        yield


def set_enabled(store,enabled):
    if type(enabled) is not bool:raise ValueError('自动制作开关必须为布尔值')
    with _lock:
        if getattr(store,'only_project',None):
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1' if enabled else '0'
            store.refresh_snapshot(store.only_path)
            return {'automation_enabled':enabled,'only_project':store.only_project}
        file=file_for(store)
        if file.is_symlink():raise ValueError('自动制作设置不能是符号链接')
        write_atomic(file,json.dumps({'automation_enabled':enabled},ensure_ascii=False,indent=2)+'\n')
        os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1' if enabled else '0'
        # The durable switch is already changed; derived snapshots must not
        # turn a successful change into a misleading API failure.
        try:projects=store.list()
        except (OSError,sqlite3.Error,ValueError):projects=[]
        for project in projects:
            store.refresh_snapshot(Path(project['path']))
    return {'automation_enabled':enabled}
