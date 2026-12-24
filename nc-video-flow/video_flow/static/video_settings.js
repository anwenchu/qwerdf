// Project model settings and confirmation for one manual video retry.

function singleRunStatus(p){
 const r=p.single_run;
 return r?`<span class="pill">提交名额已占用 ${e(r.used_submissions)} / ${e(r.max_submissions)} · 禁止重拍</span>`:'';
}
function runProgress(p){
 const r=p.single_run;
 const jobs=p.jobs||[],active=currentCodexJob(jobs);
 const video=jobs.find(j=>j.id===r?.job_id&&['video','video_retake'].includes(j.kind));
 const last=jobs.find(j=>j.kind==='codex'&&j.script_id===p.script_id);
 const result=last&&(p.events||[]).find(x=>x.kind==='codex_result'&&x.id==='result-'+last.id);
 const inFlight=jobs.some(j=>j.script_id===p.script_id&&['video','video_retake'].includes(j.kind)&&['queued','submitting','submitted','running'].includes(j.state));
 const continuation=({waiting_visual_review:'等待附图审查',waiting_dependency:'等待前镜素材',waiting_provider:inFlight?'等待视频结果':'',done:'本阶段已完成',blocked:'有阻断问题',failed:'制作失败',unknown:'结果待核实'})[result?.state];
 const parts=[];
 if(r?.terminal){
  const state=({blocked:'阻断',failed:'失败',unknown:'结果待核实',completed:'完成',done:'完成'})[r.terminal.outcome]||'已结束';
  parts.push(`<strong>单次制作已结束 · ${e(state)}</strong> ${e(r.terminal.reason||'请核对任务记录')}。本轮不会自动重启。`);
 }else if(r){
  const phase=({queued:'视频已排队',submitting:'正在提交视频',submitted:'视频请求已接收',running:'视频生成中',completed:'视频已生成',failed:'视频任务失败',unknown:'提交结果待核实'})[video?.state];
  const status=p.paused?'项目已暂停':active?.state==='running'?'Codex 正在制作':active?.state==='unknown'?'Codex 运行结果待核实':active?.state==='queued'?'Codex 已排队':continuation||p.state;
  parts.push(`<strong>单次制作</strong> ${e([status,phase].filter(Boolean).join(' · '))}。`);
 }
 const repairing=last&&p.segments?.some(s=>s.repair_status&&!s.paused)&&
  !p.segments.some(s=>s.status==='blocked'&&!s.repair_status&&!s.paused);
 if(!r&&!active&&continuation&&!(repairing&&['blocked','waiting_visual_review'].includes(result?.state))&&!p.paused&&p.state!=='讨论'&&p.state!=='预览完成')parts.push('<strong>'+e(continuation)+'</strong> '+e(last.detail));
 if(!parts.length)return '';
 return `<div class="run-progress${r?.terminal?' issue':''}" role="status">${parts.join(' ')}</div>`;
}

function videoModelName(id){
 return ({
  'grok-imagine-video':'Grok Imagine',
  'grok-imagine-video-1.5-lite':'Grok 1.5 Lite',
  'grok-imagine-video-1.5':'Grok 1.5 标准版',
  'doubao-seedance-2-0-260128':'Seedance 2.0',
  'doubao-seedance-2-0-fast-260128':'Seedance 2.0 Fast'
 })[id]||id;
}
function videoResolutions(model){
 return appConfig.video_model_resolutions?.[model]||appConfig.video_resolutions;
}
function settingsOptions(values,current){
 const known=values.includes(current);
 return (known?'':`<option value="" selected disabled>当前值 ${e(current||'未设置')} 不在支持列表，请选择</option>`)+
  values.map(value=>`<option value="${e(value)}" ${value===current?'selected':''}>${e(videoModelName(value))}</option>`).join('');
}

