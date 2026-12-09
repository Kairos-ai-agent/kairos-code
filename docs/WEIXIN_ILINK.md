# 微信官方 ClawBot / iLink 通道（扫码登录 · 多账号）

> **参考腾讯官方 MIT 许可插件 `@tencent-weixin/openclaw-weixin@2.4.9` 重新实现。**
> 本通道是**纯 Python 原生重写**：不依赖 OpenClaw、npm、node、Docker，也不依赖
> 任何第三方服务。只用仓库已有的依赖（`httpx` / `aiosqlite`），协议细节照抄
> 该插件的 TypeScript 源码。

这条通道把**微信个人号**接进 Kairos：在 Kairos 里点一下生成登录二维码 →
用手机微信扫码确认 → Kairos 拿到 bot token，之后用**长轮询**从微信官方 iLink
网关收用户消息，交给 agent 处理，再把回复发回去。**每个「微信账号 + 聊天对象」
映射到一个独立的 Kairos 项目**，彼此不丢信息。

实现文件：

| 文件 | 作用 |
|---|---|
| `kairos/weixin_ilink.py` | 协议核心：`ILinkClient`（7 个端点）、`WeixinLoginSession`、`WeixinAccountStore`、`WeixinChannel` |
| `kairos/weixin_approvals.py` | 审批桥：把闸门的 ASK 推到微信会话，把 `/approve` `/deny` `/stop` 接回现有的审批与停止机制 |
| `api/routes/weixin.py` | REST 接口（取码 / 出图 / 轮询 / 账号 / 发送 / 绑定）+ 分发到 agent |
| `web/src/components/WeixinPanel.tsx` | 桌面界面：左下角「微信」入口 + 右侧弹层（出码 / 轮询 / 多账号） |
| `tests/test_weixin_ilink.py` | 离线测试：本地 `http.server` 假网关，30 个用例 |
| `tests/test_weixin_approvals.py` | 离线测试：审批推送 / 回答 / 超时 / 并发 / 不确定，29 个用例 |
| `tests/test_weixin_streaming.py` | 离线测试：分段渐进投递（短回复一条 / 长回复 ≤N 且逐字 / 代码块保护 / 失败兼底 / env），16 个用例 |
| `tests/test_weixin_media_inbound.py` | 离线测试：入站媒体下载 / 解密 / 落盘（假 CDN），用例见文件 |
| `tests/test_weixin_media_outbound.py` | 离线测试：出站文件（AES 往返 / 密钥镜像 / 字段形状 / 超限 / 围墙 / 失败兼底 / 无文件不回归），30 个用例 |
| `web/src/test/weixinPanel.test.tsx` | 前端弹层测试：出图 / 状态机 / 账号列表，9 个用例 |
| `api/app.py` | lifespan 里建 store / channel 并挂载路由 |

## 一、怎么用（后端接口）

前端只需两步：**取二维码 → 轮询状态**，登录成功后账号自动落库并开始收消息。
二维码本身由**后端直接出 PNG**（`segno` 渲染）：`GET /api/weixin/login/qr.png`
省略 `qrcode` 时就等于「先取一张 + 出图」，一次请求拿到图，并在
`X-Weixin-Qrcode` 响应头里给出轮询要用的 id —— 所以前端不需要任何 QR 库。

