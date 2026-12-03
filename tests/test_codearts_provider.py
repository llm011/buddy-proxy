from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.codearts import catalog, credentials, crypto, failover
from buddy_proxy.codearts.client import CodeArtsClient, UpstreamError
from buddy_proxy.codearts.provider import (
    CodeArtsProvider,
    _anthropic_stream,
    _checkin_aggregate,
    _openai_stream,
    add_estimated_credit,
    aggregate_chunks,
    build_chat_body,
    checkin_view,
    parse_sse_bytes,
    quota_items,
)
from buddy_proxy.codearts.signer import sign_request


def test_sm4_gcm_matches_node_openssl_vector_and_rejects_tampering():
    key, iv = bytes(range(16)), bytes(range(12))
    aad = b"POST|/api/v2/chat/completions|123"
    ciphertext, tag = crypto.sm4_gcm_encrypt(key, iv, b"hello codearts", aad)
    assert ciphertext.hex() == "ff23b297a64ae66f9bf9153fa5c8"
    assert tag.hex() == "0e208d69ea7405f18f7e55b01db82fda"
    assert crypto.sm4_gcm_decrypt(key, iv, ciphertext, tag, aad) == b"hello codearts"
    with pytest.raises(ValueError, match="认证失败"):
        crypto.sm4_gcm_decrypt(key, iv, ciphertext, bytes([tag[0] ^ 1]) + tag[1:], aad)


def test_ecdh_uses_sha256_shared_secret_and_server_expiry(monkeypatch):
    monkeypatch.setattr(crypto.time, "time", lambda: 1000)
    private, encoded = crypto.new_key_exchange()
    public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), base64.b64decode(encoded))
    server_private = ec.generate_private_key(ec.SECP256R1())
    server_public = server_private.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint)
    session = crypto.finish_key_exchange(private, {
        "serverPublicKey": base64.b64encode(server_public).decode(),
        "keyId": "key-1", "expiresIn": 7200,
    })
    expected = server_private.exchange(ec.ECDH(), public)
    import hashlib
    assert session.key == hashlib.sha256(expected).digest()[:16]
    assert session.key_id == "key-1"
    assert session.expires_at == 8200


def test_dpop_proof_is_verifiable_es256_jwt():
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from buddy_proxy.codearts.login import dpop_proof, new_dpop_jwk

    jwk = new_dpop_jwk()
    encoded_header, encoded_payload, encoded_signature = dpop_proof(jwk, now=123).split(".")
    header = json.loads(base64.urlsafe_b64decode(encoded_header + "=="))
    payload = json.loads(base64.urlsafe_b64decode(encoded_payload + "=="))
    assert header["alg"] == "ES256" and "d" not in header["jwk"]
    assert payload["iat"] == 123 and payload["htm"] == "POST"
    public = ec.EllipticCurvePublicNumbers(
        int.from_bytes(base64.urlsafe_b64decode(jwk["x"] + "=="), "big"),
        int.from_bytes(base64.urlsafe_b64decode(jwk["y"] + "=="), "big"),
        ec.SECP256R1()).public_key()
    raw = base64.urlsafe_b64decode(encoded_signature + "==")
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public.verify(der, f"{encoded_header}.{encoded_payload}".encode(), ec.ECDSA(hashes.SHA256()))


def test_signer_uses_slash_body_hash_and_all_security_headers():
    body = b'{"hello":"world"}'
    headers = sign_request(
        "post", "https://example.invalid/api/v2/chat?b=2&a=1",
        access_key="ak", secret_key="sk", security_token="token", body=body,
        content_type="application/json", sdk_date="20261130T010203Z")
    import hashlib
    import hmac
    canonical = "\n".join([
        "POST", "/api/v2/chat/", "b=2&a=1",
        "content-type:application/json\nhost:example.invalid\n"
        "x-sdk-date:20261130T010203Z\nx-security-token:token\n",
        "content-type;host;x-sdk-date;x-security-token", hashlib.sha256(body).hexdigest(),
    ])
    to_sign = "\n".join(["SDK-HMAC-SHA256", "20261130T010203Z",
                         hashlib.sha256(canonical.encode()).hexdigest()])
    signature = hmac.new(b"sk", to_sign.encode(), hashlib.sha256).hexdigest()
    assert headers["Authorization"].endswith("Signature=" + signature)
    assert headers["X-Security-Token"] == "token"


def _cred(uid: str, name: str, refresh: str) -> dict:
    return {"user_id": uid, "user_name": name, "domain_id": "domain-" + uid,
            "access_key": "ak-" + uid, "secret_key": "sk-" + uid,
            "security_token": "token-" + uid, "refresh_token": refresh,
            "expires_at": "2099-01-01T00:00:00Z"}


