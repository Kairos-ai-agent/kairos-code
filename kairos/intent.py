"""What the user's message actually asks for — parsed *before* any model call.

The user's complaint is that the agent "无法非常准确的理解用户命令". The reason
was structural, not a matter of prompt wording alone: nothing in the chat path
ever decided *what kind of request* a message was. One router compared the
message to a list of coding words and otherwise looked at the workspace, so
「你好」 in a repo and 「查一下上个月销售额前 10 的客户」 in a repo took exactly the
same path, and a bare 「把这个发我」 was handed to a model that had no referent
for 「这个」 and guessed.

This module is that missing decision, as a pure function:

* **act** — ``stop`` (停下/取消), ``answer`` (只要一个回答), ``file`` (要一份文件),
  ``data`` (要查/算数据), ``act`` (要动手做事), ``unknown``.
* **slots** — the parameters the act needs: *when* (上个月/2026 年/近 7 天), *what*
  (the object), *which format* (excel/word/pdf/md), and any explicit path.
* **ambiguity** — a decision the rules cannot make without guessing:「把这个发我」
  with no attachment, 「重新做一版」 with nothing to redo, an action verb with no
  object. Those must produce ONE clarifying question instead of a guessed
  execution (see :func:`clarify_question`).
* **restatement** — every request is echoed back with its slots filled
  (:func:`restatement`) before the work starts, so a misread parameter is
  visible to the user in one line instead of at the end of a wrong deliverable.

Deliberately rule-based: no model call, no latency, no token cost, and the same
input always produces the same decision (so it can be scored — see
``scripts/intent_eval.py`` and ``tests/test_intent_contract.py``). The vocabulary
lives here in one auditable place, not scattered through prompts.

The *language* of the answer is not decided here; this module only says what is
being asked, and what has to be asked back.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

# --- acts -------------------------------------------------------------------

ACT_STOP = "stop"
ACT_ANSWER = "answer"
ACT_FILE = "file"
ACT_DATA = "data"
ACT_ACT = "act"
ACT_CONFIRM = "confirm"
ACT_UNKNOWN = "unknown"

ACTS = (ACT_STOP, ACT_ANSWER, ACT_FILE, ACT_DATA, ACT_ACT, ACT_CONFIRM,
        ACT_UNKNOWN)

#: Bare acknowledgements that carry no object of their own. They are only an
#: executable instruction when the previous assistant turn asked a clarifying
#: question -- then "行" means "use the object I just asked about". Without that
#: context they stay ``unknown`` (or ``answer`` for 好的/谢谢), so an idle "行"
#: cannot be read as authorisation to go do something.
#:
#: Whole-message match only (never a substring): "改" alone is a confirmation,
#: "改一下登录超时" is an action with an object and must stay ACT_ACT.
_CONFIRM_TERMS = frozenset({
    "行", "行吧", "好", "好的", "好吧", "嗯", "嗯嗯", "可以", "是的", "对的",
    "对", "是", "确定", "确认", "收到", "ok", "okay", "go",
    "继续", "请继续", "接着做", "接着来", "做吧", "来吧", "就这么办",
    "那就这样", "按你说的", "就上面那个", "就那个", "改",
})
_CONFIRM_STRIP = " 。.!！~～…,"


@dataclass
class IntentFrame:
    """One message's request, as decisions a caller can act on."""

    act: str = ACT_UNKNOWN
    #: ``True`` when the act needs a tool (read/query/write/run) rather than
    #: just words. ``stop`` and ``answer`` never do.
    needs_tool: bool = False
    #: The user asked for a deliverable FILE (as opposed to an answer).
    wants_file: bool = False
    #: Output format when one was named: ``excel`` / ``word`` / ``pdf`` /
    #: ``ppt`` / ``md`` / ``csv`` / ``text``. Empty when the user did not say.
    output_format: str = ""
    #: Slots, echoed back before the work starts.
    when: str = ""
    what: str = ""
    path: str = ""
    extras: Dict[str, str] = field(default_factory=dict)
    #: Why the request cannot be executed as-is (empty = it can).
    ambiguity: str = ""
    #: The vocabulary hits that produced this decision (auditable).
    evidence: List[str] = field(default_factory=list)
    #: 0..1: how much evidence there is. A low value on an ``act``/``file``
    #: request is what makes the caller ask instead of guess.
    confidence: float = 0.0

    @property
    def ambiguous(self) -> bool:
        return bool(self.ambiguity)

    @property
    def is_stop(self) -> bool:
        return self.act == ACT_STOP

    @property
    def answer_only(self) -> bool:
        return self.act == ACT_ANSWER

    def to_dict(self) -> Dict[str, object]:
        return {
            "act": self.act,
            "needs_tool": self.needs_tool,
            "wants_file": self.wants_file,
            "output_format": self.output_format,
            "when": self.when,
            "what": self.what,
            "path": self.path,
            "ambiguity": self.ambiguity,
            "confidence": round(self.confidence, 2),
            "evidence": list(self.evidence),
        }


# --- vocabulary -------------------------------------------------------------
# Every list is a *word* list matched against the lowercased message. ASCII
# entries match on a leading word boundary (so "excel" hits "excel表格" but
# "stop" does not hit "stopwatch"); CJK entries match as substrings, because
# Chinese has no word spaces.

