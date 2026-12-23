"""Compare the two workbench versions offline, using verified private backups only.

Run python3 -B tools/replay_projects.py. No live-project option is provided.
Only summary counts and comparisons leave the temporary sandboxes.
"""
from collections import Counter
from contextlib import closing
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlparse
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[1]
ARCHIVE=ROOT/'work/refactor-05/before-10'
BACKUPS=ROOT/'work/refactor-08/private-db'
OUT=ROOT/'work/refactor-10/replay'
DB='.video-flow.sqlite3'
TABLES=('project','scripts','segments','shots','assets','jobs','events','reviews')


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inputs():
    """Never open a backup in SQLite, including in read-only mode (WAL creates sidecars)."""
    manifest=BACKUPS/'manifest.json'
    require(not BACKUPS.is_symlink() and not manifest.is_symlink(),'unexpected backup link')
    rows=json.loads(manifest.read_bytes())
    require(len(rows)==3,'expected the three historical fixtures')
    stamps={}
    for name,item in rows.items():
        folder=BACKUPS/name
        require(folder.resolve().parent==BACKUPS.resolve() and not folder.is_symlink(),'invalid fixture')
        for file in sorted(folder.iterdir()):
            require(file.name in (DB,DB+'-wal',DB+'-shm') and not file.is_symlink() and file.is_file(),'invalid sidecar')
            stat=file.stat()
            if file.name==DB+'-wal':
                require(not stat.st_size,'standalone verified backup required')
            stamps[(name,file.name)]=(stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,digest(file.read_bytes()))
        require(stamps[(name,DB)][-1]==item['sha256'],'database hash mismatch')
    return rows,stamps,digest(manifest.read_bytes())


def source(target,old):
    """Use Python sources only. In particular never extract environment or project files."""
    module=target/'video_flow'
    module.mkdir()
    hashes={}
    if old:
        checks=json.loads((ARCHIVE/'manifest.json').read_bytes())['sha256']
        with ZipFile(ARCHIVE/'sources.zip') as z:
            for key in z.namelist():
                if not key.startswith('workbench/video_flow/') or not key.endswith('.py'):
                    continue
                require(len(Path(key).parts)==3 and Path(key).name not in hashes,'invalid archived module')
                data=z.read(key)
                require(digest(data)==checks[key],'archived module hash mismatch')
                (module/Path(key).name).write_bytes(data)
                hashes[Path(key).name]=checks[key]
    else:
        for file in (ROOT/'video_flow').glob('*.py'):
            require(not file.is_symlink(),'unexpected module symlink')
            data=file.read_bytes()
            hashes[file.name]=digest(data)
            (module/file.name).write_bytes(data)
    return digest(json.dumps(hashes,sort_keys=True).encode())


def sandbox(root):
    """Reject side effects even if a new recovery path tries to contact a service."""
    prefixes=(Path(sys.base_prefix).resolve(),Path(sys.prefix).resolve(),root)
    def audit(event,args):
        if (event.startswith(('socket.','subprocess.','urllib.')) or event in
                ('os.system','os.kill','os.killpg','os.fork','os.posix_spawn','os.exec')):
            raise RuntimeError('external actions disabled')
        if event=='sqlite3.connect':
            value=str(args[0])
            path=unquote(urlparse(value).path) if value.startswith('file:') else value
            require(Path(path).resolve().is_relative_to(root),'database escaped sandbox')
        if event=='open' and not isinstance(args[0],int):
            path=Path(os.fsdecode(args[0])).resolve()
            require(not path.name.startswith('.env'),'environment files disabled')
            require(any(path.is_relative_to(p) for p in prefixes),'file escaped sandbox')
            if args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC):
                require(path.is_relative_to(root),'write escaped sandbox')
    sys.addaudithook(audit)


def columns(db):
    return {table:[r[1] for r in db.execute('PRAGMA table_info('+table+')')] for table in TABLES}


def fingerprint(db,fields):
    # Compare all existing cell values (including exact receipt IDs and costs)
    # without exporting row data, scripts, prompts, local paths, or provider identifiers.
    state=hashlib.sha256()
    for table,cols in fields.items():
        require(table in TABLES and cols and all(c.isidentifier() for c in cols),'invalid schema')
        query='SELECT '+','.join('"'+name+'"' for name in cols)+' FROM '+table+' ORDER BY rowid'
        for row in db.execute(query):
            state.update(repr((table,tuple(row))).encode())
    return state.hexdigest()


