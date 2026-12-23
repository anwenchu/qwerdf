"""A self-contained local review page. Media is referenced, never written or copied."""
from __future__ import annotations

from html import escape
import math
import os
from pathlib import Path
from urllib.parse import quote


def _text(value):
    return escape('' if value is None else str(value), quote=True)


def _seconds(value):
    if type(value) not in (int, float) or not 0 <= value < 1e9 or not math.isfinite(value):
        raise ValueError('审片时间需要有效的非负秒数')
    return float(value)


def _range(start,end):
    a,b=_seconds(start),_seconds(end)
    if not a<b:
        raise ValueError('审片结束时间须晚于开始时间')
    return a,b


def _clock(value):
    minutes,ms=divmod(round(_seconds(value)*1000),60000)
    return f'{minutes:02d}:{ms//1000:02d}.{ms%1000:03d}'


def _jump(t, label='定位'):
    return (f'<button class="jump" data-at="{_seconds(t)}" title="暂停并定位到原片时间">'
            f'{label} <time>{_clock(t)}</time></button>')


def _play(a,b,label,rate=1):
    return f'<button class="play" data-from="{a}" data-to="{b}" data-rate="{rate}">{label}</button>'


def _local_url(video,output):
    video=Path(video).absolute()
    if not video.is_file():raise FileNotFoundError('审片视频不存在')
    if output.exists() and output.samefile(video):raise ValueError('不能覆盖审片视频')
    return escape(quote(os.path.relpath(video,output.parent).replace(os.sep,'/'),safe='/'),quote=True)


def _alternatives(entries,clips,output):
    rows=[]
    for item in entries:
        index=next((i for i,c in enumerate(clips) if c.get('shot')==item.get('shot')),None)
        if index is None:raise ValueError('替代素材没有对应的原镜')
        original=clips[index]
        a,b=_range(original['start'],original['end'])
        start,end=_range(item['start'],item['end'])
        url=_local_url(item['path'],output)
        shot=_text(item['shot'])
        candidate=f'data-video="{url}" data-shot="{shot}" data-from="{start}" data-to="{end}"'
        join=notice=''
        if index and a>0:
            lead=max(_seconds(clips[index-1]['start']),a-1.5)
            if lead<a:
                join=f'<button class="play" data-lead="{lead}" data-cut="{a}" {candidate}>接前镜试播</button>'
                notice='<small>先播前镜末尾，再接候选。浏览器换源可能短暂停顿，不能据此判断精确声画同步。</small>'
        rows.append(f'''<li><strong>{shot}　同镜候选</strong><span>{_text(item.get('note'))}</span>
            <div class="row">
              <button data-original data-from="{a}" data-to="{b}" data-rate="1">原镜回看</button>
              <button class="play" {candidate}>候选试播 · {end-start:g} 秒</button>
              {join}
            </div>{notice}</li>''')
    if not rows:return ''
    return '<details class="edits" open><summary>素材对比 · 尚未替换</summary><ul>'+''.join(rows)+'</ul></details>'


def _reframes(entries,duration):
    windows=[]
    for item in entries or []:
        if not isinstance(item,dict):raise ValueError('请填写有效的取景区间')
        a,b=_range(item.get('start'),item.get('end'))
        x,y,size=(item.get(k) for k in ('x','y','size'))
        if (any(type(v) not in (int,float) or not 0<=v<=1 for v in (x,y,size))
                or size==0 or x+size>1 or y+size>1):
            raise ValueError('取景范围必须完整落在原画面内，保留比例须大于零')
        if duration is not None and b>_seconds(duration):
            raise ValueError('取景时间超出原片')
        windows.append((a,b,x,y,size,_text(item.get('note'))))
    rows=[]
    last=0
    for a,b,x,y,size,note in sorted(windows):
        if a<last:raise ValueError('取景区间不能重叠')
        last=b
        rows.append(f'''<li data-crop="{a}" data-end="{b}" data-x="{x}" data-y="{y}" data-size="{size}">
            <button class="play" data-preview data-from="{a}" data-to="{b}" data-rate="1">
              试播 {_clock(a)} – {_clock(b)}</button>
            <span>保留原画宽高的 {size:.1%}　{note}</span></li>''')
    if not rows:return ''
    return (f'<details class="edits" open><summary>试剪取景 · {len(rows)}</summary>'
            '<p class="notice">仅在试剪时放大指定区域，原声不变。放大会损失清晰度，点击画面可暂停或继续。'
            '切回原片或候选恢复完整画面。</p><ul>'+''.join(rows)+'</ul></details>')


