# 千问办公（QwenWorkCN / QwenPC）

<img src="../assets/logos/qwenpc.png" width="56" align="right" alt="QwenWork" />

把千问办公桌面端的 MaaS 额度接成 OpenAI + Anthropic 双协议通道。**原生双协议，零协议转换** —— 请求体直接转发、响应原样回给客户端，连 `thinking` 块都是上游原生的。

这条通道最值得看的不是转发，是**凭证架构的两次试错**和**积分的抖动采样**。

---

## 快速上手

```bash
buddy login qwenpc           # 首次：带调试端口重启 App 抓 JWT
buddy start --qwenpc
```

之后平时**不需要 App 在跑**：JWT 6 天有效，期间 token 每 2 小时自刷新。

---

## 特色一：凭证架构是三次试错的结果

### ① 不要读 Keychain

最初的做法是从 Keychain 取 safeStorage 主密钥自己解密 `engine-maas-key.dat`。

问题是 `security` **每次都是新进程**，而 Keychain 的 ACL 按「哪个程序」授权 —— **每次调用都可能弹系统授权框**。用户明确不接受。

### ② 也不要用 App 的 safeStorage

让 App 自己解密（CDP 里调 `safeStorage.decryptString`）确实不弹框，但拿到的 `accessKey` **只在 App 真正调用过模型时才刷新**（2 小时 TTL）。用户没在 App 里发过消息时读到的是过期值 —— 还得先让他去发一条。

### ③ 最终方案：拿 App 的 OAuth JWT，用它 mint

```
① OAuth JWT（App 登录态，~6 天有效）
     新版(2.4.x+)：CDP 调主进程 AuthManagerV2.ensureFreshAccessToken()
     旧版回退：    CDP 注入 hook 抓 https.request 的 Authorization 头
                 （App 启动时自己会请求 /api/sessions/unread，不用用户操作）
   ↓
② POST https://gateway.qwenwork.cn/api/desktop-sessions
   Authorization: Bearer <JWT>   Body: {}
   ↓
   {"access_token":"sk-mm-v1.xxx","base_url":"https://api9.qwenwork.cn","ttl_ms":7200000}
   ↓
③ 直接调模型（**不需要再兑换**，实测）
```

**token 还能自刷新**：把 `sk-mm-v1.*` 打到 `/v1/access-tokens/exchange` 会换出新 token。所以 JWT 6 天重抓一次即可，期间 token 自刷新 —— **不碰 CDP、不碰 Keychain、不需要 App 在跑**。

`auth_token()` 的顺序就是这条链的优先级（每步失败才走下一步）：缓存 token → 自刷新 → 缓存 JWT mint → CDP 抓 JWT mint（可能触发 App 重启）。

### 抓 JWT 的两条路径

| 版本 | 做法 |
|---|---|
| 新版（优先） | 直接调主进程导出的 `getAuthManagerV2` —— 不依赖网络请求时机，也不受 fetch/Undici 改动影响 |
| 旧版回退 | 注入 `https.request` hook，等 App 自己发一个带 JWT 的请求 |

`_jwt_from_auth_manager` 返回 `(jwt, reason)`：

- `reason == ""` → 该版本没有这条入口，**回退**旧 hook
- `reason` 非空 → 入口存在但取不到，**直接给可操作错误，不要退到旧 hook 里白等 40 秒**

理由字符串是面向用户的：「认证管理器还没初始化，请等 App 启动完成」「桌面端当前未登录，请扫码登录后重试」「版本不受支持」。

---

## 特色二：重启 App 的交互是「请它退出」，不是 kill

正常双击启动的 App **没有调试端口**，CDP 连不上。流程：

```
检测 App 在跑？
  ├─ 在跑且有 --inspect → 直接连（先看日志，再问进程端口）
  ├─ 在跑但没 --inspect → osascript 请它退出（App 弹「确认退出」，用户看得到）
  │                       → 带 --inspect=0 重启
  └─ 没在跑 → 直接带 --inspect=0 重启
```

