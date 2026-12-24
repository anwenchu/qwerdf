"""Single-user localhost API and static UI for video-flow."""
from __future__ import annotations
import argparse
import json
import mimetypes
import os
import re
import sys
import threading
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from .store import Store, Conflict
from . import compatibility
from .service_identity import HEALTH_VERSION, own_root, public_scope

STATIC = Path(__file__).parent / 'static'
STATIC_ROUTES = frozenset(('/', '/index.html', '/style.css', '/app.js', '/projects.js', '/video_settings.js',
                           '/preview.js', '/segments.js', '/segment_detail.js', '/discussion.js', '/board.js'))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, addr, store):
        super().__init__(addr, Handler)
        self.store = store
        from .discussion import Discussion
        self.discussion = Discussion()

    def server_close(self):
        if hasattr(self, 'discussion'):
            self.discussion.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = 'VideoFlow/0.1'

    def log_message(self, fmt, *args):
        # Avoid recording query strings, payloads, or credentials.
        return

    def reply(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('请求须使用 application/json')
        n = int(self.headers.get('Content-Length', '0'))
        if n <= 0 or n > 1048576:
            raise ValueError('请求大小无效')
        result = json.loads(self.rfile.read(n))
        if not isinstance(result, dict):
            raise ValueError('请求必须是对象')
        return result

    def check_origin(self):
        # Requests from command-line clients without Origin are allowed; reject browser cross-origin writes.
        origin = self.headers.get('Origin')
        if origin:
            parsed = urlparse(origin)
            if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost') or parsed.port != self.server.server_port:
                raise PermissionError('跨站请求被拒绝')
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise PermissionError('跨站请求被拒绝')

    def dispatch(self):
        path = urlparse(self.path).path
        parts = [x for x in path.split('/') if x]
        s = self.server.store
        if self.command == 'GET':
            if len(parts)>=4 and parts[:2]==['api','projects'] and parts[3] in {
                    'visual-observations','segments','frame-candidates','reference-candidates','assets'}:
                return self._read_media(s,parts)
            return self._read_project(s,path,parts)
        self.check_origin()
        d = self.body()
        if path == '/api/automation':
            from .runtime_settings import set_enabled
            return self.reply(200,set_enabled(s,d.get('enabled')))
        if path == '/api/projects':
            return self.reply(201, s.create(d.get('name'), d.get('duration'), d.get('aspect'), 0,
                                             d.get('video_model'), d.get('video_resolution'), api_seconds=d.get('api_seconds'),
                                             duration_mode=d.get('duration_mode','fixed'), codex_model=d.get('codex_model'),
                                             codex_effort=d.get('codex_effort'), codex_speed=d.get('codex_speed','standard'),
                                             segment_concurrency=d.get('segment_concurrency',3)))
        if len(parts) < 4 or parts[:2] != ['api', 'projects']:
            raise FileNotFoundError('接口不存在')
        pid, action = parts[2], parts[3]
        if getattr(self,'headers',{}).get('X-Video-Flow-Instance') and self.headers.get('X-Video-Flow-User-Ipc')!='1':
            from .parallel_guard import guard_worker
            guard_worker(s,pid,parts[3:],d,self.headers.get('X-Video-Flow-Job'))
        if len(parts)==4 and action=='segment-concurrency':
            s.set_segment_concurrency(pid,d.get('segment_concurrency'),d.get('expected'))
            return self.reply(200,{'ok':True})
        if action=='shots' and len(parts)==6 and parts[5]=='take':
            if self.headers.get('X-Video-Flow-Instance') and self.headers.get('X-Video-Flow-User-Ipc')!='1':
                raise PermissionError('手动选片只能由用户操作')
            from .take_choice import choose
            return self.reply(200,choose(s,pid,parts[4],d))
        if len(parts)==4 and action=='boundary-review':
            from .parallel_review import record
            return self.reply(200,record(s,pid,d))
        if ((action == 'jobs' and len(parts) == 6 and parts[5] in ('submit','retry','render'))
                or (action == 'jobs' and len(parts) == 4 and d.get('kind') in ('video','video_retake','edit'))
                or (action == 'events' and len(parts) == 6 and parts[5] == 'claim')):
            compatibility.require_compatible()
        if action=='assets' and len(parts)==6 and parts[5]=='retake':
            compatibility.require_compatible()
            return self._jobs(s,parts,d)
        if action in ('jobs','events'):
            worker = self.headers.get('X-Video-Flow-Instance') and self.headers.get('X-Video-Flow-User-Ipc')!='1'
            if worker and ((len(parts)==4 and d.get('kind') in ('video','video_retake'))
                           or (len(parts)==6 and parts[5] in ('submit','retry'))):
                from .scheduler import require_submission_scope
                require_submission_scope(s,pid)
            return self._jobs(s,parts,d)
        if action in ('segments','timeline','timeline-sync','assets'):
            return self._segments(s,parts,d)
        return self._production(s,parts,d)

    def _read_project(self, s, path, parts):
        if len(parts) == 5 and parts[:2] == ['api','projects'] and parts[3] == 'segment-cut':
            from .segment_cut import movie
            return self.file(movie(s, parts[2], parts[4]))
        if path == '/api/health':
            return self.reply(200, {'service': 'video-flow', 'version': HEALTH_VERSION,
                                    'project_root':str(s.root), 'engine_compatibility':compatibility.status(), **public_scope(s)})
        if path == '/api/model-availability':
            from .model_availability import check
            return self.reply(200,check())
        if path == '/api/config':
            from .codex_models import public_options
            from .engine import environment
            from .handoff import settings, configuration_status
            from .settings import defaults, MODELS, RESOLUTIONS, key_name
            credentials=environment()
            keys={m:bool(credentials.get(key_name(m))) for m in MODELS}
            url, key = settings()
            model,resolution=defaults()
            return self.reply(200, {**public_scope(s), **public_options(),
                                    'default_segment_concurrency':3, 'max_segment_concurrency':6,
                                    'engine_compatibility':compatibility.status(),
                                    'video_key_configured':keys[model], 'video_model_keys':keys,
                                    'bot_configured':configuration_status(url,key)=='configured',
                                    'bot_status':configuration_status(url,key),
                                    'automation_enabled':os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') == '1',
                                    'background_visual_review_verified':False,
                                    'background_av_review_verified':False,
                                    'default_video_model':model,'default_video_resolution':resolution,
                                    'duration_modes':['dynamic','fixed'],'video_models':list(MODELS),'video_resolutions':list(RESOLUTIONS),
                                    'video_model_resolutions':{m:v[2] for m,v in MODELS.items()},
                                    'video_model_min_seconds':{m:v[1] for m,v in MODELS.items()}})
        if path == '/api/projects':
            return self.reply(200, {'projects': s.catalog()})
        if len(parts) == 3 and parts[:2] == ['api', 'projects']:
            return self.reply(200, s.get(parts[2], include_progress=True))
        if len(parts)==4 and parts[:2]==['api','projects'] and parts[3]=='boundary-review':
            from .parallel_review import summary
            root=s.path_for(parts[2])
            with s.connect(root) as db:
                db.execute('BEGIN')
                result=summary(db,root,dict(db.execute('SELECT * FROM project').fetchone()))
            return self.reply(200,result)
        if len(parts) == 4 and parts[:2] == ['api', 'projects'] and parts[3] == 'discussion':
            self.check_origin()
            if self.headers.get('X-Video-Flow-Instance'):
                raise PermissionError('讨论记录仅供工作台查看')
            return self.reply(200, self.server.discussion.read(s, parts[2]))
        if len(parts) == 4 and parts[:2] == ['api', 'projects'] and parts[3] == 'progress':
            return self.reply(200, s.progress(parts[2]))
        if len(parts) == 4 and parts[:2] == ['api','projects'] and parts[3]=='model-availability':
            s.path_for(parts[2])
            from .model_availability import check
            return self.reply(200,check())
        if len(parts) in (4,5) and parts[:2] == ['api','projects'] and parts[3]=='context':
            from .work_context import read
            return self.reply(200,read(s,parts[2],parts[4] if len(parts)==5 else None))
        if len(parts) == 4 and parts[:2] == ['api','projects'] and parts[3]=='revision-context':
            return self.reply(200,s.revision_context(parts[2]))
        if len(parts) == 5 and parts[:2] == ['api', 'projects'] and parts[3] == 'shots':
            p = s.get(parts[2]); shot = next((x for x in p['shots'] if x['id'] == parts[4]), None)
            if not shot or not shot.get('engine_id'):
                raise FileNotFoundError('尚未绑定引擎镜头')
            root = Path(p['path']).resolve(); engine = (root / p.get('engine_dir', 'production')).resolve()
            if not engine.is_relative_to(root): raise PermissionError('引擎目录无效')
            file = engine / 'shots.json'
            if not file.is_file(): raise FileNotFoundError('引擎分镜尚未生成')
            source = json.loads(file.read_text(encoding='utf-8'))
            detail = next((x for x in source.get('shots', []) if x.get('id') == shot['engine_id']), None)
            if not detail: raise FileNotFoundError('引擎中没有对应镜头')
            fields = ('id','seconds','purpose','visual','action','camera','start_state','end_state','dialogue','prompt','timeline','beat_refs','cinema')
            result={key:detail.get(key) for key in fields}
            if detail.get('directed'):
                if detail.get('frame_prompt'):
                    result['frame_prompt'] = detail['frame_prompt']
                result['performance'] = detail.get('performance', [])
                result['sound'] = detail.get('sound') or {}
            if isinstance(detail.get('edit'), dict):
                result['edit'] = {k:detail['edit'][k] for k in ('in','out') if k in detail['edit']}
            try:
                config=json.loads((engine/'project.json').read_text(encoding='utf-8'))
                characters=config.get('characters',[])
                result['speaker_names']={c['id']:c['name'] for c in characters if isinstance(c,dict) and isinstance(c.get('id'),str) and isinstance(c.get('name'),str)}
            except (OSError,ValueError,TypeError,AttributeError):
                result['speaker_names']={}
            return self.reply(200,result)
        if len(parts) == 6 and parts[:2] == ['api', 'projects'] and parts[3] == 'jobs' and parts[5] == 'log':
            p = s.get(parts[2]); job = next((j for j in p['jobs'] if j['id'] == parts[4] and j['kind'] == 'codex'), None)
            if not job or not re.fullmatch(r'j[0-9a-f]{32}', job['id']):
                raise FileNotFoundError('日志不存在')
            f = Path(p['path']) / 'drafts' / ('codex-' + job['id'] + '.jsonl')
            if not f.is_file(): raise FileNotFoundError('日志尚未生成')
            with f.open('rb') as log:
                start=max(0, f.stat().st_size-65536)
                if start:
                    log.seek(start-1)
                    if log.read(1)!=b'\n':log.readline()
                else:log.seek(0)
                text=log.read().decode('utf-8',errors='replace')
            from .worker import redact, redaction_environment
            text=redact(text,redaction_environment())
            return self.reply(200, {'content': text,'truncated':bool(start)})
        if len(parts) == 6 and parts[:2] == ['api', 'projects'] and parts[3] == 'jobs' and parts[5] == 'retry-plan':
            from .executor import retry_plan
            return self.reply(200, retry_plan(s, parts[2], parts[4]))
        if path in STATIC_ROUTES:
            return self.file(STATIC / ('index.html' if path == '/' else path.lstrip('/')))
        raise FileNotFoundError('页面不存在')

    def _read_media(self, s, parts):
        if len(parts)==6 and parts[3]=='assets' and parts[5]=='retake-plan':
            from .executor import retry_plan
            return self.reply(200,retry_plan(s,parts[2],'asset:'+parts[4]))
        if len(parts)==6 and parts[:2]==['api','projects'] and parts[3]=='visual-observations' and parts[5] in ('check','details'):
            from .engine import project_engine_dir
            from .visual_observation import observation_inputs_current, observation_binding_state
            event=s.event_by_id(parts[2],parts[4])
            if not event or event['kind']!='visual_observation' or event['state']!='completed':raise FileNotFoundError('观察记录不存在')
            record=json.loads(event['payload'])
            path=s.path_for(parts[2])
            with s.connect(path) as db:
                db.execute('BEGIN')
                project=dict(db.execute('SELECT * FROM project').fetchone(),path=str(path))
                current=record.get('script_id')==project['script_id']
                if record.get('scope')!='reference':
                    current=bool(db.execute("SELECT 1 FROM segments WHERE id=? AND version=? AND script_id=?",
                        (record.get('segment_id'),record.get('version'),record.get('script_id'))).fetchone())
            matched=observation_inputs_current(project['path'],project_engine_dir(project),record)
            binding=observation_binding_state(s,parts[2],record) if current else 'historical'
            info={'current_version':current,'inputs_match':matched,'binding_state':binding}
            if parts[5]=='details':
                from .worker import redact,redaction_environment
                details={k:record.get(k) for k in ('shot_id','version','script_id','candidate','observations','uncertainties','checks')}
                secrets=redaction_environment()
                def safe(value):
                    if isinstance(value,str):return redact(value,secrets)
                    if isinstance(value,list):return [safe(v) for v in value]
                    if isinstance(value,dict):return {k:safe(v) for k,v in value.items()}
                    return value
                info['observation']=safe(details)
            return self.reply(200,info)
        if len(parts)==6 and parts[:2]==['api','projects'] and parts[3]=='segments' and parts[5]=='frame-evidence':
            path=s.path_for(parts[2])
            with s.connect(path) as db:
                project=db.execute('SELECT * FROM project').fetchone()
                segment=db.execute('SELECT * FROM segments WHERE id=?',(parts[4],)).fetchone()
                if not segment:raise FileNotFoundError('段落不存在')
                from .frame_patch import review_versions
                if segment['stage']!='首帧' and not review_versions(db,segment):
                    raise Conflict('仅核对当前首帧阶段或单镜修复的证据')
                problem=s.frame_visual_evidence_problem(db,path,project,segment)
            return self.reply(200,{'evidence_current':not bool(problem),'reason':problem,
                                   'note':'仅核对逐镜附图来源和当前绑定，不代表画面质量通过或允许生成视频。'})
        if len(parts)==6 and parts[:2]==['api','projects'] and parts[3]=='visual-observations' and parts[5]=='image':
            import hashlib
            from .visual_observation import _image_bytes
            event=s.event_by_id(parts[2],parts[4])
            if not event or event['kind']!='visual_observation' or event['state']!='completed':raise FileNotFoundError('观察图片不存在')
            try:
                data=json.loads(event['payload']);image,content=_image_bytes(s.path_for(parts[2]),data['image_path'])
                if hashlib.sha256(content).hexdigest()!=data['sha256']:raise Conflict('图片已变化，请重新观察')
            except (KeyError,TypeError,ValueError,OSError) as exc:
                if isinstance(exc,Conflict):raise
                raise FileNotFoundError('观察图片不可读取') from exc
            self.send_response(200)
            self.send_header('Content-Type',mimetypes.guess_type(str(image))[0] or 'application/octet-stream')
            self.send_header('Content-Length',str(len(content)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.end_headers();self.wfile.write(content);return
        if len(parts)==7 and parts[:2]==['api','projects'] and parts[3] in ('frame-candidates','reference-candidates') and parts[6]=='image':
            from .frame_candidates import image_bytes
            image,content=image_bytes(s,parts[2],parts[4],parts[5],'frame' if parts[3]=='frame-candidates' else 'reference')
            self.send_response(200)
            self.send_header('Content-Type',mimetypes.guess_type(str(image))[0] or 'application/octet-stream')
            self.send_header('Content-Length',str(len(content)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.end_headers();self.wfile.write(content);return
        if len(parts)==6 and parts[:2]==['api','projects'] and parts[3]=='assets' and parts[5]=='cuts':
            from .preview_cuts import cuts
            return self.reply(200,cuts(s,parts[2],parts[4]))
        if len(parts)==6 and parts[:2]==['api','projects'] and parts[3]=='assets' and parts[5]=='av-review':
            from .av_review import for_asset
            return self.reply(200,for_asset(s,parts[2],parts[4]))
        if len(parts) == 5 and parts[:2] == ['api', 'projects'] and parts[3] == 'assets':
            p = s.get(parts[2]); a = next((a for a in p['assets'] if a['id'] == parts[4]), None)
            if not a:
                raise FileNotFoundError('素材不存在')
            root = Path(p['path']).resolve(); f = (root / a['path']).resolve()
            if not f.is_relative_to(root) or not f.is_file():
                raise FileNotFoundError('素材不存在')
            if f.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.mp4', '.mov', '.webm'):
                raise PermissionError('不支持此素材格式')
            return self.file(f)
        raise FileNotFoundError('接口不存在')

    def _production(self, s, parts, d):
        pid, action = parts[2:4]
        if action == 'drafts' and len(parts) == 4:
            return self.reply(201,s.save_draft(pid,d.get('content',''),d.get('note',''),
                              base_script=d.get('base_script',...),client=True))
        if action == 'restore-draft' and len(parts) == 4:
            if not isinstance(d.get('script_id'), str) or not d['script_id']:
                raise ValueError('需要指定历史剧本版本')
            return self.reply(201,s.save_draft(pid,'',d.get('note',''),restore_from=d['script_id'],
                              base_script=d.get('base_script',...),client=True))
        if action == 'confirm' and len(parts) == 4:
            return self.reply(200, {'id': s.confirm_script(pid, d.get('script_id'), d.get('request_key'))})
        if action in ('discussion','stop-discussion','save-script','adopt-script') and len(parts) == 4:
            if self.headers.get('Origin') != 'http://' + self.headers.get('Host','') or self.headers.get('X-Video-Flow-Instance'):
                raise PermissionError('请在本机工作台操作剧本')
            room = self.server.discussion
            if action == 'discussion':
                return self.reply(202, room.start(s, pid, d))
            if action == 'stop-discussion':
                return self.reply(202, room.stop(pid, d.get('request_id')))
            if action == 'save-script':
                return self.reply(200, room.save(s, pid, d))
            with room.idle(pid):
                event = s.adopt_script(pid, d.get('script_id'), d.get('version'), d.get('automation_enabled'))
            return self.reply(200, {'id': event})
        if action == 'revise' and len(parts) == 4:
            context=d.get('context')
            if not isinstance(context,dict) or context.get('base_script')!=d.get('base_script') or not isinstance(context.get('expected_segments'),dict):
                raise ValueError('需提供修订前的段落和剧本快照')
            fingerprint=context.get('expected_fingerprint')
            if not isinstance(fingerprint,str) or not re.fullmatch(r'[0-9a-f]{64}',fingerprint):raise ValueError('需提供修订前的影响分析快照')
            return self.reply(201, {'id': s.revise_script(pid,d.get('base_script'),d.get('content'),d.get('note'),d.get('affected'),context['expected_segments'],fingerprint)})
        if action == 'script-impact' and len(parts) == 4:
            if not isinstance(d.get('expected_segments'),dict):raise ValueError('需提供比较时的全部段落版本')
            fingerprint=d.get('expected_fingerprint')
            if not isinstance(fingerprint,str) or not re.fullmatch(r'[0-9a-f]{64}',fingerprint):raise ValueError('需提供比较时的影响分析快照')
            s.apply_script_impact(pid, d.get('script_id'), d.get('affected'), d.get('note'),d['expected_segments'],fingerprint)
            return self.reply(200, {'ok': True})
        if action == 'creative' and len(parts) == 4:
            from .creative_write import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('expected_sha256'),d.get('content'),d.get('note'),d.get('request_key'),d.get('affected')))
        if action == 'engine-review' and len(parts) == 4:
            from .engine_review import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('stage'),d.get('note'),d.get('request_key'),
                                        d.get('report'),d.get('segment_id'),d.get('version'),d.get('segment_script_id')))
        if action == 'paper-cut' and len(parts) == 4:
            from .paper_cut import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('plan'),d.get('replace_version')))
        if action == 'production-script' and len(parts) == 4:
            from .production_script import describe
            return self.reply(200,describe(s,pid,d.get('script_id'),d.get('starts'),d.get('request_key')))
        if action == 'production-plan' and len(parts) == 4:
            from .production_plan import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('plan'),d.get('expected_board_sha256'),d.get('request_key')))
        if action == 'creative-settings' and len(parts) == 4:
            from .context_write import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('expected_sha256'),d.get('changes'),d.get('note'),d.get('request_key'),d.get('affected')))
        if action == 'art-definitions' and len(parts) == 4:
            from .art_definitions import apply
            return self.reply(200,apply(s,pid,d.get('script_id'),d.get('expected_sha256'),d.get('items'),d.get('note'),d.get('request_key')))
        if action == 'art-ref-plan' and len(parts) == 4:
            from .art_reference import create_plan
            return self.reply(200,create_plan(s,pid,d.get('script_id'),d.get('engine_asset_id'),d.get('request_key'),d.get('reuse',False),d.get('note','')))
        if action == 'art-ref-accept' and len(parts) == 4:
            from .art_reference import accept
            return self.reply(200,accept(s,pid,d.get('script_id'),d.get('engine_asset_id'),d.get('plan_id'),d.get('expected_sha256'),d.get('request_key')))
        if action == 'art-ref-select' and len(parts) == 4:
            from .art_reference import select_candidate
            return self.reply(200,select_candidate(s,pid,d.get('script_id'),d.get('engine_asset_id'),d.get('plan_id'),d.get('candidate_id'),d.get('expected_sha256'),d.get('note'),d.get('request_key')))
        if action == 'art-import' and len(parts) == 4:
            from .art_import import create
            return self.reply(200,create(s,pid,d.get('scope'),d.get('script_id'),d.get('engine_asset_id'),d.get('plan_id'),d.get('source_path'),d.get('expected_sha256'),d.get('request_key'),d.get('segment_id'),d.get('shot_id'),d.get('version')))
        if action == 'visual-reference' and len(parts) == 4:
            from .visual_observation import request_reference_observation
            return self.reply(202,request_reference_observation(s,pid,d.get('script_id'),d.get('engine_asset_id'),d.get('candidate_id'),d.get('plan_id'),d.get('request_key')))
        if action == 'segment-cut' and len(parts) == 4:
            if self.headers.get('X-Video-Flow-Instance'):
                raise PermissionError('选段剪片只能由用户在工作台发起')
            from .segment_cut import create
            return self.reply(201, create(s, pid, d.get('segment_ids'), d.get('version')))
        if action == 'segment-control' and len(parts) == 4:
            if self.headers.get('X-Video-Flow-Instance'):
                raise PermissionError('段落制作范围只能由用户在工作台调整')
            from .segment_control import change
            return self.reply(200, change(s, pid, d.get('segment_id'), d.get('action'), d.get('version')))
        if action == 'pause' and len(parts) == 4:
            s.set_paused(pid, d.get('paused')); return self.reply(200, {'ok': True})
        if action == 'hold-baseline' and len(parts) == 4:
            from .hold_reconcile import capture
            capture(s,pid); return self.reply(200,{'ok':True})
        if action == 'hold-reconcile' and len(parts) == 4:
            from .hold_reconcile import reconcile
            reconcile(s,pid,d.get('note')); return self.reply(200,{'ok':True})
        if action in ('model-settings','video-settings') and len(parts) == 4:
            if self.headers.get('X-Video-Flow-Instance') and self.headers.get('X-Video-Flow-User-Ipc')!='1':
                raise PermissionError('模型设置只能由用户修改')
            from .synchronize import sync_video
            if action == 'video-settings':
                changed = s.set_video_settings(pid,d.get('video_model'),d.get('video_resolution'))
            else:
                changed = s.set_model_settings(pid,d)
            if changed:
                sync_video(s,pid)
            return self.reply(200, {'ok': True})
        raise FileNotFoundError('接口不存在')

    def _segments(self, s, parts, d):
        pid, action = parts[2:4]
        if action == 'segments' and len(parts) == 4:
            return self.reply(201, {'id': s.add_segment(pid, d, require_version=True)})
        if action == 'timeline' and len(parts) == 4:
            s.update_timeline(pid,d.get('changes')); return self.reply(200,{'ok':True})
        if action == 'timeline-sync' and len(parts) == 4:
            s.confirm_timeline_sync(pid,d.get('note'),d.get('segment_id')); return self.reply(200,{'ok':True})
        if action == 'segments' and len(parts) == 6:
            segment, sub = parts[4], parts[5]
            if sub == 'shots': return self.reply(201, {'id': s.add_shot(pid, segment, d, require_version=True)})
            if sub == 'shots-batch': return self.reply(201, {'shots': s.add_shots(pid, segment, d)})
            if sub == 'shot-order':
                s.update_shot_order(pid,segment,d.get('version'),d.get('script_id'),d.get('changes')); return self.reply(200,{'ok':True})
            if sub == 'storyboard-snapshot':
                from .storyboard_write import snapshot
                return self.reply(200,snapshot(s,pid,segment,d.get('version'),d.get('script_id')))
            if sub == 'storyboard':
                from .storyboard_write import apply
                return self.reply(200,apply(s,pid,segment,d.get('version'),d.get('script_id'),d.get('expected_sha256'),d.get('changes'),d.get('note'),d.get('request_key'),d.get('metadata'),d.get('base_storyboard'),d.get('scope_sha256')))
            if sub == 'art-bind':
                from .art_bind import bind
                return self.reply(200,bind(s,pid,segment,d.get('shot_id'),d.get('version'),d.get('script_id'),d.get('engine_asset_id'),d.get('expected_sha256'),d.get('request_key'),d.get('plan_id')))
            if sub == 'art-select':
                from .art_bind import select_candidate
                return self.reply(200,select_candidate(s,pid,segment,d.get('shot_id'),d.get('version'),d.get('script_id'),d.get('engine_asset_id'),d.get('plan_id'),d.get('candidate_id'),d.get('expected_sha256'),d.get('note'),d.get('request_key')))
            if sub == 'visual-observation':
                from .visual_observation import request_observation
                return self.reply(202,request_observation(s,pid,segment,d.get('shot_id'),d.get('version'),d.get('script_id'),d.get('request_key'),candidate=d.get('candidate')))
            if sub == 'art-plan':
                from .art_plan import create
                return self.reply(200,create(s,pid,segment,d.get('shot_id'),d.get('version'),d.get('script_id'),d.get('engine_asset_id'),d.get('request_key'),d.get('reuse',False),d.get('note',''),d.get('candidate_id')))
            if sub == 'script':
                s.set_segment_script(pid,segment,d.get('excerpt'),d.get('version'),d.get('script_id'),
                                     d.get('source_start'),d.get('shared_beat'))
                return self.reply(200,{'ok':True})
            if sub == 'repair-stage':
                from .stage_repair import apply
                return self.reply(200,apply(s,pid,segment,d))
            if sub == 'rollback':
                if d.get('confirm') is True and not self.headers.get('Origin'):
                    raise PermissionError('请在本地看板确认在途视频回退，自动任务不能代替确认')
                s.rollback(pid, segment, d.get('stage'), d.get('version'), d.get('note', ''), d.get('confirm', False)); return self.reply(200, {'ok': True})
            if sub == 'review':
                review_id=s.review(pid, segment, d.get('stage'), d.get('verdict'), d.get('evidence', ''), d.get('shot_id'),
                         d.get('version'), d.get('script_id'), require_engine=True,visual_job_id=d.get('visual_job_id'),
                         visual_observation_id=d.get('visual_observation_id'),video_sample_job_id=d.get('video_sample_job_id'),
                         visual_resolutions=d.get('visual_resolutions'),job_id=d.get('job_id'))
                return self.reply(200, {'ok':True,'id':review_id} if d.get('job_id') else {'ok':True})
            if sub == 'advance':
                result=s.set_stage(pid, segment, d.get('stage'), d.get('version'),require_engine=True,job_id=d.get('job_id'))
                return self.reply(200, {'ok':True,**result} if d.get('job_id') else {'ok':True})
        if action == 'assets' and len(parts) == 4:
            return self.reply(201, {'id': s.add_asset(pid, d)})
        if action == 'assets' and len(parts) == 6 and parts[5] == 'av-review':
            from .cut_recheck import retain
            return self.reply(200,retain(s,pid,parts[4],d))
        if action == 'assets' and len(parts) == 6 and parts[5] == 'restore':
            from .asset_restore import restore
            return self.reply(200,restore(s,pid,parts[4],d.get('source_id'),d.get('version'),d.get('script_id'),d.get('request_key')))
        raise FileNotFoundError('接口不存在')

    def _jobs(self, s, parts, d):
        pid, action = parts[2:4]
        if action == 'jobs' and len(parts) == 4:
            if (any(k in d for k in ('retry_of','plan_id','confirmation_source','retry_wait_id'))
                    or d.get('kind')=='video_retake'):
                raise Conflict('视频重做需用户对具体镜头明确授权，请通过看板重试或重做入口确认')
            return self.reply(201, {'id': s.start_job(pid, d, require_version=True)})
        if action == 'jobs' and len(parts) == 6 and parts[5] == 'submit':
            if os.environ.get('VIDEO_FLOW_SIMULATION') == '1':
                raise Conflict('模拟模式禁止提交视频')
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1':
                raise Conflict('自动制作已关闭，未提交视频')
            from .video_dispatch import enqueue
            result=enqueue(s,pid,parts[4],match_note=d.get('match_note'))
            actual=s.job_status(pid,parts[4])
            queued=result['state'] in ('pending','claimed') and actual['state']=='queued'
            if result['state']=='conflict':
                return self.reply(202, {'ok':False,'state':'unknown','detail':'提交队列记录损坏，需先核对原任务；不会自动重发'})
            if result['state']=='unknown' and actual['state']=='queued':
                return self.reply(202, {'ok':False,'state':'unknown','detail':'后台启动结果待核实，不会自动重复提交'})
            return self.reply(202, {'ok':queued or actual['state'] in ('submitted','running','completed'),
                                    'state':actual['state'],'detail':'已排队，等待后台提交' if queued else actual['detail']})
        if action == 'jobs' and len(parts) == 6 and parts[5] == 'reconcile':
            from .worker import reconcile_job
            if d:raise ValueError('对账只读取本地凭据，不能指定结果、路径或进程号')
            return self.reply(200,reconcile_job(s,pid,parts[4]))
        if action == 'jobs' and len(parts) == 6 and parts[5] == 'render':
            from .executor import start_preview_thread
            job=s.begin_local_job(pid,parts[4],'edit',managed_preview=True)
            start_preview_thread(s,pid,job)
            return self.reply(202, {'ok': True})
        retake = action=='assets' and len(parts)==6 and parts[5]=='retake'
        if retake or (action == 'jobs' and len(parts) == 6 and parts[5] == 'retry'):
            if self.headers.get('X-Video-Flow-Instance') and self.headers.get('X-Video-Flow-User-Ipc')!='1':
                raise PermissionError('生产助手不能代替用户确认视频重做')
            if os.environ.get('VIDEO_FLOW_SIMULATION') == '1':
                raise Conflict('模拟模式禁止重试视频')
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1':
                raise Conflict('自动制作已关闭，未重试视频')
            from .executor import retry
            original='asset:'+parts[4] if retake else parts[4]
            job_id=retry(s,pid,original,d.get('request_key'),expected_plan=d.get('plan_id'),
                         source='board' if self.headers.get('Origin') else 'user_cli')
            actual=s.job_status(pid,job_id)
            if actual['state']=='queued':
                from .video_dispatch import enqueue
                # A repeated manual retry key identifies the same request.
                # Do not silently revive a failed dispatch; the explicit
                # submit endpoint can retry that queued job after repair.
                if not s.event_by_id(pid,'video-dispatch-'+job_id):enqueue(s,pid,job_id)
            return self.reply(202, {'id': job_id})
        if action == 'jobs' and len(parts) == 5:
            current = s.job_status(pid,parts[4])
            if current and current['kind'] in ('video', 'video_retake', 'codex', 'edit'):
                raise Conflict('该任务状态由执行进程或引擎回执更新，不能手工标记')
            s.update_job(pid, parts[4], d.get('state'), d.get('remote_id'), d.get('detail', '')); return self.reply(200, {'ok': True})
        if action == 'events' and len(parts) == 6 and parts[5] == 'claim':
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1':
                raise Conflict('自动制作已关闭；交接已保留，未启动 Codex')
            claim = s.claim_event(pid, parts[4], external=True)
            if claim.get('job_id'):
                from .worker import start_claimed
                start_claimed(s, pid, claim['job_id'])
            return self.reply(200, claim)
        if action == 'events' and len(parts) == 6 and parts[5] == 'retry-delivery':
            s.retry_handoff(pid,parts[4]); return self.reply(200, {'ok':True})
        raise FileNotFoundError('接口不存在')

    def file(self, path):
        size = path.stat().st_size
        content_type = mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
        start, end, status = 0, size - 1, HTTPStatus.OK
        range_header = self.headers.get('Range')
        if range_header:
            def unsatisfied():
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header('Content-Range',f'bytes */{size}')
                self.send_header('Content-Length','0')
                self.end_headers()
            match = re.fullmatch(r'bytes=(\d*)-(\d*)', range_header)
            if not match:
                unsatisfied(); return
            if not match[1]:
                length = int(match[2] or '0'); start = max(0, size - length)
            else:
                start = int(match[1])
                if match[2]: end = min(end, int(match[2]))
            if start >= size or start > end:
                unsatisfied(); return
            status = HTTPStatus.PARTIAL_CONTENT
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('Accept-Ranges', 'bytes')
        # Project assets may be replaced or restored at the same path. Always
        # re-read the current file rather than letting a browser reuse stale
        # video, images, or a previously cached dashboard script.
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        with path.open('rb') as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining:
                block = f.read(min(remaining, 65536))
                if not block: break
                self.wfile.write(block); remaining -= len(block)

    def handle_request(self):
        try:
            self._handle_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # A browser can stop reading at any point, including while an
            # error response is being written. There is no client left to
            # receive another response.
            self.close_connection = True

    def _handle_request(self):
        try:
            host = self.headers.get('Host', '').split(':', 1)[0].lower()
            if host not in ('127.0.0.1', 'localhost'):
                raise PermissionError('仅允许本机访问')
            instance = self.headers.get('X-Video-Flow-Instance')
            if instance and instance != getattr(self.server.store, 'service_identity', {}).get('instance_id'):
                raise Conflict('本地服务已切换，请核对原任务后再继续')
            if self.headers.get('X-Video-Flow-Job') and (
                    not instance or self.headers.get('X-Video-Flow-User-Ipc') == '1'):
                raise PermissionError('任务身份只能来自当前服务的独立任务交接目录')
            if instance and self.command == 'POST' and self.headers.get('X-Video-Flow-User-Ipc') != '1':
                from .ipc import _production_write_allowed
                route = urlparse(self.path).path.split('/', 4)
                if len(route) != 5 or route[1:3] != ['api','projects'] or not _production_write_allowed(route[4]):
                    raise PermissionError('生产助手不能执行用户专属操作')
                if self.headers.get('X-Video-Flow-Job'):
                    from .parallel_guard import serialize
                    with serialize(route[3]):
                        return self.dispatch()
            self.dispatch()
        except Conflict as e:
            self.reply(409, {'error': str(e)})
        except PermissionError as e:
            self.reply(403, {'error': str(e)})
        except FileNotFoundError as e:
            self.reply(404, {'error': str(e)})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            self.reply(400, {'error': str(e)})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except Exception as e:
            print(f'video-flow: {type(e).__name__}: {e}', file=sys.stderr)
            self.reply(500, {'error': '服务发生错误，请查看本地日志'})

    do_GET = handle_request
    do_POST = handle_request


