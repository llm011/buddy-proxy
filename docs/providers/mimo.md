# Xiaomi MiMo（桌面端）

<img src="../assets/logos/mimo.png" width="56" align="right" alt="Xiaomi MiMo" />

把小米 MiMo 桌面端的登录态（或 platform API key）代理成 OpenAI 兼容 chat 接口。

**OpenAI 直通** —— 请求体透传、响应（含 SSE）原样回传，唯一改写是模型名。

---

## 快速上手

```bash
buddy login mimo             # 小米账号长轮询登录
buddy start --mimo
```

凭据优先级：环境变量 `MIMO_API_KEY` → `~/.mimocode/auth.json`（MiMo 桌面「API Key」模式写的）→ `~/.buddy-proxy/mimo_api_key.json` → SSO（复用桌面登录态）。

---

## 特色一：登录只能走官方长轮询

小米的 `callback` 参数是**服务端带签名生成的**（`/sts?sign=...&followup=...`），只认它自己白名单内的域。自建 `http://127.0.0.1:xxxx/cb` 会被直接拒：

```
{"code":10025,"result":"error","desc":"Callback连接不合法"}
```

拿它自己生成的 `https://account.xiaomi.com/sts` 去试同样被拒 —— 签名每次由服务端现算，外部无法伪造。

所以走官方给第三方留的 `longPolling/loginUrl`（**不传 callback**，用 ticket 机制），与 Qoder 的 device flow 同构：打印并打开链接 → 用户登录 → 命令行轮询到结果自动继续。

### 两个实测出来的坑

1. **`loginUrl` 是给程序调的 API 端点**，浏览器直接打开只会看到 `{"code":70016,"desc":"登录验证失败"}`。真正的登录页在同一个响应的 `location` 字段里（一个 SPA，二维码由 JS 渲染），且**必须用浏览器 UA** 请求才拿得到那个响应体 —— 客户端 UA 会直接 302。
2. **ticket 只有 300 秒**（Qoder 的 device flow 是 10 分钟）。而且**过期后长轮询依然挂住、不返回任何错误** —— 除了自己按 `expires_in` 掐表，没有别的信号可用。

长轮询在未登录时会把连接挂住（这正是它的语义），所以循环是：挂住 → 客户端超时断开 → 重连再挂，直到拿到结果或链接失效。截止时间用**链接自带的 `expires_in`**，不是拍脑袋的常量。

登录结果形状：长轮询返回 `&&&START&&&` 前缀包装的 JSON，`data` 或顶层直接带 `passToken` / `userId` —— 拿到这两个就够换 serviceToken（`nonce` / `ssecurity` 是换票过程中自己产生的）。

### 落盘顺序

`save_account` **先按 0600 建文件再写内容**：`write_text` 会以默认 0644 创建，token 在 `chmod` 之前就已落盘，同机其它用户在那个窗口里读得到。

---

## 特色二：anthropic 协议要反向转回

上游是 OpenAI 形态、**没有 Anthropic 原生端点**，所以不能像 zcode 那样直通：

- 路由层传来的 body 已经是 chat 格式（请求方向已转好）
- **响应要反向转回 Anthropic**：流式用 `AnthropicStreamConverter`（与 trae 同一个），非流式用 `chat_completion_to_anthropic_message`

**漏转的话 Claude Code 会报「0 stream events received」/「body is JSON but not a Message」**（2026-09-23 实测）。因为 reasoning_content → thinking 块、tool_calls → tool_use 块的行为与 trae 一致，转换器直接复用。

### 转换途中异常要先收尾再抛

`feed_chunk` 对畸形 chunk 会抛（实测 `{"choices":[{"delta":"NOT_A_DICT"}]}` → AttributeError）。不兜的话客户端拿到的是「内容块悬空、没有 `message_stop`」的残流，**比直接报错更难排查**。

所以解析上游 SSE 时：只认 `data:` 行、`[DONE]` 结束、解析不了的片段跳过（上游偶发半包 / 心跳注释行，跳过比整体报错好）、异常 / 结束时确保释放连接。

---

## 特色三：只有模型名要改写

`mimo-auto` → `mimo-pro`（与桌面端 `pN()` / `l2()` 一致）。除此之外请求体全部透传。

模型 id 统一小写，便于 `forward_chat` 按 `provider.models()` 裸名匹配（与 zcode 同约定）。

---

## 端点

端点从 MiMo Desktop v26.922.220226 的 `app.asar` 提取（2026-09-22）：

| 用途 | 端点 |
|---|---|
| SSO / 免 key 通道 | `https://mimo-server-cn.xiaomimimo.com/api/route/chat/completions` —— 注意是 `/api/route` 不是 `/api`（asar 里 `_p() = hN() + "/route"`） |
| API key 通道 | `https://api.xiaomimimo.com/v1/chat/completions` 或 Token Plan 区域端点 `https://token-plan-{cn,ams,sgp}.xiaomimimo.com/v1` |
| 小米账号 SSO | `https://account.xiaomi.com/pass/serviceLogin?sid=mimopc` |

---

## 特色四：quota 要防嵌套事件循环

`quota()` 等同步接口可能被 `/ui` 从**已在运行的**事件循环里调到，直接 `asyncio.run` 会 `RuntimeError`。

`_run_sync` 先探有没有在跑的 loop：没有就地跑；有就丢到独立线程（自带 loop）里跑，避免嵌套。传的是**协程工厂而非协程对象** —— 保证在目标 loop 里才创建协程、不漏 await。

周额条目是 7 天一轮，锚点 = 订阅 `startTime`。

---

## 延伸

- 源码：`src/buddy_proxy/mimo/`
  - `config.py` —— 端点 / 模型表 / 请求头常量（从 asar 提取）
  - `login.py` —— 长轮询登录（注释里是两个实测坑）
  - `sso.py` —— passToken → serviceToken 两阶段换票
  - `credentials.py` —— API key 模式与 SSO 模式的解析优先级
  - `provider.py` —— 直通转发 + Anthropic 反向转换
