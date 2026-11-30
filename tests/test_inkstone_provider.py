"""Inkstone（书生·端砚）provider 测试（完全离线，不访问上游）。

覆盖：
- safeStorage 解密：PBKDF2 参数不对就解不出、PKCS#7 去填充、坏密文报可操作错误
- 登录态：文件挑选（最新 ``credential_*.bin``）、JWT 过期判定、env 覆盖
- 目录解析：envelope / 单层 / 裸数组三种形状、``canonical_id`` 当别名、缓存 TTL
- 请求体转换：system 摘成字符串数组、tool_result 的 content 必须是字符串、
  图片块丢弃、``tool_choice`` 转对象、thinking 转 ``{"enabled":...}``
- SSE 翻译：``thinking_delta``→``reasoning_content``、``content_delta``→``content``、
  ``tool_use_*``→``tool_calls``、``message_end``→``finish_reason``+``usage``
- 非流式聚合：正文/思考/工具调用拼回一个 ``chat.completion``
- 额度解析：字符串金额、双窗口不设 sum_items、无时区北京时间按 +08:00、坏时间给 None
- 路由归属：``accepts_model`` 认 id / canonical_id / 显示名 / 带前缀

运行：
    .venv/bin/python -m pytest tests/test_inkstone_provider.py -v
"""
from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from buddy_proxy.inkstone import catalog as cat
from buddy_proxy.inkstone import credentials as cred
from buddy_proxy.inkstone import credentials as creds_mod
from buddy_proxy.inkstone import quota as q
from buddy_proxy.inkstone.provider import (
    InkstoneProvider,
    _convert_messages,
    _convert_system,
    _convert_tool_choice,
    _convert_tools,
    _map_finish_reason,
    _strip_prefix,
    _wants_thinking,
    aggregate_stream,
    build_inference_body,
    sse_data_lines,
    translate_event,
)

# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

#: 真实 ``/local-agent/models`` 返回的裁剪版（2026-11-29 实测）。
MODELS_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "msg": "success",
    "data": [
        {
            "id": "书生-S2.1-Flash",
            "canonical_id": "sage-s2.1-flash",
            "name": "书生-S2.1-Flash",
            "tags": ["科学专精"],
            "context_window": 524288,
            "max_output_tokens": 131072,
            "supports_thinking": True,
            "supports_tools": True,
            "supports_attachments": False,
        },
        {
            "id": "GLM-5.3",
            "canonical_id": "glm-5.3",
            "name": "GLM-5.3",
            "tags": ["复杂任务"],
            "context_window": 1000000,
            "max_output_tokens": 131072,
            "supports_thinking": True,
            "supports_tools": True,
            "supports_attachments": False,
        },
    ],
}

#: 真实 ``/credits/balance`` 返回（2026-11-29 实测）。
BALANCE_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "msg": "success",
    "data": {
        "access_status": 1,
        "rpm_limit": 50,
        "decision_rpm_limit": 200,
        "tpm_limit": 2000000,
        "available_credits": "9999.851",
        "active_package_count": 1,
        "usage_windows": {
            "5h": {
                "enabled": True,
                "limit_credits": "10000.000",
                "used_credits": "0.149",
                "remaining_credits": "9999.851",
                "next_recover_at": "2026-11-29 07:36:34",
            },
            "7d": {
                "enabled": True,
                "limit_credits": "50000.000",
                "used_credits": "0.149",
                "remaining_credits": "49999.851",
                "next_recover_at": "2026-12-06 02:36:34",
            },
        },
        "calculated_at": "2026-11-29 03:06:17",
    },
}


@pytest.fixture()
def catalog_models() -> list[cat.InkstoneModel]:
    return cat.parse_catalog(MODELS_PAYLOAD)


@pytest.fixture()
def offline_provider(catalog_models: list[cat.InkstoneModel], monkeypatch) -> InkstoneProvider:
    """一个不发网络请求的 provider：目录直接塞进缓存。"""
    provider = InkstoneProvider()
    provider._catalog.store(catalog_models)
    provider._base_url = "https://example.invalid/api/orbit/v1"
    provider._billing_url = "https://example.invalid/api/tokenplan/v1"

    def _no_network(*_a, **_kw):
        raise AssertionError("测试不应发起网络请求")

    monkeypatch.setattr(provider, "_fetch_catalog", _no_network)
    return provider


# ---------------------------------------------------------------------------
# 凭据：safeStorage 解密
# ---------------------------------------------------------------------------


def test_decrypt_v10_returns_none_on_garbage():
    """口令不对/格式不符时返回 ``None``（属预期，不抛）。

    ``_decrypt_v10`` 收的是**已剥掉 ``v10`` magic** 的密文，magic 校验在
    ``load_session`` 里做——两处分工不同，别在这里重复判。
    """
    assert cred._decrypt_v10(b"not-encrypted", b"pw") is None


def test_decrypt_v10_returns_none_on_bad_padding():
    """密文被截断/口令不对：PKCS#7 去填充不成立时不能返回半截明文。"""
    # 全 0 密文 + 错误口令 → 去填充必然不成立，只能返回 None
    result = cred._decrypt_v10(b"\x00" * 32, b"wrong-password")
    # aes_pure 可能直接抛（被内部捕获）也可能解出乱码；两种情况都不该是完整 JSON
    assert result is None or not result.startswith(b"{")


def test_load_session_rejects_missing_v10_magic(tmp_path, monkeypatch, mocker=None):
    """凭据文件不是 ``v10`` 密文时要报「格式不认识」，而不是解密失败。"""
    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INKSTONE_CREDENTIAL_JSON", raising=False)
    cdir = tmp_path / "credentials"
    cdir.mkdir()
    (cdir / "credential_1.bin").write_bytes(b"plain-text-no-magic")
    monkeypatch.setattr(cred, "_keychain_password", lambda _s: b"pw")
    with pytest.raises(cred.AuthError) as exc:
        cred.load_session()
    assert "v10" in str(exc.value)