def _badge(item):
    state=item.get('status')
    labels={'uninspected':'待核实','partial':'部分待核实','failed':'需处理','inspected':'证据齐全'}
    if item.get('placeholder'):
        return '<span class="tag warning">含占位 · 待核实</span>'
    kind={'failed':'blocker','partial':'warning','inspected':'checked'}.get(state,'info')
    return f'<span class="tag {kind}">{labels.get(state,"待核实")}</span>'


def _issues(item):
    rows=[]
    for issue in item.get('issues',[]):
        level=issue.get('level')
        labels={'blocker':'阻断','warning':'提醒','info':'核对'}
        if level not in labels:level='info'
        t=issue.get('time')
        jump='' if t is None else _jump(t,'')
        rows.append(f'<li class="{level}"><b>{labels[level]}</b><span>{_text(issue.get("message"))}</span>{jump}</li>')
    if not rows:
        if item.get('status')=='inspected' and not item.get('placeholder'):
            return '<p class="muted">本项未记录问题。</p>'
        return '<p class="muted">实际动作与声音仍待核实。</p>'
    return '<ul class="issues">'+''.join(rows)+'</ul>'


def _clip(item,i):
    a,b=_range(item['start'],item['end'])
    lines=[]
    for line in item.get('dialogue',[]):
        delivery={'on_screen':'画内','offscreen_in_scene':'同场画外'}.get(line.get('delivery'),'声源待核实')
        start,end=line.get('start'),line.get('end')
        timing=''
        if start is not None and end is not None and a <= start < end <= b:
            source={'planned':'计划时段','marked':'剪辑标注'}.get(line.get('timing_source'),'回听')
            timing=_play(*_range(start,end),source+' '+_clock(start)+' – '+_clock(end))
        cue=line.get('mouth_cue')
        if cue and delivery=='画内':
            lo,hi=_range(cue['replay_start'],cue['replay_end'])
            if a<=lo<hi<=b:
                timing+=_play(lo,hi,'0.5× 回看口型',.5)
        lines.append(f'<li><div><strong>{_text(line.get("speaker") or "说话人待核实")}</strong>'
                     f'<small>{delivery}</small>{timing}</div><p>{_text(line.get("text"))}</p></li>')
    dialogue='<ul class="lines">'+''.join(lines)+'</ul>' if lines else '<p class="muted">本镜没有登记计划台词。</p>'
    replays=''.join(_play(*_range(w['start'],w['end']),_text(w['label'])) for w in item.get('replays',[]))
    transcript=_text(item.get('transcript') or '暂无转写，需听原声核对。')
    mouth=_text(item.get('mouth_note') or '尚无口型观察记录。')
    return f'''<article id="shot-{i}" class="card">
      <header><h3><small>镜头 {i:02d}</small>{_text(item.get('shot'))}</h3>{_badge(item)}</header>
      <div class="row">{_jump(a)}<time>至 {_clock(b)}</time>{_play(a,b,'播放本镜')}</div>
      {replays}<h4>计划台词</h4>{dialogue}
      <dl><dt>自动转写</dt><dd>{transcript}</dd><dt>口型观察</dt><dd>{mouth}</dd></dl>
      <h4>问题与建议</h4>{_issues(item)}
    </article>'''


