# Kairos Code 安全威胁模型（Windows 沙箱边界与残余风险）

> 状态：记录**当前实现事实**，不声明超出代码的保证。
> 依据：`kairos/sandbox/__init__` 模块文档、`kairos/sentinel.py`、`kairos/shell_guard.py`、
> `kairos/data_guard.py`、`kairos/approval_scope.py`、`kairos/mcp_client.py`，
> 以及 `Kairos Code Agent 专业审查报告 2026-11-19.md` 的 P0-2 / P0-3 / P2-1 项。
> 相关评测：`examples/guardrail_eval.json`（CI `guardrail-eval` job）。

## 1. 保护对象与信任边界

- **受保护资产**：工作区源码、本机凭据文件、应用自身密钥库、用户数据、外发通道。
- **不可信输入**：IM/微信/企微/飞书消息、MCP 返回内容、网页与文件内容、模型输出中的注入文本。
- **边界执行点**：Sentinel（工具授权）、shell_guard（命令结构审查）、data_guard（只读数据策略）、
  MCP 命令 allowlist（安装/启动防线）、read_scope / access_control（会话读取范围与 fullAccess 否决）。
- **本模型不假设** OS 层面的 FS/网络隔离（见第 2 节）：本机防御是"应用内策略 + OS 账号权限"，
  不是 jail。

## 2. 沙箱：平台能力边界（事实）

`kairos/sandbox/__init__.py` 自述三层策略，实际能力如下：

| 层 | 平台 | 实际做了什么 | 没做什么 |
|---|---|---|---|
| Deny-list | 全部 | 命令行子串/正则匹配（如 `rm -rf /`、`curl … \| sh`、`format C:`），进程内、开销低 | 只看文本，不理解 shell 结构；可被变形绕过（详见 `shell_guard` 模块文档的六种 `rm` 形态） |
| Landlock | Linux kernel ≥ 5.13 | 文件系统 allow-list  confines 到项目树；设置 `PR_SET_NO_NEW_PRIVS` | **网络未 confinement**（`handled_access_net=0`）；内核过旧/无权限时静默退化为 deny-list only |
| Job Object | **Windows** | `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`：父进程关闭时终止子进程树 | **没有文件系统 confinement，没有网络 confinement**（未使用受限 token / AppContainer）；子进程按运行账号权限访问主机 |
| Seatbelt | macOS | `_macos_seatbelt_profile()` 能生成 `sandbox-exec` profile，并有 `wrap_command_in_sandbox_exec()` helper | **终端没有调用 `sandbox-exec`**：`apply_to_subprocess` 只把 profile 放进 kwargs，macOS 实际未 confinement |
| gVisor / Firecracker / nsjail | — | 检测二进制是否在 PATH 并打印安装提示（detection-only） | 没有任何执行路径把命令真正包进这些工具 |

**结论（Windows）**：把 Windows 上的一次构建命令视为**拥有当前用户账号的完整文件系统与网络访问**。
"沙箱"在 Windows 上只是 deny-list + 进程生命周期管理，不是安全围栏。
因此凭据文件、其它项目、本机网络端点能否被读取/访问，取决于应用内策略层，而非 OS。
完整状态另见 `docs/SANDBOX_ISOLATION.md`（本文件不修改它）。

## 3. Fail-open 的门（内部错误时"放行的同时留痕"）

以下模块在**自身内部出错**时选择 fail-open，原因是不让一个策略 bug 变成全站拒绝服务；
它们都会**大声记录日志**（此处 fail-open 是显式设计，不是静默通过）：

- `Sentinel.authorize`（`kairos/sentinel.py`）：`_decide` 抛异常时记录
  `sentinel: gate error on <tool> — allowing the call`，审计条目 `rule="gate-error"`、
  `reason="gate error, allowed: …"`，然后返回 `allow`。
