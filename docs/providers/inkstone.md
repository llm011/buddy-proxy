# 书生·端砚（inkstone）通道调研与实现记录

<img src="../assets/logos/inkstone.png" width="56" align="right" alt="书生·端砚" />

> 实测日期 2026-11-29，书生·端砚 0.2.13（bundle id `cn.internai.inkstone`），
> 生产网关 `discovery.intern-ai.org.cn`。
> 本文记录**逆向结论**与**实现取舍**，代码见 `src/buddy_proxy/inkstone/`。

## 1. 它是什么

上海人工智能实验室（Intern AI / OpenXLab）2026 年发布的桌面 Agent，Electron
应用。和 Loomy 不同，它的**模型调用协议是自研的**，不是 OpenAI 兼容——这是本
通道比 Loomy 复杂一倍的根本原因。

主进程代码在 `app.asar` 里可读（74MB，用 `@electron/asar` 可解包）。

## 2. 三个网关前缀（别混）

```
推理/会话/目录  https://discovery.intern-ai.org.cn/api/orbit/v1
套餐额度        https://discovery.intern-ai.org.cn/api/tokenplan/v1
SSO             https://sso.openxlab.org.cn
```

配置来自 asar 里的 `MAIN_VITE_*` 常量：

```json
{"MAIN_VITE_API_BASE_URL":       "https://discovery.intern-ai.org.cn/api",
 "MAIN_VITE_CORE_API_BASE_URL":  "https://discovery.intern-ai.org.cn/api/orbit/v1",
 "MAIN_VITE_AUTH_API_BASE_URL":  "https://discovery.intern-ai.org.cn/api/user-center/v1",
 "MAIN_VITE_SCPHUB_API_BASE_URL":"https://discovery.intern-ai.org.cn/api/moce/v1"}
```

**踩过的坑**：额度接口不在 `/api/orbit/v1` 下。按 orbit 前缀拼
`/tokenplan/v1/credits/balance` 一律 `404 page not found`——那是 nginx 层没这个
路由，不是路径写错，光看 404 很容易以为接口改名了。

## 3. 登录态：Electron safeStorage（不是明文）

Loomy 把 session 明文写 `auth-session.json`；端砚走 Electron 的
`safeStorage`：

```
~/Library/Application Support/inkstone-desktop/credentials/credential_<uuid>.bin
```

文件是 macOS 的 `v10` 格式：3 字节 magic + AES-128-CBC 密文。口令存在系统
钥匙串条目 **`书生·端砚 Safe Storage`**，用 `security find-generic-password -s
<name> -w` 取。派生方式与 Chromium 一致：

```python
key = PBKDF2-HMAC-SHA1(password, b"saltysalt", 1003, 16)
plain = AES-128-CBC(key, iv=b" " * 16).decrypt(blob[3:])
```

解出来：

```json
{"version":1,
 "credential":{"token":"eyJ0eXBlIjoiSldUIiwiYWxnIjoiSFM1MTIifQ...",
               "environment":"production",
               "expiresAtMs":1797100526000,
               "user":{"ssoUid":"<8 位数字>","username":"...","nickname":"..."}}}
```

`token` 是 JWT（`iss=OpenXLab`，`rol=ROLE_REGISTER`，`jti` 就是 `ssoUid`），
**有效期 14 天**（`exp - iat == 1209600`）。

**为什么不自动登录**：见下一节——网页登录强制验证码，脚本过不去。

## 3.1 怎么登录（用户操作）

**端砚没有命令行登录。`buddy login inkstone` 不是登录，是体检**（读桌面端已登录
的凭据、校验网关、打印余量）。真正登录只能在桌面端做：

1. 打开「书生·端砚」客户端（macOS app）
2. 用邮箱+密码或手机号登录，**手动过阿里云验证码**
3. `./buddy login inkstone` —— 确认凭据读到了、网关通、额度查得到
4. `./buddy restart`

第一次登录会生成 `credential_<uuid>.bin`。

### 加账号（多账号）

**再登录一次就多一个账号**，不需要任何配置：

