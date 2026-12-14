"""MiniMax 官方通道单测 —— 全离线，不访问上游。

锁定的契约（2026-12-13 接入时以真实 key 实测确认，见各测试注释）：

1. **三协议原生直通**：openai/responses/anthropic 各有自己的上游路径，其中
   anthropic 挂在 ``/anthropic`` 前缀下。**转发必须用 original**（协议转换前的
   请求体）——拿 routes 转好的 chat 形态去打 responses/anthropic 上游会 400。
2. **官方 id 带大写**：``MiniMax-M4``，与 CodeBuddy 静态表的小写 ``minimax-m4``
   不撞车（``_is_codebuddy_model`` 只按原样比对、不小写化）；但本地仍要有
   别名兜住「照着 CodeBuddy 目录敲小写名」的用户。
3. **裸名撞车让位**：``route_priority=50`` 低于 CodeBuddy 的 100，加
   ``--minimax`` 不得把既有流量静默改道到计费的官方 API。
4. **非流式响应必须先读**：``send(stream=True)`` 后直接 ``resp.json()`` 会抛
   ``ResponseNotRead``——deepseek 接入时真踩到过，用测试钉住。
5. **额度只有百分比**：``/v1/coding_plan/remains`` 的 ``*_count`` 字段恒为 0，
   没有绝对分母，所以只给 ``unit: percent``、**不编 total**，也不填
   ``expire_ts``（窗口重置不是权益到期）。

运行：
    .venv/bin/python -m pytest tests/test_minimax_provider.py -v
"""
from __future__ import annotations

import asyncio
import json
import pathlib

import httpx
import pytest

