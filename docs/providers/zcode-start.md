# ZCode Start Plan（Trust Build）

<img src="../assets/logos/zhipu.png" width="56" align="right" alt="ZCode Start" />

ZCode **Start Plan / Trust Build** 套餐通道。每日刷新额度，**目前只支持 `glm-5.3-flash`**。

---

## 快速上手

```bash
echo 'xxxx.yyyy' > ~/.buddy-proxy/zcode_start_api_key   # 0600；或设 ZCODE_START_API_KEY
buddy start --zcode-start
```

凭据优先级：`ZCODE_START_API_KEY` → `~/.buddy-proxy/zcode_start_api_key` → `~/.zcode/cli/config.json` 里 `builtin:bigmodel-start-plan` 的 apiKey。

---

## 特色一：风控要求一整套身份字段，缺一个就 3012

```
Base  = https://zcode.z.ai/api/v1/zcode-plan/anthropic
Quota = {base}/api/v1/zcode-plan/billing/current
```

请求体**必须**含 `metadata.user_id`，值是字符串化的 JSON：

```json
{"device_id":"<deviceMid>","account_uuid":"","session_id":"<sessionId>"}
```

`deviceMid` 来自 `~/.zcode/v2/telemetry-state.json`。

请求头要发**双头**：

```http
Authorization: Bearer <JWT>
x-api-key: <JWT>
anthropic-beta: mid-conversation-system-2026-04-07
x-device-mid: <deviceMid>
```

### 系统提示模板必须完整

`zcode_start_system_blocks.json` → `_SYSTEM_BLOCKS` → `_SYSTEM_PROMPT = "\n\n".join(_SYSTEM_BLOCKS)`。

**少一块就过不了 3012。** 这不是「提示词风格」问题，是风控在核对身份。

---

## 特色二：套餐权限很窄

2026-10-05 实测：**仅支持 `glm-5.3-flash`**。

> 源码注释明确：**别跟着 `providers/zcode.py` 一起加 GLM-5.4** —— 2026-11-23 专门确认过这条。

额度每日刷新（`ends_at` 是当天 24:00），100,000,000 token，`one_time` 类型，`priority 110`。

---

## 延伸

- 源码：`src/buddy_proxy/providers/zcode_start.py` / `zcode_start_system_blocks.json`
- 相关：[zcode.md](zcode.md) / [glm.md](glm.md)
