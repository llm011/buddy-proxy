# 豆包每日签到故障排查记录

> **2026-12-27 追加**：旧领取接口 `/alice/ug/campaign/landing/checkin` 已废 ——
> 主 App 原生「立即签到」按钮自己发的就是它，返回 `code=710010702 系统错误`，
> 页面弹「签到失败，请稍后重试」。新领取接口是
> `POST /alice/ug/campaign/item/reward/claim/`（body 用 `campaign_item_code`，
> 不是 `campaign_code`）；`v3/detail/` 纯 HTTP 可通。签到改为**纯 HTTP 优先 +
> CDP 按钮兜底**，并支持**多账号**（`multi_sids`）。详见下文「2026-12-27 纯 HTTP
> 通道」一节。

> 最新结论：2026-11-28 已确认主 App 聊天页的原生「立即签到」按钮可以成功领取。
> 代理修复改为点击该按钮，不再从同源 iframe 复刻领取请求。
> 今天已真实签到；新代码的首次自动领取仍需下一个未签到日自然验证。

## 根因与成功证据

此前在同源 iframe `https://www.doubao.com/drive-iframe/drive/home/` 里复刻
`POST /alice/ug/campaign/landing/checkin`。状态查询一直正常，但领取持续返回：

```text
HTTP 200 + code=710010702 + 系统错误
```

2026-11-28 的受控对照实验：

1. 后台已自动失败两次，经生产接口 `POST /ui/api/checkin` 再尝试一次，三次均为
   `710010702`。
2. 领取前 `detail` 显示 `checked_in_today=false`、`total_days=20`、
   `continuous_days=1`、可领 `200`。
3. iframe 中代理复刻请求使用精简的 14 个参数，`pc_version=2.36.11`；当时主 App
   原生请求有 25 个参数，含设备上下文，版本为 `2.38.17`。
4. 对主 App 聊天页 `doubaowork-chat/chat` 的原生按钮执行一次真实 CDP 鼠标点击，
   页面提示「签到成功」，上游返回 `code=0`、`checked_in=true`、
   `idempotent=false`、`reward_amount=200`、`checkin_date=2026-11-28`。
5. 随后的 `detail` 显示 `checked_in=true`、`claimable=false`、`total_days=21`、
   `continuous_days=2`、`last_checkin_date=2026-11-28`。

因此不是账号封禁、上游全局故障或单纯的版本号问题。旧结论所说「豆包自己的前端
也失败」，实际点击的是另一个活动落地页，且曾使用 `aid=497858`，不能代表主 App
的原生领取路径。

## 当前实现约定

代码位于 `src/buddy_proxy/doubao/checkin.py`：

- `CheckinPage(client)` 默认只用于状态查询，继续复用同源 iframe，不切换用户聊天页。
- `claim_checkin()` 使用 `CheckinPage(client, main_app=True)`，只选择 URL 含
  `doubaowork-chat/chat` 的 `page` / `webview` target。
- 找不到主聊天页时明确失败，绝不回退 iframe、活动落地页或新建页面，否则会静默
  回到已知失败的领取方式。
- 原生按钮必须在主聊天页中可见且未禁用；通过 `Input.dispatchMouseEvent` 发送
  移动、按下、松开三个鼠标事件，不使用 `element.click()`，也不由代理直接调用
  `landing/checkin` 或 `landing/report`。
- 点击前后都查询 `detail`。已签到时不点击；点击后只轮询确认，未确认也不重复
  点击，留到下一轮先查状态再决定。
- `_DETAIL_QUERY_JS` 只采用包含 `device_id`、`web_id`、`web_tab_id` 的 App 请求
  参数。代理自己的精简请求同样带 `aid=1044603` 和 `desktop`，只校验这两项会把
  旧参数反复固化。没有完整上下文时使用 UA 中的当前版本作为查询兜底。

## 回归测试

`tests/test_doubao_checkin.py` 覆盖以下关键约束：

- 领取只点一次原生按钮，代理请求列表里只有 `detail`，没有旧领取和埋点请求。
- 有主 App 与 iframe 时只选主 App；只有 iframe 时领取失败且不创建落地页。
- 点击使用真实鼠标事件序列，按钮缺失或坐标非法时不派发事件。
- 已签到或不可领取时不点击；点击后状态未确认时有上限地复查，不重复点击。
- 参数提取检查完整设备字段；缺少官方请求时从 UA 读取实时版本。

2026-11-28 单文件结果：`48 passed`。

## 仍然有效的历史教训

### `idempotent: true` 不是领取成功证据

当天已签到时，旧接口可能返回 `code=0, checked_in=true, idempotent=true`，但它只是
重复提交的空操作。验证首次领取必须确认领取前未签、返回 `idempotent=false`，并看到
`detail` 的已签状态和累计天数真实变化。今天的对照满足这些条件。

### 不要把同时变化的差异当成单独根因

旧实验同时改变了页面上下文、渠道参数和是否先发 `landing/report`，不能据此认定
单独补埋点就能修好。现在由原生按钮触发完整官方链路，不再猜测需要复刻哪些步骤。

### 查询正常不代表领取可用

`v3/detail/` 对精简参数宽容，领取链路则依赖主 App 原生上下文。只测查询、HTTP 200
或页面出现签到请求，都不足以证明领取链路恢复。

