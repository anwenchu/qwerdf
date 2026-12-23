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
 return '<p><b>分项观察</b><br>'+x.checks.map(c=>`${e(labels[c.name]||c.name)} · ${e(statuses[c.status]||'无法确定')}：${e(c.evidence||'未提供依据')}`).join('<br>')+'</p>';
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
function detailSignature(p,s){return JSON.stringify([s.version,s.script_id,s.storyboard_review_stale,s.storyboard_review_reason,p.storyboard_content_signature,assetPresenceSignature(p,s.id),p.shots.filter(x=>x.segment_id===s.id),p.events.filter(x=>x.kind==='storyboard_write').map(x=>[x.id,x.state,x.updated])])}
function refreshSegment(p,id){
 const s=p.segments.find(x=>x.id===id);if(!s)return;
 segment=s;const shots=p.shots.filter(x=>x.segment_id===id),assets=p.assets.filter(x=>x.segment_id===id||(!x.segment_id&&x.kind==='reference'));
 const stage=document.querySelector('#segment-stage'),version=document.querySelector('#segment-version'),issue=document.querySelector('#segment-issue');
 if(stage)stage.textContent=s.stage+' · '+segmentStatus(p,s);if(version)version.textContent='版本 '+s.version;
 if(issue){issue.textContent=s.issue||'';issue.hidden=!s.issue}
 renderUncertainArt(p,s);renderSegmentCodexProgress(p,s);renderFrameCandidates(p,s);renderVisualObservations(p,s);
 const work=document.querySelector('#segment-work');if(work){work.textContent=segmentWork(p,s,Infinity);work.hidden=!work.textContent}
 const oldWork=document.querySelector('#segment-old-work');if(oldWork){oldWork.textContent=oldVersionWork(p,s);oldWork.hidden=!oldWork.textContent}
 document.querySelectorAll('[data-shot]').forEach(el=>{const shot=shots.find(x=>x.id===el.dataset.shot),label=el.querySelector('.shot-state');if(shot&&label)label.textContent=shotStatus(p,shot)});
 const notice=document.querySelector('#detail-update'),shown=[...document.querySelectorAll('[data-shot]')].map(el=>el.dataset.shot);
 if(notice){
  notice.hidden=shots.length===shown.length&&shots.every((x,i)=>x.id===shown[i])&&notice.dataset.failures===videoJobSignature(p,id)&&notice.dataset.script===JSON.stringify([s.script_id,p.segment_scripts?.[id]??null])&&notice.dataset.detail===detailSignature(p,s);notice.onclick=()=>openSegment(id);
  if(!notice.hidden)document.querySelectorAll('[data-retry],[data-retake]').forEach(button=>{button.disabled=true;button.title='任务状态已变化，请先刷新详情'});
 }
 const media=document.querySelector('#segment-media');
 if(media){const signature=JSON.stringify([s.version,s.script_id,assets.map(a=>[a.id,a.state,a.review,a.issues,a.segment_version,a.script_id,a.current_reason,a.file_present])]);
  if(media.dataset.signature!==signature&&!Array.from(media.querySelectorAll('video')).some(v=>!v.paused&&!v.ended)){
   media.innerHTML=assets.length?mediaGroups(assets,shots,p,s):'<div class="film-empty">尚无已绑定素材；首帧候选可在上方查看</div>';media.dataset.signature=signature;
  }
 }
}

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
  return `${speaker}${time}：${text}${translation}`;
 }).filter(Boolean).join('\n\n');
}
function cinemaFields(value){
 const c=value&&typeof value==='object'&&!Array.isArray(value)?value:{};
 return [['场景',c.scene],['人物调度',c.staging],['剧情变化',c.dramatic_change],['切镜动机（设计说明）',c.cut_motivation],['反应时间',c.reaction_time]];
}

function assetCard(a,shots,allowRetake=false){
 const shot=shots.find(x=>x.id===a.shot_id);
 const label=shot?(shot.engine_id||'镜头 '+shot.position):(a.segment_id?'段落共用素材':'全剧参考图');
 const check={uninspected:'待检查',pass:'已通过',fail:'未通过'}[a.review]||a.review;
 const media=(a.kind==='image'||a.kind==='reference')?`<a href="${assetURL(a)}" target="_blank"><img src="${assetURL(a)}" alt="${e(label)}"></a>`:`<video controls preload="metadata" src="${assetURL(a)}"></video>`;
 return `<div class="asset">${media}${allowRetake&&a.kind==='video'&&shot&&a.file_present!==false?'<button type="button" class="button secondary" data-retake="'+e(a.id)+'">查看本镜重做费用</button>':''}<p>${e(label)} · ${e(statusLabel(a.state))} · ${e(check)}${a.current_reason?'<br>'+e(a.current_reason)+' · 来源版本 '+e(a.segment_version??'待核实'):''}</p></div>`}