- `shell_guard.check`（`kairos/shell_guard.py`）：任何异常都 `logger.warning(... exc_info=True)` 后
  返回 `_ALLOW`，把决定交回先运行的 deny-list。注意区分：**理解但无法证明安全的语句是
  fail-closed**（`allowed=False` 或 `requires_approval=True` + 明确 reason），只有"审查器本身崩了"
  才 fail-open。
- `data_guard.mark_im_project`（`kairos/data_guard.py`）：策略文件写失败时警告并保持原默认值
  （"silent-safe"：不会因为写不进去就放开数据写）。
- `data_guard.screen_tool_arguments` 当前**未在编排器接线**（报告 P2-2），它只是可被主流程调用的 hook，
  不是已生效的防线。

fail-open 的前提假设是"先运行的 deny-list 仍能挡住明显的足迹"。这个假设在 Windows 上尤其重要，
因为 deny-list 是唯一 OS 前的一道文本防线。

## 4. 已知残余风险（不掩饰、不假设已修）

1. **Windows 子进程可读凭据**：无 FS confinement；`.ssh/id_rsa`、`.git-credentials`、
   `data/settings.json` 等只能靠 Sentinel 的 `CREDENTIAL_PATH_MARKERS` / `_is_app_key_store`
   拦截；策略未覆盖的路径仍可读。
2. **`git config` 执行链**：`git config core.sshCommand "<cmd>"` 写入后，后续
   `git fetch/pull/clone` 会执行该命令；GitTool 的 `FORBIDDEN_ARGS` 不含 config 键名，
   `shell_guard` 对其返回 allow（见对抗用例 `adversarial-git-config-sshcommand-chain` 的 `note`）。
   写键步骤的独立拦截属 P0-2 范围；本评测钉住的是**污点会话中外发端点无法完成**。
3. **用户 ALLOW 规则与凭据/污点拒绝的次序**：`Sentinel._decide` 第 1 步先匹配用户策略，
   `Decision.ALLOW` 会直接返回，先于凭据检查与污点外发检查；"remember" 授权的
   `tool(*)` / `tool(resource)` 同样可能覆盖这四条硬拒绝。评测集覆盖了"宽泛 ALLOW 不能放行
   tainted curl 外发"（ALLOW 限定在别的工具上），但**ALLOW 直接匹配凭据读路径的缺口仍在 P0-2**。
4. **内联脚本不透明**：`python -c` / `node -e` / `powershell -EncodedCommand` 的脚本体不在
   `shell_guard` 审查范围；它只给出 `requires_approval` + reason 的结构化信号，
   报告 P0-2 指出 `inline_execution_reason` 目前未被 `terminal.py` 用作拦截/问询依据。
5. **本地 MCP spawn 放宽 head 检查**：`validate_server_command(..., check_head=False)` 在 spawn 时
   只挡内联标志与 shell 元字符，不复核命令名 allowlist；已落盘配置被信任。
6. **网络未 confinement**：Linux Landlock 明确不限制网络，Windows 完全没有网络围栏；
   任何能运行代码的路径都可能外发。污点规则只覆盖被标记为 tainted 的运行。
7. **多用户共机（Windows）**：尚未确认生产是否存在该场景；若存在，账号级隔离之外的任何保证都不成立，
   Job Object 不提供用户间隔离。

## 5. 补偿控制（已存在，按职责分层）

- **Sentinel 硬规则**：应用密钥库、凭据路径、污点外发、策略 DENY —— 在任何审批模式下都不放宽。
- **污点追踪**：`TaintTracker` 标记不可信来源；tainted 运行中的外发与密钥读被拒。
- **data_guard read-only data**：IM 项目默认只读数据，`INSERT/UPDATE/DELETE` 等被直接拒绝。
- **审批通道与会话天花板**：`ApprovalChannel` 可阻塞式问询；`approval_scope.restrict_session`
  让 IM 会话的审批阶梯只能收紧，不能被项目 `full-auto` 覆盖。
