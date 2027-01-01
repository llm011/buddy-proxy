"""上下文窗口守卫：转发前按目标通道真实窗口截断历史，防上游 4026。

2026-11-25 实测：聚合模型 glm-5.4 对外声明 1M（来自 zcode），但 failover 落到
trae 时 trae 只有 116k，客户端按 1M 管理上下文不及时 compact，几百 k 的请求
直接撞上游 4026 ``context length has exceeded``。守卫在派发前按**当前候选
通道**的真实窗口预检截断——zcode 给全量，落到 trae 才截。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from buddy_proxy.core import context_guard as cg
from buddy_proxy.core.metrics import _safe_context_trace


@pytest.fixture(autouse=True)
def _clean_cache():
    cg.reset_cache()
    yield
    cg.reset_cache()


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------

def test_estimate_grows_with_content():
    """内容越多估算越大（单调性是截断决策成立的前提）。"""
    small = {"messages": [{"role": "user", "content": "hi"}]}
    big = {"messages": [{"role": "user", "content": "x" * 200000}]}
    assert cg.estimate_body_tokens(big) > cg.estimate_body_tokens(small) > 0


def test_estimate_handles_missing_messages():
    assert cg.estimate_body_tokens({}) == 0
    assert cg.estimate_body_tokens({"messages": None}) == 0


# ---------------------------------------------------------------------------
# 截断
# ---------------------------------------------------------------------------

def _msgs(n: int, size: int = 30000) -> list[dict]:
    """造 n 条大消息（每条 ~10k tokens 估算），用于触发截断。"""
    return [{"role": "user" if i % 2 == 0 else "assistant",
             "content": "x" * size} for i in range(n)]


def test_truncate_keeps_system_and_last():
    """截断只能丢中间历史：system 全保留、最后一条保留。"""
    body = {"messages": [
        {"role": "system", "content": "SYS-KEEP"},
        *_msgs(6, size=60000),   # 6 条 ~20k tokens 估算，合计 > 116k×0.88
        {"role": "user", "content": "LAST-KEEP"},
    ]}
    new, dropped = cg.truncate_body_for_window(body, 116000)
    assert dropped >= 1, "116k 窗口下 7 条大消息必须被截"
    roles = [m["role"] for m in new["messages"]]
    assert roles[0] == "system" and new["messages"][0]["content"] == "SYS-KEEP"
    assert new["messages"][-1]["content"] == "LAST-KEEP"
    assert cg.estimate_body_tokens(new) <= int(116000 * cg._SAFETY_RATIO) + 1


def test_truncate_does_not_mutate_original():
    """原 body 不能被改——failover 下一个更大窗口的通道要拿全量。"""
    body = {"messages": _msgs(8)}
    original_msgs = body["messages"]
    original_contents = [m["content"] for m in original_msgs]
    new, dropped = cg.truncate_body_for_window(body, 50000)
    assert dropped >= 1
    assert body["messages"] is original_msgs, "原 messages 列表对象不能被替换"
    assert [m["content"] for m in body["messages"]] == original_contents, \
        "原 messages 内容不能变"
    assert len(new["messages"]) < len(original_msgs)


def test_truncate_under_budget_is_noop():
    """没超预算时原样返回（同一对象引用，零开销）。"""
    body = {"messages": [{"role": "user", "content": "hi"}]}
    new, dropped = cg.truncate_body_for_window(body, 1_000_000)
    assert dropped == 0
    assert new is body, "未超预算应返回原 body 引用"


def test_truncate_single_message_is_noop():
    """只剩一条消息时不截（没法安全丢）。"""
    body = {"messages": [{"role": "user", "content": "x" * 500000}]}
    new, dropped = cg.truncate_body_for_window(body, 1000)
    assert dropped == 0
    assert new is body


def test_truncate_all_system_keeps_everything():
    """全是 system 时不截（宁可放行让上游判，也不丢系统提示）。"""
    body = {"messages": [{"role": "system", "content": "x" * 500000}]}
    new, dropped = cg.truncate_body_for_window(body, 1000)
    assert dropped == 0
    assert new is body


# ---------------------------------------------------------------------------
# 窗口获取（缓存 + 按需 refresh + 失败放行）
# ---------------------------------------------------------------------------

def test_get_window_caches_and_avoids_refresh_when_present():
    """models() 已带窗口时，不触发 refresh、直接命中缓存。"""
    class P:
        id = "trae"
        def models(self):
            return [{"id": "glm-5.4", "context_window": 116000}]
        def refresh_models(self):
            raise AssertionError("已有窗口不该触发 refresh")

    w1 = asyncio.run(cg.get_window(P(), "glm-5.4"))
    w2 = asyncio.run(cg.get_window(P(), "glm-5.4"))
    assert w1 == w2 == 116000


def test_get_window_refreshes_when_absent():
    """models() 没窗口时触发 refresh，refresh 后能取到。"""
    state = {"refreshed": False}

    class P:
        id = "trae"
        def models(self):
            if state["refreshed"]:
                return [{"id": "glm-5.4", "context_window": 116000}]
            return [{"id": "glm-5.4"}]
        def refresh_models(self):
            state["refreshed"] = True

    w = asyncio.run(cg.get_window(P(), "glm-5.4"))
    assert w == 116000
    assert state["refreshed"]


def test_get_window_none_skips_guard_no_failure():
    """拿不到窗口返回 None（放行），且记进 _NO_WINDOW 不再反复 refresh。"""
    calls = {"n": 0}

    class P:
        id = "ghost"
        def models(self):
            calls["n"] += 1
            return []
        def refresh_models(self):
            return []

    w1 = asyncio.run(cg.get_window(P(), "m"))
    w2 = asyncio.run(cg.get_window(P(), "m"))
    assert w1 is None and w2 is None
    # 第二次走 _NO_WINDOW 缓存，不应再调 models()/refresh
    assert ("ghost", "m") in cg._NO_WINDOW


def test_get_window_refresh_failure_does_not_block():
    """refresh 抛错时守卫放行，不把请求搞挂。"""
    class P:
        id = "boom"
        def models(self):
            return []
        def refresh_models(self):
            raise RuntimeError("upstream down")

    w = asyncio.run(cg.get_window(P(), "m"))
    assert w is None


def test_window_lookup_is_case_insensitive_on_model():
    class P:
        id = "trae"
        def models(self):
            return [{"id": "GLM-5.4", "context_window": 116000}]

    assert asyncio.run(cg.get_window(P(), "glm-5.4")) == 116000


# ---------------------------------------------------------------------------
# base64 多模态负载估算（避免把 4MB 图片错估成 1.3M tokens）
# ---------------------------------------------------------------------------

def test_measure_body_pure_text_regression():
    body = {
        "messages": [{"role": "user", "content": "你好，世界！" * 50}],
        "tools": [{"name": "read", "description": "Read a file"}],
        "system": "You are helpful.",
    }
    expected_lengths = {
        k: len(json.dumps(v, ensure_ascii=False, default=str))
        for k, v in body.items()
    }
    measured = cg.measure_body(body)
    assert measured["messages_length"] == expected_lengths["messages"]
    assert measured["tools_length"] == expected_lengths["tools"]
    assert measured["system_length"] == expected_lengths["system"]
    assert measured["raw_tokens"] == int(sum(expected_lengths.values()) / 3.0) + 1
    assert "media_count" not in measured
    assert "media_bytes" not in measured


def test_measure_body_anthropic_image_base64():
    b64 = "A" * 4_000_000
    body = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "describe this"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": b64},
                },
            ],
        }],
    }
    measured = cg.measure_body(body)
    assert measured["messages_length"] > 4_000_000
    assert measured["media_count"] == 1
    assert measured["media_bytes"] == 3_000_000
    # 约 2000（图片预算）+ 几十（JSON 包装与短文本），绝不能是 1.33M。
    assert 2000 <= measured["raw_tokens"] < 2100
    assert b64[:16] not in json.dumps(measured)


def test_measure_body_anthropic_document_base64_with_newlines():
    # 模拟 MIME 按 76 列换行且结尾带多个 CRLF 的 PDF base64。
    chunk = "B" * 76
    b64 = "\n".join([chunk] * 1000) + "\n==\r\n\r\n"
    body = {
        "messages": [{
            "role": "user",
            "content": [{
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": b64},
            }],
        }],
    }
    measured = cg.measure_body(body)
    assert measured["media_count"] == 1
    assert measured["media_bytes"] == (76 * 1000 + 2) * 3 // 4 - 2
    assert 2000 <= measured["raw_tokens"] < 2100


def test_measure_body_gemini_inline_data_requires_mime():
    b64 = "D" * 400_000
    no_mime = {"input": [{"parts": [{"inline_data": {"data": b64}}]}]}
    measured = cg.measure_body(no_mime)
    assert "media_count" not in measured
    assert measured["raw_tokens"] > 100_000


def test_measure_body_openai_image_url_and_responses_input_image():
    b64 = "C" * 500_000
    uri = f"data:image/png;base64,{b64}"
    body_dict = {
        "messages": [{
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": uri, "detail": "high"}}],
        }],
    }
    body_str = {
        "messages": [{
            "role": "user",
            "content": [{"type": "image_url", "image_url": uri}],
        }],
    }
    body_responses = {
        "input": [{
            "role": "user",
            "content": [{"type": "input_image", "image_url": uri}],
        }],
    }
    for body in (body_dict, body_str, body_responses):
        measured = cg.measure_body(body)
        assert measured["media_count"] == 1
        assert measured["media_bytes"] == 375_000
        assert 2000 <= measured["raw_tokens"] < 2100


def test_measure_body_gemini_inline_data():
    b64 = "D" * 400_000
    for body in (
        {"contents": [], "input": [{"parts": [{"inlineData": {"mimeType": "image/jpeg", "data": b64}}]}]},
        {"input": [{"parts": [{"inline_data": {"mime_type": "image/webp", "data": b64}}]}]},
    ):
        measured = cg.measure_body(body)
        assert measured["media_count"] == 1
        assert measured["media_bytes"] == 300_000
        assert 2000 <= measured["raw_tokens"] < 2100


def test_measure_body_nested_tool_result_data_uri():
    b64 = "E" * 300_000
    body = {
        "messages": [{
            "role": "tool",
            "content": f"screenshot captured: data:image/png;charset=binary;base64,{b64} done.",
        }],
    }
    measured = cg.measure_body(body)
    assert measured["media_count"] == 1
    assert measured["media_bytes"] == 225_000
    assert 2000 <= measured["raw_tokens"] < 2100


def test_measure_body_mixed_large_text_and_image():
    text = "lorem ipsum " * 25_000  # 300k 字符 ≈ 100k tokens
    b64 = "F" * 4_000_000
    body = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}},
            ],
        }],
    }
    measured = cg.measure_body(body)
    assert measured["media_count"] == 1
    expected_text_only = cg.measure_body({
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}},
            ],
        }],
    })["raw_tokens"]
    assert measured["raw_tokens"] == expected_text_only + cg._MEDIA_TOKEN_BUDGET
    assert 100_000 < measured["raw_tokens"] < 105_000


def test_measure_body_short_data_uri_not_treated_as_media():
    body = {
        "messages": [{
            "role": "user",
            "content": 'Example: "data:image/png;base64,abc" and "data:image/png;base64,iVBORw0KGgo="',
        }],
    }
    measured = cg.measure_body(body)
    assert "media_count" not in measured
    assert "media_bytes" not in measured
    expected_len = len(json.dumps(body["messages"], ensure_ascii=False, default=str))
    assert measured["raw_tokens"] == int(expected_len / 3.0) + 1


def test_measure_body_structured_block_with_prose_not_stripped():
    fake = "A" * 300 + " this is actually prose with spaces " * 1000
    body = {
        "messages": [{
            "role": "user",
            "content": {"type": "image", "source": {"type": "base64", "data": fake}},
        }],
    }
    measured = cg.measure_body(body)
    assert "media_count" not in measured
    expected_len = len(json.dumps(body["messages"], ensure_ascii=False, default=str))
    assert measured["raw_tokens"] == int(expected_len / 3.0) + 1


def test_measure_body_shared_ref_and_cycle():
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "G" * 1000}}
    measured = cg.measure_body({"messages": [{"role": "user", "content": [img, img]}]})
    assert measured["media_count"] == 2
    assert measured["raw_tokens"] >= 4000

    cyclic: dict = {"role": "user", "content": "ok"}
    cyclic["self"] = cyclic
    measured_cyclic = cg.measure_body({"messages": [cyclic]})
    assert measured_cyclic["raw_tokens"] > 0


def test_preflight_and_metrics_keep_media_fields_only_when_present():
    b64 = "H" * 1024
    with_media = cg.measure_body({
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
    })
    snap_media = cg.preflight(with_media, "p", "m", "openai", 100_000)
    assert snap_media["media_count"] == 1
    assert snap_media["media_bytes"] == 768
    sanitized = _safe_context_trace([snap_media])[0]
    assert sanitized["media_count"] == 1
    assert sanitized["media_bytes"] == 768

    plain = cg.measure_body({"messages": [{"role": "user", "content": "hi"}]})
    snap_plain = cg.preflight(plain, "p", "m", "openai", 100_000)
    assert "media_count" not in snap_plain
    assert "media_bytes" not in snap_plain


def test_measure_body_7_4mb_benchmark():
    body = {
        "messages": [
            {"role": "user", "content": "hello world " * 10_000},
            {
                "role": "user",
                "content": [{
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "I" * 4_000_000},
                }],
            },
            {
                "role": "tool",
                "content": f"img=data:image/jpeg;base64,{'J' * 3_400_000} ok",
            },
        ],
    }
    t0 = time.perf_counter()
    measured = cg.measure_body(body)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert measured["media_count"] == 2
    assert measured["messages_length"] > 7_400_000
    # 120k 文本 (~40k tokens) + 2 张图 (4000 tokens)
    assert 43_000 < measured["raw_tokens"] < 46_000
    assert elapsed_ms < 500, f"7.4MB 测量耗时过长: {elapsed_ms:.1f}ms"

    # 对抗输入：大量重复 data: 头不应引发正则回溯爆炸。
    adv_body = {"messages": [{"role": "user", "content": "data:image/png;x=y;z=w " * 100_000}]}
    t1 = time.perf_counter()
    adv_measured = cg.measure_body(adv_body)
    adv_ms = (time.perf_counter() - t1) * 1000
    assert "media_count" not in adv_measured
    assert adv_ms < 500, f"对抗输入耗时过长: {adv_ms:.1f}ms"
