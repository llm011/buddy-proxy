# 豆包（Doubao）

<img src="../assets/logos/doubao.png" width="56" align="right" alt="Doubao" />

复用豆包工作 App 内置 Chromium 的登录态做对话转发 —— **纯 stdlib CDP，零第三方依赖**。

> ⚠ **豆包客户端不支持 function calling / tool use**，仅适合对话、写作场景，**不能作为 coding agent 后端**。

---

## 快速上手

```bash
buddy login doubao           # 需要本机已安装并登录 DoubaoWork.app
buddy start --doubao
```

---

## 特色一：复用 App 自带的 Chromium，不自己开浏览器

与 Playwright 方案（自己开 Chromium 连 doubao.com，已移除）不同，本客户端**复用豆包工作 App 自带的 Helper（Chromium 147）**，三级降级：

1. **优先复用主 App** —— 探测 `--remote-debugging-port` 已开则直接连接；未开时用 `open -a DoubaoWork --args --remote-debugging-port=<port>` 拉起主 App（**不杀用户进程**，主 App 自带 `--saman-from-chat=<主AppPID>` 开 CDP），用户界面正常可用
2. **主 App 不可用才退回独立 Helper**（`--saman-from-chat=1`），从磁盘 profile 自动加载完整登录态，无需扫码
3. **纯 stdlib WebSocket 直连 CDP** —— 避开 playwright 在沙箱被 SIGTERM 的问题

在 `chrome://doubaowork-chat/chat` 页面的 JS 环境里 `fetch /chat/completion`，自动带 httpOnly cookie + `a_bogus` 签名。

### 关键坑

- 独立 Helper **必须**加 `--disable-features=SpareRendererForSitePerProcess`，否则 10 秒后 spare renderer 崩溃连锁拖垮 network service
- CDP 客户端帧**必须 masked**（RFC 6455 规定）
- **只在退回独立 Helper 时才 `pkill -KILL -f DoubaoWork`**（单例锁拦截伪 pid 启动）；复用主 App 时绝不杀进程

### 绝不抢走用户的 App

裸 Helper 会以同一份 profile 抢走 Chromium 单例锁（`SingletonLock -> <host>-<pid>`）。之后用户自己点开豆包工作 App，App 发现锁被一个无 UI 的 Helper 占着就起不来 —— 表现就是「豆包工作打不开」。

所以只有「App 身份启动也拿不到 CDP」时才用裸 Helper。而 `_reclaim_from_stale_bare_helper` 负责清理**历史遗留**的裸 Helper（往往不是本进程起的，`stop()` 永远不会收拾它，故障会长期留在机器上）。

判定很保守：**只有「裸 Helper 在跑」且「主 App 没在跑」时才动手**。主 App 在跑说明用户正在用，此时端口上的 CDP 属于 App，正常复用即可。

清理要收**整棵进程树**：主进程被杀后 renderer / network 子进程仍可能继续持有 `127.0.0.1:<port>` 的 LISTEN，导致回收完 `_probe_cdp()` 依然为 True、`start()` 又去「复用」一个半死的 CDP。先收子进程，避免它们被 init 收养后找不到 ppid。

**单例锁绝不无条件删**：`SingletonSocket` / `SingletonCookie` 是 App 活着时正在用的 IPC 通道。`SingletonLock` 先读属主 pid，只有那个 pid 不在了才清；socket/cookie 只在锁确实被清掉时才跟着清。

`kill -0` 的 rc 不能直接当「存活」用：进程属于别的用户时返回 1 且 stderr 是 `Operation not permitted` —— 那是**权限**拒绝，进程明明活着。只有 `No such process` 才算真死。把 EPERM 误判成死亡，就会去删一个活着的 App 的锁。

---

## 特色二：登录态必须问服务端

`localStorage.flow_web_has_login` 是**前端缓存**，服务端会话过期后它仍是 `true` —— 于是签到面板一直「状态未知」、调用方以为已登录。

问法是对真实聊天路由 `/chat/completion` 空 POST 看 401。三态：

| 探针 | 判定 |
|---|---|
| 401 / 明确过期码 | 未登录 |
| 200 + API JSON/SSE | 已登录 |
| 200 + HTML / 0 / 404 / 5xx / 非 JSON | **未知**（200 + HTML 只是 SPA 页面，不能证明登录） |

**请求地址按页面 origin 走相对路径**：App 聊天页是 `chrome://` 内部页，在那里发 `https://www.doubao.com` 绝对地址属于跨域，**会话 cookie 不带**，服务端回 200 + SPA 页面（会被当成「已登录」）。同源相对路径才是 App 自己发请求的上下文（2026-10-31 实测）。

---

## 特色三：死连接会自我掩盖

`_ready` 只在 `start()` 成功时置 True，断线后没人复位；豆包 App 回收渲染进程时服务端**既不回 close 帧也不 FIN**，光看 `_ready` 会一直停在 True。

于是 `DoubaoProvider._reconnect` 误判「已连好」直接短路，每个请求都撞在死 socket 上报 `WSClosed`。

`is_ready` = 已连接 **且** 底层 WebSocket 仍然存活（`_ws.alive` 一并纳入判断）。同理 `_drop_connection` 在重连前必须先复位 —— 否则 `start()` 看见端口上（新）有 CDP 就直接 `_connect_chat()`，它以为已经就绪，实际仍握着死连接，每个请求都 `Broken pipe`。

---

## 特色四：agent 管线才能选模型

经典管线会**忽略**模型字段，永远路由到服务端默认豆包模型（2026-09 实测）。要选具体模型必须走 agent 管线（App 选模型时的同款协议）：`option.agent_mode=1` + `model_config.model_item_key` + `aggregate_params` + `general_task_param` + `ext.agent_mode` / `ext.general_task_param`。