function videoFields(prefix,model,resolution,locked=''){
 return `<div class="video-fields"><div><div class="model-label"><label for="${prefix}-model">视频模型</label>
   ${locked?'':'<button class="text-btn" type="button" id="model-check" hidden>查询 Grok 账号模型</button>'}
  </div>
  <select id="${prefix}-model" ${locked}>${settingsOptions(appConfig.video_models,model)}</select>
  </div><div><label for="${prefix}-resolution">分辨率</label>
  <select id="${prefix}-resolution" ${locked}>${settingsOptions(videoResolutions(model),resolution)}</select></div></div>
  <div class="model-note muted" id="model-check-result" role="status"></div>`;
}
function wireVideoModel(prefix){
 const model=modalBody.querySelector('#'+prefix+'-model'),resolution=modalBody.querySelector('#'+prefix+'-resolution');
 const check=modalBody.querySelector('#model-check'),result=modalBody.querySelector('#model-check-result');
 const duration=modalBody.querySelector('#duration');
 function showStatus(){
  const id=model.value,grok=id.startsWith('grok-');
  const key=grok?'XAI_API_KEY':id.startsWith('doubao-seedance-')?'ARK_API_KEY':'视频密钥';
  const missing=appConfig.video_model_keys?.[id]===false;
  const min=appConfig.video_model_min_seconds?.[id]||1;
  if(check)check.hidden=!grok;
  if(duration)duration.min=min;
  result.textContent=(missing?key+' 未配置，生成前请先配置。':'')+(min>1?`每条原片至少 ${min} 秒。`:'');
  result.classList?.toggle('accelerated',missing);
 }
 model.onchange=()=>{
  const options=videoResolutions(model.value);
  const selected=[resolution.value,appConfig.default_video_resolution,'720p'].find(r=>options.includes(r))||options[0];
  resolution.innerHTML=settingsOptions(options,selected);
  showStatus();
 };
 if(check)check.onclick=async()=>{
  const id=model.value;
  if(!id.startsWith('grok-'))return;
  check.disabled=true;
  result.textContent='正在查询 Grok 账号模型…';
  try{
   const data=await api('/api/model-availability');
   if(model.value!==id)return;
   const available=[],missing=[];
   for(const [name,yes] of Object.entries(data.models))(yes?available:missing).push(videoModelName(name));
   result.textContent='本次查询可用：'+(available.join('、')||'无')+(missing.length?'。账号列表未显示：'+missing.join('、'):'')+'。';
  }catch(err){if(model.value===id)result.textContent='查询失败：'+err.message}
  finally{check.disabled=false}
 };
 showStatus();
}

