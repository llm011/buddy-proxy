"""原生 function calling 通道（chat_v3 / llm_raw_chat_v2 直通）。

2026-09 实测：llm_utils_chat 本身就是 raw-chat，原生支持 OpenAI 风格 tools
（parameters 需 JSON 字符串），响应 event:output 直接带按 index 增量合并的
tool_calls，多轮历史可结构化回放。上游按版本头门控模型能力，4001 拒绝时由
调用方回落文本协议（text_protocol）。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Iterator

from fastapi import HTTPException

from .config import (
    _NATIVE_FUNCTION,
    _WORK_CHAT_MAX_ATTEMPTS,
    TRAE_NONSTREAM_MAX_S,
    TRAE_SEMANTIC_TIMEOUT,
    map_model_for,
    resolve_trae_region,
)
from .credentials import _auth, _build_headers, _load_work_cred, _work_headers
from .sse import _SSEDecoder, _parse_sse
from .telemetry import finish_attempt, mark_final_success, response_outcome, start_attempt
from .text_protocol import _content_blocks

log = logging.getLogger(__name__)

# ───────────────────────── 原生 function calling 通道 ─────────────────────────
#
# 2026-09 实测：llm_utils_chat 本身就是 raw-chat（chat_v3 的 timing 事件名即
# llm_raw_chat_v2），原生支持 OpenAI 风格 tools。此前走"提示词教学 + 文本解析"
# 是因为版本头停在 20260401，新一代模型全被上游按版本门控拒成 4001，误判为
# "上游不支持原生 tools 参数"。版本头提上去之后：
#   - tools 形状：{type:"function", function:{name, description, parameters}}，
#     parameters 必须是 JSON **字符串**（Go schema 反序列化错误实测确认）；
#   - 响应流 event:output 直接带 tool_calls：[{index, id, type:"function",
#     function_call:{name, arguments}}]，按 index 增量合并（OpenAI delta 风格，
#     字段名是 function_call 不是 function）；reasoning_content 独立字段；
#   - 多轮历史可结构化回放：assistant 带 tool_calls、role:"tool" 带
#     tool_call_id，上游原生认识（实测模型正确读取工具结果续答）；
#   - 覆盖面：17 个模型 16 个原生可用（唯一例外 glm-5-turbo 不在 chat_v3
#     通道，靠下方 4001 兜底自动回落文本协议）；
#   - tool_choice：只收字符串（auto/required/none/工具名都过校验），但语义
#     未验证（'none' 下模型仍会调工具），因此暂不透传。

def _native_rejected(raw: str) -> bool:
    """判断原生通道响应是否为上游参数拒绝（应回落文本协议）。

    拒绝有两种壳：HTTP 400 + JSON 体（{"code":4001,...}），或 HTTP 200 +
    SSE error 事件（event:error / data:{"code":4001,...}）。二者都统一由
    本函数识别。其他错误码（鉴权 1001、限流 4011 等）不回落——文本协议
    同样会失败，原样上报更有诊断价值。
    """
    if not raw:
        return False
    if raw.lstrip().startswith("{"):
        try:
            return str(json.loads(raw).get("code")) == "4001"
        except Exception:
            return False
    try:
        for event, data in _parse_sse(raw):
            if event == "error" and str((data or {}).get("code")) == "4001":
                return True
    except Exception:
        return False
    return False


def _native_tools_payload(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """OpenAI tools 定义 -> 原生通道 tools 数组（parameters 序列化成 JSON 字符串）。"""
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict) or not t:
            continue
        fn = t["function"] if isinstance(t.get("function"), dict) else t
        name = fn.get("name") or t.get("name")
        if not name:
            continue
        params = fn.get("parameters") or t.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(params, str):
            params = json.dumps(params, ensure_ascii=False)
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": fn.get("description") or t.get("description") or "",
                "parameters": params,
            },
        })
    return out


_TOOL_IMAGE_PLACEHOLDER = "[image attached in the following user message]"
_TOOL_IMAGE_CAPTION = "[images returned by the tool calls above]"


def _native_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI messages -> 原生通道 messages（结构化历史，不做文本协议改写）。

    与 _extract_prompt 的关键差异：assistant.tool_calls 保持结构化
    （function_call 形状，2026-09 实测上游原生认识），role:tool 结果保持
    tool 角色 + tool_call_id，不转 user + [tool_result] 前缀。
    """
    out: list[dict[str, Any]] = []
    pending_images: list[dict[str, Any]] = []

    def flush_images() -> None:
        if pending_images:
            out.append({"role": "user", "content": [
                {"type": "text", "text": _TOOL_IMAGE_CAPTION}, *pending_images]})
            pending_images.clear()

    for m in messages:
        role = m.get("role", "user")
        if role not in ("tool", "function"):
            flush_images()
        content = _content_blocks(m.get("content"))
        tool_calls = m.get("tool_calls") if isinstance(m, dict) else None
        if role == "assistant" and tool_calls:
            tcs: list[dict[str, Any]] = []
            for j, c in enumerate(tool_calls):
                fn = c.get("function") if isinstance(c.get("function"), dict) else c
                args = fn.get("arguments", "")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                tcs.append({
                    "index": j,
                    "id": c.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function_call": {"name": fn.get("name") or "", "arguments": args},
                })
            # content 为空也要带空 text block（上游 schema 要求；实测空串即可）
            out.append({"role": "assistant", "content": content, "tool_calls": tcs})
        elif role in ("tool", "function"):
            images = [b for b in content if b.get("type") == "image_url"]
            if images:
                # 部分上游模型（实测 openrouter 系）拒收 tool 角色里的图片
                # （4001 param invalid），user 角色里的同一张图却正常识别。
                # 图片挪到这一串 tool 结果之后的 user 消息里，tool 内留文字
                # 占位——不能插在 tool 消息之间，否则并行工具调用的配对被打断。
                content = [b for b in content if b.get("type") != "image_url"]
                content.append({"type": "text", "text": _TOOL_IMAGE_PLACEHOLDER})
                pending_images.extend(images)
            out.append({
                "role": "tool",
                "tool_call_id": m.get("tool_call_id") or "",
                "name": m.get("name") or "tool",
                "content": content,
            })
        else:
            out.append({"role": role, "content": content})
    flush_images()
    return out


