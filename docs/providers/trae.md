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

上游按**版本头**门控模型能力，4001 拒绝时自动回落文本协议（`text_protocol`）。

文本协议路径要把 OpenAI messages 转成 Trae 的提示词形态，并做「工具教学指令」注入和 agent 请求识别 —— 这条路径的输出需要过 `leak_guard` 清洗。

---

## 特色五：Max 模式

上游 `get_detail_param` 目录（CN 与海外同构）每条模型带：

- `display_config.max_mode`：bool，该模型是否支持 Max 模式
- `context_window_tokens.dev`：默认档输入窗口
- `context_window_tokens.max`：Max 档输入窗口（`max_mode=False` 时通常缺失）

转发时在请求体顶层加 `is_max_mode: true` 即走 Max 档。

> **强耦合不变量**：对外声明的 `context_window` 与 `is_max_mode` 必须一致 —— `context_guard` 按声明的窗口预检截断，两边不一致会出现「客户端按 200K 发、网关按 100K 截」的静默丢内容。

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

## 延伸

- [Trae PAT 额度归属与费率实测](../investigations/traepat-quota-attribution.md)
- 源码：`src/buddy_proxy/trae/`（`provider.py` 只是兼容门面，职责在 `provider_catalog` / `provider_accounts` / `provider_forward` / `provider_stream` / `provider_policy` / `provider_gate`）