const effortNames={low:'低',medium:'中',high:'高',xhigh:'很高',max:'最高',ultra:'超高',persistent:'持续推理'};
const speedNames={standard:'标准',fast:'快速',ultrafast:'极速'};
function modelCapabilities(id){
 const fallback=appConfig.default_codex_model;
 return appConfig.codex_capabilities?.[id||fallback]||{efforts:['low','medium','high','xhigh','max','ultra'],speeds:['standard']};
}
function choice(value,label,current){
 return `<option value="${e(value)}"${value===current?' selected':''}>${e(label)}</option>`;
}
function performanceOptions(id,effort,speed){
 const {efforts,speeds}=modelCapabilities(id);
 const order=Object.keys(effortNames);
 const auto=value=>order.slice(0,order.indexOf(value)+1).filter(v=>efforts.includes(v)).at(-1)||'无兼容档位';
 const writing=auto(appConfig.default_codex_effort||'ultra'),vision=auto(appConfig.default_codex_vision_effort||'high');
 return {
  reasoning:choice('','按任务自动',effort)+efforts.map(v=>choice(v,effortNames[v]+' · '+v,effort)).join(''),
  speed:speeds.map(v=>choice(v,speedNames[v],speed)).join(''),
  tip:effort?'创作和视觉审查均使用 '+effort+'。':`自动强度 · 创作 ${writing}，视觉审查 ${vision}。`,
  onlyStandard:speeds.length===1
 };
}
function codexModelField(override='',effort='',speed='standard'){
 const fallback=appConfig.default_codex_model;
 const models=new Set([fallback,...(appConfig.codex_models||[]),override].filter(Boolean));
 const opts=performanceOptions(override,effort,speed);
 return `<section class="gpt-group">
  <div class="model-label"><label for="codex-model">GPT 模型</label>
   <button type="button" class="text-btn" id="codex-default">恢复默认</button></div>
  <select id="codex-model">
   ${choice('',fallback?fallback+' · 跟随默认':'跟随默认',override)}
   ${Array.from(models,id=>choice(id,id,override)).join('')}
   ${choice('@custom','自定义模型 ID…',override)}
  </select>
  <input id="codex-custom" hidden disabled aria-label="自定义 GPT 模型 ID" placeholder="输入本机 Codex 支持的模型 ID" autocapitalize="none" autocomplete="off" spellcheck="false" maxlength="80">
  <div class="form-grid">
   <div><label for="codex-effort">推理强度</label><select id="codex-effort">${opts.reasoning}</select></div>
   <div><label for="codex-speed">响应速度</label><select id="codex-speed">${opts.speed}</select></div>
  </div>
  <div class="model-note muted" id="codex-model-note" aria-live="polite"></div>
 </section>`;
}
function wireCodexModel(){
 const field=id=>modalBody.querySelector('#codex-'+id);
 const model=field('model'),custom=field('custom'),effort=field('effort'),speed=field('speed'),note=field('model-note');
 const refresh=()=>{
  const manual=model.value==='@custom';
  custom.hidden=custom.disabled=!manual;
  custom.required=manual;
  const id=manual?custom.value.trim():model.value;
  const {efforts,speeds}=modelCapabilities(id);
  const level=efforts.includes(effort.value)?effort.value:'';
  const tier=speeds.includes(speed.value)?speed.value:'standard';
  const opts=performanceOptions(id,level,tier);
  effort.innerHTML=opts.reasoning;
  speed.innerHTML=opts.speed;
  speed.disabled=opts.onlyStandard;
  note.textContent=opts.tip+(opts.onlyStandard?' 此模型仅提供标准速度。':tier==='standard'?'':' 加速可能增加用量。');
  note.classList?.toggle('accelerated',tier!=='standard');
 };
 model.onchange=()=>{refresh();if(!custom.hidden)custom.focus()};
 custom.oninput=refresh;
 effort.onchange=speed.onchange=refresh;
 field('default').onclick=()=>{model.value='';effort.value='';speed.value='standard';custom.value='';refresh();model.focus()};
 refresh();
}
function codexFormValues(){
 const field=id=>modalBody.querySelector('#codex-'+id).value;
 const manual=field('model')==='@custom';
 const value=(manual?field('custom'):field('model')).trim();
 if(!appConfig.codex_capabilities&&(value||field('effort')||(field('speed')&&field('speed')!=='standard')))throw Error('请更新工作台服务并刷新页面后再保存模型设置');
 if((value||manual)&&!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/.test(value))throw Error('请输入有效的 GPT 模型 ID，或选择跟随默认');
 return {codex_model:value,codex_effort:field('effort')||'',codex_speed:field('speed')||'standard'};
}
let latestRetryPlan=0;
async function retryJob(id,retake=false){
 const pid=project.id,epoch=navigationEpoch,sid=segment?.id,request=++latestRetryPlan;
 const current=()=>request===latestRetryPlan&&project?.id===pid&&navigationEpoch===epoch&&segment?.id===sid;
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
  showModal(`<h2>${retake?'重做镜头':'重试视频任务'} ${e(plan.engine_id||'')}</h2>${basis}<p>仅授权本镜头生成一次。目标段落版本 ${e(plan.segment_version??'待核实')}。</p><p>${e(plan.model)} · ${e(plan.resolution)} · ${e(plan.duration)} 秒 · ${e(plan.image_count)} 张输入图</p><p>规格变化后需刷新并重新确认。</p><div class="modal-actions"><button class="button secondary" type="button" data-cancel>取消</button><button class="button" data-submit>${retake?'确认重做一次':'重试'}</button></div>`,async()=>{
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

function showVideoSettings(p){
 const epoch=navigationEpoch;
 const expected={codex_model:p.codex_model_override||'',codex_effort:p.codex_effort||'',codex_speed:p.codex_speed||'standard',
  video_model:p.video_model,video_resolution:p.video_resolution};
 const locked=p.single_run?'disabled':'';
 showModal(`<div class="panel-title"><h2>GPT 与视频模型</h2><button type="button" class="square" data-dismiss aria-label="关闭">${icon('close')}</button></div>
  <p class="muted model-intro">《${e(p.name)}》 · 保存后从下一次调用生效。</p>
  ${codexModelField(expected.codex_model,expected.codex_effort,expected.codex_speed)}
  ${videoFields('settings',p.video_model,p.video_resolution,locked)}
  <p class="muted model-note">${locked?'单次执行已锁定视频模型和分辨率。':''}正在提交或生成的任务仍由原服务商处理，不会自动重拍。</p>
  <div class="modal-actions">
  <button class="button secondary" data-cancel type="button">取消</button>
  <button class="button" data-submit>保存设置</button>
  </div>`,async()=>{
  if(epoch!==navigationEpoch)return;
  const changes={};
  for(const [key,value] of Object.entries(codexFormValues()))if(value!==expected[key])changes[key]=value;
  if(!locked){
   const model=modalBody.querySelector('#settings-model').value,resolution=modalBody.querySelector('#settings-resolution').value;
   if(model&&model!==expected.video_model)changes.video_model=model;
   if(resolution&&resolution!==expected.video_resolution)changes.video_resolution=resolution;
   if((changes.video_model||changes.video_resolution)&&
      (!appConfig.video_models.includes(model)||!videoResolutions(model).includes(resolution)))throw Error('请先选择支持的视频模型和分辨率');
  }
  if(!Object.keys(changes).length)return;
  await api(`/api/projects/${encodeURIComponent(p.id)}/model-settings`,{...changes,expected});
  if(epoch!==navigationEpoch)return;
  toast('模型设置已保存，下次调用生效');
  await openProject(p.id);
 });
 wireCodexModel();
 wireVideoModel('settings');
}
