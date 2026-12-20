# MiniMax Code（托管网关 / 设备码 OAuth）

用**官方公开 OAuth 客户端的设备码授权**（客户端 `mcode-public`，scope `agent.default`，
audience `agent-backend`）拿到与 MiniMax Code 桌面端**同一种会话**的 token，请求直接打
桌面端的**托管网关** `https://agent.minimax.cn/mavis/api/v1/llm/v1/messages`。

不是逆向、不冒充桌面端：用户自己在浏览器里点官方授权页，凭据是官方发的。

> 与 [minimax.md](minimax.md) 是**两条不同的链路**，别混：
> `minimax` 用开放平台签发的 API secret key（按开放平台官价计费，无闲时折扣）；
> `minimax-code` 用设备码 OAuth token 打桌面端托管网关，按 **Token Plan** 计数，
> 闲时（北京时间 23:00–09:00）走官方 0.5 倍规则，每日签到也用同一份 token。

> **旧版说明**：2026-12 之前的 `minimax-code` 走官方 `mmx-cli` 那套 CLI 链路
> （`x-api-key` 头、`resource_url` 基址、`coding_plan/remains` 额度），对应的
> `oat-` token 已被上游拒绝（`1004 login fail`）。现在登录时会自动把旧凭据挪到
> `~/.buddy-proxy/minimax_code_oauth.legacy-cli.json`，不再当有效登录。

---

## 快速上手

```bash
buddy login minimax-code     # 打印官方授权链接 + 授权码，浏览器里点一下
buddy start --minimax-code
```

`buddy login minimax-code` 做的事：

1. `POST https://account.minimax.cn/oauth2/device/code`（PKCE S256，
   `client_id=mcode-public`、`scope=agent.default`、`audience=agent-backend`）→
   拿到 `user_code`、`verification_uri`、`verification_uri_complete`、`device_code`
2. **终端打印链接和授权码**——网关是服务端进程，不替你开浏览器
3. 后台轮询 `POST /oauth2/token`（`grant_type=urn:ietf:params:oauth:grant-type:device_code`
   + `device_code` + `code_verifier`）。授权完成前上游回 **HTTP 400 +
   `{"error": "authorization_pending"}`**；只有 `slow_down` 才加间隔，其余错误直接放弃
4. 拿到 `access_token`（`mmoat_…`）/ `refresh_token`（`mmort_…`）/ `expires_in=43200`，
   落盘到 `~/.buddy-proxy/minimax_code_oauth.json`（0600）

之后 access token 快过期（提前 5 分钟）自动用 refresh_token 换，**不用再登录**。
刷新请求要带 `scope` + `audience`；刷新本身在锁内做——refresh_token 会轮换，两个线程
同时拿旧 token 去换，后到的会被上游拒掉、把会话弄成必须重新登录。

---

## 请求形状

托管网关**只有** anthropic Messages 一条路由，其它协议在本地转换：

| 客户端协议 | 上游 | 处理 |
|---|---|---|
| `anthropic` | `/messages` | 原生直通：流式 SSE 字节原样（仅过一层 DSML 兜底，无 DSML 不改写）；非流式从同一套翻译器聚合 |
| `openai`（chat） | `/messages` | 本地 chat ↔ anthropic 转换，出口是 `chat.completion(.chunk)` |
| `responses` | `/messages` | Responses → chat → anthropic 两跳；出口是 Responses 事件 / `response` |

要点：

- **认证只有 `Authorization: Bearer <mmoat_…>`**。桌面端在托管模式下另塞的
  `x-api-key: sk-xxx` 是「token 在别处」的占位符，服务端实测**不校验**；本通道不发它，
  也不发 `X-Mavis-*`、不冒充 `User-Agent: MiniMaxAgent`。
- **模型名用裸名**（`MiniMax-M4`）。带 `anthropic/` 前缀会被上游 400 `unknown model`；
  别名（`minimax-m4`）发上游前归一。
- 上游永远要 SSE（`stream: true`），非流式也在本地从流里聚合，两条路共用一套映射。
- **DSML 文本工具调用兜底**：DeepSeek 有时不输出原生 `tool_use`，而是把
  `<｜DSML｜ calls>...` 写进正文（V4.1 规范为单全角竖线 + 标签名带空格）。本通道三种
  协议都会清洗正文并把 DSML 解析成 `tool_calls` / `tool_use`，`end_turn` 正常收尾的
  `stop_reason` 改写为 `tool_use`，`max_tokens` 截断语义不覆盖；原生 `tool_use`
  优先，同条消息已有原生工具时不注入。anthropic 流式在无 DSML 时保持上游字节原样。
