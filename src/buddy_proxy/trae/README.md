# buddy_proxy.trae — Trae 渠道模块

本目录是 buddy-proxy 里 Trae（CN / 海外）渠道的全部实现。本文件记录 **Trae 协议
演进 / 现状 / 实测坑**，方便以后维护不再踩坑。内容基于 2026-12-27 对 Trae CN
会员 Lite 账号（Ethan1，uid `2767937599176883`）的实测 + 公开开源实现对照。

> 改动本目录前先读本文件，尤其是「设备号必须派生」和「v5 与 llm_utils_chat 的
> 差别」两节——这两处最容易翻车。

---

## 1. 通道演进与弃用现状（2026-12）

### 1.1 旧主链路 `POST /api/agent/v3/llm_utils_chat`（`function: chat_v3` 等）——已死

- 自 **2026-12 中旬** 起，第三方网关对 `llm_utils_chat` 系统性返回
  `403 {"code":4011,"message":"access_rejected [U002]"}`。官方已全面转向新协议。
- 试过的补救都无效（全部实测）：
  - 换 function（`chat_v3` / `solo_work_lite` / `solo_agent` …）仍 U002；
  - 加 `X-Helios` / `X-Medusa` 头也解不开旧路由的 U002（这两头只对
    `create_agent_task` 有效）；
  - 请求体按客户端 `masticate` 做 AES-256-GCM 加密（`base_key` XOR `x-request-pin`、
    `x-requested-at` 作 AAD）能通过解密校验（错密文/非 base64 分别回
    `crypto decrypt failed` / `base64 decode failed`），但旧路由仍拒；
  - 换 3 个账号、换设备指纹、换版本码（20260212→20260906→20261224）全部 U002。
- 结论：**U002 是路由级的，与账号/头/加密无关**。故 2026-12-27 起 CN 原生通道
  改走 v5/generate，`llm_utils_chat` 仅保留给海外区（global）的 `_send_native_chat`
  分支（若海外也死，再迁）。

### 1.2 旧明文 `llm_raw_chat`（`/api/ide/v1/llm_raw_chat`，v1/v2）——大面积 4001

- v1 最小 body → `4001`；v2 加 `model_extra` 等 → `4011`。现已不使用。

### 1.3 旧模型列表 `get_detail_param` —— 只下发老目录

- `POST /api/ide/v1/get_detail_param`（`{"function":"chat_v3"}`）返回 45 条旧模型，
  **不含**新会员模型（`kimi-k3.2-flash` / `minimax-m4-highspeed` /
  `deepseek-v4.1-flash-1214` / `doubao-seed-2.2-turbo`）。
- `catalog refresh` 现在会额外读本机 Trae CN 客户端的 `state.vscdb`
  （见 §4）把新模型补进来。

### 1.4 `create_agent_task`（agent-v3）

- 官方 SOLO Agent 链路（`/api/agent/v3/create_agent_task`，host
  `https://api5-normal.mchost.guru`，masticate 加密，tools 走 `mcp_tool_list` → 模型
  `run_mcp` → 网关映射 OpenAI tool_calls）。我们实测 Ethan1 也回 403 U002（未再深挖）。
- 官方客户端的主链路现已再度迁移到 **v5/generate**。

---

## 2. 现行主链路：`POST /api/agent/v5/generate`（明文 JSON，非加密）

> 实现：`v5_chat.py`；入口：`native_tools._send_native_chat` /
> `_stream_native_chat_events` 的 CN 分支；由 `provider`/`provider_stream` 既有
> 流式/非流式/重试/账号 failover 消费。

### 2.1 请求体核心结构

```json
{
  "history_id_list": [],
  "turn": {
    "session_id": "<24 hex>",
    "conversation_id": "<24 hex>",
    "user_message_id": "<uuid4>",
    "agent_run_id": "<uuid4>"
  },
  "input": {"user_message": {"messages": [{"type": "text", "text_content": "<prompt>"}]}},
  "run_context": {
    "agent": {
      "agent_type": "solo_agent_lite",
      "config_name": "kimi-k3.2-flash",
      "model_name": "Kimi-K3.2-Flash",
      "mode_type": 2
    },
    "base_render_context": {"raw_rules": [{"file_path": "SYSTEM_INSTRUCTIONS.md",
                                           "content": "<system prompt>", "rule_type": "always_apply"}]},
    "capabilities": { /* 见 §2.3 */ }
  }
}
```

- `config_name`：对外小写 model id（如 `kimi-k3.2-flash`）。
- `model_name`：**用展示名**（`Kimi-K3.2-Flash`、`GLM-5.4`、`Seed-2.2-Turbo`、
  `DeepSeek-V4.1-Flash-1214`、`MiniMax-M4-Highspeed` …）。`v5_chat._display_name_for`
  查 `config.V5_MODEL_DISPLAY_NAMES` → `DISCOVERED_DISPLAY_NAMES` → 回退 id。
