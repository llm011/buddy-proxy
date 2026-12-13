# MiniMax Code（官方 OAuth）

用**官方 OAuth 设备码登录**走 MiniMax Code 的订阅链路 —— 与官方 npm 包
[`mmx-cli`](https://github.com/MiniMax-AI/cli)（MIT）**同一个公开客户端、同一套 scope**
（`openid profile coding_plan`），不是逆向、不是伪装桌面端。

> 与 [minimax.md](minimax.md) 是**两条不同的链路**，别混：
> `minimax` 用开放平台签发的 API secret key（按 key 计费）；
> `minimax-code` 用官方 OAuth token 打授权服务器下发的 `resource_url`，实测与
> MiniMax Code 桌面端是**同一份订阅额度**。

---

## 快速上手

```bash
buddy login minimax-code     # 打印官方授权链接 + 授权码，浏览器里点一下
buddy start --minimax-code
```

`buddy login minimax-code` 做的事（全部是官方公开流程）：

1. `POST https://account.minimaxi.com/oauth2/device/code`（PKCE S256）→ 拿到
   `user_code` 与 `verification_uri`
2. **终端打印链接和授权码**——网关是服务端进程，不替你开浏览器
3. 后台轮询 `POST /oauth2/token`（`grant_type=urn:ietf:params:oauth:grant-type:device_code`）
4. 拿到 `access_token` / `refresh_token` / `resource_url`，落盘到
   `~/.buddy-proxy/minimax_code_oauth.json`（0600）

之后 access token 快过期时自动用 refresh_token 换，**不用再登录**。

---

## 特色一：`resource_url` 决定打哪儿

授权服务器按账号所在区下发 `resource_url`（实测国内账号是
`https://api.minimaxi.com`）。**模型请求必须打到它上面** —— 写死
`api.minimax.cn` 会打到不认这个 token 的网关（实测 1004 登录失败）。

解析顺序：`MINIMAX_CODE_BASE_URL` 环境变量 > 凭据里的 `resource_url` > 兜底域名。

---

## 特色二：认证头只能用 `Bearer`

OAuth token **不是** API secret key。2026-12-13 实测：

| 端点 | `Authorization: Bearer` | `x-api-key` |
|---|---|---|
| `/v1/chat/completions` | ✅ 200 | ❌ 401 `Please carry the API secret key…` |
| `/v1/responses` | ✅ 200 | ❌ 401 |
| `/anthropic/v1/messages` | ✅ 200 | ✅ 200 |
| `/v1/coding_plan/remains` | ✅ 200 | ❌ 1004 登录失败 |

所以本通道统一用 `Bearer`。这点与 `minimax` 通道不同（那边是 key，两种头都收）。

---

## 特色三：三协议原生直通

| 协议 | 上游端点 |
|---|---|
| OpenAI | `{base}/v1/chat/completions` |
| Responses | `{base}/v1/responses` |
| Anthropic | `{base}/anthropic/v1/messages` |

与 `minimax` 通道同构：responses / anthropic 发的是**协议转换前**的请求体
（`original`），上游回什么形状客户端就拿到什么形状。模型目录复用
`minimax` 通道的实测表（同一批官方 id、同一套能力元数据）。

---

## 额度

`GET {base}/v1/coding_plan/remains`，与 `minimax` 通道完全同构：5 小时窗 + 周窗，
各报一个**剩余百分比**（`*_count` 字段恒为 0，上游不给绝对分母），所以界面只渲染
百分比、不编总量。`reset_ts` 是周期重置，**不填** `expire_ts`（窗口重置不是权益到期）。

---

## 路由

`route_priority = 40`，低于 CodeBuddy 的 100、也低于 `minimax` 的 50 —— 裸名撞车时
让位给已声明该名字的通道，**不会**因为加个 `--minimax-code` 就把既有流量静默改道。
显式走本通道写 `minimax-code/MiniMax-M4`。

---

## 合规边界

本通道**刻意守住**这几条：

- **不读** MiniMax Code 桌面端的任何登录凭据（不走 `shared-broker` socket）
- **不伪装** `User-Agent: MiniMaxAgent` / `X-Mavis-*` 之类的客户端请求头
- **不碰** 积分付费开关
- scope 只有 `openid profile coding_plan`，不申请多余权限

单测里有对应的断言（`test_forward_never_sends_x_api_key_or_spoofed_client_headers`），
免得后人「优化」时把伪装头加回来。

### 关于闲时 0.5× 与积分

官方[闲时规则](https://platform.minimax.cn/docs/m-plan/off-peak-offer)写明「使用平台：
**仅限在 MiniMax Code 中使用**」，且「优惠仅适用于订阅额度，不含积分包用量」。

本通道走的是官方 CLI 自己的 OAuth 链路，**它在闲时是否享受 0.5× 尚未验证**：
2026-12-13 在闲时窗口内实测一次 2210 token 的请求，`current_*_usage_count` 前后都是 0、
百分比也没动（这个套餐只报整数百分比，小请求推不动），**没有得到证据**。要用大得多的
请求在闲时/非闲时各跑一次做 A/B 才看得出来。**在验证之前，别把它当成半价通道用。**

积分同理：客户端「积分说明」原文写「M4、图片和视频生成仅消耗**付费**积分」，签到拿的
免费积分不能用在 M4 上。

---

## 延伸

- 源码：`src/buddy_proxy/providers/minimax_code.py`、`minimax_code_oauth.py`
- 相关：[minimax.md](minimax.md) —— 官方 API key 直连通道
- 官方 CLI：<https://github.com/MiniMax-AI/cli>

## 桌面签到

macOS 实验功能：启用 `minimax-code`（原 `minimax` 不再调度签到），创建空文件
`~/.buddy-proxy/minimax_code_checkin` 并重启网关，给运行网关的宿主辅助功能权限。
福利页可手动打卡，也可用全局自动签到。保持中文 MiniMax Code 已登录、窗口打开、侧栏展开。
网关尝试从账号菜单打开「每日签到」；未确认时请手动打开该面板后重试。
只认客户端「今日已签到」回执，按本机日期记录；同日切换账号需自行签到。
不启动应用、不读取客户端凭据、不修改付费设置。删除开关文件并重启可停用。
