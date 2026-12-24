"""Small production instructions with on-demand, stage-specific operating details."""
import json
from pathlib import Path

from . import skill_text

ROOT = Path(__file__).resolve().parent.parent
STAGES = ('剧本', '分镜', '首帧', '视频', '剪辑')

# Instructions on running the service stay here. The craft belongs in the skills.
_ROLES = {
    '剧本': ('writer', 'director', 'art', 'post'),
    '分镜': ('director', 'post'),
    '首帧': ('art',),
    '视频': ('director',),
    '剪辑': ('post',),
}
_SCENE_NOTES = {
    '剧本': (
        '角色 voice 首句固定音色、年龄感和口音。style 只定全局质感。前后两拍按对象试读，换接话早晚。'
        '用固定地标交代障碍、准备、改选和下一拍需要的可见结果。'
        '仅 film_review=1 且确有呼应时可写 creative.story.callbacks 数组。每项 setup、payoff 为先后不同的 B 编号，'
        'setup_cue、payoff_cue 各取该拍能唯一定位一次排演事件的连续短语，change 写第二次改变了什么。'
    ),
    '分镜': (
        '读整集 scene_order 与本段 paper_cut、take_list。并行段读 review、timeline 的 direction 和 local.shots。split_at_pause 在换气处拆开并重新分配各镜动作、台词与时窗。'
        'scene_direction=1 的新动态段或 studio_direction=1 的新固定段，连续原声镜整段与预剪一一对应时，'
        '沿用已有 visual、camera、action、setup、performance、dialogue、cinema、sound 和 execution。固定档写明 edit.in/out。其余只交缺项与有意的修改，不要用空数组覆盖排演。'
        '纸面时码从该镜剪入起算，沿用的原生对白和动作由服务加 edit.in。自己写入的时窗用原片秒。音乐始终用剪后秒。'
        '新项目 scene_direction=1 原声镜提交 storyboard 时省略 prompt，服务按原片秒交织动作和对白，直接保存拍摄正文。旧镜和手写正文保留。'
        'execution.cues 可用 {"at":0.6,"until":1.1,"play":"C01"} 直接演该角色 performance.behavior。studio_direction=1 时 trigger 写能看见或听见的刺激，behavior 带表演者。play 填 action 可直接演纸面动作。画内 listener_reaction 写看到的反应，若已定时就沿用原词。cue 写其余动作，勿重复。'
        '画外答话优先留在真正受影响的人身上。画内声要能认出说者，有意遮住嘴时让眼神或手先接住话。sound.ambience 只写现场底声。foreground 写近处实响，clean 或 sfx 另做的声音不交原声。配乐入口在 sound.music_cue 写剪后秒 at、duration，按需写 offset、fade_in、fade_out，一次可跨镜。反应动作落到 cue 或 play，切点交给 cinema.cut_motivation。'
        '重音与气口写 delivery_notes，句尾留反应。characters 只列入画者。handoffs[].match 用两镜都看得见的结果。'
        '用 context.rehearsal 的 staging、gap_to_next、tail_frames 找可用切点。动作落稳可用 execution.cues 的 land:true。'
        '片名在收尾镜 edit.title 写 {"text":"剧名","episode":"第二集","at":1.2}，at 是剪入后的秒数。'
        '环境声可用 sound.clean 与 sfx，跨镜一次写 bridge_seconds。需要定格或切黑用 edit.freeze_at、edit.black_at。'
        '从字头排到收声，画面选说者、听者或物件。若一句话会泄底，原句 caption_reveal 可用 {"word":"答案首词","after":0.9} 指明从开口到第二段字幕的相对秒数。delivery_literal_in_prompt 可等义表达，余量不等于反应已演出。'
        '以上镜末帧为起点，用步数、画面左右、能否伸手够到安排交接证据。换焦只引导视线。标了 land:true 的动作以 until 为落定秒。'
        '总控在全片分镜就位且允许配置音乐时读 rehearsal.score_cues。首版自动预览前按后期技能用 creative-settings 单独登记 bgm.file 和 cues 为 @director。已有音乐不覆盖。无可用音源如实说明，保留原声。'
        '结果声响一次，score_configured 说明是否配乐。有呼应按 screen_plan.callbacks 对准 setup_cue、payoff_cue。'
        '用 screen_plan.coverage、screen_plan.exchanges 找本镜动作和对白。'
    ),
    '首帧': (
        '承接 scene_order 与本段原镜。读 context.reference_plan，按全片机位取 definitions。入画者每人一张 2:3 主定妆，face、profile 各按需从同一角色派生 portrait。画外声零张。setup.portraits 给各角色补照提供所需角度。复用原图。反复出现的空间按实际最宽景别定一张有行动路线的无人图，锁门窗、桌椅、光向和道具朝向。'
        '同场反打从同一母图换机位，references 只带本场景、本镜入画者和必要道具，画外人不带入参考图。'
        '新镜先看 context.rehearsal.shots[].frame，有它就用该 id，items[].prompt 填 @director 直接采用导演起幅，有 setup 自动选场景和入画角色参考，references 补必要道具，旧镜明确列出全部。'
        '无此项或需有意修正构图，按本机位将视线目标、受力点和落点空位写进 items[].prompt。让最难的动作在起幅就可行，别画完结局。'
        '例如要从书后偷看，首帧就让一只眼贴在书沿，视频只演瞥一眼再缩回。'
        '实际出图提示固定间距、主光来源和识别物，临时伤妆随剧情。透窗和倒影、镜面、影子别提前泄底。未附图不补签。沿用已通过的原图。'
    ),
    '视频': (
        '视频只负责把本张首帧演到剪点。沿用起幅、台词与机位，保留自然原声和呼吸。'
        '沿用实际请求，画外人不代说。回片看谁先动、在哪改变了主意，结果声别提前响起。记录起句与气口、尾音和落点，交给剪辑。省略不影响因果即可。不能凭抽帧确认声音。'
    ),
    '剪辑': (
        '读 context.rehearsal.shots[].cut。看见关键动作才切，必要时让观众比角色早懂半拍。先拿掉提示笑点的音乐，听清关系转折。优先保住整句原声和反应。按听到的字头字尾落字幕，dialogue_edit 只估停顿，实听 lines 优先。'
        '支持 source_cut_v2 时，原声选剪用 version 2，按全片总帧数调节各镜，把无事发生的空尾让给没说完的话。'
        'keep 标本次原片的实际动作，lines 按剧本顺序写原片 start/end。caption 可只显示要听清的短句，false 隐去背景残句。'
        '空镜跨声可用 audio_in。片名写 title 的 text、episode、at，由后期叠在净画面上。'
        '总控在首版剪辑前读 rehearsal.score_cues。确需原创音乐用 Sound 的 audiogen:generate-audio。总控用 creative-settings 单独登记 bgm.file 和 bgm.cues。沿用获准项目音轨，或把本轮获准音源放在 drafts/work-<任务ID>/ 顶层，file 传该相对路径，cues 填 @director 采用分镜入点，或给出实际列表。由场景决定乐在何处撤掉、何处接过声音，按 music_plan、score_status 核实有无混入。'
        '有音乐计划而无实际音源时如实说明，不阻断预览。已有 sfx 用 bridge_seconds 接环境声，沿用 bridge_plan。'
        '字幕跨切不能证明声音跨切。闪帧才查切前两帧和切后两帧。按实际入点读 picture_frames。'
        '若配乐盖词才比较无配乐、先入和后入。callback_plan 有呼应时并看两处实片，缺失时不猜时标。只为实际问题试换一个切点。'
    ),
}


def scene_craft(stage):
    guidance = [skill_text.brief(role) for role in ('producer', *_ROLES[stage], 'review')]
    return ('按引擎 skills/nc-drama/references/scene-craft.md 的本阶段方法创作。'
            '指定原作按保真转写，未获授权不增删、调序、改词或换说话人。只处理本轮范围。\n'
            + '\n'.join(filter(None, guidance)) + '\n' + _SCENE_NOTES[stage]
            + '实际看过且合用的图直接沿用。未实听的内容保留 uninspected，继续可做的镜头和预览。'
            '权限、版本和禁止自动重拍的规则照常。\n')


