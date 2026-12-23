"""Bounded-age official video quotes for text and single-image inputs."""
from datetime import date, datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
import json
import os
import sqlite3
import re
import threading
import urllib.error
import urllib.request

SOURCE = 'https://docs.grok.com/developers/pricing'
VERIFIED_AT = '2026-12-20'
MAX_AGE_DAYS = 30
RATES = {
    'grok-imagine-video-1.5-lite': {'480p': '.02', '720p': '.03', '1080p': '.14'},
    'grok-imagine-video-1.5': {'480p': '.08', '720p': '.14', '1080p': '.25'},
}
IMAGE_INPUT = Decimal('.01')
_live = None
_refresh_lock = threading.Lock()


def is_fresh(verified_at):
    """A future date or malformed evidence cannot authorize a charge."""
    try:
        age = (datetime.now(timezone.utc).date() - date.fromisoformat(verified_at)).days
    except (ValueError, TypeError):
        return False
    return 0 <= age <= MAX_AGE_DAYS


def price_status():
    """Local only. Rendering a status page must never trigger vendor traffic."""
    live = _live
    dates = {name: VERIFIED_AT for name in RATES}
    if live and is_fresh(live['verified_at']):
        dates.update({name: live['verified_at'] for name in live['rates']})
    return {'source': SOURCE, 'max_age_days': MAX_AGE_DAYS,
            'models': {name: {'verified_at': day, 'fresh': is_fresh(day)} for name, day in dates.items()}}


def normalize_image_count(value):
    """Accept only an exact supported count; never truncate a fractional input."""
    if isinstance(value,bool):raise ValueError('视频输入图片数量无效')
    try:count=Decimal(str(value))
    except (ValueError,TypeError,ArithmeticError) as exc:raise ValueError('视频输入图片数量无效') from exc
    if not count.is_finite() or count not in (Decimal(0),Decimal(1)):
        raise ValueError('视频输入图片数量无效')
    return int(count)


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr': self.row = []
        elif tag in ('td', 'th') and self.row is not None: self.cell = []

    def handle_data(self, text):
        if self.cell is not None: self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(self.cell).strip()); self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row); self.row = None
        elif tag == 'table':
            self.rows.append([])  # A resolution block cannot span tables.


def fetch_official(model=None):
    """Accept only the known table layout; unknown layouts fail closed."""
    if model is not None and model not in RATES:raise ValueError('价格待核实：未知模型')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs): return None
    try:
        with urllib.request.build_opener(NoRedirect).open(SOURCE, timeout=12) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000: raise ValueError('价格页面过大')
        table = _Tables(); table.feed(raw.decode('utf-8')); table.close()
        rates, image_rates = {}, {}
        for model_name in ([model] if model is not None else RATES):
            label = re.escape(model_name) + r'(?:\s*Text,\s*Image(?:,\s*Audio)?\s*→\s*Video)?'
            matches = [i for i, row in enumerate(table.rows) if row and re.fullmatch(label, row[0])]
            if len(matches) != 1: raise ValueError('模型价格条目无法唯一确认')
            i = matches[0]; row = table.rows[i]
            if len(row) != 4: raise ValueError('价格页面结构已变化')
            inp = re.fullmatch(r'\$(\d+(?:\.\d+)?)\s*/\s*img', row[1])
            if not inp: raise ValueError('图片输入价格未明确')
            image_rates[model_name] = Decimal(inp.group(1))
            if image_rates[model_name] <= 0: raise ValueError('图片输入单价异常')
            model_rates = {}
            for entry in [row[-2:]] + [r for r in table.rows[i+1:i+3]]:
                if len(entry) != 2: raise ValueError('视频分辨率价格格式异常')
                resolution, value = entry
                price = re.fullmatch(r'\$(\d+(?:\.\d+)?)\s*/\s*sec', value)
                if resolution not in ('480p','720p','1080p') or not price or resolution in model_rates:
                    raise ValueError('视频分辨率价格未明确')
                model_rates[resolution] = Decimal(price.group(1))
                if model_rates[resolution] <= 0: raise ValueError('视频输出单价异常')
            if set(model_rates) != {'480p','720p','1080p'}: raise ValueError('分辨率价格不完整')
            rates[model_name] = model_rates
        return {'rates':rates, 'image_rates':image_rates, 'verified_at':datetime.now(timezone.utc).date().isoformat()}
    except urllib.error.HTTPError as exc:
        raise ValueError(f'价格待核实：官方价格页返回 HTTP {exc.code}，未使用过期报价') from exc
    except OSError as exc:
        raise ValueError('价格待核实：官方价格页暂不可达，未使用过期报价') from exc
    except (UnicodeError, ValueError, ArithmeticError) as exc:
        raise ValueError('价格待核实：无法识别官方模型、计价单位或完整单价，已停止报价') from exc


