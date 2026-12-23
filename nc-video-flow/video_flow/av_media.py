"""Read-only measurements of the rendered movie, never a model or generation request."""
from __future__ import annotations

from bisect import bisect_right
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

from .engine import environment


def sha(path):
    result = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(512*1024), b''):
            result.update(block)
    return result.hexdigest()


def digest(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,allow_nan=False,ensure_ascii=False,
                                     separators=(',',':')).encode()).hexdigest()


def read_json(path, *, optional=False):
    if path.is_symlink():
        raise ValueError('审片输入不能是软链接')
    if optional and not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size>16*1024*1024:
        raise ValueError('缺少审片记录或文件过大')
    data=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data,dict):
        raise ValueError('审片记录格式无效')
    return data


def packet_hashes(path, clips):
    """Bind actual A/V packets with local timestamps. Never sign from the storyboard alone."""
    env=environment(provider=False)
    starts=[c['start'] for c in clips]
    hashes=[hashlib.sha256() for c in clips]
    counts=[{'video':0,'audio':0} for c in clips]
    command=[env.get('FFPROBE_BIN','ffprobe'),'-v','error','-protocol_whitelist','file',
             '-f','mov','-show_packets','-show_data_hash','sha256','-show_entries',
             'packet=codec_type,pts_time,data_hash','-of','compact=p=0:nk=1',str(Path(path).absolute())]
    try:
        with tempfile.TemporaryFile() as raw:
            proc=subprocess.run(command,stdout=raw,stderr=subprocess.DEVNULL,env=env,timeout=90)
            if proc.returncode or raw.tell()>128*1024*1024:
                return None
            raw.seek(0)
            for row in raw:
                fields=row.split(b'|')
                if len(fields)<3 or fields[0] not in (b'audio',b'video'):
                    continue
                # ffprobe can print side data before a packet digest.
                digest_field=next((x.strip() for x in fields[2:] if x.startswith(b'SHA256:')),None)
                if not digest_field or len(digest_field)!=71:
                    continue
                t=float(fields[1])
                if not math.isfinite(t) or t<0:
                    continue
                i=bisect_right(starts,t)-1
                if i<0 or t>=clips[i]['end']:
                    continue
                counts[i][fields[0].decode()]+=1
                hashes[i].update(fields[0]+b':'+str(round((t-starts[i])*1e6)).encode()+b':'+digest_field)
        return [dict(sha256=h.hexdigest(),**n) for h,n in zip(hashes,counts)]
    except (OSError,ValueError,subprocess.TimeoutExpired):
        return None


def motion_samples(path,clips):
    """Cheap motion cues only. A brightness change says nothing about identity or intent."""
    env=environment(provider=False)
    fps=8
    size=24*32
    command=[env.get('FFMPEG_BIN','ffmpeg'),'-nostdin','-v','error','-protocol_whitelist','file',
             '-f','mov','-i',str(Path(path).absolute()),'-map','0:v:0','-an','-t',str(clips[-1]['end']+.25),
             '-vf',f'fps={fps},scale=24:32:flags=area,format=gray','-f','rawvideo','pipe:1']
    empty=[{} for _ in clips]
    try:
        with tempfile.TemporaryFile() as out:
            proc=subprocess.run(command,stdout=out,stderr=subprocess.DEVNULL,env=env,timeout=150)
            if proc.returncode:return empty
            out.seek(0)
            rows=[]
            for c in clips:
                first=math.ceil(c['start']*fps-1e-6)
                limit=math.ceil(c['end']*fps-1e-6)
                out.seek(first*size)
                before=None
                peak=0
                peak_at=None
                still=longest=0
                count=0
                for i in range(first,limit):
                    frame=out.read(size)
                    if len(frame)!=size:break
                    count+=1
                    if before is not None:
                        diff=sum(abs(a-b) for a,b in zip(before,frame))/size
                        if diff>peak:
                            peak,peak_at=diff,i/fps
                        still=still+1 if diff<.8 else 0
                        longest=max(longest,still)
                    before=frame
                rows.append(dict(samples=count,fps=fps,largest_change=round(peak,2),time=peak_at,
                                 near_still_seconds=longest/fps))
            return rows
    except (OSError,subprocess.TimeoutExpired):
        return empty


