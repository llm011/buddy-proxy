# Qoder（CN / Global）

<img src="../assets/logos/qoder.svg" width="56" align="right" alt="Qoder" />

阿里 Qoder 的订阅额度转发。**两个通道**：`qoder`（CN）与 `qoderintl`（Global）。

这条通道的特殊性在于**签名是自己从零复刻的** —— 网上能跑的第三方实现都要在运行时加载厂商的 `qoder_auth.wasm`（298 KB），这里不依赖任何厂商二进制。

---

## 快速上手

```bash
buddy login qoder            # CN
buddy login qoderintl        # Global
buddy start --qoder
```

CN 与 Global 的账号**不通用**（连错域 401），请求级 failover 只在同区账号间轮转。

---

## 特色一：COSY 签名纯 Python 复刻

`/algo/**` 面要求 `Authorization: Bearer COSY.<payload>.<sig>` 外加一族 `Cosy-*` 头。

**零新增依赖**：AES 复用 `core.aes_pure`（与 Trae 共用的纯 Python 实现），RSA 用 `pow()` 直接算（e=65537）—— 不需要 `cryptography` / `pycryptodome`。

线缆形态（逐字段实测校准，2026-09）：

### 1. body 编码 `enc = rearrange(sub_b64(plaintext))`

- `b64 = base64(utf-8 body)`（标准字母表、带 `=` 填充）
- `sub_b64`：标准字母表逐位映射到自定义表（`A`→`_`、`B`→`d`…），`=` 映射成 `$`
- `rearrange`：设 `n = len`、`a = n // 3`，把字符串切成 `[0:a] [a:n-a] [n-a:n]` 后重排为 `[n-a:n] + [a:n-a] + [0:a]`

### 2. 身份载荷

随机 16 字节 ASCII key 作为 AES-128-CBC 的 **key 与 iv**（同值），加密身份 JSON 后 base64。

### 3. `Cosy-Key`

那 16 字节 key 用 RSA PKCS#1 v1.5 加密后 base64。

### 4. 签名

```
sig = md5(payload_b64 + cosy_key + ts + enc_body + sig_path)
```

> **`sig_path` 是去掉 `/algo` 前缀的纯路径** —— 带上 `/algo` 或不带 query 都会得到 `403 {"code":"101","message":"Signature invalid"}`。这是最容易踩的坑。

### 5. `Cosy-User` 头必填

缺了同样 403，值为 uid。

签名算法与 `payload` 结构对**全球版与 CN 版通用**，只有域名不同。

### 两个版本号不是一回事（0.6.12 核实）

2026-12-27 对照本机 `/Applications/Qoder CN.app`（`0.6.12`，`build-manifest.json` 的
`productVersion=0.6.12`、`app/package.json` 的 `version=0.6.12`、`~/.qoder-cn/.qoder-app-status.json`
的 `version=0.6.12`）：

| 字段 / 头 | 值 | 说明 |
|---|---|---|
| payload `ideVersion` | `0.6.12` | 桌面端客户端版本。主进程签名时取 `app.getVersion()`；官方 0.6.12 即 `0.6.12`。对应代码常量 `config.IDE_VERSION`，可用 `QODER_IDE_VERSION` 覆盖 |
| payload `cosyVersion` / `Cosy-Version` 头（聊天面 `/algo/**`） | 仍为 `1.1.57` | **CLI 协议版本**（`config.COSY_VERSION`），不是桌面版本号。实测 0.6.12 之后网关仍接受，不能盲目改成 `0.6.12`（会触发版本校验拒绝） |
| 活动面 `/sash/**` 的 `Cosy-Version` 头 | `0.6.12` | 桌面主进程发活动面请求时它等于 `app.getVersion()`（`campaigns.CAMPAIGN_COSY_VERSION = IDE_VERSION`，原先是 `0.4.3`） |

