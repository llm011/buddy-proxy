"""Qoder 模型目录：从上游拉取 + 本地兜底 + 别名归一。

上游目录（``/algo/api/v2/model/list?Encode=1``，需 COSY 签名）返回按场景
分组的结构：``chat`` / ``assistant`` / ``inline`` / ``quest`` / ``qwork`` /
``experts`` / ``qwake`` / ``app`` / ``byok_*``。同一模型在多个场景里重复
出现，本模块按 ``key`` 去重（取 ``chat`` 优先）。

目录里的 ``key`` 是**内部代号**（如 ``qmodel_38max``），``display_name``
才是用户看到的名称（``Qwen3.8-Max``）。两者都接受：``resolve_key`` 做归一。

上游不可用（未登录/超时）时回落到 ``FALLBACK_MODELS``——里面只放实测确认
可用的条目，避免把不存在的模型报给客户端。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx

from .config import Region
from .cosy import sign
from .credentials import Credential

log = logging.getLogger(__name__)

#: 目录缓存时长（秒）——目录变化很慢，避免每次 /v1/models 都签名请求。
CACHE_TTL_S = 600

#: App 与 CLI 看到的目录并不相同：ct=0 才下发 Fast/Step-5，ct=5 在国际版
#: 仍保留 Cantus/Sonus。两路并集避免为了新活动模型把旧模型从网关抹掉；聊天
#: 签名不受此常量影响，jmodel 已实测在现有 ct=5 聊天链路返回 200。
CATALOG_CLIENT_TYPES = ("0", "5")

#: 场景优先级：上游同一模型在多个场景重复出现，按此顺序取第一个。
#: ``chat`` 是面向对话的主场景；``developer``/``assistant``/``app`` 与之
#: 基本同集，作为兜底（不同账号可见场景略有差异）。
CHAT_SCENES = ("chat", "developer", "assistant", "app")

#: 上游不可用时的兜底目录（全部为实测可用的 key）。
#:
#: 2026-10-03 曾实测三方模型整批被收回（目录 ``enable=false``，调用返回
#: code 112 的 403）；2026-10-05 复测权益已恢复——那是**账号级**分桶而非
#: 全局门：全量账号目录回到 14 条。本表按该全量目录重建
#: （``cmodel``/``smodel`` 目录里彻底消失，不收）；price_factor 按实测持续
#: 修正（2026-11-17 Qwen4-Max 0.4；2026-11-27 Qwen3.8-Max 0.2、
#: Qwen3.8-Flash 0.04，新增 GLM-5.4 0.8 与 Step-5-Preview 0.3）。个别账号仍受限的
#: 情况走 :data:`MODEL_OVERRIDE`（per-account 白名单）处理，兜底表不管。
FALLBACK_MODELS: tuple[dict[str, Any], ...] = (
    # 2026-11-27 用户从客户端「模型倍率」面板截图核对，并与实时目录交叉确认：
    # Qwen3.8-Max 已降为 0.2×；Qwen3.8-Flash 从限时 Free 恢复为 0.04×。
    {"key": "qmodel_38max", "display_name": "Qwen3.8-Max", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.2, "is_free": False, "max_input_tokens": 180000},
    {"key": "qfmodel", "display_name": "Qwen3.8-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.04, "is_free": False, "max_input_tokens": 180000},
    # 2026-11-17 上游目录：``qmodel_latest`` 已改名为 Qwen4-Max（0.4×，1M），
    # 倍率与面板截图一致。
    {"key": "qmodel_latest", "display_name": "Qwen4-Max", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.4, "is_free": False, "max_input_tokens": 1000000},
    # 同批新增的预览档，用户点名不要（太烂）：照常映射成对外 id
    # ``qwen4-max-preview``，再由 ``HIDDEN_KEYS`` 从列表摘掉——这样仍解析得到，
    # 老客户端直接点名调用也不受影响。
    {"key": "qmodel_latest_preview", "display_name": "Qwen4-Max-Preview", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "is_free": False, "max_input_tokens": 1000000},
    {"key": "qmodel", "display_name": "Qwen3.7-Plus", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.04, "max_input_tokens": 1000000},
    {"key": "q37fmodel", "display_name": "Qwen3.7-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "max_input_tokens": 1000000},
    {"key": "dmodel", "display_name": "DeepSeek-V4-Pro", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.5, "max_input_tokens": 1000000},
    # 2026-11-27 面板与实时目录均为 0.1× 且不再标 Free，去掉旧的限免标记。
    {"key": "dfmodel", "display_name": "DeepSeek-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "is_free": False, "max_input_tokens": 1000000},
    {"key": "gmodel_latest", "display_name": "GLM-5.4", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.8, "is_free": False, "max_input_tokens": 180000},
    {"key": "gmodel", "display_name": "GLM-5.3", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.8, "is_free": False, "max_input_tokens": 180000},
    {"key": "gfmodel", "display_name": "GLM-5.3-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "max_input_tokens": 1000000},
    {"key": "gm51model", "display_name": "GLM-5.2", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.6, "max_input_tokens": 180000},
    # 2026-10 目录换代：Kimi 升到 K3.1-Pro（1×），MiniMax 升到 M3.1-Flash
    # （0.1×，只剩这一档）。注意**上游没换 key**——``kmodel_latest`` 与
    # ``mmodel`` 原地改了显示名与倍率，所以这两条只能改值，不能新造 key：
    # 远端目录同样只有这些 key，新造的 key 永远解析不中。
    {"key": "kmodel_latest", "display_name": "Kimi-K3.1-Pro", "is_reasoning": True,
     "is_vl": True, "price_factor": 1.0, "is_free": False, "max_input_tokens": 180000},
    # 2026-12-27 实测（Qoder CN 0.6.12 实时目录）：``kmodel`` 原地改名为
    # Kimi-K3.2-Flash（0.1×、180k、读图）。key 没变，只能改这里；同时把它从
    # HIDDEN_KEYS 摘掉——现在「kimodel」就是这一代，不能再当旧模型藏起来。
    {"key": "kmodel", "display_name": "Kimi-K3.2-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "is_free": False, "max_input_tokens": 180000},
    # 2026-12-01 实测上游目录：``jmodel`` 原地改名为 **Step-5**（去掉 -Preview，
    # 倍率从 0.3× 降到 0.18×，1M 上下文）。**key 没变**，所以只能改这里，不能
    # 新造 key——新 key 永远解析不中（同 kmodel_latest 那批的道理）。
    #
    # 同日实测：``hmodel``（HungerG，0× 活动模型）已从上游目录彻底消失
    # （cn 与 global 两区都查过，18 条里没有它）。**原地删掉**而不是隐藏：
    # 隐藏仍会出现在 /v1/models 的别名解析里，客户端点名就撞到一条上游不认的
    # 记录。hungerg 这个名字现在由 :data:`LEGACY_MODEL_ALIASES` 指向 jmodel，
    # 老配置写 hungerg 仍能调通，但对外只报 step-5。
    {"key": "jmodel", "display_name": "Step-5", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.18, "is_free": False, "max_input_tokens": 1000000},
    {"key": "mmodel", "display_name": "MiniMax-M3.1-Flash", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "max_input_tokens": 180000},
    # 2026-12-04 实测（global 区目录）：M4 是**新 key**，与 mmodel 并存；
    # 0.16×、180k 窗口、读图，与用户面板截图一致。2026-12-27 CN 0.6.12 实时
    # 目录为 0.2×（与 global 略有差异，按 CN 0.6.12 客户端面板口径取 0.2）。
    {"key": "mmodel_latest", "display_name": "MiniMax-M4", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.2, "is_free": False, "max_input_tokens": 180000},
    # 2026-12-27 实测（Qoder CN 0.6.12 实时目录，16 条）：新增的 xmodel 是 Mimo
    # 模型（0.1×、1M 窗口、读图），补进兜底表并在 MODEL_IDS 登记对外 id。
    {"key": "xmodel", "display_name": "MiMo-V2.6-Pro", "is_reasoning": True,
     "is_vl": True, "price_factor": 0.1, "is_free": False, "max_input_tokens": 1000000},
)

#: 档位模型（由平台路由，不绑定具体底层模型）。
#:
#: 实测（2026-09）：上游**只有 `auto` 这一个档位**——9 个场景（chat/developer/
#: assistant/inline/quest/qwork/experts/qwake/app）的目录里都只有 `auto`。
#: 早期版本按客户端 UI 的印象合成过 ultimate/performance/efficient，但上游
#: 不认这三个名字，调用会 502「Unsupported model "performance"」。故只保留
#: `auto`；将来上游若真给出别的档位，会在目录里自然出现，不必在这里补。
#:
#: 2026-10-03 实测：``auto`` 也被上游关了（目录 enable=false，调用同样返回
#: code 112 的 403）。条目保留并标 ``enable=False``：``is_enabled`` 会把它从
#: 对外列表摘掉；点名调用仍原样透传上游（隐藏 ≠ 停用），上游恢复后去掉这个
#: 标记即可。
TIER_MODELS: tuple[dict[str, Any], ...] = (
    {"key": "auto", "display_name": "Auto", "is_reasoning": True, "is_vl": True,
     "price_factor": 0.5, "max_input_tokens": 200000, "enable": False},
    # 2026-12-27 实测（Qoder CN 0.6.12 实时目录）：chat/app/qwake 场景新增了
    # 档位 ``fast``（Fast，0.6×、200k、读图），实测调用能正常出字。
    # ``auto`` 仍是 CodeBuddy 的默认模型名（见 provider.CODEBUDDY_OWNED_IDS），
    # qoder 这边只做别名让开；``fast`` 是 Qoder 独占的档位，正常展示。
    {"key": "fast", "display_name": "Fast", "is_reasoning": True, "is_vl": True,
     "price_factor": 0.6, "max_input_tokens": 200000},
)

#: 旧模型：仅用于兼容调用，**不在模型列表里展示**（列表太长反而找不到要用的）。
#:
#: 判定按**上游 key**——对外 id 与 key 一一对应，用 key 更稳（不会因改名漏掉）。
#: 隐藏 ≠ 停用：客户端直接点名仍可调用，只是 /v1/models 与管理页不列出来。
#: 想恢复展示：把 key 从本集合里删掉即可。
#:
#: 2026-10-03 收缩：三方模型曾因上游 ``enable=false`` 由 :func:`is_enabled` 摘除；
#: 上游恢复后会自动回到列表。这里仅隐藏仍可调用、但已过时的模型。
HIDDEN_KEYS: frozenset[str] = frozenset({
    "qmodel_latest_preview",  # Qwen4-Max-Preview（2026-11-17 新增，用户点名不要）
    "qmodel",                 # Qwen3.7-Plus
    "q37fmodel",              # Qwen3.7-Flash
    "gm51model",              # GLM-5.2
    # 2026-12-27：``kmodel`` 已摘出隐藏——上游原地改名为 Kimi-K3.2-Flash
    # （0.1×、180k），它就是当前一代，不再是 Kimi-K2.8-Preview。
})
#: 注意：``kmodel_latest`` / ``mmodel`` / ``qmodel_latest`` **不能隐藏**——上游
#: 都是原地换显示名（Kimi-K3.1-Pro / MiniMax-M3.1-Flash / 2026-11-17 的
#: Qwen4-Max），这几个 key 就是当前一代；按名字误判成旧模型会把它从列表里
#: 整个删掉（``qmodel_latest`` 此前正是被当成「Qwen3.7-Max」藏起来的）。
#: 注意：``dfmodel``（上游显示名 ``DeepSeek-Flash``，即用户口中的 4.1-Flash）
#: 曾因「名字看着旧但最常用」而不隐藏；2026-10-03 起它被上游停用，由
#: :func:`is_enabled` 摘除。


def is_hidden(entry: dict[str, Any]) -> bool:
    """该条目是否属于「旧模型，不展示」。"""
    return str(entry.get("key") or "").strip() in HIDDEN_KEYS


def is_enabled(entry: dict[str, Any]) -> bool:
    """该条目是否处于上游可用状态（缺字段视为可用——兜底目录不带 enable）。

    2026-10-03 实测：上游把三方模型整批 ``enable=false``，调用返回
    code 112 + pricingUrl 的 403（权益门，官方客户端同样不可用）。目录字段
    就是唯一可信的判据——不要试图从 ``minimal_version`` 等哨兵字段推断，
    那些在放行的模型上也会出现。上游恢复后字段翻回 true，列表自动带回，
    不需要改代码。
    """
    return entry.get("enable") is not False


#: 上游 key -> 对外模型 id（小写真实名）。
#:
#: 上游目录只给 ``key``（内部代号，如 ``qmodel_38max``）与 ``display_name``
#: （``Qwen3.8-Max``）——前者看不懂、后者大小写混杂难记。对外统一用小写真实名，
#: 由本表映射；未登记的新模型回落到 ``display_name`` 的小写形态（见
#: :func:`public_model_id`），因此上游上新模型不必改这里。
#:
#: 冲突说明：其中若干名字（``qwen3.8-max``/``glm-5.3``/``kimi-k3``/…）与
#: CodeBuddy 静态表同名——同一批模型两边都有，裸名调用由 ``forward_chat``
#: 的路由决定归属；要强制走本通道请写 ``qoder/<id>``。
MODEL_IDS: dict[str, str] = {
    # 2026-11-17 上游目录正式收录 Qwen4：``qmodel_latest`` 原地改名为
    # ``Qwen4-Max``（0.4×，1M 上下文）。此前 11-12 我们靠「目录里没有、
    # 点名能调」把 ``qwen4-max`` 塞进 ``LOCAL_EXTRA_MODELS``；现在目录自己
    # 就报，那条本地补充与这里的同名登记随之删掉，改走正常映射。老名字
    # ``qwen4-max`` 仍然解析得到（value 就是上游 key），不用留别名。
    #
    "qmodel_latest": "qwen4-max",
    "qmodel_38max": "qwen3.8-max",
    "qfmodel": "qwen3.8-flash",
    # ``qmodel_latest_preview``（``Qwen4-Max-Preview``）照常映射，但用户点名
    # 说它太烂不要了——由 ``HIDDEN_KEYS`` 从列表摘掉（隐藏 ≠ 停用）。
    "qmodel_latest_preview": "qwen4-max-preview",
    "qmodel": "qwen3.7-plus",
    "q37fmodel": "qwen3.7-flash",
    "dmodel": "deepseek-v4-pro",
    # 上游把 4.1-Flash 这份权重叫 ``DeepSeek-Flash``（不带版本号）；用户按版本
    # 称呼它，故对外 id 用带版本号的名字，和 CodeBuddy 通道的
    # ``deepseek-v4.1-flash`` 对齐，两边叫法一致。
    "dfmodel": "deepseek-v4.1-flash",
    "gmodel_latest": "glm-5.4",
    "gmodel": "glm-5.3",
    "gfmodel": "glm-5.3-flash",
    "gm51model": "glm-5.2",
    "kmodel_latest": "kimi-k3.1-pro",
    # 2026-12-27 实测：``kmodel`` 原地改名为 Kimi-K3.2-Flash（0.1×、180k）。
    "kmodel": "kimi-k3.2-flash",
    # 2026-12-01 上游把 jmodel 的 display_name 从 Step-5-Preview 改成 Step-5
    # （倍率 0.3→0.18）。对外 id 跟着改成 step-5，与 CodeBuddy 静态表的
    # ``step-5`` 同名——裸名请求由路由层 failover，写 ``qoder/step-5`` 强制本通道。
    "jmodel": "step-5",
    "mmodel": "minimax-m3.1-flash",
    # 2026-12-04 上游给 M4 **新开了 key**（``mmodel_latest``），没有像 M3.1 那
    # 批那样原地改名——实测同一份目录里 ``mmodel_latest``=MiniMax-M4(0.16×)、
    # ``mmodel``=MiniMax-M3.1-Flash(0.1×) 并存。所以这里只能新增映射，绝不能
    # 把 mmodel 改指 M4（那会让点名 minimax-m3.1-flash 的老配置请求到另一个
    # 模型上）。
    "mmodel_latest": "minimax-m4",
    # 2026-12-27 实测（Qoder CN 0.6.12 目录）：新增的 xmodel = MiMo-V2.6-Pro。
    "xmodel": "mimo-v2.6-pro",
    "cmodel": "cantus",
    "smodel": "sonus",
}

#: 上游目录里**没有**、但实测可调用、需要主动列出来的模型。
#:
#: 与 :data:`MODEL_IDS` 的区别：那个是「上游 key → 对外 id」的翻译表，只对
#: 上游真实返回的条目生效；这里是**凭空补一条**——上游 ``/v1/models`` 根本
#: 不给它，但点名调用能通。
#:
#: 2026-11-17 起清空：唯一的成员 ``qwen4-max`` 已被上游目录正式收录
#: （``qmodel_latest`` 改名为 ``Qwen4-Max``），补在这里反而会在目录里出现
#: 第二条同名（缺上下文字段的）条目。空着是正常态，不是漏填。
#:
#: ⚠ 只填**确定的**能力字段。上游没声明 ``max_input`` / 是否支持图片，
#: 这里就不写——`to_openai_model` 会把这些留空，客户端按「未知」处理，
#: 不会因为编了个数字导致长上下文请求被误判。
#:
LOCAL_EXTRA_MODELS: tuple[dict[str, Any], ...] = ()


#: 改名前的旧对外 id -> 上游 key。上游原地换代时只改 display_name，老客户端的
#: 配置里还留着旧名字，这里兜住，避免升级后点名直接 400。
LEGACY_MODEL_ALIASES: dict[str, str] = {
    "kimi-k3": "kmodel_latest",         # 现为 Kimi-K3.1-Pro
    "minimax-m2.7": "mmodel",           # 现为 MiniMax-M3.1-Flash
    # 2026-12-27：``kmodel`` 的对外 id 从 kimi-k2.8-preview 改成 kimi-k3.2-flash
    # （上游原地改名）；老配置里写旧名仍指到同一份 key。
    "kimi-k2.8-preview": "kmodel",
    # 2026-12-01 上游把 hmodel（HungerG）从目录彻底撤掉，它的权重现在以
    # jmodel / Step-5 的名义提供（用户确认：「step-5 其实就是之前的 hungerg」）。
    # 老配置与 dsh-tui profile 里还写着 hungerg，这里指到 jmodel，免得住 400。
    "hungerg": "jmodel",
    "step-5-preview": "jmodel",         # 旧对外名，同样是这份权重
}


def public_model_id(entry: dict[str, Any]) -> str:
    """目录条目 -> 对外模型 id（小写真实名）。

    优先查 :data:`MODEL_IDS`；未登记的新模型把 ``display_name`` 小写化后使用
    （上游 display_name 本来就是人读的名字，比内部代号友好）。
    """
    key = str(entry.get("key") or "").strip()
    if key in MODEL_IDS:
        return MODEL_IDS[key]
    display = str(entry.get("display_name") or "").strip()
    return display.lower() if display else key


def _canonical_id_slug(name: str) -> str:
    """对外 id 的归一键：转小写、点号保留、空格转连字符。

    与 ``_normalize``（去掉全部非字母数字）不同——这里要保留 ``qwen3.8-max``
    里的点与连字符，因为对外 id 本身就是给人看的。
    """
    return str(name).strip().lower().replace("_", "-").replace(" ", "-")


# -- per-account 模型覆盖表 ---------------------------------------------------

#: 覆盖表文件（与本模块同目录的 ``models.json``）。
#:
#: 语义（用户拍板的**白名单**）：只列「有账号限制」的模型，条目里的
#: ``accounts`` 列出**支持**该模型的账号 id (UUID)；未列出的模型 = 所有账号
#: 都支持，``accounts`` 缺省 / ``"all"`` 同义。上游目录仍然是模型全集与
#: enable 与否的权威——本表只做「哪个账号能不能调」的收窄，两边不互相同步。
#:
#: 形如：``{"models": [{"id": "glm-5.3", "accounts": ["<uuid>", ...]}]}``。
#: id 接受对外 id / display_name / 上游 key 三种写法（归一比对）。
_OVERRIDE_JSON = Path(__file__).with_name("models.json")


def _load_model_override() -> dict[str, tuple[str, frozenset[str]]]:
    """解析覆盖表 → ``{归一模型名: (原始写法, 支持账号集合)}``。

    文件缺失 / 损坏 / 字段类型不对都回落成**空表**（= 全部无限制）并 log——
    这是一份低频手工配置，任何解析问题都不该拖垮转发；宁可全账号放行交给
    上游裁决。
    """
    try:
        raw = json.loads(_OVERRIDE_JSON.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("qoder models.json 读取失败，忽略 per-account 模型限制: %s", exc)
        return {}
    models = raw.get("models") if isinstance(raw, dict) else None
    out: dict[str, tuple[str, frozenset[str]]] = {}
    for item in models or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        accts = item.get("accounts")
        if accts is None or accts == "all":
            continue
        if isinstance(accts, str):
            accts = [accts]
        if not isinstance(accts, list):
            log.warning("qoder models.json 条目 %r 的 accounts 类型异常，忽略该条", mid)
            continue
        ids = frozenset(a for a in (str(x).strip() for x in accts) if a)
        if not ids:
            continue
        out[_normalize(mid)] = (mid, ids)
    return out


def override_accounts(entry: dict[str, Any]) -> frozenset[str] | None:
    """该目录条目的**支持账号集合**；``None`` = 未限制（所有账号都支持）。

    条目侧按上游 key 与对外 public id 双路查表（覆盖表 id 写哪种都命中）。
    """
    if not MODEL_OVERRIDE:
        return None
    hit = (MODEL_OVERRIDE.get(_normalize(str(entry.get("key") or "")))
           or MODEL_OVERRIDE.get(_normalize(public_model_id(entry))))
    return hit[1] if hit else None


def account_supports(entry: dict[str, Any], account_id: str) -> bool:
    """per-account 支持判定：覆盖表白名单内才支持；未限制 = 全支持。"""
    allowed = override_accounts(entry)
    return allowed is None or account_id in allowed


def unsupported_models_for(account_id: str) -> list[str]:
    """该账号**不支持**的模型名列表（覆盖表白名单反查；纯本地不触网）。

    账号卡小字用：覆盖表里 allowed 不含该账号的条目即受限模型，显示名用
    覆盖表里的原始写法。
    """
    return [raw for _norm, (raw, ids) in MODEL_OVERRIDE.items() if account_id not in ids]


def override_missing_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """覆盖表登记了、但现有目录没有的模型 → 合成最小条目（保证可显示/可路由）。

    已知判定按条目的**上游 key 与对外 public id 双路归一**（覆盖表 id 多为
    对外 id，而目录条目 key 是内部代号——只比 key 会把 ``gmodel``/``glm-5.3``
    误判成两个模型，合成出幻影重复条目）。``resolve_key``/``entry()`` 对未知
    名字原样透传上游，所以合成条目只需带 key/display_name；客户端按
    ``qoder/<id>`` 点名即可解析。
    """
    known: set[str] = set()
    for e in entries:
        known.add(_normalize(str(e.get("key") or "")))
        public = public_model_id(e)
        if public:
            known.add(_normalize(public))
    out: list[dict[str, Any]] = []
    for norm, (raw, _ids) in MODEL_OVERRIDE.items():
        if norm not in known:
            out.append({"key": raw, "display_name": raw})
    return out


class Catalog:
    """模型目录（带 TTL 缓存 + 上游失败兜底）。"""

    def __init__(self, region: Region) -> None:
        self.region = region
        self._models: list[dict[str, Any]] = []
        self._fetched_at: float = 0.0
        self._aliases: dict[str, str] = {}
        self._built_aliases()

    # -- 别名 ---------------------------------------------------------------

    def _built_aliases(self) -> None:
        """用兜底目录先把别名表建起来（拉取成功后重建）。"""
        self._rebuild_aliases(list(FALLBACK_MODELS) + list(TIER_MODELS))

    def _rebuild_aliases(self, models: list[dict[str, Any]]) -> None:
        """上游 key / display_name / 对外 id 三者都指向同一个 key。

        三种写法都要能解析：对外 id（``qwen3.8-flash``，推荐给用户）、
        display_name（``Qwen3.8-Flash``，官方文档里的写法）、内部 key
        （``qfmodel``，老客户端/脚本里可能已在用）。
        """
        self._aliases = {}
        for m in models:
            key = str(m.get("key") or "").strip()
            if not key:
                continue
            self._aliases[_normalize(key)] = key
            display = str(m.get("display_name") or "").strip()
            if display:
                self._aliases[_normalize(display)] = key
            # 对外 id：既按 _normalize 口径（去符号）登记，也按 slug 口径
            # （保留 ``.``/``-``）登记，两种输入都能命中。
            public = public_model_id(m)
            if public:
                self._aliases[_normalize(public)] = key
                self._aliases.setdefault(_canonical_id_slug(public), key)
        # 改名后老名字仍要能点名（上游原地换代没留旧 id，只能在这里兜）。
        for old, key in LEGACY_MODEL_ALIASES.items():
            if key in self._aliases.values():
                self._aliases.setdefault(_normalize(old), key)
                self._aliases.setdefault(_canonical_id_slug(old), key)

    def entry(self, model: str) -> dict[str, Any]:
        """按 key/显示名取目录原始条目；找不到时返回最小可用条目。

        ``provider`` 构造出站信封（``model_config``/``chat_context``）要读
        ``is_reasoning`` / ``is_vl`` / ``max_input_tokens``，因此这里必须
        永远返回一个 dict，而不是 ``None``。
        """
        key = self.resolve_key(model)
        for entry in self._models or list(FALLBACK_MODELS) + list(TIER_MODELS):
            if str(entry.get("key") or "") == key:
                return entry
        return {"key": key, "display_name": key}

    def resolve_key(self, model: str) -> str:
        """把用户给的名字归一成上游 key。

        接受四种写法（大小写均不敏感）：对外 id（``qwen3.8-flash``）、
        display_name（``Qwen3.8-Flash``）、内部 key（``qfmodel``）、以及
        ``qoder/`` 前缀形态。上游对大小写不敏感，但 ``X-Model-Key`` 与 body 里的
        ``model`` 必须自洽，故这里统一成 catalog 的规范 key；未知名字原样返回，
        交给上游报错（保留前向兼容：新模型不用改代码就能用）。
        """
        raw = (model or "").strip()
        if not raw:
            return raw
        # 允许带 "qoder/" 前缀调用（客户端从 /v1/models 复制粘贴的形态）
        if "/" in raw:
            prefix, _, rest = raw.partition("/")
            if prefix == "qoder" and rest:
                raw = rest
        if raw in self._aliases.values():
            return raw  # 已经是上游 key
        hit = self._aliases.get(raw.lower())
        if hit is None:
            hit = self._aliases.get(_canonical_id_slug(raw))
        if hit is None:
            hit = self._aliases.get(_normalize(raw))
        return hit if hit is not None else raw

    # -- 拉取 ---------------------------------------------------------------

    async def fetch(self, cred: Credential, *, force: bool = False) -> list[dict[str, Any]]:
        """拉取目录（带缓存）；失败时回落到兜底目录。"""
        now = time.monotonic()
        if not force and self._models and now - self._fetched_at < CACHE_TTL_S:
            return self._models
        try:
            models = await self._fetch_remote(cred)
        except Exception as exc:  # noqa: BLE001 - 目录失败不该阻断转发
            log.warning("qoder 模型目录拉取失败，使用兜底目录: %s", exc)
            models = []
        if models:
            self._models = models
            self._fetched_at = now
            self._rebuild_aliases(models)
        elif not self._models:
            self._models = self.fallback()
        return self._models

    async def _fetch_remote(self, cred: Credential) -> list[dict[str, Any]]:
        url = self.region.model_list_url()
        requests = []
        for client_type in CATALOG_CLIENT_TYPES:
            _, headers = sign(
                url,
                "",
                cred.uid,
                cred.token,
                cred.machine_id,
                client_type=client_type,
                encode=False,
            )
            requests.append((client_type, headers))
        async with httpx.AsyncClient(timeout=20) as client:
            results = await asyncio.gather(
                *(client.get(url, headers=headers) for _, headers in requests),
                return_exceptions=True,
            )

        # ct=0 在前：同 key 以 App 当前元数据为准；ct=5 只补它缺的旧模型。
        # 单一路径失败仍保留另一路，不让活动目录波动拖垮整个通道。
        merged: dict[str, dict[str, Any]] = {}
        errors = []
        for (client_type, _), result in zip(requests, results, strict=True):
            if isinstance(result, Exception):
                errors.append(f"ct={client_type}: {result}")
                continue
            if result.status_code != 200:
                errors.append(f"ct={client_type} HTTP {result.status_code}: {result.text[:160]}")
                continue
            for entry in self._parse(result.json()):
                merged.setdefault(str(entry.get("key") or ""), entry)
        if not merged and errors:
            raise RuntimeError("；".join(errors))
        return list(merged.values())

    def _parse(self, data: object) -> list[dict[str, Any]]:
        """按场景分组解析，按 key 去重（场景顺序即优先级）。"""
        if not isinstance(data, dict):
            return []
        seen: dict[str, dict[str, Any]] = {}
        for scene in CHAT_SCENES:
            entries = data.get(scene)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or "").strip()
                if not key or key in seen:
                    continue
                if item.get("enable") is False:
                    continue
                if str(item.get("source") or "system") != "system":
                    # BYOK / 自定义模型不在个人通道能力范围内
                    continue
                seen[key] = item
        # 档位模型上游目录里也有，但按 chat 场景已经覆盖；补齐缺失的档位。
        for tier in TIER_MODELS:
            seen.setdefault(str(tier["key"]), dict(tier))
        return list(seen.values())

    @staticmethod
    def fallback() -> list[dict[str, Any]]:
        """无凭证/上游不可用时的本地目录。"""
        out = [dict(m) for m in TIER_MODELS]
        out += [dict(m) for m in FALLBACK_MODELS]
        return out


def _normalize(name: str) -> str:
    """归一键：转小写并去掉 ``-`` / ``_`` / 空格 / ``.``。

    ``DeepSeek-V4.1-Flash``、``deepseek-v4.1-flash``、``deepseek v41 flash``
    因此指向同一个模型。
    """
    return "".join(ch for ch in name.lower() if ch.isalnum())


def to_openai_model(entry: dict[str, Any], provider_id: str) -> dict[str, Any]:
    """目录条目 -> OpenAI ``/v1/models`` 元素（带 buddy-proxy 扩展字段）。

    ``id`` 用**对外小写真实名**（``qoder/qwen3.8-flash``）而不是上游内部代号
    （``qoder/qfmodel``）——后者看不出是什么模型。上游 key 仍放在 ``upstream_key``
    里供排障对照，调用时两种写法都接受（见 :meth:`Catalog.resolve_key`）。
    """
    key = str(entry.get("key") or "")
    display = str(entry.get("display_name") or key)
    public = public_model_id(entry) or key
    price = entry.get("price_factor")
    tags: list[str] = []
    if entry.get("is_reasoning"):
        tags.append("reasoning")
    if entry.get("is_vl"):
        tags.append("vision")
    if entry.get("is_free"):
        tags.append("free")
    model = {
        "id": f"{provider_id}/{public}",
        "object": "model",
        "owned_by": provider_id,
        "name": display,
        "description": display,
        "provider": provider_id,
        "vendor": provider_id,
        "upstream_key": key,
        "max_input": entry.get("max_input_tokens"),
        "context_window": entry.get("max_input_tokens"),
        "reasoning": bool(entry.get("is_reasoning")),
        "images": bool(entry.get("is_vl")),
        # 上游目录没有工具能力字段；jmodel（Step-5，原 hmodel/HungerG 的同一
        # 份权重）已实测能返回标准 tool_calls，必须显式透出，否则 DSH 等客户端
        # 会在本地禁用工具——那比模型答得差更致命（agent 直接不干活）。
        "tool_call": bool(entry.get("tool_call")) or key == "jmodel",
        "tags": tags,
    }
    if isinstance(price, (int, float)):
        # 上游 price_factor 就是「倍率」（0.2× = 0.2）；保留两位便于展示。
        model["credits"] = round(float(price), 2)
        model["price_factor"] = round(float(price), 2)
    return model


#: 模块级加载一次（进程内静态；改文件需重启——模型限制是低频配置）。
#: 放在模块尾部：_load_model_override 依赖本文件后段定义的 _normalize。
MODEL_OVERRIDE: dict[str, tuple[str, frozenset[str]]] = _load_model_override()
