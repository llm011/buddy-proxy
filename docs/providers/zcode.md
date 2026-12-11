# ZCode（智谱 BigModel / Z.ai）

<img src="../assets/logos/zhipu.png" width="56" align="right" alt="ZCode" />

ZCode 的 Anthropic 兼容端点直通通道。**anthropic 协议零转换**，openai 走同域的 `/coding` 前缀端点。

同一上游另有两条独立套餐线：[glm](glm.md)（独立 key）、[zcode-start](zcode-start.md)（Start Plan），**三者凭据互不串用**。

---

## 快速上手

```bash
buddy login zcode           # 会打印可写入 ~/.buddy-proxy/zcode_api_key 的 key
buddy start --zcode
```

凭据优先级：`ZCODE_API_KEY` → `~/.buddy-proxy/zcode_api_key` → 本机 ZCode CLI `~/.zcode/v2/config.json` 里**已启用**的 `builtin:bigmodel-coding-plan` / `builtin:zai` 的 apiKey（格式 `<apiKey>.<secretKey>`）。

---

## 特色一：openai 端点必须带 `/coding` 前缀

| 协议 | 端点 |
|---|---|
| anthropic | `{base}/v1/messages`（直通，零转换） |
| openai | `https://open.bigmodel.cn/api/coding/paas/v4/chat/completions` |
| responses | 走通用链路 |

**标准 `/api/paas/v4` 是按普通余额计费的** —— Coding Plan 账户打过去会 `429 code=1113`「余额不足或无可用资源包，请充值」。看起来像套餐没钱了，实际是端点用错。

`_openai_base_for(anthropic_base)` 由 anthropic base 推导同域 openai 端点，所以切 `api.z.ai` / `open.bigmodel.cn` 时 openai 端点跟着走：

```
BIGMODEL_ANTHROPIC_BASE = https://open.bigmodel.cn/api/anthropic
ZAI_ANTHROPIC_BASE      = https://api.z.ai/api/anthropic
BIGMODEL_OPENAI_BASE    = https://open.bigmodel.cn/api/coding/paas/v4
ZAI_OPENAI_BASE         = https://api.z.ai/api/coding/paas/v4
```

---

## 特色二：模型出现在 `/models` 列表 ≠ 当前订阅可用

2026-09-19 实测：`glm-5.3-flashx` **在端点模型表里**，但被拒 `429 code 1311`。同一把 key 打 `glm-5.3` / `glm-5.3-flash` / `glm-5-turbo` 全部 200 —— 是套餐授权缺口，不是 key 失效。

排查时别一看 429 就去换 key。

---

## 特色三：API key 只在服务端使用

- 绝不明文进日志
- 状态目录 0700、文件 0600
- `_load_secret_file_impl()` 供 ark / deepseek / glm / yuntoken 复用同一套读取逻辑

---

## 特色四：Coding Plan 额度重置券要**双重凭据**

`zcode_reset.py` 调的是套餐重置券接口，与上面的 API key **完全不同的一套鉴权**：

```http
Authorization: Bearer <zcode_jwt>
X-Bigmodel-Authorization: <oauth:bigmodel:access_token>   ← 直传，不带 Bearer
Bigmodel-Target-Type: PERSONAL
```

**单靠 Coding Plan API Key 无法调用。** 两种类型：`_VALID_RESET_TYPES = ("FIVE_HOUR", "WEEK")`，端点 `https://zcode.z.ai/api/v1/coding-plan/reset`，UA 装成 `ZCode/3.14.3`。

### JWT 读取顺序有讲究

```
ZCODE_JWT_TOKEN
  → ~/.zcode/cli/config.json 的 provider.bigmodel-start-plan.options.apiKey
  → ~/.zcode/v2/credentials.json 的 zcodejwttoken
```

优先取 **CLI 持续刷新的那个**。`v2/credentials.json` 里的旧 token 可能已过期 —— 先读它会拿到一个失效 JWT。

`bigmodel_access_token` 则是 `ZCODE_BIGMODEL_ACCESS_TOKEN` → `~/.zcode/v2/credentials.json` 的 `oauth:bigmodel:access_token`。

---

## 延伸

- 源码：`src/buddy_proxy/providers/zcode.py` / `zcode_reset.py`
- 相关：[glm.md](glm.md) / [zcode-start.md](zcode-start.md)