> 桌面端主进程（`electronMain.js`）发带签名的 COSY 请求时 `cosyVersion`、`ideVersion` 都取
> `this.version` = `app.getVersion()`，而内嵌 agent worker（`qoder-worker-runtime.obf.mjs`，SDK
> `1.2.2-hotfix.2`）的 `CLIENT_VERSION` 默认 `1.2.2-hotfix.2`，由主进程用
> `<PREFIX>_CLIENT_VERSION=applicationVersion` 覆盖成 `0.6.12`。本代理走的是 CLI 聊天面
> （`business.product="cli"`），所以聊天面的 `cosyVersion` 保留 CLI 协议版本 `1.1.57`，只把
> `ideVersion` 与活动面 `Cosy-Version` 对齐到 `0.6.12`。

---

## 特色二：出站要带官方客户端的「用量归因信封」

裸 OpenAI body 会被业务路由拒：

```
[FAIL]node:agent_router msg:None flow nodes found
```

必须在 body 明文里补上官方客户端的信封字段（`request_id` / `session_id` / `chat_context` / `model_config` / `business`），带上即正常出字。

入站也要剥一层：SSE 信封是 `data:{"headers":…,"body":"<内层 JSON 字符串>"}`，**内层**才是标准 OpenAI `chat.completion.chunk`。另有 `event:finish` 尾帧（无 body）与**带内错误帧**（HTTP 200 但 body 里是 `{code,message}`）。

---

## 特色三：签到面按机器指纹定向发放

`/sash/**` 活动面与聊天面**完全无关**：

```
GET  {openapi}/sash/api/v1/me/campaigns                      活动列表
GET  {openapi}/sash/api/v1/me/campaigns/{campaignId}/reward  领取结果
POST {openapi}/sash/api/v1/me/campaigns/{campaignId}/claim   领取
```

**不需要 COSY 签名** —— 桌面端由 Electron 主进程直调（日志里 `requestSource: "native_main"`），普通 Bearer 即可。

### 指纹对不上就看不到签到条目

活动**按机器指纹定向发放**（CN 与全球区一致，2026-10-07 实测）。只带静态 `Cosy-MachineId` 时，从未被代理领过的账号返回的列表里**没有** `CLAIM_BENEFIT` 条目 —— 桌面端能看到、我们看不到，界面误报「有活动，暂无可领签到奖励」。

桌面端主进程每次活动请求前调 App 内置的原生二进制生成指纹：

```
{app}/Contents/Resources/umid/runtime-info <environment> --account-stdin
stdin:  {"account": "<uid>"}
stdout: {"machineToken": "...", "machineType": "...", "machineCode": "...", ...}
```

指纹对同一账号**逐次稳定**（实测多次运行同值）。请求头：

| 头 | 来源 |
|---|---|
| `Cosy-MachineToken` / `Cosy-MachineCode` / `Cosy-MachineType` | 指纹三件套 |
| `Cosy-MachineOS` / `Cosy-MachineHostname` | 客户端标识 |
| `Cosy-MachineId` | 静态 machine_id |

找不到二进制（没装桌面端）就回退旧行为：已被代理领过的账号静态指纹也能看到条目（上游已登记该指纹），**新号则看不到**。进程内缓存成功 1h / 失败 1min，与桌面端刷新节奏对齐。

### 每日语义与幂等

活动窗口是「**当日 10:00 → 次日 09:59**」（UTC+8），与界面文案一致。`campaignKey` 逐日递增（`act-20260923-556` → 次日 `-557`），`campaignId` 每天是**全新的 UUID** —— 打卡必须每天重新拉列表，不能缓存跨天。

**领取幂等**：对已领过的活动再 POST 不报错，返回 `{"status":"CLAIMED","replayed":true}`（`claimedAt` 是过去那次的时间）。判定「这次真的领到」必须**同时**满足 `status == CLAIMED` 且 `replayed` 非真 且 `claimedAt` 是当前时刻 —— 只看 HTTP 200 会把重放当成新领取（踩过）。

**判定「可领」不能看顶层 `claimable`**：它同时涵盖 `VIEW_DETAILS` 类活动与窗口未开的情况。真正可领的判据是**逐条**看 `actionType == "CLAIM_BENEFIT"` 且 `claimStatus == "CLAIMABLE"`。

