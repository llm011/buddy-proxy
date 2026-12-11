# CodeArts（华为云 CodeArts Agent）

<img src="../assets/logos/codearts.svg" width="56" align="right" alt="CodeArts" />

华为云 CodeArts Agent 的多账号通道。**上游只提供加密 SSE**，所以本通道自己实现了一整套传输层：APIG SDK-HMAC-SHA256 签名 + P-256 ECDH 密钥协商 + SM4-GCM 逐帧加解密。

多账号 failover、积分额度、每日签到齐全。

---

## 快速上手

```bash
buddy login codearts          # 从桌面端导入登录态，或走浏览器 OAuth
buddy start --codearts
```

两条登录路径：**从 CodeArts Agent 桌面端导入**（读 Safe Storage）或**浏览器 OAuth PKCE + DPoP**。

---

## 特色一：传输层是自己实现的加密栈

```
① 签名：APIG SDK-HMAC-SHA256（Access / Secret / SecurityToken）
② 密钥协商：POST /api/v1/security/key-exchange（P-256 ECDH）
      shared = ECDH(clientPriv, serverPub)  →  key = sha256(shared)[:16]
③ 请求体：SM4-GCM 加密（IV 12B 随机，AAD = "POST|/api/v2/chat/completions|<ts>"）
④ 响应：每个 SSE 块是 iv:tag:ciphertext 三段 base64，AAD = "<keyId>|<序号>"，逐块解密
```

### 为什么 GCM 要自己写

`cryptography` 提供 SM4 分组算法，但**当前版本不提供 GCM 模式**。所以 GHASH 与 CTR 按 NIST SP 800-38D 实现，密码学分组运算仍交给 `cryptography`。

**固定测试向量会与 Node / OpenSSL 的 `sm4-gcm` 交叉校验**，避免自实现悄悄漂移。

### 会话密钥有缓存

`_ensure_key` 在 key 剩余寿命 > 300s 时复用；双检锁（`asyncio.Lock`）保证并发请求只协商一次。

### 上游不加密时原样透传

响应头 `x-encrypt-algo` 不是 `sm4-gcm` 就直接吐原始字节 —— 不假设加密必然发生。

### 签名路径必须补尾斜杠

网关要求**签名路径**补 `/`，实际 URL 不补。少这个斜杠会返回「签名不匹配」—— 从错误信息完全看不出是这个原因。

---

## 特色二：登录是 PKCE + DPoP，且 refresh_token 会轮转

```python
header  = {"typ":"dpop+jwt","alg":"ES256","jwk": 公钥}
payload = {"htu": STS_URL, "htm": "POST", "iat": ..., "jti": 随机}
```

每次令牌请求都带一个现签的 DPoP proof（`jti` 随机）。`_private_from_jwk` 会**回验公私钥是否匹配**，不匹配直接报「请重新登录」。

### STS 续期的一个反直觉行为

实测 **STS 续期响应偶发返回已过期的 `expiration`**，但凭据本身可用。所以：

- 续期后 300 秒内不再轮转（`just_refreshed`）
- `expiration` 快到了才续，且每账号一把锁

否则每次请求都轮转 `refresh_token`，会把有效凭据自己刷掉。

### 桌面端导入走 Safe Storage

从 `~/Library/Application Support/CodeArts Agent/User/globalStorage/state.vscdb` 读 `secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}`，是 **Safe Storage v10** 格式：

```python
key = pbkdf2_hmac("sha1", 钥匙串密码, b"saltysalt", 1003, 16)
AES-CBC(iv = b" " * 16) 解密 → 去 PKCS#7 填充 → JSON
```

数据库用 `file:...?mode=ro` **只读**打开。只支持 macOS，其它平台直接提示改用浏览器 OAuth。

> 这条路会弹一次系统钥匙串授权框（与 qwenpc 通道踩的是同一个坑，详见 [qwenpc.md](qwenpc.md) 的三次试错）。

---

## 特色三：首事件闸门要跳过「只有 role」的空帧

CodeArts 的流开头会先吐一个**只有 `delta.role == "assistant"`、没有内容**的帧。闸门必须把它算作「还没开始」：

```python
_role_only(chunk) = 单 choice 且 delta 只有 role 且没有 finish_reason
                  且 content / reasoning_content / tool_calls 全空
```

闸门期间的帧全部缓冲（`first_events`），定性后用 `_chain_stream` 拼回主流 —— 一帧都不能丢。空流（一个事件都没有）判失败换号。