- `max_tokens` 未给时补兜底值：普通模型 `8192`（anthropic 必填；按模型上限补会先占满
  Token Plan 窗口）；**DeepSeek 给 `32768`**——它是 thinking 模型，思考 token 和正文
  共用预算，8192 会被思考吃满导致 `stop_reason=max_tokens`（dsh TUI 表现为
  `turn max-tokens`），仍远低于模型上限、不至于一上来占掉大半窗口。
- `MINIMAX_CODE_BASE_URL` 只为自建反代/压测留口子，正常不设。

---

## 额度与计费

- 托管网关**没有**对外的额度端点（`/mavis/api/v1/llm/v1/usage` 实测 503
  `direct_route_not_configured`），但官网控制台的同款接口能查 **M-plan（Token
  Plan）用量**：`GET https://www.minimaxi.com/backend/account/token_plan/remains_percent`
  （海外区 `https://platform.minimax.io`，按登录凭据的 `account_base` 区分），
  带同一个 `Authorization: Bearer` token。返回 `model_remains` 里
  `model_name=general` 那一行的 5 小时窗口与周窗口百分比（`*_used_percent` /
  `*_total_percent`，`*_status=3` 表示不限量），`*_count` 恒为 -1、没有绝对分母，
  所以额度卡只报 `unit=percent` 的百分比窗口，不拿比例反推假积分。福利页显示
  「M-plan 5 小时窗口 / M-plan 周窗口」。
- 另一块是**免费积分**（签到奖励，`credit_type=2`）：福利页额度卡显示
  「免费积分（签到奖励）X 笔合计 / 剩余」。两块各自独立容错，都拿不到才不画
  （不编数）。
- **闲时 0.5×**：官方规则写明「北京时间 23:00–09:00，仅 MiniMax Code 内订阅语言模型
  用量按 0.5 倍扣除；积分及本网关 API 不计入优惠」。福利页顶部会提示当前是否闲时。
  本通道走的就是桌面端托管网关这条计费链路。
- 积分同理：M4、图片和视频生成仅消耗**付费**积分，签到拿的免费积分用在别的模型上。
  付费额度用完时上游回 `429` + `2056`；本通道会把这条错误补一句「免费积分不能用于
  M4，换 MiniMax-M3 / MiniMax-M3.1-Flash 或去官网购额」，额度卡的备注里也会写明。

---

## 每日签到（接口化）

签到与模型请求**共用同一个 token**，走桌面端 `app.asar` 里同一组接口
（2026-12-14 实测）：

| 接口 | 用途 |
|---|---|
| `GET  /minimax-cloud/api/v1/signin/status?timezone_id=Asia/Shanghai` | 面板 7 天状态，`is_today && status==2` 即可签 |
| `POST /minimax-cloud/api/v1/signin/claim?timezone_id=Asia/Shanghai` | 领取，`claim_result` 1=本次领到、2=今日已领（幂等成功） |
| `GET  /minimax-cloud/api/v1/credit/details?timezone_id=Asia/Shanghai` | 积分明细（免费积分 `credit_type=2`） |

- `timezone_id` 必须是 IANA 时区名（默认 `Asia/Shanghai`，可用
  `MINIMAX_CODE_SIGNIN_TIMEZONE` 覆盖）；传 `28800` 这类偏移会被上游 400
  `1406010011 invalid timezone_id`。
- 有 OAuth 登录就支持签到，不再需要哨兵文件或 macOS 辅助功能权限；旧版用
  `osascript` 点界面的实现已移除。
- 福利页可手动打卡，也可用全局自动签到；`claim_result=2` 本身就是上游的「今天已签」回执，
  不需要本地日期标记。
- `credit/details` 的业务字段直接挂顶层（没有 `data` 包一层），解析时注意。

---

## 路由

`route_priority = 40`，低于 CodeBuddy 的 100、也低于 `minimax` 的 50 —— 裸名撞车时
让位给已声明该名字的通道，**不会**因为加个 `--minimax-code` 就把既有流量静默改道。
显式走本通道写 `minimax-code/MiniMax-M4`。

---

## 合规边界

本通道**刻意守住**这几条：

- **不读** MiniMax Code 桌面端的任何登录凭据
- **不冒充**桌面端：不发 `x-api-key: sk-xxx` 占位符、不发 `User-Agent: MiniMaxAgent`、
  不发 `X-Mavis-*`
- **不碰** 积分付费开关
- 只申请 `agent.default` 这一个 scope

单测里有对应断言（`test_forward_sends_only_bearer_and_no_client_spoofing`、
`test_auth_headers_only_bearer`），免得后人「优化」时把占位头/伪装头加回来。

---

## 延伸

- 源码：`src/buddy_proxy/providers/minimax_code.py`、`minimax_code_oauth.py`、
  `minimax_checkin.py`
- 相关：[minimax.md](minimax.md) —— 开放平台 API key 直连通道