用 `osascript quit` 而不是 `kill`：让用户看到并确认「是否退出」。

### 从进程端口探 ws 地址，不只依赖日志

日志可能被清理 / 覆盖（每次启动都会重写它），但**进程还在跑**。这时不该为了拿个地址让用户再确认一次退出。

`_ws_from_process` 用 `lsof` 列出该进程的本地监听端口，逐个问 `/json`，哪个回的是 `type == "node"` 就是主进程的 inspector（其它本地 JSON 接口不是 CDP，直接跳过）。

**只有首次配置和 JWT 过期（6 天）才需要动 App。**

### 零额外依赖

CDP 客户端用项目自己的纯 stdlib `_WS`（`core.cdp`）。qwenpc 曾硬依赖 `websocket-client`，它不在 `pyproject.toml` 里 —— 干净环境会直接失败。

---

## 特色三：模型名必须全小写

UI 显示 `Qwen3.8-Max`，API 只认 `qwen3.8-max`。大小写不对回 `invalid_request` —— **不会说「模型不存在」**，极难排查。

`resolve_model` 统一 `lower()` 并剥掉 `qwenpc/` 前缀，而不是报错（用户很可能直接从 UI 抄名字）。

---

## 特色四：目录来自本地静态表，App 缓存解不开

MaaS **没有 `/v1/models`（404）**。目录来源两条：

1. **本地静态表 `FALLBACK_MODELS`** —— 保证开箱可用，按网关 `/api/desktop/chat-modes` 核对
2. App 的本地目录缓存 `~/.qwenworkcn/.models/*/catalog-*` —— `UU1D` 开头的自定义封装，**不解它**

### 目录字段会骗人：`is_vl` 是错的

`glm-5.4` 在目录里写着 `is_vl: false`，但实测 128px 纯色图红/绿/黄/蓝**四种全答对**（prompt 里没有任何颜色暗示），说明它真在读图。对照组同门 `glm-5.3` 传同样四张图**全部 400 `invalid_request`** —— 所以不是「GLM 系都能读图」，是 5.4 独有而目录没跟上。

不声明 `images: true` 的代价：pi-ai 会按 `input:[text]` 把图片剥掉，用户发图直接丢内容**还不报错**。

### 「首发上线」角标不是折扣

`glm-5.4` 的 `badges: [{kind: promotion}]` 里**没有** `beforePromotionPriceFactor`，说明 `price_factor: 1.2` 是原价。别自己编一个「立减」出来。

---

## 特色五：积分靠「前后额度差」，而上游读数会抖

上游 SSE 末尾给了 `usage`（含 `cached_tokens`），但**没有单次计费**。所以要自己查额度差补一帧。

问题在于上游结算窗口内会**先返回一个「真实值 - N」的中间值**，N 不固定（实测见过 20 和 5 两档）：

```
before      370.0116
+0.1s       365.0122   ← 抖动（-5）
+1.7s       369.9945   ← 真实值，之后一直不动
...
+19.4s      369.9945
```

**结算在 1.7 秒内完成**，之后读数完全稳定；抖动只会「先低后高」。所以**这一段采样里的最大值就是真实水位** —— 不必等固定时长，也不必按固定幅度去猜。

早先「连续两次一致就收」会踩两个坑：抖动值自己连续一致（提前收，拿到偏低值）；结算还没开始时读数一直等于基线（差值为 0，积分丢失）。取最大值同时解决这两件事。

### 基线本身也会踩到抖动值

实测 `369.86` vs 真实 `389.88`，差整整 20。所以 `_quota_before` 不能简单取「几次采样的最大值」（整组都采到抖动值时最大值也是错的）。做法是采一组，若**组内出现两个相差 20 的值**说明混着抖动，取大的；整组一致也照用 —— 调用后若差值是负数，说明基线取错了，由 `_spent_credit` 按已知幅度修回来。

### 上界要按请求规模算，不能写死阈值