def inspect_copy(store,path,pid,baseline):
    from video_flow import run_control
    with store.connect(path) as db:
        require(db.execute('PRAGMA integrity_check').fetchall()[0][0]=='ok','integrity check failed')
        require(not db.execute('PRAGMA foreign_key_check').fetchall(),'broken foreign key')
        orig,initial=baseline
        fields=columns(db)
        require(fingerprint(db,orig)==initial,'existing cells changed')
        added=sorted(table+'.'+key for table in TABLES for key in fields[table] if key not in orig[table])
        logical=fingerprint(db,fields)
        db_jobs=[dict(row) for row in db.execute('SELECT * FROM jobs')]
        p=db.execute('SELECT * FROM project').fetchone()
        counts={table:db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in TABLES}
        unknown={j['id'] for j in db_jobs if j['kind'] in ('video','video_retake') and j['state']=='unknown'}
        reserved=sum((Decimal(row['cost']) for row in db_jobs
                      if row['kind']=='video_retake' and row['state']!='cancelled'),Decimal(0))
        facts={'budget':p['budget'],'reserved_retake':str(reserved),'paused':bool(p['paused']),
               'state':p['state'],'version':p['version'],'unknown_video_count':len(unknown),
               'jobs_by_state':dict(Counter(j['kind']+'/'+j['state'] for j in db_jobs)),
               'row_counts':counts,'columns_added':added,'claimed_handoff_open':bool(run_control.current_handoff(db)),
               'budget_or_quote_wait':bool(store.has_price_or_budget_wait(db)),
               'has_segment_work':bool(store.has_segment_work(db)),
               'paid_authorizations':db.execute("SELECT COUNT(*) FROM events WHERE kind='video_authorization'").fetchone()[0]}
    detail=store.get(pid,include_progress=True)
    progress=store.progress(pid)
    differences=sorted(key for key in set(progress)|set(detail['progress']) if progress.get(key)!=detail['progress'].get(key))
    facts['differing_progress_keys']=differences
    require(not set(differences)-{'revision'},'light and full status disagree')
    require(unknown=={j['id'] for j in progress['jobs'] if j['kind'] in ('video','video_retake')
                      and j['state']=='unknown'},'unknown video missing on board')
    require((detail['id'],detail['budget'],detail['paused'],detail['state'],detail['version'])==
            (pid,p['budget'],p['paused'],p['state'],p['version']),'project projection changed')
    require(detail['single_run']==progress['single_run'],'scope mismatch')
    run=detail['single_run']
    facts['single_run']={k:run[k] for k in ('limit','used_submissions','reserved','payable')} if run else None
    if run:
        facts['single_run']['terminal']=(run.get('terminal') or {}).get('outcome')
    facts['rollback_allowed']=detail['allowed_actions']['rollback']
    facts['local_event_ready']=bool(store.next_local_event_id(pid))
    store.snapshot(path)
    doc=(path/'项目状态.md').read_text()
    require(('暂停：'+('是' if p['paused'] else '否')) in doc and ('重做预算：$'+p['budget']) in doc,
            'status document does not match database')
    return facts,logical


def probes(root, db_path, pid):
    """Try decisions only, on independent throwaway database replicas, with no executor."""
    from video_flow.store import Store, Conflict
    from video_flow import executor, video_dispatch
    def attempt(fn):
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            copy=Path(tmp)/'project'
            copy.mkdir()
            with closing(sqlite3.connect(db_path)) as src,closing(sqlite3.connect(copy/DB)) as dst:
                src.backup(dst)
            store=Store(tmp)
            return fn(store)
    def unknown_retries(store):
        count=0
        for job in store.get(pid)['jobs']:
            if job['state']!='unknown' or job['kind'] not in ('video','video_retake'):
                continue
            try: executor.retry_plan(store,pid,job['id'])
            except Conflict: count+=1
            else: raise RuntimeError('an unknown receipt can be retried')
        return count
    return {'claim_local':attempt(lambda s:bool(s.claim_rollback(pid))),
            'claim_handoff':attempt(lambda s:bool(s.claim_waiting_handoff(pid))),
            'claim_paid_dispatch':attempt(lambda s:bool(video_dispatch.claim(s,pid))),
            'pending_webhooks':attempt(lambda s:len(s.pending_handoffs())),
            'unknown_retries_blocked':attempt(unknown_retries)}


