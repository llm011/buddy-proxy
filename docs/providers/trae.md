# Trae

<img src="../assets/logos/trae.png" width="56" align="right" alt="Trae" />

字节跳动 Trae 的订阅额度转发通道。**一条通道拆成三个独立 provider**：`trae`（CN 个人）、`traeintl`（海外）、`traepat`（服务账号）。

---

## 快速上手

```bash
buddy login trae            # 或在管理页导入 IDE 登录态
buddy start --trae
```

三条通道用前缀区分：`trae/<模型>`、`traeintl/<模型>`、`traepat/<模型>`。

---

## 特色一：解密 Trae IDE 的本地登录态

Trae IDE 把 token 存在 `storage.json` 的 **tc 加密格式**里：

- AES-128-CBC
- SHA-512 派生
- 解出 `Cloud-IDE-JWT` 等认证字段

`auth_storage.py` 是纯标准库实现，不需要 `cryptography`。这是仓库里唯一一条「解密别家 IDE 本地存储」的通道（dumate 的 cookie 用 AES-256-GCM、inkstone 走 Electron safeStorage，各是一套）。

---

## 特色二：三条通道用独立 provider id，不是运行期开关

同上游家族的变体用**独立 provider id 的子类**，而不是给 `TraeProvider` 加运行期开关。这样：

- 前缀路由互不干扰
- 管理页各出一张额度卡，各自计费口径（CN 积分 / 海外美元 Usage / PAT 周包日包）
- **海外无每日签到**（上游 `checkin_credits/*` 实测应用级 404），故 `supports_checkin=False`，自动签到调度直接跳过 —— 不会天天打一串 404 进 `checkin.jsonl` 污染日历

| 通道 | 账号体系 | 签到 | 计费 |
|---|---|---|---|
| `trae` | 个人 CN 账号 | ✅ | 积分 |
| `traeintl` | 个人海外账号 | ❌（上游 404） | 美元 Usage |
| `traepat` | bearer 服务账号 | ❌ | 独立周包 / 日包 |

---

## 特色三：上游 agent 预设泄漏防护

Trae 的 `llm_utils_chat`（`solo_work_lite` 等预设包装）会注入「带 shell 工具的 coding agent」预设。**纯对话场景**下模型会把 Command 块等工具语法当**正文**吐出来。

`leak_guard.py` 负责剥离这些协议残留 —— 压制指令注入 + 正文 / 流式清洗。

原生 function calling 通道（`native_tools`）没有 agent 预设，不需要这层防护。

---

## 特色四：原生 function calling 与文本协议双轨

2026-09 实测：`llm_utils_chat` 本身就是 raw-chat，原生支持 OpenAI 风格 `tools`（`parameters` 需 JSON 字符串），响应 `event:output` 直接带按 index 增量合并的 `tool_calls`，多轮历史可结构化回放。

**2026-12-27 更新**：CN 域 `llm_utils_chat` 已被上游封死（403 U002，见特色九），
CN 原生通道改走 **`POST /api/agent/v5/generate`（明文 JSON + SSE）**，实现见
`src/buddy_proxy/trae/v5_chat.py`：

- 工具走 `run_context.capabilities.mcp_tools`（`mcp_codex_<name>` 前缀），SSE 的
  `tool_call_delta` 翻回 OpenAI `tool_calls` + `finish_reason="tool_calls"`；
- **设备号必须派生**：`X-Device-Id` 15 位数字 / `X-Machine-Id` 64 hex（`cn_chat_device`），
  直接用 OAuth 里的 32-hex 会收到伪装成 `4011 exceeded rate limit` 的拒绝；
- 完整协议演进 / 字段 / 错误码 / 实测模型见 [src/buddy_proxy/trae/README.md](../../src/buddy_proxy/trae/README.md)。

上游按**版本头**门控模型能力，4001 拒绝时自动回落文本协议（`text_protocol`）。

文本协议路径要把 OpenAI messages 转成 Trae 的提示词形态，并做「工具教学指令」注入和 agent 请求识别 —— 这条路径的输出需要过 `leak_guard` 清洗。

---

## 特色五：Max 模式

上游 `get_detail_param` 目录（CN 与海外同构）每条模型带：

- `display_config.max_mode`：bool，该模型是否支持 Max 模式
- `context_window_tokens.dev`：默认档输入窗口
- `context_window_tokens.max`：Max 档输入窗口（`max_mode=False` 时通常缺失）

转发时的请求级开关有两处，**同一决策点**（`max_mode.effective_window`）：

- 顶层 `is_max_mode: true`（v3 `llm_utils_chat` / 文本协议旧路径）；
- v5/generate 的 `run_context.agent.mode_type: 2`（Max 枚举值；仅 Max 生效时
  传，关闭时**不出现该字段**，上游 400 时自动去 field 重试一次）。

> **强耦合不变量**：对外声明的 `context_window`、context_guard 预检窗口、
> 实际请求档位三者必须一致（同开同关）。两档各自封顶：**dev 256k**
> （`MEASURED_DEV_WINDOW`，4026 实测 ~230-257k 撞墙）、**max 384k**
> （`MEASURED_MAX_WINDOW`）。目录写的 1M / 350k 只是上限标称，按实测收窄。

---

## 特色六：PAT 三档计费

2026-11-24 实测，PAT 的 40 个模型分三档：