def test_multi_account_store_upserts_identity_and_supports_management(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    first = credentials.save_account_cred(_cred("u1", "one", "refresh-1"))
    second = credentials.save_account_cred(_cred("u2", "two", "refresh-2"))
    updated = credentials.save_account_cred(_cred("u1", "renamed upstream", "refresh-new"))
    assert updated.id == first.id
    assert [a.id for a in credentials.list_accounts()] == [first.id, second.id]
    assert credentials.load_account_cred(first.id)["security_token"] == "token-u1"
    assert (tmp_path / f"{first.id}.json").stat().st_mode & 0o777 == 0o600
    assert "token-u1" not in json.dumps(failover.accounts_status())

    credentials.rename_account(first.id, "主账号")
    assert credentials.list_accounts()[0].alias == "主账号"
    credentials.reorder_accounts([second.id, first.id])
    assert [a.id for a in credentials.list_accounts()] == [second.id, first.id]
    assert credentials.delete_account(first.id)
    assert [a.id for a in credentials.list_accounts()] == [second.id]


def test_recent_refresh_with_bad_upstream_expiry_does_not_rotate_every_call(tmp_path, monkeypatch):
    import time
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    cred = _cred("u1", "one", "r1")
    cred.update(expires_at="2020-01-01T00:00:00Z", imported_at=int(time.time()),
                dpop_private_key={"d": "private"})
    account = credentials.save_account_cred(cred)
    monkeypatch.setattr("buddy_proxy.codearts.login.refresh_account",
                        lambda _cred: (_ for _ in ()).throw(AssertionError("不应再次刷新")))
    assert credentials.ensure_account_cred(account.id)["security_token"] == "token-u1"


def test_chat_is_attributed_to_ide_without_changing_management_identity(monkeypatch):
    monkeypatch.setenv("CODEARTS_CLIENT_VERSION", "26.11.300")
    client = CodeArtsClient(_cred("u1", "one", "r1"))
    try:
        chat = client._chat_identity()
        assert chat["Agent-Type"] == "ChatAgent"
        assert chat["x-ot-client-type"] == "IDE"
        assert chat["x-ot-client-version"] == "26.11.300"
        assert client._identity()["Agent-Type"] == "PromptCenter"
    finally:
        asyncio.run(client.aclose())


def test_build_chat_body_preserves_history_tools_and_normalizes_messages():
    tools = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}]
    history = [
        {"role": "developer", "content": "system instruction"},
        {"role": "user", "content": [{"type": "text", "text": "代号是 "},
                                     {"type": "input_text", "text": "西瓜"}]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "晴"},
        {"role": "user", "content": "代号是什么"},
    ]
    body = build_chat_body({"messages": history, "tools": tools, "tool_choice": "required",
                            "reasoning_effort": "high"},
                           {"id": "glm-5.3-flash", "max_output_tokens": 65536})
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["content"] == "代号是 西瓜"
    assert body["messages"][2]["content"] == ""
    assert body["messages"][2]["tool_calls"] == [{"id": "c1"}]
    assert body["messages"][3]["tool_call_id"] == "c1"
    assert body["messages"][4]["content"] == "代号是什么"
    assert body["tools"] is tools
    assert body["tool_choice"] == "required"
    assert body["stream"] and body["tool_stream"]
    assert body["stream_options"]["include_usage"]


def test_build_chat_body_preserves_images_and_rejects_unknown_blocks():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    out = build_chat_body({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "看图"}, image]}]}, {"id": "glm", "max_output_tokens": 100})
    assert out["messages"][0]["content"][1] == image
    with pytest.raises(ValueError, match="不支持"):
        build_chat_body({"messages": [{"role": "user", "content": [{"type": "audio"}]}]},
                        {"id": "glm", "max_output_tokens": 100})


def test_aggregate_tool_argument_fragments_and_sse_boundary():
    chunks = parse_sse_bytes(
        b'data: {"id":"c","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call1",'
        b'"function":{"name":"weather","arguments":"{\\"city\\":"}}]}}]}\n\n'
        b'data: {"id":"c","choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"function":{"arguments":"\\"Beijing\\"}"}}]},"finish_reason":"tool_calls"}],'
        b'"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n')
    result = aggregate_chunks(chunks, "glm")
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call == {"id": "call1", "type": "function",
                    "function": {"name": "weather", "arguments": '{"city":"Beijing"}'}}
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert result["usage"]["completion_tokens"] == 2