def _cut(item,i):
    a,b=_range(item['seek'],item['end'])
    t=_seconds(item['time'])
    if not a<=t<=b:raise ValueError('切点不在复播范围内')
    intervals=[]
    for field,label in [('pause_seconds','对白时窗间隔'),('asr_gap_seconds','转录间隔'),('level_delta_db','切点电平变化')]:
        value=item.get(field)
        if type(value) in (int,float) and math.isfinite(value):
            intervals.append(f'{label} {value:+.1f} dB' if field=='level_delta_db' else f'{label} {value:.2f} 秒')
    timing='<p class="notice">'+'　'.join(intervals)+'</p>' if intervals else ''
    return f'''<article id="cut-{i}" class="card">
      <header><h3><small>切点 {i:02d}</small>{_text(item['from_shot'])} → {_text(item['to_shot'])}</h3>{_badge(item)}</header>
      <div class="row">{_jump(t)}{_play(a,b,'0.5× 慢放复播',.5)}</div>
      {timing}{_issues(item)}
    </article>'''


_STYLE = """
:root{color-scheme:light;--ink:#17252e;--muted:#61717e;--line:#dce3e7;--accent:#006959;--mint:#e3f4ef}
*{box-sizing:border-box}
body{margin:0;background:#f5f7f8;color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
h1,h2,h3,h4,p,dl,ul,dd{margin:0}ul{list-style:none;padding:0}
button{font:inherit;font-size:14px;font-weight:550;border:1px solid var(--line);background:white;border-radius:8px;padding:7px 11px;cursor:pointer;color:var(--ink)}
button:hover{color:var(--accent);border-color:#72ac9f;background:#eff9f6}
:focus-visible{outline:3px solid #efa346;outline-offset:3px}
time,.digits,.stats b{font-variant-numeric:tabular-nums}
time,small,.muted,dt{color:var(--muted);font-size:13px}
.wrap{max-width:1170px;padding:28px 32px 72px;margin:auto}
.mast,header,.row,.transport,.tabs,.stats,.mode{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.mast,header,.transport{justify-content:space-between}
.mast{margin-bottom:24px;gap:18px}
.kicker{color:var(--accent);font-size:12px;font-weight:650;letter-spacing:.14em;margin-bottom:5px}
h1{font-size:clamp(23px,3vw,32px);font-weight:700;line-height:1.35}
.stats{gap:0}.stats li{border-left:1px solid var(--line);padding:0 16px;display:grid;color:var(--muted);font-size:12px}
.stats b{font-size:22px;line-height:1.25;color:var(--ink)}.stats li:last-child{padding-right:0}
main{display:grid;grid-template-columns:minmax(315px,36%) minmax(0,1fr);align-items:start;gap:28px}
.deck{position:sticky;top:14px;z-index:2;display:grid;gap:12px}
.stage{background:#10191f;border-radius:16px;overflow:hidden;box-shadow:0 8px 22px #17252e12}
video{display:block;width:100%;height:min(58vh,650px);height:min(58svh,650px);object-fit:contain;background:#0b1015}
.monitor{position:relative}
#cropView{position:absolute;inset:0;width:100%;height:100%;padding:0;border:0;border-radius:0;background:#0b1015;color:white}
#cropView canvas{width:100%;height:100%;object-fit:contain;display:block}
#cropView span{position:absolute;bottom:10px;left:10px;padding:5px 10px;font-size:12px;background:#10191fc9;border-radius:6px}
.transport{padding:12px;color:white;font-size:13px}
.transport button{color:white;border-color:#54626b;background:#24343e}
.transport button:hover{background:#37505d}
.mode,.tabs{gap:4px;border-radius:10px;padding:4px;background:#e7edef}
.mode button,.tabs button{flex:1;background:transparent;color:#455764;border:0;white-space:nowrap}
button[aria-pressed=true]{background:white;color:var(--accent);box-shadow:0 1px 4px #1b363817}
button[disabled]{cursor:default;color:#87929a;background:transparent}
.notice{font-size:13px;color:#465862;line-height:1.55}
#message{color:var(--accent);font-size:13px;min-height:20px}
.review{min-width:0}.tabs{margin-bottom:14px}
.panel[hidden]{display:none}
.section-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin:18px 0 12px}
h2{font-size:17px}h3{font-size:17px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
h3 small{font-weight:550;color:var(--accent)}h4{font-size:13px;font-weight:600;margin-top:14px}
.card,.edits{border:1px solid var(--line);border-radius:14px;background:white;padding:18px 20px;margin-bottom:12px}
.card{scroll-margin-top:20px}
.card.active{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.tag{border-radius:6px;font-size:12px;font-weight:600;padding:3px 8px}
.blocker{color:#a4352b;background:#fff0ed}.warning{color:#875008;background:#fff5df}
.info{color:#455e73;background:#edf3f6}.checked{color:var(--accent);background:var(--mint)}
.row{margin-top:12px;gap:8px}.row .play{margin-left:auto}
.play{color:var(--accent);border-color:#badbd1;background:#f1faf7}
.jump time,.play time{color:inherit}.jump{color:#375568}
.issues,.lines{display:grid;gap:6px;margin-top:10px}
.issues li{display:flex;gap:10px;align-items:baseline;border-radius:9px;padding:10px 12px;font-size:14px}
.issues li>b{font-size:12px;flex:none}.issues li>span{flex:1;white-space:pre-wrap}
.issues button{font-size:12px;background:none;color:inherit;border:0;padding:0;text-decoration:underline;text-underline-offset:3px}
.card>.muted{margin-top:8px}
.lines li{border-left:2px solid #b8d5cf;padding:4px 0 4px 12px}
.lines li>div{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.lines .play{font-size:12px;background:none;border:0;padding:0}
.lines li p{white-space:pre-wrap;margin-top:3px}
dl{display:grid;grid-template-columns:65px minmax(0,1fr);gap:7px 10px;border-top:1px solid var(--line);padding-top:13px;margin-top:14px;font-size:14px}
dd,.edits li span{white-space:pre-wrap}
.edits summary{cursor:pointer;font-weight:600}.edits li{margin-top:10px;display:grid;gap:6px}
.edits li>button{justify-self:start}
.index{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0 14px}
.index button{font-size:13px;padding:6px 10px}
.index button.active{background:var(--accent);color:white;border-color:var(--accent)}
@media(max-width:760px){
 .wrap{padding:18px 14px 48px}.mast{margin-bottom:15px;gap:12px}.stats{width:100%;justify-content:space-between}
 .stats li:first-child{padding-left:0;border:0}.stats b{font-size:19px}
 main{display:block}.deck{top:0;gap:7px;background:#f5f7f8;padding:6px 0 10px}
 .stage{border-radius:11px}video{height:34vh;height:34svh}.transport{padding:7px 10px}
 .transport button,.mode button{font-size:12px;padding:5px 9px}.card,.edits{padding:14px}
 .card{scroll-margin-top:calc(34svh + 170px)}.issues li{flex-wrap:wrap}.issues li>span{min-width:60%}
 .row .play{margin-left:0}h3{font-size:16px}
}
"""