```bash
# 1) 取二维码：返回二维码 id + 图片内容字符串
curl -X POST http://127.0.0.1:8000/api/weixin/login/start -H 'Content-Type: application/json' -d '{}'
# → {"qrcode":"2bc5a0be...","qrcode_url":"https://liteapp.weixin.qq.com/q/...","status":"wait","bot_type":"3"}

# 1b) 二维码 PNG（可直接 <img src>，手机能扫）：省略 qrcode 时内部先取一张再出图
curl -D- -o qr.png "http://127.0.0.1:8000/api/weixin/login/qr.png"
# → Content-Type: image/png，X-Weixin-Qrcode: 2bc5a0be...（拿这个 id 去轮询）
#    也可以带 ?qrcode=<id> 用已有会话出图；同一个 id 命中缓存，不重复渲染。
#    图里编码的是 qrcode_url，响应里没有 token。

# 2) 轮询扫码状态（前端每 2~3 秒调一次；服务端每次内部长轮询一次）
curl "http://127.0.0.1:8000/api/weixin/login/status?qrcode=2bc5a0be..."
# → {"qrcode":"2bc5a0be...","status":"wait","connected":false, ...}
#    status 变为 "confirmed" 时，账号已落库、后台轮询已启动；响应里仍然没有 token。
#    若提示需要配对数字，下一次带上 &verify_code=<手机上显示的号码>。

# 3) 列出账号（脱敏：只有 id / user_id / 在线状态，无 token）
curl http://127.0.0.1:8000/api/weixin/accounts

# 4) 用某账号主动发消息（测试用）
curl -X POST http://127.0.0.1:8000/api/weixin/accounts/<id>/send \
  -H 'Content-Type: application/json' -d '{"to":"<对方 user id>","text":"hello"}'

# 5) 删除账号（停后台轮询 + 清 token/游标/绑定）
curl -X DELETE http://127.0.0.1:8000/api/weixin/accounts/<id>

# 6) 查看「账号 + 聊天对象 → 项目」绑定
curl http://127.0.0.1:8000/api/weixin/bindings
```

内置命令（在微信聊天里直接发，**大小写不敏感**）：`/status`、`/projects`、
`/use <project_id>`、`/chat <text>`、`/help`，以及审批与停止用的 `/approve`、
`/deny`、`/stop`（见第七节）。普通文本默认直接和当前项目的 agent 对话。

数据落在 `data/weixin.db`（账号 token、每账号游标、context_token、绑定）。
**token 不硬编码、不进 API 响应、不写日志**：`store.list_accounts()` /
`store.get_account()` 的 SELECT 显式排除 token，只有
`store.get_credentials()` 单独取。

## 二、桌面界面怎么用

通道不需要单独开一个页面，它就在左下角那组里，和语音、机器人、设置并排。

1. 点左下角的 **📱 微信** → 右侧滑出弹层。
2. 点 **生成二维码**：弹层向后端要一次 `GET /api/weixin/login/qr.png`（一次
   请求同时拿到图和在 `X-Weixin-Qrcode` 里的 id），显示一张**手机上真能扫**
   的 PNG；点二维码可以放大。
3. 手机微信扫码：弹层轮询 `GET /api/weixin/login/status?qrcode=<id>`，状态依次
   是 **等待扫码 → 已扫码待确认 → 绑定成功**。轮询是「上一个请求返回后才发下
   一个」（服务端本来就是长轮询），不会把请求堆在一起。
4. 需要配对数字时，弹层出现输入框；填好点「提交并继续」，下一次轮询带上
   `verify_code`。
5. 二维码过期 → 出现「重新生成」按钮；`verify_code_blocked` 等也都有对应提
   示。**任何未识别的 `status` 都显示为「等待中」，绝不白屏。**
6. 弹层下半部分是**已绑定账号**：显示昵称 / 账号 id / 在线状态，可逐个删除
   （`DELETE /api/weixin/accounts/{id}`，同时停掉该账号的后台轮询）。点「再扫
   一个」可以再绑一个账号，多账号互不干扰。

实现落点：`web/src/components/WeixinPanel.tsx`（`WeixinPanel` + `WeixinDrawer`），
接口封装在 `web/src/api/client.ts` 的 weixin 段，入口在
`web/src/components/ChatSidebar.tsx` 的 `SidebarFooter`。所有文案都走 i18n 键
（`web/src/i18n/parts/weixin.json`），组件里没有硬编码中文。

## 三、协议要点

网关根地址 `https://ilinkai.weixin.qq.com/`。每个请求都带这些头：

| 头 | 值 |
|---|---|
| `iLink-App-Id` | `bot`（插件 `package.json` 的 `ilink_appid`） |
| `iLink-App-ClientVersion` | 版本编成 uint32 `0x00MMNNPP`，`2.4.9` → `0x00020409` = `132105` |
| `AuthorizationType` | `ilink_bot_token` |
| `X-WECHAT-UIN` | 随机 uint32 的十进制字符串再做 base64 |
| `Authorization` | `Bearer <token>`（登录后才有；缺失时服务端回 `errcode -14`） |
| `Content-Type` | `application/json` |

七个端点（超时：长轮询 35s / 普通 15s / 轻量 10s）：

