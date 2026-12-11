# JoyCode（京东桌面端本地代理）

<img src="../assets/logos/joycode.png" width="56" align="right" alt="JoyCode" />

复用 **JoyCode 桌面端自己拉起的本地 sidecar** —— 它在 `127.0.0.1:<port>` 上暴露一个 Responses API，本通道把三种协议都投影到它上面。

前置条件：本机已安装并登录 JoyCode，且**桌面端正在运行**（当前版本必须由桌面端拉起本地 API）。

---

## 快速上手

```bash
buddy login joycode          # 校验本机 App 登录态 + sidecar 是否就绪
buddy start --joycode
```

可覆盖：`JOYCODE_HOME`（默认 `~/.joycode`）、`JOYCODE_APP_PATH`（默认 `/Applications/JoyCode.app`）。

---

## 特色一：sidecar 是靠命令行特征认出来的，不是靠端口扫描

`pgrep -lf codex-app-server` 找候选进程 —— 但**本机可能同时跑着 Codex 等别的 `codex-app-server`**。端口和进程名都不足以定身份。

真正的身份依据是 sidecar 启动参数里的 `base_url`：

```
base_url="http://127.0.0.1:(\d+)/api/saas/openai/v1"
```

匹配不上就跳过、**不提前返回** —— 否则「另一个 sidecar 排在前面」会导致误选或直接报「未就绪」。

同一行里再抓 `experimental_bearer_token="..."`。`bearer_token` 在 dataclass 上标了 `field(default="", repr=False, compare=False)` —— 不进 `repr`、不进比较、不进日志。

---

## 特色二：缺 bearer 时远端回的是「灰度拒绝」，和账号权限无关

请求头必须装成官方 Codex CLI：

```http
Authorization: Bearer <sidecar 的 experimental_bearer_token>
OpenAI-Beta: responses=experimental
originator: codex_cli_rs
User-Agent: codex_cli_rs/0.0.0
```

少了 bearer，远端直接 `AI_GRAY_ACCESS_DENIED`。**这个报错文案看起来像「账号没有模型灰度权限」，实际只是缺 token** —— 排查时很容易往账号权限方向白跑。

---

## 特色三：上游只吃流式 Responses，协议转换全部复用 codex 那套

本地适配器**要求官方 Codex 的流式 Responses 形态**，`stream=false` 会拿到空流。所以无论客户端要什么，**出站一律 `stream: true`**，回来再按需聚合或投影。

转换直接复用 `codex.projection` —— 仓库里唯一一个「Responses 上游」已经写好了的那套：

| 方向 | 复用 |
|---|---|
| 出站 | `chat_to_responses_request`（再强制 `store: false`） |
| 入站流式 | `ResponsesToChatStream` / `aiiter_sse_events` / `iter_sse_lines` |
| 入站非流式 | `responses_to_chat_completion` |
| 错误判别 | `is_error_event` |

`store: false` 是刻意加的：本地 sidecar 不该替我们存会话。

---

## 特色四：首事件闸门分四种结局，且能回放

`_gate_first_event` 先把 SSE 读到**第一个语义事件**再定性，四种结局：

| 结局 | 处理 |
|---|---|
| 读到正常事件 | 放行，缓冲行交给 `_ReplayStream` 原样重放 |
| 带内错误事件 | 立刻返回对应状态码（`ACCESS_DENIED`/`FORBIDDEN`/`PERMISSION` → 403，否则 502），**不把错误当正常流吐给客户端** |
| `[DONE]` 或断流 | 502「上游在首个语义事件前断流」 |
| 超时 | 504 |

判错用的是 `is_error_event(name, payload)`，事件名取 `event:` 行优先、否则 `payload.type`。**解析不了的 `data:` 直接跳过**（上游偶发半包 / 注释行），不整体报错。

`_ReplayStream` 把闸门期间缓冲的行**原样重放**给下游 —— 闸门不能吞掉任何已经读到的字节。

---

## 特色五：管理接口要 HMAC 签名，且走的是另一条域名

签到 / 额度 / 用户信息走的是 JoyCode 的 SaaS 管理面，**和本地 sidecar 完全无关**，鉴权也完全不同：

| 面 | 鉴权 |
|---|---|
| 模型转发 | sidecar 的 bearer token |
| 管理接口 | `~/.joycode/auth.json` 的 `ptKey` + `loginType` + `tenant` 头 |

管理接口请求 URL 要现算签名（`color_base_url` 存在时走它，否则走 `base_url`）：

```
params = {appid:"joycode_ide", functionId, t: 毫秒时间戳}
message = 按 key 排序后把 value 用 & 串起来
sign = HMAC-SHA256(_SIGNING_KEY, message)
```

`ptKey` 取自 `auth.json` 的 `tokens.refresh_token`（兼容顶层 `refresh_token`）；`login_type` 默认 `PIN_JD_CLOUD`。401/403 统一翻译成「JoyCode 登录态已失效，请在桌面端重新登录」。

业务码也校验：`code` 不在 `(None, 0, "0", 200, "200")` 且没有 `success` 时，报上游自带的 `message`/`msg` —— 不把 200 的业务失败当成成功。

---

## 特色六：签到没有上游状态，只有本地记录

官方**不提供签到状态查询**，所以 `checkin_status()` 直接说明这一点：

> 每日登录奖励由代理定时触发；官方不提供上游签到状态，完成状态以本地领取记录为准

`checkin_claim()` 调 `/api/saas/points/v1/grant`（官方桌面端登录同步时也调这个，重复调用上游幂等），并额外带 `X-JoyCode-Caller: IDE` / `X-JoyCode-IDE-Version`。返回值同样是 `record_only`，积分变化请看额度面板 —— **不假装知道是否到账**。

额度 `usageItems` 逐条给 `total` / `used` / `remain` / `badge`，`expireText` 支持三种日期格式解析（`有效期至 %Y年%m月%d日` / `%Y年%m月%d日` / `%Y-%m-%d`）。

---

## 模型

目录从 sidecar 的 `models_url` 拉，过滤掉 `supported_in_api != True` 和 `visibility != "list"` 的条目；拉不到时保留旧目录（而不是清空）。对外 id 统一加 `joycode/` 前缀。

上游拉不到时的本地兜底：

| 对外 id | 显示名 | 推理 |
|---|---|---|
| `joycode/GLM-5.3-agent` | GLM-5.3 | ✗ |
| `joycode/Kimi-K3.1-agent` | Kimi-K3.1-Pro-Highspeed | ✓ |
| `joycode/DeepSeek-V4.1-Flash-1017-agent` | DeepSeek-V4.1-Flash-1017 | ✓ |
| `joycode/Qwen-3.8-Max-agent` | Qwen 3.8-Max | ✓ |
| `joycode/MiniMax-M3-agent` | MiniMax-M3 | ✗ |

---

## 延伸

- 源码：`src/buddy_proxy/joycode/`
  - `discovery.py` —— sidecar 发现（命令行特征定身份）与状态描述
  - `client.py` —— 登录态读取、HMAC 签名管理接口、额度与登录奖励
  - `provider.py` —— 首事件闸门 + 三协议投影（复用 `codex.projection`）