1. 在端砚客户端里退出当前账号
2. 登录另一个账号（同样要手动过验证码）
3. `./buddy restart`

`credentials/` 目录下每个 `credential_<uuid>.bin` 都是一个账号，buddy 全部识别。
额度卡会自动变成分组面板：

```
Inkstone #1 · 账号甲
  TokenPlan 积分  剩 9973 / 10000   [5 小时窗]
  TokenPlan 积分  剩 49972 / 50000  [周额度]
Inkstone #2 · 账号乙
  ...
```

单账号时不加 `Inkstone #N` 前缀——只挂一个号顶个编号是噪音。

⚠ 换号时**不要删旧文件**：删了那个账号就从 buddy 里消失了。

### token 过期

有效期 14 天（`exp - iat == 1209600`）。过期后 `./buddy login inkstone` 会明确
报「登录态已过期」，按上面步骤 1-4 重来一遍即可。

坏掉的账号会被 `load_sessions()` **跳过而不是报错**：一个号过期不该让整个通道
消失，其余账号照常可用。

## 3.2 为什么不能脚本登录（挖到底的结论）

登录链路是：

```
GET  https://sso.openxlab.org.cn/gw/uaa-be/api/v1/cipher/getPubKey
     body {"type":"login","from":"browser"}          → RSA 公钥（SPKI base64）
POST https://sso.openxlab.org.cn/gw/uaa-be/api/v1/login/byAccount
     body {"account":..., "password": RSA(pubkey, account + "||" + password + 时间戳),
           "marketing": false}
     headers: captchaVerifyParam / sceneId / prefix
```

密码是 **RSA PKCS#1 v1.5** 加密的（项目里没有 `cryptography`/`rsa`/`pycryptodome`
任何一个依赖，得自己解 DER + 做填充，`pow(m, e, n)` 就够）。这一步是能做的。

**卡死在验证码**：`captchaVerifyParam` / `sceneId` / `prefix` 三个 header 由阿里云
验证码 SDK 在浏览器里生成，缺了它们接口一律回：

```json
{"msgCode":"A0101","msg":"request parameter validation error"}
```

关键证据：**用错误密码试探返回同一个 `A0101`**——说明参数校验在验证码那步就拦住
了，连密码对不对都还没轮到判断。所以这不是「密码加密方式没试对」，是硬性拦截。

结论：授权只能发生在官方客户端里（与 Loomy 通道同口径）。要程序化地加很多账号，
唯一合规做法是用浏览器自动化打开真实登录页、由人手动过验证码、再抓回 JWT 落盘。

## 4. 模型目录（12 个，实测）

```
GET {base}/local-agent/models?supports_output_resource_limits=true
```

注意是**网关 envelope**（`code`/`data`），不是 OpenAI 的 `{"data":[...]}`。

| id | canonical_id | 上下文 | 输出 | tags |
|---|---|---|---|---|
| Auto | sage-s2.1-flash | 524288 | 131072 | 默认配置 |
| 书生-Agents-A1 | agents-a1 | 262144 | 16384 | 深度检索 |
| 书生-A1.5 | sage-a1.5 | 256000 | 16384 | 工具调用、科学推理 |
| 书生-S2 | intern-s2 | 256000 | 32768 | 科学专精 |
| 书生-Atria-Dawn | atria-dawn | 512000 | 32768 | 长程任务 |
| Qwen3.7-Plus | qwen3.7-plus | 1000000 | 16384 | 工具调用 |
| Qwen3.8-Flash | qwen3.8-flash | 1000000 | 16384 | 多模态 |
| Deepseek-v4.1-Flash-1017 | deepseek-v4.1-flash-1017 | 1000000 | 65536 | 极速推理 |
| GLM-5.2 | glm-5.2 | 1000000 | 32768 | 编程专精、长程任务 |
| GLM-5.3 | glm-5.3 | 1000000 | 131072 | 复杂任务 |
| Kimi-K2.7-Code | kimi-k2.7-code | 262144 | 16384 | 编程专精、长上下文编程 |
| 书生-S2.1-Flash | sage-s2.1-flash | 524288 | 131072 | 科学专精 |