| 方法 | 端点 | 说明 |
|---|---|---|
| POST | `ilink/bot/get_bot_qrcode?bot_type=3` | 取二维码；body `{local_token_list:[...]}`，**不需要 token** |
| GET | `ilink/bot/get_qrcode_status?qrcode=<id>[&verify_code=<n>]` | 长轮询扫码状态，**不需要 token** |
| POST | `ilink/bot/getupdates` | 长轮询收消息；body `{get_updates_buf, base_info}` |
| POST | `ilink/bot/sendmessage` | 发消息；body `{msg, base_info}` |
| POST | `ilink/bot/getconfig` | 取 `typing_ticket`（发「正在输入」用） |
| POST | `ilink/bot/sendtyping` | 发「正在输入」（status 1=typing / 2=cancel） |
| POST | `ilink/bot/msg/notifystart` · `notifystop` | 会话开始 / 结束通知 |

每个请求都带 `base_info = {channel_version: "2.4.9", bot_agent: "Kairos"}`。

### 扫码状态取值（`get_qrcode_status` 的 `status`）

| status | 含义 | 本实现处理 |
|---|---|---|
| `wait` | 等待扫码 | 继续轮询 |
| `scaned` | 已扫码，等待确认 | 清除待提交配对码，继续轮询 |
| `need_verifycode` | 需要输入手机上的配对数字 | 返回 `need_verifycode`，前端提示后带 `verify_code` 再轮询 |
| `verify_code_blocked` | 多次输错被锁 | 刷新二维码 |
| `expired` | 二维码过期 | 自动刷新（最多 3 次），重新展示 |
| `scaned_but_redirect` | 需要切换到 `redirect_host` 继续 | 把轮询 base url 切到 `https://<redirect_host>/` |
| `binded_redirect` | 该 bot 已绑定过 | 标记 `already_connected` 并结束 |
| `confirmed` | 已确认 | **捕获 token**，落库并存账号 |

`confirmed` 时的响应字段：`bot_token`（密钥）、`ilink_bot_id`（→ 账号 id）、
`ilink_user_id`（扫码人的 user id）、`baseurl`（该账号后续用的 base url）。

### 消息结构（`getupdates` / `sendmessage`）

`getupdates` 返回 `{ret, msgs, get_updates_buf, longpolling_timeout_ms?}`，
`get_updates_buf` 是**游标**，下次请求原样带回（第一次传 `""`）。`msgs` 每条
是一个 `WeixinMessage`：

| 字段 | 说明 |
|---|---|
| `message_id` | uint64；腾讯可能当裸数字返回，解析时按字符串保留不丢精度 |
| `from_user_id` / `to_user_id` | 发送者 / 接收者 |
| `message_type` | 1=USER，2=BOT（自己的回显，跳过） |
| `message_state` | 0=NEW，1=GENERATING，2=FINISH |
| `item_list` | 内容项数组，文本在 `item_list[i].text_item.text` |
| `context_token` | **回消息时必须原样带回**（按 「账号 + 用户」缓存） |
| `group_id` / `session_id` / `run_id` | 群 / 会话 / 运行标识（本轮未特殊处理群） |
| `create_time_ms` | 毫秒时间戳 |

`item_list[i].type`（`MessageItemType`）：1=TEXT、2=IMAGE、3=VOICE、4=FILE、
5=VIDEO、11=TOOL_CALL_START、12=TOOL_CALL_RESULT。语音若带
`voice_item.text`（语音转文字）直接用文字。

出站 `sendmessage` 的 body 形如：

```json
{
  "msg": {
    "from_user_id": "",
    "to_user_id": "<对方 user id>",
    "client_id": "kairos-weixin-<随机>",
    "message_type": 2,
    "message_state": 2,
    "item_list": [{"type": 1, "text_item": {"text": "回复内容"}}],
    "context_token": "<收消息时下发的>"
  },
  "base_info": {"channel_version": "2.4.9", "bot_agent": "Kairos"}
}
```

响应 `{ret, errmsg, message_id}`；`ret` 非零视为失败。长轮询客户端超时是
**正常控制流**：`getupdates` 返回空（`msgs` 为空、游标不变），`get_qrcode_status`
返回 `{"ret":0,"status":"wait"}`。

## 四、多账号隔离