FRAME_RESOLUTIONS = (
    '逐镜首帧 review 需核对同镜同版本同图的所有观察，不能只选最新一条。'
    'critical=false 的差异只供参考，无需逐项答复。仅 critical=true 的 issue 或 unknown 以及旧记录中缺少 critical 的 issue 须处置。在 --visual-job、--visual-observation 之外，'
    '用 --visual-resolutions <JSON文件> 提交数组，每项为 '
    '{"observation_id":"异常所在观察ID","check":"分项name","status":"dismissed","evidence":"具体可见部位、对照细节和复核依据"}。'
    'dismissed 仅用于复看当前附图后排除误报，resolved 仅用于同一镜头和版本换图后对照旧图说明修复证据，'
    'pending 表示待核，不能 pass。有阻断时记录 fail 或 uninspected。原观察将无关细节误判为关键时，实看说明不影响剧情的依据，用 dismissed 排除阻断并在审查中保留差异。无关键异常可省略此参数。'
)


def task_scope(project, kind='', details=None):
    """Resolve the event to a role and an ordered local neighbourhood, without I/O."""
    details = details or {}
    reason = details.get('reason') or ''
    ids = set(details.get('segment_ids') or [])
    ids.add(details.get('segment_id'))
    ids.discard(None)
    segments = sorted(project.get('segments', []), key=lambda s: s.get('position', 0))
    focus = [i for i, row in enumerate(segments) if row['id'] in ids and not row.get('paused')]
    target = details.get('segment_id')
    if details.get('action')=='continue_ready' and details.get('segment_ids'):
        target = details['segment_ids'][0]
    primary = next((s for s in segments if s['id'] == target and not s.get('paused')), None)
    if primary is None:
        from .segment_control import default_target
        primary = segments[focus[0]] if focus else default_target(segments)
    stage = primary.get('stage', '分镜') if primary else '剧本'
    if project.get('script_impact_pending') or reason == '自主修订后续作':
        stage = '剧本'
    elif kind == 'rollback_requested':
        stage = details.get('target')
    elif kind == 'video_result' or reason in ('视频审查需复核','复核已下载视频'):
        stage = '视频'
    elif kind == 'preview_failed' or reason.startswith('预览') or reason == '旧视频可替换预览占位':
        stage = '剪辑'
    elif reason.startswith(('首帧','图片','美术','参考图')):
        stage = '首帧'
    elif reason == '分镜需复审':
        stage = '分镜'
    if not focus and primary:
        focus = [segments.index(primary)]
    if target and primary and primary['id']==target and details.get('action')=='continue_ready':
        order = {sid:i for i,sid in enumerate(details['segment_ids'])}
        focus.sort(key=lambda i:order.get(segments[i]['id'],len(order)))
    indexes = sorted({k for i in focus[:3] for k in (i-1,i,i+1) if 0 <= k < len(segments)})
    summary = [{k: segments[i].get(k) for k in ('position','id','script_id','version','stage','start','end')}
               | {k:segments[i][k] for k in ('chapter','chapter_title','paused') if k in segments[i]}
               | {'target': i in focus} for i in indexes]
    if details.get('action')=='continue_ready' and primary:
        summary.sort(key=lambda row:row['id']!=primary['id'])
    return (stage if stage in STAGES else '剪辑'), summary


def clip_timing(seconds, mode='fixed'):
    rule = (f'动态原片每条最多 {seconds} 秒。先读 context.duration_plan 对齐本段计划。'
            '首次整段逐行采用 take_list、没有已存分配和超长行时可统一省略 edit，直接沿用纸面窗口。其他分镜写原片时码 edit.in/out，新镜可省略 seconds，修改时传 seconds="auto" 重算。'
            '出点后留 0.5 秒，末 0.25 秒有对白或动作结束时留 0.75 秒，向上取整，Grok 至少 3 秒，Seedance 至少 4 秒。按 context.video_model 核对未拍镜头，换模型不重拍，变更分镜须复审。'
            '只为同机位的连续表演留余量，换机位另拍，超限在自然接点拆镜，不挤对白。'
            if mode == 'dynamic' else f'每次 API 生成 {seconds} 秒原片。')
    return (rule + '先按自然语速试读对白，排动作、对手反应和剪点，'
            '计算各镜实际剪入时间。对白、字幕、弹幕、动作同时发生只计一次。'
            '标题、说明、段落和节拍不单独占一条。全片任意原片都可选剪，禁止按原片秒数凑整。')


def _paper_instructions(pid, script):
    return (f'先读 `production-script {pid} --script-id {script}`，核对说话人、全部原话与动机。'
            '先做全片纸面分镜。按总导演 SKILL.md 的「同一份预剪交给所有人」先拟全片角色 ID、主照描述、声线和光色。'
            '整集排演后，取 automatic-mode.md「先预剪再分条」的完整 JSON 结构，内容只用本剧。script_sha256 取制作稿 sha256。'
            'review.performance、review.pace 写跨场演法和具体声画节奏。direction 交代上场带入的状态、观众何时改看谁、下场接到的动作或声音。'
            '每个 shot 拍一次连续表演。setup 的 space、portraits 首次描述按全片最难机位拟定。framing 和 visual 只写起幅，camera 给运镜起因和终点。'
            '用 action、cut 交代跨镜动作、谁握着什么、何时切。原声镜在本镜剪入后的 0 秒起排 performance、dialogue、execution.cues、cinema、sound。'
            '对白语气、画外位置、听者反应、字幕揭示、实响和配乐进退都在原镜定好。不要留到首图后才设计。'
            '每段用首末节拍连续覆盖全稿，不跨章。shots 是纸面分镜，seconds 是实际剪入秒数。'
            f'核对通过后用 `paper-cut {pid} <预剪文件> --script-id {script}` 一次登记时间窗和原文。'
            '重读制作稿核对 manifest、manifest_error 和 paper_cut。已有有效预剪就沿用，不重复建段。'
            '旧版有段无镜时先核对旧分段与新预剪，确认只有待分镜空段才加 --replace-version <刚读到的 project_version>。'
            '有镜头或制作记录就保留，按影响范围局部处理。\n')


def _register_shots(project_id, segment='<段落ID>', version='<段落版本>', script='<段落剧本ID>', *, api_seconds=None):
    return (f'仅登记本段缺少的镜头。一段可登记多条原片，同段拆拍按序填 beat_part。批量登记用 `shots {project_id} {segment} <清单文件> --version {version} --script-id {script}`，'
            '清单为非空 JSON 数组，每项只含 position、title、engine_id。按片序给全片唯一镜号。'
            '返回 shots 中的 id 用于逐镜 review，engine_id 用于分镜。单镜仍可用 shot。'
            '任一冲突整批撤销。结果不明先核对 context，禁止重复登记。登记不写引擎分镜、不代表已经审查。')