`id` 和 `canonical_id` **两个都能当 model 传**（实测都 200），这里把
`canonical_id` 当别名放进 `/v1/models` 的 `aliases`。

`answer_transport` 有三个取值（`tool_arguments` / `native_terminal_content` /
`strict_eof`），但上游在 SSE 里已经把三种都归一成 `content_delta` 了，所以这个
字段只做展示/排查用，不改变转发行为。

## 5. 推理协议：三段式，只支持流式

```
POST {base}/chat/new                      建会话 -> data.id
POST {base}/chat/{id}/local-turns         注册 turn（每次推理一个）
POST {base}/local-agent/messages          发推理（**只支持 SSE**）
```

### 请求体是严格 schema

少一个字段就 422，而且**只报第一个缺的**——所以下面这份字段表是逐轮试出来的：

```json
{"protocol_version":"2.0",        // 必填，字面量
 "chat_id":<整数>,               // 必填
 "turn_id":"<uuid4>",             // 必填，**小写规范 UUID**
 "request_id":"<uuid4>",          // 必填
 "inference_kind":"turn",         // 必填，turn | detached
 "model":"书生-S2.1-Flash",       // 必填
 "thinking":{"enabled":false},    // 必填，**对象**
 "system":["你是一个助手"],        // 必填，**字符串数组**
 "tools":[],                      // 必填，空数组也要给
 "tool_choice":{"type":"auto"},   // 必填，**对象**
 "metadata":{"locale":"zh",       // 必填；只能 zh 或 en（**不是 zh-CN**）
             "client_version":"0.2.13"},  // 必填
 "messages":[{"role":"user",
              "content":[{"type":"text","text":"hi"}]}]}
```

几个反直觉的点，都是实测撞出来的：

| 给错了会怎样 | 正确写法 |
|---|---|
| `thinking: false` → `thinking must be an object` | `{"enabled":false}` |
| `thinking:{"type":"disabled"}` → 缺字段 | `{"enabled":false}` |
| `system:[{"type":"text",...}]` → `invalid JSON request` | `["纯字符串"]` |
| `metadata.locale:"zh-CN"` → `must be zh or en` | `"zh"` |
| `tool_choice:"auto"` → `must be an object` | `{"type":"auto"}` |
| `messages[].content:"hi"` → `must be an array` | `[{"type":"text","text":"hi"}]` |
| `turn_id:"t1"` → `must be a lowercase canonical UUID` | `str(uuid.uuid4())` |
| `tool_result.content:[块数组]` → `invalid JSON request` | `content:"字符串"` + `is_error:false` |

注意 `system` 给错时的报错是 **`invalid JSON request`**，和「字段缺失」完全
不同——形状错了会被误导成「我的 JSON 拼坏了」，这个最费时间。

### 只支持流式

```
Accept: application/json   -> 406 SSE_ACCEPT_REQUIRED
Accept: text/event-stream  -> 200
```

所以非流式请求也在内部走流式、聚合完再返回（`aggregate_stream`）。

### SSE 事件

```
{"type":"message_start","response_id":"resp_...","model":"..."}
{"type":"thinking_delta","text":"..."}          # 思考链，可能没有
{"type":"content_delta","text":"..."}           # 正文
{"type":"tool_use_start","id":"call_...","name":"get_weather"}
{"type":"tool_input_delta","id":"call_...","partial_json":"{\"city\":"}
{"type":"tool_use_end","id":"call_..."}
{"type":"usage","usage":{"input_tokens":161,"output_tokens":50}}
{"type":"message_end","stop_reason":"end_turn"|"tool_use"}
```

映射：`thinking_delta` → `delta.reasoning_content`，`content_delta` →
`delta.content`，`message_end` → `finish_reason` + `usage`。

### 会话复用

`chat_id` 可以复用（实测同一 chat 连发 3 个 turn 都正常），但每次推理都要新
注册一个 turn。实现里按「一个 chat 用 4 次」池化——端砚的会话列表**用户可见**，
不能每个请求都 `/chat/new` 一次。

