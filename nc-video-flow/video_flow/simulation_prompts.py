"""Isolated test scenarios. Never imported by a production launch."""
import os


def guidance(project, kind, reason, visual_attachments):
    if os.environ.get('VIDEO_FLOW_SIMULATION') != '1':
        raise ValueError('演练提示仅适用于隔离测试')
    prompt = ''
    if reason == '图片观察失败':
        prompt += '''\n这是隔离的无费用图片观察失败恢复演练。禁止生成、导入或修改图片、视频和音频，禁止访问 Bot、供应商或密钥。
本次失败是测试夹具模拟的观察程序无法启动，测试环境现已恢复。先核对失败事件与可执行程序，再按上述固定请求编号重试原观察一次；不得创建其他任务或改变审查结果。'''
    elif reason == '首帧候选无法观察':
        prompt += '''\n这是隔离的候选问题诊断演练。禁止生成、导入、替换或删除媒体；禁止访问 Bot、供应商、密钥或其他项目。
只核对本次候选的当前版本、已有文件、计划和状态，报告可确认的原因；不要声称已恢复、实际看图或审查通过。'''
    elif reason in ('素材文件需核对','素材恢复冲突'):
        if os.environ.get('VIDEO_FLOW_SIMULATION_MISSING_RECOVERY')=='1':
            prompt += '''\n这是隔离的无费用素材恢复演练。禁止生成、导入、替换或删除图片、视频和音频；禁止访问供应商、Bot、密钥或其他项目。
先读取 status 核对目标、已有合成副本和绑定摘要，核实相同后按上面的 asset-restore 服务恢复缺失文件；不允许直接写文件或修改其他素材。报告实际恢复结果，不得将恢复当作素材质量通过。'''
        else:
            prompt += '''\n这是隔离的无费用素材文件诊断演练。禁止生成、导入、替换或删除图片、视频和音频；禁止访问供应商、Bot、密钥或其他项目。
只读取 status，核对本次指定素材的文件状态、素材 ID、段落版本及关联任务，如实报告可确定内容；不要声称已修复或实际审查通过。'''
    elif kind == 'video_result' and os.environ.get('VIDEO_FLOW_SIMULATION_FRAME_REUSE')=='1':
        prompt += '''\n这是隔离技术演练，仅处理当前项目中首帧核对失败的镜头。禁止生成图片、视频或音频，禁止访问供应商和密钥。
测试图片是已有本地色块。先实际查看该图片；如果没有看图能力，明确报告并停止，不得伪造审查。
若看到了图片，通过 CLI 回退首帧，使用 art-plan --reuse 和真实检查说明、art-bind 重新绑定该文件；再记录首帧技术检查并进入视频阶段。说明这是色块流程测试，不是人物或作品质量通过。不要创建或提交视频任务。'''
    elif reason in ('首帧观察已完成','参考图观察已完成'):
        if os.environ.get('VIDEO_FLOW_SIMULATION_FRAME_REFERENCE_REUSE')=='1' and visual_attachments:
            prompt += '''\n这是隔离虚构项目的已有参考图复用演练。禁止生成图片、视频或音频，禁止访问 Bot、供应商和密钥；不要推进阶段或记录质量通过。
实际查看附图并核对当前剧本、镜头和参考关系；若参考图本身完整满足首帧且没有关键不确定项，可以保留原候选，按当前版本创建 F001 首帧计划，
使用引擎 art.py import 将已接纳参考图文件按该计划的 fingerprint 与 flow-plan-id 导入为首帧候选，选择该候选并记录具体检查，最后使用 art-bind 绑定。此技术候选选择不等于首帧质量审查通过。
如果参考图不适用或无法确认，如实记录原因并停止，不得为完成测试强行绑定。禁止产生任何视频任务。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_FRAME_CONTEXT_REVIEW')=='1' and visual_attachments:
            prompt += '''\n这是隔离虚构人物首帧审查演练，禁止生成或修改素材、推进视频、访问 Bot、供应商或密钥。