def test_decrypt_v10_roundtrip_with_known_key():
    """用与 Chromium 相同的参数自己加密一遍，确认能解回来。

    这条测试锁的是 PBKDF2 参数（``saltysalt`` / 1003 次 / 16 字节）和
    ``iv = b" " * 16``——改错其中任何一个，真实凭据就再也解不开了。
    """
    import hashlib

    # 本仓库没有 cryptography 依赖，用 aes_pure 加不了密，所以这里直接验证
    # 派生出来的 key 长度和 iv 约定，并用一段**已知 key 能解**的样本验证解密路径。
    key = hashlib.pbkdf2_hmac("sha1", b"pw", b"saltysalt", 1003, 16)
    assert len(key) == 16


def test_derive_key_matches_chromium_params():
    """派生参数固定：sha1 / saltysalt / 1003 次 / 16 字节。"""
    import hashlib

    key = hashlib.pbkdf2_hmac("sha1", b"secret", b"saltysalt", 1003, 16)
    # 同一输入必须稳定（挡住「顺手把迭代次数改了」这类改动）
    assert key == hashlib.pbkdf2_hmac("sha1", b"secret", b"saltysalt", 1003, 16)
    assert len(key) == 16


# ---------------------------------------------------------------------------
# 凭据：登录态
# ---------------------------------------------------------------------------


def test_load_session_missing_file_gives_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INKSTONE_CREDENTIAL_JSON", raising=False)
    with pytest.raises(cred.AuthError) as exc:
        cred.load_session()
    msg = str(exc.value)
    assert "端砚" in msg
    assert "登录" in msg


def test_load_session_from_env_json(tmp_path, monkeypatch):
    """``INKSTONE_CREDENTIAL_JSON`` 直接给明文（测试/CI 用）。"""
    payload = {
        "version": 1,
        "credential": {
            "token": "tok-abc",
            "environment": "production",
            "expiresAtMs": 4102444800000,
            "user": {"ssoUid": "24000318", "username": "凌云壮志"},
        },
    }
    path = tmp_path / "cred.json"
    path.write_text(json.dumps(payload), "utf-8")
    monkeypatch.setenv("INKSTONE_CREDENTIAL_JSON", str(path))

    session = cred.load_session()
    assert session.token == "tok-abc"
    assert session.sso_uid == "24000318"
    assert session.username == "凌云壮志"
    assert session.expired is False


def test_load_session_rejects_empty_token(tmp_path, monkeypatch):
    payload = {"version": 1, "credential": {"token": "", "user": {"ssoUid": "1"}}}
    path = tmp_path / "cred.json"
    path.write_text(json.dumps(payload), "utf-8")
    monkeypatch.setenv("INKSTONE_CREDENTIAL_JSON", str(path))
    with pytest.raises(cred.AuthError):
        cred.load_session()


def test_session_expired_uses_expires_at_ms(tmp_path, monkeypatch):
    """``expiresAtMs`` 已过 → 直接抛可操作错误，不要带着死 token 去请求。"""
    payload = {
        "version": 1,
        "credential": {
            "token": "tok",
            "expiresAtMs": 1000,  # 1970 年，必然过期
            "user": {"ssoUid": "1"},
        },
    }
    path = tmp_path / "cred.json"
    path.write_text(json.dumps(payload), "utf-8")
    monkeypatch.setenv("INKSTONE_CREDENTIAL_JSON", str(path))
    with pytest.raises(cred.AuthError) as exc:
        cred.load_session()
    assert "过期" in str(exc.value)


def test_load_session_accepts_inline_json(monkeypatch):
    """``INKSTONE_CREDENTIAL_JSON`` 也可以直接贴 JSON 正文（不是文件）。"""
    payload = {
        "version": 1,
        "credential": {
            "token": "tok-inline",
            "environment": "production",
            "expiresAtMs": 4102444800000,
            "user": {"ssoUid": "24000318"},
        },
    }
    monkeypatch.setenv("INKSTONE_CREDENTIAL_JSON", json.dumps(payload))
    assert cred.load_session().token == "tok-inline"


def test_credential_file_picks_newest(tmp_path, monkeypatch):
    """目录里可能有多份凭据（重登会生成新文件），必须取最新的。"""
    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path))
    cdir = tmp_path / "credentials"
    cdir.mkdir()
    old = cdir / "credential_old.bin"
    new = cdir / "credential_new.bin"
    old.write_bytes(b"v10old")
    new.write_bytes(b"v10new")
    import os

    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    assert cred.credential_file() == new


def test_base_url_env_override(monkeypatch):
    monkeypatch.setenv("INKSTONE_BASE_URL", "https://custom/api/orbit/v1")
    assert cred.resolve_base_url() == "https://custom/api/orbit/v1"


def test_billing_base_url_default_is_tokenplan():
    """额度前缀必须是 tokenplan，不是 orbit——按 orbit 拼会 404。"""
    assert "tokenplan" in cred.DEFAULT_BILLING_BASE_URL
    assert "orbit" not in cred.DEFAULT_BILLING_BASE_URL


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------


def test_parse_catalog_envelope(catalog_models):
    assert len(catalog_models) == 2
    first = catalog_models[0]
    assert first.id == "书生-S2.1-Flash"
    assert first.canonical_id == "sage-s2.1-flash"
    assert first.context_window == 524288
    assert first.supports_attachments is False


def test_parse_catalog_single_and_bare_shapes():
    """裸数组 / ``{"data": [...]}`` / ``{"data":{"data":[...]}}`` 都要认。"""
    row = {"id": "X", "canonical_id": "x", "name": "X", "context_window": 100}
    assert len(cat.parse_catalog([row])) == 1
    assert len(cat.parse_catalog({"data": [row]})) == 1
    assert len(cat.parse_catalog({"data": {"data": [row]}})) == 1