def test_catalog_parses_real_ids_off_peak_and_capabilities():
    payload = {"builtinModels": [
        {"model_id": "deepseek-v4.1-flash-1017", "model_name": "DeepSeek-V4.1-Flash-1017",
         "enable": True, "display_enabled": True, "context_window": 1048576,
         "max_tokens": 65536, "supports_images": True, "credit": [
             {"status": "0", "time_slot_id": "default", "ratio_display": "0.18x",
              "input_price": 2, "output_price": 8},
             {"status": "0", "time_slot_id": "off_peak", "ratio_display": "0.12x"}]},
        {"model_id": "glm-5.2-sft-harmony", "model_name": "GLM-5.2-ArkTS-SPARK",
         "enable": True, "display_enabled": True, "credit": []},
    ]}
    models = catalog.parse_models(payload)
    assert [m["id"] for m in models] == ["deepseek-v4.1-flash-1017", "glm-5.2-sft-harmony"]
    assert models[0]["context_length"] == 1048576 and models[0]["supports_images"]
    assert models[1]["name"] == "GLM-5.2-ArkTS-SPARK"
    night = dt.datetime(2026, 11, 30, 22, tzinfo=ZoneInfo("Asia/Shanghai"))
    day = night.replace(hour=12)
    assert catalog.current_credit(payload["builtinModels"][0], night)["ratio_display"] == "0.12x"
    assert catalog.current_credit(payload["builtinModels"][0], day)["ratio_display"] == "0.18x"


def test_estimated_credit_is_explicit_and_stream_reuses_usage_frame():
    model = {"id": "glm", "credit": {"ratio": 0.5, "input_price": 2,
                                     "cache_price": 0.5, "output_price": 8}}
    chunk = {"id": "c", "created": 1, "model": "glm", "choices": [],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                       "prompt_tokens_details": {"cached_tokens": 40}}}

    async def collect():
        return [json.loads(x.decode().split("data: ", 1)[1]) if b"[DONE]" not in x else "[DONE]\n\n"
                async for x in _openai_stream(_aiter([chunk], dict), model)]

    events = asyncio.run(collect())
    usage = events[0]["usage"]
    assert usage["credits"] == pytest.approx(0.5 * (60 * 2 + 40 * 0.5 + 20 * 8) / 1_000_000)
    assert usage["credit_derived"] is True
    assert usage["credit"] == usage["credits"]
    assert len(events) == 2
    assert events[1] == "[DONE]\n\n"


def _aiter(items, transform=lambda x: x):
    async def gen():
        for item in items:
            yield transform(item)
    return gen()