- `agent_type`：默认 `solo_agent_lite`；`_V5_REMOTE_AGENT_MODELS` 走
  `solo_agent_remote`（`Kuka-T` / `Doubao-Seed-Code` / `qwen3.8-flash` /
  `deepseek-v4.1-flash-1214` / `doubao-seed-2.2-turbo`）。**`solo_agent_lite` 下
  后两者必 HTTP 500 `{"code":5900000,"message":"V5 request failed"}`，换 remote 即通**
  ——`v5_chat.stream_v5_events` 会自动翻转一次并记住（`_V5_AGENT_TYPE_CACHE`）。
- 多轮：v5/generate 每次是新上下文，历史（assistant tool_calls / tool 结果 / 前几轮
  user）会被转写成 `## Conversation Transcript` 块塞进 **user 消息**（不能放进
  raw_rules——官方 v5 会静默丢弃超大 raw_rules，导致失忆）。本次最新 user 文本放
  在转录末尾 `User (latest):`。
- `mode_type`：**仅 Max 模式生效时注入 2**（`v5_chat.V5_MODE_TYPE_MAX`，枚举
  Manual=0 / Auto=1 / Max=2，见 Trae 客户端 bundle 的 `VY`）。决定点与
  `max_mode.effective_window` 同一开关（`trae_max_mode`）：开 → 2 写入
  `run_context.agent.mode_type`；关 → **字段不出现**（官方非 Max 请求也不带）。
  上游若 400 参数拒绝，`stream_v5_events` 去掉 mode_type 重试一次（与
  lite→remote 翻转解耦：各一次，见 §2.6）。

### 2.2 配套必需请求头

对齐 Trae CN 3.4.38 客户端（`v5_chat.v5_headers`）：

| 头 | 值 |
|---|---|
| `User-Agent` | `Trae/3.4.38` |
| `Accept` | `text/event-stream` |
| `Content-Type` | `application/json` |
| `Authorization` | `Cloud-IDE-JWT <token>` |
| `X-Cloudide-Token` / `X-Ide-Token` | `<token>` |
| `X-Uid` | `<uid>` |
| `X-App-Id` | `6eefa01c-1036-4c7e-9ca5-d891f63bfcd8` |
| `X-App-Version` / `X-Ide-Version` | `3.4.38` |
| `X-App-Version-Code` / `X-Ide-Version-Code` | `20261216` |
| `X-Ide-Version-Type` | `stable` |
| `X-Harness` | `"true"`（字符串 `"true"`，不是 `1`） |
| `X-Trae-Request-ID` | `uuid4` |
| `X-Device-Type` / `X-OS-Version` | `mac` / `macOS 27.2.1`（实测值，可换） |
| `Request-Traffic-Type` | `prod` |
| `X-Device-Id` / `X-Machine-Id` | **见下，必须派生** |

> 注意：v5/generate 的版本头是集成的 3.4.38 / 20261216，**不是** config._TRAE_APP_VERSION
> (3.4.44) / _TRAE_IDE_VERSION_CODE (20260212) 那一套——那一套是 llm_utils_chat /
> get_detail_param 用的，别混。

### 2.3 工具调用（native mcp_tools）

- OpenAI `tools` → `run_context.capabilities`：
  - `available_tool_list`：全前缀名（`mcp_codex_<safe_name>`）
  - `mcp_tool_names`：`{"codex": [<safe_name>...]}`
  - `mcp_tools`：[{`server_name`: "codex", `server_label`: "codex", `defer_loading`: false,
     `tools`: [{`name`, `label`, `full_label`, `description`, `input_schema`(JSON 字符串)}]}]
- 模型返回的 `tool_call_delta` 里 `tool_name` 带前缀（`mcp_codex_get_weather`），
  `v5_chat.restore_tool_name` 剥回原名 `get_weather`，翻译成内部 `output.tool_calls`
  分片（`index` / `id` / `type: "function"` / `function_call: {name, arguments}`），
  由既有 `_NativeToolAccumulator` 聚合，`provider_stream` 出 OpenAI `tool_calls` +
  `finish_reason="tool_calls"`。
- 实测（Ethan1，kimi-k3.2-flash）：`get_weather(city=北京)` → 返回
  `mcp_codex_get_weather_0_xxxx`，arguments `{"city":"北京"}`，
  `request_completion.finish_reason="tool_calls"`，1.9s。
- 多轮工具结果：把 `role:tool` 消息转写进下一轮 transcript（v5 没有跨轮
  context_id 会话复用；每次 fresh）。

