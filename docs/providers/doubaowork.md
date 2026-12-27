# 豆包工作（DoubaoWork）—— 纯 HTTP 多模型直连

<img src="../assets/logos/doubao.png" width="56" align="right" alt="Doubao" />

**不走 CDP、不依赖浏览器进程**：用登录 Cookie 直接 `POST https://www.doubao.com/chat/completion`，
通过 `model_item_key` 路由到豆包工作模式下的多模型（DeepSeek / Kimi / GLM / 豆包）。

> 老渠道 `doubao`（CDP 驱动豆包工作 App 内置 Chromium）保留不动，展示名改叫 **「豆包工作CDP」**；
> 新的 `doubaowork` 展示名是 **「豆包工作」**。两个渠道可同时启用，模型名互不冲突
> （新渠道走 `doubaowork/<model>`，老渠道保持原来的 `doubao/...` 裸名兼容）。

---

## 快速上手

```bash
# 1) 首次导入本机豆包桌面端已登录账号的 Cookie（多账号一次全导入；运行时不依赖浏览器）
python -m buddy_proxy.doubaowork.credentials --import-local-state
#   或：buddy login doubaowork
#   或：手工粘贴一条 Cookie 串
python -m buddy_proxy.doubaowork.credentials --import-cookie 'sessionid=...; ttwid=...' --uid 123456

# 2) 启动（或管理页「设置 → 通道」勾选）
buddy start --doubaowork

# 3) 调用（OpenAI 兼容）
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"doubaowork/deepseek-v4-flash","messages":[{"role":"user","content":"只回复一个字：好"}]}'
```

---

## 凭据与账号池

- Cookie 来源（**只导入时读一次**）：
  1. 本机 `~/Library/Application Support/DoubaoWork/Local State` 的 `x-tt-multi-sids`
     （`uid%3Asid|uid2%3Asid2`，URL 编码，一个文件里含全部已登录账号）；
  2. 若豆包桌面端 CDP（`127.0.0.1:9223`）在线，导入时一次性 `Network.getAllCookies`
     补全设备 cookie（`ttwid` / `odin_tt` / `passport_csrf_token` 等）——**只是导入时的可选补全**；
  3. 管理页 / CLI 手工粘贴 Cookie 串。
- 落盘：`~/.buddy-proxy/doubaowork/accounts/<uid>.json`（0600，每账号一份）。
- 有效期：`sessionid` 实测 **60 天**（2026-12 实测），`ttwid` 约 1 年；导入时写入
  `expires_at`，`/health` 与额度页显示「还剩 N 天」，过期前 7 天内标记 `expiring_soon`。
- **多账号 failover**：登录失效（401 / `710012001` 等）→ 标记失效并换下一个；
  限流（429 / `710022004` / `710012007`）→ 冷却 60s 后换号。**无会话模式**：不保存、
  不绑定任何上游 `conversation_id`，换号直接重发同一份完整 prompt，天然不会串号。
- **昵称自动拉取（2026-12）**：导入（本机批量 / 手工 Cookie）后 best-effort 调
  `POST /passport/account/info/`（纯 HTTP，body `{}`）把官方昵称写入 `nickname`
  （优先 `data.nickname`，再 `data.screen_name`）；失败/失效账号（业务码非 0）不覆盖
  旧值。`mark_ok` 恢复可用且仍无昵称时会后台补拉一次（1 小时节流）。
  管理页「刷新昵称」按钮 / `POST /ui/api/doubaowork/accounts/refresh-nicknames`
  可对池内未失效/未过期账号并发重拉。
- **别名（alias）与昵称分离**：管理页 ✎ 改名写 `alias`（`POST /ui/api/doubaowork/accounts/rename`
  `{id, alias}`，空串恢复默认名），显示优先级 `alias > nickname > 豆包工作 #尾号`；
  passport 拉昵称只写 `nickname`，绝不清空 `alias`。