from buddy_proxy.providers import minimax as mm_mod
from buddy_proxy.providers.minimax import (
    DEFAULT_MODELS,
    MODEL_ALIASES,
    MiniMaxProvider,
    resolve_api_key,
    secret_file_path,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """隔离状态目录与 key 环境变量，绝不读真实用户 key。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_BASE_URL", raising=False)


def _provider(handler, *, key: str = "sk-test") -> MiniMaxProvider:
    """构造 provider 并把它的 httpx client 换成 MockTransport。"""
    p = MiniMaxProvider(api_key=key, base_url="https://api.minimax.test")
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


def _recording_provider():
    """记录发往上游的 (path, body, headers)，返回一个普通 JSON 响应。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        seen["anthropic_version"] = request.headers.get("anthropic-version")
        return httpx.Response(200, json=_CHAT_JSON)

    return _provider(handler), seen


_CHAT_JSON = {
    "id": "076cb31a72bde3a26716ea034123f43c", "object": "chat.completion",
    "model": "MiniMax-M4",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi",
                                         "name": "MiniMax AI", "audio_content": "",
                                         "reasoning_content": "We need answer"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}

#: 2026-12-13 真实响应（脱敏到无关字段）。``*_count`` 全是 0——官方只报百分比。
_REMAINS_PAYLOAD = {
    "model_remains": [{
        "start_time": 1797095445912,
        "end_time": 1797113445912,
        "remains_time": 17999994,
        "current_interval_total_count": 0,
        "current_interval_usage_count": 0,
        "model_name": "general",
        "current_weekly_total_count": 0,
        "current_weekly_usage_count": 0,
        "weekly_start_time": 1797083061774,
        "weekly_end_time": 1797687861774,
        "weekly_remains_time": 592415856,
        "current_interval_status": 1,
        "current_interval_remaining_percent": 100,
        "current_weekly_status": 1,
        "current_weekly_remaining_percent": 89,
    }],
    "base_resp": {"status_code": 0, "status_msg": "success"},
}

#: 官方 ``/v1/models`` 的真实形状：只有 id/created/owned_by，**没有任何能力字段**。
_MODELS_PAYLOAD = {
    "object": "list",
    "data": [
        {"id": "MiniMax-M4", "object": "model", "created": 1796276720, "owned_by": "minimax"},
        {"id": "MiniMax-M3.1-Flash", "object": "model", "created": 1789556118, "owned_by": "minimax"},
        {"id": "MiniMax-M2", "object": "model", "created": 1761530400, "owned_by": "minimax"},
    ],
}


# ---------------------------------------------------------------------------
# 凭据 / 基址
# ---------------------------------------------------------------------------

def test_api_key_env_wins_over_file(tmp_path, monkeypatch):
    """env 优先于 key 文件（与 glm/ark/deepseek 同约定）。"""
    secret_file_path().write_text("file-key")
    monkeypatch.setenv("MINIMAX_API_KEY", "env-key")
    assert resolve_api_key() == "env-key"


def test_api_key_reads_file_with_name_value(tmp_path):
    """key 文件支持 ``name=value`` 形状（与 zcode/glm 的读取实现同源）。"""
    secret_file_path().write_text("MINIMAX_API_KEY=file-key\nignored-second-line\n")
    assert resolve_api_key() == "file-key"


def test_base_url_override(monkeypatch):
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://relay.example.com/")
    p = MiniMaxProvider(api_key="k")
    assert p.health()["base_url"] == "https://relay.example.com"


def test_missing_key_raises_actionable_401():
    """没 key 时必须给出**可照着做**的 401，而不是一句 authentication failed。"""
    p = MiniMaxProvider(api_key="", base_url="https://api.minimax.test")
    with pytest.raises(Exception) as ei:
        p.ensure_auth()
    assert ei.value.status_code == 401
    msg = str(ei.value.detail)
    assert "MINIMAX_API_KEY" in msg
    assert "minimax_api_key" in msg


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------

def test_default_models_exclude_retired_ids():
    """兜底表**不能**照抄上游目录：M2 / M2.1 系列实测已下线（404）。

    上游 ``/v1/models`` 仍列着 ``MiniMax-M2`` / ``MiniMax-M2.1`` 及其 highspeed
    变体，但打 chat 端点是 ``404 The model "…" is no longer available. (2069)``。
    目录里留着它们，用户选中一个必然失败。
    """
    for retired in ("MiniMax-M2", "MiniMax-M2.1", "MiniMax-M2.1-highspeed"):
        assert retired not in DEFAULT_MODELS, f"{retired} 实测 404，不该进兜底目录"


def test_default_models_carry_capability_metadata():
    """能力字段不能只留 id：/v1/models 的图片能力判断直接读这些字段。

    漏写会让首次刷新前的 ``MiniMax-M4`` 被报成纯文本，客户端据此把用户发的
    图片整张剥掉——而它其实原生支持读图（实测纯红图答「红色」）。
    """
    for mid, spec in DEFAULT_MODELS.items():
        assert "images" in spec, f"{mid} 缺 images 字段"
        assert "input_modalities" in spec, f"{mid} 缺 input_modalities"
        assert "tool_call" in spec, f"{mid} 缺 tool_call"
        assert isinstance(spec.get("max_output"), int), f"{mid} 缺 max_output"


def test_only_measured_vision_models_declare_images():
    """``images`` 按实测给，不按家族猜。

    512px 纯红图让每个模型答颜色名：只有 ``MiniMax-M4`` 与
    ``MiniMax-M3.1-Flash`` 答对「红色」；``MiniMax-M3`` 与全部 M2.x 的回复是
    「no image attached」——它们**收不到**图。给它们声明 ``images: true`` 会让
    客户端把图发过去、然后收到一句答非所问。
    """
    vision = {mid for mid, spec in DEFAULT_MODELS.items() if spec["images"]}
    # ``DeepSeek-Flash`` 是例外：它不是 MiniMax 家族、没做过红图实测，``images``
    # 是从同源条目（DeepSeek 官方 ``deepseek-flash`` = V4.1-Flash、qoder 的
    # ``dfmodel`` 标 is_vl）沿用的。错报成纯文本会让客户端把图整张剥掉，比多报
    # 一次「图看不见」更糟——额度恢复后要补实测，届时从这里移出。
    assert vision == {"MiniMax-M4", "MiniMax-M3.1-Flash", "DeepSeek-Flash"}


def test_default_models_never_declare_context_window():
    """刻意不填 ``context_window``：输入窗口没做边界实测。

    填一个编的数会让 ``context_guard`` 拿它去截断用户消息；留空时守卫按契约
    跳过截断、原样放行（CodeBuddy 静态表里 ``minimax-m4`` 的 1M 是那条链路
    自己的实测，不代表官方端点）。
    """
    for mid, spec in DEFAULT_MODELS.items():
        assert "context_window" not in spec, f"{mid} 不该声明未实测的窗口"
        assert "max_input" not in spec, f"{mid} 不该声明未实测的输入上限"


def test_refresh_models_intersects_with_local_capabilities():
    """刷新目录 = 本地实测表 ∩ 上游目录，能力取本地实测表。

    上游目录**不报**任何能力字段；本地表的 ``images`` / ``max_output`` 必须补
    上去，否则刷新一次就把图片能力弄丢了。上游有、本地表没有的 id 不能进目录
    ——已下线的 ``MiniMax-M2`` 照搬上游就会让用户选中一个必然 404 的名字。
    """
    p = _provider(lambda r: httpx.Response(200, json=_MODELS_PAYLOAD))
    models = asyncio.run(p.refresh_models())
    by_id = {m["id"]: m for m in models}
    assert set(by_id) == {"MiniMax-M4", "MiniMax-M3.1-Flash"}
    assert by_id["MiniMax-M4"]["images"] is True
    assert by_id["MiniMax-M4"]["max_output"] == 262144
    # 上游仍列着、本地实测表没有的 id（含已下线的 M2）：整条丢弃，不进目录
    assert "MiniMax-M2" not in by_id


def test_refresh_models_drops_ids_upstream_delisted():
    """上游下架的 id 要立刻从目录里消失——上游是剔除方向的权威。"""
    p = _provider(lambda r: httpx.Response(
        200, json={"data": [{"id": "MiniMax-M4"}]}))
    by_id = {m["id"] for m in asyncio.run(p.refresh_models())}
    assert by_id == {"MiniMax-M4"}


def test_refresh_models_warns_about_unmeasured_upstream_ids(caplog):
    """白名单挡掉的 id 不能静默消失——上游上新模型时得在日志里看得见。"""
    p = _provider(lambda r: httpx.Response(200, json=_MODELS_PAYLOAD))
    with caplog.at_level("WARNING", logger="buddy_proxy.providers.minimax"):
        asyncio.run(p.refresh_models())
    assert "MiniMax-M2" in caplog.text


def test_refresh_models_empty_intersection_keeps_old_catalog():
    """上游目录里一个本地实测模型都没有时抛错并保留旧目录，不能清空成空表。"""
    p = _provider(lambda r: httpx.Response(
        200, json={"data": [{"id": "MiniMax-M2"}]}))
    before = [m["id"] for m in p.models()]
    with pytest.raises(RuntimeError):
        asyncio.run(p.refresh_models())
    assert [m["id"] for m in p.models()] == before


def test_refresh_models_failure_keeps_old_catalog():
    """拉取失败必须保留旧目录，不能清空成空表。"""
    def handler(r):
        return httpx.Response(500, text="boom")

    p = _provider(handler)
    before = [m["id"] for m in p.models()]
    with pytest.raises(RuntimeError):
        asyncio.run(p.refresh_models())
    assert [m["id"] for m in p.models()] == before


# ---------------------------------------------------------------------------
# 别名
# ---------------------------------------------------------------------------

def test_alias_maps_lowercase_names_to_official():
    """CodeBuddy/trae 目录里的小写连字符写法要归一到官方 id。

    官方对 ``minimax-m4`` 是 400 而不是自动归一，用户照着别家目录敲必然吃 400。
    """
    assert MODEL_ALIASES["minimax-m4"] == "MiniMax-M4"
    assert MODEL_ALIASES["minimax-m3.1-flash"] == "MiniMax-M3.1-Flash"
    for alias, official in MODEL_ALIASES.items():
        assert official in DEFAULT_MODELS, f"别名 {alias} 指向了不存在的 {official}"


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

def test_openai_forward_uses_body_and_official_path():
    p, seen = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "minimax-m4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False},
        "openai"))
    assert resp.status_code == 200
    assert seen["path"] == "/v1/chat/completions"
    # 别名在发上游前必须归一：官方不认 minimax-m4
    assert seen["body"]["model"] == "MiniMax-M4"
    assert seen["auth"] == "Bearer sk-test"