function mediaGroups(assets,shots,project,seg){
 const canRetake=!project.single_run&&!project.legacy&&seg.stage==='视频';
 const shared=assets.filter(a=>!a.shot_id);
 const sharedHTML=shared.length?`<div class="asset-group"><h3>共用素材与参考图</h3><div class="media-grid">${shared.map(a=>assetCard(a,shots)).join('')}</div></div>`:'';
 return sharedHTML+shots.map(shot=>{
 const items=assets.filter(a=>a.shot_id===shot.id);
 if(!items.length)return '';
 const primary=items.filter(a=>currentSegmentAsset(project,seg,a)&&(a.state==='原有绑定'||a.state==='selected'||(['image','video'].includes(a.kind)&&a.state==='candidate')));
 const history=items.filter(a=>!primary.includes(a));
 return `<div class="asset-group"><h3>${e(shot.engine_id||'镜头 '+shot.position)}</h3>${primary.length?`<div class="media-grid">${primary.map(a=>assetCard(a,shots,canRetake)).join('')}</div>`:'<p class="muted">尚无当前素材</p>'}${history.length?`<details class="history-group"><summary>历史候选与参考图（${history.length}）</summary><div class="media-grid">${history.map(a=>assetCard(a,shots,canRetake)).join('')}</div></details>`:''}</div>`}).join('')}

function segmentHeaderHTML(p,s){
 const id=s.id;
 return `<button class="back" id="backproj">← 返回项目</button>
  <div class="page-head">
  <div>
  <p class="eyebrow">SEGMENT ${String(s.position).padStart(2,'0')}</p>
  <h1>${e(s.title)}</h1>
  <div class="summary">
  <span class="pill">${s.start}–${s.end} 秒</span>
  <span class="pill" id="segment-stage">${e(s.stage)} · ${e(segmentStatus(p,s))}</span>
  <span class="pill" id="segment-version">版本 ${s.version}</span>
  </div>
  </div>
  <button class="button secondary" id="ask">交给 Codex 处理 ↗</button>
  </div>
  <div class="issue" id="segment-issue" ${s.issue?'':'hidden'}>${e(s.issue)}</div>
  <p class="muted" id="segment-work" ${segmentWork(p,s)?'':'hidden'}>${e(segmentWork(p,s,Infinity))}</p>
  <p class="issue" id="segment-old-work" ${oldVersionWork(p,s)?'':'hidden'}>${e(oldVersionWork(p,s))}</p>
  <section class="panel" id="segment-codex-progress" style="margin-top:20px" hidden>
  </section>
  <section class="panel" id="uncertain-art" style="margin-top:20px" hidden>
  </section>
  <button id="detail-update" class="button secondary" data-failures="${e(videoJobSignature(p,id))}" data-script="${e(JSON.stringify([s.script_id,p.segment_scripts?.[id]??null]))}" data-detail="${e(detailSignature(p,s))}" hidden>段落内容已更新，点击刷新详情</button>`;
}

function failedVideoJobsHTML(p,s,shots){
 const failed=p.single_run?[]:p.jobs.filter(j=>j.segment_id===s.id&&j.state==='failed'&&['video','video_retake'].includes(j.kind));
 return `${failed.length?`<section class="panel" style="margin-top:20px">
  <div class="panel-title">
  <h2>失败的任务</h2>
  </div>${failed.map(j=>`<div class="shot">
  <span>${e(shots.find(x=>x.id===j.shot_id)?.engine_id||'镜头')} · ${e(j.detail)}
  ${supersededFailure(p,j)?' · 历史失败，不可直接重试':''}</span>
  ${p.legacy||supersededFailure(p,j)?'':`<button class="button secondary" data-retry="${e(j.id)}">重试</button>`}</div>`).join('')}</section>`:''}`;
}

function shotsHTML(p,shots){
 return `<section class="panel">
  <div class="panel-title">
  <h2>镜头与状态</h2>
  <span class="muted">${shots.length} 个镜头</span>
  </div>${shots.length?shots.map(x=>`<details class="shot-info" data-shot="${e(x.id)}">
  <summary>
  <span>${e(x.engine_id||x.position)} · ${e(x.title)}</span>
  <span class="muted shot-state">${e(shotStatus(p,x))}</span></summary>
  <div class="shot-body muted">正在读取分镜…</div></details>`).join(''):'<p class="muted">尚无镜头</p>'}</section>`;
}

