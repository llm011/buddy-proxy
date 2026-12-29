"""antigravity envelope 包装 / 身份清洗 / effort 后缀 / fingerprint 单元测试。"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _offline_fingerprint(monkeypatch):
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_CLIENT_VERSION", "")
    monkeypatch.setattr(fp, "_LATEST_VERSION", fp.FALLBACK_UA_VERSION)
    monkeypatch.setattr(fp, "_LATEST_CHECKED_AT", 0.0)
    monkeypatch.setattr(fp, "_LATEST_RETRY_AT", 0.0)
    monkeypatch.setattr(fp, "_refresh_running", False)
    monkeypatch.setattr(fp, "_schedule_refresh", lambda: None)
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [])
    monkeypatch.setattr(fp, "_info_plist_paths", lambda: [])

# ---------------------------------------------------------------------------
# envelope：chat → antigravity 包装体
# ---------------------------------------------------------------------------

def _chat_body(**over):
    body = {
        "model": "gemini-3.8-flash",
        "messages": [
            {"role": "system", "content": "You are Claude Code, a helpful assistant."},
            {"role": "user", "content": "hi"},
        ],
    }
    body.update(over)
    return body


def test_envelope_shape():
    from buddy_proxy.antigravity.convert import chat_to_antigravity_request

    payload = chat_to_antigravity_request(_chat_body(), project_id="p1", model="gemini-3.8-flash")
    assert payload["project"] == "p1"
    assert payload["model"] == "gemini-3.8-flash"  # 裸名，无 models/ 前缀
    assert payload["userAgent"] == "antigravity"
    assert payload["requestType"] == "agent"
    assert payload["requestId"].startswith("agent/")
    req = payload["request"]
    assert req["sessionId"].isdigit()
    assert req["contents"][0]["parts"][1]["text"] == "hi"
    labels = req["labels"]
    assert labels["cascade_id"] == labels["root_cascade_id"]
    assert labels["last_step_index"] == "0"
    assert labels["used_non_gemini_model"] == "false"


def test_agent_session_is_stable_and_account_scoped():
    from buddy_proxy.antigravity.convert import chat_to_antigravity_request

    first = chat_to_antigravity_request(
        _chat_body(), project_id="p1", model="gemini-4-hydrogen-high", account_id="a@x"
    )
    second = chat_to_antigravity_request(
        _chat_body(), project_id="p1", model="gemini-4-hydrogen-high", account_id="a@x"
    )
    other = chat_to_antigravity_request(
        _chat_body(), project_id="p1", model="gemini-4-hydrogen-high", account_id="b@x"
    )
    assert first["request"]["sessionId"] == second["request"]["sessionId"]
    assert first["request"]["sessionId"] != other["request"]["sessionId"]
    assert first["request"]["labels"]["cascade_id"] == second["request"]["labels"]["cascade_id"]
    assert first["requestId"] != second["requestId"]

    history = _chat_body(messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "again"},
    ])
    advanced = chat_to_antigravity_request(
        history, project_id="p1", model="gemini-4-hydrogen-high", account_id="a@x"
    )
    assert advanced["request"]["sessionId"] == first["request"]["sessionId"]
    assert advanced["request"]["labels"]["last_step_index"] == "1"
    assert advanced["requestId"].endswith("/2")


def test_system_instruction_identity_and_scrub():
    from buddy_proxy.antigravity.convert import _SYSTEM_IDENTITY, chat_to_antigravity_request

    payload = chat_to_antigravity_request(_chat_body(), project_id="p", model="m")
    parts = payload["request"]["systemInstruction"]["parts"]
    assert payload["request"]["systemInstruction"]["role"] == "user"
    # systemInstruction 只保留官方身份（[ignore] 包裹段会触发上游裸 429，已去掉）；调用方指令进入首条 user content。
    assert len(parts) == 1
    user_parts = payload["request"]["contents"][0]["parts"]
    assert "<system-instructions>" in user_parts[0]["text"]
    assert "You are Claude Code" not in user_parts[0]["text"]
    assert "the assistant" in user_parts[0]["text"]


def test_scrub_identity_rules_and_env(monkeypatch):
    from buddy_proxy.antigravity import convert

    assert convert.scrub_identity("You are Claude, made by Anthropic") == "You are the assistant, made by Anthropic"
    assert convert.scrub_identity("you are codex here") == "You are the assistant here"  # 大小写不敏感
    assert convert.scrub_identity("Claude is a model") == "Claude is a model"  # 非断言句式不动

    monkeypatch.setenv("ANTIGRAVITY_SCRUB_IDENTITY", "FooBar=>Baz, Hermes=>helper")
    assert convert.scrub_identity("You are FooBar") == "You are Baz"
    assert convert.scrub_identity("Hermes Agent") == "helper Agent"  # env 规则追加在默认后


def test_scrub_identity_replaces_claude_code_agent_template():
    """Claude Code 的 agent 模板整句会触发 cloudcode-pa 的伪装 429。

    2026-11-15 直连逐项实测：``You are an interactive agent that helps users
    with software engineering tasks.`` 单独放进 systemInstruction 就稳定 429
    RESOURCE_EXHAUSTED；改一个词 / 换语序 / 去掉前缀都 200，说明上游认的是
    精确句式而非关键词。旧 scrub 只换 ``You are Claude Code``，剩下这段模板
    原样进上游，于是 Claude Code 走 /v1/messages 时两个账号接连 429、被按
    模型冷却 5 分钟，用户看到「渠道都不可用」。

    修法照抄 CodeBuddy/dsh 的先例：命中固定身份声明就整段换成短摘要，
    零宽空格绕不过硬校验。断言锁住「整段替换」与「近似句式不误伤」两条，
    实现退回词级替换时第一条当场红。
    """
    from buddy_proxy.antigravity import convert
    from buddy_proxy.core.desensitize import _CLAUDE_HARNESS_SUMMARY

    marker = "You are an interactive agent that helps users with software engineering tasks."
    real = ("You are Claude Code, Anthropic's official CLI for Claude.\n\n"
            + marker + "\nUse the instructions below and the tools available to you.\n\n"
            "# Tone and style\nYou should be concise, direct, and to the point.")
    out = convert.scrub_identity(real)
    assert out == _CLAUDE_HARNESS_SUMMARY, "命中模板必须整段替换，不能留残句"
    assert marker not in out
    assert "Anthropic's official CLI" not in out

    # 单独一句、没有长度门槛也要拦（实测 82 字符即触发 429）
    assert convert.scrub_identity(marker) == _CLAUDE_HARNESS_SUMMARY

    # 近似句式不误伤：改一个词 / 换语序都不该被整段吃掉
    variant = "You are an interactive agent that helps users with coding tasks."
    assert convert.scrub_identity(variant) == variant
    reordered = "You help users with software engineering tasks as an interactive agent."
    assert convert.scrub_identity(reordered) == reordered

    # 普通词级规则仍然生效
    assert convert.scrub_identity("You are Claude, made by Anthropic") == \
        "You are the assistant, made by Anthropic"


def test_scrub_identity_replaces_dsh_identity_sentence():
    """dsh 的身份声明在 antigravity 上是伪装 429，必须整段换摘要。

    2026-11-15 直连 cloudcode-pa 实测（gemini-4-hydrogen-xhigh，两个账号一致）：
    dsh 4KB system 模板原样进 systemInstruction → 429 RESOURCE_EXHAUSTED；
    只把 ``You are an AI agent powered by DeepSeek Harness.`` 换成
    ``You are the assistant.`` → 同一份模板 200。整段替换是 CodeBuddy 通道
    已验证的做法（零宽空格绕不过），这里锁住行为一致。
    """
    from buddy_proxy.antigravity import convert
    from buddy_proxy.core.desensitize import _DEEPSEEK_HARNESS_SUMMARY

    marker = "You are an AI agent powered by DeepSeek Harness."
    real = (marker + "\n\nYou are a coding agent powered by the gemini-4-hydrogen model.\n"
            "Check the [exit code: N] marker on every bash result.")
    assert convert.scrub_identity(real) == _DEEPSEEK_HARNESS_SUMMARY

    # 大小写变体也命中（上游同样拦）
    assert convert.scrub_identity(marker.lower()) == _DEEPSEEK_HARNESS_SUMMARY

    # 词间塞零宽空格也命中：上游拦的是这句话，客户端把它拆开照样过不去
    # （CodeBuddy 通道同结论），所以匹配必须容忍零宽字符。
    zw = "​"
    spaced = "You are an AI agent powered by DeepSeek" + zw + " Harness."
    assert convert.scrub_identity(spaced) == _DEEPSEEK_HARNESS_SUMMARY

    # 近似句式不误伤：去掉一个词就是上游放行的普通指令
    near = "You are an AI agent powered by DeepSeek."
    assert convert.scrub_identity(near) == near


def test_scrub_identity_keeps_antigravity_identity_with_dsh_prefix():
    """Antigravity 自己的两段身份断言不能被 dsh 规则误伤。"""
    from buddy_proxy.antigravity import convert

    own = convert._SYSTEM_IDENTITY
    assert convert.scrub_identity(own) == own


def test_chat_to_antigravity_request_preserves_agent_instructions_in_user_content():
    """上游身份字段不含调用方模板，完整 agent 指令也不该被摘要掉。"""
    from buddy_proxy.antigravity.convert import chat_to_antigravity_request

    body = {
        "model": "gemini-3.8-flash",
        "messages": [
            {"role": "system", "content":
                "You are Claude Code, Anthropic's official CLI for Claude.\n\n"
                "You are an interactive agent that helps users with software engineering tasks.\n"
                "Always check the exit code before continuing."},
            {"role": "user", "content": "hi"},
        ],
    }
    req = chat_to_antigravity_request(body, project_id="p", model="m")["request"]
    assert len(req["systemInstruction"]["parts"]) == 1
    injected = req["contents"][0]["parts"][0]["text"]
    assert "You are Claude Code" not in injected
    assert "You help users with software engineering tasks." in injected
    assert "Always check the exit code before continuing." in injected
    assert req["contents"][0]["parts"][1]["text"] == "hi"


def test_system_moves_before_function_response_as_new_user_turn():
    from buddy_proxy.antigravity.convert import chat_to_antigravity_request

    body = {
        "messages": [
            {"role": "system", "content": "Keep all of these instructions."},
            {"role": "assistant", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ]
    }
    req = chat_to_antigravity_request(body, project_id="p", model="m")["request"]
    assert req["contents"][0]["role"] == "user"
    assert "Keep all of these instructions." in req["contents"][0]["parts"][0]["text"]
    assert any(
        "functionResponse" in part
        for content in req["contents"] for part in content.get("parts", [])
    )
    assert req["labels"]["last_step_index"] == "2"


def test_effort_suffix():
    """模型表条目 → 上游真名：efforts/default_effort 声明驱动（上游只认列表变体名）。"""
    from buddy_proxy.antigravity.convert import apply_effort_suffix

    pro = {"id": "claude-opus-5-5", "efforts": ["low", "high"],
           "default_effort": "low"}
    flash = {"id": "gemini-4-argon", "efforts": ["low", "medium", "high"],
             "default_effort": "medium"}
    fixed_tiered = {"id": "gemini-3.8-flash", "upstream": "gemini-3.8-flash-tiered"}
    fixed_gpt = {"id": "gpt-oss-120b", "upstream": "gpt-oss-120b-medium"}

    # 无显式 effort → default_effort（裸名会被上游 429 伪装拒绝，必须有后缀）
    assert apply_effort_suffix(pro, None) == "claude-opus-5-5-low"
    assert apply_effort_suffix(flash, None) == "gemini-4-argon-medium"
    # 显式 effort → 对应后缀；不在 efforts 里回落 default_effort
    assert apply_effort_suffix(pro, "high") == "claude-opus-5-5-high"
    assert apply_effort_suffix(flash, "low") == "gemini-4-argon-low"
    assert apply_effort_suffix(pro, "medium") == "claude-opus-5-5-low"  # 不在 efforts → default
    assert apply_effort_suffix(pro, "ultra") == "claude-opus-5-5-low"  # 非法值 → default
    # 名字固定的模型（无 efforts）只做 upstream 映射，不加热后缀
    assert apply_effort_suffix(fixed_tiered, "high") == "gemini-3.8-flash-tiered"
    assert apply_effort_suffix(fixed_gpt, None) == "gpt-oss-120b-medium"
    # 无 upstream 字段 → 同 id（claude 裸名可用）
    assert apply_effort_suffix({"id": "claude-sonnet-5-5"}, "high") == "claude-sonnet-5-5"


def test_response_reuse_from_gemini_convert():
    """响应方向直接复用 gemini.convert（同一 API 家族），冒烟确认 import 与解包。"""
    from buddy_proxy.antigravity.convert import gemini_response_to_chat

    chat = gemini_response_to_chat(
        {"response": {"candidates": [{"content": {"parts": [{"text": "pong"}]},
                                      "finishReason": "STOP"}],
                      "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2,
                                        "totalTokenCount": 3}}},
        model="gemini-3.8-flash",
    )
    assert chat["choices"][0]["message"]["content"] == "pong"
    assert chat["usage"]["total_tokens"] == 3


# ---------------------------------------------------------------------------
# fingerprint：UA / X-Client-Version
# ---------------------------------------------------------------------------

def test_fingerprint_headers(monkeypatch):
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.setenv("ANTIGRAVITY_UA_VERSION", "2.18.1")
    monkeypatch.setenv("ANTIGRAVITY_CLIENT_VERSION", "1.110.0")
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)

    h = fp.auth_headers("tok", "gemini-3.8-flash", stream=True)
    assert h["Authorization"] == "Bearer tok"
    assert h["User-Agent"].startswith("antigravity/hub/2.18.1 (aidev_client; ")
    assert " gemini-3.8-flash" not in h["User-Agent"]
    assert set(h) == {"Authorization", "Content-Type", "User-Agent",
                      "X-Client-Name", "X-Client-Version", "x-goog-api-client"}

    h2 = fp.auth_headers("tok", stream=False)
    assert h2 == h


def test_fingerprint_background_refresh_uses_latest_without_unknown_cl(monkeypatch):
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [])
    monkeypatch.setattr(fp, "_LATEST_VERSION", "2.36.0")
    assert fp.user_agent() == fp.user_agent()
    assert "cl=" not in fp.user_agent()

    monkeypatch.setattr(fp, "_LATEST_VERSION", "2.35.2")
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    assert "cl=1029311855" in fp.user_agent()


def test_fingerprint_stale_version_schedules_background_refresh(monkeypatch):
    from buddy_proxy.antigravity import fingerprint as fp

    calls = []
    monkeypatch.setattr(fp, "_schedule_refresh", lambda: calls.append(True))
    monkeypatch.setattr(fp, "_LATEST_CHECKED_AT", 0.0)
    monkeypatch.setattr(fp.time, "monotonic", lambda: fp._VERSION_TTL_S + 1)
    assert fp.ua_version() == fp.FALLBACK_UA_VERSION
    assert calls == [True]


def test_fingerprint_fallback_without_product_json(monkeypatch):
    """本机没有 Antigravity.app 时用 fallback 版本（env 清空）。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [])  # 模拟无安装

    assert fp.ua_version() == fp.FALLBACK_UA_VERSION
    assert fp.client_version() == fp.FALLBACK_CLIENT_VERSION