- **顺位**：`POST /ui/api/doubaowork/accounts/order` `{ids}`（完整 id 顺序，第 1 个最优先）
  持久化到账号文件 `order` 字段；重命名/刷新昵称不打乱顺位。
- **临时下线**：管理页标签标准组件写全局 `settings.disabled_accounts`（键
  `doubaowork:<uid>`），对话选号（`candidates` / `usable_accounts`）自动跳过；恢复即生效。
- 运行态**纯 Python HTTP**（stdlib `urllib`），不需要 CDP 在线、不需要开浏览器。

### 鉴权不需要签名

2026-12-27 实测：携带登录 Cookie + 官方 CLI 同款 query（`aid=1072024`、`device_id`、
`pc_version=2.41.1`、`fp=verify_<device_id>`、`runtime=web` 等）直接 POST `/chat/completion`
即可返回 SSE，**不需要 `a_bogus` / `msToken` 签名**。错误判定沿用官方客户端口径：
HTTP 401、响应头 `x-tt-flow-login: 0` / `x-tt-agw-login: 0`、业务码 `710012001` 等。

---

## 协议要点

- 请求体：`agent_mode` 固定 `"2"`（Chat 模式；Work 模式 `1` 会走云沙箱原生工具）；
  `model_item_key` 在 `option.model_config`、`option.aggregate_params`、
  `option.conversation_init_ext` **三处一致**；
- **纯模型接口、永不创建上游会话**（用户铁律：不要在豆包 App 侧边栏多出会话）：
  `option.message_storage_type = 1`（`TOOL_MESSAGE`，上游不落会话）+
  `option.need_create_conversation = False` + `client_meta.conversation_id` 恒为空串。
  上游 `SSE_ACK.ack_client_meta.conversation_id` 回字符串 `"0"`（无会话），解析器
  归一化成 `""`，不向客户端回传任何 `conversation_id`。`local_conversation_id`
  仍带 `cli-<hex>`（为空会报 `710020202`）。
- **模型即所选模型**（2026-12-28 核对）：无会话 Chat 模式（`agent_mode=2`）下
  `model_item_key` 三处一致地传给上游，上游就按该模型路由——官方扣费明细
  `POST /alice/commerce/usage/timeline/` 的 `model_display_name` 记的就是
  `Kimi K3.2 Flash`（0.08x 倍率），并非回退豆包 Seed；SSE 里的
  `llm_model_type/model_type=38` 只是豆包 Agent harness（`Agent-GeneralTask`）的
  通道/人设标识，**不代表实际模型**，不要拿它判选模型成败。第三方模型在 MOA
  （`agent_mode=1`）下必须建会话（`message_storage_type=0` + `need_create_conversation=True`），
  而 `message_storage_type=1` 只允许 `agent_mode=2` 的 Chat 通道，两者组合会报流内
  `-1: moa param check failed`；因此不建会话铁律与第三方模型选择并不冲突，继续用
  Chat 模式。菜单 `mode_list` 的 mode 层级 `agent_mode` 会继承进目录条目（仅作
  元信息记录，不改变请求侧固定 Chat 模式）。
- 多轮：上游没有原生 messages 数组，**每轮都是首轮**，把完整历史压成一段文本
  （`[user]/[assistant]/[tool 名]`）；assistant 的 `tool_calls` / Anthropic
  `tool_use`/`tool_result` 块渲染成 `[assistant 调用工具 名] {...}` / `[工具返回 name=...]`，
  `role=tool` 缺 `name` 时用 `tool_call_id` 查回工具名。总 prompt 目标预算
  **180,000 字符**（上游单次请求体硬上限约 26 万字符，与模型窗口无关）：
  system prompt 独立额度（头 2.5 万 + 尾 1 万，超长保留头尾）、当前最后一轮优先
  （单条超 6 万字保留头尾）、剩余预算从最新往最旧装历史（单条超长保留头尾，中间标
  省略，不拦腰截断 JSON）。超预算上游报 `613020001` 仍按 `context_length_exceeded`
  换档/报错。