_STOP_TERMS = (
    "停下", "停止", "停", "暂停", "别做了", "别做了", "不要做了", "取消",
    "中断", "先别", "打住", "终止", "算了",
    "stop", "cancel", "abort", "halt",
)

#: A stop verb longer than this is not a stop command -- it is prose that
#: happens to contain one ("这个功能停了以后会怎样").
_STOP_MAX_CHARS = 16

#: ... and a message that ASKS about stopping is not a request to stop. Without
#: this, 「这个功能停了以后会怎样」 (11 chars) was read as a stop command and the
#: agent cheerfully stopped whatever was running instead of answering.
_QUESTION_RE = re.compile(
    r"(\?|？|怎样|怎么|如何|为什么|什么|是不是|会不会|吗|呢|能不能)", re.IGNORECASE)

# NOTE: ``_ANSWER_TERMS`` is defined once, further down, as
# ``_ANSWER_VERBS + (...)``. A second literal definition used to sit here and
# was silently overwritten by that one (a near-duplicate that lacked 看看), so
# it was removed rather than left looking authoritative.

#: Question forms that name an answer but carry no answer verb of their own.
#:
#: 「这个文件里讲了什么」 asks for exactly one thing -- an explanation -- and
#: the only marker of that is the interrogative. Without these, the request
#: parsed as ``unknown``: the router then had no semantic act to weigh
#: against the coding vocabulary, and the word 文件 sent it to the Coder lane
#: (a question about a document, answered by the coding agent).
#:
#: Every entry is a *question construction*, not a plain noun, so they cannot
#: fire on a request that merely mentions one.
_QUESTION_FORMS = (
    "讲了什么", "讲的是啥", "说了什么", "写的是什么", "讲的是什么",
    "是什么", "什么意思", "什么意思呢", "有什么", "有啥", "讲讲",
    "讲的是", "说的是", "内容是什么", "讲了", "啥意思",
)

_FILE_VERBS = (
    "帮我写", "生成", "导出", "写一份", "做一份", "整理成", "汇总成",
    "输出成", "保存成", "存成", "下载",
    "make me", "generate", "export", "write me", "create a",
)

#: Deliverable *nouns*. They mark the act (see below) but are kept in the echoed
#: object -- 「项目周报」 minus 周报 echoes as 「项目」, which tells the user nothing.
_FILE_NOUNS = (
    "报告", "文档", "表格", "清单", "ppt", "幻灯片", "周报", "月报",
    "report", "document", "spreadsheet", "deck", "slides",
)

_FILE_TERMS = _FILE_VERBS + _FILE_NOUNS

#: Lookup verbs, and the nouns they act on. Same split, same reason: the object
#: of 「查一下上个月销售额前 10 的客户」 is 「销售额 客户」, not 「客户」.
_DATA_VERBS = (
    "查一下", "查下", "查", "统计", "算一下", "算算", "计算", "汇总", "排名",
    "有多少", "多少个", "多少", "谁", "哪位", "哪个部门", "什么时候", "在哪台",
    "query", "select", "count", "sum", "average", "how many",
)

_DATA_NOUNS = (
    "前 10", "前10", "top", "销售额", "营业额", "数据", "数据库", "表里",
    "数量", "总额", "平均值", "同比", "环比", "revenue", "sales", "database",
)

_DATA_TERMS = _DATA_VERBS + _DATA_NOUNS

_ANSWER_VERBS = (
    "解释", "怎么理解", "介绍一下", "讲讲", "说说", "总结", "概括", "归纳",
    "摘要", "看一下", "看下", "看看", "explain", "compare", "tell me about",
    "summarize", "summarise",
)

_ANSWER_TERMS = _ANSWER_VERBS + (
    "为什么", "是什么", "什么意思", "区别", "对比一下",
    "怎么用", "怎么调用", "调用方式", "能做什么", "干嘛", "干啥", "干什么",
    "做什么的", "做什么用的", "有啥用",
    "是多少", "在哪儿", "在哪", "在哪里", "有没有", "是不是", "可以吗", "吗", "呢",
    "谢谢", "多谢", "好的", "收到", "你好", "您好", "辛苦",
    "what is", "what's", "why", "how does", "difference", "thanks", "hello",
)

_ACT_TERMS = (
    "改一下", "改成", "修改", "修复", "重做", "重新做", "跑一下", "运行",
    "执行", "装一下", "安装", "部署", "重启", "删掉", "删除", "加上", "添加",
    "创建", "新建", "提交", "合并", "发给他", "发我", "发给我", "同步",
    "重命名", "改名", "移动", "复制", "压缩", "解压", "再加", "加一列",
    "清一下", "清理", "清除", "删一下",
    "做一下", "做一版", "处理一下", "搞定", "弄一下",
    # Common execution verbs that used to fall through to `unknown` (and were
    # then answered with prose instead of work) when the message carried no
    # coding keyword: 「重写 / 实现 / 接入 / 回滚」are commands, not topics.
    "重写", "重构", "实现", "封装", "接入", "回滚", "替换", "覆盖",
    # Explicit "go do it" cues. Without 动手/开始做/直接做, a directive like
    # 「按你倾向的做，动手」 parsed as `unknown`, so the act/file nudge fell
    # back to the conclude nudge and the agent never produced the side effect
    # the user had just authorised.
    "动手", "开始做", "直接做", "放手做", "按你的做", "按你倾向",
    "fix", "run", "execute", "install", "deploy", "restart", "delete",
    "remove", "create", "add", "send", "rename", "move", "copy",
    "implement", "refactor", "rewrite",
)