def test_responses_forward_uses_original_body():
    """responses 必须发 original（Responses 形状），不是转换后的 chat。"""
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "input": "hi", "max_output_tokens": 16,
                "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "responses", original=original))
    assert seen["path"] == "/v1/responses"
    assert "input" in seen["body"], "发出去的应是 Responses 形状（input）"
    assert "messages" not in seen["body"]


def test_anthropic_forward_uses_anthropic_prefix():
    """anthropic 的上游路径带 /anthropic 前缀，且请求体用 original。"""
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "anthropic", original=original))
    assert seen["path"] == "/anthropic/v1/messages"
    assert seen["body"]["max_tokens"] == 16
    # 官方该端点两种认证头都收，但 anthropic-version 是 Claude Code 那类客户端的
    # 行为契约，带上更稳。
    assert seen["anthropic_version"] == "2023-06-01"


def test_openai_forward_does_not_send_anthropic_version():
    """openai 协议不该多带 anthropic-version（有些网关会据此改响应形状）。"""
    p, seen = _recording_provider()
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "openai"))
    assert seen["anthropic_version"] is None


def test_internal_fields_are_not_forwarded():
    """路由层塞的 ``_`` 前缀内部字段不能发给上游。"""
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False,
         "_buddy_internal": "x"}, "openai"))
    assert "_buddy_internal" not in seen["body"]