- **每账号一个后台协程 + 一个 `ILinkClient`**（各自 token），互不干扰；
- **每账号一个游标**，存在 `weixin_sync` 表，一个账号推进不影响另一个；
- **绑定主键是 `(account_id, chat_id)`**：同一个聊天对象在两个账号下各自绑定
  独立项目，不会串（这是照 `kairos/im_accounts.py` 的教训设计的）；
- `context_token` 也按 `(account_id, user_id)` 分开存。

服务重启时，只有**已登录（有 token）且启用**的账号会重新起轮询。

## 五、安全

- token 是密钥。本实现**绝不**把它写进日志、异常信息或任何 API 响应。
- 账号 token 存在 `data/weixin.db`（运行时数据目录，不进仓库）。
- 读取账号一律走脱敏视图（`list_accounts()` / `get_account()` / `to_dict()`）；
  token 只在真正要建客户端 / 落盘时通过 `get_credentials()` 单独取。
- 测试里显式断言：任何 `GET` 响应和本模块日志里都不出现 token 明文。

## 六、已知限制与未验证项

- **媒体**：入站图片 / 视频 / 文件的 CDN 下载与 AES 解密**已实现**（见第八节前的
  「入站媒体」说明与 `tests/test_weixin_media_inbound.py`），出站文件的
  「取参数 → 加密 → 上传 → 文件消息项」**已实现**（见第九节与
  `tests/test_weixin_media_outbound.py`）。**语音**不下载：直接用
  `voice_item.text`（语音转文字）当正文。
- **配对码流程**：`need_verifycode` 已识别并支持带 `verify_code` 继续轮询，但
  没有做完整的「多次输错 → 刷新 / 锁定」体验打磨。
- **群聊**：`group_id` 已解析但未按群维度分流，仍按发送者会话处理。
- **未完成真实扫码登录**：取二维码端点已对**真实腾讯网关**实测通过
  （`ret=0`，返回 32 位 qrcode 与 `liteapp.weixin.qq.com` 图片链接），
  `GET /api/weixin/login/qr.png` 也已经实测返回真 PNG，并且离线校验过它的
  结构（1 位灰度、37×37 模块、4 模块静默区全白、三个定位图形与定时图形都
  对）。但**扫码之后的 `getupdates` 收发消息没有在真实微信上端到端跑过**
  （需要真实手机扫码）。收发链路的正确性目前由离线 mock 网关测试覆盖；
  桌面弹层也只被 vitest 覆盖，**没有用真手机扫过这张后端出的图**。

## 七、审批与停止（微信侧）

> **先看这条：外部会话禁止写数据库，但工具能力照常。** 微信 / 企业微信 /
> IM / 飞书会话在 `kairos/im_session.py` 里统一开启 `im_data_lock`
> （`kairos/im_data_lock.py`）—— 它拦的是「写数据库」这个**行为**，不剥夺
> 工具本身（2026-11-24 修订：早期版本曾把 `python_run` / `git` / MCP 等全禁，
> 用户实测后否定——要的是禁止写库，不是禁止用工具）：
>
> - **数据库客户端写命令一律拒绝**：`sqlite3 … UPDATE` / `psql -c "DELETE …"` /
>   `DROP` / `ALTER` 等（`data_guard.classify_db_command` 判为 `write` 或
>   `undecidable`）；只读查询放行；
> - **脚本里的 SQL 写也拒绝**：`python_run.code`、`python -c`、
>   `edits[].content` 等可执行文本里出现「数据库连接/执行 API + 写动词」
>   （`sqlite3.connect(...).execute("DELETE …")`、`session.execute(INSERT …)`）；
> - **纯 SQL 参数拒绝**：MCP / 数据库工具的 `query` / `sql` / `statement`
>   字段里出现写动词；
> - **数据文件写拒绝**：任何 `.db` / `.sqlite` / `.mdb` / `.parquet` /
>   `.pkl` 等后缀（含 `multi_edit` 的嵌套 `edits`）；
> - **用户 standing ALLOW 不能覆盖**：硬闸在 sentinel 的硬规则层，位于用户
>   规则之前；闸门自身出错时按拒绝处理（fail-closed）。
>
> **照常可用**：`python_run`（纯计算 / 数据分析）、`git`、`browser`、
> `webfetch`、MCP 与任何新工具——只要不带数据库写；普通文件写与只读工具
> 完全不受影响。
>
> **已知边界**：`eval` / base64 / 动态拼装的深度混淆写无法静态证明，属于
> 本闸的检测盲区（见 `docs/SECURITY_THREAT_MODEL.md`）。取向是「宁可漏一个
> 混淆写，不可误杀一个正常工具」。
>
> 审批档位 `KAIROS_IM_APPROVAL_MODE`（默认 `suggest`）只决定「允许的动作
> 问不问」，**不决定「准不准」**。IM 项目默认带 `read_only_data=true`（只拦
> 数据库命令，作为纵深；已是默认则不覆盖显式值）。另外，attach 项目时只
> **按 project_id 钉审批模式**，不再用 `set_mode` 改进程全局 fallback——
> 旧实现会让一个 `suggest` 的 IM 项目把整个进程的审批档位拉高，导致正常
> Web chat 的工具也被要求确认（2026-11-24 回归修复）。