## 抓包工具使用注意

`tools/capture_doubao_checkin.py` 保留请求脱敏、真实点击等排查工具，但其 `main()`
默认会执行 `_replay_claim()`，这不是只读操作。今天已经完成签到，不要再用它重放
领取；`--click` 选择的也是旧活动落地页，不能代替主 App 原生入口验证。

凭据和标识符不得明文落盘。`_sanitize_record()` 只保留路径、参数名集合、业务码和
截断响应，Cookie、`msToken`、`a_bogus`、`fp`、`device_id`、`web_id`、`tea_uuid`、
`web_tab_id`、`sessionid` 等值都不能写进文档或日志。

## 2026-12-27：纯 HTTP 通道（CDP 按钮兜底 / 多账号）

### 旧接口已废，新接口纯 HTTP 可通

- `POST /alice/ug/campaign/landing/checkin`（`{"scene": "pc_incentive_task_mvp_v3"}`）
  恒回 `710010702 系统错误`：在 `https://www.doubao.com/pc/agent-explore` 页面用
  真实 CDP 鼠标点击「立即签到」，以及主 App `doubaowork-chat` 的「立即签到」按钮
  都是这条接口，也都**失败**（页面提示「签到失败，请稍后重试」）。
- 新接口 `POST /alice/ug/campaign/item/reward/claim/`，body：
  `{"task_id": "", "campaign_group_code": "pc_incentive_task_mvp_v3", "campaign_item_code": "daily_signin"}`。
  字段名是 `campaign_item_code`（写 `campaign_code` 会报 `710010202`）。外层
  `code: 0` 后看 `data.biz_error.code`：缺省或 `0/4/6` 是成功码；`2` = 当前暂不
  符合领取条件、`3` = 领取结果确认中，请稍后重试。成功与否只看复查
  `detail` 的 `checked_in_today` 翻 `true`。
- `POST /alice/ug/campaign/v3/detail/` 纯 HTTP 可通（`code: 0`），不需要
  `msToken` / `a_bogus`；query 必须是页面那套桌面参数
  （`doubao_device_platform=desktop&aid=1044603&web_platform=desktop…`），缩得
  太干净会回 `710010702`。请求头带 `Cookie`、`Origin`、`Referer`、桌面 UA
  （`SamanthaDoubaoWork/2.42.17`）和 `X-Tt-Passport-Csrf-Token`
  （取 `passport_csrf_token` cookie）。
- 实测当天（2026-12-27）新接口对当前账号反复返回 `biz_error.code = 3`（领取结果
  确认中），`detail` 未变 `true` —— **没确认到账就不算成功**；当天没有可用的
  签到入口，需上游恢复/次日再试。
- 顺带修了 `checkin_claim` 的后台洞：`allow_launch=False` 时，被动状态查询已经证明
  App 在跑且 `claimable=True`，旧代码却落到 `if not allow_launch: return skipped`
  —— 自动巡检永远只跳过、从不领取。现在只有被动查询连不上（App 没开 CDP）才
  skipped；`claimable=True` 就带着 `allow_launch=False` 继续领（纯 HTTP 不需要
  拉起 App）。

### 多账号

- 同 profile 的 `multi_sids` cookie 是 URL 编码的 `uid:sessionid|…`（实测 5 个号）；
  把 `sessionid` / `sessionid_ss` / `sid_tt` 换成目标账号值、其余设备级 cookie
  （`ttwid` / `odin_tt` / `passport_csrf_token` …）沿用。
- 实测：只有当前激活号的 sessionid 能查到活动状态；另一个号 `detail` 返回
  `code=2 campaign not found`（未参加活动），其余 3 个 sessionid 已失效
  （`710012014 账户不存在`）。失败原因逐账号记录，下一轮重试。
- cookie 从现有 CDP 连接的 `Network.getAllCookies` 读取（只读，不新建页面）。

### 代码

- `src/buddy_proxy/doubao/checkin_http.py`：纯 HTTP 通道（`accounts_from_cookies`
  / `fetch_detail` / `claim_reward` / `checkin_account` / `fetch_status` /
  `claim`）。`claim` 失败（拿不到 cookie / 全账号失败）返回 `None`，让
  provider 退回 CDP。
- `src/buddy_proxy/doubao/provider.py`：`checkin_status` / `checkin_claim` 优先
  纯 HTTP；不可用时回落到原先的 CDP 页面查询 + 主 App 按钮。
- `tests/test_doubao_checkin_http.py`：参数构造、响应解析（成功/暂不符合/确认中/
  失败）、主流程与多账号遍历的回归测试。

## 代码位置

- `src/buddy_proxy/doubao/checkin.py`：页面选择、真实点击、状态查询和领取确认（CDP 兜底）。
- `src/buddy_proxy/doubao/checkin_http.py`：纯 HTTP 签到通道（多账号）。
- `src/buddy_proxy/doubao/provider.py`：对外签到接口和错误提示。
- `src/buddy_proxy/web/ui/queries.py`：`POST /ui/api/checkin` 生产入口。
- `src/buddy_proxy/benefits.py`：自动打卡和失败退避。
- `tests/test_doubao_checkin.py`：本模块的 CDP 假页面与回归测试。
- `tests/test_doubao_checkin_http.py`：纯 HTTP 通道的回归测试。
