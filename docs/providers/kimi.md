# Kimi（Kimi Code 订阅）

<img src="../assets/logos/kimi.png" width="56" align="right" alt="Kimi" />

月之暗面 Kimi Code 订阅额度转发，多账号 failover。上游是 Kimi 开放平台的 coding 端点（OpenAI chat-completions 兼容）。

**这条通道是仓库里 failover 结构的模板** —— antigravity / qoder / trae 的冷却状态机后来都收敛到了它共用的 `CooldownTracker`。

---

## 快速上手

```bash
buddy login kimi                       # Device Flow，浏览器确认
buddy login kimi --import <json>       # 或导入 kimi cli 导出的 token JSON
buddy start --kimi
```

两条入口都**先落盘再做补充信息**（`/v1/me` 的 user_id / nickname）：补充失败不白费授权（与 antigravity「token 先落盘、onboarding 失败不白费」同思路）。

---

## 特色一：全是 thinking-only，力度靠 extra body

这批模型 **4 个全部 `supports_thinking_type: "only"`** —— 思考关不掉。

入参 `reasoning_effort` 经 `map_thinking` 折成 extra body `{"thinking": {"type": "enabled", "effort": "low|high|max"}}`，**不传则上游默认 max**。

`reasoning_content` 透传：

| 客户端协议 | 拿到什么 |
|---|---|
| openai / responses | 原样的 `reasoning_content`（DeepSeek 风格扩展） |
| anthropic | `AnthropicStreamConverter` 转成 thinking 块（流式）/ `chat_completion_to_anthropic_message`（非流式） |

---

## 特色二：设备头是身份的一部分

业务端点要带 kimi cli 的设备头（`X-Msh-*` + `User-Agent`），上游按它识别客户端身份。`device_id` 每账号固定（存在 cred 里），上游按它绑定设备指纹。

kimi cli 的 OAuthManager 把**同一组** `X-Msh-*` 打到 OAuth 与业务端点上；`device_id` 缺省时（登录前还没有稳定 id）留空即可，上游不强制。

---

## 特色三：`stream` 不走白名单

入站 body 是白名单透传 + thinking 注入，但 **`stream` 由调用方显式传入，不走白名单**。

OpenAI 兼容上游按**请求体**这个字段决定返回 SSE 还是整块 JSON。漏了它上游会回非流式 JSON，而本地按 SSE 逐行解析 —— 解析不出 `data:` 事件直接判成「首事件前空流」换号，客户端拿到的是 502。（真机 / 契约实证。）

---

## 特色四：额度是 5h + 7d 双池

`/v1/usages`，多账号并发查。

### 绝对积分数优先

上游一直都在发绝对数，只是早先只读了 ratio 把它丢了 —— 用户看到的「剩 93.31 / 100」其实是**百分比伪装成积分**。

逐窗口独立取数、互为回退：

| 池 | 优先 | 回退 |
|---|---|---|
| 5 小时窗口 | `limits[0].detail`（`{limit, used, remaining, resetTime}`，`window.duration=300` 分钟即 5h） | `usages.limit_5h.used_ratio` |
| 7 天池 | 顶层 `usage`（实测是 7d 池的合成值） | `usages.limit_7d.used_ratio` |

5 小时窗口在前（周期由小到大，与 zcode 顺序契约一致）。ratio 兜底发的是 percent（total=100），绝对数发 credit —— 前端按数字直接渲染。

### 三种「拿不到」要分开说

| 情况 | 面板表现 |
|---|---|
| 部分账号查不通 | **警告色**说明条，列出失败的账号展示名 —— 而不是只给个「N/M」。用户得知道是哪个号、去删还是去重登 |
| 账号查通但 `/usages` 无分桶 | **info 色**说明条。实测 Free 层就是这个形态，**不是失败** |
| 完全未登录 | 返回静态说明条 —— 返回 `None` 会让面板整块隐藏，导入入口就没了 |

措辞只说「取不到额度」，**不写「网络或凭据问题」** —— 这里分不清是 401 凭据失效还是真的断网，笼统断言反而把人支向错的方向。

---

## 特色五：账号去重靠两个近似键

kimi 没有邮箱这类天然唯一键，靠两个近似键找回既有账号：

| 键 | 强度 | 为什么 |
|---|---|---|
| `refresh_token` | 最强 —— 同一次授权 | — |
| `user_id` | 跨登录稳定 | 重登时 RT 已滚动、`device_id` 也换了，只有它不变 |

**少了 `user_id`，「重新登录」会落成新 id → 同一账号占两个顺位。**

`account_id` 首选 `user_id`（`/v1/me` 拿到后回填进 cred）；拿不到退 `kimi-<device_id>`，再退 refresh_token 哈希兜底 —— 保证任何导入路径都落得了盘。

命中即更新该账号（`priority` / `added_at` 不变 —— 重新导入不改变 failover 顺位），全不命中追加为新账号。

---

## 特色六：access_token 15 分钟 —— 刷新是主路径常态

实测 access_token 寿命 **15 分钟**、refresh_token **30 天**。所以刷新不是登录时的一次性动作，而是**转发主路径的常态操作**。

`ensure_account_token` 存在的理由是 **cred 与 token 同源**：转发要 `base_url` / `device_id`（账号级身份），多账号下「token、cred 各读一次盘」会串号。刷新在每账号锁内做并**重读盘双检** —— 别的线程刚刷完落盘就不再刷。

kimi 是否轮换 refresh_token 未确证：刷新回写时「payload 带了才更新」，没带保留旧值（防御性，与 antigravity 同策略）。

---

## 多账号 failover

永远从优先级最高的可用账号开始（登录 / 导入顺序即优先级），坏账号靠冷却被临时摘出候选。

冷却状态只放内存（60s / 5min 级，进程重启清零的代价只是每账号重探一次）；全账号都冷却时 `available_accounts` 为空，转发直接 429 —— **通道级快速失败**。

kimi 的账号级错误只有两类：**429（额度）**与 **401/403（凭据/风控）**。没有 antigravity 那种「Verify your account」拉黑指纹 —— 先不做 blacklist 档，实测发现类似风控文案再补。

**首个语义事件到达后绝不重放**（防重复计费）。

---

## 延伸

- 源码：`src/buddy_proxy/kimi/`
  - `oauth.py` —— Device Flow 协议层（端点与参数来自官方 CLI，2026-10-03 真实账号实测）
  - `upstream.py` —— 上游请求/响应纯函数（便于离线单测）
  - `credentials.py` —— 多账号存储 + token 自动刷新
  - `failover.py` —— 冷却 / 顺位（`CooldownTracker` 的第一个使用者）