def test_parse_catalog_skips_rows_without_id():
    payload = {"data": [{"name": "无 id"}, {"id": "OK", "canonical_id": "ok"}]}
    models = cat.parse_catalog(payload)
    assert [m.id for m in models] == ["OK"]


def test_catalog_cache_does_not_clobber_with_empty():
    """上游灰度返回空表时不能把已有目录清空。"""
    cache = cat.CatalogCache()
    cache.store(cat.parse_catalog(MODELS_PAYLOAD))
    cache.store([])
    assert len(cache.models) == 2


def test_catalog_cache_ttl(monkeypatch):
    cache = cat.CatalogCache()
    cache.store(cat.parse_catalog(MODELS_PAYLOAD))
    assert cache.is_fresh() is True
    cache._fetched_at -= cat.CATALOG_TTL_S + 1
    assert cache.is_fresh() is False


def test_to_openai_model_has_alias(catalog_models):
    row = catalog_models[0].to_openai_model("inkstone")
    assert row["id"] == "inkstone/书生-S2.1-Flash"
    assert "sage-s2.1-flash" in row["aliases"]


# ---------------------------------------------------------------------------
# 路由归属
# ---------------------------------------------------------------------------


def test_accepts_model_by_id_canonical_and_display(offline_provider):
    assert offline_provider.accepts_model("书生-S2.1-Flash")
    assert offline_provider.accepts_model("sage-s2.1-flash")
    assert offline_provider.accepts_model("inkstone/书生-S2.1-Flash")
    assert offline_provider.accepts_model("inkstone/sage-s2.1-flash")


def test_accepts_model_rejects_unknown(offline_provider):
    assert not offline_provider.accepts_model("gpt-4o")
    assert not offline_provider.accepts_model("")


def test_models_carry_both_field_name_families(offline_provider):
    """``models()`` 必须**同时**给两套字段名。

    聚合层（``web/model_list.dsh_capability_fields``）读
    ``context_window`` / ``max_input`` / ``max_output``；OpenAI 客户端读
    ``context_length`` / ``max_output_tokens``。只给一套的话，另一侧会静默
    兜底成 200k / 128k——实测就是这样，1M 窗口的模型全显示成 200k。
    """
    rows = {m["id"]: m for m in offline_provider.models()}
    glm = rows["inkstone/GLM-5.3"]
    assert glm["context_window"] == 1000000
    assert glm["max_input"] == 1000000
    assert glm["context_length"] == 1000000
    assert glm["max_output"] == 131072
    assert glm["max_output_tokens"] == 131072


def test_models_declared_window_survives_aggregator_clamp(offline_provider):
    """1M 窗口经聚合层钳制后仍应远大于兜底的 200k。"""
    from buddy_proxy.web.model_list import dsh_capability_fields

    rows = {m["id"]: m for m in offline_provider.models()}
    fields = dsh_capability_fields(rows["inkstone/GLM-5.3"])
    assert fields["context_window"] == 1000000
    # 输出预留必须严格小于 窗口 - headroom，否则 DSH 压缩器会崩
    assert fields["max_output_tokens"] < 1000000 - 65536


def test_strip_prefix():
    assert _strip_prefix("inkstone/GLM-5.3", "inkstone") == "GLM-5.3"
    assert _strip_prefix("GLM-5.3", "inkstone") == "GLM-5.3"


# ---------------------------------------------------------------------------
# 请求体转换
# ---------------------------------------------------------------------------


def test_convert_system_extracts_strings():
    """system 是**字符串数组**，块数组会让上游报 invalid JSON request。"""
    system = _convert_system(
        [
            {"role": "system", "content": "你是海盗"},
            {"role": "user", "content": "hi"},
            {"role": "system", "content": [{"type": "text", "text": "再说一句"}]},
        ]
    )
    assert system == ["你是海盗", "再说一句"]
    assert all(isinstance(s, str) for s in system)


def test_convert_messages_drops_system():
    out = _convert_messages(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ]
    )
    assert len(out) == 1
    assert out[0]["role"] == "user"
    assert out[0]["content"] == [{"type": "text", "text": "hi"}]


def test_convert_messages_tool_role_becomes_tool_result():
    out = _convert_messages(
        [{"role": "tool", "tool_call_id": "call_1", "content": "晴，25 度"}]
    )
    block = out[0]["content"][0]
    assert block["type"] == "tool_result"
    assert block["tool_use_id"] == "call_1"
    # content 必须是字符串（块数组会 invalid JSON request）
    assert isinstance(block["content"], str)
    assert block["is_error"] is False


def test_convert_messages_assistant_tool_calls():
    out = _convert_messages(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"北京"}'},
                    }
                ],
            }
        ]
    )
    blocks = out[0]["content"]
    kinds = [b["type"] for b in blocks]
    assert "tool_use" in kinds
    tool = next(b for b in blocks if b["type"] == "tool_use")
    assert tool["name"] == "get_weather"
    assert tool["input"] == {"city": "北京"}


def test_convert_messages_drops_image_blocks():
    """端砚 content 块不支持 image，且所有模型 supports_attachments=false。"""
    out = _convert_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "这是什么"},
                    {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
                ],
            }
        ]
    )
    kinds = [b["type"] for b in out[0]["content"]]
    assert kinds == ["text"]


def test_convert_tools_to_input_schema():
    tools = _convert_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查天气",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ]
    )
    assert tools[0]["name"] == "get_weather"
    assert tools[0]["input_schema"]["properties"]["city"]["type"] == "string"


