"""trae 个人渠道 Step-5 命名与上游映射回归测试（离线，不访问上游）。

背景（2026-10-07 实测）：step-5-preview 是 2026-10-06 从客户端「模型倍率」
面板同批收录的（x0.48），当时只进了倍率表、**聊天未实测**——首次转发即
4001 ``param is invalid``。probe 定性（对照组 glm-5.3 正常，探针本身有效）：
**上游只认全小写 step-5-preview**，与 deepseek-v4.1-flash 同款精确匹配：

- ``Step-5-Preview``（旧 MODEL_MAP 的大小写转换产物）/ ``Step5-Preview`` /
  ``Step-5.5-Preview``：全部 4001；
- 小写原样透传：metadata + 真实 output 流 + token_usage，self-report 为
  阶跃星辰（Step）系，模型身份吻合。

2026-12-04 复测**推翻**「只认 step-5-preview」这一条：上游已直接接受
``step-5``——native chat_v3 与 solo_work_lite 两条链路都出流，
``provider_model_name`` 同为 ``ep-20261130222440-s2fjg``，自述同为阶跃星辰
Step，token_usage 正常。因此对外名改为 ``step-5``、别名机制删掉、
``step-5-preview`` 从目录移除（用户要求：不要被引流到 preview）。

「上游精确匹配全小写字面量」这个**结论**没变——只是换了个小写名字。
traepat（服务账号）通道是另一条链路，仍只认 step-5-preview，见
``test_trae_pat_catalog.py``，**不要**跟着这里改。
"""
from __future__ import annotations

from buddy_proxy.trae.config import (
    MODEL_CREDITS,
    MODEL_IDS,
    MODEL_MAP,
    _map_model,
    map_model_for,
    _WORK_FUNCTION_OVERRIDE,
)
from buddy_proxy.trae.provider import TraeProvider


def test_step5_listed_by_trae_catalog():
    """目录里要有 step-5，且 step-5-preview 已不在目录里。"""
    ids = [m["id"] for m in TraeProvider().models()]
    assert "step-5" in ids
    assert "step-5-preview" not in ids, "preview 已按用户要求从目录移除"
    assert MODEL_IDS.index("step-5") < MODEL_IDS.index("doubao-seed-code")


def test_step5_is_passed_through_verbatim():
    """step-5 原样透传给上游（2026-12-04 实测上游直接接受），不再经别名。"""
    assert "step-5" not in MODEL_MAP
    assert map_model_for("cn", "step-5") == "step-5"
    assert _map_model("step-5") == "step-5"


def test_step5_no_alias_entry_in_catalog():
    """/v1/models 里不能出现「Trae 别名 -> step-5-preview」。

    用户 2026-12-04 明确要求：用 step-5 时不要被引流到 step-5-preview。
    ``provider_catalog`` 会为 MODEL_MAP 的每一项生成带 ``maps_to`` 的别名条目，
    所以只要映射在，这条断言就红。
    """
    entries = {m["id"]: m for m in TraeProvider().models()}
    assert "step-5" in entries
    assert "maps_to" not in entries["step-5"], "step-5 必须是目录独立条目，不是别名"
    assert not any("step-5-preview" in str(m.get("maps_to") or "")
                   for m in entries.values()), "任何模型都不该再指向 step-5-preview"
    # 用户看到的字面症状：description 里写着「Trae 别名 -> step-5-preview」
    assert not any("step-5-preview" in str(m.get("description") or "")
                   for m in entries.values())


def test_stale_discovered_preview_is_filtered_from_catalog():
    """旧 _discovered 快照里的 step-5-preview 不能在 /v1/models 再列一次。

    ``refresh_models`` 的归一只影响**下一次刷新**：服务重启前的进程快照或
    持久化缓存里仍可能留着旧 config_name。``models()`` 是 /v1/models 的唯一
    出口，必须自己按 CATALOG_SUPERSEDED 过滤，否则用户点开模型列表照样看到
    step-5-preview——正是本 PR 要修的症状。
    """
    provider = TraeProvider()
    provider._discovered = {"step-5-preview": {"display_name": "Step-5"},
                            "brand-new-model": {"display_name": "New"}}
    ids = [m["id"] for m in provider.models()]
    assert "step-5-preview" not in ids, "旧发现快照里的旧名必须被过滤"
    assert "step-5" in ids
    assert "brand-new-model" in ids, "过滤不能误伤普通目录发现项"


def test_step5_does_not_touch_pat_channel():
    """个人通道改名不得波及 traepat：服务账号上游仍只认 step-5-preview。"""
    from buddy_proxy.trae.pat import PAT_MODELS
    assert "step-5" not in PAT_MODELS
    assert PAT_MODELS["step-5-preview"] == ("step-5-preview", "step-5-preview")


def test_step5_credit_multiplier():
    """目录展示倍率 x0.48（2026-10-06 倍率面板截图，同批模型口径互验）。"""
    assert MODEL_CREDITS["step-5"] == "x0.48"
    entry = next(m for m in TraeProvider().models() if m["id"] == "step-5")
    assert entry["credits"] == "x0.48"


def test_step5_needs_no_function_override():
    """不要给 step-5 加 ``_WORK_FUNCTION_OVERRIDE``。

    native 主通道固定 chat_v3 已实测可用；solo_work_lite 文本兜底从未被触发、
    也未实测——没有依据支持加覆盖项。别顺手抄一个进去：真在 solo_work_lite
    下失败时应该让 4001 诚实地冒出来，而不是被覆盖项悄悄绕过。
    """
    assert "step-5" not in _WORK_FUNCTION_OVERRIDE
    assert "Step-5" not in _WORK_FUNCTION_OVERRIDE
