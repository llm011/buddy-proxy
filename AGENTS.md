# AGENTS.md

给在本仓库工作的 AI agent（以及人）的约定。**动手前先读这一页**——这里记的
都是踩过坑之后定下来的规矩，不是风格偏好。

---

## 工作流：改动一律走 PR

**不允许直接提交到 `main`**。流程固定：

```bash
git checkout -b <type>/<简短主题>    # feat/ fix/ refactor/ docs/
# ... 改代码 ...
.venv/bin/python -m pytest tests/ -q     # 必须全绿
.venv/bin/python -m ruff check src tests # 必须干净
git commit -m "<type>(<scope>): <一句话>"
git push -u origin <分支>
gh pr create --base main
gh pr checks <PR号> --watch              # 等 4 个 job 全绿
gh pr merge <PR号> --squash --delete-branch
git checkout main && git pull --ff-only
./buddy restart                          # 让改动生效
```

commit body 写**中文**，说清「为什么改」和「踩过什么坑」，不是复述 diff。

### 合码要走 `dev-pr` 技能

用户说「/dev-pr」「走一下 review 合码流程」「review 完合并」「照流程合了」，
或问「这点小改动要不要开 PR」时，**加载 `dev-pr` 技能并照它执行**，不要自己
临场发挥。技能装在 `~/.agents/skills/dev-pr/`（`~/.claude/skills/dev-pr` 是
指向它的软链接，Claude 与 DSH 共用同一份）。

它比本文件更细的地方，**以技能为准**：

- 阶段 -1 的小改动直推阈值（≤2 文件且 diff ≤50 行）；
- 阶段 3 **认真 review**：每条发现都要回源码核实、能构造失败场景，只留 1–3 条；
- 阶段 4 把发现发成 **inline PR 评论**（`ethanlyn011` 身份），不许只写在对话里；
- 阶段 6 切回 `jsongo` 身份回复并 **resolve 线程**；
- 阶段 7 `gh pr merge --squash` **不要加 `--delete-branch`**（主仓库占着 main 时
  会 `fatal: 'main' is already checked out`，合并成功但命令报错，容易误判）；
- `git branch -d` 在 squash 后必然失败，用 `-D`，这是预期不是异常。

**踩过的坑**：这个仓库里 `dev-pr` 曾经只在 `~/.claude/skills/`，DSH 读不到，
于是「合码」被简化成「提 PR + 等 CI + squash merge」——**跳过了阶段 3/4 的
review**。如果手上只有「改完了要不要合」的念头，先回来确认这个技能在不在。

---

## 改动范围：超过 1 个文件就开 worktree

**预判一次改动会碰到 2 个及以上文件时，在 git worktree 里做，不要直接动主工作区。**

```bash
git worktree add ../buddy-proxy-<主题> -b <type>/<主题>
cd ../buddy-proxy-<主题>
# 改完、测完、提 PR、合并
cd ../buddy-proxy && git worktree remove ../buddy-proxy-<主题>
```

**为什么**：主工作区经常同时有别人的未提交改动（这个仓库尤其常见——测一个通道
时顺手改了另一个）。直接在主工作区改，`git add` 很容易把别人的半成品带进自己
的 commit，或者 `git stash` 把别人正在测的东西收走。worktree 是你的独立沙箱，
两个人的改动互不干扰。

**例外**（不用开 worktree）：

- 只改 **1 个文件**；
- 纯文档 / 注释 / 文案（`*.md`、docstring、注释）；
- 配置文件（`pyproject.toml`、`.github/workflows/*.yml`、`models_config.json` 等）。

**判断标准是「预判」**：动手前看一眼就知道要碰几个文件。改到一半发现要扩到第
2 个文件？**就地开 worktree 重来**，别硬着头皮在主工作区继续——已经改了的那点
东西用 `git stash push -- <具体文件>` 挑出来带走。

---

## 提交前：别把别人的改动带进来

`git add -A` **不要用**。这个仓库的工作区经常有别人的在途改动。一律显式列出
自己的文件：

```bash
git add src/buddy_proxy/kiro/provider.py tests/test_kiro_provider.py
git status --short          # 确认暂存区里只有自己的文件
```

同理 `git stash` 也别裸用——`git stash push -u -m "xxx wip (not mine)"` 明确
说明这是别人的东西时，恢复回来才知道该还原给谁。

---

## 测试

```bash
.venv/bin/python -m pytest tests/ -q          # 全量（~2700 条，80 秒左右）
.venv/bin/python -m pytest tests/test_xxx.py -q  # 单文件，改的时候反复跑
.venv/bin/python -m ruff check src tests
```

**新通道 / 新功能必须带测试**，而且要想清楚「哪个断言能在实现退化时立刻失败」。

反面教材（真的发生过）：kiro 通道第一版写了 49 条测试，**全是单轮对话**。
结果 `history` 压根没发给上游，模型完全失忆——用户聊两句就发现了，49 条测试
一条都没拦住。后来补的 `test_messages_to_conversation_returns_history` 直接锁
函数签名，改回旧形状当场红。

---

## 接入新 provider 的检查清单

按 `src/buddy_proxy/kiro/` 或 `src/buddy_proxy/antigravity/` 的结构抄，别从零
发明。**这七项少一项就是半成品**：

1. **单轮能通** —— 最基本的 chat 往返
2. **多轮记得上下文** —— `history` 真的进了请求体（**最容易漏**，见上）
3. **工具调用** —— agent 类客户端（dsh / Claude Code / Codex）全靠它；
   `tools` 丢掉的表现是「跑一次就停」，不是报错