def _build_native_body(
    native_msgs: list[dict[str, Any]], trae_model: str, stream: bool,
    tools: list[dict[str, Any]] | None,
    *, max_mode: bool = False,
) -> dict[str, Any]:
    session_id = str(uuid.uuid4())
    body = {
        "messages": native_msgs,
        "model": trae_model,
        "function": _NATIVE_FUNCTION,
        "stream": stream,
        "request_id": session_id,
        "session_id": session_id,
    }
    # Max 模式请求级开关（见 max_mode.py）：仅对支持的模型、全局开关开启时注入。
    if max_mode:
        body["is_max_mode"] = True
    # ``config_name`` 是 Work 通道（traework2api）要求 model/config_name 成对的老约定。
    #
    # 【2026-11-26 纠正：glm-5.4 必须带 config_name，此前把它排除是错的】
    # 11-24 的结论「带 config_name → 1005，不带 → 正常出流」是在**只看是否出流**的
    # 口径下得出的——它漏掉了关键事实：不带 config_name 时网关**认不出 glm-5.4**，
    # 静默回落到默认模型 Seed-2.1-Turbo（账单记成 Seed、按 Seed 计费、分词器指纹
    # 也是 Seed 的：同一 prompt 90 tokens vs 真 GLM 的 54），等于所有账号都被偷换。
    # 带上 config_name 才路由到真 GLM-5.4；此时 1005 只在**套餐不含该模型**的账号
    # 上出现（免费号），付费号 200 且是真 GLM——这是账号权益问题，不是字段问题，
    # 由 forward 的 failover 按「账号+模型」跳过（provider._mark_entitlement_skip），
    # 绝不靠去掉字段来「修好」。
    #
    # 验证方法（别再只看是否出流）：同一 prompt 比对 prompt_tokens，或查官方消耗
    # 明细里记的模型名——见 trae/config.py 的 MODEL_IDS 注释。
    if not _omits_config_name(trae_model):
        body["config_name"] = trae_model
    tools_payload = _native_tools_payload(tools)
    if tools_payload:
        # 纯聊天请求不带 tools 键（实测裸请求与空数组均可，省略更干净）
        body["tools"] = tools_payload
    return body