#: Deliverable nouns that name a *format*, not a subject. Kept in the object
#: when they follow a real subject ("项目周报"), treated as "no object" alone.
_DELIVERABLE_NOUNS = frozenset({
    "报告", "文档", "表格", "清单", "幻灯片", "周报", "月报", "ppt", "excel",
    "word", "pdf", "csv", "md", "markdown", "report", "document", "deck",
    "slides", "spreadsheet",
})

#: What is removed from the message when extracting the OBJECT of a request:
#: verbs and particles only. A noun that happens to be a keyword of the act
#: (报告 / 销售额 / 周报) is what the user is asking about, so it stays.
_OBJECT_STRIP = _ACT_TERMS + _FILE_VERBS + _DATA_VERBS + _ANSWER_VERBS

#: Delivery / hand-over verbs. When one of these acts on a *named existing*
#: artifact ("把上次的报告再发一遍") the request is an action on something that
#: already exists, not "produce me a report" -- even though the message contains
#: the word 报告.
_DELIVERY_RE = re.compile(r"(发我|发给我|发一遍|发一下|发过来|发过来|发给他|发她|转给|传给|转发|send (?:me|it|him|her))")

#: Format names in the order they are checked, mapped to a canonical value.
_FORMAT_TERMS = (
    ("excel", ("excel", "xlsx", "xls", "电子表格")),
    ("csv", ("csv",)),
    ("word", ("word", "docx", ".doc")),
    ("pdf", ("pdf",)),
    ("ppt", ("ppt", "pptx", "幻灯片", "演示")),
    ("md", ("markdown", "md 文件", ".md")),
    ("text", ("txt", "纯文本")),
)

_WHEN_PATTERNS = (
    r"20\d{2}\s*年(?:\s*\d{1,2}\s*月)?",
    r"20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?",
    r"(?:上|这|本|下|该|去|今)\s*(?:个)?\s*月",
    r"(?:上|这|本|下)\s*(?:个)?\s*(?:周|星期)",
    r"(?:上|这|本)\s*(?:个)?\s*季度",
    r"第\s*[一二三四1-4]\s*季度",
    r"q[1-4]",
    r"(?:今天|昨天|前天|本周|上周|今年|去年|前年|本月|年初|年底|年初以来)",
    r"(?:近|最近|过去)\s*\d+\s*(?:天|日|周|个月|月|年)",
    r"前\s*\d+\s*(?:名|个|位|条|强)",
    r"top\s*\d+",
)

_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s，。；]+|(?:\.{1,2}/|~/)[^\s，。；]+|/[^\s，。；]+\.[A-Za-z0-9]{1,5})"
)

#: Pronouns / deictics that need an antecedent. 「把这个发我」 is not executable
#: unless an attachment / a previous deliverable supplies 「这个」.
#: ``这个`` is a pronoun only when it does not open a time expression: 「这个月
#: 还有多少预算」 has no referent to resolve, it has a date range.
_DEICTIC_RE = re.compile(
    r"(这个(?!月|周|年|季度|星期|时间)|那个(?!月|周|年|季度)|它|上面(?:的|那个)?|"
    r"刚才(?:的)?|这份|那份|这条|那条|上述)")

#: A bare file name is an object even though its extension is not a path
#: (``report.md`` has no "/" and used to be stripped down to nothing).
_FILE_SUFFIXES = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".json", ".py", ".xlsx", ".xls", ".docx",
    ".doc", ".pdf", ".pptx", ".ppt", ".html", ".htm", ".log", ".yaml", ".yml",
})


def _bare_filename(text: str) -> str:
    """The first ``name.ext`` token in ``text``, or ``""``.

    Two passes, because a filename inside a Chinese sentence is usually glued
    to the surrounding words (「把report.md转成pdf」): first split on whitespace
    and punctuation, then -- if that finds nothing -- locate a known suffix and
    walk backwards over the characters a file name may contain.
    """
    for raw in re.split(r"[\s，。；;、,！？!?]+", text):
        token = raw.strip("「」“”\"'()（）")
        lowered = token.lower()
        for suffix in _FILE_SUFFIXES:
            if lowered.endswith(suffix) and len(token) > len(suffix):
                return token
    lowered = text.lower()
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_.-")
    for suffix in _FILE_SUFFIXES:
        at = lowered.find(suffix)
        if at < 0:
            continue
        end = at + len(suffix)
        start = at
        while start > 0 and lowered[start - 1] in allowed:
            start -= 1
        name = text[start:end]
        if len(name) > len(suffix):
            return name
    return ""


#: Verbs that make a deictic a *request for action* ("把这个发我").
_VERB_RE = re.compile(
    r"(发|给|改|转|传|打开|看看|看下|看一下|读|分析|处理|导出|转成|整理|合并|压缩|删|加)"
)

#: Where a request's first clause ends. The object of the request is taken from
#: that clause, not from the whole message («查一下 X，然后发我»).
_INSTRUCTION_CUT_RE = re.compile(r"[，。；;,、!?！？" + chr(10) + "]")