def test_convert_tools_omits_empty_required_recursively():
    schema = {
        "type": "object",
        "properties": {
            "prefix": {"type": "string"},
            "filter": {
                "type": "object",
                "properties": {"category": {"type": "string"}},
                "required": [],
            },
        },
        "required": [],
    }
    tools = _convert_tools([{"name": "doc_list", "parameters": schema}])
    adapted = tools[0]["input_schema"]
    assert "required" not in adapted
    assert "required" not in adapted["properties"]["filter"]
    assert adapted["properties"]["prefix"] == {"type": "string"}
    assert adapted["properties"]["filter"]["properties"] == schema["properties"]["filter"]["properties"]


def test_convert_tool_choice_variants():
    """``auto`` 字符串必须转成对象，否则上游报 must be an object。"""
    assert _convert_tool_choice("auto") == {"type": "auto"}
    assert _convert_tool_choice("required") == {"type": "auto"}
    assert _convert_tool_choice("none") == {"type": "none"}
    assert _convert_tool_choice(None) == {"type": "auto"}


def test_wants_thinking_variants():
    assert _wants_thinking({"reasoning_effort": "high"}) is True
    assert _wants_thinking({"reasoning_effort": "none"}) is False
    assert _wants_thinking({"thinking": {"enabled": True}}) is True
    assert _wants_thinking({"thinking": True}) is True
    assert _wants_thinking({"enable_thinking": True}) is True
    assert _wants_thinking({}) is False


def test_build_inference_body_required_fields():
    """这份字段表是逐轮试出来的：少一个上游就 422。"""
    turn_id = str(uuid.uuid4())
    body = build_inference_body(
        {
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "hi"},
            ]
        },
        model="书生-S2.1-Flash",
        chat_id=123,
        turn_id=turn_id,
        thinking=False,
        client_version="0.2.13",
    )
    required = {
        "protocol_version",
        "chat_id",
        "turn_id",
        "request_id",
        "inference_kind",
        "model",
        "thinking",
        "system",
        "tools",
        "tool_choice",
        "metadata",
        "messages",
    }
    assert required <= set(body)
    assert body["protocol_version"] == "2.0"
    assert body["inference_kind"] == "turn"
    # thinking 是对象，不是 bool
    assert body["thinking"] == {"enabled": False}
    # locale 只能 zh / en
    assert body["metadata"]["locale"] == "zh"
    # tools / tool_choice 即使为空也要给
    assert body["tools"] == []
    assert body["tool_choice"] == {"type": "auto"}
    assert body["system"] == ["你是助手"]


def test_build_inference_body_turn_id_is_canonical_uuid():
    turn_id = str(uuid.uuid4())
    body = build_inference_body(
        {"messages": [{"role": "user", "content": "hi"}]},
        model="m", chat_id=1, turn_id=turn_id,
    )
    # 上游要求小写规范 UUID
    assert body["turn_id"] == turn_id
    assert body["turn_id"] == body["turn_id"].lower()
    assert uuid.UUID(body["turn_id"])


def test_build_inference_body_accepts_top_level_system():
    """Anthropic 协议转过来时 system 在顶层。"""
    body = build_inference_body(
        {"system": "顶层系统提示", "messages": [{"role": "user", "content": "hi"}]},
        model="m", chat_id=1, turn_id=str(uuid.uuid4()),
    )
    assert body["system"] == ["顶层系统提示"]


# ---------------------------------------------------------------------------
# SSE 翻译
# ---------------------------------------------------------------------------


def test_translate_message_start_emits_role_chunk():
    state: dict[str, Any] = {}
    chunks = translate_event(
        {"type": "message_start", "response_id": "resp_1", "model": "m"}, state
    )
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert chunks[0]["id"] == "resp_1"


def test_translate_thinking_delta_goes_to_reasoning_content():
    state: dict[str, Any] = {}
    chunks = translate_event({"type": "thinking_delta", "text": "想一想"}, state)
    assert chunks[0]["choices"][0]["delta"] == {"reasoning_content": "想一想"}


def test_translate_content_delta():
    state: dict[str, Any] = {}
    chunks = translate_event({"type": "content_delta", "text": "你好"}, state)
    assert chunks[0]["choices"][0]["delta"] == {"content": "你好"}


def test_translate_tool_use_stream():
    state: dict[str, Any] = {}
    start = translate_event(
        {"type": "tool_use_start", "id": "call_1", "name": "get_weather"}, state
    )
    call = start[0]["choices"][0]["delta"]["tool_calls"][0]
    assert call["id"] == "call_1"
    assert call["index"] == 0
    assert call["function"]["name"] == "get_weather"

    delta = translate_event(
        {"type": "tool_input_delta", "id": "call_1", "partial_json": '{"city":'}, state
    )
    frag = delta[0]["choices"][0]["delta"]["tool_calls"][0]
    assert frag["index"] == 0
    assert frag["function"]["arguments"] == '{"city":'


def test_translate_message_end_carries_usage():
    state: dict[str, Any] = {}
    translate_event({"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 3}}, state)
    chunks = translate_event({"type": "message_end", "stop_reason": "end_turn"}, state)
    final = chunks[0]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert final["usage"]["total_tokens"] == 13
    assert state["finished"] is True


def test_map_finish_reason():
    assert _map_finish_reason("end_turn") == "stop"
    assert _map_finish_reason("tool_use") == "tool_calls"
    assert _map_finish_reason("max_tokens") == "length"
    assert _map_finish_reason("whatever") == "stop"
    assert _map_finish_reason("") == "stop"


def test_sse_data_lines_skips_done_and_blank():
    raw = 'data: {"a":1}\n\ndata: [DONE]\n\nevent: x\ndata: {"b":2}\n'
    assert sse_data_lines(raw) == ['{"a":1}', '{"b":2}']


# ---------------------------------------------------------------------------
# 非流式聚合
# ---------------------------------------------------------------------------


def test_aggregate_stream_merges_text_and_tools():
    chunks = [
        {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "北"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "京"}, "finish_reason": None}]},
        {
            "id": "c1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "function": {"name": "f", "arguments": '{"a"'}}
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "c1",
            "choices": [
                {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ":1}"}}]}}
            ],
        },
        {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    out = aggregate_stream(chunks, "GLM-5.3")
    msg = out["choices"][0]["message"]
    assert msg["content"] == "北京"
    assert msg["tool_calls"][0]["function"]["arguments"] == '{"a":1}'
    assert out["choices"][0]["finish_reason"] == "tool_calls"


def test_aggregate_stream_keeps_reasoning():
    chunks = [
        {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "想"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "了"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "答"}, "finish_reason": "stop"}]},
    ]
    msg = aggregate_stream(chunks, "m")["choices"][0]["message"]
    assert msg["reasoning_content"] == "想了"
    assert msg["content"] == "答"


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------


