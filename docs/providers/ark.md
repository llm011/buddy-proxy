# 火山方舟（Ark）

<img src="../assets/logos/ark.png" width="56" align="right" alt="火山方舟" />

火山方舟的**自定义推理接入点**通道。两个端点同时可用（`/responses` 与 `/chat/completions`），默认走 Responses —— 因为它的 usage 明细更全。

---

## 快速上手

```bash
# 1. 写 key（0600，首行裸 key 或 ARK_API_KEY=xxx）
echo 'sk-xxxx' > ~/.buddy-proxy/ark_api_key

# 2. 写接入点映射
cat > ~/.buddy-proxy/ark.json <<'JSON'
{
  "base_url": "https://ark.cn-beijing.volces.com/api/v3",
  "models": [
    {"id": "doubao-pro", "endpoint": "ep-2026xxxx", "name": "豆包 Pro"}
  ]
}
JSON

buddy start --ark
```

`ARK_API_KEY` 环境变量优先于文件。

---

## 特色一：模型名与 key 一律不进代码

方舟按**自定义推理接入点**（`ep-...`）计费，接入点 id 是账号私有资源。裸模型名会被直接拒绝：

```json
{"error":{"code":"InvalidEndpointOrModel.ModelIDAccessDisabled",
          "message":"Accessing the model via Model ID is not allowed for your account. Please use a custom endpoint ID instead."}}
```

所以**代码里没有任何默认模型表** —— 模型表完全来自本地 `ark.json`。对外名（`id`）与接入点（`endpoint`）的映射由你自己写。

`parse_models` 对无效条目**逐个跳过而非整体失败**：一条写错不该让其它可用模型一起消失。以下都算无效：`id` 缺失 / 非字符串 / 重复、`endpoint` 与 `model` 都缺（`model` 是 `endpoint` 的等价写法）。

`ark.json` 存在时会被 `_harden_config_permissions()` 收成 0600。文件缺失或 JSON 损坏时模型表为空**而不抛** —— 与 `codex/catalog` 同口径。

---

## 特色二：双端点 + 只在一种情况下降级

`ARK_UPSTREAM_PROTOCOL` 可取 `auto`（默认）/ `responses` / `chat`。

**强制指定时不做降级** —— 把配置写死的人通常是在绕某个上游缺陷，悄悄换协议会让「为什么我的参数没生效」变成悬案。

`auto` 下的 `_pick_upstream` **只对「404 + `InvalidEndpointOrModel*`」降级**：

| 状态码 | 含义 | 降级？ |
|---|---|---|
| 404 + `InvalidEndpointOrModel*` | 账号这个端点没开 | ✅ 换 chat |
| 400 / 401 / 403 / 429 | 请求本身有问题 / 账号或额度问题 | ❌ |

理由：400/401/403/429 换 chat 端点只是把同一个错误再犯一遍，还会把真错误洗成另一种形状。**探测失败不改变协议选择** —— 让正式请求去报准确错误。

降级成功后 `_responses_unsupported = True`，本进程后续直接走 chat，不再每次探测。

### 为什么默认 Responses

`response.completed.response.usage` 带 `cached_tokens` / `reasoning_tokens` 明细；reasoning summary 是**独立事件**，折叠回 chat 后信息更全。

---

## 特色三：错误体必须先读完再关

```python
body = await resp.aread()   # 必须先读
await resp.aclose()
```

`aclose()` 会丢弃未读 body —— 之后拿到的就是空错误体，429 配额 / 401 key 无效都会变成「上游没给原因」。zcode 通道踩过这个坑。

---

## 特色四：超时按推理模型调

```python
_TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=15.0)
_AGGREGATE_DEADLINE_S = 600.0
```

推理模型首 token 可能很慢，reasoning summary 之前会有数秒静默 —— read 超时给到 300s。

---

## 特色五：Anthropic 非流式必须本地聚合

`/v1/messages` 非流式要的是**一整个 message JSON**。直接把上游 SSE 流转给客户端，只会拿到一串事件 —— 实测 Claude Code 直接报 JSON 解析失败。

所以 anthropic 非流式走本地聚合，流式才走转换。

---

## 延伸

- 源码：`src/buddy_proxy/providers/ark.py`
- 相关：[deepseek.md](deepseek.md) —— 同为「扁平模块 + 直通」形态