签到按账号**独立**发放 —— 逐号查询并聚合，避免顺位首号没有签到奖励时掩盖后续账号的活动。

---

## 特色四：目录是账号级分桶，取并集

上游目录（`/algo/api/v2/model/list?Encode=1`，需 COSY 签名）按场景分组：`chat` / `assistant` / `inline` / `quest` / `qwork` / `experts` / `qwake` / `app` / `byok_*`。同一模型在多个场景重复出现，按 `key` 去重（取 `chat` 优先）。

目录里的 `key` 是**内部代号**（`qmodel_38max`），`display_name` 才是用户看到的名称（`Qwen3.8-Max`）。两者都接受。

### 逐账号取并集，不是取第一份

目录是**账号级**分桶 —— 受限账号只剩 Qwen 两档，拿 `accounts[0]` 当唯一视角会把全量账号的三方模型从列表里抹掉（线上「qoder 只剩 2 个模型」的根因）。

同区账号共享 Catalog 实例、TTL 缓存会把第二份吞掉，所以逐账号 `force=True` 拉取；单账号失败只收缩并集，不拖垮整体。

### 隐藏 ≠ 停用

两类条目不进列表：旧模型与上游已停用的（`enable=false`）。但**直接点名仍可调用**（透传上游，由上游裁决）。

2026-10-03 实测：上游把三方模型整批 `enable=false`，调用返回 `code 112 + pricingUrl` 的 403（权益门，官方客户端同样不可用）。列表里摆着调不通的模型只会让客户端白白选到它 —— 那是「`/v1/models` 虚报 7 个 403 模型」的教训。

目录字段是唯一可信判据，**不要从 `minimal_version` 等哨兵字段推断** —— 那些在放行的模型上也会出现。上游恢复后字段翻回 true，列表自动带回，不需要改代码。

### 刷新结果会落盘（重启不丢）

管理页「↻ 重新拉取」成功的目录（逐账号并集）会写进状态目录的
`refreshed_models.json`（与 `settings.json` 同级，按 provider id 分桶），进程启动时由
`QoderProvider.restore_snapshot` 灌回 `_union`；所以重启后 ``/v1/models`` 仍是刷新过的
列表，不再回退 `FALLBACK_MODELS`。写前自动备份、只保留最新 2 个备份，详见
[`docs/models_zh.md`](../models_zh.md) 的「「↻ 重新拉取」的结果会落盘」。

2026-12-27 对 Qoder CN 0.6.12 实时目录（16 条）的兜底表同步：新增 `xmodel`
（MiMo-V2.6-Pro，1M/0.1×）、`fast` 档位（Fast，200k/0.6×）；`kmodel` 原地改名为
Kimi-K3.2-Flash（0.1×，从 `HIDDEN_KEYS` 摘掉）、`mmodel_latest`（MiniMax-M4）倍率改为 0.2×。
老配置里的 `kimi-k2.8-preview` 仍解析到 `kmodel`（`LEGACY_MODEL_ALIASES`）。

---

## 特色五：额度展示的两个反直觉点

### `expiresAt` 是作废时刻，不是重置时刻

名字里是 expire 不是 reset —— `expiresAt` 是这套额度**作废**的时刻（实测 2026-10-30）。早先它被当成 `reset_ts` 送给前端，界面上显示成「10-30 重置」，语义说反了，用户以为到期日没被记录。前端按两个字段分别渲染「到期 / 重置」。

### `percentage` 是剩余比例、量纲 0~1

实测 `total=200, used=101, remaining=99` 时上游给 `0.51` —— `remaining/total=0.495` 对得上，而 `used/total=0.505` 对不上。

管理页的进度条要的是**已用**。直接透传会出现两个问题：进度条画反、且 0~1 的比例永远够不到 85 的阈值（红色告警成死代码）。