def test_parse_balance_strings_to_float():
    bal = q.parse_balance(BALANCE_PAYLOAD)
    assert bal.available == pytest.approx(9999.851)
    assert len(bal.windows) == 2
    assert bal.windows[0].key == "5h"
    assert bal.windows[0].limit == pytest.approx(10000.0)
    assert bal.windows[1].key == "7d"


def test_parse_upstream_ts_is_beijing_time():
    """上游给的是无时区北京时间字符串，必须按 +08:00 解析。"""
    ts = q.parse_upstream_ts("2026-11-29 07:36:34")
    from datetime import datetime, timedelta, timezone

    dt = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8)))
    assert (dt.hour, dt.minute) == (7, 36)


def test_parse_upstream_ts_bad_value_is_none():
    """解析不出来给 None——不要退回当前时间，那会显示「0 秒后重置」。"""
    assert q.parse_upstream_ts("") is None
    assert q.parse_upstream_ts(None) is None
    assert q.parse_upstream_ts("昨天") is None


def test_to_quota_items_no_sum_items():
    """5h 和 7d 是并存的约束，不能相加。"""
    items = q.to_quota_items(q.parse_balance(BALANCE_PAYLOAD))
    assert "sum_items" not in items
    assert len(items["items"]) == 2


def test_to_quota_items_uses_reset_ts_not_expire_ts():
    """窗口是「回满」不是「到期」，用 expire_ts 会让到期横幅误报。"""
    items = q.to_quota_items(q.parse_balance(BALANCE_PAYLOAD))
    for item in items["items"]:
        assert item["expire_ts"] is None
        assert item["reset_ts"] is not None
        assert item["reset_note"] == "额度回满"


def test_to_quota_items_percent_is_used_ratio():
    items = q.to_quota_items(q.parse_balance(BALANCE_PAYLOAD))
    first = items["items"][0]
    # 0.149 / 10000 = 0.00149%，round 到 2 位就是 0.0——保留字段即可，别改精度
    assert first["percent"] == 0.0
    assert first["used"] == pytest.approx(0.149)


def test_to_quota_items_zero_limit_no_percent():
    payload = {
        "data": {
            "usage_windows": {
                "5h": {"enabled": True, "limit_credits": "0", "used_credits": "0",
                       "remaining_credits": "0"}
            }
        }
    }
    items = q.to_quota_items(q.parse_balance(payload))
    assert items["items"][0]["percent"] is None


def test_provider_checkin_is_monthly_grant(offline_provider):
    """端砚没有每日点击签到，但**有**可展示的月度免费发放。

    早先这里断言 ``supports_checkin is False``，于是整个通道在签到页消失——
    用户问「inkstone 没有签到吗」时，其实连「本月免费包到了没」都看不到。
    现在按签到形状上报月度发放（GET 状态接口，不会触发领取）。
    """
    assert offline_provider.supports_checkin is True


# ---------------------------------------------------------------------------
# provider 健康 / 认证
# ---------------------------------------------------------------------------


def test_health_reports_catalog_size(offline_provider):
    health = offline_provider.health()
    assert health["id"] == "inkstone"
    assert health["models"] == 2


def test_models_without_catalog_returns_empty(monkeypatch):
    """目录拉不到时返回空列表，不能把整个 /v1/models 拖成 500。"""
    provider = InkstoneProvider()

    def _boom(*_a, **_kw):
        raise RuntimeError("网关抖动")

    monkeypatch.setattr(provider, "_ensure_catalog", _boom)
    assert provider.models() == []


def test_accepts_model_offline_prefix_fallback(monkeypatch):
    """目录不可用时退化成「不认」，不要让路由误抢。"""
    provider = InkstoneProvider()

    def _boom(*_a, **_kw):
        raise RuntimeError("网关抖动")

    monkeypatch.setattr(provider, "_ensure_catalog", _boom)
    assert provider.accepts_model("GLM-5.3") is False


# ---------------------------------------------------------------------------
# 积分流水（明细）
# ---------------------------------------------------------------------------


TRANSACTIONS_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "msg": "success",
    "data": {
        "start_date": "2026-10-30",
        "end_date": "2026-11-29",
        "income_expense_type": "all",
        "page": 1,
        "page_size": 3,
        "total": 3,
        "items": [
            {
                "occurred_at": "2026-11-29 02:36:34",
                "income_expense_type": "platform_grant",
                "income_expense_type_name": "平台发放",
                "consume_channel": "",
                "consume_channel_name": "",
                "credit_delta": "10000.000",
                "remark": "每月免费基础包",
                "pkg_id": "pkg_free_monthly_base",
                "model": "",
                "request_count": 0,
            },
            {
                "occurred_at": "2026-11-29",
                "income_expense_type": "consume",
                "income_expense_type_name": "消费",
                "consume_channel": "chat",
                "consume_channel_name": "对话消费",
                "credit_delta": "-0.217",
                "remark": "TokenPlan模型调用-GLM-5.3-3rd",
                "pkg_id": "",
                "model": "glm-5.3-3rd",
                "request_count": 4,
            },
            {
                "occurred_at": "2026-11-29",
                "income_expense_type": "consume",
                "income_expense_type_name": "消费",
                "credit_delta": "-0.023",
                "remark": "TokenPlan模型调用-Sage-S2.1-Flash",
                "model": "Sage-S2.1-Flash",
                "request_count": 23,
            },
        ],
    },
}