4. **流式 + 非流式** —— 两条路都要测
5. **三种协议** —— `openai` / `anthropic` / `responses`（上游没有的要在
   501 里说清楚改走哪条）
6. **token 与积分** —— usage 字段要能被 `metrics_protocol.normalize_usage`
   读到，否则日志的 token/积分列永远是空
7. **认证过期后的行为** —— 刷新失败要给可操作提示（「去 IDE 重新登录」），
   不是裸异常

---

## 注释：只写「为什么」

代码里凡是看起来「可以更简单」的地方，通常都有原因。**把原因写下来**，否则下
一个人会「优化」掉它，然后重新踩一遍坑。

值得写的：

- 上游的反直觉约束（`User-Agent` 必须带 `Kiro/1.4.121`，否则 403 说「订阅不
  支持」；请求体带 `editorState` 回 400）
- 顺序依赖（先 `_demote_developer_role` 再 `_neutralize_leading_system`）
- 标定值从哪来（`_KIRO_SYSTEM_OVERHEAD_TOKENS = 4233` 是四点实测标定的，
  改之前要重跑标定）
- **不要**写「这个函数返回 xxx」——名字和类型标注已经说了

反面教材：kiro 的 `_messages_to_conversation` 原来的 docstring 写着「其余的
按序进 history」，但代码里 **history 根本没返回**。描述了一个不存在的实现，
比没有注释更误导。

---

## 日志与凭据

- 凭据一律 0600，走 `core/account_store`（原子写 + flock），别自己造轮子
- **日志里不许出现 token / secret / cookie**。要区分账号就记 hash 前缀或
  account_id
- 上游错误要落 `upstream_error`（截断 + sha256），别整段 body 打出来

---

## 排查上游问题：禁止绕过网关裸打

**验证 upstream 是否可用，一律走本地网关（`http://127.0.0.1:8787`）。禁止用裸请求
直接打上游域名。**

2026-12-01 踩过：为了确认 antigravity 的 429 是不是代理造成的，我写了个脚本，拿
**真实账号的 access_token**、只带 `Authorization` + `Content-Type` 两个头，直接
POST 到 `daily-cloudcode-pa.googleapis.com`，还为了对比打了两次（直连一次、代理
一次）。后果：

- **指纹全裸**。正常路径必须带 `User-Agent: antigravity/hub/<ver> (...)`、
  `X-Client-Name`、`X-Client-Version`、`x-goog-api-client`（见
  `antigravity/fingerprint.py`）。裸请求的 UA 是 `python-httpx/0.x`，上游一眼就
  看出「这不是 Antigravity 客户端在调用」——**拿着有效凭据却不像客户端，是比
  频次更硬的风控信号**。
- **IP 抖了**。为了对比代理/直连，我把同一批 token 在十几分钟里从两个不同出口
  （Akari / Singtel）各发了一次。同一 token 短时间跨出口出现 = 多地登录特征。
- **429 之后还继续试**。每次 429 都续上 5 分钟冷却，自己把窗口越拖越长。

**正确做法**：

1. 想验上游，就走网关发一次 `POST /v1/chat/completions`——指纹、限流、账号顺位
   都由代码保证，你测的就是用户实际走的路径。
2. 一轮排查**只发一次**。要看日志就去 `logs/buddy-proxy.jsonl` 里翻，不要靠反复
   请求去「确认」。
3. 要对比「直连 vs 代理」，改用**不带凭据**的连通性探测（`curl -x <proxy> -o
   /dev/null https://<host>/`），或临时改 `provider_proxy` 后走网关打一次。
   **绝不要**用真 token 手工拼请求。
4. 看到 429 / 冷却就**停手**。冷却机制已经在跑，继续试只会续期。

---

## UI 改动

静态资源（`web/static/*`）改完**必须重启**才生效，而且浏览器可能还缓存着旧
JS——`web/ui/page.py` 的 `_stamp_assets` 会给 `/ui` 的资源加 `?v=<mtime>`，但
手工打开的旧标签页仍需硬刷新。

改 `index.html` 里的面板顺序时，`tests/test_benefits_panel_order.py` 会拦你：
**新增面板必须同步那个 EXPECTED_ORDER**，否则顺序契约测试红。

**量宽度之前，先确认条目真的会被渲染进那个容器**。踩过：给配额面板的周期
标签定响应式阈值时，对着 `.grid2` 逐像素量出 `.qhead≈494px`，但带 `window`
字段的条目其实渲染在 `.pat-quota-grid > .pat-pkg` 里、桌面下 `.qhead≈511px`
——阈值定成 520，「周额度」四个字在任何桌面视口都显示不出来，而当时 CSS
契约测试全绿（只校验阈值有序、色点绝对定位这类结构约定）。所以量完要在**真实
容器**里量，并且把实测宽度写成测试里的常量（见
`tests/test_quota_window_tag_css.py` 的 `test_desktop_account_card_shows_full_text_not_dot`），
让容器布局一变测试就红，而不是阈值悄悄失效。

---

## 提交前自检清单

- [ ] `pytest tests/ -q` 全绿
- [ ] `ruff check src tests` 干净
- [ ] `git status --short` 的暂存区只有自己的文件
- [ ] 新功能带测试，且测试能在实现退化时失败
- [ ] 反直觉的地方写了「为什么」注释
- [ ] 多轮 + 工具调用都手工验过（如果动了 provider）
- [ ] PR body 说清根因和踩坑，不只是 diff 摘要