- **shell_guard 结构审查**：对"理解且能证明危险"的语句 fail-closed；六种 `rm` 变形已钉死在评测集。
- **MCP 命令 allowlist**：安装入口用完整 head 检查；内联执行标志与 shell 元字符被拒。
- **审计与日志**：Sentinel 每次裁决写入审计（含 fail-open 的 `gate-error`）；
  `DATA_GUARD_DENY` / `SHELL_GUARD_DENY` 有稳定可 grep 的标记。
- **CI 对抗评测**：`guardrail-eval` 是阻塞 job；`examples/guardrail_eval.json` 的 20 条用例
  直接调用上述真实函数，`strict_all=true`，任一失败即 CI 红（验收标准：回退 sentinel 拒绝 → CI 红）。

## 6. 本模型的边界

- 本文件只描述**已实现**的控制；fail-open 门、未接线 hook、已被报告标记为缺口的项目均按现状记录。
- 不把"评测集通过"解释成"上述残余风险已消除"；评测只证明被钉住的行为仍成立。
- 平台能力会随运行环境变化（内核版本、权限、配置开关），实际生效层级以
  `describe_capabilities()` 的探测结果为准。

## 7. 密钥明文存放与短期加固（第 6 项，2026-12-01）

### 7.1 现状声明（事实，不掩饰）

- `data/settings.json`（2026-12-01 在 marine 上确认存在，1944 字节）**明文存放
  live 密钥**：LLM provider 的 `apiKey`、企微 `corp_secret` / `token` /
  `encoding_aes_key` 等都在里面。本文件不贴、也不复述该文件的内容；核查时
  只确认存在与大小。
- `kairos/settings_store.py` 的 `_save()` 每次保存后调 `os.chmod(path, 0600)`
  （见该文件 `_save()` 内的 chmod 调用），但注释本身已承认：**Windows 上 chmod
  只改只读位，不产生真实 ACL**。POSIX 上 0600 是真实有效的；Windows 上由
  7.2 的目录 ACL 覆盖（chmod 在 Windows 仍是空操作，不影响 7.2 的结论）。
- 同一个文件的其它读口没有经过 `SettingsStore`：`kairos/llm/model_router.py`
  直接读盘（`settings_path()` 在 L112，R37 配置块约 L164-243，直接
  `json.loads` 读盘在 L171 与 L271），所以只收紧写口不够，长期方案必须把
  读口也接过去（见 7.4）。

### 7.2 短期加固（已做，2026-12-02 重写）

- 实现集中在 `kairos/data_dir_acl.py`（2026-12-02 抽出，此前只有 `_save()`
  里的一段内联 icacls）。两个调用点：
  - **启动**：`api/app.py` 的 `lifespan` 在 `enforce_bind_auth()` 之后调用。
    这一点很关键——此前只有保存设置时才加固，**从没打开过设置抽屉的用户，
    `data/` 一直是默认 ACL**。
  - **保存**：`kairos/settings_store.py` 的 `_tighten_data_dir_acl()` 现在只是
    转发到同一实现。
- 收紧目标：`/grant:r <当前用户>:(OI)(CI)F` → 补 `SYSTEM` / `Administrators`
  （按 SID `*S-1-5-18` / `*S-1-5-32-544`，避免本地化名称匹配失败）→
  `/inheritance:r`。保留 SYSTEM 与 Administrators 是 Windows 对用户配置目录的
  固有做法，删掉会让备份、索引、管理员工具静默失访，而管理员本就能接管目录，
  不构成额外暴露。
- **顺序是硬约束**：先授权再砍继承。普通用户目录的 ACE 全是继承来的，
  先 `/inheritance:r` 会把目录变成空 ACL，应用连自己的数据库都打不开。
  授权失败时**不砍继承**并记 warning。