- SSE：正文增量优先 `CHUNK_DELTA` 的 `{"text"}`，否则退回 `STREAM_CHUNK` 的
  `block_type=10000` 的 `text_block.text`；思考是 `block_type=10040` 的
  `thinking_block`（`streaming_title`/`finish_title`，同一 `block_id` 去重）；
  `SSE_REPLY_END.end_type=3` 即整个回复结束（主动收尾，不等心跳长连）。
  流式文本经 `StreamTextSplitter` 分流：只有累计完整匹配 `<tool_call>`（或裸 JSON
  工具调用，且带 `arguments`）才进工具块，短 `"<"` 分片被证伪立即当正文放行；
  流结束时未确认的 pending 也作为正文吐出，绝不丢。
- token 用量：上游 SSE 不返回 `usage` → 本地按字符估算（rune 数 / 1.7）：流式
  `prompt_tokens` 按实际发送的 prompt 估算、`completion_tokens` 按正文 + reasoning
  + tool arguments 估算；非流式 `chat_collect` 同样带估算 `usage`。Anthropic
  `/v1/messages` 流式会强制要 usage chunk（`include_usage=True`），
  `message_delta.usage` 里 `input_tokens` / `output_tokens` 非 0，可被
  `SSEUsageExtractor` 抽取。
- 工具调用纯 JSON 兜底收紧：裸 JSON 必须 `dict` + 非空字符串 `name` + 含
  `arguments` 键；请求带 `tools` 时还要求 `name` 在工具名白名单内。
  `{"name":"config","value":1}` 这类普通 JSON 答案原样作为正文，不会被吞成工具调用。
- 推理强度：`reasoning_effort` 必须取该模型菜单 `reasoning_effort_config.option_list`
  里的合法档位（例：Kimi K3.2 Flash 只有 3/5/7，没有 4；豆包 2.1 Lite 的默认档是 8）。
  没传或传了非法值 → 用 `default_level`；`model_extra_params` 原样带
  `total_window_size` / `memory_profile`（见菜单）。

### 错误传播（不再伪装成成功文本）

实测（2026-12-27）：上游流内 `STREAM_ERROR {error_code: 613020001, error_msg: "stream error"}`
的触发条件是**单轮 prompt 超过模型上下文窗口**（如 Kimi K3.2 Flash 的 300k token ≈
26 万汉字 / 32 万英文字符；模型声明窗口更小时更早触发），上游返回 HTTP 200 的 SSE 流，
错误事件在流里。旧实现会把它写成 `[Error: 4206:http]` 当正常 assistant 文本，且 200
状态码让网关换档层拿不到可重试的信号。

现在：

- **首包前**所有账号都失败（还没向客户端吐过任何内容）→ 直接返回非 200：
  全部登录失效 `401`、其它上游错误（含 613020001 / 5xx）`502`，`detail` 带每个账号的
  可读摘要（`****5003 豆包工作流内错误 613020001: stream error`），可被网关
  `model_order` 换档层（只认非 2xx 响应）与 Claude Code 识别；
- **首包后**才出错 → 发 OpenAI 风格 `{"error": {...}}` chunk（Anthropic 流转换后是
  `event: error`）收尾，不再用 assistant 文本伪装；
- 非流式：同一套 `_pool_error`（401/502），不再返回 HTTP 200 的错误文本；
- 账号尾号仍是脱敏标识（`****5003`），不再拼 `4206:http` 这种像端口的串。

### 工具调用（文本约定）

上游 `/chat/completion` **不接收 OpenAI `tools` 数组**，也不是原生 function calling。

- 客户端传 `tools` 时，把 JSON Schema 压进提示词，并要求模型用
  `<tool_call>{"name":"...","arguments":{...}}</tool_call>` 输出；
- 响应解析成 OpenAI `tool_calls`（`finish_reason="tool_calls"`）；流式时 `<tool_call>`
  块不会泄给客户端，工具调用在收尾 chunk 里一次性给出；
