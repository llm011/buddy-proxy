"""/v1/models 去重聚合的口径测试。"""

from __future__ import annotations

from buddy_proxy.web.model_aggregate import (
    PLACEHOLDER_IDS,
    _strip_known_prefix,
    aggregate_models,
)

KNOWN = frozenset({"codebuddy", "qoder", "ark", "traepat", "trae"})


def _agg(entries, order=None):
    return aggregate_models(entries, order=order or {}, known_providers=KNOWN)


def test_same_model_across_channels_collapses_to_one_entry():
    out = _agg([
        {"id": "deepseek-v4.1-flash", "provider": "codebuddy"},
        {"id": "qoder/deepseek-v4.1-flash", "provider": "qoder"},
        {"id": "ark/deepseek-v4.1-flash", "provider": "ark"},
    ])
    assert len(out) == 1
    assert out[0]["id"] == "deepseek-v4.1-flash"
    assert out[0]["providers"] == ["codebuddy", "qoder", "ark"]


def test_output_id_never_carries_channel_prefix():
    out = _agg([{"id": "qoder/glm-5.3", "provider": "qoder"}])
    assert out[0]["id"] == "glm-5.3"


def test_model_with_own_slash_is_not_mangled():
    """``meta-llama/Llama-4`` 自带的斜杠不是通道前缀，不能切。"""
    out = _agg([{"id": "meta-llama/Llama-4", "provider": "codebuddy"}])
    assert out[0]["id"] == "meta-llama/Llama-4"


def test_placeholders_are_dropped():
    out = _agg([
        {"id": "auto", "provider": "codebuddy"},
        {"id": "default", "provider": "codebuddy"},
        {"id": "glm-5.3", "provider": "codebuddy"},
    ])
    assert [m["id"] for m in out] == ["glm-5.3"]
    assert "auto" in PLACEHOLDER_IDS


def test_capability_bool_intersection_without_failover():
    """没有候选链 = 只打首选通道，没兜底，任一不支持就不能声明支持。"""
    out = _agg([
        {"id": "m", "provider": "codebuddy", "images": True},
        {"id": "qoder/m", "provider": "qoder", "images": False},
    ])
    assert out[0]["failover"] is False
    assert out[0]["images"] is False


def test_capability_bool_union_with_failover():
    """有候选链时取并集：不支持的那个通道失败后自动换到支持的通道。

    实测反例（2026-11-04）：deepseek-v4.1-flash 只有 codebuddy 报图片，
    取交集后目录说 supports_images=false，客户端在本地把图剥了，
    可裸名发图上游答得很好。
    """
    out = _agg(
        [
            {"id": "deepseek-v4.1-flash", "provider": "codebuddy", "images": True},
            {"id": "qoder/deepseek-v4.1-flash", "provider": "qoder", "images": False},
        ],
        order={"deepseek-v4.1-flash": ["codebuddy/deepseek-v4.1-flash",
                                       "qoder/deepseek-v4.1-flash"]},
    )
    assert out[0]["failover"] is True
    assert out[0]["images"] is True


def test_capability_bool_all_true_stays_true():
    out = _agg([
        {"id": "m", "provider": "codebuddy", "images": True},
        {"id": "qoder/m", "provider": "qoder", "images": True},
    ])
    assert out[0]["images"] is True


def test_capability_bool_absent_everywhere_is_omitted():
    out = _agg([{"id": "m", "provider": "codebuddy"}])
    assert "images" not in out[0]
    assert "reasoning" not in out[0]


def test_capability_bool_ignores_channels_that_simply_did_not_report():
    """某通道没报这个字段 ≠ 它不支持，取交集时忽略缺失项。"""
    out = _agg([
        {"id": "m", "provider": "codebuddy", "images": True},
        {"id": "qoder/m", "provider": "qoder"},  # 没报 images
    ])
    assert out[0]["images"] is True


def test_numeric_fields_take_minimum():
    out = _agg([
        {"id": "m", "provider": "codebuddy", "max_input": 1000000},
        {"id": "qoder/m", "provider": "qoder", "max_input": 200000},
    ])
    assert out[0]["max_input"] == 200000


def test_failover_flag_true_only_when_order_names_the_model():
    out = _agg(
        [
            {"id": "deepseek-v4.1-flash", "provider": "codebuddy"},
            {"id": "qoder/deepseek-v4.1-flash", "provider": "qoder"},
            {"id": "glm-5.3", "provider": "codebuddy"},
        ],
        order={"deepseek-v4.1-flash": ["qoder/deepseek-v4.1-flash",
                                       "codebuddy/deepseek-v4.1-flash"]},
    )
    by_id = {m["id"]: m for m in out}
    assert by_id["deepseek-v4.1-flash"]["failover"] is True
    assert by_id["glm-5.3"]["failover"] is False


