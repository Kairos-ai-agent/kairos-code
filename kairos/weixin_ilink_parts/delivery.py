"""iLink 出站投递策略：**哪些文件可以发**，以及为什么。

从 ``kairos/weixin_ilink.py`` 拆出。这里是全部「不发」的判断：围墙之外、
忽略名单、凭据嗅探、数量与尺寸上限、以及「模型嘴上提到但本轮没真的产出」。
通道只负责调用它，不自己另写一套判断——一个文件该不该发出去，只能有一个答案。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, List, Optional, Sequence

from kairos.weixin_ilink_parts.media_cdn import (
    _PATH_TOKEN_RE,
    WEIXIN_MAX_OUTBOUND_FILES,
)
from kairos.weixin_ilink_parts.protocol import (
    WEIXIN_MEDIA_MAX_BYTES,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WEIXIN_CONTENT_SNIFF_BYTES",
    "WEIXIN_NEVER_SEND_DIRS",
    "WEIXIN_NEVER_SEND_NAMES",
    "WEIXIN_NEVER_SEND_SUFFIXES",
    "WEIXIN_NEVER_SEND_WORDS",
    "WEIXIN_SNAPSHOT_IGNORE_DIRS",
    "WEIXIN_SNAPSHOT_IGNORE_PREFIXES",
    "WEIXIN_SNAPSHOT_IGNORE_SUFFIXES",
    "WEIXIN_SNAPSHOT_MAX_ENTRIES",
    "WEIXIN_SNAPSHOT_MAX_SECONDS",
    "_candidate_path_tokens",
    "_delivery_ignored",
    "_normalize_roots",
    "_path_token_variants",
    "_refuse_to_send",
    "_resolve_first_within",
    "_snapshot_ignored_dir",
    "_snapshot_ignored_file",
    "always_plumbing_file",
    "diff_touched_files",
    "merge_sendable_candidates",
    "resolve_sendable_files",
    "select_sendable_paths",
    "self_use_tooling_file",
    "snapshot_tree_files",
]

def _candidate_path_tokens(text: str) -> List[str]:
    """从回复文本里扫出「像文件路径」的候选串（保守：最后一段必须带 ``.后缀``）。"""
    out: List[str] = []
    for match in _PATH_TOKEN_RE.finditer(text or ""):
        token = match.group(0).strip(".,;:!?…—-")
        token = token.rstrip("/\\")
        if not token:
            continue
        last = re.split(r"[\\/]", token)[-1]
        if "." not in last.strip("."):
            continue
        out.append(token)
    return out


def _path_token_variants(token: str) -> List[str]:
    """一个候选 token 的若干切法：**中文常和路径粘连**（``已生成报告.md``）。

    中文里词与词之间没有空格，所以「已生成报告.md」会是一个整 token，直接拿去解析
    会找不到文件。这里额外给出「逐步去掉**前导**非 ASCII 字符」和「逐步去掉**尾随**
    非 ASCII 字符」的变体（``已生成报告.md`` → ``生成报告.md`` → ``成报告.md`` →
    ``报告.md`` …）。**哪一个真的存在由后面的围墙判定 + ``is_file`` 决定**，所以
    这些变体只是多几次「猜」，不会凭空造出文件、也不会越过围墙。
    """
    variants = [token]
    for i, ch in enumerate(token):
        if ord(ch) > 127:
            variants.append(token[i + 1:])
        else:
            break
    for j in range(len(token) - 1, -1, -1):
        if ord(token[j]) > 127:
            variants.append(token[:j])
        else:
            break
    return variants


#: 绝不外发的**文件名**（小写比较）。这些名字本身就意味"里面是凭据/配置"，
#: 不该因为模型在回复里提了一句就被自动上传到第三方 CDN。
WEIXIN_NEVER_SEND_NAMES = frozenset({
    ".env", "settings.json", "credentials.json", "secrets.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "known_hosts", ".netrc", "netrc",
})
#: 绝不外发的**后缀**。
WEIXIN_NEVER_SEND_SUFFIXES = (
    ".env", ".pem", ".key", ".pfx", ".p12", ".jks", ".keystore", ".ppk",
    ".db", ".sqlite", ".sqlite3", ".kdbx",
)
#: 路径里出现这些**目录名**（任一层）即拒。
WEIXIN_NEVER_SEND_DIRS = frozenset({".git", ".ssh", ".gnupg", ".aws"})
#: 文件名（主名）里含这些词即拒 —— 宁可少发，也不要因为模型提了一句
#: "token.txt" 就把令牌上传出去。（这条会影响自动外发，用户仍能在文本回复里
#: 看到路径，自行决定。）
WEIXIN_NEVER_SEND_WORDS = (
    "secret", "credential", "password", "passwd", "token", "apikey", "api_key", "private",
)
#: 内容嗅探读多少字节（只读这么多，避免为一个启发式把大文件整个读进内存）。
WEIXIN_CONTENT_SNIFF_BYTES = 65536


def _refuse_to_send(path: Path) -> bool:
    """这个文件**绝不**自动外发吗？

    触发规则是启发式（"回复里提到的、工作区内真实存在的文件"），已知会把模型只是
    *提及* 的文件也选中。若不做这道闸，一句"你正在看的 ``data/settings.json``"
    就会把带密钥的文件加密上传到第三方 CDN —— 那不是 UX 问题，是凭据外泄。

    三道判据，任一命中即拒（宁可不发，文本回复照旧会把文件在哪告诉用户）：
    文件/目录名形状、后缀、以及**内容里出现凭据形状**（复用 ``kairos.sentinel``
    自己的脱敏规则；内容变了就说明里面有东西会被脱敏 ⇒ 不发）。

    实现已下沉到共享门 :func:`kairos.delivery.is_credential_like` —— 网页端
    与工作台走的是**同一套**规则，所以「微信不发、网页能下载」的不对称不再
    存在。这里保留本函数名作为通道内的入口。
    """
    from kairos.delivery import is_credential_like

    return is_credential_like(path)


# ---------------------------------------------------------------------------
# 「本轮真实产出」信号
# ---------------------------------------------------------------------------
# 出站文件不应只靠「模型嘴上有没有提到某个路径」来判断 —— 那是启发式，而且在
# 沙箱模式下模型的写盘地是 **coder 工作树**（``project.runtime.coder_worktree``
# 的 ``.path``），它嘴里的相对路径往往落不到项目根上。这里加一条**真信号**：
# 调 agent 之前对相关根（项目根 + coder 工作树）拍一次「路径 → (mtime, size)」
# 快照，agent 返回后再拍一次，**新增或 (mtime/size) 变化的文件**就是本轮真正写
# 出来的东西。快照只用于**挑候选**；发送仍走与启发式**完全同一套**安全门
# （围墙 / is_file / 大小上限 / 数量上限 / 名字黑名单 / 内容嗅探）。
#
# 全程 best-effort、有界（条目数 + 墙钟），任何异常都退化为「没有本轮产出信号」。

#: 快照扫描时**跳过**的目录名（任意一层命中即不进其子树）。集中一处，理由：
#: * ``.git`` / ``node_modules`` / ``.venv`` / ``venv`` / ``site-packages`` /
#:   ``__pycache__``：版本控制与依赖/字节码缓存 —— 它们的变动不是用户要的交付物；
#: * ``attachments``：**入站附件**暂存目录（用户自己发进来的东西）；把它当「本轮
#:   产出」回发，等于把用户刚上传的文件再弹回去，纯噪音；
#: * ``.kairos-worktrees`` / ``runs`` / 前缀 ``.kairos-``：运行时目录（沙箱工作树、
#:   任务运行记录、锁与日志）—— 工作树本身会作为**独立的根**被单独扫描，这里不重复进；
#: * ``dist`` / ``build`` / ``.mypy_cache`` / ``.pytest_cache`` / ``.tox`` / ``.eggs``：
#:   构建产物与工具缓存。
# The snapshot / diff machinery itself now lives in the neutral module
# ``kairos.file_snapshot`` (shared with the general chat lane). These names are
# re-exported here unchanged so every existing importer -- and this module's own
# ``__all__`` -- keeps working.
from kairos.file_snapshot import (  # noqa: E402  (mid-module on purpose)
    SNAPSHOT_IGNORE_DIRS as WEIXIN_SNAPSHOT_IGNORE_DIRS,
)
from kairos.file_snapshot import (
    SNAPSHOT_IGNORE_PREFIXES as WEIXIN_SNAPSHOT_IGNORE_PREFIXES,
)
from kairos.file_snapshot import (
    SNAPSHOT_IGNORE_SUFFIXES as WEIXIN_SNAPSHOT_IGNORE_SUFFIXES,
)
from kairos.file_snapshot import (
    SNAPSHOT_MAX_ENTRIES as WEIXIN_SNAPSHOT_MAX_ENTRIES,
)
from kairos.file_snapshot import (
    SNAPSHOT_MAX_SECONDS as WEIXIN_SNAPSHOT_MAX_SECONDS,
)
from kairos.file_snapshot import (
    always_plumbing_file,
    diff_touched_files,
    self_use_tooling_file,
    snapshot_tree_files,
)
from kairos.file_snapshot import (
    normalize_roots as _normalize_roots,
)
from kairos.file_snapshot import (
    snapshot_ignored_dir as _snapshot_ignored_dir,
)
from kairos.file_snapshot import (
    snapshot_ignored_file as _snapshot_ignored_file,
)

# ``_normalize_roots`` / ``_snapshot_ignored_dir`` / ``_snapshot_ignored_file``
# / ``snapshot_tree_files`` / ``diff_touched_files`` are the shared
# implementations imported above from ``kairos.file_snapshot``.


def _delivery_ignored(path: Any, roots: Sequence[Path]) -> bool:
    """这条出站候选落在**忽略名单**里吗？（出站统一门的一道，不是第二套策略）

    忽略名单就是快照那一套（``kairos.file_snapshot``）：``.git`` /
    ``node_modules`` / ``.venv`` / ``venv`` / ``site-packages`` / ``__pycache__`` /
    ``attachments`` / ``runs`` / ``dist`` / ``build`` / 前缀 ``.kairos-`` /
    后缀 ``.tmp .pyc .log .lock`` 等，**一处定义、多处复用**。

    为什么需要它：快照差集的候选天然已经过了一遍忽略名单（快照本身就跳过它们），
    但另外两路候选没有 —— **显式产物**（通用车道 ``run_chat_reply`` 的
    ``artifacts``，见 :func:`note_round_artifacts`）和**回复文本启发式**。它们是
    「模型报上来的路径」，同样可能落在 ``runs/`` / ``attachments/`` / ``*.tmp``
    里（用户刚上传的东西、运行记录、临时文件都不该回弹给他），所以在这里统一挡。

    判定方式：把候选解析到**某个围墙根之内**，对相对路径的每一层目录名 + 文件名
    套同一套忽略规则（``project/attachments/x.pdf`` 命中 ``attachments``，
    ``project/x.tmp`` 命中后缀）。不在任何根内的候选**不在这里判**（围墙判定负责），
    返回 ``False``；解析不了的路径返回 ``True``（读不清就发不出去）。
    """
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        return True
    for root in roots:
        try:
            rel = resolved.relative_to(Path(str(root)).resolve())
        except (OSError, ValueError):
            continue
        parts = rel.parts
        if not parts:
            continue
        if any(_snapshot_ignored_dir(part) for part in parts[:-1]):
            return True
        return _snapshot_ignored_file(parts[-1])
    return False


def _resolve_first_within(path: Any, roots: Sequence[Path]) -> Optional[Path]:
    """把 ``path`` 解析到**任意一个**根之内；都不在就返回 ``None``。

    与只读文件工具用**同一套**围墙（``resolve_within_root``）—— 逐根判定，
    不在任何根内（或非法路径）的候选一律丢弃。
    """
    from kairos.tools.base import resolve_within_root

    for root in roots:
        try:
            return resolve_within_root(str(path), root)
        except (PermissionError, OSError, ValueError):
            continue
    return None


def select_sendable_paths(
    paths: Sequence[Any],
    roots: Any,
    *,
    max_files: int = WEIXIN_MAX_OUTBOUND_FILES,
    max_bytes: int = WEIXIN_MEDIA_MAX_BYTES,
) -> List[Path]:
    """把一批**已知**路径过一遍与启发式完全相同的安全门，返回合格文件。

    门（与 :func:`resolve_sendable_files` 逐条一致）：围墙内（``resolve_within_root``
    逐根判定）→ **忽略名单**（:func:`_delivery_ignored`：``.git`` / ``node_modules`` /
    ``.venv`` / ``__pycache__`` / ``attachments`` / ``runs`` / ``.kairos-*`` / ``*.tmp``
    等，与快照同一份名单）→ ``is_file()`` → ``≤ max_bytes`` → 过凭据闸
    （共享门 :mod:`kairos.delivery`：名字黑名单 + 后缀 + 目录 + 内容嗅探）。
    去重、封顶 ``max_files``，顺序按传入顺序。

    另外：**探针脚本一律不发**（``check_*`` / ``probe_*`` / ``dump_*`` /
    ``*_dump*`` / ``*_debug*`` / ``*_scratch*``）—— 名字本身就说明它是干活的
    手段，不是交付物；这一条对**显式清单**同样成立（模型顺手多声明一行，
    不该让探针脚本跟着报告一起发出去）。

    「已知路径」的两路来源都走这里：快照差集（本轮真产出）与通用车道显式报上来的
    ``artifacts``（见 :func:`note_round_artifacts`）—— 一路一门，没有第二套策略。
    """
    root_list = [Path(str(r)) for r in _normalize_roots(roots)]
    if not root_list:
        return []
    seen: set = set()
    picked: List[Path] = []
    for raw in paths:
        if len(picked) >= max(0, int(max_files)):
            break
        candidate = _resolve_first_within(raw, root_list)
        if candidate is None:
            continue
        if _delivery_ignored(candidate, root_list):
            continue    # 忽略名单（.git / node_modules / runs / *.tmp …）→ 不发
        if always_plumbing_file(candidate.name):
            continue    # 探针脚本（check_*/probe_*/dump_* …）→ 不发
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
        except OSError:
            continue
        if size > max_bytes:
            continue
        if _refuse_to_send(candidate):
            continue
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        picked.append(candidate)
    return picked


def merge_sendable_candidates(
    primary: Sequence[Path],
    fallback: Sequence[Path],
    *,
    max_files: int = WEIXIN_MAX_OUTBOUND_FILES,
) -> List[Path]:
    """合并「真产出信号」与「文本启发式」候选，**同一文件只留一次**、顺序稳定。

    真产出（``primary``）在前 —— 那是这一轮真正写出来的东西，比「模型嘴上提到
    了某个旧文件」更值得先发；然后补 ``fallback`` 里没重复的，封顶 ``max_files``。
    """
    out: List[Path] = []
    seen: set = set()
    for path in list(primary) + list(fallback):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
        if len(out) >= max(0, int(max_files)):
            break
    return out


def resolve_sendable_files(
    text: str,
    root: Any,
    *,
    max_files: int = WEIXIN_MAX_OUTBOUND_FILES,
    max_bytes: int = WEIXIN_MEDIA_MAX_BYTES,
) -> List[Path]:
    """**启发式**：从回复文本里挑出「工作区内真实存在、且不超限」的文件路径。

    **这只是启发式（现在是 fallback，不是主信号）** —— ``run_chat_reply`` 与
    ``coder.chat`` 的**返回值**都只有 ``str``，没有任何「我产出了哪些文件」的字段
    （通用车道的产物走 ``run_chat_reply(artifacts_out=...)`` 出参，见
    ``kairos/skeleton/service.py``；coder 侧 ``kairos/agents/agent_parts/chat.py``
    仍是纯文本）。
    真正的「本轮产出」信号由 **快照差集**（:func:`diff_touched_files`）提供；这里
    退而求其次：**扫描回复文本里出现的、位于工作区内且真实存在的文件路径**，用来
    兜住「模型主动点名、但本轮没改动的既有文件」。最多 ``max_files`` 个、每个
    ≤ ``max_bytes``。

    围墙判定与只读文件工具**同一套**：``kairos.tools.base.resolve_within_root``
    （相对路径按 root 解析、绝对路径原样、``..``/软链都会解析后重新检查是否仍在
    root 之内；``is_full_access()`` 时按同一策略放行）。``root`` 可以是单个根，
    也可以是「项目根 + coder 工作树」的列表 —— **逐根判定**，不在任何根内的候选
    一律跳过。围墙外 / 不存在 / 目录 / 超限的候选一律跳过 —— 找不到就返回 ``[]``，
    调用方据此**不发任何文件**、只发文本。
    """
    if not text or root is None:
        return []
    root_paths = [Path(str(r)) for r in _normalize_roots(root)]
    if not root_paths:
        return []
    seen: set = set()
    picked: List[Path] = []
    for token in _candidate_path_tokens(str(text)):
        if len(picked) >= max(0, int(max_files)):
            break
        for variant in _path_token_variants(token):
            if len(picked) >= max(0, int(max_files)):
                break
            candidate = _resolve_first_within(variant, root_paths)
            if candidate is None:
                continue    # 不在任何围墙根内 / 非法路径 → 不发
            if _delivery_ignored(candidate, root_paths):
                continue    # 忽略名单（runs / attachments / *.tmp …）→ 不发
            try:
                if not candidate.is_file():
                    continue
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > max_bytes:
                continue    # 超限 → 不发
            if _refuse_to_send(candidate):
                continue    # 凭据/配置形状 → 绝不上传
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            picked.append(candidate)
    return picked


