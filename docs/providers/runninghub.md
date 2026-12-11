# RunningHub

<img src="../assets/logos/runninghub.png" width="56" align="right" alt="RunningHub" />

RunningHub AI 的**生图 / 生视频**通道 —— 仓库里唯一一条不做对话的通道。

它同时提供两个入口：OpenAI 兼容的 `chat/completions`（把最后一条 user 消息当 prompt）与管理页的「跑工作流」界面。

---

## 快速上手

```bash
buddy login runninghub --email <邮箱> --password <密码>   # 网页端登录态（花过渡币）
buddy login runninghub --api-key <key>                    # 或 OpenAPI key（花钱包）
buddy start --runninghub
```

---

## 特色一：上游有两套账，只有网页端能花其中一套

这是这条通道存在的全部理由（2026-11-27 实测）：

| 资产 | 谁能花 |
|---|---|
| 过渡币 / RH 金币 / 活动积分 | **只有网页端登录态**（`POST /task/webapp/create` + `Authorization: Bearer`） |
| 钱包余额 / 付费 API 额度 | 只有 OpenAPI（`/task/openapi/ai-app/run`） |

同一个账号：

- `apiType=SHARED` 的 key 走 API 一律 `605 NOT_ENOUGH_BALANCE`
- `NORMAL`（消费级）key 回 `821 免费积分不接受`

**两种 key 都花不了过渡币。** 所以 `websession.py` 做的事和浏览器一模一样：`/uc/abroad/pwdLogin` 拿 JWT（30 天有效），之后每个请求带 `client: WEB` + Bearer —— 不是调 OpenAPI，是调站内接口。

`runner.py`（站内）与 `provider.py`（OpenAPI）因此是两套实现：前者花过渡币、预检**不拦人**（余额够不够让上游说，只负责把原文讲清楚）；后者要 api_key + 钱包余额。

---

## 特色二：每日 30 积分是手动领的

站内「每日赠送 30 积分」需要**手动点**。网页端登录会自动触发（`loginCoinTriggered`），**脚本登录不会**。

新注册的号 `activityPoint=0`、`dailyGift.granted=false`，直接跑应用会 `414 NOT_ENOUGH_POWER_VALUE` —— 不是没币，是**没领当天的积分**。

`dailygift.DailyGiftManager` 与 `benefits.BenefitsManager` 同一套骨架：`tick` 定期跑、按「站点今天是否已领」判断、单号失败退避、手动触发不受退避限制。

**「站点今天」怎么算**：积分在**站点时间 00:00**（= UTC 16:00）清零重置，所以 `site_day_key` 用 UTC 16:00 之后的日期 —— 15:59Z 算前一天，16:00Z 算第二天。清零后 10 分钟内循环就会给每个号领一次。

领取返回**三态**，调用方必须分开处理：

| 返回 | 含义 | 处理 |
|---|---|---|
| `True` | 这次真领到了 | 记今天已完成 |
| `False` | 上游说「今天已领过」 | **也算今天完成** |
| `None` | 网络 / 上游错误，**不知道领没领** | 退避重试，**不能当成已领** |

领积分收口到 manager 一处：`websession.get_balance` 默认 `claim_gift=False` —— 顺手领会让徽标显示「待领取」而积分其实已经领了。

---

## 特色三：封禁是永久态，必须显式标记

封禁不能靠 `last_error` + 冷却挡：冷却到期 `dailygift` 的退避循环还会再撞，把后台变成永久噪音。

`store.mark_banned` 落成独立字段后，**循环 / 提交 / 刷新三条路都在入口就把它过滤掉**。`reason` 存封禁原文（截断），UI 徽标的 tooltip 用。

用户在网页上申诉解封后手动 `clear_ban`（relogin 成功时也自动调）。

---

## 特色四：「账号用完了」不删号，只挪到队尾

上游判定：414 = 活动积分低于预估（门槛，不扣）、605 = 钱包 / 过渡币付不起、821 = 消费级 key 只能花付费积分。

被判后 `move_account_to_end` 把账号挪到最后，下次 submit 自然轮到下一个号。**不做删除** —— 积分每天清零重置，余额刷新够用了就 `clear_account_depleted` 清标记，**但顺序不变**：顺序是用户排的，自动挪过去可以，自动挪回来不行。