_SCRIPT = """
'use strict';
const player=document.getElementById('screen');
const message=document.getElementById('message');
const display=document.getElementById('position');
const original=player.getAttribute('src');
const version=document.getElementById('version');
const back=document.getElementById('back');
const buttons=selector=>Array.from(document.querySelectorAll(selector));
const skips=buttons('[data-skip]').map(x=>[Number(x.dataset.skip),Number(x.dataset.until)]);
const crops=buttons('[data-crop]').map(({dataset:d})=>({
  start:Number(d.crop),end:Number(d.end),x:Number(d.x),y:Number(d.y),size:Number(d.size)
}));
const cropView=document.getElementById('cropView'),canvas=document.getElementById('cropFrame');
let trial=false,limit=null,frame=null,queued=null;
let alternate=false,backAt=0,follow=null;
function paint(){
  if(!crops.length)return;
  const t=player.currentTime,w=player.videoWidth,h=player.videoHeight;
  const crop=trial&&!alternate&&crops.find(c=>c.start<=t&&t<c.end);
  if(!crop||!w||!h||player.seeking||queued!==null||player.readyState<2){
    cropView.hidden=true;
    return;
  }
  if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}
  try{
    canvas.getContext('2d').drawImage(player,crop.x*w,crop.y*h,crop.size*w,crop.size*h,0,0,w,h);
    cropView.hidden=false;
    document.getElementById('cropAction').textContent=player.paused?'取景 · 继续':'取景 · 暂停';
  }catch{
    cropView.hidden=true;
    message.textContent='浏览器暂时无法预览取景，当前显示完整画面。';
  }
}
function cancelFollow(){
  if(!follow)return;
  follow=null;
  limit=null;
  message.textContent='已取消接前镜试播。';
}
function clock(t){
  const ms=Math.round(Math.max(0,t)*1000);
  return String(Math.floor(ms/60000)).padStart(2,'0')+':'+String(Math.floor(ms/1000)%60).padStart(2,'0')+'.'+String(ms%1000).padStart(3,'0');
}
function visible(t){
  if(trial&&!alternate) for(const [a,b] of skips) if(t>=a && t<b)t=b;
  return t;
}
function clamp(t){return Number.isFinite(player.duration)?Math.min(t,player.duration):t;}
function seek(t){
  t=clamp(t);
  if(player.readyState===0)queued=t;
  else if(Math.abs(player.currentTime-t)>.0001)player.currentTime=t;
  display.textContent=clock(t);
  paint();
}
function stop(at){
  player.pause();
  limit=null;
  player.playbackRate=1;
  seek(at);
}
function sync(){
  updateTime();
  paint();
}
function updateTime(){
  if(queued!==null)return;
  const t=player.currentTime,next=visible(t);
  if(follow && player.seeking && Math.abs(t-Number(follow.lead))>.1)cancelFollow();
  if(limit!==null && next>=limit){
    const candidate=player.paused?null:follow;
    follow=null;
    stop(limit);
    if(candidate){compare(candidate);return;}
    message.textContent='区间播放结束。可复播或从头播放。';
    return;
  }
  if(Number.isFinite(player.duration)&&next>=player.duration){
    if(!player.paused||limit!==null||next!==t)stop(player.duration);
    display.textContent=clock(player.duration);
    return;
  }
  if(next!==t)seek(next);
  else display.textContent=clock(t);
}
function pulse(){
  frame=null;
  sync();
  if(!player.paused&&!player.ended)frame=requestAnimationFrame(pulse);
}
function showMode(){
  back.hidden=!alternate;
  if(!alternate)version.textContent=trial?'试剪':'原片';
  for(const button of buttons('[data-mode]'))button.setAttribute('aria-pressed',String(!alternate&&((button.dataset.mode==='trial')===trial)));
}
function changeSource(url){
  if(cropView)cropView.hidden=true;
  player.pause();
  limit=null;
  queued=null;
  player.playbackRate=1;
  player.setAttribute('src',url);
  player.load();
}
function restore(){
  if(!alternate)return;
  alternate=false;
  changeSource(original);
  trial=false;
  showMode();
  seek(visible(backAt));
  message.textContent='已返回原片上次查看的位置。';
}
function compare(d){
  if(!alternate)backAt=queued===null?player.currentTime:queued;
  alternate=true;
  changeSource(d.video);
  version.textContent=d.shot+' 候选';
  showMode();
  playRange(Number(d.from),Number(d.to),1,true);
}
function leadIn(d){
  mode('original');
  playRange(Number(d.lead),Number(d.cut),1);
  if(limit===null)return;
  follow=d;
  message.textContent='正在播放前镜，至 '+clock(limit)+' 自动切换到 '+d.shot+' 候选。';
}
function playRange(a,b,rate,candidate=false){
  if(!candidate)restore();
  player.pause();
  limit=b==null?null:clamp(b);
  const t=clamp(visible(a));
  if((limit!==null&&t>=limit)||(Number.isFinite(player.duration)&&t>=player.duration)){
    stop(t);
    message.textContent='试剪已跳过这段。切回原片可检查。';
    return;
  }
  seek(t);
  player.playbackRate=rate;
  message.textContent=limit===null?'正在播放全片。':'正在复播至 '+clock(limit)+'，到点自动暂停。';
  const request=player.play();
  if(request)request.catch(error=>{
    if(error.name==='AbortError')return;
    cancelFollow();
    message.textContent='请在播放器上点播放，或检查原片是否仍在原位置。';
  });
}
function locate(t){
  restore();
  const target=visible(t);
  stop(target);
  message.textContent=t===target?'已定位到原片 '+clock(t)+'。':'该时点已被试剪跳过。切回原片可检查。';
}
function mode(value){
  restore();
  trial=value==='trial'&&(skips.length>0||crops.length>0);
  showMode();
  message.textContent=trial?'试剪模式，按下方标记预览。':'原片模式，播放全部内容。';
  sync();
}
function tab(name){
  for(const node of buttons('[data-panel]'))node.hidden=node.dataset.panel!==name;
  for(const button of buttons('[data-tab]'))button.setAttribute('aria-pressed',String(button.dataset.tab===name));
}
document.addEventListener('click',event=>{
  const button=event.target.closest('button');
  if(!button||button.disabled)return;
  const d=button.dataset;
  if('tab' in d){tab(d.tab);return;}
  cancelFollow();
  if('toggle' in d){
    if(player.paused)player.play().catch(()=>{message.textContent='请切回原片检查播放。';});
    else player.pause();
    return;
  }
  if('preview' in d)mode('trial');
  if('back' in d){restore();return;}
  if('lead' in d){leadIn(d);return;}
  if('video' in d){compare(d);return;}
  if('original' in d)mode('original');
  if('mode' in d){mode(d.mode);return;}
  if('whole' in d){playRange(0,null,1);return;}
  let card=button.closest('article');
  if('target' in d){
    card=document.getElementById(d.target);
    card.scrollIntoView({block:'nearest'});
  }
  for(const node of buttons('article,[data-target]')){
    node.classList.toggle('active',!!card&&(node===card||node.dataset.target===card.id));
  }
  if('at' in d)locate(Number(d.at));
  if('from' in d)playRange(Number(d.from),Number(d.to),Number(d.rate));
});
player.addEventListener('loadedmetadata',()=>{
  if(queued!==null){const t=queued;queued=null;seek(t);}
  sync();
});
player.addEventListener('timeupdate',sync);
player.addEventListener('loadeddata',paint);
player.addEventListener('seeking',()=>{
  paint();
  if(follow&&Math.abs(player.currentTime-Number(follow.lead))>.1)cancelFollow();
});
player.addEventListener('seeked',sync);
player.addEventListener('play',()=>{paint();if(frame===null)frame=requestAnimationFrame(pulse);});
player.addEventListener('pause',()=>{
  if(!player.paused)return;
  paint();
  cancelFollow();
  if(frame!==null)cancelAnimationFrame(frame);
  frame=null;
});
player.addEventListener('ended',()=>{cancelFollow();limit=null;player.playbackRate=1;message.textContent='播放结束。';});
function mediaError(){cancelFollow();message.textContent='当前视频无法播放。请检查文件是否移动，或改用支持该格式的浏览器。';}
player.addEventListener('error',mediaError);
if(player.error)mediaError();
"""