def test_providers_order_follows_model_order():
    """候选通道顺序即 failover 顺序，排障时要看得出先打谁。"""
    out = _agg(
        [
            {"id": "codebuddy/m", "provider": "codebuddy"},
            {"id": "qoder/m", "provider": "qoder"},
            {"id": "ark/m", "provider": "ark"},
        ],
        order={"m": ["qoder/m", "codebuddy/m"]},
    )
    assert out[0]["providers"][:2] == ["qoder", "codebuddy"]


def test_display_metadata_comes_from_preferred_channel():
    out = _agg(
        [
            {"id": "deepseek-v4.1-flash", "provider": "codebuddy",
             "name": "codebuddy-name", "credits": "x0.11"},
            {"id": "qoder/deepseek-v4.1-flash", "provider": "qoder",
             "name": "qoder-name", "credits": "x0.99"},
        ],
        order={"deepseek-v4.1-flash": ["qoder/deepseek-v4.1-flash"]},
    )
    assert out[0]["name"] == "qoder-name"
    assert out[0]["credits"] == "x0.99"


def test_failover_models_sort_first():
    out = _agg(
        [
            {"id": "zzz", "provider": "codebuddy"},
            {"id": "aaa", "provider": "codebuddy"},
        ],
        order={"zzz": ["codebuddy/zzz"]},
    )
    assert [m["id"] for m in out] == ["zzz", "aaa"]


def test_empty_and_blank_ids_are_skipped():
    out = _agg([{"id": "", "provider": "codebuddy"},
                {"provider": "codebuddy"},
                {"id": "ok", "provider": "codebuddy"}])
    assert [m["id"] for m in out] == ["ok"]


def test_strip_known_prefix_only_strips_known_channels():
    assert _strip_known_prefix("qoder/glm-5.3", KNOWN) == "glm-5.3"
    assert _strip_known_prefix("glm-5.3", KNOWN) == "glm-5.3"
    # 不是已知通道的前缀不能切（模型可能自带斜杠）
    assert _strip_known_prefix("meta-llama/Llama-4", KNOWN) == "meta-llama/Llama-4"


# ---- 显式窗口档位：不被小窗口通道拉低 ----


def test_window_tier_overrides_min_across_channels():
    """实测 deepseek-v4.1-flash：codebuddy 报 1M、qoder 报 180k。

    取最小值会把目录压成 180k，用户明明跑得动长上下文，客户端却按 18 万
    就开始压缩。配置里写了 window_tier 就该按它对外表述。
    """
    out = _agg([{
        "id": "deepseek-v4.1-flash", "provider": "codebuddy",
        "max_input": 1000000, "window_tier": 600000,
    }, {
        "id": "qoder/deepseek-v4.1-flash", "provider": "qoder",
        "max_input": 180000,
    }])
    assert out[0]["max_input"] == 600000
    assert out[0]["context_window"] == 600000


def test_without_window_tier_min_still_applies():
    """没写 tier 时保持原口径：取最小值兜底。"""
    out = _agg([{
        "id": "m", "provider": "codebuddy", "max_input": 1000000,
    }, {
        "id": "qoder/m", "provider": "qoder", "max_input": 180000,
    }])
    assert out[0]["max_input"] == 180000


def test_window_tier_from_non_preferred_channel_still_wins():
    """tier 配在**非 preferred** 通道上时也必须生效（2026-12-04 线上 bug）。

    真实形状：``minimax-m4`` 的 ``window_tier`` 只写在 CodeBuddy 静态表那一条，
    而 ``model_order`` 里第一候选是 ``trae/minimax-m4``（更便宜），于是
    ``preferred`` 选中 trae 那条——它来自目录动态发现，**根本没有 window_tier
    字段**。旧实现只读 ``preferred.get("window_tier")``，恒为 None，配置里写得
    好好的 1M 直接失效，线上报 Trae 的封顶值 384000。

    同一个 bug 也压着 ``deepseek-v4.1-flash``（配了 600000、线上报 384000），
    说明这不是 M4 独有，而是「tier 配在静态表 + model_order 指向动态通道」这个
    组合的通病。
    """
    out = _agg(
        [{
            # preferred 由 order 决定：trae 排第一，且它没有 tier
            "id": "trae/minimax-m4", "provider": "trae",
            "max_input": 384000,
        }, {
            # 真正配了 tier 的是 codebuddy 这条（静态表来的）
            "id": "minimax-m4", "provider": "codebuddy",
            "max_input": 1000000, "window_tier": 1000000,
        }],
        order={"minimax-m4": ["trae/minimax-m4", "codebuddy/minimax-m4"]},
    )
    assert out[0]["max_input"] == 1000000, (
        f"tier 在非 preferred 通道上被忽略，实际 {out[0]['max_input']}")
    assert out[0]["context_window"] == 1000000