def local_probe(movie, clips, locale, *, binary=None):
    """Explicit local-only Mac path. Measure speech per shot and faces at actual frame PTS."""
    if not isinstance(locale,str) or not re.fullmatch(r'[a-z]{2,3}-[A-Z]{2}',locale):
        raise ValueError('识别语言需要地区代码，如 zh-CN 或 en-US')
    env=environment(provider=False)
    env.pop('PYTHONPATH',None)
    unavailable={'speech':{'state':'unavailable','words':[]},'faces':{'state':'unavailable','frames':[]},
                 'unavailable':[c['shot'] for c in clips if not c['placeholder']],'locale':locale}
    movie=Path(movie).absolute()
    if not unavailable['unavailable'] or movie.is_symlink() or not movie.is_file():
        return unavailable
    with tempfile.TemporaryDirectory(prefix='flow-av-') as folder:
        temp=Path(folder)
        if binary is None:
            binary=temp/'av_probe'
            source=Path(__file__).resolve().parents[1]/'tools/av_probe.swift'
            try:
                subprocess.run(['/usr/bin/swiftc','-suppress-warnings',str(source),'-o',str(binary)],
                               stderr=subprocess.DEVNULL,env=env,timeout=120,check=True)
            except (OSError,subprocess.SubprocessError):
                return unavailable
        def probe(*args):
            try:
                run=subprocess.run([str(binary),*map(str,args)],stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL,env=env,timeout=100,check=True)
                data=json.loads(run.stdout,parse_constant=lambda _:None)
                return data if isinstance(data,dict) else {'state':'unavailable'}
            except (ValueError,OSError,subprocess.SubprocessError):
                return {'state':'unavailable'}
        ready=probe('check',locale).get('state')=='ready'
        words=[]
        frames=[]
        failures=[]
        speech_ok=False
        for c in clips:
            if c['placeholder']:continue
            a,b=c['start'],c['end']
            if not (0<=a<b<=7200 and b-a<=60):
                failures.append(c['shot'])
                continue
            speech={}
            if ready:
                # Never overwrite a prior clip's audio or reuse it on a failed extraction.
                try:
                    with tempfile.TemporaryDirectory(dir=temp) as part:
                        audio=Path(part)/'part.wav'
                        subprocess.run([env.get('FFMPEG_BIN','ffmpeg'),'-nostdin','-v','error','-n','-ss',str(a),
                                        '-protocol_whitelist','file','-f','mov','-i',str(movie),'-t',str(b-a),
                                        '-map','0:a:0','-vn','-ac','1','-ar','16000',str(audio)],
                                       stderr=subprocess.DEVNULL,env=env,timeout=40,check=True)
                        if audio.is_file() and not audio.is_symlink():
                            speech=probe('speech',audio,locale)
                except (OSError,subprocess.SubprocessError):
                    pass  # Face observations remain useful when no audio track is available.
            visual=probe('faces',movie,a,b)
            valid_speech=(speech.get('state')=='measured' and speech.get('on_device') is True
                          and speech.get('locale')==locale and isinstance(speech.get('words'),list))
            valid_frames=[]
            if visual.get('state')=='measured' and isinstance(visual.get('frames'),list):
                valid_frames=[f for f in visual['frames'] if isinstance(f,dict) and isinstance(f.get('faces'),list)
                              and type(f.get('time')) in (int,float) and a<=f['time']<b]
            if not valid_speech or not valid_frames:
                failures.append(c['shot'])
            frames.extend(valid_frames)
            if not valid_speech:continue
            speech_ok=True
            for w in speech['words']:
                if not isinstance(w,dict):continue
                x,y=w.get('start'),w.get('end')
                if (type(x) in (int,float) and type(y) in (int,float) and 0<=x<y<=61 and x<b-a
                        and isinstance(w.get('word'),str)):
                    confidence=w.get('confidence')
                    if type(confidence) not in (int,float) or not 0<=confidence<=1:confidence=None
                    words.append(dict(word=w['word'],confidence=confidence,start=a+x,end=min(b,a+y)))
        return {'speech':{'state':'measured' if speech_ok else 'unavailable','words':words},
                'faces':{'state':'measured' if frames else 'unavailable','frames':frames},
                'unavailable':failures,'locale':locale}