#: 不吃 ``config_name`` 字段的模型（小写比对）。**当前为空**——glm-5.4 曾在这里，
#: 2026-11-26 证实那是误判（见 _build_native_body 注释）：不带它会被静默换成
#: Seed。新增模型若怀疑不吃 config_name，必须用**分词器指纹 / 官方账单模型名**验证
#: 后端真身，不能只看「是否出流」；确认 4001 且去掉就好转再加进来。
_NATIVE_NO_CONFIG_NAME: frozenset[str] = frozenset()


def _omits_config_name(trae_model: str) -> bool:
    """该上游模型名是否要省略 ``config_name``（见 ``_build_native_body`` 注释）。"""
    return str(trae_model or "").strip().lower() in _NATIVE_NO_CONFIG_NAME


class _NonStreamTimeout(TimeoutError):
    """非流式整读超过总时长上限（上游滴字拖死），调用方转 504、不重试。"""


def _read_all_bounded(response, max_s: float = TRAE_NONSTREAM_MAX_S) -> str:
    """整读响应体，超过 ``max_s`` 总时长即中断。

    urlopen 的 timeout 只约束单次 socket 阻塞；上游慢速滴字时可被无限拖延。
    逐块读 + 检查墙钟，到点抛 _NonStreamTimeout（与 PAT 通道同款防护）。
    """
    deadline = time.monotonic() + max_s
    parts: list[bytes] = []
    while True:
        if time.monotonic() > deadline:
            raise _NonStreamTimeout(f"非流式响应超过 {max_s}s 未完成")
        part = response.read1(65536)
        if not part:
            break
        parts.append(part)
    return b"".join(parts).decode("utf-8", errors="replace")