- 也兼容 ` ```json {"name":...} ``` ` 代码块兜底；
- 如实说明：这是文本约定而非上游原生工具协议，对模型指令遵循有依赖；
  若模型不输出工具标签，就是普通文本回答。

---

## 模型目录

静态表 + `mode_model/menu` 刷新（模型页「↻ 重新拉取」）：

- **窗口默认对齐 1M 档**：菜单 `context_length_config` 含 `1m` 选项的模型对外 `context` /
  `context_window` 默认声明为 `1,000,000`，对话请求在 `option.model_config` 里带
  `memory_profile_key: "1m"`（与网页版切档一致，`model_extra_params` 保持服务端默认不变）。
  这样顺序第一顺位的 `doubaowork` 不会因默认声明 300k 而在路由严格窗口预检（`context × 0.88`）
  中被大上下文请求跳过。未提供 `1m` 选项的模型（如 MiniMax M4、Step 5）保持原 300k 声明不虚标。

- 实测 2026-12-27 豆包工作桌面端模型选择器菜单（23 项，**带倍率**）：

  | 友好 id | 上游 key | 倍率 | 档位（effort） | 窗口/标签 |
  |---|---|---|---|---|
  | `auto-fast` / `auto` / `auto-ultra` | `auto_tier_fast` / `auto_tier_balance` / `auto_tier_ultra` | 0.01x / 0.25x / 0.50x | 默认 4 | item_id=10002 |
  | `doubao-2.2-turbo` | `seed-2-2-preview` | 0.05x | 5（3/4/5） | 256k · 限时优惠 |
  | `doubao-2.1-pro` | `seed-pro-60b` | 0.65x | 5（3/4/5） | 256k · 即将下线 |
  | `doubao-2.1-lite` | `seed-lite-7b` | 0.01x | 8（8/3/4/5） | 256k · 限时优惠 |
  | `deepseek-v4-flash` | `person-deepseek-v4-1-flash-261017` | 0.01x | 5（3–7） | 300k/1m · 1214 更新 |
  | `deepseek-v4-pro` | `person-deepseek-v4-pro-ga-260813` | 0.46x | 5（3–7） | 300k/1m |
  | `kimi-k3.2-flash` | `person-kimi-k3-2-flash` | 0.08x | 5（3/5/7） | 300k/1m · 新上线 |
  | `kimi-k3.1-pro-highspeed` | `person-kimi-k3-1-pro-highspeed-261111` | 1.44x | 5（3–7） | 300k/1m |
  | `kimi-k3.1-pro` | `person-kimi-k3-1-pro-261111` | 0.95x | 5（3–7） | 300k/1m |
  | `kimi-k3` | `person-kimi-k3-261111` | 1.48x | 5（3–7） | 300k/1m · 即将下线 |
  | `qwen4-max` | `person-qwen4-max` | 0.47x | 5（3/5/6） | 300k/1m |
  | `qwen3.8-max` / `qwen3.8-flash` | `person-qwen3-8-max` / `person-qwen3-8-flash` | 0.74x / 0.05x | 5（3/5/6） | 300k |
  | `glm-5.4` | `person-glm-5-4` | 0.80x | 5（3/5/7） | 300k/1m |
  | `glm-5.3` / `glm-5.3-flash` | `person-glm-5-3-261111` / `person-glm-5-3-flash-261111` | 0.80x / 0.08x | 5（3/5/7） | 300k/1m |
  | `minimax-m4` / `minimax-m4-highspeed` | `person-minimax-m4` / `person-minimax-m4-highspeed` | 0.38x / 0.76x | 5（3–7） | 300k |
  | `mimo-v2.6-pro` / `mimo-v2.6-flash` | `person-mimo-v2-6-pro` / `person-mimo-v2-6-flash` | 0.07x / 0.03x | 5（3/4/5） | 300k/1m |
  | `step-5` | `person-step-5` | 0.38x | 5（3–7） | 300k |