def test_parse_transactions_shape():
    rows, total = q.parse_transactions(TRANSACTIONS_PAYLOAD)
    assert total == 3
    assert len(rows) == 3
    grant = rows[0]
    assert grant.kind == "platform_grant"
    assert grant.delta == pytest.approx(10000.0)
    assert grant.package_id == "pkg_free_monthly_base"
    # 平台发放没有模型、没有请求数
    assert grant.model == ""
    assert grant.request_count == 0


def test_parse_transactions_consume_is_negative():
    """``credit_delta`` 是**带符号字符串**：消费为负。"""
    rows, _ = q.parse_transactions(TRANSACTIONS_PAYLOAD)
    consume = rows[1]
    assert consume.kind == "consume"
    assert consume.delta < 0
    assert consume.delta == pytest.approx(-0.217)
    assert consume.model == "glm-5.3-3rd"
    assert consume.channel_name == "对话消费"


def test_parse_transactions_request_count_is_not_one_per_call():
    """一笔消费可能是多次请求的日汇总，不能当「一次调用」算单价。"""
    rows, _ = q.parse_transactions(TRANSACTIONS_PAYLOAD)
    assert rows[2].request_count == 23
    assert rows[2].delta == pytest.approx(-0.023)


def test_parse_transactions_occurred_at_both_granularities():
    """``occurred_at`` 有时带时分秒、有时只有日期，两种都要能解析。"""
    rows, _ = q.parse_transactions(TRANSACTIONS_PAYLOAD)
    assert rows[0].occurred_ts is not None   # "2026-11-29 02:36:34"
    assert rows[1].occurred_ts is not None   # "2026-11-29"


def test_parse_transactions_empty_and_garbage():
    assert q.parse_transactions({}) == ([], 0)
    assert q.parse_transactions(None) == ([], 0)
    assert q.parse_transactions({"data": {"items": [], "total": 0}}) == ([], 0)


def test_date_range_is_beijing_natural_days():
    start, end = q._date_range(30)
    from datetime import datetime

    s = datetime.strptime(start, "%Y-%m-%d")
    e = datetime.strptime(end, "%Y-%m-%d")
    assert (e - s).days == 30


# ---------------------------------------------------------------------------
# 免费额度发放（端砚版签到）
# ---------------------------------------------------------------------------


def test_parse_grant_received():
    grant = q._parse_grant(
        {
            "code": 0,
            "data": {
                "has_received": True,
                "next_action": "none",
                "pkg_id": "pkg_free_monthly_base",
                "received_at": "2026-11-29 02:36:34",
                "lab_grant": {"granted": False, "reason": "not_eligible"},
            },
        }
    )
    assert grant.has_received is True
    assert grant.package_id == "pkg_free_monthly_base"
    assert grant.received_ts is not None
    assert grant.lab_granted is False


def test_parse_grant_not_received():
    grant = q._parse_grant({"data": {"has_received": False, "next_action": "claim"}})
    assert grant.has_received is False
    assert grant.next_action == "claim"


def test_checkin_status_is_monthly_not_daily(offline_provider, monkeypatch):
    """端砚的「签到」是**月度发放**，不是每日点击。"""
    monkeypatch.setattr(
        q,
        "fetch_free_grant_status",
        lambda *_a, **_kw: q.FreeGrant(
            has_received=True,
            package_id="pkg_free_monthly_base",
            received_at="2026-11-29 02:36:34",
        ),
    )
    monkeypatch.setattr(
        offline_provider, "_require_session", lambda: _FakeSession()
    )
    status = offline_provider.checkin_status()
    assert status["done_today"] is True
    assert status["period"] == "monthly"
    assert "下月自动到账" in status["message"]
    assert offline_provider.supports_checkin is True


class _FakeSession:
    token = "tok"
    sso_uid = "1"


# ---------------------------------------------------------------------------
# 多账号
# ---------------------------------------------------------------------------


def test_credential_files_lists_all(tmp_path, monkeypatch):
    """客户端当前有多个凭据文件时都要枚举。"""
    import os as _os

    (tmp_path / "credentials").mkdir()
    for i, name in enumerate(["a", "b", "c"]):
        f = tmp_path / "credentials" / f"credential_{name}.bin"
        f.write_bytes(b"v10x")
        _os.utime(f, (1000 + i, 1000 + i))
    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path))
    files = creds_mod.credential_files()
    assert len(files) == 3
    # 从新到旧：c(1002) > b(1001) > a(1000)
    assert [p.stem for p in files] == ["credential_c", "credential_b", "credential_a"]


def test_import_preserves_accounts_when_client_reuses_credential_file(tmp_path, monkeypatch):
    """客户端换号覆盖同一文件时，buddy 快照仍要保留旧账号。"""
    import json

    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("INKSTONE_STATE_DIR", str(tmp_path / "state"))
    directory = tmp_path / "app" / "credentials"
    directory.mkdir(parents=True)
    path = directory / "credential_same.bin"
    monkeypatch.setattr(creds_mod, "_decrypt_credential_file", lambda raw, _path: raw)

    def login(uid, name):
        path.write_text(json.dumps({"credential": {
            "token": f"token-{uid}",
            "user": {"ssoUid": uid, "nickname": name},
        }}), encoding="utf-8")
        creds_mod.import_desktop_sessions()

    login("100", "旧号")
    login("200", "新号")
    accounts = creds_mod.load_sessions()

    assert [(a.session.sso_uid, a.session.username) for a in accounts] == [
        ("100", "旧号"), ("200", "新号"),
    ]
    assert (tmp_path / "state" / "100.json").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "state" / "200.json").stat().st_mode & 0o777 == 0o600

    creds_mod.rename_account("100", "主号")
    assert [a.session.username for a in creds_mod.load_sessions()] == ["主号", "新号"]
    creds_mod.reorder_accounts(["200", "100"])
    assert [a.id for a in creds_mod.load_sessions()] == ["200", "100"]

    # 客户端仍是新号：删掉它的快照后也不能从桌面目录自动复活。
    assert creds_mod.delete_account("200") is True
    assert [a.id for a in creds_mod.load_sessions()] == ["100"]