### 业务错误藏在 200 里

`business_error()` 把上游的业务码映射成 HTTP 语义：

| 码 / 文案 | 映射 |
|---|---|
| `TM.00001041` / 「并发会话」 / 429 | 429 |
| 401 / unauthorized / invalid_token / expired token | 401 |
| quota / 余额不足 / 积分不足 | 429 |
| `InferHub.001001005` / `HDN.` | 400 |

401/403 → 账号冷却（登录态失效）；429 → 额度冷却；5xx → 账号冷却。**签到错误不进冷却**（签到失败不该让聊天账号被摘出去）。

---

## 特色四：上游只有流式，非流式在本地聚合

`build_chat_body` **强制 `stream: true`** —— 上游统一只给 SSE，非流式客户端由 provider 聚合，避免「模型只支持 SSE 时失败」。

`aggregate_chunks` 按 `choices[].delta` 累积 content / reasoning / tool_calls（按 `index` 分槽），`usage` 取最后一个。

### `developer` 角色必须改成 `system`

网关收到 `developer` 会 **HTTP 200 空响应**，而不是明确拒绝 —— 表现是「模型什么都没说」，极难查。

### 不支持的 content 类型直接 400

`build_chat_body` 遇到不认识的 `content[].type` 抛 `ValueError` → 400「未发送请求」，而不是发出去等上游报一个含糊的错。

---

## 特色五：积分是「估算」，不是实扣

上游**不给单次扣费**。`add_estimated_credit` 用上游目录里的单价自己算：

```
estimated = (prompt × input_price + cached × cache_price + completion × output_price) × ratio
```

并把 `credit_derived: true` 与 `credit_basis: "上游目录单价与倍率 × 本次 usage token（估算，非实扣）"` 一起写进 usage —— **明确标注这是估算**。

### 目录里的积分是按时段分的

`current_credit()` 会挑 `status == "0"` 的有效条目；其中有 `time_slot_id == "off_peak"` 时，**北京时间 21:00 ~ 次日 08:00** 用错峰价，其余用默认价。所以同一个模型的倍率在一天内会变。

### 倍率只写在显示名里

`model_to_openai` 把倍率拼进 `name`（如 `GLM-5.3-Flash（1.2x）`），**单独字段也保留**。目录完全来自上游 `builtinModels`（过滤 `enable` + `display_enabled`），未登录时的 `FALLBACK_MODELS` **只用于说明能力，不猜模型 ID**。

---

## 特色六：签到是 campaign 状态机

`GET /v1/ops/delivery?channel=IDE` 拿活动列表，判据是 `_is_checkin`：

```python
type == "USER_LOGIN"  or  extra.triggerEvent == "user.login"
or ("签到" in title and 不含 报名/认证/注册/邀请)
```

领取是两段：

| 状态 | 动作 |
|---|---|
| `ELIGIBLE` 且 `claimable is True` | `POST /v1/ops/claim`（带 `idempotentKey` + `channel: "IDE"`）→ 再 `confirm` |
| `CLAIMED` | 直接 `POST /v1/ops/confirm` |

> `confirm` **只认 `campaignId`**，多带 `channel` 会 `HDN.1000`。

逐账号独立查询、独立领取；单账号失败只影响它自己。`_next_checkin_epoch` 按北京时间算次日零点，若有活动 `endTime` 更早则取那个。

---

## 协议

三协议齐活。OpenAI 原生；Anthropic 走 `AnthropicStreamConverter`；Responses 走 `ResponsesStreamConverter`（都复用仓库共用实现，不维护三套）。非流式统一走 `codebuddy_provider.pipeline.convert_nonstream`。

---

## 延伸

- 源码：`src/buddy_proxy/codearts/`
  - `signer.py` —— APIG SDK-HMAC-SHA256 签名
  - `crypto.py` —— P-256 ECDH + 自实现 SM4-GCM（附与 Node/OpenSSL 的交叉校验向量）
  - `client.py` —— 签名 HTTP、密钥协商、加密 SSE 逐帧解密
  - `login.py` —— OAuth PKCE + DPoP + refresh_token 轮转
  - `credentials.py` —— Safe Storage 导入、0600 存储、STS 续期
  - `catalog.py` —— 动态目录（倍率 / 上下文 / 图片能力 / 分时段积分）
  - `provider.py` —— 首事件闸门 + 多账号 failover + 额度 + 签到
  - `failover.py` —— 冷却（共用 `CooldownTracker`，签到错误不进冷却）