| `model_spec` 字段 | 含义 |
|---|---|
| `item_key` | 模型菜单的 `model_item_key`（如 `"4"`=Turbo） |
| `extra` | `model_extra_params`（如 `{"total_window_size": "256000"}`） |
| `provider` | `provider_id`（一方模型空串，Gemini/GPT 为 `"cis"`） |
| `reasoning_effort` | 推理强度（3 低 / 4 中 / 5 高 / 6 极高 / 7 最高，默认 5） |

**为什么必须是 App 自己的聊天窗口**：`/json/list` 里 scheme 显示为 `doubaowork://`（`location.href` 则是 `chrome://doubaowork-chat/chat/...`），所以按路径特征匹配而非 scheme。2026-09-09 实测，纯 `www.doubao.com` 标签页发消息 LLM 回复正常但**调不了工具**（agent 任务卡死），App 聊天页才是工具可用的上下文。

### 流式用 window 队列桥，不用 console

该 Helper **不派发 `Runtime.consoleAPICalled` 事件**，所以不能用 console 桥。

JS 在后台 async IIFE 里 fetch，逐块解析 SSE，把事件 push 到 `window.__dwChunks` 数组；Python 循环 `Runtime.evaluate` 读 `shift()` 取走。`awaitPromise=False` 启动的 async IIFE 会在后台持续执行（已实测），fetch 不受 evaluate 返回影响。

`_evaluate` 经 `_ws_lock` 串行化 —— 并发请求（`to_thread` 调用）不会交叉读写同一 WebSocket，避免 CDP 响应 id 串号。签到用的公开 `evaluate` 走同一实现、同一把锁，对话流与签到请求不会打架。

---

## 特色五：签到走纯 HTTP（CDP 按钮兜底，支持多账号）

每日签到属于 `pc_incentive_task_mvp_v3`，任务 `daily_signin`（2026-11-01 在 DoubaoWork 2.34.12 签到 webview 实测）—— 不是旧实现猜测的 `/api/activity/*`。

**2026-12-27 起优先纯 HTTP**（`checkin_http.py`，不走 CDP 页面上下文）：

- 状态查询 `POST /alice/ug/campaign/v3/detail/`，body `{"campaign_group_code": "pc_incentive_task_mvp_v3"}`。
  纯 HTTP 直接可通，不需要 `msToken` / `a_bogus`；query 要带豆包桌面端参数
  （`aid=1044603&doubao_device_platform=desktop&web_platform=desktop&…`），精简过头
  会回 `710010702`。
- 领取 `POST /alice/ug/campaign/item/reward/claim/`，body
  `{"task_id": "", "campaign_group_code": "pc_incentive_task_mvp_v3", "campaign_item_code": "daily_signin"}`。
  字段名是 **`campaign_item_code`**，写成 `campaign_code` 会报 `710010202`。
  响应外层 `code` 为 0 后看 `data.biz_error.code`：缺省或 `0/4/6` 才算成功；
  `2` = 当前暂不符合领取条件、`3` = 领取结果确认中（稍后重试）。
  **领取成功不看响应本身** —— 必须复查 `detail` 的 `checked_in_today` 翻成 `true`
  才算到账。
- 旧领取接口 `POST /alice/ug/campaign/landing/checkin` 已废：主 App 原生「立即
  签到」按钮自己发它都回 `710010702`，页面弹「签到失败，请稍后重试」。
- cookie 来自现有 CDP 连接的 `Network.getAllCookies`（只读，不新建页面）。拿不到
  就退回原来的 CDP 页面路径：`click_checkin` 走主 App 聊天页的「立即签到」按钮
  （2026-11-28 实领成功过）。

**多账号**：同一 profile 的 `multi_sids` cookie 是 URL 编码的
`uid:sessionid|…`；把 `sessionid` / `sessionid_ss` / `sid_tt` 换成目标账号值、其余
设备级 cookie（`ttwid` / `odin_tt` / `passport_csrf_token` …）沿用，逐个号先查
`detail`：已签跳过、可领才调 `claim`。失败的号在账号明细里记原因，下一轮再重试。

CDP 页面路径只做兜底：`_query_with_live_version` 兜底 query 只替换 `pc_version`
这一个参数：其余（aid / version_code / web_platform 等）是渠道标识，与版本无关，
跟着 UA 猜反而更危险。新建页只在本模块创建的范围内关闭，**绝不关闭用户页面**。

后台自动巡检传 `allow_launch=False`：被动状态查询已经证明 App 在跑且 `claimable`
时，照常继续纯 HTTP 领取（不拉起 App）；只有被动查询连不上（App 没开 CDP）才
返回 `skipped`。

---

## 多轮与协议

豆包没有原生多轮 messages API，多轮时把历史拼成 `[role]: content` 文本（与 doubao2api 原实现一致）。

响应侧用 `anthropic_adapter.AnthropicStreamConverter` 转 Anthropic 事件流（与 dumate / kimi / mimo 同款）。上游 error 事件已转成 `choices[0].delta.content = "[Error N]"` chunk，转换器会当普通文本发出去 —— 保持「能拿到内容比凭空断流好」的口径。

---

## 延伸

- [豆包签到接口排查记录](../investigations/doubao-checkin.md)
- 源码：`src/buddy_proxy/doubao/`
  - `cdp_client.py` —— CDP 客户端（三级降级 / 单例锁 / 死连接自愈）
  - `payloads.py` —— classic / agent 两种请求体（纯函数）
  - `checkin.py` —— 每日签到（CDP 页面查询 + 主 App 按钮兜底）
  - `checkin_http.py` —— 每日签到纯 HTTP 通道（多账号遍历、`item/reward/claim`）