function segmentScriptHTML(p,s){
 const scripts=p.scripts.find(x=>x.id===s.script_id);
 const registered=p.segment_scripts?.[s.id]||'';
 const invalidated=Object.prototype.hasOwnProperty.call(p.segment_scripts||{},s.id)&&!registered;
 const matched=registered||invalidated?'':scriptExcerpt(scripts?.content,s.title);
 return `<section class="panel">
  <div class="panel-title">
  <h2>本段剧本原文</h2>
  </div>
  <p class="muted">
  ${registered?'已绑定该段剧本版本':invalidated?'段落时间或顺序已变，原文范围待重新核对':matched?'按章节编号匹配，待核对':'尚未登记本段原文'}</p>
  <div class="script">${e(registered||matched||'可在镜头详情查看已登记的对白和分镜。')}</div>${scripts?.content?`<details class="preview-issues">
  <summary>查看该版本完整剧本</summary>
  <div class="script">${e(scripts.content)}</div></details>`:''}</section>`;
}

function segmentMediaHTML(p,s,shots,assets){
 return `<section class="panel">
  <div class="panel-title">
  <h2>图片与视频</h2>
  <span class="muted">含历史素材 · 生成不代表审核通过</span>
  </div>
  <div id="segment-media" data-signature="${e(JSON.stringify([s.version,s.script_id,assets.map(a=>[a.id,a.state,a.review,a.issues,a.segment_version,a.script_id,a.current_reason,a.file_present])]))}">${assets.length?mediaGroups(assets,shots,p,s):'<div class="film-empty">尚无已绑定素材；首帧候选可在上方查看</div>'}</div>
  </section>`;
}

function wireSegmentDetails(p,s){
 document.querySelector('#backproj').onclick=()=>openProject(p.id);
 document.querySelectorAll('[data-shot]').forEach(el=>el.addEventListener('toggle',async()=>{
  if(!el.open||el.dataset.loaded)return;
  try{
   const d=await api(`/api/projects/${p.id}/shots/${el.dataset.shot}`);
   const fields=[['画面',d.visual],['动作',d.action],['镜头',d.camera],['起始状态',d.start_state],['结束状态',d.end_state],...cinemaFields(d.cinema),['对白',readableDialogue(d.dialogue,d.speaker_names)]];
   const summary=fields.filter(x=>x[1]&&(!Array.isArray(x[1])||x[1].length)).map(([k,v])=>`<p><b>${e(k)}</b><br>${e(typeof v==='string'?v:JSON.stringify(v,null,2))}</p>`).join('');
   const prompt=d.prompt?`<details class="history-group"><summary>查看完整生成提示词</summary><p>${e(typeof d.prompt==='string'?d.prompt:JSON.stringify(d.prompt,null,2))}</p></details>`:'';
   el.querySelector('.shot-body').innerHTML=(summary+prompt||'暂无详细分镜')+videoReviewHistory(p,{id:el.dataset.shot});
   el.dataset.loaded='1'
  }catch(err){el.querySelector('.shot-body').textContent=err.message}
 }));
 document.querySelectorAll('[data-retry]').forEach(b=>b.onclick=()=>retryJob(b.dataset.retry));
 document.querySelector('#segment-media')?.addEventListener('click',event=>{
  const button=event.target.closest('[data-retake]');
  if(button&&!button.disabled&&document.querySelector('#detail-update')?.hidden)retryJob(button.dataset.retake,true);
 });
 document.querySelector('#ask').onclick=()=>copy(`请处理项目 ${p.path} 的段落 ${s.position}（ID ${s.id}，版本 ${s.version}）。请先检查当前状态并保留已有素材。我的问题：`);
}

function openSegment(id){
 pauseOtherMedia();
 segment=project.segments.find(x=>x.id===id);
 if(!segment)return;
 const p=project,s=segment;
 const shots=p.shots.filter(x=>x.segment_id===id);
 const assets=p.assets.filter(x=>x.segment_id===id||(!x.segment_id&&x.kind==='reference'));
 crumb.innerHTML=`工作空间 <span>/</span> ${e(p.name)} <span>/</span> 段落 ${s.position}`;
 view.innerHTML=[
  segmentHeaderHTML(p,s),failedVideoJobsHTML(p,s,shots),
  '<div class="detail-grid" style="margin-top:20px">',
  shotsHTML(p,shots),segmentScriptHTML(p,s),'</div>',
  segmentMediaHTML(p,s,shots,assets)
 ].join('');
 renderUncertainArt(p,s);
 renderSegmentCodexProgress(p,s);
 renderFrameCandidates(p,s);
 renderVisualObservations(p,s);
 wireSegmentDetails(p,s);
}