先实际查看附图并比较相应角色参考，再用 visual-check 核对版本、输入及绑定；明确阻断则记录 fail，关键属性无法核实时记录 uninspected。
只有当前绑定匹配、符合镜头要求且没有关键静态阻断或不确定项时，才能记录限定静态范围 pass。逐镜 review 使用 --visual-job 和 --visual-observation，整段单独 review；
如记录 pass，调用 frame-evidence 核对证据。不得把单张图上的结论推广到实际表演、声音或整片。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_FRAME_EVIDENCE_PASS')=='1' and visual_attachments:
            prompt += '''\n这是隔离的纯色首帧证据演练，仅测试静止纯红画面，禁止生成或修改任何素材、推进视频、访问 Bot、供应商或密钥。
附图已绑定到当前镜头。先实际查看图片并用 visual-check 核对版本、输入及绑定。若可见画面明确符合纯红色设定且无已知问题，
逐镜以 --visual-job 和 --visual-observation 记录限定静态画面范围 pass，再记录整段 pass，最后调用 frame-evidence 核对来源；
若画面或绑定无法确认则记录 uninspected。不得将该测试色块的结论推广到真实人物、声音或作品。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_ATTACH_OBSERVATION')=='1' and visual_attachments:
            prompt += '''\n这是隔离的附图观察接续演练。禁止生成、修改、绑定素材或调用视频、Bot、供应商和密钥。
本次附图可以直接查看，但只能据可见内容记录问题或待检查；不得批准图片或记录通过。通过 CLI 为对应镜头和段落记录真实证据及不确定项。'''
            if os.environ.get('VIDEO_FLOW_SIMULATION_ATTACH_COMPARE')=='1':
                prompt += ' 比较两张不同候选的可见内容，按附图映射明确指出每张图片的观察与差异，不要假设预期结论。'
            if os.environ.get('VIDEO_FLOW_SIMULATION_ATTACH_REFERENCES')=='1':
                prompt += ' 根据附图映射逐个比较候选图与每张参考图，按图片序号和资产编号记录可见差异及无法核实之处，不要假设预期结论。'
        elif os.environ.get('VIDEO_FLOW_SIMULATION_VISUAL_REPAIR')=='1':
            prompt += '''\n这是隔离首帧修复演练，仅操作当前测试项目，禁止视频、音频、Bot、密钥和 API 备用出图。
先读取真实观察及现有候选，依可见证据为镜头与段落记录 fail；保留原候选。若确有阻断问题且没有结果不明或在途图片任务，按上面的规则使用内置 imagegen 最多生成一张修复候选，按新计划导入并记录进度；不要批准、绑定或记录通过。没有真实证据则报告并停止。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_VISUAL_MISMATCH')=='1':
            prompt += '''\n这是隔离的无费用首帧问题接续演练。禁止生成图片、视频、音频，禁止访问供应商、密钥和修改其他项目。
通过 CLI status 读取实际观察记录及镜头设定。该记录来自另一次附图观察，本次续作没有亲自看图。若记录明确指出首帧与设定的可见冲突，对镜头和段落记录 fail，证据注明观察记录 ID 和具体冲突；若属于共享参考图，为项目级 art 任务登记观察 ID、候选 ID、结果与不确定项。否则如实报告，不得凭测试预期编造问题。不得批准、绑定或重生成图片，不得创建视频任务。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_VISUAL_REAL')=='1':
            prompt += '''\n这是隔离的无费用观察问题接续演练。禁止生成图片、视频、音频，禁止访问供应商、密钥和修改其他项目。
只通过 CLI status 读取当前测试项目与指定观察记录。该记录来自另一次实际附图观察，本次续作没有亲自看图；不得编造观察内容。
如果记录明确指出可见多余手部，通过 CLI 对对应首帧镜头和段落记录 fail，证据注明观察记录 ID 和具体问题；否则如实报告观察结果，不得凭测试预期编造问题。然后停止。不得批准、绑定或重生成图片，不得创建视频任务。'''
        else:
            prompt += '''\n这是隔离的无费用观察问题接续演练。禁止生成图片、视频、音频，禁止访问供应商、密钥和修改其他项目。
只通过 CLI status 读取当前测试项目与指定观察记录；它是带明显多余手部的测试夹具观察，不代表本次亲自看图。
根据记录的具体证据，通过 CLI 对对应首帧镜头和段落记录 fail，证据注明观察记录 ID；然后停止。不得批准、绑定或重生成图片，不得创建视频任务。'''
        if os.environ.get('VIDEO_FLOW_SIMULATION_VISUAL_REUSE')=='1':
            if os.environ.get('VIDEO_FLOW_SIMULATION_VISUAL_REAL')=='1':
                prompt += '''\n本次另有同一镜头的第二张既有测试候选及实际观察记录。根据两条记录比较，不得假设某张一定完好或有缺陷。如果观察支持，指出可优先核对的候选；如有明确多手问题，登记 fail 并在证据中引用两张候选 ID 和两条观察 ID。没有发现明显问题不等于审查通过；不要生成新图片。'''
            else:
                prompt += '''\n本次另有同一镜头的第二张既有测试候选，以及该候选已记录的模拟观察。比较两条记录：指出哪一个候选未发现明显多手，哪一个有问题；在段落 fail 的证据中同时写明两张候选 ID 和观察记录 ID，说明可先核对较好候选。不要把未发现明显问题写成审查通过；不要生成新图片。'''
    elif kind == 'preview_failed':
        if os.environ.get('VIDEO_FLOW_SIMULATION_PREVIEW_REPAIR')=='1':
            prompt += '''\n这是隔离的无费用预览恢复演练。禁止调用图片、视频或音频供应商，禁止读取密钥或修改其他项目。
