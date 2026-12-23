// Prices, budgets, generation settings and explicit manual retry confirmation.

function wireModelCheck(){const button=modal.querySelector('#model-check'),result=modal.querySelector('#model-check-result');if(!button||!result)return;button.onclick=async()=>{button.disabled=true;result.textContent='正在查询账号可用模型…';try{const data=await api('/api/model-availability');const available=Object.entries(data.models).filter(([,yes])=>yes).map(([id])=>id);const missing=Object.entries(data.models).filter(([,yes])=>!yes).map(([id])=>id);result.textContent='本次查询可用：'+(available.join('、')||'无')+(missing.length?'；账号列表未显示：'+missing.join('、'):'')+'。'}catch(err){result.textContent='查询失败：'+err.message}finally{button.disabled=false}}}

function runBudget(p,reserved){
 const r=p.single_run;
 if(!r)return `<span class="pill">重做占用 $${reserved.toFixed(2)} / $${e(p.budget)}</span>`;
 const value=r.reserved==null?'待核实':'$'+e(r.reserved);
 const payable=r.payable==null?'待核实':'$'+e(r.payable);
 return `<span class="pill">当前应付 ${payable} / 上限 $${e(r.limit)} · 原预留 ${value}</span><span class="pill">提交名额已占用 ${e(r.used_submissions)} / ${e(r.max_submissions)} · 禁止重拍</span>`;
}
function runProgress(p){
 const r=p.single_run,proof=appConfig?.pricing?.models?.[p.video_model];
 const jobs=p.jobs||[],active=currentCodexJob(jobs);
 const video=jobs.find(j=>j.id===r?.job_id&&['video','video_retake'].includes(j.kind));
 const waiting=(p.events||[]).find(x=>x.kind==='price_waiting'&&x.state==='pending');
 const last=jobs.find(j=>j.kind==='codex'&&j.script_id===p.script_id);
 const result=last&&(p.events||[]).find(x=>x.kind==='codex_result'&&x.id==='result-'+last.id);
 const inFlight=jobs.some(j=>j.script_id===p.script_id&&['video','video_retake'].includes(j.kind)&&['queued','submitting','submitted','running'].includes(j.state));
 const continuation=({waiting_visual_review:'等待附图审查',waiting_provider:inFlight?'等待视频结果':'',done:'本阶段已完成',blocked:'有阻断问题',failed:'制作失败',unknown:'结果待核实'})[result?.state];
 const parts=[];
 if(r?.terminal){
  const state=({blocked:'阻断',failed:'失败',unknown:'结果待核实',completed:'完成',done:'完成'})[r.terminal.outcome]||'已结束';
  parts.push(`<strong>单次制作已结束 · ${e(state)}</strong> ${e(r.terminal.reason||'请核对任务记录')}。本轮不会自动重启。`);
 }else if(r){
  const phase=({queued:'视频已排队',submitting:'正在提交视频',submitted:'视频请求已接收',running:'视频生成中',completed:'视频已生成',failed:'视频任务失败',unknown:'提交结果待核实'})[video?.state];
  const status=p.paused?'项目已暂停':active?.state==='running'?'Codex 正在制作':active?.state==='unknown'?'Codex 运行结果待核实':active?.state==='queued'?'Codex 已排队':continuation||p.state;
  parts.push(`<strong>单次制作</strong> ${e([status,phase].filter(Boolean).join(' · '))}。预留金额含首次视频与输入图片，实际扣费以服务商账单为准。`);
 }
 const repairing=last&&p.segments?.some(s=>s.repair_status&&!s.paused)&&
  !p.segments.some(s=>s.status==='blocked'&&!s.repair_status&&!s.paused);
 if(!r&&!active&&continuation&&!(repairing&&['blocked','waiting_visual_review'].includes(result?.state))&&!p.paused&&p.state!=='讨论'&&p.state!=='预览完成')parts.push('<strong>'+e(continuation)+'</strong> '+e(last.detail));
 if(!r?.terminal&&waiting)parts.push('视频报价待核实，暂不提交。'+e(waiting.error||'服务将自动重新核价。'));
 if(proof&&r&&!r.terminal)parts.push(proof.fresh?`官网报价核对日期 ${e(proof.verified_at)}`:'原报价已过期，提交前必须重新核价。');
 if(!parts.length)return '';
 return `<div class="run-progress${r?.terminal||waiting?' issue':''}" role="status">${parts.join(' ')}</div>`;
}

function settingsOptions(values,current){
 const known=values.includes(current);
 return (known?'':`<option value="" selected disabled>当前值 ${e(current||'未设置')} 不在支持列表，请选择</option>`)+
  values.map(value=>`<option value="${e(value)}" ${value===current?'selected':''}>${e(value)}</option>`).join('');
}