def _checklist(project, job, stage, target):
    """Render the ordinary writing/directing path. Special cases keep the full guide."""
    pid, current = project['id'], job['script_id']
    read = f'`production-script {pid} --script-id {current}`'
    start = (f'本轮操作清单（{stage}）。命令沿用启动指令的 CLI 前缀，尖括号替换成实际参数。'
             '先读 automatic-mode.md 开头至「本地看板的段落原文与进度」前的通用规则及本阶段专业技能。'
             '按 creative-quality.md 第 3、5 节核对字段与证据，分镜另查第 4 节和实际接切规则。'
             '一次读取所需部分。未变输入和规则在本轮复用，不重复打印全文或遍查源码。切换工作、出现阻断或完成修复时，用一句中文说明当前段和镜号、已完成项及下一步。'
             '资料不足按需查 guide、相应小节或单条命令帮助。写入前照常核对实时进度，冲突后重读并重审。\n')
    if stage == '剧本':
        paper = project.get('api_seconds') and not project.get('single_run') and not project.get('shots')
        if project.get('script_impact_pending') or (project.get('segments') and not paper):
            return start + _steps(pid, stage, project.get('api_seconds'))
        if paper and project.get('paper_cut'):
            registration = ('先核对 production_scope.paper_ready、制作稿 sha256、manifest_error 和原文覆盖。'
                            '直接复用本版已审的纸面分镜、预剪和原片时长计划，不重排、不重复登记。'
                            '有出入先查明版本和受影响范围，不能照搬旧结论。')
        elif paper:
            registration = _paper_instructions(pid, current)
        else:
            registration = (f'用 `segment {pid} --position <序号> --title <标题> --start <秒> --end <秒> --script-id {current}` 按顺序从 0 连续覆盖全稿。'
                            f'核实每段版本后用 `segment-script {pid} <段落ID> <连续原文文件> --version <段落版本> --script-id <段落剧本ID> --source-start <原文起点>`。'
                            '保留全部非空内容。跨段拆拍先查 guide 的 --shared-beat。全部登记后只需再取一次制作稿核对 manifest 和 manifest_error。')
        return start + creative_instructions(stage,pid) + f"""1. 全稿及分拍取 {read}。用原文 source 和 beats 的 Python 字符范围 source[start:end]，不用正则拆剧本。自动编号不改原文。需要调整切分先查 guide 的 --starts。核对全稿与 project.json。新制作先拟定全片 creative-settings（仅 style、characters、story_mode、audio_mode）与 creative（version=1，story、characters、beats），此时只做设计。已有预剪沿用其中的整集演法与声画。
2. {registration}
3. 沿用这些角色编号和拍法，对原文与设计一次核对，只复审修过的阻断项。改稿和影响分析先查 guide。
4. 通过后只提交必要的改动，先设置再交接。在 creative 的 note 写明检查范围和修复依据。两者分别用 `<命令> {pid} <文件> --script-id {current} --expected-sha256 <相应原文件摘要> --note <依据> --request-key <唯一ID>`。creative.json 不存在填 missing，script_sha256 取制作稿 sha256。不得擅加旁白、改已选模式或直接覆盖。读回核对一致后，用本轮 creative 事件 id 报剧本 done，段落和版本均填 null。无变化不重写凑回执。计划与镜号未稳定前不重复登记引擎通过，最终检查见分镜清单。"""
    if not target or target.get('stage') != '分镜':
        return start + _steps(pid, stage, project.get('api_seconds'))
    sid, version, script = target['id'], target['version'], target['script_id']
    scope = f'--version {version} --script-id {script}'
    seconds = project.get('api_seconds')
    incremental = (seconds and project.get('paper_cut') and not project.get('single_run')
                   and any(s.get('paused') for s in project.get('segments', [])))
    selected = ' --shots <本段按片序连续的全部引擎镜号>' if incremental else ''
    diagnostics = (f'运行 quality.py validate <引擎项目目录> --stage director{selected} 和 '
                   f'quality.py audit-prompts <引擎项目目录>{selected}，逐条处置。其他段未完不能冒充全片通过。')
    timeline = ('本轮把制作稿结果一次存为工作快照，按段提取所需字段，版本或镜表有变化再读取。'
                '核对 production_scope、paper_cut 和 duration_plan，按段 ID 查 registered_shots 的已登记序号及镜号，与引擎 shots.json 对照。'
                '计划不代表已登记，已登记不重复创建。全片结构和相邻交接计划就绪后再登记整段分镜通过，避免新邻镜使审查失效。'
                '若已通过实际镜号及交接核对，不重写全片结构。缺少时按段用 shots 和 storyboard 各批量补一次，使用对应段的 ID、版本和剧本 ID。'
                '暂停段仅补结构，characters 使用全片角色 ID，无人镜用空数组。'
                '精修只做本轮开放目标，逐镜核对原文和两侧真实邻镜，不跨过暂停段接切。'
                if incremental else '')
    timing = ('按 paper_cut 复核表演，原片以 take_list 为起点，跨机位或跨空间不得合并，长镜可拆开。本段所有原片剪入时长之和必须等于本段时间窗，同拍拆镜填连续 beat_part，跨段拆拍按 shared_parts 填 beat_part'
              if seconds else '核对段内实际剪入时长之和（有 edit.in/out 按窗口），同拍拆镜连续填 beat_part 的 index/count')
    return start + creative_instructions(stage,pid) + f"""1. 当前段原文取 context 的 segment_scripts.get("{sid}")，scripts 可能为空。缺失时核对该段绑定版本，不拿新版替换旧段。全片清单和制作稿用 {read}。核对 manifest_error、该段 required_beats、shared_parts、beat_aliases、review_reason 及两侧交接。context.reviews 中分镜 pass 且 binding_current 为真、证据仍适用时复用；内容或相邻交接改变后，复审受影响项和整段。跨段、调整顺序、撤回或过期需查 guide。
2. {timeline}{_register_shots(pid, sid, version, script, api_seconds=seconds)}
3. 构思改动前原样保存 shots.json 基准及其 SHA256。新镜先用该基准，不能对尚未写入引擎的新镜请求 storyboard-snapshot。写前逐镜核对 seconds、characters、dialogue 中原句与 at/until、说听关系、动作接切，保留完整台词。{timing}。仅写本段镜号到创作字段的映射。`storyboard {pid} {sid} <分镜文件> {scope} --base-storyboard <基准文件> --expected-sha256 <基准摘要> --note <依据> --request-key <唯一ID>`。新片或元数据不符时加 --metadata <文件>，填 script_sha256（取制作稿 sha256）和 required_beats。严禁直接改引擎。
4. 逐镜落实 purpose、visual、action、camera、start_state、end_state、原台词、beat_refs 及 performance、cinema、sound、execution 和对白表演。核对实际写入，按角色原速试演并随手记录影响观众理解的问题。读回 context.rehearsal，beats 用原片秒，handles 是剪点外头尾帧，tail_frames 是末个已排动作或对白到切点的帧数，source_spare_frames 是全段计划原片超出目标的帧数。核对谁看见、谁先开口、谁改变主意，重叠或无余量时保护表演和反应。动态档可在首拍前按需增加源片余量，固定档遵守给定长度。不得改变已授权、已提交的请求。{'先核对两侧纸面接切，计划就绪后再做下列选段检查。' if incremental else diagnostics}
5. 核对引擎 shots.json 中的全片真实镜号及顺序，稳定后才配置制作计划。仅在看板登记镜号还不够。brief 含 format、audience、promise、dramatic_engine、review_route、非空列表 must_have 和 forbidden，有产品操作才列 product_shots。handoffs 按相邻镜对填 from、to、type、time_space、character_eyeline、action_props、visual_bridge、sound_bridge、orientation_cue。type 只能用 continuous、time_jump、location_change、parallel、flashback、montage。`production-plan {pid} <计划文件> --script-id {current} --expected-board-sha256 <当前分镜摘要> --request-key <唯一ID>`。有效计划不重写。
6. {'核实计划后' + diagnostics if incremental else '计划写入后重跑 audit-prompts。'}复用前面的试演，只复核有改动的接点。在最终计划上用 quality.py binding <引擎项目目录> --stage script 取绑定。核对真实创作报告和当前有效通过记录。无有效记录时对照全稿和 brief 完成复审，用 `engine-review {pid} --script-id {current} --stage script --report <报告文件> --note <依据> --request-key <唯一ID>` 登记一次。绑定失效必须复审。仅全片导演审完后才同法以 director 登记全片结论。证据覆盖全部节拍或镜号，不能以局部代替全片。
7. 逐镜 `review {pid} {sid} --stage 分镜 {scope} --shot <镜头ID> --verdict <结论> --evidence <证据> --job-id {job['id']}`，再去掉 --shot 审整段和相邻接切。仅实际通过并满足条件才 `advance {pid} {sid} --stage 首帧 --version {version} --job-id {job['id']}`。核实回执。"""


def creative_instructions(stage, pid):
    if stage not in STAGES:
        raise ValueError('无效制作阶段')
    return scene_craft(stage) + _execution_instructions(stage, pid)


