"""trae 个人渠道 Step-5 命名与上游映射回归测试（离线，不访问上游）。

背景（2026-10-07 实测）：step-5-preview 是 2026-10-06 从客户端「模型倍率」
面板同批收录的（x0.48），当时只进了倍率表、**聊天未实测**——首次转发即
4001 ``param is invalid``。probe 定性（对照组 glm-5.3 正常，探针本身有效）：
**上游只认全小写 step-5-preview**，与 deepseek-v4.1-flash 同款精确匹配：

- ``Step-5-Preview``（旧 MODEL_MAP 的大小写转换产物）/ ``Step5-Preview`` /
  ``Step-5.5-Preview``：全部 4001；
- 小写原样透传：metadata + 真实 output 流 + token_usage，self-report 为
  阶跃星辰（Step）系，模型身份吻合。

故不能把旧名映射成大写变体。2026-12-01 客户端展示名改为 Step-5，但个人
账号目录与直连仍只认 step-5-preview；对外别名 step-5 必须映射回该上游名，
否则会 4001。此别名只属于 trae，不属于 traepat。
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
    """目录里要有 step-5-preview（/v1/models 与前端模型选择器都读它）。"""
    ids = [m["id"] for m in TraeProvider().models()]
    assert "step-5-preview" in ids
    assert MODEL_IDS.index("step-5-preview") < MODEL_IDS.index("doubao-seed-code")


def test_step5_preview_is_passed_through_verbatim():
    """旧入口仍原样透传，不能映射成上游不认的大写变体。"""
    assert "step-5-preview" not in MODEL_MAP
    assert map_model_for("cn", "step-5-preview") == "step-5-preview"
    assert _map_model("step-5-preview") == "step-5-preview"


def test_step5_new_alias_routes_only_to_trae_preview():
    """新展示名落到个人账号已核实的 config_name，且不影响 PAT 通道。"""
    assert MODEL_MAP["step-5"] == "step-5-preview"
    assert map_model_for("cn", "step-5") == "step-5-preview"
    assert _map_model("step-5") == "step-5-preview"
    from buddy_proxy.trae.pat import PAT_MODELS
    assert "step-5" not in PAT_MODELS
    assert PAT_MODELS["step-5-preview"] == ("step-5-preview", "step-5-preview")

    entries = {m["id"]: m for m in TraeProvider().models()}
    assert entries["step-5"]["maps_to"] == "step-5-preview"
    assert entries["step-5"]["credits"] == "x0.48"


def test_step5_credit_multiplier():
    """目录展示倍率 x0.48（2026-10-06 倍率面板截图，同批模型口径互验）。"""
    assert MODEL_CREDITS["step-5-preview"] == "x0.48"
    entry = next(m for m in TraeProvider().models() if m["id"] == "step-5-preview")
    assert entry["credits"] == "x0.48"


def test_step5_needs_no_function_override():
    """不要给 step-5-preview 加 ``_WORK_FUNCTION_OVERRIDE``。

    native 主通道固定 chat_v3 已实测可用；solo_work_lite 文本兜底从未被触发、
    也未实测——没有依据支持加覆盖项。别顺手抄一个进去：真在 solo_work_lite
    下失败时应该让 4001 诚实地冒出来，而不是被覆盖项悄悄绕过。
    """
    assert "step-5-preview" not in _WORK_FUNCTION_OVERRIDE
    assert "Step-5-Preview" not in _WORK_FUNCTION_OVERRIDE