def _send_native_chat(
    native_msgs: list[dict[str, Any]], model: str, stream: bool,
    tools: list[dict[str, Any]] | None,
    *, max_mode: bool = False,
) -> str:
    """原生通道发送：Work 凭证优先，回退 IDE 凭证；返回原始 SSE/错误文本。

    HTTP 400（Go schema 拒绝的另一种壳）原样返回文本，交给调用方
    _native_rejected 判定回落，不在这里抛——文本协议兜底是对 4001 的
    正确响应，抛异常会跳过兜底。

    ``max_mode``：是否在请求体注入 ``is_max_mode``（由 provider 决策后下传，
    与 models() 声明的窗口一致，见 max_mode.py）。
    """
    # PAT provider 在 TraePatProvider._send_native_request 中显式分流；这里始终是
    # 个人 Work/IDE 通道。不能只按模型名判断，否则两套目录重叠时会串账号。
    #
    # 先取凭证再解析模型名：区域由**账号自己的 region** 决定（cred 落盘时写入），
    # 海外账号要用海外模型表——两区目录几乎不重叠（CN 是 GLM/Doubao/Qwen，海外是
    # Claude/GPT/Gemini 系），拿错表会把模型名映射到另一区不存在的 config_name。
    work = _load_work_cred()
    region = resolve_trae_region(work.get("region") if work else None)
    if region.key == "cn":
        # 2026-12-27 起 llm_utils_chat 对 CN 网关系统性 403 U002（官方客户端已改走
        # v5/generate），CN 原生通道改走 v5 明文 SSE（见 v5_chat.py）。
        from . import v5_chat
        return v5_chat.send_v5_chat(native_msgs, model, tools, max_mode=max_mode)
    trae_model = map_model_for(region.key, model)
    body = _build_native_body(native_msgs, trae_model, stream, tools, max_mode=max_mode)
    if work and work.get("access_token"):
        headers = _work_headers(work)
    else:
        token, user_id = _auth()
        headers = _build_headers(token, user_id)
    headers = {
        **headers,
        "Accept": "text/event-stream" if stream else "application/json",
    }
    # 聊天网关按区域取 chat_base，**不要**改用凭证里的 work["api_host"]：
    # 那是 OAuth 域，对该路径返回 404（2026-09 实测）。
    url = f"{region.chat_base}/api/agent/v3/llm_utils_chat"
    payload = json.dumps(body).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(1, _WORK_CHAT_MAX_ATTEMPTS + 1):
        attempt_meta = start_attempt(
            transport="native", request_id=body["request_id"], session_id=body["session_id"],
            model=trae_model, max_mode=max_mode, endpoint="llm_utils_chat")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = _read_all_bounded(resp)
                outcome = response_outcome(raw)
                finish_attempt(attempt_meta, outcome=outcome)
                if outcome == "response":
                    mark_final_success(attempt_meta)
                return raw
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:2000]
            if e.code == 400:
                finish_attempt(attempt_meta, outcome="fallback")
                # Go schema 拒绝的另一种壳：原样返回文本，交给 _native_rejected
                # 判定回落（文本协议兜底是对 4001 的正确响应）
                return detail or '{"code":4001}'
            # 401/403 = 凭据级失败：透传真实状态码——provider 的 failover
            # 闸门按形态码判「换号可能好转」，包成 502 会被当通道级错误直接
            # 透传，坏账号永远不被冷却跳过（2026-10-12 实测：账号 #1 token
            # 被服务端吊销，native/work 两条通道都把它包成 502，failover
            # 失灵，所有请求都先撞它一次）。其余错误码维持 502 不变。
            finish_attempt(attempt_meta, outcome=f"http_{e.code}")
            raise HTTPException(
                status_code=e.code if e.code in (401, 403) else 502,
                detail=f"trae native chat failed: {e.code} {detail}")
        except _NonStreamTimeout:
            # 总时长到点主动插断：不进下面的瞬态重试（3 × 上限会把挂死放大三倍）。
            finish_attempt(attempt_meta, outcome="timeout")
            raise HTTPException(
                status_code=504,
                detail=f"trae 上游非流式响应超过 {TRAE_NONSTREAM_MAX_S}s 未完成，已主动断开") from None
        except Exception as e:
            # 与 Work 通道同款：HTTPError 之外视为瞬态（IncompleteRead/断连/超时），
            # 同端点退避重试；4xx 参数拒绝不走这里（上面已返回/抛出）
            last_error = e
            finish_attempt(attempt_meta, outcome="network_error")
            if attempt < _WORK_CHAT_MAX_ATTEMPTS:
                log.warning(
                    "Trae native chat attempt %d/%d failed (%s: %s), retrying",
                    attempt, _WORK_CHAT_MAX_ATTEMPTS, type(e).__name__, e,
                )
                time.sleep(attempt)
    raise HTTPException(
        status_code=502,
        detail=f"trae native chat failed after {_WORK_CHAT_MAX_ATTEMPTS} attempts: {last_error}",
    )


class _NativeStreamRejected(RuntimeError):
    """原生流式通道被上游参数拒绝（4001），且尚未吐出任何事件。

    只在**零事件**时抛：此时还没往客户端发过任何字节，调用方可以安全回落到
    整段兼容路径（非流式 → 文本协议）。一旦已经开始出字就只能把错误当普通
    ``error`` 事件透传，不能重放——否则客户端会看到重复内容。
    """