#: Words that carry no object ("把这个发我" -> 「这个」; "帮我做一下" -> nothing).
_FILLER = {
    "帮我", "给我", "一下", "一个", "一份", "把", "这个", "那个", "它", "这些",
    "那些", "请", "麻烦", "你", "我", "的", "了", "吧", "呢", "啊", "好",
    "吗", "下", "再", "就", "要", "想", "能", "可以", "然后", "现在", "先",
    "重新", "做一版", "做", "搞", "弄", "来", "去", "发", "他", "她",
}

#: Tokens that are never the *object* of a request, even when they survive the
#: verb strip: output formats, destinations, and the particles a Chinese request
#: is glued together with. Without this, 「导出成 csv 放到桌面」 looked like it had
#: an object ("成 csv 放到桌面") and was executed against nothing.
_NON_OBJECT = _FILLER | {
    "excel", "xlsx", "xls", "csv", "word", "docx", "pdf", "ppt", "pptx", "md",
    "markdown", "txt", "文件", "格式", "版本", "内容", "东西", "事", "件事",
    "桌面", "工作区", "这里", "那里", "上面", "下面", "文件夹", "目录",
    "成", "为", "到", "在", "和", "跟", "与", "及", "或", "有", "还", "也",
    "一遍", "一次", "大概", "左右", "怎么", "如何", "什么", "哪", "哪个",
    "这", "那", "份", "条", "个", "张", "版", "时", "候", "后", "前",
}

#: Words that must survive the particle strip **intact**.
#:
#: The single characters in :data:`_NON_OBJECT` (时 / 候 / 后 / 前 / 个 / 要 /
#: 来 / 去 …) are stripped with a plain substring replace, and Chinese has no
#: word spaces -- so the replace cuts *inside* real words and the echoed
#: object comes out mangled:
#:
#:     「改一下登录超时时间」  ->  「登录超 间」   (超时 and 时间 both cut)
#:     「整理会议纪要」        ->  「整理会议纪」   (纪要 cut)
#:     「把时间改成下午三点」  ->  「时间 午三点」   (下午 cut)
#:
#: That string is the *object* the agent echoes back to the user, so a mangled
#: one is the user seeing the agent misunderstand them. The fix is a mask:
#: every word that would be cut is replaced by a placeholder before the strip
#: and restored afterwards, so the strip only ever hits a particle that is
#: genuinely standing alone.
#:
#: Kept as one auditable list, in the same spirit as the rest of this
#: module's vocabulary. Words that are *already* stripped as multi-character
#: filler are deliberately absent (现在 / 然后 / 可以 / 一下 / 一份 …): those
#: are meant to go.
_PROTECTED_WORDS = (
    # -- 了 --
    "了解", "有了", "了结", "了不起",
    # -- 的 --
    "我的", "目的", "别的", "似的", "有的",
    # -- 好 / 吗 / 呢 / 吧 / 啊 --
    "友好", "美好", "爱好", "恰好", "刚好", "友好", "好吗", "行吗", "是吗",
    "的呢", "好吧", "走吧", "啊哈", "好啊", "干嘛", "要么",
    # -- 下 --
    "下班", "下午", "上午", "下面", "以下", "剩下", "底下", "手下", "楼下",
    "天下", "下班", "下列", "下载",
    # -- 再 / 就 --
    "再次", "再见", "一再", "就是", "就要", "成就", "就业", "就此",
    # -- 要 --
    "需要", "主要", "重要", "要求", "简要", "纪要", "想要", "要素", "要点",
    "必要", "答应", "首要",
    # -- 想 / 能 / 先 --
    "想法", "想做", "思想", "能力", "可能", "本能", "性能", "才能", "先生",
    "首先", "优先", "先后", "功能", "能耗", "效能",
    # -- 做 / 搞 / 弄 --
    "制作", "工作", "做法", "协作", "做主", "做人", "搞定", "搞好", "弄好",
    "弄错",
    # -- 来 / 去 --
    "未来", "后来", "原来", "过来", "看来", "来自", "历来", "由来", "过去",
    "去年", "出去", "回去", "去掉", "失去",
    # -- 发 / 他 / 她 / 把 --
    "发现", "开发", "发布", "发送", "发生", "出发", "转发", "研发", "发挥",
    "发明", "他们", "其他", "她们", "把手", "一把",
    # -- 你 / 我 / 它 / 请 --
    "你们", "你好", "我们", "它们", "请问", "请假", "申请", "邀请",
    # -- 时 --
    "时间", "超时", "有时", "同时", "当时", "临时", "定时", "时分", "时区",
    "小时", "时刻", "延时", "暂时", "时事",
    # -- 候 --
    "时候", "气候", "候选", "等候",
    # -- 后 --
    "最后", "以后", "落后", "后面", "后台", "事后", "后端", "前后", "然后",
    "背后", "稍后", "后果",
    # -- 前 --
    "以前", "目前", "提前", "前面", "前端", "前景", "前任", "从前", "事前",
    "前提",
    # -- 个 / 张 / 版 / 条 --
    "各个", "每个", "个人", "个别", "个体", "三个", "两个", "五个", "上个",
    "半个", "一张", "两张", "纸张", "张开", "张量", "版本", "出版", "版面",
    "新版", "旧版", "版式", "条件", "条目", "一条", "两条", "条形", "面条",
    "条例",
    # -- 份 / 这 / 那 --
    "身份", "份额", "部分", "份子", "年份", "这里", "这些", "这样", "这种",
    "这么", "这份", "这次", "那里", "那些", "那样", "那种", "那么", "那份",
    "那边",
    # -- 成 / 为 / 到 / 在 --
    "完成", "生成", "成功", "成为", "构成", "成本", "成果", "达成", "形成",
    "建成", "作为", "因为", "认为", "行为", "为了", "为止", "为期", "到达",
    "得到", "说到", "来到", "到底", "至少", "直到", "周到", "存在", "正在",
    "在意", "在于", "实在", "所在",
    # -- 和 / 跟 / 与 / 及 / 或 --
    "和平", "温和", "和解", "柔和", "跟随", "跟踪", "跟前", "与其", "参与",
    "给予", "与会", "及时", "以及", "涉及", "来得及", "普及", "或者", "或许",
    "否则", "或是",
    # -- 有 / 还 / 也 --
    "所有", "没有", "有效", "拥有", "有些", "有关", "有利", "有理", "有无",
    "有趣", "还有", "归还", "还原", "尚未", "也是", "也许", "也好",
)