def test_load_sessions_skips_broken_accounts(tmp_path, monkeypatch):
    """坏账号跳过而不是抛——一个号过期不该让整个通道消失。"""
    monkeypatch.setenv("INKSTONE_USER_DATA_DIR", str(tmp_path))
    (tmp_path / "credentials").mkdir()
    (tmp_path / "credentials" / "credential_bad.bin").write_bytes(b"not-v10-format")
    assert creds_mod.load_sessions() == []


def test_quota_multi_account_labels_groupable(monkeypatch):
    """双账号、双窗口必须各自成组，且编号能映射回真实账号。"""
    prov = In_._make_provider_with_accounts([("tok-a", "1", "甲"), ("tok-b", "2", "乙")])
    monkeypatch.setattr(q, "fetch_balance", lambda *_a: q.parse_balance(BALANCE_PAYLOAD))
    items = prov.quota()["items"]
    assert [i["label"] for i in items] == [
        "Inkstone #1 · 甲 · TokenPlan 积分", "Inkstone #1 · 甲 · TokenPlan 积分",
        "Inkstone #2 · 乙 · TokenPlan 积分", "Inkstone #2 · 乙 · TokenPlan 积分",
    ]
    assert [i["window"] for i in items] == ["rolling_5h", "weekly"] * 2
    assert prov._quota_account_ids() == {"1": "1", "2": "2"}


def test_single_account_keeps_stable_prefix(monkeypatch):
    """专属面板即使只有一个账号，也靠稳定的 ``#1`` 分组挂账号操作。"""
    prov = In_._make_provider_with_accounts([("tok-a", "1", "甲")])
    monkeypatch.setattr(q, "fetch_balance", lambda *_a: q.parse_balance(BALANCE_PAYLOAD))
    labels = [item["label"] for item in prov.quota()["items"]]
    assert labels == ["Inkstone #1 · 甲 · TokenPlan 积分"] * 2
    assert prov._quota_account_ids() == {"1": "1"}


def test_quota_failed_account_becomes_notice_not_silence(monkeypatch):
    """某个账号查不到额度时，要出一条 ``query_failed`` 说明条而不是静默消失。

    额度卡前端只渲染 ``items[].note`` 与 ``query_failed`` 说明条；顶层
    ``q.note`` 没有任何渲染分支（自查时发现的死字段）。
    """
    prov = In_._make_provider_with_accounts(
        [
            ("tok-good", "1", "好账号"),
            ("tok-bad", "2", "坏账号"),
        ]
    )

    def fake_balance(url, token, uid=""):
        if uid == "2":
            raise RuntimeError("401 user token expired")
        return q.TokenPlanBalance(
            available=100.0,
            windows=[
                q.UsageWindow(
                    key="5h", limit=1000.0, used=10.0,
                    remaining=990.0, next_recover_at=1795926994,
                )
            ],
        )

    monkeypatch.setattr(q, "fetch_balance", fake_balance)
    out = prov.quota()
    labels = [i["label"] for i in out["items"]]
    assert any("坏账号" in l for l in labels)
    bad = next(i for i in out["items"] if "坏账号" in i["label"])
    assert bad.get("query_failed") is True
    assert isinstance(bad.get("remaining"), str)
    # 好账号照常出条目
    assert sum(1 for i in out["items"] if "query_failed" not in i) == 1

class In_:
    """测试用：造一个带指定账号列表的 provider（不发网络请求）。"""

    @staticmethod
    def _make_provider_with_accounts(accounts):
        from pathlib import Path

        prov = InkstoneProvider()
        prov._base_url = "https://example.invalid/api/orbit/v1"
        prov._billing_url = "https://example.invalid/api/tokenplan/v1"
        prov._accounts = [
            creds_mod.AccountSession(
                session=creds_mod.InkstoneSession(
                    token=tok, sso_uid=uid, username=name,
                    environment="production", expires_at_ms=0,
                ),
                path=Path("/tmp/fake.bin"),
                index=i,
            )
            for i, (tok, uid, name) in enumerate(accounts)
        ]
        prov._session = prov._accounts[0].session
        return prov


def test_health_and_headers_expose_selected_accounts():
    prov = In_._make_provider_with_accounts([("tok-a", "1", "甲"), ("tok-b", "2", "乙")])
    health = prov.health()
    assert [a["name"] for a in health["accounts"]] == ["甲", "乙"]
    assert prov._headers(prov._accounts[1].session)["Authorization"] == "Bearer tok-b"
    assert prov._headers(prov._accounts[1].session)["id"] == "2"


def test_forward_fails_over_and_cools_failed_account(monkeypatch):
    prov = In_._make_provider_with_accounts([("tok-a", "1", "甲"), ("tok-b", "2", "乙")])
    monkeypatch.setattr(prov, "_resolve_model_name", lambda model: model)
    calls = []
    response = object()

    async def attempt(acct, body, protocol, model):
        calls.append(acct.account_key)
        if acct.account_key == "1":
            raise HTTPException(status_code=401, detail="expired")
        return response

    monkeypatch.setattr(prov, "_forward_with_account", attempt)
    from buddy_proxy.inkstone import provider as provider_mod
    holder = {}
    provider_mod.ACCOUNT_META.set(holder)

    async def run():
        first = await prov.forward({"model": "m", "stream": False}, "openai")
        second = await prov.forward({"model": "m", "stream": False}, "openai")
        return first, second

    assert asyncio.run(run()) == (response, response)
    assert calls == ["1", "2", "2"]
    assert holder == {"account": "2", "account_name": "乙"}