实测最贵 0.397 积分/千 token。旧版写死 5.0，导致 4 万 token 的请求（真实扣 15.9）被当成抖动丢掉、日志里只剩 `None`。现在 `_max_sane_credit` 按 token 数动态算上界（`tokens/1000 × 1.2 + 1`），没有 token 数才退回 1.0。

> 这段注释里还留着一个真实事故：曾经有**两个** `_MAX_SANE_CREDIT`（5.0 在前、1.0 在后），#235 想降值时只加了一行没删旧的。后定义覆盖前定义，行为恰好正确，但读代码的人会以为生效的是 5.0。已合并成一处。

### 基线必须在发请求**之前**取

请求一发出去上游就开始结算，之后再读已经是扣费后的值，差值恒为 0 —— 非流式因此恒为 `None`（踩过）。它必须放在 `build_request` 之后、紧邻 `send` 之前。

### 补帧必须在生成器里，不能丢给后台任务

metrics 的 `_metrics_stream` 是在本生成器**结束之后**才写日志的。异步任务查回来时日志已经落库，插不回去了 —— 所以查询必须发生在 yield 完最后一帧**之前**。查询本身只有 ~100ms，且只在流末尾发生一次。

---

## 特色六：额度没有分母，「不存在这个字段」≠「值是空」

个人版上游**没有配额分母**：`account-context` 的 `quota` 只给 `remaining`，`total` / `used` 都是 `null`。

**不要写 `"used": None, "total": None`。** 前端 `quotaRemaining()` 有一道判定：这两个键**存在但不是数字**时直接返回 null —— 于是整条被当成「查不到额度」，卡片顶部挂「无剩余额度」红标、且画不出进度条（用户 2026-11-11 报障：「剩 386 却说无剩余额度」）。

正确做法是**干脆不写这两个键**：语义是「上游没有这个概念」，而不是「有这个字段但值是空」。

### 入口别用错

额度在 `/api/v1/adapter/user/account-context?include=user,plan,quota`（个人版**唯一**入口）。

不是 `/api/v2/quota/usage` —— 那是**企业版**用的，个人版调用会返回一堆 null（`user_type=personal_standard`），看起来像「没有额度」。

`account_context` 必须用 **OAuth JWT**，不能用 MaaS token（`sk-mm-v1.*` 打这个网关会 401）。

---

## 特色七：超时是三段式的

| 场景 | 超时 | 为什么 |
|---|---|---|
| 流式读 | 1800s | 长任务会正常挂很久才吐字 |
| 流式空闲 | 300s（`QWENPC_UPSTREAM_IDLE_TIMEOUT`） | 放大 read 超时后，「上游挂着一个字节都不发」必须由空闲超时兜住，否则死连接会拖满半小时才报错 |
| 非流式读 | **单独** 300s | 它走 `send(stream=True)` + `await resp.aread()`，**不经过** `_passthrough` 的空闲超时，此时 read 超时就是「整条响应」的上限。跟着流式一起放大到 1800s 会让非流式上游挂死时白等半小时 |

空闲超时用 `anext` + `wait_for` 而不是给 `aiter_bytes()` 套超时：后者一旦超时会连同底层响应一起作废，没法只丢弃这一次等待。

---

## 特色八：Anthropic 必须用 original body

routes 层已经把 anthropic 转成了 chat 形态。拿**转过的** body 去打 `/v1/messages` 上游会 400（与 yuntoken 同一个坑）。

```python
source = original if protocol == "anthropic" else body
```

但 `model` 一律以 `body` 为准 —— `original` 里是客户端原话（可能带 `qwenpc/` 前缀或大小写混写），上游只认小写裸名。

不支持 `responses` 协议，501 并直接告诉用户改用哪个。

---

## 延伸

- 源码：`src/buddy_proxy/qwenpc/`
  - `credentials.py` —— JWT 抓取 / mint / 自刷新（注释里是三次试错的完整记录）
  - `provider.py` —— 双协议原生透传 + 额度抖动采样 + 三段式超时
