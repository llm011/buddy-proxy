"""MiniMax-M4 三通道收录回归（离线，不访问上游）。

背景（2026-12-04 用户给的三张客户端「模型倍率」面板截图 + 当日实测）：

- **CodeBuddy**：M4 是新上架模型（0.35×），上游请求名就是裸 ``minimax-m4``。
- **Trae**：同日面板 0.26×；目录刷新 ``/ui/api/models/refresh`` 直接报
  ``added=["minimax-m4"], removed=["minimax-m3.1-flash"]``——即上游把 M3.1-Flash
  换成了 M4，M4 必须进 ``MODEL_IDS`` 静态底表，否则只有目录刷新后才看得见
  （重启即消失）。
- **Qoder**：与上面两家不同，上游**新开了 key** ``mmodel_latest``，原
  ``mmodel`` 仍指 M3.1-Flash，两者并存（global 区目录实测）。这是本文件最
  值钱的一条断言：若哪天有人把 M4 塞进 ``mmodel``，点名
  ``minimax-m3.1-flash`` 的老配置会被静默改道到 M4 上。

实测能力（三条通道都验过，见 PR 描述）：单轮、512px 纯色读图、原生工具调用
``finish_reason=tool_calls``、``reasoning_effort`` 五档；CodeBuddy 侧 1M 窗口
是边界实测出来的（1,000,199 tokens 通过 / 1.1M 被拒 ``prompt is too long``）。
"""
from __future__ import annotations

import json
from pathlib import Path

from buddy_proxy.qoder.catalog import (
    FALLBACK_MODELS,
    MODEL_IDS,
    Catalog,
    public_model_id,
)
from buddy_proxy.qoder.config import REGIONS
from buddy_proxy.trae.config import (
    MODEL_CREDITS,
    MODEL_IDS as TRAE_MODEL_IDS,
    MODEL_SUPPORTS_IMAGES,
    map_model_for,
)

_CONFIG = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/models_config.json"


def _codebuddy_entry(model_id: str) -> dict:
    models = json.loads(_CONFIG.read_text("utf-8"))["models"]
    hits = [m for m in models if m.get("id") == model_id]
    assert len(hits) == 1, f"静态表里 {model_id} 应恰好一条，实际 {len(hits)}"
    return hits[0]


# ---------------------------------------------------------------------------
# CodeBuddy（静态表）
# ---------------------------------------------------------------------------
def test_codebuddy_minimax_m4_registered():
    """CodeBuddy 静态表要有 M4，且倍率/能力与面板实测一致。"""
    entry = _codebuddy_entry("minimax-m4")
    assert entry["name"] == "MiniMax-M4"
    assert entry["credits"] == "x0.35 credits"
    assert entry["tool_call"] is True
    assert entry["images"] is True  # 512px 纯色实测答「蓝色」
    assert entry["reasoning"] is True
    # 窗口是边界实测值：1,000,199 tokens 通过，1.1M 回 prompt is too long。
    assert entry["max_input"] == 1000000
    # max_output 取自上游目录（同家族 128000），**没有**做 131073 钳位验证。
    # 这条断言同时锁住「desc 里必须说清它是抄目录而非实测」，否则后来的人会
    # 误以为 128k 也验过——目录值在本仓库的定位一直是保守兜底，不是真值。
    assert entry["max_output"] == 128000
    assert "未做" in entry["desc"] and "钳位" in entry["desc"]


def test_codebuddy_minimax_m4_has_no_upstream_alias():
    """上游名就是裸 minimax-m4，别凭面板显示名造映射。

    踩过：GPT-5.3-Codex 那次凭显示名臆造 ``upstream_model``，结果上游只认
    另一套字面量。名字以实测为准——本项目对标题大小写变体一律 11102/4001。
    """
    entry = _codebuddy_entry("minimax-m4")
    assert "upstream_model" not in entry


# ---------------------------------------------------------------------------
# Trae（静态底表）
# ---------------------------------------------------------------------------
def test_trae_minimax_m4_in_static_ids():
    """M4 必须在 MODEL_IDS 里，否则重启后从 /v1/models 消失。"""
    assert "minimax-m4" in TRAE_MODEL_IDS


def test_trae_minimax_m4_credit_matches_panel():
    """0.26× 取自用户面板，与目录刷新回的 consumption_rate 一致。"""
    assert MODEL_CREDITS["minimax-m4"] == "x0.26"