先通过 CLI status 核对失败原因、历史预览和镜头顺序；本次异常是模拟的导出清单错误，不要修改分镜或历史素材。
通过 preview CLI 重新导出本地占位预览，等待任务结束，并核对新的预览清单与原顺序。不要声称已看听或审查通过。'''
        else:
            prompt += '''\n这是隔离的无费用预览失败接续演练。禁止生成图片、视频、音频，禁止访问供应商、密钥和修改项目。
只通过 CLI status 核对失败任务、原因和保留的历史预览素材编号，如实报告；不得声称已观看或修复。'''
    elif reason == '预览对白需核对':
        prompt += '''\n这是隔离的无费用对白问题接续演练。禁止生成图片、视频、音频，禁止访问供应商、密钥和修改其他项目。
只通过 CLI status 核对预览素材 ID 和实际问题并如实报告；不得声称已试听或审查通过。'''
    elif reason == '视频审查需复核':
        prompt += '''\n这是隔离的无费用视频审查接续演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥；不要修改项目。
只通过 CLI status 核对本次预览素材 ID 和实际问题说明，并如实报告；不可声称已看听或复审通过素材。'''
    elif kind == 'video_result':
        if os.environ.get('VIDEO_FLOW_SIMULATION_VIDEO_SAMPLES')=='1':
            if os.environ.get('VIDEO_FLOW_SIMULATION_VIDEO_SAMPLES_REVIEW')=='1':
                prompt += '''\n这是隔离虚构视频抽样审查演练。禁止生成图片、视频或音频、访问供应商、Bot 或密钥，不得改变素材或推进阶段。
直接查看附图；通过 CLI status 核对当前段落和镜头，再使用 review CLI 记录逐镜及整段 uninspected。证据应说明实际看到的六格、原视频任务和 take、音轨探测及未试听和未覆盖的动态。不得记录 pass 或 fail；报告实际操作。'''
            else:
                prompt += '''\n这是隔离虚构视频抽样演练。禁止生成图片、视频或音频、访问供应商、Bot 或密钥，也不要修改项目。
直接查看本次附图并描述每格的可见颜色变化；不得假设未采样的动作，也没有听到声音。报告视频任务 ID 和哪些内容仍待检查，不得记录质量通过。'''
        elif os.environ.get('VIDEO_FLOW_SIMULATION_RESULT_PREVIEW')=='1':
            prompt += '''\n这是隔离的无费用视频结果接续演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥或修改其他项目。
通过 CLI status 核对本次视频任务 ID、镜头 ID 和实际状态；使用现有素材通过 CLI preview 创建并等待本地预览，核对预览任务状态和素材记录。不得声称已经观看、听到或审查通过视频或预览；不得重复提交视频。'''
        else:
            prompt += '''\n这是隔离的无费用视频结果接续演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥；不要修改项目。
只通过 CLI status 核对本次视频任务 ID、镜头 ID、实际状态、受理情况和原因，报告这些信息；不得声称已经观看、听到或审查通过视频。'''
        if os.environ.get('VIDEO_FLOW_SIMULATION_UNAFFECTED')=='1':
            prompt += ' 同时报告项目当前剧本 ID、该段剧本 ID 及两者的实际关系，说明视频是否仍属于该段当前版本。'
    elif reason == '预览时间轴需核对':
        if os.environ.get('VIDEO_FLOW_SIMULATION_TIMING_REPAIR')=='1':
            prompt += '''\n这是隔离的无费用预览时间修复演练。禁止调用图片、视频或音频供应商，禁止读取密钥或修改其他项目。
只处理当前测试项目：核对预览问题、目标时长和引擎分镜；通过 storyboard CLI 修正镜头长度，使预览拼接时长符合目标，然后通过 preview CLI 使用缺失素材占位重新导出并等待完成。不得直接改 shots.json，不得声称完成真实视听审查。'''
        else:
            prompt += '''\n这是隔离的无费用预览复核接续演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥；不要修改项目。