**这条通道以前只有文本层**：agent 需要人批准一个动作时，闸门（`kairos/sentinel.py`
的 `authorize_async`）会把问题发布到审批通道（`kairos/approvals.py`），但微信里
既看不见这个问题、也没法回答 —— 于是需要人批的动作等于卡住或被拒。现在接上了
三件事（实现：`kairos/weixin_approvals.py`）：

* **推送**：属于某个微信会话的问题，作为**一条文本**推到那个会话。正文只有
  动作名 + 关键参数的人类可读描述，并且**已脱敏**（复用
  `kairos/sentinel.redact`，另遮掉连接串里的 `user:password@`）、**已截断**
  （单字段 ≤200 字符）：不会倾倒整条命令，不会带出 token / 密钥 / 连接串。
* **回答**：在那个会话里回 `/approve`、`/deny`、`/stop`（**大小写不敏感**，
  可带参数，`/approve 1` 用于多问时选号）。`/approve` / `/deny` 调的是
  `ApprovalChannel.resolve` —— 与网页端 `POST /api/approvals/{id}` **同一个
  方法**；`/stop` 走 `orchestrator.stop_loop` + `skeleton.runner.stop_skeleton_run`
  —— 与 `POST /api/projects/{id}/stop` **同一对调用**。没有另建第二套机制，
  网页端的审批行为**只增不改**。
* **超时**：等待有时限，默认 **300 秒**，用环境变量
  `KAIROS_WEIXIN_APPROVAL_TIMEOUT`（秒，可小数）调整；取值非法 / 非正数时退回
  300（不会变成「瞬间超时」）。到点按**拒绝**结清，并回一条可读文本告知
  「已超时、按拒绝处理」。这个时限只作用于**微信发起**的问题（判据是处理该入站
  消息期间设置的 `current_session`）—— 网页端的等待时间一字未改；实现方式是
  `ApprovalChannel.set_timeout_resolver` 这个**默认关闭**的可选钩子。

**全程 fail-closed** —— 任何一条不满足都不放行：

| 情况 | 行为 |
|---|---|
| 超时（默认 300 秒） | **拒绝** + 可读文本 |
| 推不出去（微信出站失败） | **拒绝**（不登记、不等） |
| 会话对不上（项目没绑到这个会话） | **拒绝**（不推给无关会话） |
| 本会话已有未决问题 | 新的问题**直接拒绝**（同会话同时只有一个未决） |
| `/approve` 参数解析不了（`/approve 2`、`/approve abc`、多余参数） | **拒绝**，绝不猜 |
| 没有待审批时发 `/approve` / `/deny` | 什么都不改，回一句可读提示 |

并发：每条入站消息在**独立任务**里处理，所以一个会话停在等审批上不会阻塞同一
微信账号下的其它会话 —— 否则用来回答 `/approve` 的那条消息会被堵在后面，审批
永远等不到回答（`WeixinChannel._poll_loop` 因此改成每条消息一个任务）。

### 未经真机验证（重要）

**本轮没有在真实微信上端到端验证过审批流程。** 它需要真机扫码登录 + 真实的
`getupdates` 消息流，而扫码之后的收发链路本身也还没在真实微信上跑过（见第六
节）。离线测试覆盖的是：消息推送与脱敏、`/approve` `/deny` `/stop` 的解析与
接线、超时 / 推送失败 / 会话对不上 / 同会话并发 / 多问选号各自的 fail-closed
行为（`tests/test_weixin_approvals.py`，29 个用例 —— 用**真实的**消息总线与审批
通道驱动，只把微信出站 `send_text` 换成假的）。