- 上游旧 key（`9`/`5`/`4`/`ap/glm-5.4`/`deepseek-v4.1-flash-1214-bytedance`）已改版：
  豆包 2.1 Pro 是 `seed-pro-60b`、GLM 5.4 是 `person-glm-5-4`、Kimi K3.2 Flash 新上线；
  刷新时**按显示名**归并到同一个友好 id，不会堆叠重复项；旧友好 id
  `kimi-k3.1-pro-fast` / `deepseek-v4-flash-1214` 仍可路由（映射到新 id）。
- 接口：`POST /alice/slot/mode_model/menu`，body `{"page_scene":"web_conversation"}`，
  query 的 `aid=1044603`（**不是** CLI 默认的 1072024，后者只给 10 来项精简菜单且无倍率）。
  部分老账号（如 145003）即使 aid 对了也只返回 11 项无倍率精简菜单，刷新时优先挑返回带
  `multiplier` 的账号（254206 返回完整 23 项）。纯 HTTP，不需要 `a_bogus` / `msToken`。
- 解析字段：`multiplier.text` → `ratio`（真实倍率）、`tag_list[].text` → `tags`、
  `context_length_config.default_key` / `model_extra_params.total_window_size` → `context`、
  `reasoning_effort_config.default_level` / `option_list` → 该模型合法档位（对话时默认用
  `default_level`，客户端传了非法档位会被改成合法值）。
- 落盘：`snapshot_models()` / `restore_snapshot()` 接通 `core.model_snapshot`
  （`~/.buddy-proxy/refreshed_models.json` 的 `providers.doubaowork`），模型页「↻ 重新拉取」
  写盘，重启后自动恢复，不再退回静态表。
- 模型名解析：友好 id / 旧友好 id / 别名（`doubao`、`deepseek`、`kimi`、`glm`、`qwen`、
  `minimax`、`mimo`、`step`）/ 上游 `model_item_key` 都认。

---

## 额度 / 积分

- 月度已用百分比：`POST /alice/commerce/sale/subscription/quota/summary/`（纯 HTTP）；
- 剩余积分：`POST /alice/commerce/sale/subscription/overview/` 的
  `data.quota_balance_overview.total_remaining_amount`（部分账号才有，没有就只显示月度百分比）；
- **逐账号积分（2026-12-27 起）**：每个账号用自己的 Cookie 单独查 overview，
  `GET /ui/api/doubaowork/credits` 返回逐 uid 的剩余积分、会员/额度窗口、最近余额变动；
  `POST /ui/api/doubaowork/credits/refresh` 强制刷新。实测**积分是账号自有的，不是共享池**
  （uid `…254206` 有 `total_remaining_amount = 2,826`；uid `…145003` 是订阅版，该字段为 null，
  权益走月度百分比）。余额历史落 `~/.buddy-proxy/doubaowork/credit_history.jsonl`（只存 uid/时间戳/数字）；
- **单次请求扣减的积分**：上游 SSE 里 `commerce_usage_data_v1.summary.value` 实测为空字符串，
  **拿不到**每次扣减数值（与老 `doubao` CDP 通道同源限制），不硬编、不估算展示。
  替代做法：`doubaowork/credits.py` 增量 tail `logs/metrics.jsonl`（记 byte offset，不全量读），
  把相邻两次余额差值（Δcredits）与这段时间内 `status == 200` 的 doubaowork 调用次数/模型对应，
  给出「最近变动」与「估算单次消耗」——这是估算，不是上游逐次回执。

---

## 日志账号归属

- `logs/metrics.jsonl` 里 doubaowork 记录的 `account` 字段现在写**实际账号 uid**
  （每次选号成功后写；流式 worker 在 `asyncio.to_thread` 里跑，ContextVar 不跨线程，
  所以在进 to_thread 之前的主协程里拿到 `_instrument` 预置的 `ACCOUNT_META` holder
  dict，把同一个对象交给 worker 线程写 `account`）；前端/CLI 日志页再按
  `account_labels.account_name_map()` 把 uid 映射成昵称/备注名/尾号显示。