### 2.4 SSE 事件 → 内部事件形状

v5 原生事件 → `native_tools` 既有内部事件（`output` / `token_usage` / `done` / `error`）：

| v5 事件 | 内部 | 说明 |
|---|---|---|
| `reasoning_delta` | `output {reasoning_content}` | `delta` |
| `output_text_delta` | `output {response}` | `delta` |
| `tool_call_delta` | `output {tool_calls:[{index,id,type,function_call}]}` | `tool_name` 剥前缀，`arguments_delta` 追加 |
| `token_usage` | `token_usage` | `prompt_tokens`/`completion_tokens`/`total_tokens`/`reasoning_tokens`/`cache_read_input_tokens` |
| `request_completion` | `done {finish_reason}` | `status=completed`，`finish_reason` stop / tool_calls |
| `error` | `error {code,message}` | 4011 等 |

忽略：`context_config` / `tool_schema_snapshot` / `history` / `metadata` /
`timing_cost` / `context_usage` / `tool_call_done` / `reasoning_done`。

### 2.5 设备指纹关键坑（**4011 的伪装**）

v5/generate **必须是 CN 聊天口径的设备号**：

- `X-Device-Id` → **15 位纯数字**
- `X-Machine-Id` → **64 位 hex**

如果直接拿 OAuth json 里的 `device_id`（32-hex）/`machine_id`（32-hex）发，HTTP 200
后 SSE 里会回 `error 4011 "We're sorry, your requests have exceeded the rate limit..."`
——**这不是真限流，而是风控拒绝**（最容易误判成账号/ IP 限流）。

派生算法（`v5_chat.cn_chat_device`，与 trae2api-hub `trae_fingerprint.cn_chat_device`
同款）：

```
if device_id 不匹配 \d{15}:
    d = sha256("trae-cn-device\0{raw_dev}\0{uid}").hexdigest()
    dev = 100000000000000 + int(d[:30], 16) % 900000000000000
if machine_id 不匹配 [0-9a-fA-F]{64}:
    mid = sha256("trae-cn-machine\0{raw_mid}\0{uid}").hexdigest()
```

Ethan1 的实测值：dev `450538375820069`，mid
`870ddd525341fb08da405d4ff8265debaaadb702b6dbe0000eaed2aa42248a59`。

### 2.6 错误码与自愈

- `4011`（真限流/额度，message 不带 u002）→ `_sse_error_status` 映射 429 → 账号额度
  冷却 + 换号（既有 provider_forward 逻辑）。
- v5 的 500 `{"code":5900000,"message":"V5 request failed"}` → lite 下换
  `solo_agent_remote` 重试一次并记住（见 §2.1）。
- HTTP 400 参数拒绝有两种独立触发，**按顺序各试一次**（不互吞、不死循环）：
  1) 带 `mode_type=2` 被拒 → 去掉 mode_type 重试；
  2) lite 下仍 400/500 → 翻 `solo_agent_remote` 重试。
  组合场景（400 on mode_type → 去 mode_type 仍 400 → remote 成功）= 3 次请求。
- **旧的「403 U002 整通道 120s 短标记」已删除**——CN 改走 v5 后不会再出现 U002，
  也不该把任何单次错误升级成整个模型不可用。`provider_policy` 里 U002 的特殊
  分支（4011+u002 → 403 model_not_available_in_channel）也一并去掉了。
- 区分「真限流」与「风控拒绝（4011 伪装）」看 `message` 是否带
  `access_rejected [U002]` / 是否 HTTP 403 体——v5 正常错误不带 u002。

### 2.7 超时 / 重试

`stream_v5_events` 与旧 native 流式同款：连接级瞬态重试 `_WORK_CHAT_MAX_ATTEMPTS`
（3）次，读超时 `TRAE_SEMANTIC_TIMEOUT+5s`；HTTP 401/403/429 原样透传（provider
failover 认），其它 4xx/5xx 包 502。

---

## 3. 实测通过模型、倍率与延迟（2026-12-27，Ethan1 会员 Lite）

| 对外 id | model_name(展示) | 倍率 | 1+1 延迟 | 备注 |
|---|---|---|---|---|
| `kimi-k3.2-flash` | Kimi-K3.2-Flash | x0.13 | 0.7–1.8s | 目标模型，200 出流 |
| `glm-5.4` | GLM-5.4 | x0.78 | 1.8s | identity_list `[5,1,2,3,100]`（无免费档 0，Lite 可用） |
| `minimax-m4-highspeed` | MiniMax-M4-Highspeed | x0.75 | 2.6s | identity `[5,1,2,3,100]` |
| `deepseek-v4.1-flash-1214` | DeepSeek-V4.1-Flash-1214 | x0.06 | 1.5s | 需 `solo_agent_remote` |
| `doubao-seed-2.2-turbo` | Seed-2.2-Turbo | x0.05 | 1.7s | 需 `solo_agent_remote` |
| `doubao-seed-code` | Doubao-Seed-Code | x0.03 | 2.2s |（lite 也可，实测用 remote 名单） |
| `kimi-k3` | Kimi-K3 | x1.83 | 1.6s | |
| `deepseek-v4.1-flash` | DeepSeek-V4.1-Flash | x0.06 | 1.2s | |

