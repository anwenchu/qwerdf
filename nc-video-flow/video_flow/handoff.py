"""Local outbox: webhook delivery is event-driven, never a model poll."""
from __future__ import annotations
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def settings():
    values = {}
    f = ROOT / '.env'
    if f.is_file():
        for line in f.read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.split('=', 1)
                if key.strip() in ('VIDEO_FLOW_BOT_WEBHOOK_URL', 'VIDEO_FLOW_BOT_WEBHOOK_KEY'):
                    values[key.strip()] = value.strip().strip('"\'')
    for key in ('VIDEO_FLOW_BOT_WEBHOOK_URL', 'VIDEO_FLOW_BOT_WEBHOOK_KEY'):
        if os.environ.get(key): values[key] = os.environ[key]
    return values.get('VIDEO_FLOW_BOT_WEBHOOK_URL'), values.get('VIDEO_FLOW_BOT_WEBHOOK_KEY')


def configuration_status(url, key):
    if not url or not key:return 'missing'
    try:
        parsed=urllib.parse.urlparse(url)
        parsed.port  # Validate malformed or out-of-range ports before dispatch.
    except ValueError:return 'invalid_url'
    if any(c.isspace() for c in url) or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return 'invalid_url'
    return 'configured'


def deliver_once(store, url, key, should_send=None):
    if configuration_status(url,key) != 'configured':
        return
    def save_state(project_id,event_id,state,error='',retry_after=0):
        try:store.handoff_state(project_id,event_id,state,error,retry_after)
        except (OSError,sqlite3.Error,ValueError):pass
    for project_id, event in store.pending_handoffs():
        if should_send is not None and not should_send():return
        try:
            payload = json.loads(event['payload'])
            if not isinstance(payload,dict):raise ValueError('invalid event')
        except (ValueError,TypeError):
            save_state(project_id,event['id'],'delivery_rejected','交接事件数据无效，未发送；请检查项目记录')
            continue
        body = json.dumps({'event_id':event['id'], 'project_id':project_id, 'script_id':payload.get('script_id'),
                           'asset_id':payload.get('asset_id'), 'job_id':payload.get('job_id'),
                           'type':event['kind']}, ensure_ascii=False).encode('utf-8')
        try:started=store.begin_handoff_delivery(project_id,event['id'])
        except (OSError,sqlite3.Error,ValueError):continue
        if not started:
            continue
        if should_send is not None and not should_send():
            save_state(project_id,event['id'],'pending','自动制作已关闭；通知尚未发送')
            return
        try:
            req = urllib.request.Request(url, data=body, headers={'Content-Type':'application/json','Authorization':'Bearer '+key})
            # Explicitly refuse redirects to avoid forwarding credentials.
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs): return None
            with urllib.request.build_opener(NoRedirect).open(req, timeout=12) as response:
                if 200 <= response.status < 300:
                    save_state(project_id, event['id'], 'accepted')
                else:
                    save_state(project_id, event['id'], 'delivery_unknown', '交接暂未接收', 120)
        except urllib.error.HTTPError as exc:
            # Permanent client errors need configuration repair, not repeated Bot wakeups.
            code=exc.code
            if code in (400,401,403,404,405,410,413,415,422):
                save_state(project_id,event['id'],'delivery_rejected',f'Webhook 拒绝（HTTP {code}）；请检查地址和密钥')
            elif code == 429:
                save_state(project_id,event['id'],'pending','Webhook 限流（HTTP 429），稍后重试',300)
            else:
                save_state(project_id,event['id'],'delivery_unknown',f'Webhook 响应 HTTP {code}；交接结果待核实',300)
        except (urllib.error.URLError, TimeoutError, OSError):
            # A timeout may still have triggered the Bot. Do not wake it again blindly.
            save_state(project_id, event['id'], 'delivery_unknown', '交接结果未知，等待核实；不会自动重发')
        except Exception:
            # An unexpected client error may happen after delivery; fail closed
            # without leaking exception text or preventing other projects.
            save_state(project_id, event['id'], 'delivery_unknown', '交接异常，结果待核实；不会自动重发')


def run(store, stop):
    from .compatibility import status
    while not stop.wait(5):
        try:
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1' or os.environ.get('VIDEO_FLOW_SIMULATION') == '1' or not status()['compatible']:
                continue  # Do not consume Bot usage or claim work before the execution chain is ready.
            url, key = settings()
            deliver_once(store, url, key,lambda:os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1')
        except Exception:
            # No credential or URL is logged; the next local cycle rechecks.
            time.sleep(5)


def start(store):
    stop = threading.Event()
    threading.Thread(target=run, args=(store, stop), daemon=True, name='bot-handoff').start()
    return stop