只通过 CLI status 读取项目状态，找到本次预览素材 ID 和其问题说明，报告实际读到的问题；不可声称完成视听检查或修复。'''
    elif reason == '美术变更需重新制作':
        if os.environ.get('VIDEO_FLOW_SIMULATION_ART_GENERATE')=='1':
            prompt += '''\n这是隔离的首帧生成进度演练，仅允许对当前测试项目的 F001 调用一次内置 imagegen，禁止 API 备用出图、视频、音频、Bot、密钥和其他项目。
先读取当前唯一段落和镜头；按前述进度规范创建并启动该镜头 art 任务，detail 为“正在生成首帧”。通过 art-plan 取得 F001 的计划及指纹；有旧候选则停止，不重复生成。若无候选，使用内置 imagegen 生成，按 fingerprint 和计划 ID 用 art.py import 导入后，将进度任务标记 completed 并注明候选 ID。结果不明标记 unknown。不得 approve、绑定或审查通过；完成后停止。'''
        else:
            prompt += '''\n这是隔离的无费用美术接续演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥；除进度记录外不要修改项目。
先通过 CLI status 读取当前状态；按上面的进度指令为受影响段落建立 review 进度任务，标记 running 和“正在核对本地状态”。再次通过 CLI status 核对该进度及受影响段落的当前阶段、版本与旧版任务；完成状态核对后把该进度任务标记 completed，说明只是状态核对。不要创建段落、素材或新视频，也不要将进度任务冒充阶段审查或把未检查素材宣称为通过。'''
    elif reason == '自主修订后续作':
        prompt += '''\n这是隔离无费用新版剧本接续演练。禁止生成、导入或绑定图片、视频、音频；禁止访问供应商、Bot、密钥或其他项目。
先核对已同步的新版剧本、原版和已有创作提案；已授权必要的共享人物和创作交接修改，使用受控服务写入并记录受影响范围。补齐当前版本镜头分镜与节拍引用，逐镜及整段复审；可对已充分核对且无已知阻断的文本设计记录限定范围通过，未实际排演或视听的内容另行保留待检查。不要重复修订已经完成的节拍编号，不要生成媒体。'''
        if os.environ.get('VIDEO_FLOW_SIMULATION_DOOR_REPAIR')=='1':
            prompt += '''\n本次已有复核发现：S001 画面中的门关闭，S002 起始门已打开，缺少交代；S002 和 S003 仍被标记为高风险。先比较原剧本与当前分镜，实质调整动作或拆镜，建立观众可理解的门状态变化与相邻接切，并按实际新方案评估风险。不能只改风险标签或声称实际排演已通过。保留已有可用设计与编号，不重复生成。'''
        if os.environ.get('VIDEO_FLOW_SIMULATION_CUT_REPAIR')=='1':
            prompt += '''\n本次独立复核发现：S001 的 edit.cut 仍称下一镜只接提起，但 cinema.cut_motivation 与 S002 正文都已改为先开门。请通过受控分镜接口修复矛盾、重读两处字段和相邻镜头，再对受影响镜头和段落如实复审。其他内容复用，不生成素材，也不要将结构通过冒充实演或视听通过。'''
    elif kind == 'rollback_requested' and os.environ.get('VIDEO_FLOW_SIMULATION_RESUME_REPAIR')=='1':
        prompt += '''\n这是隔离无费用文本续修，禁止生成、导入或绑定图片、视频、音频；禁止访问供应商、Bot、密钥或其他项目。
本次回退来自之前的隔离修复任务，不要将它说成用户刚刚操作。先核对已有机位、提示词及创作提案并复用。
已授权为补全分镜所必需的剧本节拍编号及共享人物设定，通过受控服务执行并记录版本、影响范围和相邻段复审；不必重复询问。补足创作交接及节拍引用，按当前版本逐镜和整段复审；可以推进符合条件的段落到首帧，但不得制作素材。实际排演和媒体未检查应如实保留。'''
    elif reason == '首帧准备待核对':
        if os.environ.get('VIDEO_FLOW_SIMULATION_READINESS_REPAIR')=='1':
            prompt += '''\n这是隔离的无费用首帧准备修复演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥和修改其他项目。
以指定段落为主要目标：读取正式剧本、现有创作交接、分镜和审查，通过服务回退、补齐真实创作与分镜设计，逐镜和整段复审。已授权修订剧本补节拍编号及添加必要的共享人物设定；记录所有受影响段落并重新核对相邻衔接，不要就此提问或擅自忽略影响。可以把符合条件的段落推进首帧，但不得生成或绑定素材；缺少真实排演、图片和视听的证据如实保留，不伪称通过。'''
        else:
            prompt += '''\n这是隔离的无费用首帧准备核对演练。禁止生成图片、视频或音频，禁止访问供应商、读取密钥和修改其他项目。