def _execution_instructions(stage, pid):
    callback_evidence = ('有 callbacks 时，两端各在上述四项任一 evidence 中以 ref、剧本原文 quote 和 observation '
                         '说明当时观众可推断什么。排演短语不能代替剧本引文。\n')
    if stage=='剧本':
        return ('从已排好的戏里取依据，直接沿用本轮创作取舍。检查两个人的反应互换后是否仍成立，若成立就核对各自动机。'
                '试想拿掉关键选择或新信息，结尾含义若不变，先查因果。静景也可由声音改变处境。仅在授权范围内修订。定稿后单条读不下就调整切点，保留原话、犹豫和回应。'
                '仅当 project.json 的 film_review=1 时，按 film-story.md 在 creative.story 补 expectation（转折前预判）、effect（题材及预期感受）、arc（hook、turn、payoff 对应有序 B 编号，允许同拍）。'
                '新项目 project.json 的 creative_version=2，按 writing.md 在原 checks 的 hook、causal_escalation、emotional_payoff、story_engagement 证据内补对应拍的原文 quote，最后一项同条写 misreading。沿用当前版有效依据，不重复评议。'
                + callback_evidence)
    if stage=='分镜':
        return ('仅 film_review=1 按 film-story.md 先对照 story.arc 按观众看到的顺序排戏。hook、causal_escalation、emotional_payoff 的剧本引文 ref 分别对准 hook、turn、payoff。'
                '先排刺激、察觉、选择和后果，再决定在哪里切。优先同镜保住关键动作与反馈。改变判断的瞬间要看得到那张脸或能替代表情的细节，写出眼神或手上动作怎么变，别只报情绪。每次切镜要带来新的信息、角度或关系变化。每镜 cinema.focus 从 visual 或 cinema.staging 摘取，并写进 prompt 画面。每人的 performance.behavior 用 prompt 非台词原词。'
                '关键拍的 cinema.reveal 只写本镜承担的 hook、turn 或 payoff，值取对应 cues、对白、保持画面或声音原词。按 directing.md 核对实际可见时序和剪入区间。'
                '新项目 creative_version=2 在原 execution.cues 按原片秒数顺序写 [{"at":0,"until":0.7,"cue":"她按灭屏幕"}]，cue 写可见动作，自动展开时可用 play 引用表演，按实演顺序穿插原声对白，写明说话人。静景或纯对白用 []，若起止描述不同，execution.hold 引用正文中保持不变的画面。'
                '连续镜 handoffs[].action_props 开头写「接动作」或「独立起势」。接同一次动作、接触结果或道具状态变化必须写接动作，稳定场面内可独立开拍的反打才用独立起势。连续镜 handoffs[].match 用两边 prompt 画面指令与前镜 end_state、后镜 start_state 共用的可见短语。时间跳跃等明确写真实切换类型和定位线索。'
                '剧情后果不要写入全局 style。图生视频由首帧定造型，本镜只写现场能执行的动作、声音及原对白。'
                '非零 edit.in 必填 edit.out。原片秒数按模型要求，成片按保留帧数。有 beat_aliases 时用看板受管审查核对旧段编号，独立命令只识别原号，勿改写未变镜头。按 directing.md 排演。用 quality.py audit-prompts 的 shots[].prompt 核一次说话人、持物手和收声位置。'
                '同时提交剧本报告时，v2 还须在 hook、causal_escalation、emotional_payoff、story_engagement 各一条 evidence 内附原拍 quote，最后一条附 misreading，按 writing.md 复查。'
                + callback_evidence)
    if stage=='首帧':
        return ('按竖屏或横屏实际观看大小看第一眼落在哪里，脸、手和关键物件是否抢焦、遮挡或提前泄底。确认取景给后续动作、受力目标与表情留得下空间。把相邻镜按片序放在一起看。核对进入下一镜前手、道具、视线和接触点能否从上一镜实际到达，'
                '对照最终 audit-prompts 请求和 context.rehearsal 依次在图上找演员、视线目标、施力点与落点。首帧若已泄露后果或表情已演完，回到起势修复再审。区分此刻已有与稍后出现的结果。首帧只能证实起势，动作是否完成需要看原片。\n')
    if stage=='视频':
        return ('首拍沿用有效的分镜和首帧核对结果。回片先看人物、动作和对白有无明显错误。'
                '只在影响剧情时定位原片秒数。连续镜比较实际出入点，缺邻镜先留待核。发现缺口保留原片，不按原剧本臆测通过。\n')
    return (f'先用引擎 scripts/edit.py <引擎项目> --plan-only 查看现有候选入出点。按 nc-drama-post 与 editing.md，'
            '比较已有原片，按实听保留整句台词和尾音，保护改变观众判断的反应、动作后果和用户要求的片长，试算 --plan-only --decisions <JSON>。'
            f'确有改善且本轮允许时只用 preview {pid} --decisions <JSON> --request-key <固定选剪ID> 做一版。'
            '保留原片及粗剪。缺动作或无法实听不能靠截掉关键拍、补帧或重拍补救。\n')


def guide(project_id, stage, *, api_seconds=None, duration_mode='fixed'):
    # The offline command cannot look up the project. Keep both cases explicit.
    if duration_mode == 'dynamic':
        timing = clip_timing(15, duration_mode)
    elif api_seconds:
        timing = clip_timing(api_seconds)
    else:
        timing = ('先核对 context。duration_mode=dynamic 时，' + clip_timing(15, 'dynamic') +
                  '仅固定模式已设 api_seconds 时，' + clip_timing('api_seconds') +
                  '未设时按项目 duration 的全片目标时长规划。')
    return timing + '\n' + _steps(project_id, stage, api_seconds)


def _steps(project_id, stage, api_seconds):
    return creative_instructions(stage,project_id)+_guide(project_id,stage,api_seconds)