## 6. 计费：Token Plan 双窗口

```
GET {billing}/credits/balance
```

```json
{"code":0,"data":{
  "available_credits":"9999.851",        // 字符串！不是数字
  "usage_windows":{
    "5h":{"enabled":true,"limit_credits":"10000.000","used_credits":"0.149",
          "remaining_credits":"9999.851","next_recover_at":"2026-11-29 07:36:34"},
    "7d":{"enabled":true,"limit_credits":"50000.000","used_credits":"0.149",
          "remaining_credits":"49999.851","next_recover_at":"2026-12-06 02:36:34"}},
  "calculated_at":"2026-11-29 03:06:17"}}
```

两个窗口是**并存的约束**（5 小时滚动窗 + 7 天窗），不是「套餐 + 每日」那种
相加关系——所以额度卡**不能设 `sum_items`**，否则界面会把两个窗口的剩余量加
起来显示成一个根本不存在的总额。

时间字段是无时区标记的北京时间字符串，按 `+08:00` 解析；解析不出来就给
`None`（不显示倒计时），不要退回当前时间——那会显示「0 秒后重置」这种假倒计时。

这两个时间是 `reset_ts`（周期回满），**不是** `expire_ts`（权益作废）。混用会
让到期横幅误报「5 小时后到期」。

## 7. 没有每日签到，但有月度发放卡

端砚**没有每日点击签到**。免费额度是**月度自动发放**（实测每月自动进 10000
积分）：

```
GET  {billing}/users/free-grant-status -> {"has_received":true,
        "pkg_id":"pkg_free_monthly_base","received_at":"2026-11-29 02:36:34"}
POST {billing}/users/free-grant        -> 同上，但这是**真领取动作**
```

早先这里写的是 `supports_checkin = False`（整个通道从签到页消失），后来发现
「这个月的免费包到了没」仍是用户关心的，于是按签到的形状上报：

- `supports_checkin = True`
- `done_today` = 本月是否已到账，`period: "monthly"`
- 查询用 **GET** `free-grant-status`。**不要**用 POST `free-grant` —— 后者是真领取
  动作，签到页每 30 秒轮询一次状态时不该触发它。

## 8. 积分流水（明细）

```
GET {billing}/credits/transactions?start_date=YYYY-MM-DD&end_date=...&income_expense_type=all&page=1&page_size=30
```

⚠ **`start_date` / `end_date` 都必填，缺一个回 400 而不是 404**：

```json
{"msg":"field \"start_date\" is not set"}
```

这个坑值得记：按路径猜一圈（`/credits/records`、`/credits/usage`、
`/credits/ledger`、`/credits/history` … 全 404）后很容易得出「端砚没有流水接口」
的结论——而真正的接口存在，只是不带参数时报的是 400。**404 和 400 要分开看。**

返回每笔：

```json
{"occurred_at":"2026-11-29","income_expense_type":"consume",
 "income_expense_type_name":"消费","consume_channel_name":"对话消费",
 "credit_delta":"-0.217","model":"glm-5.3-3rd",
 "remark":"TokenPlan模型调用-GLM-5.3-3rd","request_count":4}
```

`credit_delta` 是**带符号字符串**（消费为负）。`request_count` 很关键：一笔可能是
**按天汇总**（实测 `request_count=23` 配 `credit_delta=-0.023`），所以「一笔 = 一次
调用」只在 `request_count <= 1` 时成立，不能拿笔均消耗当单次单价。

**单次请求的实时积分拿不到**：抓过原始 SSE，事件只有
`message_start` / `thinking_delta` / `content_delta` / `usage{input_tokens,
output_tokens}` / `message_end`，没有任何计费字段。

## 9. 实现取舍