@contextmanager
def managed_service(args):
    """Bind and claim ownership before opening databases or changing policies."""
    with Server(('127.0.0.1', args.port), None) as server, own_root(
            args.root, server.server_port, args.only_project) as identity:
        previous = {name: os.environ.get(name) for name in
                    ('VIDEO_FLOW_INSTANCE', 'VIDEO_FLOW_PORT', 'VIDEO_FLOW_ENABLE_AUTOMATION')}
        try:
            if args.only_project:
                from .single_run import ScopedStore, configure
                store = ScopedStore(args.root, args.only_project)
                configure(store, args.only_project)
                os.environ['VIDEO_FLOW_ENABLE_AUTOMATION'] = '1'
            else:
                from .runtime_settings import load
                store = Store(args.root)
                load(store)
            server.store = store
            store.service_identity = identity
            os.environ['VIDEO_FLOW_PORT'] = str(server.server_port)
            os.environ['VIDEO_FLOW_INSTANCE'] = identity['instance_id']
            yield server
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=os.environ.get('VIDEO_FLOW_PROJECTS', str(Path.home() / 'Downloads/a-short-ai')))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--only-project')
    args = parser.parse_args()
    try:
        with managed_service(args) as server:
            serve(server)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))


def serve(server):
    """Finish recovery before any monitor can claim work or contact a provider."""
    from . import asset_restore, executor, handoff, ipc, legacy_sync, payment
    from . import storyboard_write, synchronize, video_dispatch, visual_observation, worker
    store = server.store
    capability = compatibility.status()
    if not capability['compatible']:
        print(capability['reason'], file=sys.stderr, flush=True)
    store.recover_after_restart()
    payment.recover(store)
    video_dispatch.recover(store)
    storyboard_write.recover(store)
    asset_restore.recover(store)
    ipc.recover(store)

    stop = threading.Event()
    monitors = [
        ('video-submit-monitor', video_dispatch.monitor, (store, stop)),
        ('asset-restore-recovery', asset_restore.monitor, (store, stop)),
        ('storyboard-recovery', storyboard_write.monitor, (store, stop)),
        ('snapshot-monitor', store.monitor_snapshots, (stop,)),
        ('local-ipc', ipc.monitor, (store, server.server_port, stop, False)),
        ('video-monitor', executor.monitor, (store, stop)),
        ('rollback-monitor', worker.monitor_rollbacks, (store, stop)),
        ('frame-observation-monitor', visual_observation.monitor_frame_candidates, (store, stop)),
        ('codex-monitor', worker.monitor_supervisors, (store, stop)),
        ('legacy-monitor', legacy_sync.monitor, (store, stop)),
        ('script-sync', synchronize.monitor, (store, stop)),
    ]
    scoped = bool(getattr(store, 'only_project', None))
    if not scoped:
        monitors.append(('bot-handoff', handoff.run, (store, stop)))
    threads = []
    try:
        for name, target, args in monitors:
            thread = threading.Thread(target=target, args=args, daemon=True, name=name)
            thread.start()
            threads.append(thread)
        scope = '单项目执行' if scoped else '全部项目'
        print(f'本地看板（{scope}） http://127.0.0.1:{server.server_port}', flush=True)
        server.serve_forever()
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=1)


if __name__ == '__main__':
    main()