def _guide(project_id, stage, api_seconds):
    """CLI-readable operating details. Reading this text requires no service or credentials."""
    if stage == '剧本':
        from .production_script import WORKER_GUIDE
        return WORKER_GUIDE + '\n' + '常规 api_seconds 项目首次规划时，' + _paper_instructions(project_id, '<正式剧本ID>') + f'''仅旧版总时长项目或单次执行创建段落时 `segment` 必须提供正式剧本 `--script-id`；创建镜头时 `shot` 必须提供创建时的段落 `--version` 和该段 `--script-id`。如果版本已变化，先重新读取并核对，不能把旧工作写入新版本。拆分每个段落时，把对应的剧本连续原文保存到项目内临时文本文件，通过 `segment-script {project_id} <段落ID> <原文文件> --version <段落版本> --script-id <该段绑定的剧本ID>` 登记；必须逐字来自该版本，不得把全剧冒充某一段。无法确定范围时留空并报告，先完成可做的其他工作。
核对完整剧本后如需更新 shots.json 的剧本摘要或 required_beats，可将 `script_sha256` 和 `required_beats` 写入单独 JSON 文件并给 storyboard 命令增加 `--metadata <文件>`；服务会核对当前项目制作稿的实际 SHA256 和 B 编号顺序。未受影响段落可能仍绑定旧版剧本：命令的 `--script-id` 使用该段状态中的 script_id，元数据使用已同步的当前项目剧本；不能把两者混为一谈。元数据绑定不代表分镜或创作审查通过，仍须记录真实 review。
创作交接 `creative.json` 应由你根据实际剧本和人物认真设计，不能填充占位内容冒充通过。将完整 JSON 保存到项目内临时文件，用 `python3 -m video_flow.cli creative {project_id} <文件> --script-id <当前正式剧本ID> --expected-sha256 <当前creative.json的SHA256；不存在写missing> --note <原因> --request-key <唯一请求ID>` 交给服务写入；人物和节拍需与当前引擎人物及正式剧本一致。该操作不自动通过创作审查；写入失败或结果不明先检查事件，不能绕过服务直接覆盖。
新增或修改人物、风格及用户已选择的叙事／声音模式时，先读取引擎 project.json 和其 SHA256，将仅含 style、characters、story_mode、audio_mode 所需字段的 JSON 保存到项目内，用 `python3 -m video_flow.cli creative-settings {project_id} <文件> --script-id <当前正式剧本ID> --expected-sha256 <project.json的SHA256> --note <原因> --request-key <唯一请求ID>` 写入。对人物局部修改，先比较所有段落和相邻衔接，在 note 记录影响判断，并用 `--affected <受影响段落ID...>` 传入完整范围；明确无影响可单独写 `--affected`，不确定时省略该参数按全部处理。全局风格和声音模式变更始终影响全部。创作交接 `creative` 命令同样支持 `--affected`，须按内容实际影响审慎判断。该接口保留同 ID 人物已有参考图，不能用它修改供应商或参考图；人物和语音设计须符合用户要求，不擅自添加旁白。
仅当 `script_impact_pending` 为 true，先用 `context {project_id}` 保存原始 impact_fingerprint 和全部 segment_versions 映射（单独存为 JSON 文件）。按 script_impact 的 base_script 和 script_id 在 scripts 中比较两版正文，按需逐段读取 context，核对共享人物、场景与相邻接切。执行 `python3 -m video_flow.cli script-impact {project_id} --script-id <当前正式稿ID> --note <比较理由> --affected <受影响段落ID...> --segment-versions <原始映射文件> --impact-fingerprint <原始摘要>`。冲突时重新比较。保留无关段落及已有素材，重新设计受影响段落并更新所需首帧。影响分析完成前禁止提交视频，不重复创建段落。
自主修改剧本前运行 `python3 -m video_flow.cli revision-context {project_id} > <项目内快照JSON>`，记录当时全部段落版本及创作输入；比较剧本、素材与相邻接切后，调用 `python3 -m video_flow.cli revise {project_id} <新版剧本文件> --base-script <快照中的base_script> --context <快照JSON> --note <修改说明> --affected <受影响段落ID...>`。若快照过期，重新读取并重新比较影响，不要仅替换快照后盲目重试；等待服务完成引擎剧本同步，不要直接覆盖引擎 script.md。{_register_shots(project_id, api_seconds=api_seconds)}'''
    if stage == '分镜':
        return _register_shots(project_id, api_seconds=api_seconds) + '\n' + f'''仅旧版总时长项目或单次执行创建段落时 `segment` 必须提供正式剧本 `--script-id`；创建镜头时 `shot` 必须提供创建时的段落 `--version` 和该段 `--script-id`。如果版本已变化，先重新读取并核对，不能把旧工作写入新版本。拆分每个段落时，把对应的剧本连续原文保存到项目内临时文本文件，通过 `segment-script {project_id} <段落ID> <原文文件> --version <段落版本> --script-id <该段绑定的剧本ID>` 登记；必须逐字来自该版本，不得把全剧冒充某一段。无法确定范围时留空并报告，先完成可做的其他工作。
调整已有段落顺序、标题或时间时先回退受影响段落，再将调整数组保存为 JSON，使用 `timeline {project_id} <文件>`；每项包含 id、version、script_id、position、title、start、end。顺序或时间变更后必须重新核对并登记该段剧本原文，即使原文未变化也需重新登记。调整同段镜头顺序或标题使用 `shot-order {project_id} <段落ID> <文件> --version <版本> --script-id <剧本ID>`，JSON 每项包含 id、position、title。批量提交可交换序号；操作后或看到 `timeline_sync_pending` 时，重新读取版本，更新引擎分镜并实际核对时间、镜头顺序及衔接，再用 `timeline-sync {project_id} --segment <已核对段落ID> --note <具体核对证据>` 分段登记（全部核对完成也可省略 --segment）；该接口只自动核对镜头顺序，不能代替时间和创意审查。保留已有 ID 和素材。
创建或修改已在看板绑定的镜头分镜正文时，先处于分镜阶段，读取最新段落版本，将引擎 shots.json 原样复制为项目内基准文件并计算该副本的 SHA256；将仅包含本段镜号和需要写入的创作字段的 JSON 对象保存到项目内，例如 {{"S001":{{"action":"修改后的动作"}}}}，然后调用 `python3 -m video_flow.cli storyboard {project_id} <段落ID> <JSON文件> --version <版本> --script-id <剧本ID> --expected-sha256 <基准文件SHA256> --base-storyboard <基准文件> --note <原因> --request-key <唯一请求ID>`。其他段落变化时，服务仅在本段、相邻镜头、顺序和共享设定均未变时合并；仍须实际核对段落与前后接切。不要直接改写引擎分镜；版本或摘要冲突时重新读取并审查。结果不明先检查事件记录，不能盲目重发；完成后重新审查镜头与段落。
也可用 `python3 -m video_flow.cli storyboard-snapshot {project_id} <段落ID> --version <版本> --script-id <剧本ID> > <快照文件>` 取得服务核对的分镜基准，再将上述命令中的 `--expected-sha256` 和 `--base-storyboard` 替换为 `--snapshot <快照文件>`；快照必须在构思修改之前获取，不能把别的段落或版本的快照用于当前写入。快照不授权并行修改共享文件，所有写入仍须经服务。
核对完整剧本后如需更新 shots.json 的剧本摘要或 required_beats，可将 `script_sha256` 和 `required_beats` 写入单独 JSON 文件并给 storyboard 命令增加 `--metadata <文件>`；服务会核对当前项目制作稿的实际 SHA256 和 B 编号顺序。未受影响段落可能仍绑定旧版剧本：命令的 `--script-id` 使用该段状态中的 script_id，元数据使用已同步的当前项目剧本；不能把两者混为一谈。元数据绑定不代表分镜或创作审查通过，仍须记录真实 review。
正式自动制作进入首帧前，先完成当前剧本的创作交接，并为该段每镜填写有实际内容的 purpose、visual、action、camera、start_state、end_state 和 beat_refs。创作节拍、分镜元数据必须与当前剧本一致；每镜 beat_refs 必须引用当前剧本中的节拍且不能重复。逐镜完成分镜 review 后，再复核整个段落及相邻交接并记录整段 review。不得用占位文字冒充设计；其他段未完成不影响本段检查。字段齐全只是基本条件，不代替专业 review 或引擎完整校验。
如启用引擎 enterprise-v1，还要按引擎 quality.py 的要求，为每个人物设计 performance，为镜头填写 cinema、sound、execution，按实际对白补充表演字段。通过 storyboard CLI 保存结构字段。新项目 scene_direction=1 原声镜省略 prompt，由服务生成含原台词的正文。其余按原方式提交实际正文。不要复制契约后缀或直接覆盖 shots.json。重新读取后运行引擎 quality.py validate <引擎项目目录> --stage director。增量模式下先核实全片交接计划，这条命令和 audit-prompts 均加 --shots <本段按片序连续的全部引擎镜号>，两侧真实接切仍须审查。其他段未完成导致全剧校验失败时，仅记录实际范围并继续处理其他段，不能声称整个项目通过。修改分镜只处理影响的镜头和接点，按原有范围登记。
引擎也需要自己的版本绑定审查：实际检查完整剧本或全片导演方案后，用引擎 `quality.py binding <引擎目录> --stage script|director` 只读取得绑定值，按照 quality.py 的检查项制作真实 report JSON（包含 stage、binding、verdict、reviewer=codex、summary、逐项 checks 及 findings），再通过 `python3 -m video_flow.cli engine-review {project_id} --script-id <当前正式剧本ID> --stage script|director --report <报告文件> --note <具体核对依据> --request-key <唯一请求ID>` 提交；竖线代表二选一。只有真正检查后且无阻断才提交 pass，不得编造依据。工作台受管自动模式下，完成制作计划及完整剧本的引擎 script 审查后，各段可按当前逐镜及整段分镜审查、表演声音契约、首帧附图凭据和相邻接切独立推进；受管视频提交时引擎会重新核对当前段，不要求其他段完成导演或首帧。只有实际完成全片导演审查时才记录全片 director；不要伪造全片通过。独立旧模式仍遵循引擎原有全片预审。请求结果不明先查询原事件和引擎记录，不盲目重发。若原事件明确为 not_started，表示引擎进程未启动；先修复启动环境并核对版本，再用同一个 request-key 重试一次。若仍无法启动则记录原因、处理其他可做工作，不得更换编号无限重试。
引擎首次提交还要求与剧本绑定的制作计划。根据实际全片镜头及邻接关系填写 workflow.py validate_plan 所需的 brief、handoffs 和每对切点的时间空间、人物视线、动作道具、画面及声音衔接，确保镜号和顺序真实；产品操作镜头在 brief.product_shots 中逐项列出。看板不要求样片、风格确认或旧版分批表。在剧本、创作交接和镜头清单稳定后，读取 shots.json 的 SHA256，将 JSON 保存项目内，通过 `python3 -m video_flow.cli production-plan {project_id} <计划文件> --script-id <当前正式剧本ID> --expected-board-sha256 <当前shots.json的SHA256> --request-key <唯一请求ID>` 写入。计划会影响引擎审查绑定，配置后再获取 binding 并重新审查；失败或结果不明先核对原事件和 workflow.json，不直接覆盖或盲目重发。仅当原事件明确为 not_started 时，先修复启动环境并核对版本，再使用原 request-key 重试一次；仍失败则记录原因并处理其他工作，不换编号无限重试。
状态中 `storyboard_review_stale` 为 true 时，表示本段或相邻交接镜头与已有分镜审查不再一致、记录缺失或分镜不可读取，旧通过记录只作历史。若已进入首帧、视频或剪辑阶段，先回退该段至分镜；有生成中视频需要用户二次确认时，不得自行代替确认，先保留问题并处理其他段落。读取实际引擎分镜，核对相邻动作和切点，修复后对受影响的段落和有旧检查的镜头重新 review，再推进；无法核实时如实记录问题，其他段落可以继续。'''
    if stage == '首帧':
        # Keep the attachment continuation and the standalone CLI guide in sync.
        return f'''{FRAME_RESOLUTIONS}
art-definitions 只保存美术定义。若本轮仅完成定义，按首帧返回 done，段落和版本均填 null，引用该写入 ID，继续首帧制作，不能当成首帧已通过。
共享参考按当前正式稿接纳，art-plan 等首帧操作的 --script-id 仍用本段来源稿。若候选标有 requires_reuse_plan，须复核后按当前稿创建复用计划，不能直接用旧计划绑定。
设计或修改角色、场景、道具和首帧资产条目时，读取 assets.json 的 SHA256，将定义写入项目内 JSON 数组，通过 `python3 -m video_flow.cli art-definitions {project_id} <定义JSON> --script-id <当前正式剧本ID> --expected-sha256 <assets.json的SHA256> --note <修改原因> --request-key <唯一请求ID>` 提交。每项包含 id、kind（character/portrait/location/prop/frame）、prompt、references 数组，可选 description、ratio；不能写入 candidates、selected。服务保留历史候选，受影响素材需重新审查。
首帧生成前先执行 `python3 -m video_flow.cli art-plan {project_id} <段落ID> --shot <看板镜头ID> --engine-asset <首帧资产ID> --version <段落版本> --script-id <剧本ID> --request-key <唯一请求ID>`，若返回 `existing_candidates`，先核对、实际查看并审查已有候选，不要因重试再次生成；绑定候选时使用候选自身返回的 `plan_id`，而不是本次新计划 ID；文件无效时记录并排查。否则按返回的提示词和参考图使用内置 imagegen；把生成结果复制到项目内后，读取 assets.json SHA256，使用 `python3 -m video_flow.cli art-import {project_id} --scope frame --script-id <该段剧本ID> --engine-asset <首帧资产ID> --plan-id <计划ID> --source-path <项目内相对路径> --expected-sha256 <assets.json的SHA256> --segment <段落ID> --shot <镜头ID> --version <段落版本> --request-key <唯一请求ID>` 导入；保留返回的 candidate_id。结果不明先核对原事件及候选，不要重复生成或更换请求编号。实际看图后，读取 assets.json SHA256 并通过 `python3 -m video_flow.cli art-select {project_id} <段落ID> --shot <看板镜头ID> --engine-asset <首帧资产ID> --version <段落版本> --script-id <该段剧本ID> --plan-id <候选自身计划ID> --candidate <候选ID> --expected-sha256 <assets.json的SHA256> --note <实际检查依据> --request-key <唯一请求ID>` 选择；选择不代替质量终审。然后通过 `python3 -m video_flow.cli art-bind {project_id} <段落ID> --shot <看板镜头ID> --engine-asset <首帧资产ID> --version <生成时段落版本> --script-id <生成时剧本ID> --plan-id <计划ID> --expected-sha256 <当前shots.json的SHA256> --request-key <唯一请求ID>` 绑定并自动登记。若版本变化，旧计划不能绑定新版；保留原文件按原版本登记历史。实际检查后确定旧图适用时，可用 art-plan 同样参数加 `--reuse --note <具体检查证据>` 创建当前版本的复用记录，再用该记录 ID 绑定；不能虚构检查或自动重拍。绑定仍需首帧阶段 review。
每次调用 imagegen 生成首帧之前，必须为该镜头建立并启动上面约定的 art 进度任务，detail 写“正在生成首帧”；确认实际发起调用后保持 running，导入候选成功后再写 completed（说明候选 ID，不等于审查通过）。如果调用结果或导入状态不明，通过 job-update 标为 unknown 并说明原因，不要写失败后立即重试；不要仅因计划创建成功就显示已经生成。发现已有可复用候选时，进度说明写“正在核对已有候选”，不得宣称正在生成。
角色、场景及道具共享参考图生成前执行 `python3 -m video_flow.cli art-ref-plan {project_id} --script-id <当前正式剧本ID> --engine-asset <参考资产ID> --request-key <唯一请求ID>`；若返回 `existing_candidates`，先核对并实际查看已有候选，不要因重试再次生成；接纳候选时使用候选自身返回的 `plan_id`，而不是本次新计划 ID；文件无效时记录并排查。否则按返回的提示词及引用使用内置 imagegen，把生成结果复制到项目内后，读取 assets.json SHA256，使用 `python3 -m video_flow.cli art-import {project_id} --scope reference --script-id <当前正式剧本ID> --engine-asset <参考资产ID> --plan-id <计划ID> --source-path <项目内相对路径> --expected-sha256 <assets.json的SHA256> --request-key <唯一请求ID>` 导入；保留返回的 candidate_id。结果不明先核对原事件和文件，不要重复生成或更换请求编号。实际看图后，先读取 assets.json 的 SHA256，通过 `python3 -m video_flow.cli art-ref-select {project_id} --script-id <剧本ID> --engine-asset <参考资产ID> --plan-id <候选自身计划ID> --candidate <候选ID> --expected-sha256 <assets.json的SHA256> --note <实际检查依据> --request-key <唯一请求ID>` 受控选择；选择不等于质量终审。完成后读取当前 project.json SHA256，执行 `python3 -m video_flow.cli art-ref-accept {project_id} --script-id <生成时剧本ID> --engine-asset <参考资产ID> --plan-id <计划ID> --expected-sha256 <project.json的SHA256> --request-key <唯一请求ID>`；服务自动登记共享参考图并绑定角色，不要重复登记。剧本变化后旧图不能冒充新版；实际检查后确定仍适用，可通过 art-ref-plan 加 `--reuse --note <具体证据>` 创建新版复用记录，再用该记录接纳。保留旧图，不能虚构检查或为流程通过而重拍。
图片计划返回 `uncertain_art_jobs` 时，这些只是可能相关的中断线索，不证明图片请求已提交。用其 `codex_job_id` 查项目 drafts/codex-<ID>.jsonl、已有候选和实际文件，判断是否涉及当前图片；不要盲目重复结果不明的同一生成。查不到结果时记录该图片待核实，并继续无关工作；能确认无关时不阻塞。所属 Codex 已确认结束且实际核对到结果后，使用 `python3 -m video_flow.cli job-update {project_id} <美术任务ID> --state completed|failed|cancelled --detail <具体证据>` 记录适当结果（竖线为三选一）；不得把没有证据的任务标为完成。
已有候选不等于必须一直复用：若当前版本所有可核对候选都有明确的阻断问题，应记录每个候选及观察证据、保留旧文件，并在确认没有相关生成任务结果不明或仍在运行后，针对具体问题修正美术设定或提示词，按最新计划生成一个新候选，导入后由观察流程复查。若候选可用性或在途任务无法确定，先记录待核实并处理其他工作，不能把不确定当作失败而重拍；不得仅因为有历史候选就停止修复，也不得为了催进度无限重试。共享参考图同样遵循此规则。观察只用于支持问题定位，不能冒充视觉质量通过。
共享角色、场景或道具参考图候选尚未批准时，可使用 `python3 -m video_flow.cli visual-reference {project_id} --script-id <剧本ID> --engine-asset <美术资产ID> --candidate <候选ID> --plan-id <原参考图计划ID> --request-key <唯一请求ID>` 发起附图观察。可在当前段 context 的 visual_index 核对关联参考图，按观察编号运行 visual-check {project_id} <观察ID> --details 查看对应结果，只描述可见内容，不构成图片审批，不得冒充亲自看过。
候选图尚未批准或绑定时，先查当前段 context 的 visual_index 及请求状态，按观察编号用 visual-check {project_id} <观察ID> --details 核对输入、绑定、观察内容和不确定项，优先复用仍匹配当前候选及版本的观察；需要观察时调用 `python3 -m video_flow.cli visual-observe {project_id} <段落ID> --shot <镜头ID> --version <版本> --script-id <剧本ID> --engine-asset <美术资产ID> --candidate <候选ID> --plan-id <原计划ID> --request-key <唯一请求ID>`。服务对相同输入复用结果，不得为催进度重复发起。结果是对图片及相关参考图的描述，不能直接视为质量通过；结果不明时检查事件，不能重复启动。不能仅凭文字观察冒充本会话实际看过图片；仅在本会话直接查看当前绑定首帧和必要参考、确认没有阻断或关键不确定项时，可关联附图凭据记录逐镜 pass。普通首帧无整段记录时可直接推进。已有整段问题或定向修图才复查相关接点。没有足够证据时标记 uninspected；模型判断不保证实际画面完全正确。'''
    if stage in ('视频','剪辑'):
        first_shoot = f'''视频首拍仅在当前任务允许制作时执行。先查 progress 和 context 的 frame_handoff、镜号、素材、任务与引擎记录。视频版 reviews 为空不代表上一版首帧未审。frame_handoff 是已交接凭据的索引，提交仍须过引擎预检。不要仅因升版回退、重画或重审。
接动作包括跨场衔接同一动作的情况，单纯的前后呼应不新增首拍依赖。仅后镜首拍前必须核对本轮附带的前镜原片出点和本镜首帧，按附图说明填写 --match-note。缺前镜时先做其他独立镜，前镜仍在途用 waiting_provider 和实际前镜任务 ID，跨段填前镜段落与版本或均填 null，等待回片不标 blocked。若本段仅剩前镜未拍的依赖镜且无在途任务，交回 waiting_dependency，列本段待拍后镜的看板镜头 ID，勿伪造任务。前镜失败或错位则记录原因，保留原片。严禁以预计动作或静态分镜代替回片。
对获准首拍且没有任何历史视频、任务或待核回执的镜头，同段及跨段独立镜逐一登记并提交，不等待其他镜回片，由服务限制并发数。用 `job {project_id} --kind video --segment SID --shot SHOT --segment-version V --script-id SCRIPT --request-key video:SID:V:SHOT` 登记，SID、SHOT、V、SCRIPT 分别替换为段落 ID、看板镜头 ID、当前段落版本和段落剧本 ID。再用 `submit {project_id} JOB` 提交返回的任务 ID。不要用本轮 Codex 编号作首拍幂等键。
已排队、在途或不明的请求不重发。等待供应商时以本轮全部已提交的任务 ID 交接 waiting_provider，跨段时段落和版本均填 null。已完成的用原片，失败的记录原因，不重拍。仅复核下载、受限复审或剪辑任务一律不进行首拍。
''' if stage=='视频' else ''
        return first_shoot + f'''预览导出后使用 `python3 -m video_flow.cli av-review {project_id} <预览素材ID>` 读取实际清单和问题。检查每一对接切前后一秒，对照出入动作、眼线、道具与声桥。检查完整原句、实际发声人、口型起止、听者反应和尾音。优先比较已有同镜候选和无对白剪点，不能用叠化遮掩换脸。原始相邻画面、声音不齐时标待检查。报告中的 planned 为计划时窗，自动转录、口部变化和音量无法证明同步。审片问题只定位和建议，不构成任何付费重拍、改选片或重新提交的授权。
视频阶段复用已有结论，只对新回片和实际问题留一次记录。结果齐备无在途时推进剪辑，不为重复的逐镜、整段核对停工。后台完整视听审查尚未验证，不能自动记录视频或剪辑通过，也不能自动标记正式完成。将无法核实的运动和声音标为 uninspected；允许按规则继续剪辑并生成带问题的预览。'''
    raise ValueError('无效制作阶段')