- 不改 `test_account.note_account(acc.uid)`：模型测试弹窗的「所用账号」仍走它。

---

## 每日签到（纯 HTTP）

- 状态查询：`POST /alice/ug/campaign/v3/detail/`（`campaign_item_code=daily_signin`）；
- 领取：`POST /alice/ug/campaign/item/reward/claim/`；**成功只认复查**——领取后必须
  看到 detail 的 `checked_in_today` 翻 `true` 才算到账；
- 账号池里**每个号都查**（并发上限 4 线程，单次 20s 超时）：已签跳过，未签领一次；
- 登录失效（`710012001`）在该账号条目里显示原因并标 `login_required`（该号在对话
  failover 里也会被跳过，重新导入 Cookie 即可恢复）；个别号失败不影响其它号；
- 纯 HTTP，不需要豆包桌面端 App 在线。

---

## 管理页

- **设置 → 通道**：`doubaowork`（豆包工作）/ `doubao`（豆包工作CDP）分别勾选；
- **模型**：列出 `doubaowork/...` 模型，支持「↻ 重新拉取」；
- **账号/额度**：豆包工作面板块复用标准多账号模板（`benefits_accounts.js`：`.pat-quota-grid` 两栏卡片、
  卡头 ✎ 改名 / ▲▼ 顺位 / 📌 置顶 / ⏸ 临时下线 / ✕ 删除走 `confirmAccountDelete` 标准弹窗、
  标题显示 `alias > nickname > 豆包工作 #尾号`、副标题显示可用/失效原因/冷却/剩余天数）；
  卡头按钮：↻ 刷新额度、刷新积分、从本机导入（默认 `{cdp:false}`，纯 HTTP 不碰 CDP/9223）、刷新昵称；
  标题行中部显示跨账号积分合计胶囊（`剩 X 积分 · N 账号合计`），不再展示首账号的月额度/剩余积分重复行；面板底部不再放 Cookie 输入框（手工 Cookie 导入走 `POST /ui/api/doubaowork/import` 接口）；
- **积分**（不再单独画表格，并进每张账号卡）：
  - 账号卡里一行灰字：`剩 2,826 积分 · 最近变动 -25 · 单次约 12.5 · 更新于 12-28 02:02`
    （没有余额/变动就不出这一行，不写「0」或「—」占位；会员返回 `short_name/product_name` 时在
    账号标题旁挂一个小标签，不另占位置）；
  - 「刷新积分」在面板工具条（逐账号调上游 overview，`POST /ui/api/doubaowork/credits/refresh`）；
  - 面板没有独立积分卡片/表格：一个 provider 就是一块面板，和其它多账号渠道一致；
  - 官方明细（「📜 明细」）：扣积分池（如活动赠送）显示具体扣减积分（如 `-0.83 积分`），扣订阅月额度池显示百分比（如 `25.04%`）；
  - 请求日志 `metrics.jsonl` 的 `account` 字段记录本次实际使用的账号 uid（页面显示昵称/尾号）。
- **账号管理**弹窗：`豆包工作` 分组可删除账号。

## 与「豆包工作CDP」的区别

| | 豆包工作（`doubaowork`） | 豆包工作CDP（`doubao`，原 `doubao`） |
|---|---|---|
| 传输 | 纯 HTTP（stdlib `urllib`） | CDP 驱动豆包工作 App 内置 Chromium |
| 依赖 | 仅登录 Cookie（60 天） | 豆包桌面端 App 必须在线 |
| 模型 | 多模型（`model_item_key`） | 多模型（App 菜单 key，另含经典管线） |
| 工具 | 文本约定 `<tool_call>` | 不支持 |
| 账号池 | 多账号 failover | 单 App 登录态 |
| 签到 | 支持：纯 HTTP 逐号查询/领取（`v3/detail` + `item/reward/claim`），不依赖 CDP | 支持（同样走纯 HTTP，CDP 按钮兜底） |