#: Placeholder marker for a masked word. A control character that cannot occur
#: in the message, so the strip can never damage it, and short enough to keep
#: the masked text readable in a trace.
_MASK_PREFIX = "\x00K"


def _hits(text: str, terms) -> List[str]:
    """Vocabulary hits in ``text`` (word-boundary for ASCII, substring for CJK)."""
    lowered = text.lower()
    found: List[str] = []
    for term in terms:
        if term.isascii():
            if re.search(r"(?<![a-z0-9_])" + re.escape(term), lowered):
                found.append(term)
        elif term in lowered:
            found.append(term)
    return found


def _first_when(text: str) -> str:
    for pattern in _WHEN_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0).strip()
    return ""


def _first_format(text: str) -> str:
    lowered = text.lower()
    for name, terms in _FORMAT_TERMS:
        for term in terms:
            if term.isascii():
                if re.search(r"(?<![a-z0-9_])" + re.escape(term), lowered):
                    return name
            elif term in lowered:
                return name
    return ""


#: A format name only means "produce this format" when the message frames it as
#: the OUTPUT ("转成 pdf" / "导出 excel"), not when it names the INPUT
#: ("总结这个 pdf 的第三章"). Without this distinction a summarise-the-attachment
#: request was classified as "write me a file".
_OUTPUT_FRAME_RE = re.compile(
    r"(转成|转为|转换成|导出|输出成|输出为|做成|写成|存成|保存成|生成|给(?:我|我一份)|"
    r"要.{0,4}(?:excel|word|pdf|表格|格式)|"
    r"(?:excel|word|pdf|ppt|csv)\s*(?:格式|文件|版))",
    re.IGNORECASE,
)


def _mask_protected(text: str) -> tuple:
    """Replace every protected word with an opaque placeholder.

    Returns ``(masked_text, mapping)`` where ``mapping`` maps each placeholder
    back to the word it stands for. The placeholders contain no character the
    strip below looks for, so a protected word survives it untouched.
    """
    mapping = {}
    masked = text
    for index, word in enumerate(_PROTECTED_WORDS):
        if word in masked:
            token = _MASK_PREFIX + str(index) + "\x00"
            masked = masked.replace(word, token)
            mapping[token] = word
    return masked, mapping


def _unmask(text: str, mapping: dict) -> str:
    """Restore the words :func:`_mask_protected` hid."""
    for token, word in mapping.items():
        text = text.replace(token, word)
    return text


def _strip_object(text: str, when: str = "") -> str:
    """The object of the request: the message minus its verbs, formats, filler.

    Not NLP — a bounded heuristic that only has to be good enough to *echo*
    back ("你要的是：上个月的销售额前 10 客户"), because a wrong echo is caught
    by the user in one line while a wrong execution is caught at the end.

    Returns ``""`` when nothing content-bearing survives, which is what turns
    「帮我做一下」 / 「导出成 csv 放到桌面」 into a clarifying question instead of
    a guessed execution.

    The one subtlety is Chinese word boundaries: there are none, so stripping
    a particle with a substring replace cuts *inside* real words (「超时」 ->
    「超」, 「纪要」 -> 「纪」). Every word that would be cut is therefore masked
    out first (see :data:`_PROTECTED_WORDS`) and restored at the end, so only a
    particle that genuinely stands alone is removed.
    """
    body = _INSTRUCTION_CUT_RE.split(text.strip())[0]
    if when:
        # Drop the date range first: it is a slot of its own, and leaving it in
        # made the echo read "对象=上 月 客户 / 时间=上个月".
        body = body.replace(when, " ")
    body, protected = _mask_protected(body)
    for term in _OBJECT_STRIP:
        if term.isascii():
            body = re.sub(r"(?<![a-z0-9_])" + re.escape(term), " ", body,
                          flags=re.IGNORECASE)
        else:
            body = body.replace(term, " ")
    for word in sorted(_NON_OBJECT, key=len, reverse=True):
        body = body.replace(word, " ")
    body = _unmask(body, protected)
    # Whatever is left has to contain a real token: a single stray particle is
    # not an object.
    tokens = [t for t in re.split(r"\s+", body) if t and t not in "的了吗吧呢啊和与"]
    leftovers = " ".join(tokens).strip(" ，。；;、的")
    if not any(len(t) >= 2 or t.isdigit() for t in tokens):
        return ""
    return leftovers[:60]