def test_trae_minimax_m4_declares_vision():
    """M4 能读图（512px 纯色实测），不声明会让客户端在本地剥掉图片。"""
    assert "minimax-m4" in MODEL_SUPPORTS_IMAGES


def test_trae_minimax_m4_passes_name_through():
    """上游精确匹配小写字面量，映射表里不该有它（加了就会改道）。"""
    assert map_model_for("cn", "minimax-m4") == "minimax-m4"


# ---------------------------------------------------------------------------
# Qoder（新 key，不是原地改名）
# ---------------------------------------------------------------------------
def test_qoder_minimax_m4_uses_its_own_key():
    """M4 是 ``mmodel_latest``，与 M3.1-Flash 的 ``mmodel`` 并存。"""
    assert MODEL_IDS["mmodel_latest"] == "minimax-m4"


def test_qoder_mmodel_still_points_at_m31_flash():
    """回归钉子：``mmodel`` 必须仍指 M3.1-Flash。

    上游这次没有像 Kimi/MiniMax 前几代那样原地改名，而是**新开 key**。
    如果实现退化成「复用 mmodel」，旧配置点名 minimax-m3.1-flash 会被静默
    路由到 M4——不报错、只是模型换了，最难发现的一类回归。
    """
    assert MODEL_IDS["mmodel"] == "minimax-m3.1-flash"


def test_qoder_m4_resolves_from_public_id_and_display_name():
    """对外 id / 面板显示名 / 上游 key 三种写法都要解析到同一个 key。"""
    catalog = Catalog(REGIONS["cn"])
    for written in ("qoder/minimax-m4", "MiniMax-M4", "minimax-m4", "mmodel_latest"):
        assert catalog.resolve_key(written) == "mmodel_latest", written


def test_qoder_m4_in_fallback_catalog_with_panel_rate():
    """兜底目录要带 M4（0.2×/180k/读图），否则拉不到目录时列表里没有它。

    2026-12-27 实测 Qoder CN 0.6.12 实时目录：``mmodel_latest`` 倍率 0.2×
    （12-04 面板截图时为 0.16×，按最新实测更新）。
    """
    m4 = [e for e in FALLBACK_MODELS if e.get("key") == "mmodel_latest"]
    assert len(m4) == 1
    entry = m4[0]
    assert public_model_id(entry) == "minimax-m4"
    assert entry["price_factor"] == 0.2
    assert entry["max_input_tokens"] == 180000
    assert entry["is_vl"] is True
    assert entry["is_reasoning"] is True


def test_minimax_m4_has_window_tier_to_survive_aggregation():
    """裸名窗口必须保住 1M，不能被 Trae 那条 384k 压下去。

    回归背景（本次实测）：聚合对 ``_CAPABILITY_NUMS`` 取**最小值**——对能力是
    对的（存疑就别声明），对窗口是错的。CodeBuddy 实测 1M，Trae 侧受
    ``MEASURED_MAX_WINDOW=384000`` 封顶，两者聚合后裸名只报 384000，客户端会
    提前压缩。``deepseek-v4.1-flash`` 当年就因为同样的原因补了 ``window_tier``。

    这条断言直接盯住聚合结果，而不是只检查配置字段——只查配置的话，将来
    normalize 把 window_tier 丢掉（真发生过一次，见 model_list.py 注释），
    配置对、行为错，测试还是绿的。
    """
    from buddy_proxy.web.model_aggregate import aggregate_models

    rows = [
        {"id": "minimax-m4", "provider": "codebuddy", "context_window": 1000000,
         "max_input": 1000000, "max_output": 128000, "images": True,
         "tool_call": True, "reasoning": True, "credits": "x0.35 credits",
         "window_tier": 1000000},
        {"id": "minimax-m4", "provider": "trae", "context_window": 384000,
         "max_input": 384000, "max_output": 128000, "images": True,
         "tool_call": True, "reasoning": True, "credits": "x0.26"},
    ]
    merged = [m for m in aggregate_models(rows, order={}) if m["id"] == "minimax-m4"][0]
    assert merged["context_window"] == 1000000, (
        f"裸名窗口被压到 {merged['context_window']}，window_tier 没生效")
    assert merged["max_input"] == 1000000
