"""Workflow instructions for a coordinator or one isolated, single-stage writer."""
import json
from . import parallel_context
from .engine import ENGINE
from .production_prompt import ROOT, _register_shots, clip_timing, guide, scene_craft
from .store import Conflict


def worker(store, project, job, production, details, *, engine=ENGINE):
    pid, sid, jid = project['id'], job['segment_id'], job['id']
    path = store.path_for(pid)
    with store.connect(path) as db:
        db.execute('BEGIN')
        context = parallel_context.context(db,path,project,sid)
    if context['basis'] != details.get('basis'):
        raise Conflict('全片约定已变化，请重新领取段落')
    version = job['segment_version']
    source = details['segment_script_id']
    stage = details['stage']
    common = f"""本轮只负责第 {context['local']['position']} 段的{stage}。段落 {sid}，版本 {version}，本段剧本 {source}，项目剧本 {job['script_id']}。
专业技能在 {engine}/skills/，读对应的 nc-drama-{'director' if stage=='分镜' else 'art'}/SKILL.md。若 shared.story.callbacks 有本段节拍，落实本段涉及的各拍，外段按共享计划只读比对，不能跨段代拍、改稿或签核。
工作目录仅用 drafts/work-{jid}/。引擎目录 {production} 只读。用 {ROOT} 的 python3 -m video_flow.cli 操作服务。
先查 progress {pid} 和 context {pid} {sid}。每次写入、产生图片前重查自动化开关、暂停、版本、共享设定和触及的接点。共享基准或任务范围变化须停止写入并交回。本人本轮按版本正常写入导致接点变化时，重读当前接点并将有效产物交总控复核，不能因待回片就阻断本段。不得覆盖既有成果。
用 job {pid} --kind {'director' if stage=='分镜' else 'art'} --segment {sid} --segment-version {version} --script-id {source} --request-key progress:{jid}:<标识> 登记进度。job-update {pid} <任务ID> --state running --detail <工作>，退出前如实关闭。
先读 review.performance、review.pace 和 timeline 各段 direction，按 local.shots 接住前段的语气、光位、余声与动作。不要重起延续中的配乐。相邻段只有纸面设计时按预剪进出点交接，不能假设对方已拍。核对前段尾动作与本段开场、本段收尾与下段开场的视线、轴线、手和物件、情绪、声画节奏与因果，避免重复动作或台词。画外角色无定妆时不得擅自安排入镜。
其他段只读。不得改全局设定、剧本、节拍、参考、元数据、制作计划或镜序。禁用付费视频、重拍、剪辑及全片签核。只报本段 ID、真实版本和本轮证据。全片冲突交总控并写明原因，未核实不得通过。
全片共享上下文和本段交接如下
{json.dumps(context, ensure_ascii=False, separators=(',',':'))}
"""
    if stage == '分镜':
        seconds = project.get('api_seconds')
        timing = clip_timing(seconds, project['duration_mode']) if seconds else ''
        return common + scene_craft(stage) + timing + _register_shots(pid,sid,version,source,api_seconds=seconds) + f"""
沿用 local.direction 的构图和表演转折。优先沿用已有镜号和本段 clips 分配。无已登记分配时按 local.take_list 为每个独立机位各开一条，split_at_pause 在换气处拆开。新增镜号使用 P{context['local']['position']:03d}S 加三位段内序号。用 context 取本段原文并逐拍排演。整段 edit 窗总长必须精确覆盖预剪，按 shared_parts 标明跨段 beat_part。逐镜沿用预剪 setup 和已排的表演、对白、声音。整段新镜一一对应时补齐 purpose、start_state、end_state、beat_refs 和其余缺项。已有或拆分镜按真实分配填写完整内容。scene_direction=1 原声镜省略 prompt，直接用已有 visual 和 camera。其余提交完整正文。对白原话逐句标说听角色、画内外、at/until 和反应留白。
修改前保存 shots.json 原样基准和 SHA256。按本段镜号提交映射文件，用 storyboard {pid} {sid} <文件> --version {version} --script-id {source} --base-storyboard <原样基准> --expected-sha256 <摘要> --note <接切依据> --request-key <唯一ID>。
若并发修改冲突，重读最新基准和两侧接点，仅重放仍适用的本段差异。结果不明先查回执，禁止盲重试。读回 context.rehearsal，按原速试演对白动作并复审接点。交付本段后立即以 done 返回分镜阶段 storyboard_write 事件 ID。由总控合并、审查、推进，勿等待其他段或自行推进。"""
    return common + f"""
只用已锁定的共享参考及本段已有镜头。新首帧定义编号 F_<引擎镜号>，既有有效首帧和审查直接复用。先读本段 guide，以此处范围为限。同图观察合并看一次，只处理关键异常，禁止变更共享资产。需附图复核时返回 waiting_visual_review 及本段观察请求 ID，等待统一回调。完成本段后立即交回，推进最多到视频阶段。
{guide(pid,'首帧',api_seconds=project.get('api_seconds'),duration_mode=project.get('duration_mode','fixed'))}"""