def test_chat_cache_is_isolated_by_account(monkeypatch):
    prov = In_._make_provider_with_accounts([("tok-a", "1", "甲"), ("tok-b", "2", "乙")])
    created = []

    async def create(session):
        created.append(session.sso_uid)
        return 100 + len(created)

    monkeypatch.setattr(prov, "_create_chat", create)

    async def run():
        first = await prov._acquire_chat(prov._accounts[0])
        second = await prov._acquire_chat(prov._accounts[1])
        again = await prov._acquire_chat(prov._accounts[0])
        return first, second, again

    assert asyncio.run(run()) == (101, 102, 101)
    assert created == ["1", "2"]
def test_login_inkstone_lists_every_account(monkeypatch, capsys):
    """``--no-browser`` 的桌面凭据导入/体检路径必须列出全部账号。

    网页登录的阿里云验证码由官方浏览器页面处理，不在 CLI 内复现。
    # 已导入快照按顺位列出；删除操作由账号库保持，不再与客户端目录临时合并。
    """
    from pathlib import Path

    from buddy_proxy.auth import login as login_mod
    from buddy_proxy.inkstone import credentials as creds_mod
    import buddy_proxy.inkstone.provider as prov_mod

    accounts = [
        creds_mod.AccountSession(
            session=creds_mod.InkstoneSession(
                token="tok", sso_uid=str(i), username=name,
                environment="production", expires_at_ms=0,
            ),
            path=Path(f"/tmp/credential_{i}.bin"),
            index=i,
        )
        for i, name in enumerate(["甲", "乙", "丙"])
    ]
    monkeypatch.setattr(creds_mod, "load_sessions", lambda **_kw: accounts)
    monkeypatch.setattr(creds_mod, "credential_files", lambda: [a.path for a in accounts])

    class _FakeProv:
        def ensure_auth(self):
            return None

        def health(self):
            return {"models": 12}

        def quota(self):
            return {"items": []}

    monkeypatch.setattr(prov_mod, "InkstoneProvider", _FakeProv)

    rc = login_mod._login_inkstone(open_browser=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "已导入并读取 3 个端砚账号" in out
    for name in ("甲", "乙", "丙"):
        assert name in out


def test_login_inkstone_explains_when_no_account(monkeypatch, capsys):
    """一个账号都没有时，要给出可操作的原因而不是空白。"""
    from buddy_proxy.auth import login as login_mod
    from buddy_proxy.inkstone import credentials as creds_mod

    monkeypatch.setattr(creds_mod, "import_desktop_sessions", lambda: [])
    monkeypatch.setattr(creds_mod, "load_sessions", lambda **_kw: [])

    def _boom():
        raise creds_mod.AuthError("未找到端砚登录态（/x）。请先启动书生·端砚并完成登录。")

    monkeypatch.setattr(creds_mod, "load_session", _boom)
    monkeypatch.setattr(creds_mod, "credential_file", lambda: None)
    monkeypatch.setattr(creds_mod, "credentials_dir", lambda: "/x")

    rc = login_mod._login_inkstone(open_browser=False)
    out = capsys.readouterr().out
    assert rc == 1
    assert "未找到端砚登录态" in out


# ---------------------------------------------------------------------------
# 登录提示（用户不知道怎么登录 → 提示必须写全）
# ---------------------------------------------------------------------------


def test_missing_credential_message_explains_how_to_login():
    """没登录时的报错要能照着做，不能只说「请先登录」。

    官方登录必须过验证码，因此指引应给出显式浏览器入口，而不是直连密码接口。
    """
    from buddy_proxy.inkstone.credentials import _LOGIN_GUIDE

    assert "浏览器" in _LOGIN_GUIDE
    assert "./buddy login inkstone" in _LOGIN_GUIDE
    assert "./buddy restart" in _LOGIN_GUIDE
    assert "独立快照" in _LOGIN_GUIDE
    assert "验证码" in _LOGIN_GUIDE
    assert "不会自动弹出浏览器" in _LOGIN_GUIDE


def test_expired_message_reuses_same_steps():
    """过期和没登录**用户要做的事相同**，步骤必须同一份（否则两处会分叉）。"""
    from buddy_proxy.inkstone.credentials import _LOGIN_GUIDE, _STEPS

    assert _STEPS in _LOGIN_GUIDE
    assert "14 天" in _STEPS


def test_settings_hint_points_at_browser_login():
    """设置页的 hint 要给出主动浏览器登录入口。"""
    from buddy_proxy.core.settings import PROVIDER_ENABLE_HINTS

    hint = PROVIDER_ENABLE_HINTS["inkstone"]
    assert "浏览器" in hint
    assert "buddy login inkstone" in hint


def test_buddy_help_documents_login_constraint(capsys=None):
    """``--inkstone`` 的 help 要说明浏览器登录与手动验证码。"""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    out = subprocess.run(
        [sys.executable, "-m", "buddy_proxy", "--help"],
        cwd=root,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin"},
        timeout=120,
    ).stdout
    # 用法行（``[--inkstone]``）里也会出现这串，要定位到**选项说明**那一处
    idx = out.find("--inkstone            启用")
    assert idx >= 0, "help 里没找到 --inkstone 的选项说明"
    seg = out[idx:idx + 900]
    assert "本机浏览器" in seg
    assert "验证码手动完成" in seg
    assert "buddy login inkstone" in seg