耗尽标记必须**显式**恢复，不能被普通余额刷新顺手抹掉：手动刷新与每日领取后的自动刷新都走 `_depleted_recovered`，按导致耗尽的上游错误码判断对应资源是否恢复 —— 否则 605（钱包不够）会被活动积分到账误恢复。

---

## 特色五：上传接口两条路，各有各的脾气

`upload_file` 先走 v2 的 `/openapi/v2/media/upload/binary`，失败再退回老接口 —— 两条路都是实测逼出来的：

- **老接口** `/task/openapi/upload`（apiKey 走表单）对「会员消费 Key」直接 `401 ApiKey verification failed`，而同一个 key 查 `accountStatus` 却是通的
- **v2 接口**在 **.cn 域名**回 `{"code":1,"msg":"API Key不存在"}`，同一个 key 在 **.ai 域名**成功

默认域名是 `.ai` 所以主路径没问题；但谁把 `RUNNINGHUB_BASE_URL` 指到 `.cn`，v2 会坏而老接口可能反而能用。两条都试，只有两条都失败才报错 —— **错误里带两条路各自的原文**，别只报一条。

---

## 特色六：预估价能直接看出扣币还是扣钱

`/api/workflow/webapp-price-estimate` **免费**，不扣任何东西，返回 `totalPrice` / `currency` / `estimatedPoint` / `estimatedTransitionCoin`。

`closed_source_nodes` 从预估的 `nodes[].classType` 里挑出闭源节点 —— 返回非空 = 这个工作流要扣钱包，过渡币跑不了。预估为空列表时返回 `["?"]`（实测闭源应用就是这样），也按「大概率扣钱包」处理。

**提交时扣哪种资产，唯一可靠的来源是被拒那次的错误**（`classify_billing_error`）—— apiCallDemo 不给字段，只有真跑一次被拒才知道。

---

## 特色七：把 ComfyUI 异常翻成人话

之前 UI 只显示 `任务失败: FAILED`，真正的 605 藏在 `taskResultDesc`（一段 JSON 的 ComfyUI 异常）的 `exception_message` 里，用户得自己去翻历史。`parse_task_failure` 把它挖出来。

站内提交要的是**精简版** inputs（只有三项）—— `/task/webapp/create` 报 `803 APIKEY_INVALID_NODE_INFO` 时，多半是多了字段（见 bundle 里的 `Tr()`）。

---

## 特色八：重启后孤儿任务

进程重启后，上一进程留下的 `SUBMITTING` / `RUNNING` 记录没人推进了 —— `reap_orphans` 把它们标成 `INTERRUPTED`。

**站内任务本身不受影响**（可能早就跑完了），只是我们这边丢了跟踪；UI 会提示去站内历史看结果。服务启动时调一次。

后台执行（`execute_task`）**任何一步失败都写进记录**（`status=FAILED` + `error` + `errorCode`），**不抛** —— 后台任务抛出去没人接，只会变成一条 "Task exception was never retrieved" 的日志。

---

## 余额口径

| 字段 | 来源 | 过期 |
|---|---|---|
| `transitionCoins` | `point/summary` | **有效期只在 `coinGainList` 里有** —— `nearestExpireTime` 是**积分**的不是币的（踩过：当成币的过期时间，报了「今天过期」其实是明年） |
| `activityPoints` | 每日赠送积分 | 每日 00:00 站点时间清零 |
| `paidPoints` | 付费积分 | 不过期 |
| `walletBalance` / `apiConsumableBalance` | 钱包 / API 可用余额（USD） | — |
| `freeImageLeft` / `freeVideoLeft` | 站内福利免费次数 | 另算，不扣币不扣分；只在 `include_welfare=True` 时拉 —— submit 前不需要，省一个往返 |

---

## 延伸

- 源码：`src/buddy_proxy/runninghub/`
  - `websession.py` —— 网页端登录态 / 站内接口 / 每日领取（注释里是 2026-11-27 的完整实测）
  - `runner.py` —— 站内运行器（预估 → 提交 → 轮询）
  - `provider.py` —— OpenAPI 兼容出口
  - `dailygift.py` —— 每日积分自动领取
  - `store.py` —— 多账号 / 封禁 / 耗尽 / 任务台账
