# GLM（智谱 BigModel Coding Plan）

<img src="../assets/logos/zhipu.png" width="56" align="right" alt="GLM" />

智谱 BigModel **Coding Plan** 套餐通道。上游与 [zcode](zcode.md) 完全同源，但**凭据独立** —— 两条 key 对应两个独立购买的套餐。

---

## 快速上手

```bash
echo 'xxxx.yyyy' > ~/.buddy-proxy/glm_api_key   # 0600；或设 GLM_API_KEY
buddy start --glm
```

---

## 特色一：与 zcode 同源，但凭据链刻意分家

上游都是 `https://open.bigmodel.cn/api/anthropic`，所以直接做 `ZcodeProvider` 的子类 —— 转发直通、SSE 泵、错误透传**零复制**，不维护两套。

唯一的差异是凭据来源：

| 通道 | 认什么 |
|---|---|
| `zcode` | `ZCODE_API_KEY` → `~/.buddy-proxy/zcode_api_key` → **本机 ZCode CLI 的 `~/.zcode/v2/config.json`** |
| `glm` | **只有** `GLM_API_KEY` → `~/.buddy-proxy/glm_api_key` |

**`glm` 绝不读 `~/.zcode`** —— 两渠道 key 各自独立计费套餐，串了会把 A 套餐的用量算到 B 头上，额度卡也对不上。

为了做到这点，`glm` 绕开了父类 `__init__` 的三级凭据链。

---

## 特色二：为什么值得独立成一个渠道

两条 key 对应**两个独立购买的套餐**：额度、有效期、可用模型都可能不同。分开之后：

- 管理页各一张额度卡
- 路由上 `glm/<模型>` 前缀可显式指定
- 一边欠费不影响另一边

---

## 特色三：套餐权限 ≠ 端点模型表

2026-10-06 实测 lite 档：

| 模型 | 结果 |
|---|---|
| `glm-5.3` | 200 |
| `glm-5.3-flash` | 200 |
| `glm-5-turbo` | 200 |
| `glm-5.3-flashx` | `429 code 1311`「当前订阅套餐暂未开放 GLM-5.3-FlashX 权限」 |

模型表**保留 flashx 作预备接入** —— 换了更高档套餐就能用，不该把目录删掉。

（同一个现象在 zcode 通道也实测过，见 [zcode.md](zcode.md)。）

---

## 延伸

- 源码：`src/buddy_proxy/providers/glm.py`
- 相关：[zcode.md](zcode.md) / [zcode-start.md](zcode-start.md) —— 同一家上游的三条独立套餐线