但 `percentage` 也不总是可信：`userQuota` 实测给过 `percentage: 0.0` 而 `used: 0.0, remaining: 2000.0`（一分没用却说剩余 0%），三者互相矛盾。此时 `used`/`total` 自洽也更直观，**优先用 counted 值**，只有 `total` 为 0 才退回 `percentage`。

### 个人版真实余额在 `addOnQuota`

`userQuota` 在部分账号（个人版）恒为 0，所以取「total 更大的一侧」作为展示口径。

---

## 特色六：报错要补 Anthropic 形状

上游把真正的失败原因放在 `details` 里（JSON 字符串），顶层 `message` 只有一句没用的 `Error in upstream response`。只取 `message` 会让「模型不存在」「参数非法」「渠道校验拦截」全都退化成同一句话，线上只能靠猜 —— 所以把 `details.error.message` 一并挖出来。

**Claude Code 只认 `{"type":"error","error":{...}}`**。收到 `{"detail": ...}` 会把它当**未知可重试错误**，于是对着同一个请求重试到上限（线上表现为 `Retrying in 15s · attempt 7/10`）。所以 502 的错误体要补上 Anthropic 形状，让它能正确识别并停止无谓重试。

---

## 多账号 failover

冷却状态机收敛到 `core.account_failover.CooldownTracker`（antigravity / kimi / trae 共用），本模块保留 qoder 自己的字段口径与 **region 过滤**。

永远从优先级最高的可用账号开始，坏账号靠冷却被临时摘出。冷却只放内存（60s / 5min 级，重启清零的代价只是每账号重探一次）；全账号都冷却时转发直接 429 —— 通道级快速失败。

**错误分两类**：401（token 失效）与 403/429（额度/权益门 —— 2026-10-03 起三方模型被收回就是带内 `code 112` 的 403）。403 既可能是账号级（额度尽、权益收回）也可能是请求级（模型不存在），按 code 与文案粗分：带 112 / pricing 的按账号冷却，其余原样透传。

冷却同时**降低该账号权重**（允许降到 0 以下，后续由指数衰减自然恢复），避免反复失败的账号冷却到期后立刻排回顺位前列。

**10605 排队**：上游明确要求等 `retryAfterSeconds` 再试（实测 2s / 30s 两档），这不是账号故障 —— 原地等完重放首事件闸门，不冷却。等待受**请求级总预算 60s** 约束：跨账号、跨轮次累计，单次等待取 `min(上游秒数, 剩余预算)`，预算打满就**立即放弃**，不再换号空等。对外报 429（`rate_limit_error`，属换档层可重试集），让 model_order 尽早切到下一档 —— 2026-12-15 实测旧逻辑每账号各排 2×60s，累计 TTFT 122s 才成功。换档层打通道冷却前会问 `provider.cooldown_probe(model)`：池里还有健康号时这次排队**不冷却整条通道**，池空仍按老路径冷却。

**不在这一层强制轮询** —— 旧版按 UUID 排序强行轮转，导致未开负载均衡的 `qoderintl` 每隔几轮就把排在最后的 0 额度账号转到第一位。需要按剩余额度均衡或按会话轮转时，统一走上层 `core.load_balance.reorder`。

**会话轮转**：在管理页 qoder 卡片的「会话轮转」开关（`settings.json` 的 `session_rotation`）打开后，同一会话固定同一账号（绑定按 `provider + model + session`，6 小时空闲过期），换会话才轮到下一个号。写缓存的前缀不再因为权重衰减被挪到别的号上。开关关闭时保持按权重顺位（权重随成败漂移）。

---

## 延伸

- 源码：`src/buddy_proxy/qoder/`
  - `cosy.py` —— COSY 签名 + 自定义 body 编码
  - `umid.py` —— 活动面机器指纹
  - `campaigns.py` —— 每日活动权益（`/sash` 面）
  - `catalog.py` —— 模型目录（上游拉取 + 本地兜底 + 别名归一 + 覆盖表）
  - `quota.py` —— 额度展示辅助
  - `errors.py` —— 错误归因与 Anthropic 形状
  - `failover.py` —— 冷却 / 顺位 / region 过滤