| 决策 | 原因 |
|---|---|
| 只支持 macOS 解密 | 端砚只发了 macOS 版；Linux 是 libsecret、Windows 是 DPAPI，各一套算法，现在做没有意义 |
| 不做自动登录 | 见 3.2：网页登录强制阿里云验证码，脚本必然被 `A0101` 拦下 |
| 非流式内部走流式 | 上游 406 拒绝 json Accept，没有别的路 |
| `canonical_id` 当别名 | `sage-s2.1-flash` 和 `书生-S2.1-Flash` 是同一个模型的两个名字，两种写法都该能用 |
| 图片块直接丢弃 | 端砚 content 块**不支持** image（各种字段名都 422），且 12 个模型全是 `supports_attachments=false` |
| 不设 `sum_items` | 5h/7d 是并存约束，不是相加关系 |
| 时钟按 +08:00 | 上游给的是无时区北京时间 |

## 10. 验证方式

```bash
# 1. 登录态 + 目录 + 额度
PYTHONPATH=src .venv/bin/python -c "
from buddy_proxy.auth.login import _login_inkstone
raise SystemExit(_login_inkstone())"

# 2. 起一个只开 inkstone 的实例
PYTHONPATH=src .venv/bin/python -m buddy_proxy \
  --port 8792 --inkstone --default-provider inkstone

# 3. 三种协议
curl -s localhost:8792/v1/chat/completions -d '{"model":"inkstone/书生-S2.1-Flash",
  "messages":[{"role":"user","content":"只回复两个字：你好"}]}'
curl -sN localhost:8792/v1/chat/completions -d '{"model":"书生-S2.1-Flash",
  "stream":true,"messages":[{"role":"user","content":"数到二"}]}'
curl -sN localhost:8792/v1/messages -H "anthropic-version: 2023-06-01" \
  -d '{"model":"inkstone/书生-S2.1-Flash","max_tokens":100,"stream":true,
       "messages":[{"role":"user","content":"说 hi"}]}'

# 4. 工具调用
curl -s localhost:8792/v1/chat/completions -d '{"model":"inkstone/GLM-5.3",
  "messages":[{"role":"user","content":"北京天气？用工具查"}],
  "tools":[{"type":"function","function":{"name":"get_weather",
    "parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}'
# 期望 finish_reason=tool_calls，arguments={"city": "北京"}
```

实测 2026-11-29 全部通过：非流式（system 生效）、流式（含 usage + `[DONE]`）、
Anthropic（`message_start` → `content_block_*` → `message_delta` → `message_stop`）、
工具调用（`finish_reason=tool_calls`）、额度卡（5h/7d 双窗口）、`buddy login
inkstone` 列出账号、积分明细（`credits/transactions`）。

## 11. 排障

| 现象 | 原因 | 怎么办 |
|---|---|---|
| `[Inkstone] Enabled 但**没有登录态**` | `credentials/` 下没有可用文件 | 按 3.1 在桌面端登录 |
| 「登录态已过期」 | token 14 天到期 | 按 3.1 重登一次（重复步骤即可） |
| 「取不到 safeStorage 口令」 | 钥匙串条目 `书生·端砚 Safe Storage` 缺失/被拒 | 在端砚里重新登录一次会重建它；或在系统弹窗里允许 `security` 访问 |
| 「登录态解密失败」 | 口令轮换了 | 同上，重登重建钥匙串条目 |
| 额度卡只有 1 个号 | 只登了 1 个号，或旧文件被删 | 换号登一次；**别删** `credential_*.bin` |
| 某账号显示「额度查询失败」 | 该号 token 过期 | 其余账号照常可用；重登该号即可 |
| `messages` 回 422 | 请求体不是严格 schema | 见第 5 节：`thinking` 是对象、`system` 是字符串数组 |
| 回 406 `SSE_ACCEPT_REQUIRED` | 用 json Accept 打推理 | 上游只支持 SSE，见 5 节「只支持流式」 |

调试用两个环境变量：

```bash
# 指向别的用户数据目录（比如多份端砚配置并存时）
export INKSTONE_USER_DATA_DIR=/path/to/inkstone-desktop

# 直接给明文凭据 JSON（排查解密问题时绕过 safeStorage）
export INKSTONE_CREDENTIAL_JSON='{"credential":{"token":"...","user":{"ssoUid":"1"}}}'
```