def is_bare_confirmation(text: object) -> bool:
    """Whether ``text`` is a whole-message acknowledgement with no object.

    Used by the entrance to decide whether a short reply can be bound to the
    previous clarifying question. Deliberately strict: punctuation is stripped
    only at the edges, so 「改一下登录超时」 never matches 「改」.
    """
    if not isinstance(text, str):
        return False
    return text.strip().strip(_CONFIRM_STRIP).lower() in _CONFIRM_TERMS


def parse_intent(
    text: object,
    *,
    has_attachment: bool = False,
    has_recent_deliverable: bool = False,
    last_reply_was_clarify: bool = False,
) -> IntentFrame:
    """Parse one user message into an :class:`IntentFrame`.

    ``has_attachment`` (a file pasted/attached with this turn) and
    ``has_recent_deliverable`` (the project produced a file earlier, so
    「重新做一版」 has a referent) are what turn a deictic message from
    *ambiguous* into *executable*. Both default to ``False``: without evidence
    the parser asks, it does not guess.

    ``last_reply_was_clarify`` is the third referent: when the agent's last
    answer was one of the questions from :func:`clarify_question`, a bare
    "行" / "继续" / "改" is an instruction to carry on with the object that
    question named. Without it those words stay ``unknown`` -- a stray "行"
    in an idle thread must never be read as authorisation to go act.

    Never raises: an empty/None message yields an ``unknown`` frame with no
    ambiguity (an empty message is rejected by the route layer, not parsed).
    """
    frame = IntentFrame()
    if not isinstance(text, str) or not text.strip():
        frame.act = ACT_UNKNOWN
        return frame
    message = text.strip()

    # 1) Stop. A short message that is a stop command ends the turn -- no model
    #    call, no tool: the user asked for the work to stop, not for a chat.
    stop_hits = _hits(message, _STOP_TERMS)
    if stop_hits and len(message) <= _STOP_MAX_CHARS             and not _QUESTION_RE.search(message):
        frame.act = ACT_STOP
        frame.needs_tool = False
        frame.confidence = 0.9
        frame.evidence = [f"stop:{h}" for h in stop_hits[:2]]
        return frame

    # 1b) Confirmation. ONLY when the previous turn asked one of our clarifying
    #     questions: that question supplies the missing object. This is the
    #     short-token path ("行" / "继续" / "改") that used to parse as unknown
    #     with confidence 0.20 and get the "don't go find work" prompt -- the
    #     user's acknowledgement was silently dropped. Without the context the
    #     same words keep their old meaning (寒暄 / unknown), so typing "ok" at
    #     an idle agent still cannot start an action.
    if last_reply_was_clarify and is_bare_confirmation(message):
        frame.act = ACT_CONFIRM
        frame.needs_tool = False  # the tool need is decided by the prior frame
        frame.confidence = 0.9
        frame.what = "上一轮澄清的对象"
        frame.evidence = ["confirm:previous_clarify", f"text:{message}"]
        return frame

    # 2) Slots first: they decide whether a file/data request is executable.
    frame.when = _first_when(message)
    frame.output_format = _first_format(message)
    path_match = _PATH_RE.search(message)
    frame.path = path_match.group(0) if path_match else ""
    if not frame.path:
        frame.path = _bare_filename(message)
    file_hits = _hits(message, _FILE_TERMS)
    data_hits = _hits(message, _DATA_TERMS)
    act_hits = _hits(message, _ACT_TERMS)
    answer_hits = _hits(message, _ANSWER_TERMS)
    question_hits = _hits(message, _QUESTION_FORMS)
    frame.what = _strip_object(message, when=frame.when)
    # A bare deliverable noun is not an object: 「给我 excel 表格的报告」 says what
    # FORMAT it wants, not what the report is about. Only such a noun left over
    # means the request cannot be executed without guessing.
    if frame.what and all(
            token in _DELIVERABLE_NOUNS for token in frame.what.split()):
        frame.what = ""

    deictic = _DEICTIC_RE.search(message)
    deictic_action = bool(deictic and _VERB_RE.search(message))
    output_frame = bool(_OUTPUT_FRAME_RE.search(message))
    delivery = bool(_DELIVERY_RE.search(message))

    # 3) The act, strongest signal first: file > data > act > answer.
    #    A format name is only an OUTPUT request when the message frames it that
    #    way ("转成 pdf"); "总结这个 pdf" names the INPUT and stays an answer.
    #    A delivery verb ("把上次的报告再发一遍") names an EXISTING artifact, so
    #    the word 报告 there is not a request to write one.
    if (file_hits or (frame.output_format and output_frame and not data_hits)) \
            and not delivery:
        frame.act = ACT_FILE
        frame.wants_file = True
        frame.needs_tool = True
        frame.confidence = 0.85 if file_hits else 0.6
        frame.evidence += [f"file:{h}" for h in file_hits[:3]]
        if frame.output_format:
            frame.evidence.append(f"format:{frame.output_format}")
    elif data_hits:
        frame.act = ACT_DATA
        frame.needs_tool = True
        frame.confidence = 0.8
        frame.evidence += [f"data:{h}" for h in data_hits[:3]]
        if frame.when:
            frame.evidence.append(f"when:{frame.when}")
    elif act_hits or deictic_action or delivery:
        frame.act = ACT_ACT
        frame.needs_tool = True
        frame.confidence = 0.7 if (act_hits or delivery) else 0.5
        frame.evidence += [f"act:{h}" for h in act_hits[:3]]
        if delivery:
            frame.evidence.append("delivery")
    elif answer_hits or question_hits:
        frame.act = ACT_ANSWER
        frame.needs_tool = False
        frame.confidence = 0.75 if answer_hits else 0.7
        frame.evidence += [f"answer:{h}" for h in answer_hits[:2]]
        if question_hits:
            frame.evidence += [f"question:{h}" for h in question_hits[:2]]
    else:
        frame.act = ACT_UNKNOWN
        frame.confidence = 0.2

    # 4) Ambiguity. Only an action-shaped request can be ambiguous: an answer
    #    request is executable as-is even when short.
    if frame.act in (ACT_FILE, ACT_ACT, ACT_DATA):
        # Only when the message really has nothing else to act on: 「谁负责这个
        # 项目」 mentions 「这个」 but its object (项目) is right there.
        if (deictic and not frame.what and not frame.path
                and not (has_attachment or has_recent_deliverable)):
            frame.ambiguity = (
                f"「{deictic.group(1)}」没有可指的對象：这一轮没有附件，"
                "之前也没有产出过文件"
            )
        elif not frame.what and not frame.path and not has_attachment:
            # A verb with no object at all ("帮我做一下", "导出成 csv 放到桌面").
            if has_recent_deliverable:
                frame.what = "上一版产出"
            else:
                frame.ambiguity = "只有动作，没有说要处理什么"
    elif (frame.act == ACT_UNKNOWN and not frame.what
          and _VERB_RE.search(message) and len(message) <= 12):
        # A bare request ("给我看看") with no object and no recognisable act:
        # nothing here can be executed, and guessing what 「看看」 points at is
        # exactly the failure this module exists to avoid.
        frame.ambiguity = "只有动作，没有说要处理什么"
    if frame.ambiguity:
        frame.confidence = min(frame.confidence, 0.4)
        frame.evidence.append("ambiguous")
    return frame