def test_nonstream_response_is_read_before_json():
    """非流式必须显式 aread()，否则 httpx 抛 ResponseNotRead。

    ``client.send(stream=True)`` 之后 body 是未读的，直接 ``resp.json()`` 会被
    httpx 拒，整个非流式路径全 502（deepseek 接入时真踩到过）。
    """
    p, _ = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert resp.status_code == 200
    assert json.loads(resp.body)["model"] == "MiniMax-M4"


def test_streaming_passes_through_sse():
    sse = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
           b'data: [DONE]\n\n')

    def handler(r):
        return httpx.Response(200, content=sse,
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)

    async def run():
        resp = await p.forward(
            {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
             "stream": True}, "openai")
        chunks = [c async for c in resp.body_iterator]
        return resp, b"".join(chunks)

    resp, body = asyncio.run(run())
    assert resp.media_type == "text/event-stream"
    assert body == sse, "SSE 必须原样透传，不做本地转换"


def test_upstream_error_is_passed_through():
    """上游 4xx 原样透传（含官方 OpenAI 形状错误体），不吞成 502。"""
    err = {"type": "error", "error": {"type": "not_found_error",
                                      "message": 'The model "MiniMax-M2" is no longer available. (2069)'}}

    def handler(r):
        return httpx.Response(404, json=err)

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M2", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert resp.status_code == 404
    assert "no longer available" in json.loads(resp.body)["error"]["message"]


def test_transport_error_becomes_502():
    def handler(r):
        raise httpx.ConnectError("boom")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward(
            {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
             "stream": False}, "openai"))
    assert ei.value.status_code == 502