def test_openai_and_anthropic_stream_and_nonstream_forward(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    credentials.save_account_cred(_cred("u1", "one", "r1"))
    provider = CodeArtsProvider()
    chunks = [
        {"id": "c", "created": 1, "model": "glm-5.3-flash",
         "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {"id": "c", "created": 1, "model": "glm-5.3-flash",
         "choices": [{"index": 0, "delta": {"content": "OK"}}]},
        {"id": "c", "created": 1, "model": "glm-5.3-flash", "choices": [],
         "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    ]
    async def open_stream(*_args):
        import copy
        return _aiter([b"data: " + json.dumps(c).encode() + b"\n\n"
                       for c in copy.deepcopy(chunks) + [{"choices": []}]])
    monkeypatch.setattr(provider, "_open_stream", open_stream)

    async def invoke(protocol, stream):
        response = await provider.forward({"model": "glm-5.3-flash", "stream": stream,
                                           "messages": [{"role": "user", "content": "hi"}]}, protocol)
        return response, await _read_response(response) if stream else ""

    for protocol, stream in (("openai", False), ("openai", True),
                             ("anthropic", False), ("anthropic", True),
                             ("responses", False), ("responses", True)):
        response, raw = asyncio.run(invoke(protocol, stream))
        if stream:
            assert isinstance(response, StreamingResponse)
            assert "OK" in raw
            if protocol == "anthropic":
                assert "message_start" in raw and "message_stop" in raw
            elif protocol == "responses":
                assert "response.created" in raw and "response.completed" in raw
            else:
                assert raw.count("prompt_tokens") == 1
        else:
            assert isinstance(response, JSONResponse)
            payload = json.loads(response.body)
            if protocol == "anthropic":
                assert payload["content"][0]["text"] == "OK"
            elif protocol == "responses":
                assert payload["object"] == "response"
                assert payload["output"][0]["content"][0]["text"] == "OK"
            else:
                assert payload["choices"][0]["message"]["content"] == "OK"


async def _read_response(response):
    return b"".join([x if isinstance(x, bytes) else x.encode()
                     async for x in response.body_iterator]).decode()


def test_failover_before_first_content_but_not_after_output(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    first = credentials.save_account_cred(_cred("u1", "one", "r1"))
    second = credentials.save_account_cred(_cred("u2", "two", "r2"))
    provider = CodeArtsProvider()
    attempts = []

    async def open_stream(account, *_args):
        attempts.append(account.id)
        if account.id == first.id:
            async def fail():
                raise UpstreamError("expired", status=401)
                yield b""
            return fail()
        return _aiter([b'data: {"id":"c","choices":[{"delta":{"content":"OK"}}]}\n\n',
                       b'data: {"choices":[]}\n\n'])

    monkeypatch.setattr(provider, "_open_stream", open_stream)
    response = asyncio.run(provider.forward({"model": "glm-5.3-flash", "stream": False,
                                             "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    assert json.loads(response.body)["choices"][0]["message"]["content"] == "OK"
    assert attempts == [first.id, second.id]
    assert failover.available_accounts()[0].id == second.id


def test_management_queries_never_touch_shared_chat_client(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    account = credentials.save_account_cred(_cred("u1", "one", "r1"))
    provider = CodeArtsProvider()
    shared = object()
    temporary = []

    class Client:
        def __init__(self, _cred):
            self.closed = False
            temporary.append(self)
        async def get_json(self, path):
            return {"data": {}} if path.startswith("/v1/ops/") else {"metrics": []}
        async def aclose(self):
            self.closed = True

    async def client_for(_account):
        return shared, {}
    monkeypatch.setattr(provider, "_client_for", client_for)
    monkeypatch.setattr("buddy_proxy.codearts.provider.CodeArtsClient", Client)

    provider._quota_for(account, 1)
    provider._campaigns_for(account)

    assert len(temporary) == 2
    assert all(client.closed for client in temporary)
    assert shared not in temporary
    assert account.id not in provider._clients


def test_quota_and_checkin_parse_without_inventing_zero():
    missing = quota_items({"metrics": []}, "CodeArts #1 · one · ")
    assert missing[0]["remaining"] != 0 and missing[0]["used"] is None
    payload = {"package": {"package_name_cn": "体验版"}, "metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 350,
         "package_credit_used": 5, "package_credit_remain": 345},
        {"name": "usageBonusPackageCredit", "package_credit_amount": 350,
         "package_credit_used": 5, "package_credit_remain": 345},
    ]}
    items = quota_items(payload, "")
    assert items[0]["total"] == 350 and items[0]["remaining"] == 345
    assert items[0]["note"] == "体验版"


def test_checkin_only_allows_login_campaigns_and_aggregates_accounts():
    confirmed = {"type": "USER_LOGIN", "status": "CONFIRMED", "benefitAmount": 50,
                 "extra": {}}
    assert checkin_view([confirmed], account="one")["checked_in"]
    claimable = {"type": "USER_LOGIN", "status": "ELIGIBLE", "claimable": True,
                 "benefitAmount": 50, "extra": {}}
    view = checkin_view([claimable], account="two")
    assert view["claimable"] and not view["checked_in"]
    combined = _checkin_aggregate([checkin_view([confirmed]), view])
    assert not combined["checked_in"] and combined["claimable"]
    assert len(combined["accounts"]) == 2


def test_checkin_claim_whitelist_and_confirm_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEARTS_STATE_DIR", str(tmp_path))
    account = credentials.save_account_cred(_cred("u1", "one", "r1"))
    provider = CodeArtsProvider()
    calls = []

    class Client:
        def __init__(self, _cred):
            pass
        async def post_json(self, path, body):
            calls.append((path, body))
        async def aclose(self):
            pass

    monkeypatch.setattr("buddy_proxy.codearts.provider.CodeArtsClient", Client)
    campaigns = [
        {"campaignId": 34, "status": "CLAIMED", "type": "USER_LOGIN"},
        {"campaignId": 35, "status": "ELIGIBLE", "claimable": True, "type": "USER_LOGIN"},
        {"campaignId": 36, "status": "ELIGIBLE", "claimable": True, "type": "USER_INVITE"},
    ]
    provider._claim_campaigns(account, campaigns)
    assert calls[0] == ("/v1/ops/confirm", {"campaignId": 34})
    assert calls[1][0] == "/v1/ops/claim" and calls[1][1]["campaignId"] == 35
    assert calls[2] == ("/v1/ops/confirm", {"campaignId": 35})
    assert not any(body.get("campaignId") == 36 for _path, body in calls)


def test_ui_has_single_dedicated_card_and_account_routes():
    static = Path(__file__).parents[1] / "src/buddy_proxy/web/static"
    assert (static / "index.html").read_text().count('id="codearts-panel"') == 1
    js = (static / "benefits_codearts.js").read_text()
    for action in ("浏览器登录", "从客户端导入", "providerLoadBalanceToggle", "codeartsMoveAccount", "codeartsDeleteAccount"):
        assert action in js
    excluded = (static / "benefits.js").read_text()
    assert "'dumate', 'comate', 'joycode', 'kiro', 'codearts', 'inkstone'" in excluded