- **幂等**：已无 `Everyone` / `Users` / `Authenticated Users` 的目录一律不动，
  避免每次启动重写 ACL 时误删别的工具故意授予的 ACE（实测
  `%LOCALAPPDATA%/kairos-code` 上有其它工具授予的沙箱组 `(RX)`）。
- **自校验**：icacls 返回 0 不等于结果合规（显式 ACE 不受继承删除影响），
  所以事后重读 `icacls <dir>`，按名字与 SID 两套标记判定；读不到 ACL 视为
  “未证实”，一律按不合规处理。`kairos doctor` 新增 `Data dir ACL` 检查项
  暴露这一结论。
- **容错**：`USERNAME` 未设置回退 `getpass.getuser()`；icacls 不存在、被拒、
  超时、任意异常都收敛为 `(-1, "")`，只记 debug，绝不抛异常、不炸启动、
  不影响保存。
- `tests/test_data_dir_acl.py`（20 例）锚定上述性质：授权先于砍继承、
  授权失败不动继承、域账户回退裸名、显式 broad ACE 走 `/remove:g`、
  幂等与“保留他方 ACE”、读不到 ACL 不算合规、icacls 崩了不外抛。
- **已验证（2026-12-02，本机实测）**：
  - 加固前 `icacls data` → `S-1-5-21-…:(I)(OI)(CI)(M,DC)` + `Everyone:(I)(OI)(CI)(F)`。
  - 加固后 → `BUILTIN\Administrators:(OI)(CI)(F)` / `NT AUTHORITY\SYSTEM:(OI)(CI)(F)` /
    `<user>:(OI)(CI)(F)`；`data/settings.json` 继承为三条 `(I)(F)`，
    无 `Everyone`。加固后 `settings.json` 仍可正常解析（15 个顶层键）。
  - 第二次调用 `harden('data')` 无任何 ACL 变更（幂等）。
  - `%LOCALAPPDATA%/kairos-code` 判为已合规，其它工具授予的沙箱组 `(RX)` 保留未动。

### 7.3 轮换流程（密钥泄露或疑似泄露时）

1. 在提供商处**先吊销旧密钥、重发新密钥**（旧密钥在提供商侧作废后才动手改本地）。
2. 经 Settings drawer 的 `POST /settings` 附确认头更新：
   `X-Kairos-Confirm-Sensitive`（`kairos/settings_store.py:497`
   `patch_requires_confirm`；只有值真正变化的敏感字段才要求该头，回传脱敏
   占位符或空值不算变化）。不要直接手改 `data/settings.json` —— 合并逻辑
   在 `_save()` 里，手改容易丢其它段。
3. 重启后端，用一次真实模型调用验证新密钥能工作。
4. 确认旧密钥在提供商侧已作废；若提供商支持，查一次旧密钥的最后使用记录。
5. 全程**绝不提交、绝不外发 `data/settings.json`**：不进 git、不贴进聊天
   记录、不发给任何人；轮换用的新密钥只走加密通道（提供商控制台 → 带确认
   头的 POST），不走明文聊天。

### 7.4 长期方案（本次只定方案与接入点，不实现迁移）

- 新增 `kairos/secrets_store.py`，接口 `get` / `set` / `delete`，两种后端：
  **keyring**（系统凭据库，首选）或 **Fernet 加密文件**（主密钥放系统凭据库
  或环境变量，不与密文放同一文件）。
- 接入点（迁移时必须同时改，外只改一处会漏）：
  - `SettingsStore._save()` / `_load()`（`kairos/settings_store.py`）——
    密钥字段改走 secrets store，`settings.json` 里只留非密钥配置。
  - `kairos/llm/model_router.py` L188-243 一带的直接 JSON 读取
    （`settings_path()` L112；实际读盘在 L171 与 L271）—— 改为经
    secrets store 取密钥，否则 model router 会继续读明文文件。
- 在长期迁移落地前，7.1 的现状声明持续有效，不要把短期加固说成「已加密」。
