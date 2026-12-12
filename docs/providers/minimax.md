# MiniMax（官方 API）

MiniMax **官方直连**通道。三协议上游原生支持，**全部直通零转换**。

> 这是**按 Coding Plan 窗口限流**的官方账号，不是免费额度通道。

---

## 快速上手

```bash
echo 'sk-xxxx' > ~/.buddy-proxy/minimax_api_key   # 0600；或设 MINIMAX_API_KEY
buddy start --minimax
```

`MINIMAX_BASE_URL` 可整体覆盖（走自建反代）。默认 `https://api.minimax.cn`。

`buddy login minimax` 不会真登录 —— 官方 key 在控制台人工签发，这条命令只检查本机
凭据并打印「去哪儿领、怎么配」。换 key：<https://platform.minimax.cn/console/keys>
开通 Coding Plan：<https://www.minimax.cn/m-plan>

---

## 特色一：三协议全部原生直通

| 协议 | 上游端点 |
|---|---|
| OpenAI | `{base}/v1/chat/completions` |
| Responses | `{base}/v1/responses` |
| Anthropic | `{base}/anthropic/v1/messages` |

**注意 anthropic 挂在 `/anthropic` 前缀下**，不是 `/v1/messages` —— 2026-12-13 实测确认。
该端点 `Bearer` 与 `x-api-key` 两种认证头都收（都实测 200），本通道统一用 `Bearer`，
混用两种反而容易在反代上踩坑。

零转换意味着：上游回什么形状，客户端就拿到什么形状，不存在「转换丢字段」。

---

## 特色二：模型名带大写，与 CodeBuddy 目录不撞车

官方 id 是 `MiniMax-M4` / `MiniMax-M3.1-Flash` 这种**显示名写法**，而 CodeBuddy 静态表和
trae 目录里的同一模型写作小写连字符 `minimax-m4`。`_is_codebuddy_model` 只按**原样**比对、
不小写化，所以两个名字本来就不撞车。

但用户照着 CodeBuddy 目录敲 `minimax/minimax-m4` 是很自然的误写，官方对它是 400 而不是
自动归一 —— 所以 `MODEL_ALIASES` 替上游兜一层：

| 客户端写的 | 发给上游的 |
|---|---|
| `MiniMax-M4` | `MiniMax-M4` |
| `minimax/MiniMax-M4` | `MiniMax-M4` |
| `minimax-m4`（别名轮） | `MiniMax-M4` |

**别名只在别名轮生效**：`_resolve_auto` 先按 id 精确匹配走一遍全部通道，都没命中才让别名
兜底。小写 `minimax-m4` 是 CodeBuddy 静态表的 id，精确轮里本通道**不认**它，归 CodeBuddy。

---

## 特色三：`route_priority = 50` 是出于安全，不是为了排序

官方 id 与静态表当前不撞车，但本通道仍声明 `route_priority = 50`（低于 CodeBuddy 的 100）
作为保险：万一哪天有人把静态表 id 改成官方写法，裸名也仍归原本声明它的那家。

理由是安全 —— 加个 `--minimax` 就把既有流量**静默改道到计费的官方 API**，属于会花钱的
意外。要显式走官方就写 `minimax/MiniMax-M4`。

---

## 特色四：额度只有百分比，没有绝对分母

官方 Coding Plan 按**滚动窗口**限流：5 小时窗 + 周窗。`GET {base}/v1/coding_plan/remains`
每个窗口报一个「剩余百分比」和一个重置时刻。

**`current_*_total_count` / `current_*_usage_count` 恒为 0**（2026-12-13 实测）——上游不给
绝对用量。所以 `quota()` 每个窗口只给一条 `unit: "percent"` 的条目，`used` / `total` 刻意
留 `None`：

```jsonc
{"items": [
  {"label": "5 小时窗口", "unit": "percent", "percent": 0.0,  "reset_ts": 1797113445},
  {"label": "周窗口",     "unit": "percent", "percent": 11.0, "reset_ts": 1797687861}
]}
```

`percent` 是**已用**占比（本仓库约定，见 `codex.upstream.parse_usage`），上游给的是剩余
占比，所以要翻过来。

两个字段刻意不填：

- **不填 `total`**：没有绝对分母，编一个出来会让「已用 X%」看着像上游真报了数。
- **不填 `expire_ts`**：`*_end_time` 是**周期重置**时刻，填成权益到期会让横幅把「每 5 小时
  重置」误报成「权益快到期」。

`sum_items` 也不置位：5 小时窗与周窗是**同一份额度的两把尺子**，相加会把同一份算两遍。

---

## 特色五：兜底模型表按实测可用性定，不照抄上游目录

上游 `/v1/models` 仍列着 `MiniMax-M2` / `MiniMax-M2.1` 及其 highspeed 变体，但它们打 chat
端点是：

```
404: The model "MiniMax-M2.1" is no longer available. (2069)
```

目录里留着它们，用户选中一个必然失败。所以兜底表只放实测调得通的 7 个 id。

**刷新也守这条线**：点「↻ 重新拉取」或 `context_guard` 按需触发 `refresh_models()` 时，目录取
**本地实测表 ∩ 上游目录**——上游只用来剔除（它不再列的 id 立刻下架），不用来新增。上游新上架、
本地表还没实测过的 id 同样不进目录（既不知道收不收图，也不知道 `max_tokens` 硬上限）；要用它
直接写 `minimax/<id>`，转发不看目录。

### `images` 按实测给，不按家族猜

512px 纯红图让每个模型答颜色名，只有 `MiniMax-M4` 与 `MiniMax-M3.1-Flash` 答对「红色」；
`MiniMax-M3` 与全部 M2.x 的回复是「no image attached」—— 它们**收不到**图。

给它们声明 `images: true` 会让客户端把图发过去、然后收到一句答非所问。

### `max_output` 取自实测的硬上限

超了上游直接 400 `does not support max tokens > N`：

| 模型 | max_output |
|---|---|
| `MiniMax-M4` | 262144 |
| `MiniMax-M3` / `MiniMax-M3.1-Flash` | 524288 |
| `MiniMax-M2.5` / `MiniMax-M2.7`（含 highspeed） | 196608 |

### 刻意不填 `context_window`

输入窗口**没做边界实测**。CodeBuddy 静态表里 `minimax-m4` 写 1M 是那条链路自己的实测，
不代表官方端点。填一个编的数会让 `context_guard` 拿它去截断用户消息；留空时守卫按契约
跳过截断、原样放行。

---

## 延伸

- 源码：`src/buddy_proxy/providers/minimax.py`
- 相关：[deepseek.md](deepseek.md) —— 同样是官方直通 + `route_priority = 50`

## 闲时与桌面签到（macOS，实验性）

[闲时规则](https://platform.minimax.cn/docs/m-plan/off-peak-offer)：北京时间 23:00 至次日 09:00，
仅 MiniMax Code 内订阅语言模型按 0.5 倍扣除。本网关 API 不享受该折扣。签到免费积分有模型限制，奖励以客户端为准。

创建 `~/.buddy-proxy/minimax_code_checkin` 空文件并重启服务，允许服务宿主使用辅助功能和自动化。
在已登录的中文 MiniMax Code 最前窗口打开「每日签到」面板，福利页可手动领取，也随全局自动签到执行。
不启动应用、不切换窗口；未打开面板时无法自动领取。只有看到「今日已签到」才按本机日期记录成功，
同机当天切换账号需到客户端自行签到。删除开关文件并重启可停用。不读取登录凭据，不修改积分付费设置。