def local_rates(model, resolution):
    """Read a fresh offline estimate only. Never use an estimate to authorize a charge."""
    live = _live
    if is_fresh(VERIFIED_AT):
        return Decimal(RATES[model][resolution]), IMAGE_INPUT
    if live and is_fresh(live['verified_at']):
        return Decimal(live['rates'][model][resolution]), Decimal(live['image_rates'][model])
    return None


def quote(model, resolution, duration, image_count=0):
    global _live
    if isinstance(duration, bool) or isinstance(image_count, bool):
        raise ValueError('视频时长或图片数量无效')
    try:
        seconds=Decimal(str(duration));images=normalize_image_count(image_count)
    except (ValueError,TypeError,ArithmeticError) as exc:
        raise ValueError('视频时长或图片数量无效') from exc
    if not seconds.is_finite() or seconds<=0 or seconds>15:
        raise ValueError('价格待核实：视频时长或输入数量超出已核实规格')
    if not isinstance(model,str) or not isinstance(resolution,str) or resolution not in RATES.get(model,{}):
        raise ValueError('价格待核实：模型或规格没有已核实价格')
    if not is_fresh(VERIFIED_AT):
        with _refresh_lock:
            today = datetime.now(timezone.utc).date().isoformat()
            if not _live or _live['verified_at'] != today or model not in _live['rates'] or model not in _live['image_rates']:
                refreshed=fetch_official(model)
                if not is_fresh(refreshed.get('verified_at')):
                    raise ValueError('价格待核实：官方价格核对日期无效')
                if _live and _live.get('verified_at')==refreshed['verified_at']:
                    _live={'verified_at':refreshed['verified_at'], 'rates':{**_live['rates'],**refreshed['rates']},
                           'image_rates':{**_live['image_rates'],**refreshed['image_rates']}}
                else:_live=refreshed
            rates = _live['rates']; image_rates = _live['image_rates']; verified = _live['verified_at']
    else:
        rates = RATES; image_rates = {name:IMAGE_INPUT for name in RATES}; verified = VERIFIED_AT
    try:
        rate = Decimal(rates[model][resolution])
        image_rate = Decimal(image_rates[model])
        if not rate.is_finite() or not image_rate.is_finite() or min(rate, image_rate) <= 0:
            raise ValueError('无效报价')
    except (KeyError, ValueError, TypeError, ArithmeticError):
        raise ValueError('价格待核实：模型或规格没有已核实价格')
    return {'amount': str(rate * seconds + image_rate * images), 'source': SOURCE,
            'verified_at': verified, 'model': model, 'resolution': resolution,
            'duration': str(seconds), 'image_count': images}


def monitor_waiting_prices(store, stop, interval=60):
    """Retry official price verification, never a video submission or Bot call."""
    while not stop.wait(interval):
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1':continue
        try:projects=store.list()
        except (OSError,ValueError,sqlite3.Error):continue
        failed_models=set()
        for project in projects:
            if project.get('legacy') or project.get('paused') or project.get('state')=='讨论':continue
            try:
                store.discard_stale_price_waits(project['id'])
                events=store.events(project['id'],'price_waiting','pending')
            except (OSError,ValueError,sqlite3.Error):continue
            for event in events:
                payload={}
                try:
                    payload=json.loads(event['payload'])
                    if payload['model'] in failed_models:continue
                    quote(payload['model'],payload['resolution'],payload['duration'],payload['image_count'])
                    store.resolve_price_wait(project['id'],event['id'])
                except ValueError as exc:
                    # A temporary official-page failure is shared by tasks for
                    # this model during this scan, not by unrelated models.
                    if str(exc).startswith(('价格待核实：无法读取或识别官方价格','价格待核实：官方价格','价格待核实：无法识别官方')) and isinstance(payload,dict) and isinstance(payload.get('model'),str):
                        failed_models.add(payload['model'])
                    continue
                except (OSError,KeyError,TypeError,sqlite3.Error):
                    continue