def _stream_native_chat_events(
    native_msgs: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None,
    stop: Any = None,
    *, max_mode: bool = False,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """原生通道真流式：逐个产生上游 SSE 事件，不缓冲整轮响应。

    **为什么要有这条路径**：``_send_native_chat`` 用 ``_read_all_bounded`` 把
    整个响应读完才返回，provider 再把它切块「重放」给客户端。可上游本身是
    真流式（2026-11-23 实测：首块 0.87s，178 个 chunk 分 6.93s 陆续到齐）。
    整段缓冲让客户端看到的 TTFT 等于总耗时——同日 metrics 统计
    ``TTFT/总耗时`` 中位数：trae 0.998、codebuddy 0.308、raccoon 0.709。
    换句话说 trae 的 6.4s「首字延迟」里约 5.5s 纯粹是缓冲浪费。

    PAT 子类早就有增量事件源（``pat.stream_pat_native``）；个人 Work/IDE 通道
    一直走整段兼容路径（``TraeProvider._stream_native_events`` 返回 None）。
    本函数补上这一支，事件形状与 ``_parse_sse`` 完全一致，provider 的消费
    循环无需改动。

    ``stop`` 为 ``threading.Event``：置位后立刻停止读取（客户端断开时由外层
    set，读线程得以释放 socket）。``max_mode`` 同 :func:`_send_native_chat`。
    """
    work = _load_work_cred()
    region = resolve_trae_region(work.get("region") if work else None)
    if region.key == "cn":
        from . import v5_chat
        yield from v5_chat.stream_v5_events(native_msgs, model, tools, stop,
                                            max_mode=max_mode)
        return
    trae_model = map_model_for(region.key, model)
    body = _build_native_body(native_msgs, trae_model, True, tools, max_mode=max_mode)
    if work and work.get("access_token"):
        headers = _work_headers(work)
    else:
        token, user_id = _auth()
        headers = _build_headers(token, user_id)
    headers = {**headers, "Accept": "text/event-stream"}
    url = f"{region.chat_base}/api/agent/v3/llm_utils_chat"
    payload = json.dumps(body).encode("utf-8")
    # read 超时必须晚于 provider 外层语义超时：上游首字可能迟至
    # TRAE_SEMANTIC_TIMEOUT 才到，urlopen 先超时的话客户端会误拿 502，
    # 外层来不及按语义超时发心跳/504。留 5s 保护窗让外层先 set stop。
    read_timeout = max(float(TRAE_SEMANTIC_TIMEOUT) + 5.0, 30.0)

    yielded = 0
    last_error: Exception | None = None
    for attempt in range(1, _WORK_CHAT_MAX_ATTEMPTS + 1):
        attempt_meta = start_attempt(
            transport="native", request_id=body["request_id"], session_id=body["session_id"],
            model=trae_model, max_mode=max_mode, endpoint="llm_utils_chat")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=read_timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:2000]
            if e.code == 400:
                finish_attempt(attempt_meta, outcome="fallback")
                # Go schema 拒绝的另一种壳：与 _send_native_chat 一致，交给
                # 调用方按 4001 处理回落。还没出字时用异常表达（可安全重试），
                # 已出字就只能当错误事件透传。
                if not yielded:
                    raise _NativeStreamRejected(detail or '{"code":4001}') from None
                yield ("error", {"code": 4001, "message": detail})
                return
            finish_attempt(attempt_meta, outcome=f"http_{e.code}")
            if e.code in (401, 403):
                # 凭据级失败：透传真实状态码，provider 的 failover 闸门靠它
                # 判「换号可能好转」。包成 502 会让坏账号永不被冷却跳过。
                raise HTTPException(
                    status_code=e.code,
                    detail=f"trae native stream failed: {e.code} {detail}") from None
            raise HTTPException(
                status_code=502,
                detail=f"trae native stream failed: {e.code} {detail}") from None
        except Exception as e:  # noqa: BLE001 — 连接级瞬态，可重试
            last_error = e
            finish_attempt(attempt_meta, outcome="network_error")
            if yielded:
                # 已经出过字：不能重放（会重复内容），直接上报
                raise HTTPException(
                    status_code=502,
                    detail=f"trae native stream broke mid-flight: {e}") from None
            if attempt < _WORK_CHAT_MAX_ATTEMPTS:
                log.warning(
                    "Trae native stream attempt %d/%d failed (%s: %s), retrying",
                    attempt, _WORK_CHAT_MAX_ATTEMPTS, type(e).__name__, e,
                )
                time.sleep(attempt)
                continue
            raise HTTPException(
                status_code=502,
                detail=f"trae native stream failed after "
                       f"{_WORK_CHAT_MAX_ATTEMPTS} attempts: {last_error}") from None

        decoder = _SSEDecoder()
        saw_upstream_error = False
        semantic_seen = False
        done_seen = False
        try:
            while True:
                if stop is not None and stop.is_set():
                    finish_attempt(attempt_meta, outcome="cancelled")
                    return
                chunk = resp.read1(65536)
                if not chunk:
                    break
                for event in decoder.feed(chunk):
                    # 首事件即 4001 且零产出：上游整体拒绝，让调用方回落
                    if (not yielded and event[0] == "error"
                            and str((event[1] or {}).get("code")) == "4001"):
                        raise _NativeStreamRejected(json.dumps(event[1], ensure_ascii=False))
                    saw_upstream_error = saw_upstream_error or event[0] == "error"
                    semantic_seen = semantic_seen or (
                        event[0] == "output" and bool(
                            (event[1] or {}).get("reasoning_content")
                            or (event[1] or {}).get("response")
                            or (event[1] or {}).get("tool_calls")))
                    done_seen = done_seen or event[0] == "done"
                    yielded += 1
                    yield event
            for event in decoder.finish():
                if (not yielded and event[0] == "error"
                        and str((event[1] or {}).get("code")) == "4001"):
                    raise _NativeStreamRejected(json.dumps(event[1], ensure_ascii=False))
                saw_upstream_error = saw_upstream_error or event[0] == "error"
                semantic_seen = semantic_seen or (
                    event[0] == "output" and bool(
                        (event[1] or {}).get("reasoning_content")
                        or (event[1] or {}).get("response")
                        or (event[1] or {}).get("tool_calls")))
                done_seen = done_seen or event[0] == "done"
                yielded += 1
                yield event
            accepted = not saw_upstream_error and semantic_seen and done_seen
            finish_attempt(attempt_meta, outcome="response" if accepted else "upstream_error")
            if accepted:
                mark_final_success(attempt_meta)
            return
        except _NativeStreamRejected:
            finish_attempt(attempt_meta, outcome="fallback")
            raise
        except Exception:
            finish_attempt(attempt_meta, outcome="network_error")
            raise
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 — 关连接失败不影响已产出的事件
                pass


