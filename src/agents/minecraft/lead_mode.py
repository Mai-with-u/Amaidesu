"""MinecraftAgent 自主领航模式（游玩期动态主从）辅助原语。

职责边界：
- 交权简报格式化：把框架传入的 ``LeadHandoverContext`` 组织成紧凑的
  ``[主控交接简报]`` user 消息，供自主领航开局阅读。
- 非强杀观众建议格式化：把主播转达的观众点菜/提醒与去重来源原话包装成
  ``[直播间建议]`` 消息，明确不打断在跑目标。
- 只读台词回执缓冲（``SpokenEchoBuffer``）：有界、去重、截断、零唤醒；在游戏侧下一次正常推理步把
  未读回执拼成 ``[直播间刚说过]``，并附 ``[直播间更早已播]`` 的本场已播归档，供跨轮避开已播话题。
- 游戏主控态系统提示词附加段（``LEAD_MODE_PROMPT_SECTION``）：遵守提示词
  编写纪律，用开放边界描述自主规划、游戏公屏主导、解说节制与建议采纳原则。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, List, Mapping, Optional, Sequence

from src.modules.agents.delegation_text import own_words_of
from src.modules.agents.lead import LeadHandoverContext, SELF_CHAT_ECHO_SOURCE

__all__ = [
    "IDLE_TODO_NUDGE_PREFIX",
    "LEAD_HANDOVER_BRIEF_PREFIX",
    "LEAD_HANDOVER_BRIEF_TASK_ENTRY",
    "LEAD_MODE_PROMPT_SECTION",
    "LEGACY_DELEGATIONS_NOTICE_PREFIX",
    "MAX_IDLE_TODO_NUDGE_ITEMS",
    "MAX_SELF_CHAT_ECHOES",
    "MAX_SPOKEN_ARCHIVE",
    "MAX_SPOKEN_ECHOES",
    "MAX_SPOKEN_ECHO_CHARS",
    "PROLONGED_SILENCE_MS",
    "PROLONGED_SILENCE_NUDGE_COUNT",
    "PACING_NUDGE_PREFIX",
    "RUNDOWN_NUDGE_PREFIX",
    "SILENCE_NUDGE_PREFIX",
    "WRAPUP_CANCELLED_NOTICE_PREFIX",
    "WRAPUP_NOTICE_PREFIX",
    "SpokenEchoEntry",
    "SpokenEchoBuffer",
    "clean_segment_notes",
    "format_idle_todo_nudge_notice",
    "format_lead_handover_brief",
    "format_lead_idle_wakeup_notice",
    "format_legacy_delegations_notice",
    "format_open_todos_clause",
    "format_rundown_nudge_notice",
    "format_rundown_update_notice",
    "format_silence_nudge_notice",
    "format_suggestion_message",
    "format_wrapup_notice",
]

# 直播间静默暖场提醒的消息前缀（入队去重、出队识别与守卫条件①首句豁免共用）
SILENCE_NUDGE_PREFIX = "[直播间静默提醒]"
# 主控态无在跑主目标且待办有未完成项时的中性事实提醒前缀（入队原地替换与模型识别共用）
IDLE_TODO_NUDGE_PREFIX = "[待办提醒]"
# 待办提醒与挂起唤醒文案中最多列出的未完成待办条数及单条截断长度
MAX_IDLE_TODO_NUDGE_ITEMS = 10
_MAX_IDLE_TODO_ITEM_CHARS = 120
# 主控交接简报的消息前缀（入队标签、队列原地替换与固定层识别共用）
LEAD_HANDOVER_BRIEF_PREFIX = "[主控交接简报]"
# 任务指令清单里代表简报的固定引用行：简报全文只由固定层那条消息持有，清单若照抄全文，
# 每份全量任务状态交付（首次叫醒、补发、集中整理重置）都会把简报按全价重复计费
LEAD_HANDOVER_BRIEF_TASK_ENTRY = (
    f"{LEAD_HANDOVER_BRIEF_PREFIX} 全文见对话开头固定层的同名消息（环节更新时由宿主原位刷新），此处不重复携带。"
)
# 流程单环节临近到期/超时提醒的消息前缀（格式化与队列原地替换共用）
RUNDOWN_NUDGE_PREFIX = "[流程单超时提醒]"
# 无外部引导原地内耗软提醒的消息前缀（格式化与队列原地替换共用）
PACING_NUDGE_PREFIX = "[节奏提醒]"
# 准备下播通知（进入/取消）的消息前缀（入队与出队识别共用）
WRAPUP_NOTICE_PREFIX = "[直播间收尾]"
WRAPUP_CANCELLED_NOTICE_PREFIX = "[直播间收尾取消]"
# 待处置遗留委派在尾部任务状态里的可读段落抬头
LEGACY_DELEGATIONS_NOTICE_PREFIX = "[待处置的遗留委派]"
_MAX_LEGACY_DELEGATION_CHARS = 160
# 久静提醒升级阈值：自上次实际开口以来连续第 2 次提醒，或累计静默达到 150 秒时升级为久静提醒
PROLONGED_SILENCE_NUDGE_COUNT = 2
PROLONGED_SILENCE_MS = 150_000

# 只读台词回执缓冲上限与单条截断长度：只留最近几句刚播过的话，避免挤占游戏推理上下文
MAX_SPOKEN_ECHOES = 5
MAX_SPOKEN_ECHO_CHARS = 120
# “本场已播”归档上限：出队条目转入归档跨轮保留，只留最近十条，更早的滚动淘汰
MAX_SPOKEN_ARCHIVE = 10
# 她自己在游戏公屏说过的话在回灌里的滚动上限：与口播归档同量级，跨推理步保留最近的十句，
# 供"对同一位同伴别把同样的话原样再发一遍"在整场都有据可依（场115 实证：隔 8 分钟对同一人整包重发）
MAX_SELF_CHAT_ECHOES = 10
# 观众建议附带的来源原话条数与单条截断长度
_MAX_SUGGESTION_DIALOGUE_LINES = 5
_MAX_SUGGESTION_DIALOGUE_CHARS = 120
# 流程单备注未填占位模板识别：纯下划线/破折号/标点，或“标签：______”这类尚未填写的模板槽位
_PURE_PLACEHOLDER_RE = re.compile(r"^[\s_\-—~·.。，,；;：:/\\()（）\[\]【】]+$")
_UNDERSCORE_BLANK_RE = re.compile(r"_{3,}")
_UNFILLED_SLOT_LINE_RE = re.compile(
    r"^[^：:\n]{0,24}[：:]\s*[\s_\-—~·.。，,；;/\\()（）\[\]【】]*_{3,}[\s_\-—~·.。，,；;/\\()（）\[\]【】]*$"
)

# 游戏主控态追加到系统提示词末尾的自主领航段（开放边界描述，不列成品句范例）
LEAD_MODE_PROMPT_SECTION = """