**已修复的旧描述（本段 2026-12-01 按现代码改写，旧说法作废）：**
本段此前称 `api/app.py` 里根本没有 `_orch` 这个名字，启动时
`NameError: name '_orch' is not defined` 会让审批通道装不起来 —— 该说法已过时。
现代码 `api/app.py:330` 已定义 `_orch()`（与 `api/routes/projects.py:73` 相同的
「按调用时刻解析 `deps.orchestrator`」shim），lifespan 里第 405-412 行用它建
`ApprovalChannel`（成功打 `Approval channel ready`，失败打
`approval channel unavailable: …`），第 612-636 行接 `WeixinApprovalBridge`
（成功打 `WeChat approval bridge ready`；若当时通道为空则打 warning 说明微信
审批保持 fail-closed、不弹问题）。
（注：`api/app.py:616-620` 的行内注释仍写着「`_orch()` 在本文件不存在」，是
`_orch()` 定义补上后没同步改的旧注释，以代码定义为准，代码本身不在本次改动范围。）

**仍未验证**：上面只是代码已就位。通道在 marine 真实启动时是否建起来**仍未验证**，
需看一次真实启动日志里有没有 `Approval channel ready` 与
`WeChat approval bridge ready` 这两行；缺任一行时微信侧收不到问题是符合设计的
fail-closed（问题超时按拒绝结清），不是静默放行。另注意：通道一旦建起来，
网页端的 ASK 也会从「按策略放行」变成「弹问题、120 秒不答即拒绝」—— 这是此前
刻意不改网页端行为的原因，是否接受该变化仍留给上层决定。

**没有做的**：微信侧没有富媒体审批卡片（只发一条纯文本）、没有审批面板 / 历史、
没有把「记住这个决定」（`remember`）接到微信（只走网页端）、没有为多问做列表
渲染（只支持 `/approve 1` 选号）。

## 八、分段渐进投递（**不是 token 级流式**）

**先把话说清楚**：这条通道的回复在拿到时就已经是一个**完整字符串**了 ——
`api/routes/weixin.py:_answer_message` 调的 `kairos/skeleton/service.py:run_chat_reply`
返回 `Optional[str]`，同一路径上的 `project.coder.chat(text)`
（`kairos/agents/agent_parts/chat.py` 的 `AgentChatMixin.chat(...) -> str`）也返回字符串。
两者都**不是** token 流 / 异步生成器。所以本节做的**不是**「逐字吐出」，而是
**把最终文本按自然边界切成几段、分几条消息先后发出**：

> 用户能看到的是**「分段到达」**，**看不到**「打字机逐字」。这是当前架构下能达到的
> 真实感上限 —— 代码注释与本文件都如此标注，**请勿**在任何 UI / 文档里宣称它是流式。

本仓库**确实**存在 token 级流式，但只在 Coder/agent 内部：`kairos/agents/
agent_parts/llm.py` 的 `_stream_complete` 把每个 delta 发布成消息总线上的
`stream.chunk` 事件（供网页端渲染打字机）。那是**推送式事件**，不是能 `await`
出来的生成器，而且 `kairos/agents/base.py` / `kairos/agents/roles/` 属本轮红线、
未改。要让它驱动微信，得有一条「订阅总线 → 按段发微信」的桥且不碰红线 —— 本轮
**不做**。

### 规则（微信不是浏览器：每发一条都可能给对方推提醒）

