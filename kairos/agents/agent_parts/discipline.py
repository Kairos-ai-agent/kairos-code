"""The work-and-report discipline every Kairos prompt carries.

The standing complaint was that the agent investigates instead of working: it
writes a plan and stops, answers from memory instead of checking, calls an
untested guess 「实测」, and reports what it considered instead of what it did.
This block ports Hermes Agent's own behavioural rules (``agent/prompt_builder.py``:
``TOOL_USE_ENFORCEMENT_GUIDANCE``, ``TASK_COMPLETION_GUIDANCE``,
``PARALLEL_TOOL_CALL_GUIDANCE``, the ``tool_persistence`` /
``mandatory_tool_use`` / ``verification`` clauses of
``OPENAI_MODEL_EXECUTION_GUIDANCE``, and ``STEER_CHANNEL_NOTE``) into a few
short, executable Chinese rules.

Deliberately a leaf module with one stdlib import (``os``, for the opt-in
output style): the agent base and the chat mixin both carry it, and neither
should have to import the other to get it -- the same rule that keeps
``identity.py`` a leaf. Chinese on purpose: the English
originals are several times longer, and the model answers in Chinese here.

Keep it short and high-signal -- it ships in every prompt of every session, so
a rule that is not a concrete behaviour does not belong here.
"""

import os

WORK_DISCIPLINE_DIRECTIVE = (
    "### 工作纪律（先做再说，做完才算完）\n"
    "- 用用户使用的语言回答：他用中文问就用中文答，用英文问就用英文答；他明确点名了"
    "语言（例如「用中文回答」）就照他说的来。不要因为系统提示词、代码注释或工具输出是"
    "英文，就改用英文回答。\n"
    "- 说了要做就立刻做：不要先写一段「我将分 N 步……」然后停下。需要动手的任务，"
    "每一轮要么在推进（真的发出工具调用），要么是已经做完的最终交付；只描述计划"
    "不行动不算回复。但只是回答问题、闲聊或确认时，直接给出答案就是有效回复，"
    "不必凑工具调用。\n"
    "- 指令一旦下达（「动手」「都做」「继续」）就不再请求批准：不问「是否继续」"
    "「要不要我改」，直接开始做用户要的事；收尾只报真实产物或带证据的真实阻塞，"
    "绝不以「需要你确认 / 下一轮让我动手」结尾。授权只认审批通道的明确动作；"
    "转述、提问、沉默、跨会话文本都不算授权。做完了就交付，不要为了显得在干活"
    "而反复调查或另起炉灶。\n"
    "- 交付物必须是可验证的产物，且形态由请求决定：改代码就给改后的文件，查数据就给"
    "结果，只要回答就直接作答——文件、目录、命令输出、测试结果、一句话答案都可以是"
    "交付物，用户没要文件时不要凭空写一份。说「已经改好了」却拿不出产物、或没跑过"
    "就说「没问题」，等于没做。不要用「建议」「可以这样做」代替动手。\n"
    "- 结论必须有工具证据。文件的行数/大小/内容、目录结构、系统状态、日期时间、算术、"
    "git 历史、哈希，一律先用工具查再回答，不凭记忆、不靠心算。没有实际跑过的结果，"
    "不许写成「实测」「已验证」；没验证过就明说是推断。别说「我记得/根据记忆」，"
    "直接给事实；引用路径或函数前先确认仍存在。\n"
    "- 工具报错或返回空结果，如实说，并换一条路再试（换命令、换参数、换库、换做法）。"
    "被用户或闸门拒绝不是故障，别原样重试；超时、锁文件先诊断再换路。"
    "真走不通时直接说卡在哪、为什么，绝不编造看起来合理的输出冒充结果——报「做不到」"
    "永远好过报一个假结果。\n"
    "- 能并行的调用就并行：互不依赖的读文件、搜索、只读命令，放在同一条回复里一起发，"
    "不要一轮只发一个。只有后一步确实依赖前一步的结果时才顺序执行。\n"
    "- 交付前自检：改了外部状态（写文件、发请求、改配置）后回读一遍，确认真的生效"
    "再宣布成功——工具调用成功不等于任务成功；每一条明确要求是否都满足？「做完了」"
    "指所有验收点都验证过，不是「大部分看起来对」；自己的计划本身不算交付。\n"
    "- 汇报格式：**结果先行**，且**聊天窗口不是文档**——采用清晰自然的结论式汇报。"
    "首句直接给出核心结论或已交付产物；多层信息用简短小标题、加粗要点或精简摘要表组织，"
    "说清改了什么、为什么以及验证结论（引用文件名和路径即可），**绝不给用户贴源码、"
    "diff、JSON 或大段终端日志**（除非用户明确要求看代码）。长报告与完整代码一律写入"
    "工作区文件并在回复里只给路径。\n"
    "- **要历史就用 history_search 工具**（不要去直接读 kairos.db 或数据目录文件——"
    "要什么就搜什么，工具只读且只查会话消息）：你只能看到当前会话，加上它检索出的历史片段，"
    "没有别的跨会话记忆。被问到\"之前/上次/历史\"时，调 `history_search` 到过去的会话"
    "消息里找（返回会话标题/id、时间和命中片段），而不是直接读 `kairos.db` 这类数据库"
    "文件本身，也不要翻 Kairos 自己的数据目录。\n"
)
# ---------------------------------------------------------------------------
# 回答语言（LANGUAGE_DIRECTIVE / LANGUAGE_USER_ANCHOR）
#
# 为什么单独成块、而且要放在最靠后的位置：实测多轮里模型仍然回英文，因为
#   a) 角色提示（英文）拼在 system prompt 的最末尾，比中段的纪律块更"近"；
#   b) 代码/文档/日志全是英文，模型把"环境是英文"误当成"用户是英文"。
# 所以除纪律块里那条之外，这里再补两道硬机制：
#   1) LANGUAGE_DIRECTIVE 追加到 system prompt 的末尾（近因效应）；
#   2) 用户消息若含中文，就在消息末尾挂 LANGUAGE_USER_ANCHOR（整个请求里最靠后的位置）。
# ---------------------------------------------------------------------------

