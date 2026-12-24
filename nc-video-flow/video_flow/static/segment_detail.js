// Registered media, candidate observations and shot details.

function renderFrameCandidates(p,s){
 const anchor=document.querySelector('#uncertain-art');if(!anchor)return;
 let panel=document.querySelector('#frame-candidates');const candidates=(p.frame_candidates||[]).filter(c=>c.segment_id===s.id);
 if(!candidates.length){if(panel)panel.remove();return}
 if(!panel){panel=document.createElement('section');panel.id='frame-candidates';panel.className='panel';panel.style.marginTop='20px';anchor.insertAdjacentElement('afterend',panel)}
 const signature=JSON.stringify([s.version,s.script_id,candidates]);if(panel.dataset.signature===signature)return;panel.dataset.signature=signature;
 panel.innerHTML='<div class="panel-title"><h2>首帧候选</h2></div><p class="muted">生成候选不代表已绑定或审查通过；重新读取时会核对文件，若图片无法显示请检查素材。</p><div class="media-grid">'+candidates.map(c=>{
  const shot=p.shots.find(x=>x.id===c.shot_id),old=(!c.current_binding&&c.version!==s.version)||c.script_id!==s.script_id;
  const url=`/api/projects/${encodeURIComponent(p.id)}/frame-candidates/${encodeURIComponent(c.plan_id)}/${encodeURIComponent(c.candidate_id)}/image`;
  const state=c.file_present===false?'候选文件缺失，需核对':c.file_present===null?'候选文件状态待核实':c.status==='approved'?'引擎记录已选候选，仍须核对绑定及审查':'已生成，待审查';
  return `<div class="asset"><a href="${e(url)}" target="_blank" rel="noopener"><img loading="lazy" src="${e(url)}" alt="首帧候选（未显示时文件可能已变化或不可读取）" style="max-width:100%;max-height:300px;object-fit:contain"></a><p>${e(shot?.engine_id||'镜头')} · ${old?'历史版本':'当前版本'} · ${e(c.candidate_id)}</p><p class="muted">${e(state)}</p></div>`;
 }).join('')+'</div>';
}
function observationImage(p,x){const url=`/api/projects/${encodeURIComponent(p.id)}/visual-observations/${encodeURIComponent(x.id)}/image`;return `<a href="${e(url)}" target="_blank" rel="noopener"><img loading="lazy" src="${e(url)}" alt="观察图片（未显示时可能已变化或不可读取）" style="max-width:100%;max-height:300px;object-fit:contain;border-radius:8px"></a>`}
function observationCheck(x){return `<p><button type="button" class="button secondary" data-check-observation="${e(x.id)}">核对当前素材</button> <span class="muted" data-check-result>尚未核对当前文件</span></p>`}
function observationChecks(x){
 const labels={shot_match:'首帧与镜头设定',anatomy_objects:'人物与道具',reference_match:'参考图一致性',scene_state:'场景与起始状态'};
 const statuses={ok:'未见明确问题',issue:'发现问题',unknown:'无法确定'};
 if(!Array.isArray(x.checks)||!x.checks.length)return '';
 return '<p><b>分项观察</b><br>'+x.checks.map(c=>`${e(labels[c.name]||c.name)} · ${c.status!=='ok'&&c.critical===false?'仅提示 · ':''}${e(statuses[c.status]||'无法确定')}　${e(c.evidence||'未提供依据')}`).join('<br>')+'</p>';
}
function wireObservationChecks(panel,p){panel.querySelectorAll('[data-check-observation]').forEach(button=>{button.onclick=async()=>{const label=button.parentElement.querySelector('[data-check-result]');button.disabled=true;label.textContent='正在核对…';try{const result=await api(`/api/projects/${encodeURIComponent(p.id)}/visual-observations/${encodeURIComponent(button.dataset.checkObservation)}/check`);const binding={matched:'观察图片与当前绑定首帧一致',different:'当前绑定的是另一张首帧',unavailable:'当前绑定首帧不可核实，可能尚未绑定',not_applicable:'参考图不涉及首帧绑定'}[result.binding_state]||'绑定状态未核实';label.textContent=!result.current_version?'历史版本，不能用于当前素材':!result.inputs_match?'图片、参考图或设定已变化或不可读取，需重新观察':`检查时文件与设定一致；${binding}；不代表审查通过`}catch(err){label.textContent='核对失败：'+err.message}finally{button.disabled=false}}})}
function observationContext(x){return x.context_state==='changed'?'设定已变化，需重新观察':x.context_state==='matched'?'设定快照一致，图片仍需核对':'设定状态待核对'}
function renderReferenceObservations(p){
 const entries=(p.visual_observations||[]).filter(x=>x.scope==='reference');
 const requests=(p.visual_requests||[]).filter(x=>x.request?.scope==='reference'&&x.request?.script_id===p.script_id&&['running','unknown','failed'].includes(x.state));
 const anchor=document.querySelector('.section-heading');if(!anchor||(!entries.length&&!requests.length))return;
 const panel=document.createElement('section');panel.className='panel';panel.style.marginBottom='20px';
 panel.innerHTML='<div class="panel-title"><h2>参考图观察</h2></div><p class="muted">候选观察，不代表图片已批准或接纳。</p>'+requests.map(x=>`<p>${e(x.request.candidate?.engine_asset_id||'参考图')} · 候选 ${e(x.request.candidate?.candidate_id||'—')} · ${x.state==='unknown'?'结果待核实，不会自动重复':x.state==='failed'?'观察失败：'+e(x.error):'观察进行中'}</p>`).join('')+entries.map(x=>`<details class="history-group"><summary>${e(x.candidate?.engine_asset_id||'参考图')} · 候选 ${e(x.candidate?.candidate_id||'—')} · ${x.script_id===p.script_id?'当前剧本':'历史剧本'} · ${e(observationContext(x))} · ${e(date(x.created))}</summary>${observationImage(p,x)}${observationCheck(x)}${observationChecks(x)}<p>${e(x.observations.join('\n'))}</p><p>无法确定：${e(x.uncertainties.join('\n')||'未记录')}</p></details>`).join('');
 wireObservationChecks(panel,p);
 anchor.insertAdjacentElement('beforebegin',panel);
}
function renderVisualObservations(p,s){
 const anchor=document.querySelector('#uncertain-art');if(!anchor)return;
 let panel=document.querySelector('#visual-observations');
 const entries=(p.visual_observations||[]).filter(x=>x.segment_id===s.id);
 const requests=(p.visual_requests||[]).filter(x=>x.request?.segment_id===s.id&&x.request?.version===s.version&&x.request?.script_id===s.script_id&&['running','unknown','failed'].includes(x.state));
 if(!entries.length&&!requests.length){if(panel)panel.remove();return}
 if(!panel){panel=document.createElement('section');panel.id='visual-observations';panel.className='panel';panel.style.marginTop='20px';anchor.insertAdjacentElement('afterend',panel)}
 const signature=JSON.stringify([s.version,s.script_id,entries,requests.map(x=>[x.id,x.state,x.error])]);
 if(panel.dataset.signature===signature)return;
 panel.dataset.signature=signature;
 const shotName=id=>{const shot=p.shots.find(x=>x.id===id);return shot?(shot.engine_id||'镜头 '+shot.position):'镜头'};
 panel.innerHTML='<div class="panel-title"><h2>首帧观察</h2></div><p class="muted">仅是图片观察记录，不代表质量审查通过；文件仍需核对。</p>'+
 requests.map(x=>`<p>${e(shotName(x.request.shot_id))}${x.request.candidate?' · 候选 '+e(x.request.candidate.candidate_id):' · 已绑定首帧'} · ${x.state==='unknown'?'结果待核实，不会自动重复':x.state==='failed'?'观察失败：'+e(x.error):'观察进行中'}</p>`).join('')+
 entries.map(x=>`<details class="history-group"><summary>${e(shotName(x.shot_id))} · ${x.candidate?'候选 '+e(x.candidate.candidate_id):'已绑定首帧'} · 段落版本 ${e(x.version)}${x.version!==s.version||x.script_id!==s.script_id?' · 历史版本':''} · ${e(observationContext(x))} · ${e(date(x.created))}</summary>${observationImage(p,x)}${observationCheck(x)}${observationChecks(x)}<p><b>观察</b><br>${e(x.observations.join('\n'))}</p><p><b>无法确定</b><br>${e(x.uncertainties.join('\n')||'未记录')}</p></details>`).join('');
 wireObservationChecks(panel,p);
}
function detailSignature(p,s){return JSON.stringify([s.version,s.script_id,s.paused,s.chapter,s.chapter_title,s.storyboard_review_stale,s.storyboard_review_reason,p.storyboard_content_signature,p.duration_mode,p.api_seconds,segmentDurationPlan(p,s),assetPresenceSignature(p,s.id),p.shots.filter(x=>x.segment_id===s.id),p.events.filter(x=>x.kind==='storyboard_write').map(x=>[x.id,x.state,x.updated])])}
function scriptExcerpt(text,title){if(!text)return '';const beat=(title||'').match(/B[0-9]+/);if(!beat)return '';const lines=text.split('\n');const start=lines.findIndex(x=>new RegExp('^#{1,3}\\s*'+beat[0]+'(?:\\s|$)').test(x));if(start<0)return '';let end=lines.findIndex((x,i)=>i>start&&/^#{1,3}\s*B[0-9]+(?:\s|$)/.test(x));return lines.slice(start,end<0?undefined:end).join('\n')}
function readableDialogue(dialogue,names={}){
 if(!Array.isArray(dialogue))return typeof dialogue==='string'?dialogue:'';
 return dialogue.map(line=>{
  if(typeof line==='string')return line;
  if(!line||typeof line!=='object')return '';
  const speaker=names[line.speaker]||line.speaker||'角色';
  const start=typeof line.at==='number'&&Number.isFinite(line.at)?line.at:null;
  const end=typeof line.until==='number'&&Number.isFinite(line.until)?line.until:null;
  const time=start===null?'':`（${start}${end===null?'':'–'+end} 秒）`;
  const text=typeof line.text==='string'?line.text:'';
  const translation=typeof line.zh==='string'&&line.zh&&line.zh!==text?'\n中文：'+line.zh:'';
  const source=line.delivery==='offscreen_in_scene'?' · 画外':'';
  const acting=line.delivery_notes?'\n语气 · '+line.delivery_notes:'';
  const cue=line.caption_reveal;
  const reveal=cue?.word&&Number.isFinite(cue.after)?`\n字幕 · 开口后 ${cue.after} 秒再显「${cue.word}」`:'';
  return `${speaker}${source}${time}：${text}${translation}${acting}${reveal}`;
 }).filter(Boolean).join('\n\n');
}
function cinemaFields(value){
 const c=value&&typeof value==='object'&&!Array.isArray(value)?value:{};
 return [['场景',c.scene],['人物调度',c.staging],['剧情变化',c.dramatic_change],['切镜动机（设计说明）',c.cut_motivation],['反应时间',c.reaction_time]];
}

function detailMedia(p,s,shot){
 return p.assets.filter(a=>(a.segment_id===s.id||(!a.segment_id&&a.kind==='reference'))&&(!a.shot_id||a.shot_id===shot?.id));
}
function detailMediaKey(s,assets){
 return JSON.stringify([s.version,s.script_id,s.stage,assets.map(a=>[a.id,a.state,a.review,a.issues,a.segment_version,a.script_id,a.current,a.current_reason,a.bound,a.usable,a.file_present,a.file_revision,a.take_info])]);
}
function detailShots(p,s){return p.shots.filter(x=>x.segment_id===s.id)}
function detailCurrent(p,s,a){
 return a.bound!==false&&currentSegmentAsset(p,s,a)&&(a.state==='原有绑定'||a.state==='selected'||(['image','video'].includes(a.kind)&&a.state==='candidate'));
}
function detailShotName(shot){return shot.engine_id||'镜头 '+String(shot.position||1).padStart(2,'0')}
function takeLabel(a){
 const info=a.take_info||{};
 const model=videoModelName(info.model)||'视频原片';
 return [model,info.resolution].filter(Boolean).join(' · ');
}
function takeControls(a,shot){
 const info=a.take_info;
 if(!info||!shot)return '';
 const pinned=a.state==='selected';
 return `<div class="take-actions">
    <button type="button" class="button ${pinned?'secondary':''}" data-pick-take="${e(a.id)}" aria-pressed="${pinned}" ${pinned?'disabled':''}>${pinned?'已选用':info.preferred?'固定用这条':'选用这条'}</button>
    <span class="muted" title="${e(info.id)}">${e(date(a.created))}</span></div>`;
}
async function pickTake(button){
 if(busy||button.disabled)return;
 const p=project,s=segment,root=view.querySelector('.sd-page'),id=root?.dataset.selected;
 const shot=p.shots.find(h=>h.id===id&&h.segment_id===s.id);
 if(!shot||!document.querySelector('#detail-update')?.hidden)return toast('镜头已变化，请先刷新详情');
 const aid=button.dataset.pickTake||null;
 const url='/api/projects/'+encodeURIComponent(p.id);
 busy=true;
 appliedRefreshSequence=++refreshSequence;
 const controls=[...root.querySelectorAll('[data-pick-take]:not(:disabled)')];
 controls.forEach(b=>b.disabled=true);
 pauseOtherMedia();
 const here=()=>project?.id===p.id&&root.isConnected;
 try{
  await api(url+'/shots/'+encodeURIComponent(id)+'/take',{asset_id:aid,version:s.version,previous:shot.chosen_asset||null});
  const latest=await api(url);
  if(!here())return;
  project=latest;
  openSegment(s.id,id,root.dataset.tab);
  toast((aid?'已选用这条原片':'已恢复自动选片')+'，下次剪片和预览生效');
 }catch(err){if(here())toast(err.message)}
 finally{busy=false;controls.forEach(b=>b.disabled=false)}
}
function assetCard(a,shots,allowRetake=false,visible=false){
 const shot=shots.find(x=>x.id===a.shot_id);
 const label=shot?detailShotName(shot):(a.segment_id?'段落共用素材':'全剧参考图');
 const check={uninspected:'待检查',pass:'已通过',fail:'未通过'}[a.review]||a.review||'待检查';
 const picture=a.kind==='image'||a.kind==='reference';
 const type=a.kind==='reference'?'参考图':picture?(a.bound===false?'未绑定图片':'首帧'):takeLabel(a);
 const url=e(assetURL(a));
 const open=picture?'打开原图':'单独播放';
 const media=!assetAvailable(a)?`<span class="sd-placeholder">${icon(picture?'image':'video',26)}${a.file_present===false?'文件缺失':'文件状态待核实'}</span>`:
  picture?`<a href="${url}" target="_blank" rel="noopener" title="打开原图"><img loading="lazy" src="${url}" alt="${e(label+' '+type)}"></a>`:
  `<video controls playsinline preload="${visible?'metadata':'none'}" src="${url}" aria-label="${e(label+' '+type)}"></video>`;
 return `<article class="sd-asset${a.take_info?.preferred?' take-current':''}" data-kind="${e(a.kind)}">
  <div class="sd-asset-top">${icon(picture?'image':'video',16)} <b>${e(type)}</b>${assetAvailable(a)?`<a class="text-btn" href="${url}" target="_blank" rel="noopener" aria-label="${e(label+' '+open)}">${open} ${icon('arrow-right',13)}</a>`:''}</div>
  <div class="sd-screen">${media}</div>
  <div class="sd-asset-foot"><span>${a.take_info?.preferred?(a.state==='selected'?'手动选用':'自动选用'):e(statusLabel(a.state))+' · 文件登记'}</span><span class="sd-verdict" data-verdict="${e(a.review)}">${e(check)}</span></div>
  ${a.take_info?takeControls(a,shot):a.current_reason?'<p class="muted">'+e(a.current_reason)+' · 来源版本 '+e(a.segment_version??'待核实')+'</p>':''}
  ${a.issues?'<details><summary>素材问题</summary><p>'+e(a.issues)+'</p></details>':''}
  ${allowRetake&&a.kind==='video'&&shot&&a.file_present!==false?'<button type="button" class="button secondary" data-retake="'+e(a.id)+'">查看本镜重做方案</button>':''}
 </article>`;
}

function mediaGroups(assets,shots,p,s,visible=true){
 const canRetake=!s.paused&&!p.single_run&&!p.legacy&&s.stage==='视频';
 const shared=assets.filter(a=>!a.shot_id);
 const gallery=(items,can=false,current=false)=>`<div class="sd-assets" data-aspect="${e(p.aspect)}">${items.map(a=>assetCard(a,shots,can,visible&&current)).join('')}</div>`;
 const body=shots.map(shot=>{
  const items=assets.filter(a=>a.shot_id===shot.id);
  const primary=items.filter(a=>detailCurrent(p,s,a));
  const history=items.filter(a=>!primary.includes(a));
  const order=a=>a.kind==='image'?0:1;
  const videos=primary.filter(a=>a.kind==='video');
  const choices=videos.filter(a=>a.take_info);
  if(choices.length||shot.chosen_asset){
   const stills=primary.filter(a=>a.kind!=='video');
   const separate=videos.length>1;
   const selected=choices.find(a=>a.take_info.preferred);
   return `<div class="take-bar"><strong>选片 · ${choices.length} 条可用</strong>
    ${shot.chosen_asset?'<button type="button" class="text-btn" data-pick-take="">恢复自动</button>':''}</div>
    <p class="take-note">${!selected&&shot.chosen_asset?'已选原片不可用，请换一条或恢复自动。':!selected?'有多条原片，请选一条。':''}用于下次预览、剪片和接镜。保留所有原片，不会重拍或扣费。</p>
    ${gallery(separate?videos:primary.sort((a,b)=>order(a)-order(b)),canRetake,true)}
    ${separate&&stills.length?`<details class="sd-fold"><summary>查看本镜首帧</summary>${gallery(stills)}</details>`:''}
    ${history.length?`<details class="sd-fold"><summary>历史候选与参考图（${history.length}）</summary>${gallery(history,canRetake)}</details>`:''}`;
  }
  return `${primary.length?gallery(primary.sort((a,b)=>order(a)-order(b)),canRetake,true):'<div class="sd-empty">'+icon('image',26)+'<b>尚无当前素材</b><span>本镜绑定的首帧和原片会显示在这里</span></div>'}
   ${history.length?`<details class="sd-fold"><summary>历史候选与参考图（${history.length}）</summary>${gallery(history,canRetake)}</details>`:''}`;
 }).join('');
 return body+(shared.length?`<details class="sd-fold"><summary>共用素材与参考图（${shared.length}）</summary>${gallery(shared)}</details>`:(!shots.length?'<div class="sd-empty">分镜登记后可按镜头查看素材</div>':''));
}

function segmentWarning(s){
 if(segmentRepair(s))return {summary:'上次未通过原因',style:'history-group',open:false};
 return {summary:s.status==='blocked'?'本段受阻，查看原因':'查看本段待核对事项',style:'sd-issue',open:s.status==='blocked'&&!s.cut_ready};
}
function segmentHeaderHTML(p,s){
 const warning=segmentWarning(s);
 const siblings=[...p.segments].sort((a,b)=>a.position-b.position),i=siblings.findIndex(x=>x.id===s.id);
 const plan=segmentDurationPlan(p,s);
 const jump=(item,title,arrow)=>`<button class="button secondary" type="button" title="${title}" aria-label="${title}" ${item?'data-segment-go="'+e(item.id)+'"':'disabled'}>${icon(arrow,16)}</button>`;
 return `<div class="sd-nav">
   <button class="back" id="backproj">${icon('arrow-left',16)} 返回项目</button>
   ${siblings.length>1?`<div>${jump(siblings[i-1],'上一段','chevron-left')}<span>${i+1} / ${siblings.length} 段</span>${jump(siblings[i+1],'下一段','chevron-right')}</div>`:''}
   <span id="detail-rollback">${rollbackControl(p,s,true)}</span>
  </div>
  <div class="sd-title">
   ${hasChapters(p)?`<div class="sd-chapter">${e(chapterLabel(s))}</div>`:''}
   <div class="sd-meta">段落 ${e(String(s.position).padStart(2,'0'))}<span>${e(segmentTime(p,s))}</span>${plan?`<span>${e(planTiming(plan))}</span>`:''}<span id="segment-version">版本 ${e(s.version)}</span></div>
   <h1>${e(s.title)}</h1>
  </div>
  <div class="sd-status" role="status"><span id="segment-stage">${e(s.stage)} · ${e(segmentStatus(p,s))}</span>
   <span id="segment-work" ${segmentWork(p,s)?'':'hidden'}>${e(segmentWork(p,s,Infinity))}</span>
   <div id="detail-controls">${segmentControls(p,s)}</div></div>
  ${cutBar(p)}
  <p class="muted" id="rollback-limit" ${rollbackReason(p)?'':'hidden'}>${e(rollbackReason(p))}</p>
  <p class="issue" id="segment-old-work" ${oldVersionWork(p,s)?'':'hidden'}>${e(oldVersionWork(p,s))}</p>
  <details class="${warning.style}" id="segment-warning" ${s.issue?'':'hidden'} ${warning.open?'open':''}>
   <summary>${warning.summary}</summary><div id="segment-issue">${e(s.issue)}</div>
  </details>
  <button id="detail-update" class="button secondary" data-failures="${e(videoJobSignature(p,s.id))}" data-script="${e(JSON.stringify([s.script_id,p.segment_scripts?.[s.id]??null]))}" data-detail="${e(detailSignature(p,s))}" hidden>段落内容已更新，点击刷新详情</button>`;
}

function failedVideoJobsHTML(p,s,shots){
 const failed=p.single_run?[]:p.jobs.filter(j=>j.segment_id===s.id&&j.state==='failed'&&['video','video_retake'].includes(j.kind));
 if(!failed.length)return '';
 const current=failed.filter(j=>!supersededFailure(p,j));
 return `<details class="sd-issue" ${current.length?'open':''}><summary>${current.length?'失败的任务 · '+current.length:'历史失败记录 · '+failed.length}</summary>${failed.map(j=>`<div class="shot">
  <span>${e(shots.find(x=>x.id===j.shot_id)?.engine_id||'镜头')} · ${e(j.detail)}
  ${supersededFailure(p,j)?' · 历史失败，不可直接重试':''}</span>
  ${p.legacy||s.paused||supersededFailure(p,j)?'':`<button class="button secondary" data-retry="${e(j.id)}">重试</button>`}</div>`).join('')}</details>`;
}

function shotReviewHTML(p,shot){
 const review=shotReview(p,shot);
 return review?badge('本版剪辑 · '+review.label,review.tone):'';
}
function activeShotStatus(p,shot){
 const scheduled=scheduledVideoShot(p,shot),status=shotStatus(p,shot);
 if(scheduled&&scheduled.state!=='done'){
  const reason=scheduled.reason;
  if(!reason||status!==videoShotLabel(scheduled))return e(status);
  return e(reason.startsWith(status)?reason:status+' · '+reason);
 }
 const verdict=shotReviewHTML(p,shot);
 return verdict+e(verdict&&status.startsWith('视频已生成')?'':status);
}
function shotChoice(shot,summary){
 return [detailShotName(shot),shot.title,summary.label].filter(Boolean).join(' · ');
}
function shotsHTML(p,s,shots,active){
 const index=shots.indexOf(active);
 const summaries=shots.map(shot=>shotSummary(p,shot));
 const move=(direction,title,shot)=>`<button type="button" data-step="${direction}" title="${title}" aria-label="${title}" ${shot?'':'disabled'}>${icon('chevron-'+direction,17)}</button>`;
 return `<div class="panel sd-shots">
  <div class="panel-title"><h2>镜头与状态</h2>
   ${shots.length?`<div class="sd-stepper">
    ${move('left','上一镜',shots[index-1])}
    <span class="muted">${index+1} / ${shots.length}</span>
    <select aria-label="选择镜头" id="shot-choice">${shots.map((shot,i)=>`<option value="${e(shot.id)}" ${i===index?'selected':''}>${e(shotChoice(shot,summaries[i]))}</option>`).join('')}</select>
    ${move('right','下一镜',shots[index+1])}
   </div>`:''}
  </div>
  <div class="sd-shot-list">${shots.length?shots.map((x,i)=>{
   const image=p.assets.find(a=>a.shot_id===x.id&&a.kind==='image'&&a.usable!==false&&detailCurrent(p,s,a)&&assetAvailable(a));
   return `<button type="button" data-shot="${e(x.id)}" aria-pressed="${x.id===active?.id}">
    <span class="sd-thumb">${image?`<img loading="lazy" src="${e(assetURL(image,p.id))}" alt="">`:icon('image',18)}</span>
    <span class="sd-shot-label"><b>${e(detailShotName(x))}</b><span>${e(x.title)}</span><small class="shot-state" data-tone="${e(summaries[i].tone)}">${e(summaries[i].label)}</small></span>
   </button>`}).join(''):'<p class="muted">'+(segmentDurationPlan(p,s)?'已规划时长，尚未登记原片分镜':s.paper_shots?.length?'待登记原片计划':'尚无镜头')+'</p>'}</div></div>`;
}

function segmentScriptHTML(p,s){
 const scripts=p.scripts.find(x=>x.id===s.script_id);
 const registered=p.segment_scripts?.[s.id]||'';
 const invalidated=Object.prototype.hasOwnProperty.call(p.segment_scripts||{},s.id)&&!registered;
 const matched=registered||invalidated?'':scriptExcerpt(scripts?.content,s.title);
 return `<section class="panel"><div class="panel-title"><h2>本段剧本原文</h2></div>
  <p class="muted">${registered?'已绑定该段剧本版本':invalidated?'段落时间或顺序已变，原文范围待重新核对':matched?'按章节编号匹配，待核对':'尚未登记本段原文'}</p>
  ${scriptText(registered||matched||'可在镜头详情查看已登记的对白和分镜。')}${scripts?.content?`<details class="sd-fold"><summary>查看该版本完整剧本</summary>
  ${scriptText(scripts.content)}</details>`:''}</section>`;
}

// Reused footage can come from a previous segment version. Surface that
// version's observations separately, without inferring approval for this edit.
function footageVersions(p,s,shot){
 if(!shot)return [];
 return [...new Set((p.assets||[]).filter(a=>a.kind==='video'&&a.segment_id===s.id&&a.shot_id===shot.id&&
  a.script_id===s.script_id&&a.segment_version!=null&&a.segment_version!==s.version&&
  a.usable!==false&&assetAvailable(a)&&detailCurrent(p,s,a)).map(a=>a.segment_version))];
}
function detailReviewKey(p,s,shot){
 return JSON.stringify([s.version,s.script_id,footageVersions(p,s,shot),(p.reviews||[]).filter(r=>r.segment_id===s.id&&(!r.shot_id||r.shot_id===shot?.id)).map(r=>r.id)]);
}
function reviewEvidence(text){
 const prefix=/^[^。\n]{0,300}SHA256\s+[a-f0-9]{64}。[ \t]*/i.exec(text||'');
 if(!prefix)return `<p>${e(text||'无说明')}</p>`;
 return `<p>${e(text.slice(prefix[0].length))}</p><details class="review-source"><summary>查看素材编号和校验值</summary>${e(prefix[0])}</details>`;
}
function detailReviews(p,s,shot){
 const versions=footageVersions(p,s,shot);
 const rows=(p.reviews||[]).filter(r=>r.segment_id===s.id&&(!r.shot_id||r.shot_id===shot?.id));
 const current=[],source=[],history=[];
 for(const row of rows){
  if(row.script_id===s.script_id&&row.segment_version===s.version)current.push(row);
  else if(row.stage==='视频'&&row.script_id===s.script_id&&versions.includes(row.segment_version))source.push(row);
  else history.push(row);
 }
 const item=(r,open=false)=>`<details class="sd-review" ${open?'open':''}>
  <summary><span>${e(r.stage)} · ${r.shot_id?e(detailShotName(shot)):'整段'}<small>版本 ${e(r.segment_version)} · ${e(date(r.created))}</small></span>
  <span data-verdict="${e(r.verdict)}">${e(({pass:'通过',fail:'未通过',uninspected:'待检查'})[r.verdict]||r.verdict)}</span></summary>
  ${reviewEvidence(r.evidence)}${r.video_sample_evidence?'<small>记录时已核对抽样来源</small>':r.visual_evidence?'<small>已记录附图凭据</small>':''}</details>`;
 const group=list=>list.sort((a,b)=>Number(!a.shot_id)-Number(!b.shot_id)).map((r,i)=>item(r,i===0&&r.stage==='视频'&&r.verdict!=='pass')).join('');
 return (current.length?group(current):'')+
  (source.length?`<p class="source-heading">本段版本 ${e(s.version)} 沿用了旧版原片，以下为原片来源版本的审查记录。</p>${group(source)}`:'')+
  (!current.length&&!source.length?'<p class="sd-empty">本段当前版本暂无独立审查记录</p>':'')+
  (history.length?`<details class="sd-fold"><summary>历史审查（${history.length}）</summary>${history.map(r=>item(r)).join('')}</details>`:'');
}

function paperShotsHTML(s){
 const shots=s.paper_shots;
 if(!Array.isArray(shots)||!shots.length)return '';
 let cursor=s.start;
 const rows=shots.map((shot,i)=>{
  const start=cursor;
  cursor+=shot.seconds;
  const sound=shot.sound||{},music=sound.music_cue;
  const acting=Array.isArray(shot.performance)?shot.performance.map(a=>[a?.trigger,a?.behavior].filter(Boolean).join(' → ')):[];
  const score=Number.isFinite(music?.at)?`入乐 · 本镜第 ${music.at} 秒，持续 ${music.duration} 秒`:'';
  const setup=[shot.setup?.framing,shot.visual,shot.camera,shot.action,readableDialogue(shot.dialogue),
   ...acting.filter(v=>v!==shot.action),[sound.ambience,sound.foreground,sound.bridge].filter(Boolean).join(' · '),
   sound.music&&'配乐意图 · '+sound.music,score].filter(Boolean).map(v=>e(v).replaceAll('\n','<br>')+'<br>').join('');
  return `<div><dt>镜 ${i+1}<br>${e(cutSeconds(shot.seconds))} 秒</dt>
    <dd><small class="muted">预剪 ${e(cutSeconds(start))}–${e(cutSeconds(cursor))} 秒</small><br>${setup}<span class="muted">剪点 · ${e(shot.cut)}</span></dd></div>`;
 }).join('');
 const direction=s.direction?'<div><dt>导演意图</dt><dd>'+e(s.direction)+'</dd></div>':'';
 return `<div class="panel-title"><h2>本段纸面分镜</h2></div><dl class="sd-fields">${direction}${rows}</dl>`;
}
function shotCutText(p,d){
 const dynamic=p.duration_mode==='dynamic';
 const start=dynamic?d.edit?.in:d.edit?.in??0,end=dynamic?d.edit?.out:d.edit?.out??(start===0?d.seconds:null);
 const valid=dynamic?Number.isInteger(d.seconds)&&d.seconds>=3&&d.seconds<=p.api_seconds:d.seconds===p.api_seconds;
 if(!valid||!Number.isFinite(start)||!Number.isFinite(end)||start<0||start>=end||end>d.seconds)
  return '原片时长或剪点待核对';
 const handles=dynamic?` · 片头余量 ${cutSeconds(start)} 秒 · 片尾余量 ${cutSeconds(d.seconds-end)} 秒`:'';
 return `原片 ${d.seconds} 秒 · 预剪 ${cutSeconds(start)}–${cutSeconds(end)} 秒 · 剪入 ${cutSeconds(end-start)} 秒${handles}`;
}
async function loadDetailShot(p,shot){
 const body=document.querySelector('#sd-plan');
 if(!body||body.dataset.loaded||!shot)return;
 body.dataset.loaded='loading';
 body.innerHTML='<p class="muted">正在读取分镜…</p>';
 try{
  const d=await api(`/api/projects/${encodeURIComponent(p.id)}/shots/${encodeURIComponent(shot.id)}`);
  const fields=[['对白',readableDialogue(d.dialogue,d.speaker_names)],[d.frame_prompt?'首帧起幅':'画面',d.frame_prompt||d.visual],['动作',d.action],['镜头',d.camera],['起始状态',d.start_state],['结束状态',d.end_state],...cinemaFields(d.cinema)];
  if(Array.isArray(d.performance)){
   const acting=d.performance.map(a=>[d.speaker_names?.[a.character]||a.character,a.intent,a.trigger,a.behavior].filter(Boolean).join(' · ')).join('\n');
   fields.splice(1,0,['表演',acting]);
   fields.push(['运镜动机',d.cinema?.camera_motivation],['环境底声',d.sound?.ambience],['前景声',d.sound?.foreground],['留静',d.sound?.silence],['声音衔接',d.sound?.bridge],['配乐意图',d.sound?.music]);
  }
  const cue=d.sound?.music_cue;
  if(Number.isFinite(cue?.duration))fields.push(['计划入乐',`剪入后 ${cue.at??0} 秒开始，持续 ${cue.duration} 秒。淡入 ${cue.fade_in??0} 秒，淡出 ${cue.fade_out??0} 秒`]);
  if(p.api_seconds)fields.unshift(['镜头时长',shotCutText(p,d)]);
  const text=v=>e(typeof v==='string'?v:JSON.stringify(v,null,2));
  const summary=fields.filter(x=>x[1]&&(!Array.isArray(x[1])||x[1].length)).map(([k,v])=>`<div><dt>${e(k)}</dt><dd>${text(v)}</dd></div>`).join('');
  const prompt=d.prompt?`<details class="sd-fold"><summary>查看完整生成提示词</summary><p>${text(d.prompt)}</p></details>`:'';
  body.innerHTML=(summary?'<dl class="sd-fields">'+summary+'</dl>':'')+prompt||'暂无详细分镜';
  body.dataset.loaded='1';
 }catch(err){body.textContent=err.message;delete body.dataset.loaded}
}

function refreshSegment(p,id){
 const s=p.segments.find(x=>x.id===id);
 if(!s){pauseOtherMedia();segment=null;setProjectAddress(p.id,true,projectTab);renderProject();return}
 segment=s;
 const shots=detailShots(p,s);
 const stage=document.querySelector('#segment-stage'),version=document.querySelector('#segment-version'),issue=document.querySelector('#segment-issue');
 if(stage)stage.textContent=s.stage+' · '+segmentStatus(p,s);
 const controls=document.querySelector('#detail-controls');
 refreshCutBar(p);
 if(controls){
  const html=segmentControls(p,s);
  if(controls.dataset.html!==html){
   controls.innerHTML=html;controls.dataset.html=html;wireSegmentControls(controls);
  }
 }
 if(version)version.textContent='版本 '+s.version;
 const warning=document.querySelector('#segment-warning');
 if(warning){
  const next=segmentWarning(s),summary=warning.querySelector('summary');
  warning.hidden=!s.issue;
  if(summary.textContent!==next.summary||issue?.textContent!==s.issue)warning.open=next.open;
  warning.className=next.style;
  summary.textContent=next.summary;
 }
 if(issue)issue.textContent=s.issue||'';
 renderUncertainArt(p,s);renderSegmentCodexProgress(p,s);renderFrameCandidates(p,s);renderVisualObservations(p,s);
 const work=document.querySelector('#segment-work');if(work){work.textContent=segmentWork(p,s,Infinity);work.hidden=!work.textContent}
 const oldWork=document.querySelector('#segment-old-work');if(oldWork){oldWork.textContent=oldVersionWork(p,s);oldWork.hidden=!oldWork.textContent}
 const choice=document.querySelector('#shot-choice');
 document.querySelectorAll('[data-shot]').forEach((el,i)=>{
  const shot=shots.find(x=>x.id===el.dataset.shot),label=el.querySelector('.shot-state');
  if(!shot||!label)return;
  const state=shotSummary(p,shot);
  label.textContent=state.label;label.dataset.tone=state.tone||'';
  const option=choice?.options?.[i];
  if(option&&option.textContent!==shotChoice(shot,state))option.textContent=shotChoice(shot,state);
 });
 const notice=document.querySelector('#detail-update'),shown=[...document.querySelectorAll('[data-shot]')].map(el=>el.dataset.shot);
 const root=document.querySelector('.sd-page'),selected=shots.find(x=>x.id===root?.dataset.selected);
 if(notice){
  notice.hidden=shots.length===shown.length&&shots.every((x,i)=>x.id===shown[i])&&notice.dataset.failures===videoJobSignature(p,id)&&notice.dataset.script===JSON.stringify([s.script_id,p.segment_scripts?.[id]??null])&&notice.dataset.detail===detailSignature(p,s);
  notice.onclick=()=>openSegment(id,selected?.id,root.dataset.tab);
  if(!notice.hidden)document.querySelectorAll('[data-retry],[data-retake]').forEach(button=>{button.disabled=true;button.title='任务状态已变化，请先刷新详情'});
 }
 const control=document.querySelector('#detail-rollback'),limit=document.querySelector('#rollback-limit');
 if(limit){limit.textContent=rollbackReason(p);limit.hidden=!limit.textContent}
 if(control){
  // Never submit against refreshed data while older shot details are visible.
  control.hidden=!!notice&&!notice.hidden;
  const key=JSON.stringify([s.stage,rollbackReason(p)]);
  if(control.dataset.key!==key){control.innerHTML=rollbackControl(p,s,true);control.dataset.key=key}
 }
 if(!root)return;
 const active=document.querySelector('#sd-active-status');
 if(active&&selected)active.innerHTML=activeShotStatus(p,selected);
 const assets=detailMedia(p,s,selected);
 const media=document.querySelector('#segment-media'),key=detailMediaKey(s,assets);
 if(media&&media.dataset.signature!==key&&!Array.from(media.querySelectorAll('video')).some(v=>!v.paused&&!v.ended)){
  media.innerHTML=mediaGroups(assets,selected?[selected]:[],p,s,!media.hidden);
  media.dataset.signature=key;
  if(notice&&!notice.hidden)media.querySelectorAll('[data-retake]').forEach(b=>b.disabled=true);
 }
 const records=document.querySelector('#sd-reviews');
 if(records){
  const reviewKey=detailReviewKey(p,s,selected);
  if(records.dataset.signature!==reviewKey){records.innerHTML=detailReviews(p,s,selected);records.dataset.signature=reviewKey}
 }
}

function wireSegmentDetails(p,s){
 wireSegmentControls(view);
 refreshCutBar(p);
 document.querySelector('#backproj').onclick=()=>returnToProject(p.id);
 const root=document.querySelector('.sd-page');
 document.querySelectorAll('[data-segment-go]').forEach(b=>b.onclick=()=>openSegment(b.dataset.segmentGo));
 const choice=document.querySelector('#shot-choice');
 function switchShot(id,focus){
  if(!id||root.dataset.selected===id)return;
  openSegment(s.id,id,root.dataset.tab);
  const target=view.querySelector(focus);
  if(target&&!target.disabled)target.focus({preventScroll:true});
  else{
   const fallback=view.querySelector('#shot-choice');
   const visible=fallback?.getClientRects().length?fallback:view.querySelector('[data-shot][aria-pressed=true]');
   visible?.focus({preventScroll:true});
  }
  const viewer=view.querySelector('#sd-viewer');
  if(viewer?.getBoundingClientRect().top<0)viewer.scrollIntoView({block:'start'});
 }
 function step(direction,focus){
  const option=choice.options[choice.selectedIndex+(direction==='left'?-1:1)];
  if(option)switchShot(option.value,focus);
 }
 if(choice)choice.onchange=()=>switchShot(choice.value,'#shot-choice');
 document.querySelectorAll('[data-step]').forEach(button=>{
  button.onclick=()=>step(button.dataset.step,`[data-step="${button.dataset.step}"]`);
 });
 document.querySelectorAll('[data-shot]').forEach(button=>{
  const selected='[data-shot][aria-pressed="true"]';
  button.onclick=()=>switchShot(button.dataset.shot,selected);
  button.onkeydown=event=>{
   if(event.altKey||event.metaKey||event.ctrlKey||event.shiftKey)return;
   const direction={ArrowUp:'left',ArrowDown:'right'}[event.key];
   if(direction){event.preventDefault();step(direction,selected)}
  };
 });
 document.querySelectorAll('[data-sd-tab]').forEach(b=>b.onclick=()=>{
  const tab=b.dataset.sdTab;
  if(tab===root.dataset.tab)return;
  b.scrollIntoView({block:'nearest',inline:'nearest'});
  pauseOtherMedia();
  latestRetryPlan++;
  root.dataset.tab=tab;
  setSegmentAddress(p.id,s.id,root.dataset.selected,tab,true);
  document.querySelectorAll('[data-sd-tab]').forEach(btn=>btn.setAttribute('aria-pressed',String(btn===b)));
  document.querySelectorAll('[data-sd-view]').forEach(panel=>panel.hidden=panel.dataset.sdView!==tab);
  document.querySelector('#sd-viewer').hidden=!['media','plan','reviews'].includes(tab);
  if(tab==='plan')loadDetailShot(project,project.shots.find(x=>x.id===root.dataset.selected));
  if(tab==='media')root.querySelectorAll('#segment-media > .sd-assets video').forEach(video=>video.preload='metadata');
 });
 document.querySelectorAll('[data-retry]').forEach(b=>b.onclick=()=>retryJob(b.dataset.retry));
 const media=document.querySelector('#segment-media');
 media?.addEventListener('toggle',event=>{
  if(!event.target.open)event.target.querySelectorAll('video').forEach(video=>video.pause());
 },true);
 media?.addEventListener('click',event=>{
  const pick=event.target.closest('[data-pick-take]');
  if(pick)return pickTake(pick);
  const button=event.target.closest('[data-retake]');
  if(button&&!button.disabled&&document.querySelector('#detail-update')?.hidden)retryJob(button.dataset.retake,true);
 });
 document.querySelector('#detail-rollback').onchange=chooseRollback;
}

function locationIsSegment(){
 return typeof location!=='undefined'&&location.hash.includes('/segment/');
}
function openSegment(id,preferredShot=null,tab='media'){
 // An outstanding retry plan belongs to the previous shot, even within the same segment.
 latestRetryPlan++;
 pauseOtherMedia();
 segment=project.segments.find(x=>x.id===id);
 if(!segment)return;
 const p=project,s=segment;
 const shots=detailShots(p,s);
 const selected=shots.find(x=>x.id===preferredShot)||shots[0];
 const assets=detailMedia(p,s,selected);
 const order=[['media','图片与视频'],['plan','分镜与对白'],['reviews','审查记录'],['script','本段剧本'],['observations','首帧观察'],['activity','工作记录']];
 const paper=paperShotsHTML(s),plan=segmentDurationPlan(p,s);
 const timing=plan?`<div class="sd-timing"><h2>本段原片计划</h2>${planRowsHTML(p,plan)}</div>`:'';
 if(!selected&&['media','plan'].includes(tab)&&!assets.length)tab=paper||timing?'plan':'script';
 const group=['media','plan','reviews'].includes(tab);
 const reviews=detailReviews(p,s,selected);
 const prev=view.querySelector?.('.sd-page'),same=prev?.dataset?.segment===s.id;
 const top=prev?.querySelector('.sd-shot-list')?.scrollTop;
 setSegmentAddress(p.id,s.id,selected?.id,tab,same||locationIsSegment());
 crumb.innerHTML=`<button id="crumb-project">${e(p.name)}</button> ${icon('chevron-right',14)} 段落 ${e(s.position)}`;
 document.querySelector('#crumb-project').onclick=()=>returnToProject(p.id);
 view.innerHTML=`<div class="sd-page" data-tab="${e(tab)}" data-segment="${e(s.id)}" data-selected="${e(selected?.id)}">
  ${segmentHeaderHTML(p,s)}${failedVideoJobsHTML(p,s,shots)}
  <div class="sd-tabs" role="group" aria-label="段落详情">${order.map(([key,text])=>`<button type="button" data-sd-tab="${key}" aria-pressed="${tab===key}">${text}</button>`).join('')}</div>
  <div id="sd-viewer" ${group?'':'hidden'}>
   ${shotsHTML(p,s,shots,selected)}
   <section class="panel sd-viewer-main">
    ${selected?`<div class="sd-current" aria-live="polite"><b>${e(detailShotName(selected))}</b><strong>${e(selected.title)}</strong></div>
       <p class="muted" id="sd-active-status">${activeShotStatus(p,selected)}</p>`:''}
    <div id="segment-media" data-sd-view="media" data-signature="${e(detailMediaKey(s,assets))}" ${tab==='media'?'':'hidden'}>${mediaGroups(assets,selected?[selected]:[],p,s,tab==='media')}</div>
    <div id="sd-plan" data-sd-view="plan" ${tab==='plan'?'':'hidden'}>${selected?'':(timing+paper)||'尚无镜头'}</div>
    ${selected&&timing?`<details data-sd-view="plan" class="sd-fold" ${tab==='plan'?'':'hidden'}><summary>查看本段全部原片时长及余量</summary>${timing}</details>`:''}
    ${selected&&paper?`<details data-sd-view="plan" class="sd-fold" ${tab==='plan'?'':'hidden'}><summary>查看本段纸面分镜和剪点</summary>${paper}</details>`:''}
    <div id="sd-reviews" data-sd-view="reviews" data-signature="${e(detailReviewKey(p,s,selected))}" ${tab==='reviews'?'':'hidden'}>${reviews}</div>
   </section>
  </div>
  <div data-sd-view="script" ${tab==='script'?'':'hidden'}>${segmentScriptHTML(p,s)}</div>
  <div data-sd-view="observations" ${tab==='observations'?'':'hidden'}>
   <section class="panel" id="uncertain-art" hidden></section><p class="sd-none">尚无首帧候选或观察记录</p>
  </div>
  <div data-sd-view="activity" ${tab==='activity'?'':'hidden'}>
   <section class="panel" id="segment-codex-progress" hidden></section><p class="sd-none">该版本暂未登记制作记录</p>
  </div>
 </div>`;
 renderUncertainArt(p,s);
 renderSegmentCodexProgress(p,s);
 renderFrameCandidates(p,s);
 renderVisualObservations(p,s);
 wireSegmentDetails(p,s);
 if(tab==='plan')loadDetailShot(p,selected);
 const list=view.querySelector?.('.sd-shot-list');
 if(same&&list){
  list.scrollTop=top||0;
 }else if(!same)globalThis.scrollTo?.(0,0);
 // Keep the active shot visible in long desktop lists.
 for(const el of view.querySelectorAll('.sd-shot-list [aria-pressed=true]')){
  const track=el.parentElement;
  if(track.scrollHeight>track.clientHeight){
   const box=el.getBoundingClientRect(),area=track.getBoundingClientRect();
   track.scrollTop+=Math.min(box.top-area.top,0)+Math.max(box.bottom-area.bottom,0);
  }
 }
}