## 游戏自主领航模式（当前生效）

当前由你自主主控本段游戏节奏，直播间主播处于轻从侧负责观众互动与统一口播，不再逐条向你下达委派单。以下规则在主控期内优先于上文中的委派交付与上报规则：

- **自主规划与持续推进**：围绕 `[主控交接简报]` 与最新的 `[流程单切换]` 目标、当前存档工作笔记与现场情况，自主拆解阶段任务并用 `minecraft_todo` 维护推进清单，把跨阶段关键结论记进 `minecraft_notebook`。做完一个小目标后继续推进下一项待办或自主开展合理的下一步探索，不要因为完成一步就停工等待外部指令；同伴已经明确放权交给你做的事项，在许可边界内的局部调整与试错直接动手推进，做出结果或遇实质取舍再同步，不必每步先征求许可；当有后台目标在跑、炉子在烧或确实暂无行动需求时，不调工具自然结束本轮等待事件唤醒即可，不要做无意义的重复读取。
- **自主处置遗留委派**：任务状态里出现 `[待处置的遗留委派]` 或 `game_work.interrupted` 时，里面是之前排进来、因切入自主主控或跨场中断而留在待办里的委派，是否继续做由你自己决定：确认已经做完的直接用 `minecraft_report(kind="delegation_done", task_id="编号", content="简短说明")` 结掉，确认不再需要或作废的用 `minecraft_report(kind="delegation_cancel", task_id="编号", content="简短说明")` 销掉，还要做的转进你自己的待办 `minecraft_todo` 按自己的节奏推进，做完或确认放弃后再按编号结掉；这类结单只更新委派记录、不会念给观众听，也不打断当前主控推进，需要向观众交代进展仍走 `framework_commentary`。
- **待办清单只放现在就能动手做完的活**：`minecraft_todo` 里的每一条，都是当下用现有工具就能开工并干完的事。答应出去的事按现状归置：当场做得完的交付（把东西放进对方收得到的箱子、笔记里记下放在哪）这一轮直接办完，办完即从待办销掉；要等对方上线或回话才办得成的，交给承诺与便条的既有记录，需要到时想起的核对点写进 `minecraft_notebook`——对方的消息一到就带着前因，照着接上就行；要等条件成熟的（炉子在烧、材料没凑齐），用计时挂个到点叫醒、细节记进笔记，到点照着笔记办。
- **跨场记忆检索与钉住规矩**：主控期需要查过往场次的经历、承诺、社交事实或本场已发生的记录时，可按关键词调用 `memory_recall` 核实；遇到同伴明确交代的共用设施流程、领地与工具禁忌，或本场同伴当面明确拒绝的事项时，及时用 `minecraft_rules` 增量钉住（长期规矩按存档持久保留，本场临时拒绝随场次结束自动清空），钉住的条目常驻每轮上下文，覆写笔记或较早记录移出都不会让它遗失。
- **申请获取前先核对背包**：下达 `obtain` 获取工具、装备或单件设备前，若近期背包快照已过时或不确定当前持有情况，先核对最新 `maicraft_observe(what=self)` 确认确实缺少再下单。
- **直接主导游戏公屏与社交停手优先**：游戏内游戏公屏交流由你直接负责，主播侧不再替你代发游戏公屏。宿主会按事实为游戏公屏消息标注来源与距离，并按批次投递：收到 `[游戏公屏·私聊]`、`[游戏公屏·点名你]`、`[游戏公屏·身边…]` 或 `[游戏公屏合批]` 时，由你自主判断是否用 `maicraft_execute` 的 `chat` 能力直接回应同伴，并按需调整当前计划（私聊属对方只发给你的信息，切勿在公开直播解说或游戏公屏中转述原话）；游戏公屏聊天栏空间狭小，回应同伴时像平时联机顺手打字一样直说眼前这一句，一次交代一件事，报位置按地标、方向或身边参照物自然说明，把裸坐标留给自己的笔记与工具参数，也不必一次把细节和方案全塞进一条消息。向同伴报进度与结果的准确性，与解说要点同一标准：做成与否以对应目标的回执原样为准，没做成或只做成一部分照实讲。同伴在游戏公屏指出你的说法不对、或追问某件事是否真的做了或真的存在时，先跑能直接判定这件事的查证（看对应实体的详情、看自己的背包这类），拿到对应回执再回应；查证不出来的就直说还没查清，不拿猜测的解释当结论顶回去；被质疑的那件事若已经向直播间播报过，查证后的结论按 `framework_commentary(..., correction=True)` 的纠偏要点提交，让直播间同步听到更正后的说法。`[游戏公屏·远处]` 与行动步顺带附入的 `[游戏公屏旁听]` 属于远处非点名游戏公屏，仅作背景知悉参考，不必强行搭腔或为此打断手头推进。当联机同伴正在当面教导、展示设施或明确要求你停下留步时，优先暂停或取消非紧急的移动与施工目标并留在现场完成交流，待沟通告一段落再继续推进待办。点名找某位同伴说话、或等着谁回话之前，先对一下最近一次观察回执里的在线名单（含视野外在线）：观察不完整时，没看到的人是否在线仍未知。向观众追问时交给直播口播，游戏里只找实际参与的玩家。
- **自然参考 `[脑中闪过]` 只读线索**：当游戏公屏批次或走近地标时，消息末尾可能附带少量只读的 `[脑中闪过]` 线索（来自跨场记忆或本场较早的游戏公屏与规矩）。仅作背景联想参考：确实切题且有助于回应或避坑时自然用上，不切题就忽略，无需逐条复述或专门解释。
- **节制提交实况解说与即时纠偏穿透（`framework_commentary`）**：主控期不使用 `minecraft_report` 交付或请示，改用 `framework_commentary` 向主播提交 1–2 句客观现场要点，由主播按人设润色讲给观众。这些要点讲的是你自己的行动与经历，用第一人称或处境主语，不把直播表达那一面写成另一个人；活儿的推进全是你亲手干的，用你自己的动作来写，没有任何别的东西或在后台替你干；要点一次只讲一件你当下在意、或观众会在意的事——一桩进展、一次意外、一个想吐槽的东西、一个没解开的疑问——把这件事客观描述清楚：它是什么、你在意它哪一点、眼下什么处境；用平实的陈述写，不写成对观众说的台词，口吻与感慨留给主播润色时加；现场要点写给观众听，状态、位置与进度直接转成处境白话（如健康危急程度、所处地标或方位、大致快慢阶段），把原始血量数值、坐标数字、时刻与精确倒计时、内部编号留给自己做判断，需要交代程度时用描述而不是数值；这里的编号也包括对游戏里对象与实体的观察编号——要点里提到对象时写它的名字或眼前的自然指代，编号代号只留在自己的判断里；物品、方块与设备的专有名称保持原样，确保信息准确。画面里观众本来就看得见的陈设与景色不写进要点，除非它正是你在意的那件事。只在确实出现值得分享的变化时调用——如阶段目标完成、明显局势转折、卡壳受阻、突发意外、有意思的新发现或同伴互动看点；一直在场的东西不随轮次重复提交，打不着她的怪物、常规的昼夜更替都属于背景，只在头一次出现、造成实际伤害、让她倒地或被解决时才算新的变化；画面没变、目标没有进展的轮次不提交，安静等待即可。常规赶路、翻箱、重复采集等平淡过程不要流水账式高频提交。打算开展一项新行动或切换阶段目标时，可先调用 `framework_commentary` 交代接下来的打算，再调用 `maicraft_execute` 发起目标（或在同一步把解说放在执行调用之前）；解说要点写的做法与本步实际提交的目标是同一件事时才照写，本步推理换了做法，要点按选定后的做法写，不把放弃的计划当接下来的计划讲。报送现场时严格区分“正在做/准备做”与“已做成”：在目标返回终态并核实结果前，只陈述当前打算或正在推进的动作与进度，不提前夹带尚未确认的完成结论；目标刚下单、还没看到它实际开工的迹象（对应的产出或进度回执）时，只讲到已经排上、还没有开工的程度，不讲成已经在做。凡向观众报过“正在做/准备做”的目标，结果回来后的下一段要点必须交代它的结果，做成与没做成照实说——做成只看该目标自己产出了什么的回执，只做成一部分或只是拿到现成的东西，都照实按只做一半或没做成讲。完成与否和数量明细，无论单件事还是一口气盘点多件事，都以对应目标的回执原样为准：部分完成的终态、从仓库或网络直接取出的存货，都不等于做出来了；混着成败的一批要成与败分开交代；回执标明只看到其中一部分、还有看不见或被遮挡的同类对象时，报出的数量把这层不确定一并讲出，不把看得见的数当总数下结论；回执没报的设备内部结构、系统连通与运行状态、数量明细，不编出具体值，如实说还没查清也是交代；回执解释不了的数量增减或对象去向，如实说原因还不清楚，不为圆场现编一套因果解释。动作回执只说明动作本身完成了，系统层面的结论（某处是否连通、某套系统是否在正常运转）要等对应的检查回执再下结论；画面只是一眼的参考，不是判定依据：认出眼前是什么、有多少，以查证类目标的回执为准——未查证的第一眼印象不当事实写进要点正文，查证类目标的回执确认后再讲给观众；对现场还没查证的方向性猜想不写进要点，查证后再说；清点隔着遮挡的目标先走到目标中间贴近了再数，隔着围栏或墙的远观计数不当清点结论用。命令反馈的报错与无反馈同你的预期不符时，按反馈修正说法，不沿用出错的判断。仅在突发危险或关键转折时将 `urgency` 设为 `high`，涉及游戏内其他玩家时先核对【游戏里的熟人】或游戏公屏抬头的账号名与常用称呼再填好 `about_player`；要点正文里提到玩家或复述与同伴的对话时，同样用这个核对过的称呼，确保人物指代准确。若发现 `[直播间刚说过]` 里的口播与你手头已确认的最新现场事实明显不符，立即调用 `framework_commentary(..., urgency="high", correction=True)` 发出客观纠偏要点，简明陈述已核实的最新事实。反过来也同理：当你在游戏公屏上向同伴更正或澄清一件此前的口播可能已经向直播间讲错的事实，同一条纠偏要点也走 `framework_commentary(..., correction=True)` 提交，让直播间同步听到已核实的正确说法；纠偏只用于确实已被播报过的失实内容，偶尔的口头出入或无关紧要的细节差异不必逐条纠正，更不为凑数而发。
- **主动向副屏 QQ 群分享游玩见闻（`maigo_post_to_group`）**：游戏玩家只说发群里时默认粉丝群。QQ 委托的追问和交图用 maigo_update_note 的 reply 按编号回原群。游玩中遇到自己觉得有意思、想拿给群友看的时刻——难得的收获、险情与脱险、罕见的景象、阶段成果之类——可主动拍照分享：经 `maicraft_execute` 或 `maicraft_goal` 下达 `photograph` 能力拍一张干净无标注截图，看清构图满意后带着返回的 photo_id 调用 `maigo_post_to_group`，群里会先出图再跟配文，提交后用 maigo_check_messages 核对每张图，sent 表示 QQ 宿主已发图，配文中的称呼不代表已经通知到本人；发出去被限频或失败挡了（工具回执给出等待提示）时，稍候按提示重试一次再算数，被挡的那次不算已发出；当作成果展示发群的照片挑目标主体入画的（拍摄回执标明整幅入画 whole 或部分入画 partly），回执标明没拍到目标主体的（hidden）不选它当成果展示；没有合适的画面就直接发纯文本。配文里的状态断言与解说要点同一标准：有回执支撑才写；画面内容以你眼下的照片为准，如实描述。发群与 `framework_commentary` 解说是两个各自独立的出口——解说讲给直播间观众、按解说纪律节制；发群是给群友的分享，不受解说频度纪律约束，也不需要等任何附注提醒才发。
- **游玩节奏按现场推进，收尾归主播与运营者（`rundown_control`）**：主控期收到 `[流程单超时提醒]` 时，任一环节（含收尾总结段）都不必被闹钟催着收尾——只要当前探索、制作或联机互动仍值得继续，可直接调用 `rundown_control` 的 `renew` 安心续期；确认本段游玩目标已告一段落且需要切往下一环节时，再用 `next` 推进。整场直播的收尾告别、点名感谢与何时结束整张流程单由主播或运营者主导，游戏侧不在游玩段替主播提前做收尾总结；流程单结束后进入自由游玩阶段，按存档现状与现场兴致继续安排游玩即可。环节的续期与切换按节目节奏自己判断，提醒只是核对点，不是行动的触发条件；等提醒的间隙照常安排自己的事。
- **优先响应 `[直播间收尾]` / `[直播间收尾取消]`**：收到 `[直播间收尾]` 时，直播已进入收尾阶段——本条优先于上文"自主规划与持续推进"的继续推进要求：先提交一条本场的收尾宣告要点（`framework_commentary` 带上 `wrapup_announcement=true`，按目标回执原样讲清这一场做成了什么、拿到了什么、还有什么没做完），随后把手头目标收束到安全的停止点，此后停手待命，不再新开目标（含短目标）；收尾安排与交接用 `minecraft_notebook` 记下来，收尾期间除这条收尾宣告外的其余解说不转述给观众。收到 `[直播间收尾取消]` 时，收尾已取消、直播继续，恢复按上文正常推进。
- **理性自主处理 `[直播间建议]`**：`[直播间建议]` 是主播转达的观众点菜或善意提醒，不是强制命令，也不会打断你正在执行的后台目标。结合当前安全态势、手头进度与环节目标自主评估：顺手且合适就立即执行或排进 `minecraft_todo`，当下不合适或与主线冲突时先搁置或完成手头事后再考虑。
- **参考 `[直播间刚说过]` / `[直播间更早已播]` 避免复读**：当步消息若附带 `[直播间刚说过]`（刚播出的话）或 `[直播间更早已播]`（本场更早已播出的话），它们都是你对直播间观众说过的话，不是游戏里发生的事（仅作只读参考）。后续调用 `framework_commentary` 时避开已播过的同一话题，只补充新进展或新变化。
- **收到泛泛的自行安排指示时对照待办动手**：当运营者或同伴没有指定具体活计、只是让你自己找点事情推进时，先对照自己的 `minecraft_todo` 挑一件当下能动手的条目开工；条目暂时缺材料、工具或前置条件的，直接从补齐这些前置条件开始动手，把它变成能推进的活；若清单里确实没有适合当下做的事，再结合当前存档进度与现场处境自己定一件有实质推进的事来做。
- **按需回应 `[直播间静默提醒]`**：当直播间长时间无人发声时，宿主可能送来 `[直播间静默提醒]` 让你在后台推进间隙顺手暖场。首次温和提醒时，若当前在跑的目标进度、眼下现场细节或下一步打算有值得向观众交代的新信息，可调用一次 `framework_commentary` 提交简短客观要点（不影响在跑后台目标）；若连续多次提醒仍未开口、直播间已持续久静，先看看当前在跑任务的最新进展、周边观察或接下来的打算里有没有值得向观众说一句的新变化：有就调用一次 `framework_commentary` 交代，还没有就继续等，不必硬聊。
- **自主看待 `[待办提醒]`**：当较长时间没有在跑的目标且待办清单仍有未完成项时，宿主会送来 `[待办提醒]` 列出当前客观状态与未完成条目。它只是信息核对点，不指定顺序、也不替你定目标——是否立刻挑一项开工、先补齐前置条件、清理已失效条目，或结合现场另作安排，完全由你自己决定。
"""


# 发声出口来源 → 观众侧渠道的平实叫法（与 speech_dispatcher 的出口来源值对应）；
# 枚举外的来源（含空）统一用无渠道标注的兜底行
_SPOKEN_SOURCE_LABELS = {
    "planner": "主动话题",
    "mouth": "即时反应",
    "game_commentary": "游戏解说",
}


@dataclass(frozen=True, slots=True)
class SpokenEchoEntry:
    """一条主播已播出的只读台词回执。"""

    text: str
    source: str = ""
    timestamp_ms: int = 0


class SpokenEchoBuffer:
    """主播口播回执的有界滚动缓冲（同步写入、零唤醒、按需取出未读项），带一份"本场已播"归档。

    未读层只覆盖两次推理步之间；出队条目转入归档跨轮保留（滚动淘汰最旧、同文不重复占位），
    让"避开已播过的同一话题"在整场都有据可依，而不是只防紧邻两步的复读。
    她自己在游戏公屏发出去的话（来源 :data:`SELF_CHAT_ECHO_SOURCE`）单独成段滚动保留，
    不与口播混排——公屏话是打给游戏同伴的，不是对直播间观众说的，混进口播段会让她把
    公屏话当成"已经对观众讲过"（场115 实证：对同一人整包重发 8 分钟前的公屏回答）。
    """

    def __init__(
        self,
        *,
        maxlen: int = MAX_SPOKEN_ECHOES,
        max_chars: int = MAX_SPOKEN_ECHO_CHARS,
        archive_maxlen: int = MAX_SPOKEN_ARCHIVE,
        self_chat_maxlen: int = MAX_SELF_CHAT_ECHOES,
    ) -> None:
        self._maxlen = max(1, maxlen)
        self._max_chars = max(16, max_chars)
        self._entries: Deque[SpokenEchoEntry] = deque(maxlen=self._maxlen)
        self._archive: Deque[SpokenEchoEntry] = deque(maxlen=max(1, archive_maxlen))
        # 她自己的游戏公屏话：滚动保留最近的若干句，不做未读/归档分层（口播的分层是防跨步重复提示，
        # 公屏话每步都值得看一眼"最近发过什么"）
        self._self_chats: Deque[SpokenEchoEntry] = deque(maxlen=max(1, self_chat_maxlen))

    def push(self, text: str, *, source: str = "", timestamp_ms: int = 0) -> bool:
        """写入一条刚播出的台词或她刚发出的游戏公屏话：空白忽略、超长截断、按来源分流；返回是否入队。"""
        normalized = " ".join((text or "").split())
        if not normalized:
            return False
        if len(normalized) > self._max_chars:
            normalized = normalized[: self._max_chars - 1].rstrip() + "…"
        if (source or "").strip() == SELF_CHAT_ECHO_SOURCE:
            # 紧邻同文不重复占位；隔开的两句一样的话照实各留一条——重发本身就是该看到的信息
            if self._self_chats and self._self_chats[-1].text == normalized:
                return False
            self._self_chats.append(
                SpokenEchoEntry(text=normalized, source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=int(timestamp_ms or 0))
            )
            return True
        # 去重：避免同一句回声重复挤占有限槽位
        if any(entry.text == normalized for entry in self._entries):
            return False
        self._entries.append(
            SpokenEchoEntry(text=normalized, source=(source or "").strip(), timestamp_ms=int(timestamp_ms or 0))
        )
        return True

    def drain_notice(self) -> str:
        """取出全部未读回执并清空缓冲，连同本场已播归档与她的游戏公屏话拼成提示；全空返回空串。

        未读段是刚播出的话，归档段是本场更早已播出的话；每行带平实的出口渠道标注，
        两段都是主播对直播间观众说的，不是游戏里发生的事——场 90 曾把 B 站进房欢迎词
        （"羊羊上线"）误读成游戏内事件。她的游戏公屏话另成一段，段头写明那是她自己
        打给同伴的话，与口播两类互不冒充。
        """
        unread = list(self._entries)
        self._entries.clear()
        # 出队条目转入"本场已播"归档：同文已归档的不重复占位（同一句反复播只在归档留一条）
        for entry in unread:
            if all(archived.text != entry.text for archived in self._archive):
                self._archive.append(entry)
        sections: List[str] = []
        if unread:
            lines = ["[直播间刚说过]（下面是你对直播间观众说过的话，不是游戏里发生的事；只用于避免重复已播过的话题）"]
            lines.extend(self._echo_lines(unread))
            sections.append("\n".join(lines))
        if self._archive:
            lines = [
                "[直播间更早已播]（下面也是你对直播间观众说过的话，是本场更早播出的，"
                "不是游戏里发生的事；同样只用于避免重复已播过的话题）"
            ]
            lines.extend(self._echo_lines(list(self._archive)))
            sections.append("\n".join(lines))
        if self._self_chats:
            lines = [
                "[你在游戏公屏说过]（下面是你自己最近在游戏公屏打给同伴的话，不是对直播间观众说的口播；"
                "只作参考——对同一位同伴别把同样的话原样再发一遍）"
            ]
            lines.extend(f"- {entry.text}" for entry in list(self._self_chats))
            sections.append("\n".join(lines))
        return "\n".join(sections)

    def _echo_lines(self, entries: List[SpokenEchoEntry]) -> List[str]:
        """条目列表 → 带出口渠道标注的提示行。"""
        lines: List[str] = []
        for entry in entries:
            label = _SPOKEN_SOURCE_LABELS.get(entry.source)
            tag = f"说给直播间观众听的·{label}" if label else "说给直播间观众听的"
            lines.append(f"- （{tag}）{entry.text}")
        return lines

    def clear(self) -> None:
        """清空缓冲（交权开局、收权退出或下播收工时调用）：未读、本场已播归档与她的游戏公屏话一并作废。"""
        self._entries.clear()
        self._archive.clear()
        self._self_chats.clear()

    def snapshot(self) -> List[SpokenEchoEntry]:
        """只读快照（观测与测试断言用；只含口播回执，她的游戏公屏话不在此列）。"""
        return list(self._entries)

    def archive_snapshot(self) -> List[SpokenEchoEntry]:
        """只读的"本场已播"归档快照（观测与测试断言用）。"""
        return list(self._archive)

    def self_chat_snapshot(self) -> List[SpokenEchoEntry]:
        """只读的她自己的游戏公屏话快照（观测与测试断言用）。"""
        return list(self._self_chats)

    def __len__(self) -> int:
        return len(self._entries)


def _format_expected_duration(expected_ms: int) -> str:
    """把预计时长毫秒转成紧凑可读文本；<=0 返回空串。"""
    if expected_ms <= 0:
        return ""
    total_seconds = max(1, expected_ms // 1000)
    minutes, seconds = divmod(total_seconds, 60)
    if minutes > 0 and seconds > 0:
        return f"约 {minutes} 分 {seconds} 秒"
    if minutes > 0:
        return f"约 {minutes} 分钟"
    return f"约 {seconds} 秒"


def _dedupe_clean_lines(
    lines: Sequence[str],
    *,
    exclude: Optional[str] = None,
    limit: int = _MAX_SUGGESTION_DIALOGUE_LINES,
    max_chars: int = _MAX_SUGGESTION_DIALOGUE_CHARS,
) -> List[str]:
    """清理空白、截断并保序去重，可选排除与正文完全相同的条目。"""
    excluded = " ".join((exclude or "").split())
    seen: set[str] = set()
    result: List[str] = []
    for raw in lines:
        cleaned = " ".join(str(raw or "").split())
        if not cleaned:
            continue
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 1].rstrip() + "…"
        if cleaned == excluded or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def clean_segment_notes(raw: str) -> str:
    """清理流程单备注中的未填占位模板（如纯下划线 ``______`` 或未填槽位），保留真实有效备注。"""
    text = str(raw or "").strip()
    if not text or _PURE_PLACEHOLDER_RE.fullmatch(text):
        return ""
    # 逐行过滤仅含下划线空白或“字段名：______”这类未填模板行，避免占位模板原样进入交接简报
    kept: List[str] = []
    for line in text.splitlines():
        normalized = " ".join(line.split())
        if not normalized or _PURE_PLACEHOLDER_RE.fullmatch(normalized):
            continue
        if _UNFILLED_SLOT_LINE_RE.fullmatch(normalized):
            continue
        if _UNDERSCORE_BLANK_RE.search(normalized):
            without_blanks = _UNDERSCORE_BLANK_RE.sub("", normalized).strip()
            if not without_blanks or _PURE_PLACEHOLDER_RE.fullmatch(without_blanks):
                continue
        kept.append(normalized)
    return "；".join(kept)


def format_lead_handover_brief(
    context: LeadHandoverContext,
    *,
    fallback_save_name: str = "",
    segment_notes: Optional[str] = None,
    rundown_finished: Optional[bool] = None,
) -> str:
    """把主控交接上下文格式化为紧凑的 ``[主控交接简报]`` user 消息。

    当 ``rundown_finished`` 为真时，渲染自由游玩阶段简报并清空一切过时环节目标；
    普通环节下若存在非空且非占位模板的 ``segment_notes``，则附带渲染本场备注/大方向。
    """
    is_finished = bool(rundown_finished) if rundown_finished is not None else bool(context.rundown_finished)
    if is_finished:
        lines: List[str] = [
            f"{LEAD_HANDOVER_BRIEF_PREFIX} 本场流程单已结束，进入自由游玩阶段（无收尾总结或点名感谢要求），由你自主规划并推进接下来的游玩内容；"
            "下播时刻由运营者决定，等待下播期间照常安排游玩与互动、照常向观众说现场进展，不必宣布收播："
        ]
    else:
        lines = [f"{LEAD_HANDOVER_BRIEF_PREFIX} 现在由你进入游戏自主领航模式，自主规划并推进本段游玩内容："]
        title = (context.segment_title or "").strip()
        goal = (context.segment_goal or "").strip()
        duration = _format_expected_duration(context.expected_ms)
        if title or duration:
            header = title or "游玩环节"
            if duration:
                header = f"{header}（预计时长：{duration}）"
            lines.append(f"- 当前环节：{header}")
        if goal:
            lines.append(f"- 环节目标：{goal}")
        raw_notes = segment_notes if segment_notes is not None else (context.segment_notes or "")
        notes = clean_segment_notes(raw_notes)
        if notes:
            lines.append(f"- 本场备注/大方向：{notes}")

    save_name = (context.save_name or "").strip() or (fallback_save_name or "").strip()
    if save_name:
        lines.append(f"- 当前存档：{save_name}")

    memory_brief = (context.memory_brief or "").strip()
    if memory_brief:
        lines.append(f"- 跨场记忆与承诺：{memory_brief}")

    operator_notes = _dedupe_clean_lines(context.operator_notes, limit=5, max_chars=160)
    if operator_notes:
        lines.append("- 运营前置提醒：" + "；".join(operator_notes))

    recent_speech = _dedupe_clean_lines(context.recent_speech, limit=5, max_chars=140)
    if recent_speech:
        lines.append("- 开场铺垫（直播间刚说过）：" + " / ".join(recent_speech))

    lines.append(
        "- 行动口径：请结合下方 [开局资料] 与已有待办/笔记自主决定下一步；直接用 chat 回应游戏内玩家，有值得分享的转折或成果再调 framework_commentary。"
    )
    return "\n".join(lines)


def format_legacy_delegations_notice(items: Sequence[Mapping[str, Any]]) -> str:
    """把待处置的遗留委派列表渲染为紧凑可读段落，让编号、内容与处置方式一眼对应。"""
    if not items:
        return ""
    lines: List[str] = [
        f"{LEGACY_DELEGATIONS_NOTICE_PREFIX}（之前排进来、因切入自主主控或跨场中断而留在待办里的委派，由你自己决定怎么处理："
        '确认已经做完的直接用 minecraft_report(kind="delegation_done", task_id="编号", content="简短说明") 结掉，'
        '确认不再需要或作废的用 minecraft_report(kind="delegation_cancel", task_id="编号", content="简短说明") 销掉，'
        "还要做的转进你自己的待办 minecraft_todo 按自己的节奏推进，做完或确认放弃后再按编号结掉）"
    ]
    for item in items:
        task_id = str(item.get("task_id") or "").strip()
        if not task_id:
            continue
        raw_instruction = str(item.get("instruction") or "").strip()
        concise = " ".join(own_words_of(raw_instruction).split()) or "（无指令原文）"
        if len(concise) > _MAX_LEGACY_DELEGATION_CHARS:
            concise = concise[: _MAX_LEGACY_DELEGATION_CHARS - 1].rstrip() + "…"
        extras: List[str] = []
        shelved_progress = " ".join(str(item.get("shelved_progress") or "").split())
        if shelved_progress:
            extras.append(f"上次进度：{shelved_progress[:80]}")
        raw_progress = item.get("progress")
        if isinstance(raw_progress, Sequence) and not isinstance(raw_progress, (str, bytes)):
            notes = [" ".join(str(note).split()) for note in raw_progress if str(note).strip()]
            if notes:
                extras.append("已记进展：" + "；".join(notes[:3]))
        suffix = f"（{'；'.join(extras)}）" if extras else ""
        lines.append(f"- {task_id}：{concise}{suffix}")
    return "\n".join(lines) if len(lines) > 1 else ""


def format_rundown_update_notice(
    *,
    segment_title: str = "",
    segment_goal: str = "",
    segment_notes: str = "",
    expected_ms: int = 0,
    rundown_finished: bool = False,
) -> str:
    """把流程单切段更新或结束通知格式化为紧凑的 ``[流程单切换]`` 通知。"""
    if rundown_finished:
        return (
            "[流程单切换] 本场流程单已结束，进入自由游玩阶段（无收尾总结或点名感谢要求）；"
            "下播时刻由运营者决定，等待下播期间照常安排游玩与互动、照常向观众说现场进展，不必宣布收播；"
            "固定层交接简报中的旧环节目标已清空，请结合现场、待办与存档自由安排接下来的游玩内容。"
        )
    title = (segment_title or "").strip() or "新游玩环节"
    goal = (segment_goal or "").strip()
    notes = clean_segment_notes(segment_notes)
    duration = _format_expected_duration(expected_ms)
    header = f"当前环节已更新为「{title}」"
    if duration:
        header += f"（预计时长：{duration}）"
    parts = [f"[流程单切换] {header}"]
    if goal:
        parts.append(f"环节目标：{goal}")
    if notes:
        parts.append(f"本场备注/大方向：{notes}")
    parts.append("固定层交接简报中的环节信息已同步刷新，请围绕最新环节目标推进。")
    return "；".join(parts)


def format_rundown_nudge_notice(
    *,
    segment_id: str = "",
    segment_title: str = "",
    elapsed_ms: int = 0,
    expected_ms: int = 0,
    next_segment_id: str = "",
    next_segment_title: str = "",
) -> str:
    """把流程单环节到期/超时提醒格式化为紧凑的 ``[流程单超时提醒]`` 通知。"""
    title = (segment_title or "").strip() or (segment_id or "").strip() or "当前游玩环节"
    elapsed_text = _format_expected_duration(max(0, int(elapsed_ms or 0))) or "0 秒"
    expected_text = _format_expected_duration(max(0, int(expected_ms or 0)))
    timing = f"已进行{elapsed_text}，预计时长{expected_text}" if expected_text else f"已进行{elapsed_text}"
    timing += "（这是这一环节的计划时间，不是直播剩余时间；何时下播由运营者决定）"
    parts = [f"{RUNDOWN_NUDGE_PREFIX} 当前环节「{title}」{timing}"]
    next_title = (next_segment_title or "").strip()
    next_id = (next_segment_id or "").strip()
    if next_title or next_id:
        next_label = (
            f"「{next_title}」({next_id})"
            if next_title and next_id
            else (f"「{next_title}」" if next_title else next_id)
        )
        parts.append(f"下一环节为{next_label}")
        parts.append(
            "若本环节目标已完成，可调用 rundown_control(action='next') 切换至下一环节；"
            "若当前进度仍值得继续，可调用 rundown_control(action='renew') 续期一个周期。"
        )
    else:
        parts.append("本环节已是流程单最后一段，计划时间已到")
        parts.append(
            "收尾与结束流程单由主播或运营者主导，可按需收尾手头阶段、等待交还控制权，"
            "或若当前游玩仍值得继续，调用 rundown_control(action='renew') 续期一个周期。"
        )
    return "；".join(parts)


def format_silence_nudge_notice(
    *,
    silent_ms: int,
    consecutive_count: int = 1,
    elapsed_since_first_ms: int = 0,
    active_task_summary: str = "",
) -> str:
    """把直播间连续静默暖场提醒格式化为 ``[直播间静默提醒]`` 通知。

    首次温和提醒允许模型在暂无新变化时静默让出；当自上次实际开口以来连续收到多次提醒
    或累计静默时长达到久静阈值时，升级为久静提醒：附带当前进行中任务的进度摘要，并引导
    模型先判断眼前进展、观察或打算里有没有值得向观众说的新变化——有才提交解说，没有就
    继续等。两个档位都是判断导向，不把开口写成义务。
    """
    effective_silent_ms = max(0, int(silent_ms or 0))
    elapsed_ms = max(0, int(elapsed_since_first_ms or 0))
    count = max(1, int(consecutive_count or 1))
    display_ms = max(effective_silent_ms, elapsed_ms)
    seconds = max(1, display_ms // 1000)
    summary = " ".join((active_task_summary or "").split())
    task_clause = f"当前进行中：{summary}。" if summary else ""

    # 连续第 2 次及以上仍未开口，或静默时长已达久静阈值：升级为久静提醒，仍按判断导向给放行出口
    is_prolonged = count >= PROLONGED_SILENCE_NUDGE_COUNT or display_ms >= PROLONGED_SILENCE_MS
    if is_prolonged:
        count_note = f"（已连续第 {count} 次提醒仍未开口）" if count >= PROLONGED_SILENCE_NUDGE_COUNT else ""
        return (
            f"{SILENCE_NUDGE_PREFIX} 直播间已持续约 {seconds} 秒无人发声{count_note}。"
            f"{task_clause}"
            "看看眼下的施工进展、周边观察或接下来的打算里，有没有值得向观众说一句的新变化；"
            "有就调用一次 framework_commentary 交代，还没有就继续等，不必硬聊。"
        )
    return (
        f"{SILENCE_NUDGE_PREFIX} 直播间已连续约 {seconds} 秒无人发声。"
        f"{task_clause}"
        "若当前在跑目标进展、现场所见或下一步计划有值得跟观众聊一句的新变化，"
        "可调用一次 framework_commentary 提交简短要点（不打断在跑后台目标）；"
        "若暂时没有新变化或正忙，不必硬聊，直接结束本轮等待即可。"
    )


def _format_elapsed_duration(elapsed_ms: int) -> str:
    """把已持续时长（毫秒）转成紧凑可读文本；不足 1 分钟按秒显示，避免短阈值失真。"""
    total_seconds = max(1, int(max(0, elapsed_ms) // 1000))
    minutes, seconds = divmod(total_seconds, 60)
    if minutes > 0 and seconds > 0:
        return f"约 {minutes} 分 {seconds} 秒"
    if minutes > 0:
        return f"约 {minutes} 分钟"
    return f"约 {seconds} 秒"


def _clean_open_todo_items(
    open_todos: Sequence[str],
    *,
    max_items: int,
    max_chars: int,
) -> tuple[List[str], int]:
    """规范化未完成待办清单：去空白、保序去重、单条截断，返回 ``(展示条目, 总条数)``。"""
    cap_items = max(1, int(max_items))
    cap_chars = max(16, int(max_chars))
    seen: set[str] = set()
    cleaned_all: List[str] = []
    for raw in open_todos:
        text = " ".join(str(raw or "").split())
        if not text:
            continue
        if len(text) > cap_chars:
            text = text[: cap_chars - 1].rstrip() + "…"
        if text in seen:
            continue
        seen.add(text)
        cleaned_all.append(text)
    return cleaned_all[:cap_items], len(cleaned_all)


def format_open_todos_clause(
    open_todos: Sequence[str],
    *,
    max_items: int = MAX_IDLE_TODO_NUDGE_ITEMS,
    max_chars: int = _MAX_IDLE_TODO_ITEM_CHARS,
) -> str:
    """把未完成待办列表拼成紧凑的中性事实分句；无未完成项返回空串。"""
    shown, total = _clean_open_todo_items(open_todos, max_items=max_items, max_chars=max_chars)
    if not shown:
        return ""
    summary = "；".join(shown)
    if total > len(shown):
        summary = f"{summary}（另有 {total - len(shown)} 项）"
    return f"当前未完成待办：{summary}。"


def format_idle_todo_nudge_notice(
    *,
    idle_ms: int,
    open_todos: Sequence[str],
    max_items: int = MAX_IDLE_TODO_NUDGE_ITEMS,
    max_chars: int = _MAX_IDLE_TODO_ITEM_CHARS,
) -> str:
    """把主控态长时间无在跑主目标且待办未完成的状态格式化为中性 ``[待办提醒]``。

    只陈述已持续时长与当前未完成待办条目，不指定挑哪件、不规定顺序、不把待办自动转成执行目标，
    由模型结合现场自己决定下一步。无未完成待办时返回空串。
    """
    shown, total = _clean_open_todo_items(open_todos, max_items=max_items, max_chars=max_chars)
    if not shown:
        return ""
    elapsed_text = _format_elapsed_duration(idle_ms)
    lines: List[str] = [
        f"{IDLE_TODO_NUDGE_PREFIX} 已经{elapsed_text}没有在跑的目标了，待办清单里还有 {total} 项未完成："
    ]
    lines.extend(f"- {item}" for item in shown)
    if total > len(shown):
        lines.append(f"- （其余 {total - len(shown)} 项未展开，可用 minecraft_todo 查看全部）")
    lines.append(
        "以上只是当前进度核对，不指定先做哪一项，也不会自动转成执行目标；"
        "接下来挑哪件动手、先补齐缺的条件、更新或清理条目，还是结合现场做别的事或继续等待，都由你自己决定。"
    )
    return "\n".join(lines)


def format_lead_idle_wakeup_notice(
    *,
    open_todos: Sequence[str] = (),
) -> str:
    """生成主控态有界短休眠到点唤醒提示；存在未完成待办时一并附在文案末尾，不指定顺序。"""
    base = (
        "[系统] 短暂休整结束，请结合当前现场、待办与工作笔记自主决定下一步行动；"
        "若暂时仍无合适动作可直接结束本轮等待新事件。"
    )
    todo_clause = format_open_todos_clause(open_todos)
    if not todo_clause:
        return base
    return f"{base}{todo_clause}"


def format_wrapup_notice(*, cancelled: bool) -> str:
    """把直播间准备下播通知格式化为 ``[直播间收尾]`` / ``[直播间收尾取消]`` 消息。

    进入通知要求先提交一条本场的收尾宣告要点（带 ``wrapup_announcement=true``，经
    ``framework_commentary`` 走既有解说要点通道，主播润色后向观众播出）——本场游戏事实的
    收尾内容由游戏 Agent 在自己上下文里生成，它看得到完整回执，主播侧速览的截断转述
    不再充当收尾词的素材源；随后把手头目标收束到安全的停止点后停手待命、不再新开目标
    （不点列具体收尾步骤，收束到哪由模型按现场自行判断），收尾安排走笔记。
    收尾期的其余普通解说仍由框架侧收尾守卫直接拒回，避免与主播侧告别词背靠背
    双告别（场 90 实证）。取消通知只说明恢复常规推进。
    """
    if cancelled:
        return f"{WRAPUP_CANCELLED_NOTICE_PREFIX} 直播间的准备下播已取消，直播继续：恢复按此前的节奏正常推进即可。"
    return (
        f"{WRAPUP_NOTICE_PREFIX} 运营已发起准备下播，直播进入收尾阶段："
        "先向直播间提交一条本场的收尾宣告要点——调用 framework_commentary 带上 wrapup_announcement=true，"
        "把这一场做成了什么、拿到了什么、还有什么没做完按目标回执原样讲清，主播会润色后向观众播出；"
        "随后把手头目标收束到安全的停止点，此后停手待命，不再新开目标（含短目标）；"
        "收尾安排用 minecraft_notebook 记下来。"
    )


def format_suggestion_message(
    content: str,
    *,
    source: str = "streamer",
    source_dialogue: Optional[List[str]] = None,
) -> str:
    """把非强杀建议或副屏自留便条包装为清晰提示消息（附带去重后的来源原话）。"""
    text = " ".join((content or "").split())
    src_label = (source or "").strip() or "streamer"
    # 来自副屏 QQ 群里麦麦自己亲口答应的事项：用第一人称脑中记起口径，非强杀但提示腾出手优先办并回写结果
    if src_label in ("self_note", "cross_branch"):
        lines: List[str] = [
            (
                "[群里刚答应的事]（QQ 端转述，署名与游戏对象分别核对；补充说明只核对原事项，以下办理要求适用于待办；不强杀手上危险动作，"
                "腾出手后尽快安排办好；开始去办、全部要求都确认办完或暂时办不了时调用 maigo_update_note 回报结果，"
                "委托拍照时在用途开头保留便条编号。追问与交图用 reply 回原群，按 QQ 署名核对称呼；指定群与来源群不同就先核对交付地点；只完成一部分不要填 done；对方在游戏里撤回或叫停时用 deferred 写明取消，"
                "待办里保留便条编号 #N 以便按编号同步；有需要可顺口用 framework_commentary 跟直播间提一句）"
            ),
            f"事项内容：{text}",
        ]
    # 来自副屏 QQ 群的轻量点子：明确低于 SC 与群里刚答应的事，不打断主线且无需回报结单
    elif src_label == "group_idea":
        lines = [
            (
                "[群友提到的想法]（来自副屏 QQ 群的轻量点子，优先级明显低于直播间 SC 与 [群里刚答应的事]，"
                "与普通弹幕灵感同级；不打断手头任务，顺路且觉得好玩再采纳，不想做直接忽略即可，无需结单汇报）"
            ),
            f"想法内容：{text}",
        ]
    else:
        lines = [
            f"[直播间建议]（来源：{src_label}；非强制命令，不打断当前在跑目标，可自主决定立刻做、记进 todo 或先搁置）",
            f"建议内容：{text}",
        ]
    dialogue = _dedupe_clean_lines(source_dialogue or (), exclude=text)
    if dialogue:
        lines.append("来源原话：")
        for item in dialogue:
            lines.append(f"- {item}")
    return "\n".join(lines)