| 档 | 模型 | 扣什么 |
|---|---|---|
| GPT 档 | 4 个 GPT 模型 | 各自的日包（token 计费） |
| 国产档 | 19 个（glm / deepseek / kimi / qwen / doubao / mimo / minimax / step） | **同一个 Trae 账号的 work 余额** —— 同 uid、一个账本 |
| 免费档 | 6 个（`gpt-5.4`、`gpt-5.2`、`gpt-5.5-max`、`gpt-5.6-luna-max`、`gpt-5.6-terra-max`、`gemini-3-flash`） | 完全不扣 |

**网关和 `account_type` 不是计费信号** —— 那 6 个免费模型走 plus 网关、报 `ptu`/`paygo`，但两个计数器都是平的。

`free_weekly_*` 包（300 pts）已死，属于退役的 `openrouter` 线，没有模型能花它，所以从额度卡里过滤掉。

PAT 的所有出站调用默认绕过本地 `HTTP(S)_PROXY`（`BUDDY_PAT_USE_PROXY=1` 恢复）—— 一个能连上但转发不了的代理会把每次额度探测变成 30s 超时，而 TCP 预检还是通过的。

完整方法、原始数字和坑（走错网关、`1005` vs `4001`、量化）见 [Trae PAT 额度归属与费率实测](../investigations/traepat-quota-attribution.md)。

---

## 特色七：可对账遥测

`telemetry.py` 记录上游请求的**安全元数据** —— 不保存凭据，不保存响应体。用途是「这条请求到底打到哪个区域、哪个账号、哪个上游端点」，排查 PAT 额度归属时靠它对账。

`usage.py` 保留上游 usage 证据，**不估算** cache 命中和 credits。

---

## 特色八：凭据失效的长期摘除（不再每轮先撞坏号）

多账号 failover 的冷却状态机是 `core.account_failover.CooldownTracker`，401/429 只记 60s / 5min 短冷却。**凭据永久失效**（缺 `refresh_token`、
refresh 被上游 400/403 拒）不是「稍后就好」的瞬态错误：每次请求都会先撞它一次
再失败（2026-12 实报：8 个失效号排在前面，每轮请求都要先打一遍）。
所以按 `AuthError.permanent` 分档：

- **永久**（缺 rt / 400 / 403）：`failover.mark_cred_invalid()` 标 6h `cred`
  冷却并落盘 `failover_state.json`——重启后也不重新拉进候选，到期后重探一次
  （重登同号 `save_account_cred` 会立即解除标记，删号 `clear_cooldown` 同理）。
- **瞬态**（429 频控、网络抖）：照旧 60s `account` 冷却。

`_load_work_cred()` 在该账号凭据不可用时**抛 `AuthError` 而不是返回
`None`**——返回 `None` 会让 `send_trae_chat` / `_send_native_chat` 掉进 legacy
`_auth()`（环境变量 / 本机 Trae IDE 登录态），绕过 failover 的换号循环。
`forward()` 捕获 `AuthError`：permanent 记 `cred` 失效、瞬态记短冷却，都换
下一个账号；最后一个账号也失败才转成 `HTTPException(401)`。额度查询
（`provider_accounts._quota_one`）失败同样触发标记，并给每个失败账号单独
一条 `query_failed` 说明条（带 `cred_invalid`），前端画成带 ✕ 删除的账号卡。

---

## 特色九：CN 通道迁移到 v5/generate（2026-12-27）

2026-12-27 起 CN 域 `/api/agent/v3/llm_utils_chat` 对所有账号返回
`403 {"code":4011,"message":"access_rejected [U002]"}`——官方已全面转向新协议。
CN 原生通道因此改走 **`POST /api/agent/v5/generate`（明文 JSON + SSE）**，实现见
`src/buddy_proxy/trae/v5_chat.py`（`native_tools` 的 CN 分支转过去）。要点：

- 头对齐 Trae CN 3.4.38 客户端（`Trae/3.4.38`、版本码 `20261216`、`X-Harness: "true"`）；
- **设备号必须派生**：`X-Device-Id` 15 位纯数字 / `X-Machine-Id` 64 hex
  （`v5_chat.cn_chat_device`）——用原始 device_id 会收到伪装成 4011 限流的风控拒绝；
- `run_context.agent.agent_type` 默认 `solo_agent_lite`，部分模型需
  `solo_agent_remote`（`solo_agent_lite` 下会 500 `V5 request failed`，v5_chat 自动翻转并记住）；
- 工具走 `run_context.capabilities.mcp_tools`，`tool_call_delta` 翻回 OpenAI tool_calls；
- 旧的「403 U002 整通道 120s 短标记」已删除；v5 的正常 4011 仍按 429 额度冷却 + 换号；
- 模型目录刷新额外读本机 Trae CN 客户端 `state.vscdb` 的 `model_list_map`，补上
  `kimi-k3.2-flash` / `minimax-m4-highspeed` / `deepseek-v4.1-flash-1214` /
  `doubao-seed-2.2-turbo` 等新会员模型。

完整协议演进 / 字段 / 错误码 / 实测数据见
[src/buddy_proxy/trae/README.md](../../src/buddy_proxy/trae/README.md)。

---

## 延伸

- [Trae PAT 额度归属与费率实测](../investigations/traepat-quota-attribution.md)
- 源码：`src/buddy_proxy/trae/`（`provider.py` 只是兼容门面，职责在 `provider_catalog` / `provider_accounts` / `provider_forward` / `provider_stream` / `provider_policy` / `provider_gate`）
