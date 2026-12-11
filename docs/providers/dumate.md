# 百度搭子（DuMate）

<img src="../assets/logos/dumate.svg" width="56" align="right" alt="DuMate" />

直连 DuMate 桌面 App 内置的**本地 OpenAI 兼容代理**，透传给 `dumate-svc.baidu.com` —— **无需任何云端 token**。

前置条件：本机已安装并登录百度搭子（DuMate.app），且 App 正在运行。

---

## 快速上手

```bash
buddy login dumate           # 校验本机 App 登录态
buddy start --dumate
```

---

## 特色一：凭据全从运行中的进程里读

DuMate 启动后拉起一个本地 `dumate-main-server`（Go 二进制），监听 `127.0.0.1:<port>`，对外暴露 `/api/qianfanproxy/v1`。`discovery.py` 找到它并抽出三样东西：监听端口（`--port`）、进程号（用于 `ps eww` 读环境）、本地鉴权 key（`DUMATE_INAPP_KEY`）。

**为什么 key 必须从进程环境读**：`X-Dumate-Inapp-Key` 是 Electron 主进程 `crypto.randomBytes(32)` **每次启动现生成**的（见 DuMate `lib/crypto/inapp-key.js`），通过 env 传给所有子进程。它不落盘、不进配置文件 —— 唯一稳定的取法就是读运行中进程的环境。**key 每次 App 重启都会轮换。**

安全：inapp key 只在本机回环上用，且**只从本机进程读、绝不用来访问外部网络**；读取后只保留在内存，不进日志（打日志时一律脱敏成前 6 位 + 长度）。

---

## 特色二：两套鉴权通道，别混

| 面 | 鉴权 | 用途 |
|---|---|---|
| 转发 | 本地 header `X-Dumate-Inapp-Key` | `POST {base}/api/qianfanproxy/v1/chat/completions` |
| 签到 / 额度 / 流水 | **百度云登录 cookie**（bceConsole） | `https://console.bce.baidu.com/api/dumate/*` |

bceConsole 的 cookie 存在 `~/Library/Application Support/qianfan-desktop-app/auth.json` 的 `accountProfiles[N].encryptedCookies`，是 **AES-256-GCM** 密文：`base64(iv(12) || authTag(16) || ciphertext)`，密钥是同级 `.cookie-key` 的 32 字节。

`cookies.py` 用**纯标准库**实现 AES-256-GCM（不引 `cryptography`）：AES-256 ECB 原语 + GHASH 认证，AEAD 拼接模式按 NIST SP 800-38D。算法与 DuMate `lib/crypto/cookie.js` 一致。

> ⚠ 这套 cookie 是**登录态本身**：能签到、能查额度，等同半个账号。所以解密结果**只在内存用，绝不写日志、绝不落盘**；拼 Cookie 请求头时才序列化，且只发往 `console.bce.baidu.com`。csrftoken 取 `bce-user-info` cookie 的值（与 DuMate `utils/cookie.js: extractCsrfToken` 同一取法）。

---

## 特色三：上游没有模型目录，模型名逐个实测

上游**至今没有任何可用的模型目录接口**：

- `/v1/model/list-all` 个人版没注册
- `/config/providers` 只有静态两条

所以模型名只能逐个实测，用响应头 **`x-dumate-gw-realmodel`** 核对真实路由目标 —— 写错名字时上游可能静默路由到别的模型。

---

## 特色四：额度有两个端点，别用错

| 端点 | 返回 | 用途 |
|---|---|---|
| bceConsole `GET /api/dumate/points/quota_overview` | **数字积分**（`total_points` / `used_points` / `remaining_points` / `is_subscribed` / `packages`） | 数字面板 |
| 本地代理 `GET {base}/api/dumate/points/remaining` | 只有 `{"hasRemainingPoints": bool}` | 未登录时的兜底 |

**下划线版** —— camelCase `quotaOverview` 是另一个端点，怎么调都是 500。

`total_points` 是 subscription 付费主池 + incremental 赠送包的合计。

**签到的 `totalPoints` 是累计签到所得，不是当前余额** —— 余额走 quotaOverview，没有公开接口。签到积分与模型消耗积分是两个独立池。

---

## 特色五：消耗流水必须按天查

`GET /api/dumate/points/records/usage`（bceConsole 通道），query 参数 `page` / `limit` / `startAt` / `endAt`，**秒级时间戳** —— 毫秒会报 500「系统出现错误」，缺 `startAt` 报「参数错误:StartAt」。

### 为什么不能拿宽窗一次拉完

实测（2026-11-01）该端点对宽窗的合计**不含中间的独立日期**，且随窗口长度跳变：

| 窗口 | 返回的合计 |
|---|---|
| 1~10 天 | 完全一样（都只含最近那天 27800.8） |
| 14~25 天 | 都停在同一个更大的数（今天 + 10-19） |
| 30 天 | 把 10-06、10-05 凑回来，却**仍漏掉 10-02** |

总之与逐日相加对不上。**按天单独查**（[当日 0 点, 次日 0 点]）则每一天都是准的（10-05=6966.7、10-06=6417.8…，逐日相加 = 全量 42252.1）。

所以 `billing.py` 按天逐条查，不赌宽窗。一轮扫描共用一个连接、一份登录态，别 30 天各新开一次 TLS、重复解 cookie。

### 口径

这是**账号级真实扣减** —— 用户经本代理转发的、以及直接在 App 里用的都算在内，**不等于「本代理转发了多少」**。dumate 单账号，就是这一个账号。

`get_day_totals` **永不阻塞、永不抛**：命中缓存直接返回，缓存陈旧就在后台线程重扫；上游不可达 / 未登录时返回空 —— 调用方静默跳过，图里 dumate 一栏缺省，而不是错误地画成 0。

### 为什么总览的积分图看不到 dumate

2026-11-01 用户报障：dumate 的 chat 响应 `usage` **只有 token、不带单次积分**（实测），于是逐条指标 `credit` 一直是 `None`、按 provider 聚合恒为 0，图把它整条过滤掉了。账号侧那份真实账单就是为此接的。

---

## 特色六：连续签到天数从上游日期列表算

上游给的是**完整签到日期列表** `signInDays`（实测 27 次 = 27 个日期，跨月也照给），不需要自己攒历史。

**今天还没签时从昨天往前数** —— 否则每天零点一过「连续」就归零，用户刚打开页面看到 0 天会以为漏签了。

`signInDays` 先过 `_normalize_sign_in_days`（去重、升序、剔坏值）：原样透传会把重复日期和脏值一路带到响应里，日历合并按字面串比对，脏值等于**静默少一天**。不为一个脏日期把整条状态打挂。

日期按本地时区解析（与 `signInDays` 的自然日口径一致）。

---

## 协议

转发是流式 / 非流式透传；Anthropic `/v1/messages` 经 `protocols.anthropic_adapter` 转回（与 kimi / qoder 同款）。

`standalone.py` 可以脱离桌面端独立拉起 `dumate-main-server`。

---

## 延伸

- 源码：`src/buddy_proxy/dumate/`
  - `discovery.py` —— 本地主进程发现与凭据抽取
  - `cookies.py` —— bceConsole cookie 解密（纯标准库 AES-256-GCM）
  - `billing.py` —— 按天扫消耗（注释里是完整的宽窗失真实测）
  - `checkin.py` —— 签到 / 额度 / 流水
  - `standalone.py` —— 脱离桌面端独立拉起