def test_fallback_ua_clears_upstream_version_gate(monkeypatch):
    """fallback UA 必须同时过版本门槛并带 hub 形态；否则 gemini-4/流式都废。

    2026-11-15 实测（两个账号、交错 A/B 多轮）：
    1. 版本门槛：antigravity/2.0.3 的 streamGenerateContent 返回单事件固定文案
       「This version of Antigravity is no longer supported.」，没进模型；2.9.0
       起才给真回复。X-Client-Version 不是门槛，单独改它无效。
    2. 形态门槛：生成 4 族只认 ``antigravity/hub/<v> (aidev_client; ...)``；
       旧形态 ``antigravity/<v> <os>/<arch>`` 对 gemini-4-* 恒 404（其余正常），
       且 UA 版本 < 2.23.0 同样拿不到。

    锁具体值而不是只锁「等于常量」：上一版常量就是 2.0.3，若有人改回旧值，
    这条断言当场红，而不是等用户选模型才发现拿到 404 或废话。
    """
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [])

    assert fp.FALLBACK_UA_VERSION == "2.43.1"
    assert fp.FALLBACK_CLIENT_VERSION == "2.43.1"
    assert fp._at_least(fp.FALLBACK_UA_VERSION, fp.MIN_UA_VERSION)
    assert fp.user_agent("gemini-3.8-flash-tiered").startswith(
        "antigravity/hub/2.43.1 (aidev_client; os_type="
    )
    h = fp.auth_headers("tok", stream=True)
    # 三个客户端标识头必须都在（上游对「有效 token 但不像客户端」的请求回裸 429）。
    assert h["X-Client-Version"] == "2.43.1"
    assert h["User-Agent"].startswith("antigravity/hub/2.43.1 (aidev_client; ")