| 方面 | 规则 |
|---|---|
| 短回复 | `len ≤ 360` 字符 → **只发一条**，与改动前**逐字一致**，不做任何「打字机」 |
| 长回复 | 最多 **N=3** 条（默认）；env `KAIROS_WEIXIN_STREAM_CHUNKS` 可调；**硬上限 6**；置 `1` **完全关闭**分段 |
| 逐字 | 所有分段拼起来 `"".join(chunks)` **逐字等于**最终回复（不重复、不丢字、**不另补完整版**） |
| 边界 | 只在**空行（段落）/ 换行 / 句末**切；句末含 `。！？；` 与「后接空白」的英文 `.!?;` |
| 保护 | **不切进 ```` ``` ```` / `~~~` 代码块内部**；**不在字中间切**（`3.14`、`file.py` 不会拦腰截断）；**找不到合适边界就宁可不拆**（保持单条） |
| 中途失败 | 把**剩下的**拼成一条整体**重投 ≥1 次**（复用同一 `client_id` 供服务端去重）；重投仍失败 → 返回 `ok=False` 且 `failed_at` **显式指明边界** + 一条 ERROR，**绝不静默截断** |
| 停顿 | 段间停顿默认 0；env `KAIROS_WEIXIN_STREAM_DELAY_MS`（毫秒）可让分段**到达得更错落**（不改变条数 / 内容） |

阈值依据：微信一个文本气泡舒适显示约 6 行，按每行 ~60 字符估约 **360** 字符；短于它
的回复再拆只会**多推一条提醒**而不增加可读性，故阈值取 360，宁少拆。总条数硬上限
**6** 是为了防止把聊天窗口刷爆。

### 隔离

只作用于 `WeixinChannel.handle_message` 的回复路径：

* **审批推送 / 测试 `/send`** 走的 `send_text` 仍是**单条**（与改动前一致）；
* **网页 / IM / 企微**（`api/routes/wecom.py` 等）的出站**一字未改** —— 本改动只碰
  `kairos/weixin_ilink.py`（`api/routes/weixin.py` 无需变动：分段在 channel 层完成）。

### 未经真机验证（重要）

**本轮没有在真实微信上端到端观察过分段到达。** 它需要真机扫码登录 + 真实的
`getupdates` 消息流，而扫码之后的收发链路本身也还没在真实微信上跑过（见第六节）。
离线测试覆盖：短回复单条逐字、长回复 ≤N 且拼接逐字、代码块不被切、字中间不切、
无边界不拆、env 开关与硬上限、中途失败重投剩余、持续失败报边界不静默截断、
纯文本单条路径不回归、`send_text` 仍单条（`tests/test_weixin_streaming.py`，16 个
用例）。**未做**：token 级真流式（见上）；段与段之间的「正在输入」指示（`sendtyping`
已有封装但本轮未接）。

## 九、出站文件（把 agent 生成/引用的文件发给用户）

微信侧现在能把**文件**发给正在聊的那个人 —— 但**触发用的是保守启发式，不是可靠的
「产出信号」**，这一点必须说清楚。

实现：`kairos/weixin_ilink.py`（`upload_file_to_cdn` / `build_file_message_item` /
`resolve_sendable_files` / `WeixinChannel.deliver_files_before_reply`）；
接线：`api/routes/weixin.py:make_workspace_resolver`（`api/app.py` 把它注入 channel）。

### 触发规则的真实依据（**是启发式**）

本通道拿到的回复就是一个**完整字符串**，路径上**没有**「我产出了哪些文件」的字段：

* `kairos/skeleton/service.py:run_chat_reply(...) -> Optional[str]`（第 273/281 行前后）；
* `kairos/agents/agent_parts/chat.py` 的 `AgentChatMixin.chat(...) -> str`。

两者都只回文本。所以退而求其次，用一条**明确标注为启发式**的规则：**扫描回复文本
里出现的、位于该项目工作区内、且真实存在的文件路径**，最多 **3** 个、每个
≤ **25 MiB**。找不到就不发任何文件、只发文本（**与改动前逐字一致**）。**没有**实现
「把所有附件都发回去」这类反人类的默认行为。

* 候选 = 回复里「最后一段带 `.后缀`」的连续串（`outputs/report.md`、`报告.md`、
  `C:\x\a.txt`）。中文里词与句**没有空格**（`已生成报告.md`），所以还会把「去掉前导 /
  尾随非 ASCII 字符」的变体也拿来试（`已生成报告.md` → `报告.md`）——**哪一个真的存在
  由围墙判定 + `is_file` 决定**。
* 围墙判定与只读文件工具**同一套**：`kairos.tools.base.resolve_within_root`
  （相对路径按项目根解析、绝对路径原样、`..`/软链解析后重新检查；`is_full_access()`
  时按同一策略放行）。
* **已知的假阳性风险**：模型只是**顺口提到**一个工作区内真实存在的文件（例如「你现在
  在看的 `foo.py`」），也会被当成要发的文件。这源于「没有产出信号」这个客观限制，
  不是疏忽 —— 若日后有了可靠的产出清单，应改用那个。

### 上传链（与入站**互为镜像**）

| 步骤 | 出站（本改动） | 入站（已有） |
|---|---|---|
| 密钥 | 每次新生成 16 随机字节 `aeskey` | 从 `media.aes_key` 解析 |
| 加解密 | `encrypt_aes_ecb`（AES-128-ECB + PKCS7） | `decrypt_aes_ecb`（同一方案，逆运算） |
| key 编码 | `media.aes_key = base64(32 位 hex 串)` | `parse_aes_key` 认 base64(16 字节) 与 base64(32 位 hex) |
| 传输 | POST 密文到 CDN，取回 `x-encrypted-param` | GET 密文，`encrypt_query_param` 拼下载 URL |
| 项 | `file_item{media, file_name, len}`（type=4） | `extract_media_refs` 读同一组字段 |

出站链路：读明文 → `rawfilemd5` / 密文长度（`aes_ecb_padded_size`）→ 新生成
`filekey`/`aeskey` → `ILinkClient.get_upload_url`（POST `ilink/bot/getuploadurl`，字段
照官方 `GetUploadUrlReq`）→ 用 `aeskey` 加密 → POST 到 `upload_full_url`（缺则用
`build_cdn_upload_url` 拼）→ 取响应头 `x-encrypted-param` → `build_file_message_item`。

**字段出处**：全部照腾讯官方 MIT 许可插件 `@tencent-weixin/openclaw-weixin@2.4.9` 的
TypeScript 源码推断 —— `cdn/upload.ts`（上传各步）、`cdn/aes-ecb.ts`（加解密/密文长度）、
`cdn/cdn-url.ts`（上传 URL）、`cdn/cdn-upload.ts`（POST 与响应头）、`api/api.ts`
（`getUploadUrl`）与 `api/types.ts`（`GetUploadUrlReq`/`UploadMediaType`/`FileItem`）、
`messaging/send.ts`（`sendFileMessageWeixin` 与 `media.aes_key` 的 base64 编码）。
**只借接口事实、不搬其代码**（MIT 与本仓许可不同）。

### 顺序与兼底

* **先发文件、再发文本**：用户先看到东西、再看说明。长回复的分段投递**照旧**（条数
  上限不变），文件只是排在最前面。
* **四条兼底路径，任一失败都退回纯文本**：① 没配解析器 / 拿不到工作区根；② 取上传
  参数失败或没返回上传地址；③ 加密 / 上传 POST 失败；④ 超限或在围墙外。任一失败
  **都不发文件**、**绝不吞掉或重复发**那条文本回复 —— 文本本身就写着文件在哪，故
  **不另补**一条「文件在……」的说明（避免重复消息）。
* **安全**：`aeskey` / `filekey` / 上传参数都是**每次调用新生成**的临时值，**不进
  日志、不进异常、不进测试快照**（日志只记文件名与错误类型）。`token` 仍只在
  `Authorization` 头里。

### 隔离

只作用于 `WeixinChannel.handle_message` 的回复路径：`send_text`（审批推送 / 测试
`/send`）不动；网页、IM、企微（`api/routes/wecom.py`）的出站**一字未改**；分段投递
的参数与行为**未改**。文件发送是**可选能力** —— `WeixinChannel.workspace_resolver`
为 `None` 时完全不发文件（与改动前逐字一致）。

### 未经真机验证（重要）

**没有在真实微信上端到端跑过「发文件」。** 出站所有字段名 / 形状（`getuploadurl` 的
请求与 `{upload_param, upload_full_url}` 响应、CDN 响应头 `x-encrypted-param`、
`file_item` 的字段、`media.aes_key` 的 base64(hex) 编码）都是**照官方源码推断**的，
**不是真响应样本**。离线测试覆盖：AES 往返且与入站解密对扣、密钥编码镜像（出站项用
入站那套读回并解密）、文件项字段形状与注释一字不差、超 25 MiB / 围墙外 / 目录 / 不存在
都不发、拿不到上传参数或上传报错退纯文本且文本不丢不重、无文件时不产生任何额外消息、
文件先于文本（`tests/test_weixin_media_outbound.py`，30 个用例）。**未做**：把图片/视频
按 IMAGE/VIDEO 项发送（本轮只发 FILE 项）、上传进度 / 大文件分片、真机联调。