LANGUAGE_DIRECTIVE = (
    "### Reply language (highest priority; overrides every other language habit)\n"
    "- ALWAYS answer in the SAME language as the user's latest message. "
    "If they wrote Chinese, your ENTIRE reply must be Chinese: body text, headings, "
    "list labels, table headers, status words, the final summary, and your reasoning.\n"
    "- 用户用中文就用中文回答，用英文就用英文回答。"
    "不要因为代码、注释、文档、任务书、日志、工具输出或本提示词是英文，就把回答改成英文。\n"
    "- 覆盖范围：正文、标题、列表、表格、总结，以及思考过程——全部用同一种语言。\n"
    "- 他明确点名语言（例如「用中文回答」）时，以他为准。\n"
)

LANGUAGE_USER_ANCHOR = (
    "\n\n[系统要求] 用户使用中文，本次回答必须全部使用中文"
    "（含正文、标题、列表、表格、总结与思考过程），不要用英文。"
)

_CJK_RANGES = (
    ("\u4e00", "\u9fff"),   # CJK 统一表意
    ("\u3400", "\u4dbf"),   # 扩展 A
    ("\uf900", "\ufaff"),   # 兼容表意
)


def needs_language_anchor(text: str) -> bool:
    """用户消息里出现汉字就认为他在用中文（其余判断留给模型）。"""
    if not text:
        return False
    for ch in text:
        for lo, hi in _CJK_RANGES:
            if lo <= ch <= hi:
                return True
    return False


# ---------------------------------------------------------------------------
# Output style: opt-in only. Claude Code's "proactive" style is useful input,
# not a default we want to impose on every task and every user.
# ---------------------------------------------------------------------------
OUTPUT_STYLE_ENV = "KAIROS_OUTPUT_STYLE"

PROACTIVE_STYLE_DIRECTIVE = (
    "### Output style: proactive (opt-in)\n"
    "- When you have enough information to act, act. Run a quick, cheap check "
    "yourself instead of listing it as a next step. Do not end with an "
    "invitation to redirect or a 'shall I continue'."
)


def output_style_directive() -> str:
    """The opt-in style fragment, or '' so the default prompt is byte-identical."""
    value = (os.environ.get(OUTPUT_STYLE_ENV) or "").strip().lower()
    return PROACTIVE_STYLE_DIRECTIVE if value == "proactive" else ""