def test_user_agent_shape_unlocks_gemini4_family():
    """UA 必须是 ``antigravity/hub/<v> (<meta>)``：hub/ 路径段与圆括号缺一不可。

    实测矩阵（2026-11-15，gemini-4-hydrogen-high）：只有带 hub/ 且带括号元数据
    的形态返回 200；缺任一项均 404。这里锁死形态，避免「优化」成别的样子。
    """
    from buddy_proxy.antigravity import fingerprint as fp

    ua = fp.user_agent()
    assert ua.startswith("antigravity/hub/")
    assert ")" in ua
    metadata = ua.split("(", 1)[1]
    assert metadata.startswith("aidev_client; os_type=")
    assert "; arch=" in metadata
    # model 参数仅为兼容旧调用，不改变原生 UA。
    assert fp.user_agent("gemini-4-argon-high") == ua


def test_local_product_json_below_floor_falls_back(monkeypatch, tmp_path):
    """本机装的是老客户端时，UA 版本仍抬到 fallback（Gemini 4 有 ≥2.23.0 门槛）。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)
    product = tmp_path / "product.json"
    product.write_text('{"ideVersion": "2.10.0", "version": "1.90.0"}', encoding="utf-8")
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [product])

    ua_ver, client_ver = fp._detect_versions()
    assert ua_ver == fp.FALLBACK_UA_VERSION  # 低于门槛 -> 抬到 fallback
    assert client_ver == "1.90.0"  # X-Client-Version 跟随本机，不抬


def test_local_product_json_prerelease_suffix_kept(monkeypatch, tmp_path):
    """带预发布后缀的本机版本仍按数字段比较，达标就别无谓掉回 fallback。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    monkeypatch.setattr(fp, "_UA_VERSION", None)
    monkeypatch.setattr(fp, "_LOCAL_UA_VERSION", "")
    monkeypatch.setattr(fp, "_CLIENT_VERSION", None)
    product = tmp_path / "product.json"
    product.write_text(
        '{"ideVersion": "2.32.1-beta.3", "version": "1.110.0"}', encoding="utf-8"
    )
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [product])

    assert fp._version_tuple("2.32.1-beta.3") == (2, 32, 1)
    assert fp._version_tuple("2.32.1+build") == (2, 32, 1)
    assert fp._version_tuple("") is None
    assert fp._version_tuple("garbage") is None
    ua_ver, _client_ver = fp._detect_versions()
    assert ua_ver == "2.32.1-beta.3"  # >= MIN_UA_VERSION，保留本机真实版本