def render_html(report: dict, video: Path, output: Path) -> Path:
    """Write one HTML file with a relative URL, embedded styles and local controls."""
    video=Path(video).absolute()
    output=Path(output).absolute()
    if not video.is_file():raise FileNotFoundError('审片所需的原片不存在')
    if output.suffix.lower() not in ('.html','.htm') or output.is_symlink() or (output.exists() and output.samefile(video)):
        raise ValueError('请选择独立的 HTML 输出文件')
    source=_local_url(video,output)
    title=_text(report.get('title') or '样片审阅')
    clips=report.get('clips',[])
    cuts=report.get('cuts',[])
    items=clips+cuts
    summary=report.get('summary') or {}
    counts=(('shots','镜头',len(clips)),('cuts','切点',len(cuts)),
            ('issues','问题',sum(len(i.get('issues',[])) for i in items)),
            ('unverified','待核实',sum(bool(i.get('placeholder')) or i.get('status') in (None,'partial','uninspected') for i in items)))
    stats=''.join(f'<li><b>{_text(summary.get(k,n))}</b>{name}</li>' for k,name,n in counts)
    decisions=sorted([(*_range(d['start'],d['end']),_text(d.get('note'))) for d in report.get('decisions') or []])
    edits=''
    if decisions:
        rows=''.join(f'<li data-skip="{a}" data-until="{b}">{_play(a,b,_clock(a)+" – "+_clock(b))}<span>{note}</span></li>'
                     for a,b,note in decisions)
        edits=f'<details class="edits" open><summary>试剪跳过区间 · {len(decisions)}</summary><ul>{rows}</ul></details>'
    alternatives=_alternatives(report.get('alternatives') or [],clips,output)
    reframes=_reframes(report.get('reframes'),report.get('duration',clips[-1]['end'] if clips else None))
    has_trial=bool(decisions or reframes)
    index=''.join(f'<button data-target="cut-{i}" data-at="{_seconds(c["time"])}">切点 {i:02d}</button>'
                  for i,c in enumerate(cuts,1))
    shots=''.join(_clip(c,i) for i,c in enumerate(clips,1))
    joins=''.join(_cut(c,i) for i,c in enumerate(cuts,1))
    cut_first=bool(cuts)
    page=f'''<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; media-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title} · 样片审阅</title><style>{_STYLE}</style>
</head><body><div class="wrap">
<div class="mast"><div><p class="kicker">本地审片　/　原片时间码</p><h1>{title}</h1></div>
<ul class="stats">{stats}</ul></div>
<main><aside class="deck" aria-label="审片播放器">
  <div class="stage">
    <div class="monitor">
      <video id="screen" controls playsinline preload="metadata" src="{source}">当前浏览器不支持视频播放。</video>
      <button id="cropView" data-toggle hidden><canvas id="cropFrame"></canvas><span id="cropAction">取景 · 暂停</span></button>
    </div>
    <div class="transport"><span><span id="version">原片</span>　<time id="position" style="color:white">00:00.000</time></span>
      <button data-back id="back" hidden>返回原片</button>
      <button data-whole>从头播放</button></div>
  </div>
  <div class="mode" aria-label="播放版本">
    <button data-mode="original" aria-pressed="true">原片</button>
    <button data-mode="trial" aria-pressed="false"{'' if has_trial else ' disabled'}>试剪</button>
  </div>
  <p id="message" role="status">{'原片模式，播放全部内容。' if has_trial else '本片未标记试剪区间。'}</p>
</aside><div class="review">
  <div class="tabs" aria-label="核对范围">
    <button data-tab="cuts" aria-pressed="{str(cut_first).lower()}">相邻切点 · {len(cuts)}</button>
    <button data-tab="clips" aria-pressed="{str(not cut_first).lower()}">逐镜台词 · {len(clips)}</button>
  </div>
  <p class="notice" style="margin-bottom:12px">镜头、切点与试剪均使用原片时码。候选单独计时。试剪按标记跳过区间或临时放大画面，供定位和粗看。原视频未修改，不能据此确认逐帧剪辑效果。</p>
  {f'<p class="notice" style="margin-bottom:12px">{_text(report["note"])}</p>' if report.get("note") else ''}
  {alternatives}{reframes}{edits}
  <section class="panel" data-panel="cuts"{'' if cut_first else ' hidden'}>
    <div class="section-head"><h2>切点复核</h2><small>逐处定位，慢放到区间末尾暂停</small></div>
    <nav class="index" aria-label="切点定位">{index}</nav>
    {joins or '<p class="muted">当前没有相邻切点。</p>'}
  </section>
  <section class="panel" data-panel="clips"{' hidden' if cut_first else ''}>
    <div class="section-head"><h2>逐镜核对</h2><small>自动转写仅供对照，请以原声为准</small></div>
    {shots or '<p class="muted">当前没有镜头记录。</p>'}
  </section>
</div></main></div><script>{_SCRIPT}</script></body></html>'''
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(page,encoding='utf-8')
    return output
