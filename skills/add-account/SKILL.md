---
name: add-account
description: 给本机 buddy-proxy 添加上游账号。用户把「手机号/邮箱 + 密码」或一段 access_token JSON 发过来、说「帮我加个账号」「再加两个号」时使用。目前详细覆盖小浣熊（raccoon）；其它通道列了入口，照入口接口做。
---

# 添加账号

用户发来账号信息时，**直接按本文件做，不要先去翻源码**。最常见的是小浣熊，下面写全了。

## 铁律

- **凭据不落任何文件、不进回复、不进日志。** 手机号、密码、token 都只通过环境变量传给一次性的
  Python 进程，用完即走。回复里只报账号序号、名称和是否有冷却，不复述密码和 token。
- **不要手拼请求去打上游**（见 AGENTS.md「排查上游问题」）。导入走仓库自己的函数，
  它会带齐指纹、落盘加密。
- **导入后不要立刻发聊天请求去「验证」新号。** 新号的设备绑定和首次调用本身就是风控敏感点，
  验证只看账号列表即可（见下文）。
- 同一个账号重复导入是安全的：按 JWT 的 `sub` 去重，会就地更新，不会长出重复号。

## 小浣熊（raccoon）

### 用户会发什么

典型输入是这样的（占位符示意，**不是真实值**）：

```
账号：<11 位手机号>
初始密码：<密码>

{
  "access_token": "<xxx.yyy.zzz 形状的 JWT>",
  "office_identity": "personal"
}
```

- 有 `access_token`：用它导入，**同时把手机号和密码一起带上**。带密码后会话到期（约 30 天）
  可自动重新登录续期；不带就只能到期后人工重导。
- 只有手机号和密码、没有 token：走密码登录（见下文「只有密码」）。
- `office_identity` 等其它字段不用管，解析器只取 token。

### 做法（有 token）

用环境变量传值，**不要**把真实值写进命令行参数或脚本文件。多个账号就用 `RC_P1/RC_W1/RC_T1`、
`RC_P2/…` 这样编号：

```bash
RC_P1='<手机号>' RC_W1='<密码>' RC_T1='<access_token>' \
.venv/bin/python - <<'EOF'
import os
from buddy_proxy.raccoon import login as rl

for i in ("1",):  # 多个账号就写 ("1", "2", ...)
    phone = os.environ["RC_P" + i]
    ref = rl.import_session(
        os.environ["RC_T" + i],       # 裸 JWT / {"access_token": ...} / cookie 串都行
        phone=phone,
        password=os.environ["RC_W" + i],
        nickname=phone,
    )
    print("imported", i, "id=", ref.id, "name=", ref.name)  # 不要打印密码和 token
EOF
```

注意：

- 密码里常有 `^ ) & $` 之类的 shell 特殊字符，**必须用单引号**包住；密码本身含单引号时
  改成 `'\''` 拼接。
- 密码至少 8 位（上游要求，见 `raccoon.login.MIN_PASSWORD_LEN`）；太短会在登录时直接报错，
  不会走到上游。
- 导入直接写 `~/.buddy-proxy/raccoon/`（0600，密码 AES 加密落盘），**不需要重启网关**，
  运行中的服务下一次读账号列表就能看到。

### 只有密码、没有 token

走管理接口，由服务端登录并导入（会打一次上游登录请求）：

```bash
curl -sS -X POST http://127.0.0.1:8787/ui/api/raccoon/accounts/import \
  -H 'Content-Type: application/json' \
  -d "$(RC_P='<手机号>' RC_W='<密码>' .venv/bin/python -c \
'import json,os; print(json.dumps({"phone": os.environ["RC_P"], "password": os.environ["RC_W"]}))')"
```

登录失败会把上游原文抛回来（密码错 / 要验证码），不会写入半条记录。

### 怎么确认加上了

只读账号列表，不碰上游：

```bash
curl -sS http://127.0.0.1:8787/ui/api/raccoon/accounts | .venv/bin/python -c '
import json, sys
d = json.load(sys.stdin)
a = d.get("accounts", d)
print("total", len(a))
for x in a:
    print(x.get("index"), x.get("name"), "auto_renew=", x.get("auto_renew"),
          "cooling=", [c.get("kind") for c in x.get("cooling", [])])
'
```

期望：账号总数加了对应个数、新号 `auto_renew=True`（说明密码已保存）、`cooling` 为空。

### 汇报时说什么

只说：加了几个、序号和名称（名称默认就是手机号）、`auto_renew` 是否开启、新号当前有没有冷却。
**不要**回显密码或 token，也不要说「已验证能调用」——没发过聊天请求，没法这么说。

### 已知坑

- **账号级封禁（200109）**：raccoon 会把「异常调用或非官方客户端访问」的号冷却 4 小时起，
  期间该号不可用。新号被封多半是请求形态问题，不是导入出错。冷却状态在
  `GET /ui/api/raccoon/accounts` 的 `cooling` 里，日志在 `logs/proxy.log` 里搜 `200109`。
- 新号别一次性拿去跑高频 agent 循环；先让它自然被调度。
- 导入没有「验证登录是否成功」的步骤：token 过期或写错，要到第一次真实调用才会暴露
  （会走 `mark_relogin_needed`，有密码则自动重登）。

## 其它通道（入口速查）

都是本机接口，`_ensure_local` 限制只接受回环地址。凭据同样走环境变量，别写进文件。

| 通道 | 入口 | 需要什么 |
|---|---|---|
| raccoon | `POST /ui/api/raccoon/accounts/import` | `session`（token）/ `phone`+`password` / `from_desktop` |
| kimi | `POST /ui/api/kimi/accounts/import` | `{"payload": <kimi cli 导出的 token JSON>}` |
| codex | `POST /ui/api/codex/accounts/import` | `{"payload": <~/.codex/auth.json 或扁平 access/refresh token>}` |
| copilot | `POST /ui/api/copilot/accounts/import`、`/import-gh` | `{"token": "gho_…"}`，或从本机 `gh` 导入 |
| runninghub | `POST /ui/api/runninghub/accounts/import` | `email`+`password`（可选 `api_key`、`label`） |
| codearts | `POST /ui/api/codearts/accounts/import`、`/login` | 读本机桌面端 / 浏览器登录，无需粘贴凭据 |
| inkstone | `POST /ui/api/inkstone/accounts/import`、`/login` | 读本机桌面端 / 浏览器登录，无需粘贴凭据 |

命令行登录入口：`./buddy login <provider>`（provider 列表见 `./proxy.sh` 的帮助）。
浏览器登录类通道需要用户在本机操作，agent 不能代劳。

## 改这份指引时

- 只写流程和占位符。真实手机号、密码、token、邮箱一律不许出现，包括「示例」。
- 接口行为变了（字段名、校验规则）就同步这里，别让下一个 agent 照着过期的做法踩坑。