def test_timeout_becomes_504():
    def handler(r):
        raise httpx.ReadTimeout("slow")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward(
            {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert ei.value.status_code == 504


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------

def test_quota_reports_percent_windows_without_fake_total():
    """两条窗口都是 ``unit: percent``、**不编 total**。

    官方 ``*_count`` 字段恒为 0，没有绝对分母；编一个 total 出来会让「已用 X%」
    看着像上游真报了数。
    """
    q = mm_mod.parse_remains(_REMAINS_PAYLOAD)
    items = q["items"]
    assert len(items) == 2
    assert items[0]["label"] == "5 小时窗口"
    assert items[1]["label"] == "周窗口"
    for it in items:
        assert it["unit"] == "percent"
        assert it["total"] is None, "没有绝对分母，不该编一个出来"
        assert it["used"] is None
        assert it["remaining"] is None
    # percent 是**已用**占比（本仓库约定），上游给的是剩余占比，要翻过来
    assert items[0]["percent"] == 0.0     # 剩 100%
    assert items[1]["percent"] == 11.0    # 剩 89%


def test_quota_reset_ts_is_seconds_not_milliseconds():
    """上游给毫秒时间戳，本仓库统一用秒（前端按 ``new Date(ts * 1000)`` 渲染）。"""
    q = mm_mod.parse_remains(_REMAINS_PAYLOAD)
    assert q["items"][0]["reset_ts"] == 1797113445
    assert q["items"][1]["reset_ts"] == 1797687861


def test_quota_never_sets_expire_ts():
    """窗口重置 ≠ 权益到期：填 expire_ts 会让横幅把「每 5 小时重置」误报成「快到期」。"""
    q = mm_mod.parse_remains(_REMAINS_PAYLOAD)
    for it in q["items"]:
        assert it["expire_ts"] is None


def test_quota_business_error_beats_http_200():
    """官方习惯回 200 + ``base_resp.status_code != 0``，只看 HTTP 会把 key 无效当额度 0。"""
    payload = {"base_resp": {"status_code": 1004, "status_msg": "invalid api key"},
               "model_remains": []}
    with pytest.raises(RuntimeError) as ei:
        mm_mod.parse_remains(payload)
    assert "1004" in str(ei.value)
    assert "invalid api key" in str(ei.value)


def test_quota_raises_on_empty_windows():
    with pytest.raises(RuntimeError):
        mm_mod.parse_remains({"model_remains": [], "base_resp": {"status_code": 0}})


def test_quota_raises_when_no_window_field_found():
    """字段名对不上（上游改版）时报错，比画一屏只有标题的空行诚实。"""
    with pytest.raises(RuntimeError):
        mm_mod.parse_remains({"model_remains": [{"model_name": "general"}],
                              "base_resp": {"status_code": 0}})


def test_quota_multi_row_labels_avoid_account_syntax():
    """多行展开时行标识**不能用 ``#N``**：那是账号序号的约定。

    用了会让单通道被 ``benefits._quota_account_count`` 误判成多账号、凭空多出
    负载均衡开关。
    """
    row = dict(_REMAINS_PAYLOAD["model_remains"][0])
    other = {**row, "model_name": "vision", "current_interval_remaining_percent": 50}
    q = mm_mod.parse_remains({"model_remains": [row, other],
                              "base_resp": {"status_code": 0}})
    assert len(q["items"]) == 4
    labels = [it["label"] for it in q["items"]]
    assert labels == ["general · 5 小时窗口", "general · 周窗口",
                      "vision · 5 小时窗口", "vision · 周窗口"]
    for label in labels:
        assert "#" not in label


def test_quota_raises_without_key():
    p = MiniMaxProvider(api_key="", base_url="https://api.minimax.test")
    with pytest.raises(RuntimeError):
        p.quota()


def test_quota_clamps_out_of_range_percent():
    """上游给越界值时钳到 0~100，别让进度条画出界。"""
    row = dict(_REMAINS_PAYLOAD["model_remains"][0])
    row["current_interval_remaining_percent"] = 150
    row["current_weekly_remaining_percent"] = -20
    q = mm_mod.parse_remains({"model_remains": [row], "base_resp": {"status_code": 0}})
    assert q["items"][0]["percent"] == 0.0
    assert q["items"][1]["percent"] == 100.0


# ---------------------------------------------------------------------------
# 路由名分：裸名撞车让位（写死的安全边界，别静默花钱）
# ---------------------------------------------------------------------------

def test_route_priority_lower_than_codebuddy():
    """route_priority 必须低于 CodeBuddy 的 100。

    否则加 ``--minimax`` 会把既有流量静默改道到**计费的官方 API** 上——用户没
    点名，钱却花了。要显式走官方就写 ``minimax/MiniMax-M4``。
    """
    from buddy_proxy.codebuddy_provider.forward import _CODEBUDDY_ROUTE_PRIORITY
    assert MiniMaxProvider.route_priority < _CODEBUDDY_ROUTE_PRIORITY


def test_official_ids_do_not_collide_with_static_table():
    """官方 id（带大写）与 CodeBuddy 静态表的小写 id 不撞车。

    ``_is_codebuddy_model`` 只按**原样**比对、不小写化，所以 ``MiniMax-M4`` 不在
    静态表里、``minimax-m4`` 在。这条把「为什么官方名不会被静态表抢走」钉住：
    哪天有人把静态表 id 改成官方写法，route_priority 的让位才真正生效。
    """
    from buddy_proxy.codebuddy_provider.forward import _codebuddy_static_ids

    static = _codebuddy_static_ids()
    for mid in DEFAULT_MODELS:
        assert mid not in static, f"{mid} 与静态表撞车了——裸名会归谁需要重新确认"
    assert "minimax-m4" in static, "前提变了：静态表里没有小写 minimax-m4 了"


def test_accepts_model_exact_and_prefixed():
    p = MiniMaxProvider(api_key="k", base_url="https://api.minimax.test")
    assert p.accepts_model("MiniMax-M4")
    assert p.accepts_model("minimax/MiniMax-M4")
    assert not p.accepts_model("glm-5.3")
    assert not p.accepts_model("")


def test_alias_never_wins_in_exact_round():
    """``aliases=False`` 时只做 id 精确匹配——别名轮是兜底，不能抢占。

    小写 ``minimax-m4`` 是 CodeBuddy 静态表的 id：本通道在精确轮**不认**它，
    归 CodeBuddy；只有精确轮全都没命中时才由别名轮接住。
    """
    p = MiniMaxProvider(api_key="k", base_url="https://api.minimax.test")
    assert not p.accepts_model("minimax-m4", aliases=False)
    assert p.accepts_model("minimax-m4", aliases=True)


def test_colliding_bare_name_never_reaches_the_paid_channel(monkeypatch):
    """撞车裸名绝不能改道到**付费的**官方 API。

    这是加 ``--minimax`` 最容易造成的意外：用户原本的 ``minimax-m4`` 请求
    （走 CodeBuddy 订阅额度）突然开始按 token 花官方余额，而他从没点名要官方。
    route_priority=50 让本通道在裸名撞车时退让。
    """
    from types import SimpleNamespace
    from unittest import mock
    from buddy_proxy.core import state as st
    from buddy_proxy.codebuddy_provider.forward import _resolve_auto

    mm = MiniMaxProvider(api_key="k", base_url="https://api.minimax.test")
    # 一个声明了同名模型、且**没有** route_priority 属性的通道（模拟 traepat）。
    # 刻意不写 route_priority=None：那会让 hasattr() 为真、进而在
    # ``p.route_priority < 100`` 处 TypeError 被吞掉，与真实通道行为不符。
    class _OtherChannel:
        id = "traepat"

        @staticmethod
        def accepts_model(m, aliases=True):
            return m == "minimax-m4"

    other = _OtherChannel()
    fake = SimpleNamespace(providers={"minimax": mm, "traepat": other},
                           default_provider="codebuddy", disabled_models=set(),
                           model_schedules={}, hidden_models=set(), disabled_providers=set(),
                           metrics=None, write_log=mock.MagicMock(), logger=mock.MagicMock(),
                           json_logger=mock.MagicMock(), runtime_info={})
    monkeypatch.setattr(st, "proxy_state", fake)

    owner = _resolve_auto(fake, "minimax-m4")
    assert owner is not mm, "撞车裸名被改道到付费官方了——用户会莫名开始花余额"
    assert owner.id == "traepat", "撞车裸名应仍归已声明它的那家通道"
    # 不撞车的官方写法照常自动路由到官方
    assert _resolve_auto(fake, "MiniMax-M4") is mm


def test_health_reports_models_and_base():
    p = MiniMaxProvider(api_key="k", base_url="https://api.minimax.test")
    h = p.health()
    assert h["configured"] is True
    assert h["base_url"] == "https://api.minimax.test"
    assert "MiniMax-M4" in h["models"]


# ---------------------------------------------------------------------------
# 接线：通道白名单 / 启动开关 / 脚本
# ---------------------------------------------------------------------------

def test_channel_is_registered_with_enable_hint():
    """``minimax`` 必须进白名单并有启用提示。

    不进 ``KNOWN_PROVIDER_IDS`` 有两个后果：通用中继可以占用这个名字（与内置
    通道抢 id），以及 ``minimax/<模型>`` 在通道没启用时不会报「通道未启用」而
    是整串漏给兜底通道。
    """
    from buddy_proxy.core.settings import KNOWN_PROVIDER_IDS, PROVIDER_ENABLE_HINTS
    assert "minimax" in KNOWN_PROVIDER_IDS
    assert "minimax" in PROVIDER_ENABLE_HINTS
    assert "--minimax" in PROVIDER_ENABLE_HINTS["minimax"]


def test_generic_relay_cannot_take_the_builtin_id():
    """通用中继不得占用内置通道名（``_parse_relay`` 会在同名时拒绝）。"""
    from buddy_proxy.providers.generic_relay import _parse_relay
    with pytest.raises(Exception):
        _parse_relay({"id": "minimax", "name": "x", "base_url": "https://x.test/v1",
                      "api": "openai-chat", "auth": "bearer", "models": []})


def test_login_guide_and_dispatch_are_wired():
    """``buddy login minimax`` 要有入口（python 侧 dispatch + shell 白名单）。"""
    from buddy_proxy.auth import login as auth_login
    assert "minimax" in auth_login.KNOWN_PROVIDERS
    assert "minimax" in auth_login._DISPATCH


def test_startup_scripts_enable_the_channel():
    """``proxy.sh`` 与 ``buddy`` 的默认启动参数都要带 ``--minimax``。

    只加 ``--minimax`` 参数不加进 EXTRA_ARGS 的话，合并后服务照常启动、通道却不
    注册——用户看不到任何异样，只会发现模型列表里没有 minimax。
    """
    repo = pathlib.Path(__file__).resolve().parents[1]
    for name in ("proxy.sh", "buddy"):
        text = (repo / name).read_text(encoding="utf-8")
        assert "--minimax" in text, f"{name} 的 EXTRA_ARGS 没带 --minimax"
    # shell 层 login 白名单也要放行（python 侧认的名字 shell 层都得接）。
    # 正则与 tests/test_login_cli.py 的白名单同步测试同款：按
    # ``provider="$1"`` 定位 cmd_login 那个 case，别用 split（cmd_start 里也有
    # ``case "$1" in``，切到第一个会拿错段落）。
    import re
    m = re.search(r"^\s*([a-z0-9|-]+)\)\s*\n\s*(?:#[^\n]*\n\s*)*provider=\"\$1\"",
                  (repo / "proxy.sh").read_text(encoding="utf-8"), re.M)
    assert m, "proxy.sh 的 cmd_login 白名单结构变了"
    assert "minimax" in set(m.group(1).split("|"))