let latestRetryQuote=0;
async function retryJob(id,retake=false){
 const pid=project.id,epoch=navigationEpoch,sid=segment?.id,quote=++latestRetryQuote;
 const current=()=>quote===latestRetryQuote&&project?.id===pid&&navigationEpoch===epoch&&segment?.id===sid;
 const path=`/api/projects/${encodeURIComponent(pid)}/${retake?'assets':'jobs'}/${encodeURIComponent(id)}`;
 const action=retake?'/retake':'/retry';
 try{
  const plan=await api(path+action+'-plan');
  if(!current())return;
  if(!plan.plan_id)throw Error('缺少重试确认，请刷新后重新确认');
  const requestKey='manual-'+crypto.randomUUID();
  const basis=plan.asset
   ? `<p>原片编号 ${e(plan.asset.id)} · 来源段落版本 ${e(plan.asset.segment_version??'待核实')}</p>`
   : `<p>原任务编号 ${e(id)}</p>`;
  let pending=false,submitted=false;
  showModal(`<h2>${retake?'重做镜头':'重试视频任务'} ${e(plan.engine_id||'')}</h2>${basis}<p>仅授权本镜头生成一次。目标段落版本 ${e(plan.segment_version??'待核实')}。</p><p>${e(plan.model)} · ${e(plan.resolution)} · ${e(plan.duration)} 秒 · ${e(plan.image_count)} 张输入图</p><p>预计费用 $${e(plan.pricing.amount)}，${plan.kind==='video_retake'?'计入重做预算':'作为首次提交，不计入重做预算'}。实际费用以服务商为准。规格或报价变化后需刷新并重新确认。</p><div class="modal-actions"><button class="button secondary" type="button" data-cancel>取消</button><button class="button" data-submit>${retake?'确认重做一次':'重试'}</button></div>`,async()=>{
   if(pending||submitted)return false;
   if(!current())throw Error('页面已变化，请刷新后重新确认');
   pending=true;
   const button=modal?.querySelector?.('[data-submit]');
   if(button)button.disabled=true;
   try{
    await api(path+action,{request_key:requestKey,plan_id:plan.plan_id});
    submitted=true;
    if(current())await openProject(pid);
   }catch(err){
    if(submitted||err.message.includes('刷新后重新确认'))modal.close();
    throw err;
   }finally{
    pending=false;
    if(button&&!submitted)button.disabled=false;
   }
  });
 }catch(err){if(current())toast(err.message)}
}

function wireProjectCosts(p){
 document.querySelector('#video-settings').onclick=()=>showVideoSettings(p);
 document.querySelector('#budget-edit').onclick=()=>showModal(`
  <h2>视频重做预算</h2>
  <p>每次重做需单独确认。预算仅限制重做总额，服务商还可能收取首拍费用。</p>
  <label>预算（美元）</label>
  <input id="budget-value" type="number" min="0" step="0.01" value="${e(p.budget)}">
  <div class="modal-actions">
  <button class="button secondary" type="button" data-cancel>取消</button>
  <button class="button" data-submit>保存</button></div>`,async()=>{
  await api(`/api/projects/${p.id}/budget`,{budget:document.querySelector('#budget-value').value});await openProject(p.id)});
}

function showVideoSettings(p){
 showModal(`<h2>视频设置</h2>
  <p>修改仅用于后续新请求；已有视频保留。设置变更后，引擎需要重新核对生成前审查。</p>
  <label>视频模型</label>
  <select id="settings-model">${settingsOptions(appConfig.video_models,p.video_model)}</select>
  <button class="button secondary" type="button" id="model-check">检查账号可用模型</button>
  <p class="muted" id="model-check-result">按需查询，不生成视频。</p>
  <label>视频分辨率</label>
  <select id="settings-resolution">${settingsOptions(appConfig.video_resolutions,p.video_resolution)}</select>
  <label>图片模型</label>
  <p>GPT Image（内置）</p>
  <div class="modal-actions">
  <button class="button secondary" data-cancel type="button">取消</button>
  <button class="button" data-submit>保存设置</button>
  </div>`,async()=>{
  const model=document.querySelector('#settings-model').value,resolution=document.querySelector('#settings-resolution').value;
  if(!appConfig.video_models.includes(model)||!appConfig.video_resolutions.includes(resolution))throw Error('请先选择支持的视频模型和分辨率');
  await api(`/api/projects/${p.id}/video-settings`,{video_model:model,video_resolution:resolution});
  await openProject(p.id)
 });
 wireModelCheck();
}