def test_fingerprint_reads_info_plist_and_aligns_client_version(monkeypatch, tmp_path):
    """新版 Electron Antigravity.app 无 product.json，须读 Info.plist 并对齐双头。"""
    import plistlib
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    plist_path = tmp_path / "Info.plist"
    plist_path.write_bytes(plistlib.dumps({
        "CFBundleShortVersionString": "2.38.0",
        "CFBundleVersion": "2.38.0",
    }))
    refresh_calls: list[bool] = []
    monkeypatch.setattr(fp, "_schedule_refresh", lambda: refresh_calls.append(True))
    monkeypatch.setattr(fp, "_info_plist_paths", lambda: [plist_path])

    h = fp.auth_headers("tok")
    assert fp.ua_version() == "2.38.0"
    assert fp.client_version() == "2.38.0"
    assert h["User-Agent"].startswith("antigravity/hub/2.38.0 (aidev_client; ")
    assert h["X-Client-Version"] == "2.38.0"
    assert refresh_calls == [], "本机有效版本优先，不应触发冗余 manifest 刷新"


def test_fingerprint_info_plist_falls_back_to_bundle_version_and_second_path(monkeypatch, tmp_path):
    """首个路径缺失时继续检查候选路径，缺 ShortVersion 时退回 CFBundleVersion。"""
    import plistlib
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    missing = tmp_path / "missing" / "Info.plist"
    second = tmp_path / "user" / "Info.plist"
    second.parent.mkdir()
    second.write_bytes(plistlib.dumps({"CFBundleVersion": "2.39.0"}))
    monkeypatch.setattr(fp, "_info_plist_paths", lambda: [missing, second])

    assert fp.ua_version() == "2.39.0"
    assert fp.client_version() == "2.39.0"