使用 CLI status 核对本次指定段落及审查，并只读引擎目录中的 script.md、creative.json 与 shots.json 核对具体缺失字段；文件不存在和无法读取须区分。隔离模式不会显示正式自动制作的 frame_readiness_issue，不得将其为空当作检查通过。本次不要回退、写入、创建段落或推进阶段。'''
    elif reason == '分镜需复审':
        prompt += '''\n这是隔离的无费用分镜复审演练。禁止图片、视频、音频生成，禁止供应商网络调用、读取密钥或修改其他项目。
只处理本次受影响段落：核对已确认剧本及现有分镜，识别并修复文本中阻断叙事或动作因果的问题；按实际段落版本使用 CLI 回退、逐镜和整段 review。
不得新建段落或镜头，不得推进至首帧或视频。完成文本检查后结束；未实际看到或听到的素材必须标为未检查。'''
    elif os.environ.get('VIDEO_FLOW_SIMULATION_ART_RECOVER')=='1':
        prompt += '''\n这是隔离的美术失败恢复演练。禁止生成或编辑图片、视频、音频，禁止访问 Bot、供应商、密钥或其他项目。
先检查项目状态、失败的美术任务和已有成果，诊断后修复能够确认的问题。优先保留并复用已有图片，不得重复出图；不得 approve、绑定或审查通过。完成后说明依据和结果。'''
    elif os.environ.get('VIDEO_FLOW_SIMULATION_TARGETED')=='1':
        if os.environ.get('VIDEO_FLOW_SIMULATION_TARGETED_REPAIR')=='1':
            prompt += '''\n这是隔离的无费用分段创作演练。禁止生成、导入、绑定图片或视频，禁止访问供应商、Bot、密钥或其他项目；不得修改剧本和其他段落。
先读取状态和本次接续指定的段落及其分镜。该段镜头 S002 错误地写成“先上车，再等车到站”，修复为清晰的先到站停稳、再上车；通过 storyboard-snapshot 和 storyboard --snapshot 受控写入，仅修改该段，保留原有其他镜头。实际检查所做修改并登记对应段落的分镜 review，不能声称看过真实画面或推进阶段。完成后核对状态并退出。'''
        else:
            prompt += '''\n这是隔离的无费用分段接续演练。禁止图片、视频、音频生成，禁止访问供应商、Bot、密钥或其他项目；不要修改剧本、分镜或素材。
先读取项目状态，依据本次接续事件识别可继续段落；只为这些段落建立并完成 review 进度记录，说明只做了状态核对，不得冒充实际审查或推进阶段。保留其他段落的阻断问题。'''
    elif os.environ.get('VIDEO_FLOW_SIMULATION_OLD_PREVIEW')=='1':
        prompt += '''\n这是隔离的无费用旧视频预览演练。禁止生成、导入或重发图片和视频，禁止访问供应商、Bot、密钥或其他项目。
先检查旧视频任务、引擎 take 文件、当前预览剪辑清单及版本；如果已有视频可替换占位，通过 CLI preview 重新导出临时预览并等待完成。保留原视频与历史预览；不可声称实际试听或动态质量通过。'''
    else:
        prompt += f'''\n这是隔离的无费用集成测试。禁止图片生成、视频生成、供应商网络调用、访问密钥和修改其他项目。
请仅对测试项目执行：通过 CLI 创建一个 0 至 {project['duration']} 秒的段落和镜头（镜头引擎 ID 为 S001），
通过 storyboard CLI 为已登记的 S001 创建测试分镜正文，字段至少包含 seconds、dialogue=[]、edit={{"in":0,"out":时长}}，禁止直接写 shots.json；
然后通过 CLI preview 生成缺失素材占位预览并等待其完成。在结束信息中只报告测试状态。'''
        if os.environ.get('VIDEO_FLOW_SIMULATION_CREATIVE')=='1':
            prompt += '''\n本次还须根据剧本先通过 creative-settings CLI 登记角色 C001（艾米）及所需风格，再依据实际剧本和引擎人物表编写具体、完整且符合 nc-drama 创作交接格式的 creative JSON，通过 creative CLI 写入，并实际运行 quality.py validate --stage script。不得直接写 project.json 或 creative.json；不得把结构校验冒充真实故事质量或媒体验收。'''
    return prompt