- 模型档位差异：`glm-5.4` 的 `identity_list` 为 `[5,1,2,3,100]`（缺免费档 0），
  免费号不可用但 Lite（identity=5）可用。
- `model_list_map` 里其他条目见 `cn_catalog.read_local_model_map()` 输出。
- 延迟为单次最小请求量级（含 reasoning token），非压测值。

---

## 4. 目录刷新（catalog refresh）数据源

1. 主源：`POST /api/ide/v1/get_detail_param`（`cn_catalog.fetch_cn_catalog`），
   每账号并集。**只含旧一代**。
2. 新增：`cn_catalog.read_local_model_map(uid)` 读本机 Trae CN 客户端的
   `state.vscdb`（SQLite 只读）：
   - 路径（macOS）：`~/Library/Application Support/Trae CN/User/globalStorage/state.vscdb`
     （Windows `%APPDATA%/Trae CN/...`；Linux `~/.config/Trae CN/...`）
   - 键：`<uid>_AI.agent.model.model_list_map`，分组 `solo_agent` / `chat_v3`
     （**优先级 `solo_agent` 在前**——v5/generate 实际发的 `agent_type` 是
     solo_agent_lite / solo_agent_remote（solo_agent 体系）。同一模型两组
     `context_window_tokens.dev` 不同：kimi-k3.2-flash 在 chat_v3 是 200k、在
     solo_agent 是 350k；去重先到先得，顺序反了 dev 会错成 200k）
   - 字段→目录条目：`name`→id(小写)/name，`display_name`，
     `features.consumption_rate.data.rate`，`context_window_tokens.dev/max`，
     `max_mode`（**条目顶层**，display_config 恒 null），`multimodal`
   - 找不到客户端/库返回 `[]`（不报错，不影响主流程）。**部署在无 Trae 客户端的
     机器上就没有这一步，新模型靠 `MODEL_IDS` 静态表兜底。**
3. 新候选（不在底表的 id）走 `_probe_model`（CN 走 `_send_native_chat` → v5）探活，
   4001/被拒的不收。
4. 代际收敛：新增 `kimi-k3.2-flash` 后 `_GENERATION_FLOOR` 加了 `"kimi-k": 3.1`，
   使 `kimi-k3.1-pro(-highspeed)` 与 `kimi-k3.2-flash` 并存（同 glm-5.4/5.3 先例）；
   `kimi-k3`（3.0）仍被 3.1 顶掉。

---

## 5. 相关常量 / 表（config.py）

- `MODEL_IDS`（含新 v5 模型）、`MODEL_MAP`、`MODEL_CREDITS`、
  `MODEL_SUPPORTS_IMAGES`（v5 四个新模型都 multimodal=true）。
- `V5_MODEL_DISPLAY_NAMES`（v5 `model_name` 展示名）、`DISCOVERED_DISPLAY_NAMES`
  （刷新抄回的展示名，运行期）。
- `_WORK_CHAT_MAX_ATTEMPTS=3`、`TRAE_SEMANTIC_TIMEOUT`（默认 180s）、
  `TRAE_NONSTREAM_MAX_S`（300s）。

---

## 6. 参考实现与出处（公开开源）

- `shuishuipingan/trae2api-hub`：
  - `trae_v5.py` —— v5/generate 的 `build_v5_request` / `build_v5_headers` /
    `build_mcp_capabilities` / `iter_v5_deltas`（本目录 v5_chat 的主要参照）
  - `trae_fingerprint.py` —— `cn_chat_device` 派生
  - `_refresh_catalog.py` —— 读客户端 state.vscdb 的 `model_list_map`
- `XCool-603/trae2api`（`internal/traectl/{agentv3,crypto,transport,models}.go`）——
  README v0.3（2026-12-18）记录 llm_utils_chat 系统性 4011 → 改
  `create_agent_task`；community issue #37 / #41 / #42 关于 CN chat 设备形状与 4011。
- `misakano7545/traework2api-panel`（`internal/upstream/{bodycrypto,headers,agent_v3}.go`）——
  masticate 加密 / SOLOHeaders / U002 相关排查。
- 设备号 15-digit / 64-hex 规则：trae2api-hub issue #37 及
  `cn_chat_device` 注释。