def test_window_tier_takes_max_when_channels_disagree():
    """多个通道都配了 tier 且不一致时取最大值：tier 是人工核过的能力承诺。"""
    out = _agg([{
        "id": "m", "provider": "codebuddy", "max_input": 1000000,
        "window_tier": 1000000,
    }, {
        "id": "qoder/m", "provider": "qoder", "max_input": 180000,
        "window_tier": 500000,
    }])
    assert out[0]["max_input"] == 1000000


def test_window_tier_ignored_when_invalid():
    for bad in (0, -1, True, "600k", None):
        out = _agg([{
            "id": "m", "provider": "codebuddy",
            "max_input": 1000000, "window_tier": bad,
        }, {
            "id": "qoder/m", "provider": "qoder", "max_input": 180000,
        }])
        assert out[0]["max_input"] == 180000, f"tier={bad!r} 不该生效"


# ---- 端到端：window_tier 必须活着走到聚合出口 ----
#
# 第一版就栽在这：tier 写进了 models_config.json，但 normalize_model_format
# 构造新 dict 时把它丢了，聚合里 preferred.get("window_tier") 恒为 None，
# 实测 /v1/models 仍是 180k。这类「字段在中途被丢」的 bug 光测聚合函数
# 抓不到，必须把 normalize 串进来。


def test_window_tier_survives_normalization():
    from buddy_proxy.web.model_list import normalize_model_format

    norm = normalize_model_format({
        "id": "deepseek-v4.1-flash",
        "maxInputTokens": 1000000,
        "window_tier": 600000,
    })
    assert norm["window_tier"] == 600000, "normalize 丢了 window_tier，配置等于没写"


def test_window_tier_end_to_end_through_normalize_and_aggregate():
    from buddy_proxy.web.model_list import normalize_model_format

    raw = [
        normalize_model_format({"id": "deepseek-v4.1-flash",
                                "maxInputTokens": 1000000,
                                "window_tier": 600000}),
        # 通道目录条目：小窗口，没 tier
        {"id": "qoder/deepseek-v4.1-flash", "provider": "qoder",
         "max_input": 180000},
    ]
    out = aggregate_models(
        raw,
        order={"deepseek-v4.1-flash": ["codebuddy/deepseek-v4.1-flash",
                                       "qoder/deepseek-v4.1-flash"]},
        known_providers=KNOWN,
    )
    assert out[0]["context_window"] == 600000
    assert out[0]["max_input"] == 600000


def test_providers_omits_stale_model_order_channels():
    """``model_order`` 里残留的通道不该出现在 ``providers``。

    来由（真实事故）：dumate 下线 ``deepseek-v4.1-flash`` 后，目录里已经没有
    它了，但 ``~/.buddy-proxy/settings.json`` 的 ``model_order`` 里还留着
    ``dumate/deepseek-v4.1-flash``。聚合逻辑原来**无条件**把 model_order 里的
    通道拉进 ``providers``，于是 ``/v1/models`` 仍宣称 dumate 提供这个模型——
    真去调用却报 ``invalid_model``。
    """
    entries = [
        {"id": "codebuddy/deepseek-v4.1-flash", "provider": "codebuddy",
         "name": "DeepSeek V4.1 Flash"},
        {"id": "trae/deepseek-v4.1-flash", "provider": "trae",
         "name": "DeepSeek V4.1 Flash"},
    ]
    order = {"deepseek-v4.1-flash": [
        "codebuddy/deepseek-v4.1-flash",
        "dumate/deepseek-v4.1-flash",     # ← 已下线，目录里没有
        "trae/deepseek-v4.1-flash",
    ]}
    out = aggregate_models(entries, order=order,
                           known_providers=frozenset({"codebuddy", "trae", "dumate"}))
    assert len(out) == 1
    got = out[0]["providers"]
    assert "dumate" not in got, f"已下线的通道不该出现: {got}"
    assert got == ["codebuddy", "trae"], f"顺序应保持 model_order 里的相对次序: {got}"


def test_providers_keeps_order_for_available_channels():
    """model_order 的候选顺序对**真实存在**的通道仍然生效。"""
    entries = [
        {"id": "a/m1", "provider": "a", "name": "M1"},
        {"id": "b/m1", "provider": "b", "name": "M1"},
        {"id": "c/m1", "provider": "c", "name": "M1"},
    ]
    order = {"m1": ["c/m1", "a/m1"]}
    out = aggregate_models(entries, order=order,
                           known_providers=frozenset({"a", "b", "c"}))
    assert out[0]["providers"] == ["c", "a", "b"]