def is_clarify_question(text: object) -> bool:
    """Whether a message is one of OUR clarifying questions.

    The entrance calls this on the last assistant bubble before handing a
    short reply to :func:`parse_intent`. Kept next to :func:`clarify_question`
    so the two cannot drift: a new clarify wording added there must be added
    here, or "行" after it silently loses its referent again.
    """
    if not isinstance(text, str):
        return False
    return text.lstrip().startswith((
        "「这个」是哪一份？", "要我做成什么文件？", "要查哪个数据？",
        "具体要我处理哪一件事？",
    ))


def clarify_question(frame: IntentFrame) -> str:
    """The ONE question to ask when the frame is ambiguous.

    One question, naming the missing slot — not a menu, and never a
    re-explanation of what the agent could do. Empty when nothing is missing.
    """
    if not frame.ambiguous:
        return ""
    if "可指" in frame.ambiguity or "这个" in frame.ambiguity:
        return "「这个」是哪一份？把文件发我、说个路径，或者说「就上面那个」，我马上办。"
    if frame.act == ACT_FILE:
        return "要我做成什么文件？（比如「上个月销售额前 10 的客户，excel」）"
    if frame.act == ACT_DATA:
        return "要查哪个数据？（来源：哪个文件/表，时间范围是哪一段）"
    return "具体要我处理哪一件事？（对象 + 要的结果，一句话就行）"


def parse_for_entrance(
    text: object,
    *,
    has_attachment: bool = False,
    project_root: object = None,
    last_reply_was_clarify: bool = False,
) -> IntentFrame:
    """Parse a message at an *entrance*, deriving the context it depends on.

    ``parse_intent`` needs to know whether deictics have a referent. The web
    route can answer that from the DB and the workspace; the IM / WeChat
    entrances only have the project, so this derives it the same way:

    * the previous reply was our clarifying question -> act now, do not ask again;
    * the workspace holds a document written in the last two days -> 「上一版」
      exists.

    Bounded and best-effort: a failed scan only means one extra question.
    """
    import time as _time
    from pathlib import Path as _Path

    recent = bool(last_reply_was_clarify)
    if not recent and project_root is not None:
        try:
            root = _Path(str(project_root))
            doc_exts = {".md", ".xlsx", ".csv", ".docx", ".pdf", ".pptx"}
            now = _time.time()
            seen = 0
            for pattern in ("*", "outputs/*"):
                for path in root.glob(pattern):
                    seen += 1
                    if seen > 400:
                        break
                    if (path.is_file() and path.suffix.lower() in doc_exts
                            and now - path.stat().st_mtime < 48 * 3600):
                        recent = True
                        break
                if recent:
                    break
        except OSError:
            recent = False
    # ``recent`` also becomes true when a document was produced in the last
    # 48h -- that is a referent for 「上一版」, NOT proof that we asked a
    # clarifying question. Only the explicit flag may authorise a bare "行";
    # folding ``recent`` in here would turn an idle acknowledgement into work.
    return parse_intent(text, has_attachment=has_attachment,
                        has_recent_deliverable=recent,
                        last_reply_was_clarify=bool(last_reply_was_clarify))