def build(project, job, production, engine, *, stage=None, focus=None):
    if stage is None:
        stage, focus = task_scope(project)
    # A paused first pass can have a full timeline but no creative handoff yet.
    if (stage == '分镜' and project.get('api_seconds') and project.get('segments')
            and not project.get('single_run') and not project.get('shots')
            and (not project.get('paper_cut') or not project.get('creative_ready'))):
        stage, focus = '剧本', []
    project_id=project['id']
    job_id=job['id']
    primary = next((s for s in focus or [] if s.get('target')), None)
    context_command = f'context {project_id}' + (' '+primary['id'] if primary else '')
    writing = stage in ('剧本', '分镜')
    seconds = project.get('api_seconds')
    instructions = _checklist(project, job, stage, primary) if writing else _steps(project_id, stage, seconds)
    guide_flag = f' --api-seconds {seconds}' if seconds else ''
    if seconds:
        mode = project.get('duration_mode', 'fixed')
        if mode == 'dynamic':
            guide_flag += ' --duration-mode dynamic'
        fixed = '' if mode == 'dynamic' else f'每条原片 seconds 固定为 {seconds}，'
        instructions = (clip_timing(seconds, mode) + fixed +
                        '用 edit.in 和 edit.out 指定原片内的剪入范围，'
                        '例如中间一条可只保留 2 秒反应。保护完整原声对白和动作。'
                        'duration 和 target_seconds 记录预剪片长，0 表示尚未排演，不据此删戏。\n') + instructions
    elif writing:
        instructions = '按项目 duration 的全片目标时长规划。\n' + instructions
    if project.get('single_run'):
        preview_rule=('本次只做一段一镜。视频提交已排队或正在生成时，返回 waiting_provider 等待本机交接。'
                      '不要用占位片结束运行。视频已下载时按实际结果记录待检查项，再调用 preview 导出一次本地预览。')
        delivery_rule=('禁止申请视频重做、重试、切换模型或自行解除暂停。'
                       '已确认的失败、无法解决的阻断和不明结果分别报告 failed、blocked、unknown，并停止工作。'
                       '仅完成本轮正常附图交接或等待供应商时不视为失败。')
    elif writing:
        preview_rule = ('按自动模式复用已完成成果，按段交接。本机会按时间轴为确定的输入安排临时预览，不要另起重复剪辑。'
                        '进入其他阶段前读取对应 guide 和专业技能。')
        delivery_rule = ('禁止自动重拍、改号重发、创建 video_retake 或自动切换模型。'
                         '保留旧片和未决任务，遇到问题先查原事件。进入视频或剪辑阶段前核对自动模式的重做和交付规则。')
    else:
        preview_rule=f'''先检查 AutoDrama-Lite 自动模式和实际能力，规划段落、顺序和衔接；复用已确认的同版成果，按当前范围交接。 视频阶段允许保留未通过或未检查的结论，在该段各镜头已有结果或明确失败记录且无在途任务时推进剪辑；保留问题并使用最后可用版本或占位，不得伪造通过。等待视频或部分段受阻时，本机会按时间轴为确定的输入安排临时预览，不要另起重复剪辑。选择不明确、预览失败或需要审片时，再核对输入和现有任务。完整剪辑和审片仍须按实际素材完成。'''
        delivery_rule=f'''镜头已有视频或未决请求时禁止自动重拍、改号重发或自行创建 `video_retake`。保留旧片并说明问题，继续其他可做的段。用户可在段落详情对具体镜头核对来源和规格后发起重做。Grok 模型被供应商拒绝时，可用 `python3 -m video_flow.cli model-availability {project_id}` 只读核对账号模型列表，不要自动更换用户指定的模型。
同镜头同一问题最多重做两次，历史手动和自动共用次数。到达上限后复用已有结果并注明原因，禁止另造问题编号。手动重试必须由用户重新确认。
回退或剧本变更后，旧视频不会自动算作当前版本的结果。如果核对后决定复用，先用 `asset --kind video` 按当前段落版本和剧本 ID 登记原有项目内文件，再记录实际的视频审查；不得编造生成或视听通过。整片预览仍可使用旧版或占位，保留问题说明。
导出预览后读取其素材记录中的问题：若有拼接时长偏差、段落时间空隙或重叠，比较当前分段、镜头实际长度和剪辑清单，修复可在现有素材与授权范围内解决的问题并重新导出；不能解决的保留具体原因。当前引擎按镜头顺序串接，时间重叠不会自动实现叠化；不要声称已实现未制作的转场或视听审查。
预览命令若提示任务已创建但启动失败或结果不明，先用返回的任务 ID 核对状态；确认仍为 queued 且已修复原因后，使用返回的相同 request-key 重试，不要另建任务。若已运行、已完成或状态不明，先核实原任务，不要盲目重复启动。\n'''
    if any(s.get('paused') for s in project.get('segments',[])):
        allowed = [s['position'] for s in project['segments'] if not s.get('paused')]
        preview_rule = (f'当前仅开放段落序号 {allowed}。以 progress 中的实时 paused 为准。'
                        '全片统一设定、原文节拍、真实镜序和相邻 handoffs 保持完整。'
                        'context.production_scope.mode=incremental 时，复用已核实的预剪、创作交接和制作计划，'
                        '仅补暂停段缺失的镜号、标题、seconds、edit、beat_refs、characters 和必要的 beat_part、start_state、end_state。'
                        '已有内容不覆盖，不精修暂停段。恢复时只补缺失或失效的工作，变动处连同真实相邻接切复审。'
                        '暂停段不得登记分镜通过、推进阶段、生成或提交任何素材。'
                        '接动作依赖暂停段尚缺的实拍前镜时明确报告所缺镜号，继续其他独立镜，不得越界、代拍或放宽审查。'
                        '开放段视频复审后推进到剪辑即停。存在暂停段时不自动剪整片，不做占位预览，不自行解除暂停。')
    return f'''你是短剧制作负责人。项目目录 {project['path']}，项目 ID {project_id}，正式剧本版本 {job['script_id']}。
引擎目录 {production}。通过本机项目服务读取当前状态；项目正式剧本可能已更新，但影响分析确认未受影响的段落可保留各自的旧剧本版本。对段落操作必须使用该段当前 script_id 和 version，不得仅因它们不同于项目正式剧本就跳过或重做；共享剧本和创作元数据使用当前项目正式剧本。在 {ROOT} 运行 `python3 -m video_flow.cli {context_command}` 并使用该 CLI 记录段落、镜头、review、素材和阶段。使用本次启动指令中的运行范围和交接协议。
先读取 {engine}/skills/nc-drama/SKILL.md 和其中的自动制作模式规则；执行对应专业工作前读取 {engine}/skills/nc-drama-script/SKILL.md（剧本）、{engine}/skills/nc-drama-director/SKILL.md（分镜）、{engine}/skills/nc-drama-art/SKILL.md（美术）、{engine}/skills/nc-drama-review/SKILL.md（审查）或 {engine}/skills/nc-drama-post/SKILL.md（剪辑及声音）。遵循已确认的自动模式约定、用户需求与项目状态；每阶段应真实检查对应产物，不以读取规范代替 review。
每次开始新的图片生成、引擎写入、视频请求或下一段制作前先用 progress 核实项目及对应段落状态。若 `automation_enabled` 为 false、项目暂停、进入讨论或版本改变，停止启动新工作，只登记已经完成的结果并退出。某段 paused 为真时停止该段新素材和阶段推进，有暂停段时不得自动导出全片。已经开始的请求不能撤回。
{preview_rule}
分镜先设计接切。逐对记录上镜最后动作与下镜第一动作、视线与站位、左右手及道具朝向、前后光源和空间锚点。连续动作只发生一次，时间或地点跳转要有可见依据。每句明确原话、说者和听者、画内或同场画外、反应留白。不要用固定镜长硬切台词，不要把说话者与听者的嘴部要求写反。
为了让看板实时显示你在处理的段落，开始某段分镜、美术或审查前，先通过 CLI `job {project_id} --kind director|art|review --segment <段落ID> --segment-version <段落版本> --script-id <该段剧本ID> --request-key progress:{job_id}:<唯一标识>` 创建对应任务（竖线表示三选一，不是字面参数），可按需加 `--shot <镜头ID>`；视频任务同样必须携带段落版本和该段剧本 ID。再用 `job-update {project_id} <任务ID> --state running --detail <简短正在做的事>` 登记开始。实际完成后登记 completed；失败登记 failed 和具体原因；暂停或中断时不要冒充完成。每次新工作使用新的唯一标识，同一次重试复用请求 ID 并先核对状态。状态记录是工作过程，不代替阶段 review。视频及剪辑任务只能走已有专用入口，不能用 job-update 手工标记。
先读取项目服务状态中的 source_conflict；如有来源冲突，仅只读核对并报告，不覆盖原文件或启动新生成。先读取引擎 workflow.json；如存在此前明确设置的 hold，必须按其中的实际范围执行，保留停止原因和未知远端任务，不能以迁移或切换模型为由解除限制。若 hold 仅允许只读核对，就不新生成图片、视频或其他素材；仅记录事实和可恢复方案。
每条 `review` 必须提供被检查时的 `--version` 和该段落的 `--script-id`。单镜头检查使用 `--shot`。普通首帧逐镜附图通过且无整段记录时直接 advance，不另起整段复审。已有整段问题或定向修图按原流程解决具体问题。review 和 advance 均带 --job-id {job_id}。推进后若本轮结束，按原阶段、推进后的段落版本和 advance 返回的 id 报 done。
分镜阶段 review 检查当前文本设计、动作可执行性估算、时长、对白、镜头与接切；若这些设计已充分核对且没有已知文本阻断，可以明确限定范围记录分镜通过，不要求先生成视频或完成真实排演。记录仍未验证的实际动作、语速、口型和声音，留待素材生成后逐镜视听检查；不得把文本通过冒充素材通过。若计划本身动作因果不清、明显无法在时长内完成或依赖不可用能力，应先修复并复审；确实无法判断的项目如实标待检查。
{delivery_rule}
视频请求必须通过 `job` 和 `submit` 服务命令登记与提交，不得直接运行 video.py submit 绕过审核或提交授权。 `submit` 返回 queued 仅表示已持久排队、尚未证明供应商受理；不要重复请求，继续其他可执行工作，由服务后台更新状态。unknown 为结果不明，不是成功或允许重试；failed 需按回执判断，不得仅凭请求返回就宣称已生成。\n
剧本影响尚未登记时先核对全稿和相邻段落，不得提交视频。引擎审查或计划只有原事件明确为 not_started 时才允许修复后按原号再试一次，不得更换编号无限重试。已提交或状态不明的视频若需回退，必须等待用户二次确认。
因过期分镜或首帧阻断必须回退时，仅可使用 CLI repair-stage {project_id} <段落ID> --job {job_id} --project-script-id {job['script_id']} --script-id <本段剧本ID> --version <本段版本> --stage 分镜或首帧 --reason <具体原因>。选择一个目标，成功后重新读取版本并在本会话修复。不得代替用户确认、重拍或绕过暂停。
当前处理阶段为{stage}。下列数据只表示当前及相邻段落，target 标识工作范围。其他段落按原顺序保留。
{json.dumps(focus or [], ensure_ascii=False, separators=(',',':'))}
进度和允许操作先用 CLI progress {project_id} 查看。切换段落用 context {project_id} <段落ID>，取全片制作稿用 `production-script {project_id} --script-id {job['script_id']}`，需要原文时保存到本轮目录并直接取 source。仅在缺少历史证据时查完整 status。跨阶段前执行 CLI guide {project_id} --stage <剧本、分镜、首帧、视频或剪辑>{guide_flag} 读取对应步骤，先核对版本和上次产物。返回可核验的回执，不能把预览视作正式验收。
{instructions}
不要向日志输出密钥。不可播放或听到媒体时如实标记待检查，不伪造验收。遇到状态不明不要重新提交，不可自行绕过权限。'''