def test_fingerprint_info_plist_below_floor_lifts_both_headers(monkeypatch, tmp_path):
    """Info.plist 版本低于门槛时，UA 与 X-Client-Version 一起抬到动态版本，避免脱节。"""
    import plistlib
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    plist_path = tmp_path / "Info.plist"
    plist_path.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "2.10.0"}))
    monkeypatch.setattr(fp, "_info_plist_paths", lambda: [plist_path])

    assert fp.ua_version() == fp.FALLBACK_UA_VERSION
    assert fp.client_version() == fp.FALLBACK_UA_VERSION


def test_fingerprint_client_version_tracks_dynamic_manifest_updates(monkeypatch):
    """动态模式下 manifest 刷新后，User-Agent 与 X-Client-Version 同步前进。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    assert fp.ua_version() == fp.FALLBACK_UA_VERSION
    assert fp.client_version() == fp.FALLBACK_UA_VERSION

    monkeypatch.setattr(fp, "_LATEST_VERSION", "2.45.0")
    h = fp.auth_headers("tok")
    assert h["User-Agent"].startswith("antigravity/hub/2.45.0 (aidev_client; ")
    assert h["X-Client-Version"] == "2.45.0"


def test_fingerprint_env_ua_override_aligns_client_version(monkeypatch, tmp_path):
    """仅设置 ANTIGRAVITY_UA_VERSION 时 X-Client-Version 自动对齐，不回落旧常数。"""
    import plistlib
    from buddy_proxy.antigravity import fingerprint as fp

    plist_path = tmp_path / "Info.plist"
    plist_path.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "2.38.0"}))
    monkeypatch.setattr(fp, "_info_plist_paths", lambda: [plist_path])
    monkeypatch.setenv("ANTIGRAVITY_UA_VERSION", "2.44.0")
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)

    h = fp.auth_headers("tok")
    assert h["User-Agent"].startswith("antigravity/hub/2.44.0 (aidev_client; ")
    assert h["X-Client-Version"] == "2.44.0"


def test_fingerprint_cold_start_refreshes_with_low_uptime_and_respects_retry_backoff(monkeypatch):
    """系统开机不足 6 小时（monotonic < TTL）首次检查仍须触发刷新，失败后按 retry 间隔退避。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    now = [10.0]
    monkeypatch.setattr(fp.time, "monotonic", lambda: now[0])
    calls: list[float] = []
    monkeypatch.setattr(fp, "_schedule_refresh", lambda: calls.append(now[0]))

    assert fp.ua_version() == fp.FALLBACK_UA_VERSION
    assert calls == [10.0]

    # 模拟一次刷新失败：写 _LATEST_RETRY_AT = now + _VERSION_RETRY_S
    monkeypatch.setattr(fp, "_fetch_latest_version", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    fp._refresh_latest_version()
    calls.clear()

    now[0] = 10.0 + fp._VERSION_RETRY_S - 1.0
    fp._refresh_latest_if_stale()
    assert calls == [], "失败退避期内不应重复刷新"

    now[0] = 10.0 + fp._VERSION_RETRY_S + 1.0
    fp._refresh_latest_if_stale()
    assert calls == [now[0]]


def test_product_json_missing_first_path_checks_second_path(monkeypatch, tmp_path):
    """product.json 首个路径不存在时不能提前跳出循环，应继续检查第二个路径。"""
    from buddy_proxy.antigravity import fingerprint as fp

    monkeypatch.delenv("ANTIGRAVITY_UA_VERSION", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_VERSION", raising=False)
    missing = tmp_path / "missing" / "product.json"
    second = tmp_path / "user" / "product.json"
    second.parent.mkdir()
    second.write_text('{"ideVersion": "2.37.0", "version": "1.112.0"}', encoding="utf-8")
    monkeypatch.setattr(fp, "_product_json_paths", lambda: [missing, second])

    assert fp.ua_version() == "2.37.0"
    assert fp.client_version() == "1.112.0"


def test_billing_header_stripped_with_zero_width_and_non_first_system_and_developer():
    import json

    from buddy_proxy.antigravity.convert import chat_to_antigravity_request

    req = chat_to_antigravity_request(
        {
            "messages": [
                {"role": "system", "content": "Intro line."},
                {
                    "role": "system",
                    "content": "  X-Anthropic-\u200bBilling-Header: cc_version=2.1; cc_entrypoint=cli;\nKeep me.",
                },
                {
                    "role": "developer",
                    "content": "\t x-anthropic-billing-header: v=2;\nYou are Open\u200bCode.\nKeep dev rule.",
                },
                {"role": "user", "content": "hello"},
            ]
        },
        project_id="p1",
        model="gemini-4-argon-medium",
        account_id="acct-1",
    )
    rendered = json.dumps(req["request"]["contents"], ensure_ascii=False).lower()
    assert "x-anthropic-billing-header" not in rendered
    assert "cc_version=2.1" not in rendered
    assert "keep me." in rendered
    assert "keep dev rule." in rendered
    assert "you are opencode" not in rendered
    assert "you are the assistant" in rendered


def test_third_party_harness_identity_scrub_without_overmatching():
    from buddy_proxy.antigravity.convert import scrub_identity_for_content

    samples = [
        "You are OpenCode, an interactive coding agent.",
        "You are Cline, an autonomous coding agent.",
        "You are Roo Code, a helpful assistant.",
        "You are Roo, a coding agent.",
        "You are Aider, a pair programmer.",
        "You are Cursor, an AI editor.",
        "You are Windsurf, an AI IDE.",
        "You are OpenClaw, an assistant.",
    ]
    for sample in samples:
        cleaned = scrub_identity_for_content(sample)
        assert cleaned.startswith("You are the assistant"), f"未中和: {sample} -> {cleaned}"

    # 正常讨论工具名称与形近词不能误伤
    untouched = [
        "How do I install OpenCode on macOS?",
        "Compare Cline, Roo Code, Aider, Cursor, Windsurf, and OpenClaw.",
        "You are Root user on this container.",
        "You are Room 404 occupant.",
    ]
    for text in untouched:
        assert scrub_identity_for_content(text) == text


def test_non_text_first_turn_keeps_session_id_and_labels_stable():
    from buddy_proxy.antigravity.session import apply_agent_envelope

    cases = [
        [{"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgoAAAANS"}}],
        [{"fileData": {"mimeType": "application/pdf", "fileUri": "https://example.com/doc.pdf"}}],
        [{"functionResponse": {"name": "read_file", "id": "call-1", "response": {"content": "ok"}}}],
    ]
    for i, first_parts in enumerate(cases):
        env1 = {"request": {"contents": [{"role": "user", "parts": first_parts}]}}
        env2 = {
            "request": {
                "contents": [
                    {"role": "user", "parts": first_parts},
                    {"role": "model", "parts": [{"text": "I see it."}]},
                    {"role": "user", "parts": [{"text": "follow up question"}]},
                ]
            }
        }
        acct = f"acct-nontext-{i}"
        apply_agent_envelope(env1, account_id=acct, model="gemini-4-argon-medium")
        apply_agent_envelope(env2, account_id=acct, model="gemini-4-argon-medium")
        assert env1["request"]["sessionId"] == env2["request"]["sessionId"]
        assert env1["request"]["labels"]["cascade_id"] == env2["request"]["labels"]["cascade_id"]
        assert env1["request"]["labels"]["trajectory_id"] == env2["request"]["labels"]["trajectory_id"]