def restatement(frame: IntentFrame) -> str:
    """One line echoing the parameters back, for the model to state up front.

    Every slot the user gave is repeated; every slot the act *needs* but the
    user did not give is named as "按默认处理". That is the difference between
    a misread parameter being caught in the first line of the reply and being
    discovered after the wrong report was written.
    """
    if frame.act == ACT_STOP:
        return ""
    pieces: List[str] = []
    if frame.what:
        pieces.append(f"对象={frame.what}")
    if frame.when:
        pieces.append(f"时间={frame.when}")
    if frame.output_format:
        pieces.append(f"产出={frame.output_format}")
    elif frame.wants_file:
        pieces.append("产出=文件")
    elif frame.act == ACT_ANSWER:
        pieces.append("产出=直接回答（不写文件）")
    elif frame.act == ACT_DATA:
        pieces.append("产出=数据结果")
    if frame.path:
        pieces.append(f"路径={frame.path}")
    if not pieces:
        return ""
    return "；".join(pieces)


def _slot_count(frame: IntentFrame) -> int:
    """How many slots the request actually carries.

    One slot means there is nothing to misread -- the object, or the format,
    or the time range, but only one of them -- so restating it back would
    be ceremony rather than a check. Two or more means a misread is
    possible (the right object, the wrong month), and that is exactly when
    the one-line restatement earns its place.
    """
    count = 0
    if frame.what:
        count += 1
    if frame.when:
        count += 1
    if frame.output_format:
        count += 1
    if frame.path:
        count += 1
    return count


def prompt_block(frame: Optional[IntentFrame]) -> str:
    """The contract block appended to a lane's system prompt.

    Three sentences, in the order the turn runs: what the request is, what to
    echo, and when to stop and ask. Without this the model reads the same
    message with no statement of what kind of request it is, which is how
    「给我 excel 表格的报告」 turned into three paragraphs of prose.
    """
    if frame is None:
        return ""
    if frame.act == ACT_STOP:
        return ""
    lines = [
        "### 这条请求已经被解析过（照做，不要重新猜）",
        f"- 类型: {frame.act}"
        + ("（要产出文件）" if frame.wants_file else "")
        + ("（要查/算数据）" if frame.act == ACT_DATA else "")
        + ("（只要回答）" if frame.act == ACT_ANSWER else "")
        + ("（要动手执行）" if frame.act == ACT_ACT else ""),
    ]
    echo = restatement(frame)
    if echo:
        lines.append(f"- 已知要素: {echo}")
        # The restatement exists to make a **misread parameter** visible in
        # one line -- so it is asked for when there IS a parameter to
        # misread. On a request with a single element (a plain question, a
        # single object) it would be pure ceremony: the model opens every
        # reply with a restatement of what was just asked, which is the
        # "太复杂" the user complained about.
        if _slot_count(frame) >= 2:
            lines.append(
                "- 回复的第一句先把上面的要素回述一遍（「按你的要求：…」），"
                "然后立刻开始做；不要复述计划，不要把全文贴进聊天窗口。"
            )
    if frame.wants_file:
        lines.append(
            "- 必须用 file_write/编辑工具真的把文件写进工作区，再把路径告诉我；"
            "只描述或只贴内容等于没做。"
        )
    elif frame.act == ACT_ANSWER:
        lines.append("- 这一轮不要写文件、不要调用工具，直接回答。")
    elif frame.act == ACT_DATA:
        # 查/算是"给结果"，不是"交付文件"。没这条，全局纪律块的"交付物必须是
        # 可验证的产物 + 文件"会被读成"查完要写一份报告"，于是每个数据问题
        # 都变成一份文件。
        lines.append(
            "- 查/算完直接把结果答出来；用户没说要导出，就不要写文件、不要生成报告。"
        )
        if not frame.when:
            lines.append(
                "- 用户没给时间范围：先按最近一个完整月计算，并在回答里写明用的是哪一段，"
                "不要反问。"
            )
    elif frame.act == ACT_ACT:
        # "动手"是改用户点名的对象，不是再写一份说明动手过程的文件。
        lines.append(
            "- 只处理用户点名的那个对象（改代码/跑命令/加配置等）；用户没要文档或报告，"
            "就不要写报告、总结或说明文件，做完在回复里说清改了什么。"
        )
    elif frame.act == ACT_CONFIRM:
        # The bare "行" after our own clarifying question. The object is in the
        # history, NOT in this message: tell the model to read the question it
        # just asked and carry it out, with NO second question. This directly
        # overrides the standing "don't ask twice" rule being read as "don't
        # act" -- the two used to cancel out and the turn ended in prose.
        lines.extend([
            "- 用户在确认上一条消息里我们问的那个澄清问题；对象就是那条问题里"
            "点名的东西，不要再问第二遍。",
            "- 直接按那个对象把事情做完，然后汇报结果；不要只回答「好的」或"
            "复述计划，也不要额外写一份说明文件。",
        ])
    elif frame.act == ACT_UNKNOWN:
        # 没听懂时的正确动作是简短作答或问一句，不是"找点事做、写个报告交差"。
        # A bare confirmation is NOT unknown any more when the entrance passes
        # the clarify flag -- see ACT_CONFIRM above.
        lines.append(
            "- 没有识别出明确的动手任务：直接简短作答，或问一句澄清；"
            "不要自己找活干，更不要写文件或报告。"
        )
    if frame.ambiguous:
        lines.append(
            f"- 这条请求有歧义（{frame.ambiguity}）：先问一句"
            f"「{clarify_question(frame)}」再动手。"
        )
    return "\n".join(lines)
