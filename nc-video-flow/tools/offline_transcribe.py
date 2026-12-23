"""Optional local speech probe. Results are evidence, never a review verdict."""
import argparse
import hashlib
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
HELPER=ROOT/'work/OfflineSpeech.app/Contents/MacOS/OfflineSpeech'
FFMPEG=Path.home() / 'Downloads/github/AutoDrama-Lite/.venv/bin/ffmpeg'


def _run_json(command,timeout):
    try:
        result=subprocess.run([str(x) for x in command],capture_output=True,text=True,timeout=timeout)
        data=json.loads(result.stdout)
    except (OSError,subprocess.TimeoutExpired,ValueError) as exc:
        raise ValueError('本机语音工具不可用或返回无效结果') from exc
    if not isinstance(data,dict):raise ValueError('本机语音工具返回无效结果')
    if result.returncode:
        raise ValueError(str(data.get('error') or '本机语音工具执行失败'))
    return data


def _sha256(path):
    h=hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda:source.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def transcribe(project_dir,video_path,locale,helper=HELPER,ffmpeg=FFMPEG):
    """Extract audio only after permission checks; keep all data on this Mac."""
    if not isinstance(locale,str) or not locale.strip():raise ValueError('需要明确指定语言')
    root=Path(project_dir).resolve();relative=Path(video_path)
    if not root.is_dir() or relative.is_absolute() or '..' in relative.parts:
        raise ValueError('视频必须是项目内相对路径')
    source=(root/relative).resolve()
    if not source.is_relative_to(root) or not source.is_file():raise ValueError('项目内视频不存在或不可读取')
    status=_run_json([helper,'check',locale],15)
    if status.get('authorization')!='authorized':raise ValueError('尚未获得本机语音识别权限；未读取视频音频')
    if status.get('available') is not True or status.get('on_device') is not True:
        raise ValueError('该语言不支持当前设备端识别；未读取视频音频')
    if not Path(ffmpeg).is_file():raise ValueError('本机 FFmpeg 不可用')
    try:
        before=_sha256(source)
        with tempfile.TemporaryDirectory(prefix='flow-offline-speech-') as temp:
            audio=Path(temp)/'audio.wav'
            result=subprocess.run([str(ffmpeg),'-nostdin','-v','error','-protocol_whitelist','file,pipe',
                '-i',str(source),'-map','0:a:0','-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(audio)],
                capture_output=True,timeout=120)
            if result.returncode or not audio.is_file():raise ValueError('无法从视频提取音轨')
            transcript=_run_json([helper,'transcribe',locale,audio],150)
        if _sha256(source)!=before:raise ValueError('转录期间视频发生变化，结果不能用于当前素材')
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise ValueError('本机音轨提取或文件核对失败') from exc
    if transcript.get('on_device') is not True or transcript.get('locale')!=locale or not isinstance(transcript.get('text'),str):
        raise ValueError('无法确认转录结果来自指定的设备端语言')
    segments=transcript.get('segments')
    if not isinstance(segments,list):raise ValueError('转录分段格式无效')
    for item in segments:
        if not isinstance(item,dict) or not isinstance(item.get('text'),str):raise ValueError('转录分段格式无效')
        for field in ('start','duration','confidence'):
            value=item.get(field)
            if isinstance(value,bool) or not isinstance(value,(float,int)) or not math.isfinite(value):raise ValueError('转录时间或置信度无效')
        if item['start']<0 or item['duration']<0 or not 0<=item['confidence']<=1:raise ValueError('转录时间或置信度无效')
    return {'source_path':str(relative),'source_sha256':before,'locale':locale,'on_device':True,
            'text':transcript['text'],'segments':segments,
            'note':'机器转录仅供核对台词，不代表实际试听、口型、动态或质量通过。'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-dir',required=True);parser.add_argument('--video',required=True)
    parser.add_argument('--locale',required=True)
    args=parser.parse_args()
    try:result=transcribe(args.project_dir,args.video,args.locale)
    except ValueError as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False));return 1
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0

if __name__=='__main__':raise SystemExit(main())