class _NativeToolAccumulator:
    """按 index 合并原生通道流式 tool_calls 分片。

    上游分片语义（实测）：首事件可能携带完整调用（id/name/arguments 一次给全），
    后续事件按 index 追加——新调用以"非空 id"宣告，name 随后的非空分片到达，
    arguments 非空分片为**追加**而非替换（观测到 '{"c' 这样的残片）。空串
    字段一律忽略。
    """
    def __init__(self) -> None:
        self._calls: dict[int, dict[str, str]] = {}

    def feed(self, items: Any) -> None:
        for tc in items or []:
            if not isinstance(tc, dict):
                continue
            try:
                idx = int(tc.get("index") or 0)
            except (TypeError, ValueError):
                idx = 0
            fc = tc.get("function_call") if isinstance(tc.get("function_call"), dict) else {}
            call = self._calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            if tc.get("id"):
                call["id"] = tc["id"]
            if fc.get("name"):
                call["name"] = fc["name"]
            if fc.get("arguments"):
                call["arguments"] += fc["arguments"]

    def finish(self) -> list[dict[str, Any]]:
        """输出 OpenAI chat.completion 形状的 tool_calls（含 index，按序排列）。"""
        return [
            {
                "index": i,
                "id": c["id"] or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": c["name"], "arguments": c["arguments"]},
            }
            for i, c in sorted(self._calls.items())
        ]