def coordinator(project, details):
    pid = project['id']
    state = project.get('parallel',{})
    if (project.get('legacy') or project.get('single_run')
            or (project.get('segment_concurrency',1)==1 and not state.get('edges'))):
        return ''
    merge = details.get('action')=='parallel_merge'
    if not merge and not state.get('edges') and not project.get('api_seconds'):
        return ''
    text = f"""
分段并发由服务调度，当前上限 {project['segment_concurrency']}。本轮遵守原任务范围，禁止自行启动多个写入者。
有跨段呼应时总控按 B 编号核对两处动作或原话及意义变化，另一段未就绪先记待核，不把非相邻呼应当作 boundary-review 接点或首拍依赖。
总导演先定人、声、景、光。第一张共享图前完成全片预剪。用 production-script 的 paper_cut.review 与各段 direction 交接整集演法和声画，每镜沿用原设计。暂停段沿用既有设计。再取 context.reference_plan，按全片实际景别确定角色与场景。优先用 definitions 和已选共享素材，主定妆在前，近脸或侧脸 portrait 只从该角色主图派生。全片共用的参考图应先逐一核验并绑定。先核实 shots.json 的 script_sha256 和 required_beats 对应制作稿。缺失时选一个开放分镜段，按 guide 用 storyboard 空映射 {{}} 和 --metadata 统一登记，无需分段起稿。只补缺项。多段待起稿时，前置工作完成即以本轮真实证据返回，服务安排分段工作。切勿先串行精修所有段落。"""
    if merge or state.get('edges'):
        text += f"""
本轮为总控。执行 boundary-review {pid} 读取交接。boundary-review 仅登记拍前设计，不要求尚未拍摄的原片。依据真实相邻两镜分镜、已选首帧、逐镜审查与预剪，核实表演、时空、方向、视线、动作道具、人物、光色、对白和声桥。对本次镜头直接触及的 pending 接点逐项实审。用 boundary-review {pid} --left <左段ID> --right <右段ID> --fingerprint <当前摘要> --note <具体双边证据至少12字及回片待核项> 只登记确实可接的设计。缺必要依据、设计不符先保留问题，相关输入变化重查，不能跨过暂停段配对。
首拍只要求本镜触及的跨段设计通过，不等待无关接点。后镜需要接动作时，真实原片对照只约束后镜，不得倒过来要求前镜先有原片。若本轮允许首拍且前镜本身无上游依赖，设计及常规预检通过即可按原授权提交，无须另等后镜或重复请示。后镜必须看同版前镜实际剪出点前三帧与本镜首帧，按 --match-note 留证。拍前设计不替代实拍对照，两镜回片后仍须复核实际接切及声画。禁止重拍或重发。"""
    if merge:
        text += "\n总控核对范围 " + json.dumps(details.get('segment_ids',[]),ensure_ascii=False)
        text += """
本轮只汇总和审查，不提交任何视频或付费、不自行生成首帧、不重制已交付的分镜。若只是迁移核对，确保不重新制作已有成果。先汇总本组全部段落的最新状态和失败原因，不能假定均已完成。保留既有有效剧本、镜头、首帧及审查。全片 brief 统一，production-plan 的 handoffs 按分镜板真实顺序完整填写。若缺稿仅为首尾整段暂停或阻断，按现有连续镜头登记，不补假镜头。计划登记后重查接点。对分镜逐镜、逐段审查并按顺序推进到首帧，批量就绪即交回服务再并发。首帧完成后复查实际接点。回执用本轮计划、审查或推进凭据。若本轮推进多个段落，segment_id 和 segment_version 均填 null，列出每段真实 advance 凭据，stage 写推进前阶段。若仅完成跨段审查，使用分镜阶段、segment_id=null 和本轮 boundary-review 的 event_id。"""
    return text
