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
  限流（429 / `710022004` / `710012007`）→ 冷却 60s 后换号；会话 `conversation_id`
  按账号绑定，换号不复用旧会话。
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
- 多轮：上游没有原生 messages 数组，首轮把历史压成一段文本（`[role]: content`），
  带 `conversation_id` 续聊时不重复压历史；
- SSE：正文增量优先 `CHUNK_DELTA` 的 `{"text"}`，否则退回 `STREAM_CHUNK` 的
  `block_type=10000` 的 `text_block.text`；思考是 `block_type=10040` 的
  `thinking_block`（`streaming_title`/`finish_title`，同一 `block_id` 去重）；
  会话 id 取 `SSE_ACK.ack_client_meta.conversation_id`；`SSE_REPLY_END.end_type=3`
  即整个回复结束（主动收尾，不等心跳长连）。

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

静态表 + `brief_list` 刷新（模型页「↻ 重新拉取」）：

- 实测 2026-12-27 菜单：`9` Auto、`5` Doubao 2.1 Pro、`4` Doubao 2.1 Turbo、
  `seed-lite-7b` 豆包 2.1 Lite、`seed-2-2-preview` 豆包 2.2 Turbo、
  `deepseek-v4.1-flash-1214-bytedance` DeepSeek V4.1 Flash 1214、
  `ap/glm-5.4` GLM 5.4、`ap/gpt-6.2-*` 等；
- 静态表另保留 `person-*` 老 key（`deepseek-v4-flash`、`kimi-k3.1-pro`、`glm-5.3-flash` 等）；
- `refresh_models` 走 `POST /alice/slot/action_bar_v3/brief_list`，按菜单生成/更新友好 id，
  并兼容 `core.model_snapshot` 落盘（重启回灌）；
- 模型名解析：友好 id / 别名（`doubao`、`deepseek`、`kimi`、`glm`）/ 上游 `model_item_key` 都认。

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
- **账号/额度**：豆包工作面板块（账号池、剩余天数、从本机导入 / 粘贴 Cookie / 删除、月度百分比 / 剩余积分）；
- **积分余额与扣减**：同一板块下方的表格（逐账号剩余积分 / 会员 / 额度窗口 / 最近变动 / 估算单次消耗）+「刷新积分」按钮；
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