def child():
    root=Path.cwd().resolve()
    require(root.name in ('before','after') and root.parent.name.startswith('flow-replay-')
            and (root/'isolated-fixture').is_file(),'only a temporary replay tree is accepted')
    sandbox(root)
    sys.path.insert(0,str(root))
    from video_flow.store import Store
    from video_flow import payment,video_dispatch,storyboard_write,asset_restore,ipc
    projects=root/'projects'
    fixtures={}
    for path in sorted(projects.iterdir()):
        with closing(sqlite3.connect(path/DB)) as db:
            fields=columns(db)
            require(not db.execute("SELECT 1 FROM assets WHERE path LIKE '/%' OR path LIKE '%../%'").fetchone(),
                    'non-local asset path')
            pid=db.execute('SELECT id FROM project').fetchone()[0]
            fixtures[pid]=(path,(fields,fingerprint(db,fields)))
    require(len(fixtures)==3,'fixture identity conflict')
    snapshots=[]
    for cycle in range(3):
        store=Store(projects)
        catalog=store.catalog()
        require({x['id'] for x in catalog if not x.get('identity_conflict')}==set(fixtures),
                'not every project can be loaded')
        if root.name=='after':
            runnable={x['id'] for x in store.list()}
            require(runnable=={pid for pid in fixtures if not store.get(pid)['single_run']},
                    'workspace must not schedule a single-run project')
        if cycle:
            store.recover_after_restart()
            for module in (payment,video_dispatch,storyboard_write,asset_restore,ipc):
                module.recover(store)
        current={}
        for pid,(path,baseline) in fixtures.items():
            facts,logical=inspect_copy(store,path,pid,baseline)
            decisions=probes(root,path/DB,pid)
            require(not any(decisions[key] for key in ('claim_local','claim_handoff','claim_paid_dispatch','pending_webhooks')),
                    'unexpected new work')
            require(decisions['unknown_retries_blocked']==facts['unknown_video_count'],'unknown retry boundary')
            current[path.name]=dict(summary=facts,decisions=decisions,logical=logical)
        snapshots.append(current)
    require(snapshots[0]==snapshots[1]==snapshots[2],'restart changed state or scheduling')
    print(json.dumps(snapshots[0],ensure_ascii=False))


def main():
    os.umask(0o077)
    rows,stamps,manifest=inputs()
    versions={}
    with tempfile.TemporaryDirectory(prefix='flow-replay-') as temp:
        for version in ('before','after'):
            root=Path(temp)/version
            root.mkdir()
            sha=source(root,version=='before')
            (root/'isolated-fixture').touch()
            for name,item in rows.items():
                folder=root/'projects'/name
                folder.mkdir(parents=True)
                copy=folder/DB
                shutil.copyfile(BACKUPS/name/DB,copy)
                require(digest(copy.read_bytes())==item['sha256'],'copy differs from fixture')
                with closing(sqlite3.connect(copy)) as db:
                    require(db.execute('SELECT id FROM project').fetchone()==(item['id'],),'project identity mismatch')
            env={'HOME':str(root),'TMPDIR':str(root),'VIDEO_FLOW_ENGINE':str(root/'empty-engine'),
                 'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_ENABLE_AUTOMATION':'0','LC_CTYPE':'UTF-8'}
            result=subprocess.run([sys.executable,'-I','-B',str(Path(__file__).resolve()),'--isolated-child'],
                                  cwd=root,env=env,timeout=90,text=True,capture_output=True)
            if result.returncode:
                # Traceback lines and exception class only. Never print project text or payloads.
                trace=[line.strip().split(', line ')[1] for line in result.stderr.splitlines() if ', line ' in line]
                raise RuntimeError(version+' replay failed at '+str(trace)+' ('+result.stderr.splitlines()[-1].split(':')[0]+')')
            versions[version]={'source_sha256':sha,'projects':json.loads(result.stdout)}
    require(inputs()==(rows,stamps,manifest),'private backups changed during comparison')
    fixed_revisions=[]
    for name,old in versions['before']['projects'].items():
        new=versions['after']['projects'][name]
        require(not new['summary']['differing_progress_keys'],'current detail and poll diverge')
        if old['summary']['differing_progress_keys']:
            fixed_revisions.append(name)
        # A corrected poll token must not hide any change to jobs or decisions.
        expected={**old,'summary':{**old['summary'],'differing_progress_keys':[]}}
        require(expected==new,'behavior changed between versions')
    report={'verified_archive':'work/refactor-05/before-10/sources.zip','versions':versions,
            'verified_projects':len(rows),'startup_recoveries_per_version':2,'backup_unchanged':True,
            'all_existing_cells_unchanged':True,'read_model_values_agree':True,'restart_idempotent':True,
            'same_decisions':True,'progress_revisions_fixed':fixed_revisions,
            'limitations':['仅重放数据库副本，未携带引擎目录、素材、凭证和进程信息。',
            '仅比较本地决策，未执行生成、查询、下载、远端交接或实际结算。']}
    OUT.mkdir(parents=True,exist_ok=True)
    require(OUT.resolve()==OUT,'unexpected report link')
    with tempfile.NamedTemporaryFile(mode='w',dir=OUT,delete=False,encoding='utf-8') as f:
        json.dump(report,f,indent=2,ensure_ascii=False)
        f.write('\n')
    os.replace(f.name,OUT/'comparison.json')
    print('Verified',len(rows),'offline projects, two versions and two restarts each.')


if __name__=='__main__':
    if sys.argv[1:]==['--isolated-child']:
        child()
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit('This command only uses the fixed local snapshot and verified backups.')
