# YunToken（自建聚合网关）

<img src="../assets/logos/yuntoken.svg" width="56" align="right" alt="YunToken" />

**自建 OpenAI 兼容聚合网关**的直通通道 —— 上游是「多账号池 + 负载均衡」，它自己负责账号轮转、配额、故障切换。对本仓库来说就是一个「Bearer key + 模型目录」的普通上游。

与 [deepseek](deepseek.md) 同属**直通型**。

---

## 快速上手

```bash
echo 'sk-xxxx' > ~/.buddy-proxy/yuntoken_api_key      # 0600；或设 YUNTOKEN_API_KEY
cat > ~/.buddy-proxy/yuntoken.json <<'JSON'
{"base_url": "https://your-gateway.example.com"}
JSON
buddy start --yuntoken
```

`YUNTOKEN_BASE_URL` 环境变量优先于 `yuntoken.json`。

---

## 特色一：基址刻意没有硬编码默认值

网关地址与 key 都是**部署方私有信息**，而本仓库是开源的 —— 写死域名等于把某人的基础设施钉进公开代码。

没配基址时 `ensure_auth` 给的是**带具体操作步骤的 401**，而不是拼一个 `http://localhost` 之类的假地址去打（那样只会得到一个更迷惑的连接拒绝）。

---

## 特色二：模型目录完全来自上游

代码里**没有任何默认模型表** —— 目录全靠 `GET /v1/models`。

网关挂哪些模型取决于背后的账号池，编静态表只会在刷新前误导用户。

---

## 特色三：responses 协议不给「语焉不详的 404」

| 协议 | 端点 |
|---|---|
| openai | `/v1/chat/completions` |
| anthropic | `/v1/messages`（上游直接回 Anthropic 原生形状，**含 thinking 块**，直通） |
| responses | **上游没有这个端点**（实测 404） |

responses 直接回 **501**，并给出「换 openai/anthropic 协议」的可操作提示 —— 而不是把 chat 请求打到 `/v1/responses` 换来一个语焉不详的 404。

---

## 特色四：`route_priority = 50`

网关里会出现 `glm-5` / `deepseek-3.2` 这类**公共模型名**，与其它通道的静态表撞车。

约定：**撞车的裸名仍归原本声明它的那家**；要显式走本通道，写 `yuntoken/<模型>`。

理由是安全 —— 加个 `--yuntoken` 不该把既有流量静默改道。

---

## 特色五：超时与 ark / codex 对齐

```python
_TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=15.0)
```

聚合网关后端可能是推理模型，首 token 慢。

---

## 延伸

- 源码：`src/buddy_proxy/providers/yuntoken.py`
- 相关：[deepseek.md](deepseek.md) —— 同为直通型 + `route_priority = 50`
