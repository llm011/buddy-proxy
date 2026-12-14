# DeepSeek（官方 API）

<img src="../assets/logos/deepseek.png" width="56" align="right" alt="DeepSeek" />

DeepSeek **官方直连**通道。三协议上游原生支持，**协议层全部直通零转换**；仅 Anthropic 请求在直通前做 thinking 历史兼容规范化（见下文）。

> 这是**按 token 计费的预付费余额**账号，不是免费额度通道。

---

## 快速上手

```bash
echo 'sk-xxxx' > ~/.buddy-proxy/deepseek_api_key   # 0600；或设 DEEPSEEK_API_KEY
buddy start --deepseek
```

`DEEPSEEK_BASE_URL` 可整体覆盖（走自建反代）。默认 `https://api.deepseek.com`。

---

## 特色一：三协议全部原生直通

| 协议 | 上游端点 |
|---|---|
| OpenAI | `{base}/v1/chat/completions` |
| Responses | `{base}/v1/responses` |
| Anthropic | `{base}/anthropic/v1/messages` |

**注意 anthropic 挂在 `/anthropic` 前缀下**，不是 `/v1/messages` —— 2026-11-01 实测确认。

零转换意味着：上游回什么形状，客户端就拿到什么形状，不存在「转换丢字段」。

### Anthropic thinking 回传兼容

官方 `/anthropic/v1/messages` 默认开启 thinking 模式：历史里凡带 `tool_use` 的 assistant 消息，都必须回传同级 `thinking` 块，否则返回：

```
400 The `content[].thinking` in the thinking mode must be passed back to the API
```

Claude Code 等客户端在切换模型/通道后常会丢掉历史 thinking（本仓库 CodeBuddy 转换器生成的 thinking 签名也是空串），或夹带 Anthropic 专属的加密块 `redacted_thinking`（DeepSeek 直接 422，报 `unknown variant 'redacted_thinking'`）。官方**不校验 thinking 签名**、也接受空白内容，因此本通道在发往官方前只做以下兼容，不改协议形状：

- assistant 轮次带 `tool_use` 但没有任何 `thinking` 块时，在内容最前面补一个占位块 `{"type":"thinking","thinking":" "}`；
- `redacted_thinking` 转为同样的占位 thinking；同轮已有真实 thinking 时直接丢弃该加密块；
- 顶层 `thinking` 明确设为 `disabled` 时不注入占位 thinking（仍会清掉 `redacted_thinking`）；
- 已有 thinking 块与其余字段、消息顺序全部原样保留，也不修改原请求对象。

OpenAI / Responses 端点不受影响。

---

## 特色二：`route_priority = 50` 是出于安全，不是为了排序

官方模型 id `deepseek-flash` / `deepseek-v4-pro`，其中 `deepseek-v4-pro` 与 CodeBuddy 静态表里的同名条目撞车。

约定：**撞车的裸名仍归原本声明它的那家**；要显式走官方，必须写 `deepseek/deepseek-v4-pro`。

理由是安全 —— 加个 `--deepseek` 就把既有流量**静默改道到计费的官方 API**，属于会花钱的意外。聚合/网关型通道（deepseek / yuntoken / qwenpc）统一 `route_priority = 50` 让位给原生通道。

---

## 特色三：结算没有「积分倍率」

官方是**预付费余额**（按 token 计价的钱包），没有积分概念：

- `quota()` 报余额
- `estimate_credit` 返回 `None` → Credit 列显示 `—`

不编一个假的倍率出来。

---

## 特色四：兜底模型表只放上游真实返回的 id

上游**已经不接受** `deepseek-v4.1-flash` 了：

```
400: supported names are deepseek-flash, deepseek-v4-pro
```

目录里不能出现它 —— 用户看到就会去试，试了就是 400。

### 能力字段必须与线上目录一致，不能只留 id

`refresh_models()` 只在用户点「↻ 重新拉取」时才跑，而 `/v1/models` 的图片能力判断**直接读这些字段**（`images` / `input_modalities`）。

只写 id 的后果：`deepseek-flash` 在首次刷新前会被报成**纯文本**，客户端据此把用户发的图片整张剥掉 —— 而它其实原生支持读图。

---

## 延伸

- 源码：`src/buddy_proxy/providers/deepseek.py`
- 相关：[yuntoken.md](yuntoken.md) —— 同样是直通型 + `route_priority = 50`
