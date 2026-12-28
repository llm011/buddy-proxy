"""多 provider 路由入口：显式前缀 / 模型自动匹配 / 兜底通道 / 候选顺序换档。

所有路径统一经 :func:`observability._instrument` 记录请求指标（/ui 图表数据源）。

**候选顺序（``state.model_order``）的重试规则**：一个模型的候选上游按序尝试，但
**只有**当一次尝试在**向客户端提交任何字节之前**失败时才换下一档——即抛
``HTTPException``、抛传输层异常（``_RETRYABLE_EXC``），或拿到非 2xx 的
``JSONResponse``。一旦返回的是 ``StreamingResponse``，字节即将/已经开始流向客户端，
重放有重复计费风险，绝不换档（同 ``trae/pat/chat.py`` 的「首个语义事件提交后绝不重放」
不变量）。

codebuddy 流式把上游非 200 做成**带内错误 chunk**（``pipeline.stream_upstream``），
但 ``CodeBuddyProvider._forward_once`` 的首事件闸门会在建 ``StreamingResponse``、向客户端
吐任何字节**之前**把错误帧还原成 ``HTTPException``（见 ``_error_frame_to_exception``），
所以这类失败在路由器眼里与「抛异常」无异，照常参与换档。

**400 里的例外：渠道风控拦截**。普通 400 是确定性错误（参数错、模型不存在），换谁
都不会成功；但上游以 ``400 + 业务码``表达「这类调用整条通道都不收」（codebuddy 的
``11128 Illegal API invocation from an unapproved channel``，2026-11-07 dsh 事故）时，
换通道正是解法——见 :func:`_exc_is_channel_block` / :func:`_note_channel_block`。

反过来，**编程错误不换档**：``TypeError`` / ``KeyError`` 这类 bug 若被当成上游故障，
就会被冷却标记掩盖、客户端反而拿到 200，真因极难发现。
"""

from __future__ import annotations

import asyncio
import collections.abc
import functools
import json
import logging
import pathlib
import re
import time
from typing import Any

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.state import (
    diagnostic,
    get_state,
)
from buddy_proxy.core.agent_identity import neutralize_agent_identity
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core import cooldown as cooldown_mod
from buddy_proxy.core import context_guard, model_defaults
from buddy_proxy.core.errors import is_local_dns_failure

from .observability import _instrument, _record_failures_var
from .provider import (
    _default_codebuddy,
    _exc_is_channel_block,
    _CHANNEL_UNAVAILABLE_TYPES,
    _exc_is_channel_unavailable,
    _exc_is_local_unknown_model,
    _note_channel_block,
    _target_blocked,
)

log = logging.getLogger(__name__)

#: 允许换档的 HTTP 状态码：上游不可用/过载，换个通道有意义。
#:
#: 刻意**不含** 400/401/403/404：那些是确定性错误（参数错、模型不存在、被停用、
#: 凭据无效），换谁都不会成功，重试只会拖时间并掩盖真因。
#:
#: 405 看着像确定性错误，实则相反：本代理只会 POST 聊天端点，上游给 405 就是
#: WAF/风控拦截——zcode-start 的 3012「request has been blocked due to unusual
#: activity」即以 405 透传（2026-10-06 /model 探测实测，日志 zcode-start/405
#: 后没有下文）。那是**通道级**封禁，换通道正是解法；不给换档的话 model_order
#: 配再多候选也只试第一个，用户看到的就是「明明还有渠道却报错」。
_RETRYABLE_STATUS = frozenset({405, 429, 500, 502, 503, 504})

#: 允许换档的**异常**类型：只认传输层故障，不认编程错误。
#:
#: 刻意**不用**裸 ``except Exception``：那会把 ``TypeError`` / ``KeyError`` 这类真 bug 也
#: 当成「上游故障」——打上冷却标记、静默换到下一档，客户端拿到 200，真因只剩一行
#: ``error=TypeError`` 日志（而且非 ``HTTPException`` 不会进 ``_instrument``，连指标都
#: 没有）。真 bug 被换档「治好」比直接报错更难排查。
#:
#: 这样收窄是安全的：本仓库的通道在各自 ``forward`` 里已把传输异常统一转成
#: ``HTTPException(502/504/429)``（见 zcode/trae pat 的做法），所以绝大多数失败走上面
#: 的 ``HTTPException`` 分支；这里兜的是漏网的上游连接层异常。
_RETRYABLE_EXC = (httpx.HTTPError, OSError)

#: 「上游 200 但没产出真负载」的错误 ``type``。这类失败**不是通道/账号故障**，
#: 不能按普通 5xx 打 5 分钟冷却（2026-11-21 21:45 事故：同会话 687k token，
#: 8 秒前刚成功、8 秒后空流，一冷却整条候选下线 5 分钟，用户看到「候选上游全部
#: 不可用」）。命中这里的目标改走 :func:`core.cooldown.mark_empty_content`
#: 的软退避（前两次不冷却，之后指数退避封顶 60s）。
#:
#: 各通道若要表达这个语义，在 ``HTTPException.detail.error.type`` 里用这些值。
_EMPTY_CONTENT_TYPES = frozenset({"upstream_empty_content"})


def _exc_is_empty_content(exc: HTTPException) -> bool:
    """该 HTTPException 是否「上游空内容」（不是通道故障，只该软退避）。"""
    detail = exc.detail
    if not isinstance(detail, dict):
        return False
    err = detail.get("error")
    if not isinstance(err, dict):
        return False
    return str(err.get("type") or "") in _EMPTY_CONTENT_TYPES


def _detail_message(detail: Any) -> str:
    """把异常/响应的 ``detail`` 还原成一段可搜索的文本。

    ``detail`` 三种形状都要能读：``dict``（多数通道，错误文案在
    ``error.message``）、``str``（``HTTPException(status, "xxx")``）、以及已经
    序列化过的 JSON 字符串（raccoon 的带内错误就是这样）。
    """
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        err = detail.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str) and msg:
                return msg
        for key in ("message", "detail"):
            msg = detail.get(key)
            if isinstance(msg, str) and msg:
                return msg
        return json.dumps(detail, ensure_ascii=False)
    return ""


#: 表示「这是本代理自己总结出来的错误，不是上游原样回包」的 ``error.type``。
#:
#: 换档层给通道打**长冷却**（5 分钟 / 1 小时）前会问通道内部还有没有账号
#: （见 :func:`_provider_accounts_left`）。但本代理自己产出的错误也带
#: 429/502/504，它们的意思是「我们这边这轮没成功」，**不代表**通道的上游账号
#: 都坏了——raccoon 的「所有账号均不可用」「并发排队超时」都属于这种。
#: 这类错误必须仍然问一次通道；只有上游**原样**透传的失败才自动算数。
_LOCAL_ERROR_TYPES = frozenset({
    "upstream_unavailable",   # 换档层自己总结（本函数末尾的 502）
    "channel_blocked",        # 换档层自己的
    "rate_limit_error",       # 各通道「本地限流/并发/预算」总结出来的
    "timeout",                # 各通道上游超时后的统一出口
})


#: 「通道内部还有没有账号」的缓存，键 ``(provider_id, model)``。
#:
#: 这个探针会被**每一次**可重试失败调用，而多账号通道的实现通常要遍历整个
#: 账号池并查冷却表；上游持续 5xx 时每条请求都白遍历一遍。冷却标记一旦落下
#: 至少也是几十秒级，2 秒陈旧对判定没有影响。存成 ``(时刻, 结果)`` 而不是
#: ``functools.lru_cache``：后者没有 TTL，且测试里 patch 掉 `provider` 后
#: 会因为对象身份不同而永远命中不到/永不失效，反而更难懂。
_ACCOUNTS_LEFT_TTL_S = 2.0
_accounts_left_cache: dict[tuple[str, str], tuple[float, bool | None]] = {}


def _provider_accounts_left(provider: Any, model: str) -> bool | None:
    """通道内部还有没有后备（多账号池里的其它账号）。

    ``True`` = 还有；``False`` = 确实没了；``None`` = 这个问题对通道不成立
    （单账号通道没实现 :meth:`BaseProvider.cooldown_probe`，或模型名不认识）。
    """
    probe = getattr(provider, "cooldown_probe", None)
    if not callable(probe):
        return None
    provider_id = str(getattr(provider, "id", "?"))
    key = (provider_id, model)
    now = time.monotonic()
    cached = _accounts_left_cache.get(key)
    if cached is not None and now - cached[0] < _ACCOUNTS_LEFT_TTL_S:
        return cached[1]
    try:
        left = probe(model)
    except Exception as exc:  # noqa: BLE001 - 探路失败不能反过来弄挂转发
        log.warning("cooldown_probe 失败（%s / %s）：%s: %s",
                    provider_id, model, type(exc).__name__, exc)
        left = None
    # 缓存不设上限：键空间是「通道 × 模型」，本来就有界；顺手清掉过期项，
    # 免得长时间运行下模型上下线攒出无用条目。
    if len(_accounts_left_cache) > 256:
        for k in [k for k, (t, _v) in _accounts_left_cache.items()
                  if now - t >= _ACCOUNTS_LEFT_TTL_S]:
            _accounts_left_cache.pop(k, None)
    _accounts_left_cache[key] = (now, left)
    return left


def _reset_accounts_left_cache() -> None:
    """清缓存。测试用：同一个 provider_id 在不同用例里语义不同。"""
    _accounts_left_cache.clear()


def _should_mark_target_failed(
    exc: HTTPException | BaseException | None,
    provider: Any,
    model: str,
    *,
    upstream_float: bool,
) -> bool:
    """给通道打**长冷却**前最后一道闸：通道内部还有账号就不用打。

    **为什么**：raccoon 有 9 个账号。2026-12-10 01:14 实测：4 个号依次 60s
    超时，换档层就给整个 ``raccoon/sn-minimax-m4`` 目标打了 5 分钟冷却，
    接下来 70 条请求被 ``model_order_skip reason=cooldown`` 直接挡掉，池子里
    剩下 5 个健康号一次都没试过。一个**账号**的失败被升级成**整条通道**下线，
    这才是用户看到的「我有好多账号却切到了 qoder」。

    判定顺序（任何一条不成立都回到老行为，宁可多冷却也不要漏掉真故障）：

    1. 通道没答 ``cooldown_probe``（``None``）→ 老行为；
    2. 通道内部没有后备账号（``False``）→ 老行为；
    3. 「排队放不进来」的本地限流（429 + ``rate_limit_error``，如 qoder 10605
       等满预算）：账号是好的、池子里还有号，这一档的失败换档就绕开了 →
       **不打**。必须放在第 4 条之前：这类错误全是本代理总结的，不加这一条
       会把「一次排队」升级成整条通道 60s 冷却，池里其它号全被跳过；
    4. 错误对象来自本代理总结的（``_LOCAL_ERROR_TYPES`` / 非 ``HTTPException``
       的传输层异常）→ 仍打冷却。这类错误几乎都发生在「所有号都试过了」之后，
       它本身就是「池子用完」的证据：如果只看 2，一个账号超时后账号级冷却还
       没生效的瞬间会读到「还有 5 个号」，于是连真故障也不冷却了；
    5. 其余（上游原样透传的 4xx/5xx）→ **不打**。上游原样回 5xx/429 往往只是
       当前这个号的问题，其它号仍值得一试。
    """
    left = _provider_accounts_left(provider, model)
    if not left:
        return True
    if _exc_is_discarded_queue(exc):
        return False
    if not upstream_float:
        return True
    return False


def _exc_is_discarded_queue(exc: BaseException | None) -> bool:
    """「排队放不进来」：本地 429 + ``rate_limit_error``（账号健康，只是此刻进不去）。"""
    if not isinstance(exc, HTTPException):
        return False
    detail = exc.detail
    if not isinstance(detail, dict):
        return False
    err = detail.get("error")
    if not isinstance(err, dict):
        return False
    return exc.status_code == 429 and str(err.get("type") or "") == "rate_limit_error"


def _exc_is_upstream_float(exc: BaseException) -> bool:
    """这个失败是否是**上游原样回包**（而不是本代理总结出来的）。

    见 :data:`_LOCAL_ERROR_TYPES` 与 :func:`_should_mark_target_failed`。
    """
    if not isinstance(exc, HTTPException):
        # 传输层异常（httpx.HTTPError / OSError）：通道连回包都没拿到，
        # 区分不了是「这条通道的线路问题」还是「这个账号的问题」。
        return False
    detail = exc.detail
    if isinstance(detail, dict):
        err = detail.get("error")
        if isinstance(err, dict) and str(err.get("type") or "") in _LOCAL_ERROR_TYPES:
            return False
    return True


@functools.lru_cache(maxsize=1)
def _codebuddy_static_ids() -> frozenset[str]:
    """CodeBuddy 静态表（models_config.json）的小写 id 集合（进程内缓存）。

    刻意**不用** ``model_list.load_models_from_local_config()``：那个函数会经
    ``diagnostic()`` 调 ``get_state()``（代理未初始化时抛 503），且它在路由热路径
    上每次都要读文件 + 归一化全表。这里只读一次原始 JSON 并缓存。

    兜底：读失败时返回空集——宁可不做这层保护，也不能让路由挂掉。
    """
    try:
        config = pathlib.Path(__file__).resolve().parent.parent / "web" / "models_config.json"
        data = json.loads(config.read_text("utf-8"))
        return frozenset(
            str(m["id"]).lower() for m in data.get("models", []) if m.get("id")
        )
    except Exception:  # noqa: BLE001 - 配置读不出来不该阻断路由
        return frozenset()


#: 默认 CodeBuddy 通道的「名分」——静态表里有的名字优先归它。
#: 非默认通道用类属性 ``route_priority`` 声明自己的名分，低于这个值就在裸名
#: 撞车时让位（见 :func:`_resolve_auto`）。
_CODEBUDDY_ROUTE_PRIORITY = 100


def _is_codebuddy_model(model: str) -> bool:
    """该名字是否是 CodeBuddy 静态表里的模型 id。

    用途只有一个：在**别名轮**挡住「别的通道想用别名认领一个本该归 CodeBuddy
    的名字」——``auto`` 正是 CodeBuddy 的默认模型，Qoder 的档位模型也叫 ``auto``，
    不挡就会静默改道；CodeBuddy 是兜底通道、不在 ``providers`` 里，别名轮无从
    靠「有没有别的通道精确认领」判断归属，故直接查静态表。

    只按**原样**比对，不做小写化：静态表里的 id 本身就是小写，而 ``Qwen3.8-Max``
    / ``Kimi-K3`` 这类**官方显示名**虽然小写化后与静态表撞车，但它们确实是通道
    目录里真实存在的模型名（Qoder 的 display_name 就是这么写的）。把它们也挡掉
    会让「按官方文档写模型名」直接 502，代价远大于收益——真正需要防的是裸名
    ``auto`` 被别名改道，而那种输入本来就没有大小写变体。
    """
    return model in _codebuddy_static_ids()


def _tool_name(tool: Any) -> str:
    """取出工具定义里的名字，兼容 OpenAI / Anthropic 两种形状。

    - OpenAI：``{"type": "function", "function": {"name": ...}}``
    - Anthropic：``{"name": ..., "input_schema": ...}``（名字在顶层）

    取不到的返回空串——那种条目**不参与去重**（见 :func:`_dedupe_tools`）。
    """
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        name = fn.get("name")
    else:
        name = tool.get("name")
    return name.strip() if isinstance(name, str) else ""


def _dedupe_tools(body: dict[str, Any]) -> dict[str, Any]:
    """按工具名去重 ``body["tools"]``，保留首次出现的定义。

    **为什么需要**：上游 CodeBuddy 对同名工具直接拒
    ``400 / {"code":11152,"msg":"the tool name is invalid or duplicated"}``，
    且 ``retry_policy.retry: false``。而 400 在 :func:`_forward_with_order`
    里属确定性错误、不换档，所以客户端只能看到一句
    ``Upstream API error (HTTP 400)``，真因（工具重名）被完全遮住。

    **重复从哪来**：客户端自己的工具合并策略。部分 Agent 客户端把工具更新模式
    配成 ``addition-only``——只追加、从不合并，对话变长后同一个工具会在 ``tools``
    里反复出现（实测同名 27 个必 400、不同名 27 个正常 200）。改客户端配置未必
    及时生效，故在此兜底。

    **取舍**：重复项是同一工具的再次声明，保留首次出现的即可——真出现「同名但
    schema 不同」时，取先声明的与客户端历史顺序一致，不会比现状更差（现状是直接
    400 全挂）。

    不是列表、或没有重复时**原样返回同一个对象**，不制造无谓的拷贝。
    """
    tools = body.get("tools")
    if not isinstance(tools, list) or len(tools) < 2:
        return body

    seen: set[str] = set()
    kept: list[Any] = []
    dropped: list[str] = []
    for tool in tools:
        name = _tool_name(tool)
        if name:
            if name in seen:
                dropped.append(name)
                continue
            seen.add(name)
        kept.append(tool)

    if not dropped:
        return body

    # ``diagnostic()`` 在代理未初始化时抛 503（见 ``core.state.diagnostic``）。
    # 去重是**纯附加**的兜底，绝不能让它反过来把请求弄挂——所以吞掉异常。
    try:
        diagnostic("tools_deduped", original=len(tools), kept=len(kept),
                   dropped=sorted(set(dropped)))
    except Exception:  # noqa: BLE001 - 观测失败不影响转发
        pass
    return {**body, "tools": kept}


def _resolved_model_id(provider: Any, model: str) -> str:
    """把请求里的模型名归一成**停用/时段配置使用的键名**。

    Qoder 之类的通道接受别名（显示名 ``Qwen3.8-Flash`` / 内部 key ``qfmodel``），
    两者必须落到同一把键上，否则「停用了却还能用别名调通」。通道没提供
    ``resolve_model`` 时原样返回（多数通道的 id 就是上游名）。
    """
    resolve = getattr(provider, "resolve_model", None)
    if callable(resolve):
        try:
            resolved = resolve(model)
            if isinstance(resolved, str) and resolved:
                return resolved
        except Exception:  # noqa: BLE001 - 归一失败不阻断转发
            pass
    return model


def _provider_disabled(state: Any, provider_id: str) -> bool:
    """通道是否被管理页开关整通道停用（disabled_providers，用户 2026-10-06 需求）。

    与模型级停用（disabled_models）并存、优先级更高：整通道都不用了，模型级的
    停用/时段配置不用逐条碰。
    """
    disabled = getattr(state, "disabled_providers", None)
    return bool(disabled) and provider_id in disabled


def _reject_if_disabled(state: Any, provider_id: str, model_id: Any) -> None:
    """命中管理页停用或「不在可用时段」的 (provider, model) 组合时返回 403 拒绝转发。

    判定优先级：整通道停用（disabled_providers）> 永久停用（disabled_models）
    > 限时窗口（model_schedules）。三者都未命中才放行。
    """
    # 整通道检查放在 isinstance guard 之前：通道停了就该拦，与请求带没带
    # 合法 model 名无关（review 2026-10-06）。
    if _provider_disabled(state, provider_id):
        diagnostic("provider_disabled_reject", provider=provider_id, model=str(model_id))
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": (f"通道 {provider_id} 已在管理页停用（模型页 provider "
                                f"开关），重新打开后再调用"),
                    "type": "provider_disabled",
                }
            },
        )
    if not isinstance(model_id, str):
        return
    # 键必须与配置加载/UI 保存同口径（settings.model_key）：legacy 的
    # workbuddy/* 归一成 codebuddy/*，否则 workbuddy 进来的请求查不到已保存
    # 的停用/时段配置，窗口外照样放行。
    key = settings_mod.model_key(provider_id, model_id)
    disabled = getattr(state, "disabled_models", None)
    if disabled and key in disabled:
        diagnostic("model_disabled_reject", provider=provider_id, model=model_id)
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": f"模型 {key} 已被停用，请在管理页 /ui 重新启用后再调用",
                    "type": "model_disabled",
                }
            },
        )
    schedules = getattr(state, "model_schedules", None)
    windows = schedules.get(key) if isinstance(schedules, dict) else None
    if windows is not None and not settings_mod.model_schedule_open(windows):
        diagnostic("model_scheduled_reject", provider=provider_id, model=model_id)
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": (f"模型 {key} 当前不在可用时段（开放："
                                f"{settings_mod.format_windows(windows)}），窗口外调用被拒绝"),
                    "type": "model_scheduled",
                }
            },
        )


def _resolve_auto(state: Any, requested_model: str) -> Any:
    """模型 id 自动匹配：**先全部按 id 精确匹配**（含剥前缀裸名），都未命中再退回别名。

    分两轮是必须的——多个通道可能"认识"同一个名字（qoder 的显示名 GLM-5.3 与
    zcode 的模型名 glm-5.3 撞车），若让别名与精确匹配同等参与、按注册序先到
    先得，注册靠前的通道就会把别人的模型抢走。别名只能是兜底，不能是抢占。

    别名轮（``allow_aliases=True``）额外跳过「名字就是 CodeBuddy 静态表 id」的
    情况：CodeBuddy 是兜底通道、不在 ``providers`` 里，别名轮无从靠「别的通道
    能否精确认领」判断归属。``auto`` 正是 CodeBuddy 的默认模型，而 Qoder 本地
    合成的档位模型（TIER_MODELS）也叫 ``auto``，不挡住就会静默改道。

    ⚠️ 精确轮**也会**挡：名字同时出现在静态表和某个通道的 id 里时（方舟的
    ``ark.json`` 可以直接把对外名配成 ``deepseek-v4.1-flash`` 这种公共模型名），
    那个通道只有在声明了更高的 ``route_priority`` 时才认领，否则让给 CodeBuddy。
    没有声明 ``route_priority`` 的通道（trae/zcode 等）行为不变，照常先认领——
    它们的模型名与静态表重合是因为两边真有这个模型，不是配置写出来的。
    别名轮则整轮跳过静态表 id，见上。
    """
    providers = getattr(state, "providers", {}) or {}
    disabled = getattr(state, "disabled_providers", None) or set()
    for allow_aliases in (False, True):
        if allow_aliases and _is_codebuddy_model(requested_model):
            break  # 归 CodeBuddy 静态表，别名不得认领
        for p in providers.values():
            # 停用是路由属性，不只是转发前的拒绝闸门：否则裸名会先认领一个
            # 已停用通道，再在 _dispatch_once 里回 403，既不换档也不说明
            # 「这个模型没有可用通道」。2026-12-01 hungerg 事故即此路径。
            if p.id in disabled:
                continue
            try:
                if p.accepts_model(requested_model, aliases=allow_aliases):
                    # 裸名与 CodeBuddy 静态表撞车时，真身是 CodeBuddy 的
                    # （deepseek-v4.1-flash 两边都叫这个名）：精确轮也把归属
                    # 让给兜底通道，否则加了 --ark 就静默改道。真要对方舟这
                    # 条，用 ark/<id> 前缀，那条路径不经过这里。
                    if (not allow_aliases and _is_codebuddy_model(requested_model)
                            and hasattr(p, "route_priority")
                            and p.route_priority < _CODEBUDDY_ROUTE_PRIORITY):
                        continue
                    return p
            except Exception:  # noqa: BLE001 - 单个通道判断失败不该阻断路由
                continue
    return None


#: ``_maybe_truncate_for_window`` 的「没传窗口」哨兵——传 ``None`` 表示「确认没窗口」。
_UNSET_WINDOW = object()


class ContextWindowExceeded(HTTPException):
    """请求体估算已超过本通道**自己声明的**上下文窗口，本地直接回 400。

    与 :func:`_maybe_truncate_for_window` 的分工：只有「客户端按这个通道声明的
    窗口管理上下文」时才该抛它（命中 model_order、或显式带 ``<provider>/`` 前缀）。
    那样客户端看得见真实的窗口、会自己 compact，而不是被网关悄悄砍掉历史后
    对话中途断掉。自动匹配 / 兜底路径仍走静默截断——客户端未必知道真实窗口。

    判定口径与截断用的是同一个 ``context_guard`` 预算（窗口 × 0.88）：超过预算就
    报 400、绝不返回「没超」让上游再判一次；500/502 这类可换档错误不排它——某个
    候选上游真故障时照常尝试下一档（见 :func:`_forward_with_order`）。
    """


def _record_rejection(state, model, protocol, trace):
    record = getattr(getattr(state, "metrics", None), "record_context_rejection", None)
    if callable(record):
        record(model=model, protocol=protocol, context_trace=trace)


def _declared_window_overflow(check: dict[str, Any]) -> ContextWindowExceeded | None:
    """仅根据本次候选的预检快照判断，不重新估算或刷新窗口。"""
    provider_id, model = check["provider"], check["model"]
    est, window, budget = check["estimated_tokens"], check["window"], check["input_budget"]
    if budget <= 0 or est <= budget:
        return None
    return ContextWindowExceeded(status_code=400, detail={"error": {
        "message": (f"请求估算 ~{est} tokens，超过 {provider_id} 通道 {model} "
                    f"声明的上下文预算 {budget} tokens（窗口 {window}，留余量给"
                    "输出与估算误差）。请压缩/新开会话后重试；网关不会替你截断"
                    "历史，截断会让对话中途丢轮次。"),
        "type": "context_length_exceeded"}})


async def _maybe_truncate_for_window(
    provider: Any, provider_id: str, model: str, body: dict[str, Any],
    *, window: int | None | object = _UNSET_WINDOW,
) -> dict[str, Any]:
    """按目标通道的真实上下文窗口预检，超了就截断 body 的 messages 副本。

    只在本候选的 body 副本上动手——原 body 不动，failover 下一个更大窗口的
    通道仍能拿到完整上下文（zcode 给全量 1M，落到 trae 才截到 116k）。
    拿不到窗口 / 无可截内容时原样返回，绝不引入新失败（见 ``context_guard`` 模块
    docstring）。截断会落一条 diagnostic，便于 /ui 图表排查「这行为什么被截过」。

    ``window`` 显式传入时不再自己查（换档层已经判过超窗的候选直接复用那份窗口，
    省掉一次按需 refresh）；传 ``None`` 表示「确认没窗口」，原样放行。
    """
    if window is _UNSET_WINDOW:
        window = await context_guard.get_window(provider, model)
    if not window:
        return body
    new_body, dropped = context_guard.truncate_body_for_window(body, window)
    if dropped:
        diagnostic("context_truncated", provider=provider_id, model=model,
                   window=window, dropped_messages=dropped,
                   est_tokens=context_guard.estimate_body_tokens(new_body))
    return new_body


async def _dispatch_once(
    state: Any,
    provider_id: str,
    model: str,
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None,
    *,
    strict_window: bool = False,
    context_trace: list[dict[str, Any]] | None = None,
) -> StreamingResponse | JSONResponse:
    """把一次请求派发到**已解析**的 ``(provider_id, model)``。

    只做单次派发：解析 provider 对象 → 停用/时段闸门 → 窗口预检（strict 报 400 /
    非 strict 截断）→ ``ensure_auth`` → ``_instrument``。
    **不**读 ``model_order``、不排序、不做换档——那些都在 :func:`forward_chat` 外层。
    **不吞任何异常**（``HTTPException`` 原样上抛），由调用方决定是否换下一档。

    ``strict_window``：客户端是按这条通道**声明的**窗口管理上下文（命中
    ``model_order`` / 显式 ``<provider>/`` 前缀）。超预算直接回 400，让客户端
    compact，而不是在下面静默截断历史（见 :class:`ContextWindowExceeded`）。
    ``context_trace``：顺序路由传入的观测快照（非 None 即不做本地窗口预检/截断），
    末项是本次派发，前面是此前尝试的目标。

    ``body`` / ``model`` 必须是**已剥前缀**的：前缀剥离、trae/traepat 交叉校验、
    ``_resolved_model_id`` 都属于**解析**，留在 ``forward_chat`` 里。
    """
    # 不变量：派发到的是**已解析**的 (provider_id, model)，上游认的是这个 model，
    # 不是外层请求里的别名。model_order 换档时 body["model"] 仍是原始别名
    # （如 openrouter-4o-max），provider.forward 会把它当上游模型名发出去 →
    # 上游不认 → 挂起/超时（前缀路径在 forward_chat 里已 body={**body,"model":real_model}，
    # 唯独 model_order 路径漏了）。这里统一兜住：body["model"] 一律对齐到已解析的 model。
    if body.get("model") != model:
        body = {**body, "model": model}
    providers = getattr(state, "providers", {}) or {}
    target = providers.get(provider_id) if provider_id != "codebuddy" else _default_codebuddy
    configured_window = None
    if target is not None and isinstance(model, str):
        settings = getattr(state, "model_defaults", None)
        # The original request is shared across attempts. Only amend this candidate's copy.
        if ((settings and any(k.startswith(f"{provider_id}/") for k in settings))
                or (provider_id == "doubaowork" and model_defaults.explicit_window(body, original))):
            canonical_fn = getattr(target, "defaults_model_id", None)
            canonical = canonical_fn(model) if callable(canonical_fn) else model
            defaults = model_defaults.configured(state, provider_id, canonical)
            if "effort" in defaults:
                body, original = model_defaults.inject_effort(
                    body, original, protocol, defaults["effort"], target.effort_defaults(canonical))
            if "window" in defaults or provider_id == "doubaowork":
                body, configured_window = target.request_window(
                    canonical, body, original, defaults.get("window"))
    if configured_window is not None or (strict_window and context_trace is None):
        was_ordered = context_trace is not None
        window = configured_window
        if window is None:
            window = context_guard.window_from_models(target, model)
        measurement = context_guard.measure_body(body)
        check = context_guard.preflight(measurement, provider_id, model, protocol, window)
        check["stage"] = "dispatch"
        context_trace = [*(context_trace or [])[:-1], check]
        strict_window = True
        overflow = _declared_window_overflow(check)
        if overflow is not None:
            check["reason"] = "context_window_exceeded"
            diagnostic("context_window_exceeded", **check)
            if was_ordered:
                overflow.local_context_skip = True
                overflow.context_check = check
            else:
                _record_rejection(state, model, protocol, context_trace)
            raise overflow
    if provider_id == "codebuddy" or provider_id not in providers:
        # 默认 CodeBuddy 通道（不在 providers 里），对称封装，与其它 provider 一致
        _reject_if_disabled(state, "codebuddy", model)
        if not strict_window:  # strict 已在上面预检过，这里不再截断
            body = await _maybe_truncate_for_window(
                _default_codebuddy, "codebuddy", model, body)
        resp = await _instrument(
            state, _default_codebuddy.forward(body, protocol, original),
            provider_id="codebuddy", model_id=model, protocol=protocol,
            stream=bool(body.get("stream")), context_trace=context_trace,
        )
        # The UI test endpoint reports the routed channel without adding a public header.
        resp._buddy_provider_id = "codebuddy"
        return resp
    provider = providers[provider_id]
    # 非默认 provider（Trae/豆包等）：由各自 forward 决定协议支持范围。
    # Trae 已支持 anthropic 协议（/v1/messages 客户端如 Claude Code 可直连）；
    # 豆包等仅 openai 协议透传（doubao2api 只支持 OpenAI chat completions）。
    # 停用/时段键按 provider 归一后的 id 生成，与转发链路口径一致
    # （别名请求如「Qwen3.8-Flash」也要能被停用规则命中）。
    gate_model = _resolved_model_id(provider, model)
    _reject_if_disabled(state, provider.id, gate_model)
    diagnostic("provider_route", provider=provider.id, model=model, protocol=protocol)
    provider.ensure_auth()
    if not strict_window:  # strict 已在上面预检过，这里不再截断
        body = await _maybe_truncate_for_window(
            provider, provider_id, model, body)
    resp = await _instrument(
        state, provider.forward(body, protocol, original),
        provider_id=provider.id, model_id=model, protocol=protocol,
        stream=bool(body.get("stream")), context_trace=context_trace,
    )
    resp._buddy_provider_id = provider.id
    return resp


def _split_target(target: str) -> tuple[str, str]:
    """候选目标 ``"provider/model"`` → ``(provider, model)``；裸名 → codebuddy。"""
    if "/" in target:
        provider_id, model = target.split("/", 1)
        return provider_id, model
    return "codebuddy", target


def _target_gated_out(state: Any, provider_id: str, model: str) -> bool:
    """候选目标是否被停用/不在可用时段（此时跳过它、继续下一个）。

    与 :func:`_reject_if_disabled` 同一套判定，但**返回布尔而非抛 403**：候选里放着
    一个今天不想用的通道时，不该把整个模型的请求打成 403（决策：跳过并继续）。
    ``_reject_if_disabled`` 仍然保留，用于非候选路径（未配顺序时行为不变）。
    """
    if _provider_disabled(state, provider_id):
        return True
    key = settings_mod.model_key(provider_id, model)
    disabled = getattr(state, "disabled_models", None)
    if disabled and key in disabled:
        return True
    schedules = getattr(state, "model_schedules", None)
    windows = schedules.get(key) if isinstance(schedules, dict) else None
    return windows is not None and not settings_mod.model_schedule_open(windows)


def _retryable_failure(resp: StreamingResponse | JSONResponse) -> int | None:
    """本次派发结果是否算「未提交即失败」，可否安全换下一个候选。

    可换：非 2xx 的 ``JSONResponse``（zcode/mimo 的 ``_upstream_error_response``、
    qoder/doubao 的 4xx/5xx 错误体），且状态码在 ``_RETRYABLE_STATUS`` 内。

    不可换：一切 ``StreamingResponse``——响应对象已经交给 ASGI，字节即将/已经开始流向
    客户端，重放有重复计费风险（见模块 docstring 的不变量）。codebuddy 流式的带内错误
    chunk 也走这条分支，属于已知盲区。
    """
    if isinstance(resp, StreamingResponse):
        return None
    status = getattr(resp, "status_code", 200)
    if status in _RETRYABLE_STATUS:
        return status
    # 「本通道自己用不了」也是**未提交即失败**：JSONResponse 已经构造好但字节
    # 还没流向客户端，换下一档完全安全。
    #
    # 漏这条的后果（2026-11-29 用户报障）：trae 的 403（1005 无权益）走的是
    # JSONResponse 而不是异常，``_exc_is_channel_unavailable`` 那段代码根本没
    # 机会执行——换档循环把它当成功直接 ``return resp``。metrics 里能看到
    # trae 连续 8 次 403、每次都返回给客户端，codebuddy 排在后面一次都没试。
    if 400 <= status < 500 and _response_is_channel_unavailable(resp):
        return status
    # 上游明确回「超窗」的 JSON 错误（如 400 context_length_exceeded）：字节尚未
    # 流向客户端，换窗口更大的候选完全安全。
    if 400 <= status < 500 and _response_is_context_overflow(resp):
        return status
    return None


def _response_is_channel_unavailable(resp: JSONResponse) -> bool:
    """该错误响应是否表示「本通道自己用不了」（可换档）。

    只看 ``body`` 里的 ``error.type``，与 :func:`_exc_is_channel_unavailable`
    共用同一份白名单——两条路径（异常 / 响应对象）判定必须一致，否则又是
    「修一条漏一条」。

    Anthropic 口径的错误体（trae 的 ``{"type":"error","error":{"type":"api_error"}}``）
    里 ``error.type`` 是给客户端 SDK 看的 Anthropic 类型，「本通道用不了」的
    OpenAI 口径 type 由 provider 放在顶层 ``channel_error_type``——先读它。
    """
    try:
        body = json.loads(bytes(resp.body).decode("utf-8", "replace"))
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(body, dict):
        return False
    channel_type = str(body.get("channel_error_type") or "")
    if channel_type:
        return channel_type in _CHANNEL_UNAVAILABLE_TYPES
    detail = body.get("detail", body)
    if not isinstance(detail, dict):
        return False
    err = detail.get("error")
    if not isinstance(err, dict):
        return False
    return str(err.get("type") or "") in _CHANNEL_UNAVAILABLE_TYPES


#: 上游明确报「上下文超窗」的特征（只匹配错误对象，绝不匹配用户正文）。
#: 覆盖：OpenAI ``context_length_exceeded`` / ``maximum context length``、Claude
#: ``prompt is too long``、Trae 4026（部分接口映射为 403）、
#: 豆包工作流内 ``613020001``、以及中文「上下文超限/超过窗口」等文案。
_UPSTREAM_OVERFLOW_RE = re.compile(
    r"context_(?:length|window)_exceeded"
    r"|model_context_window_exceeded"
    r"|maximum context length"
    r"|context length (?:has been )?exceeded"
    r"|context window (?:exceeded|overflow|too (?:small|large))"
    r"|prompt is too long"
    r"|too many (?:input )?tokens"
    r"|request too large for"
    r"|613020001"
    r"|(?:^|[^0-9])4026(?:[^0-9]|$)"
    r"|上下文(?:长度)?(?:超限|超出|过长|溢出)"
    r"|超出上下文"
    r"|超过.{0,12}(?:上下文|窗口|token)",
    re.IGNORECASE,
)


def _is_overflow_payload(obj: Any) -> bool:
    """在错误对象里找超窗特征：``error.type`` 精确命中或 ``code``/``message``/``detail`` 匹配。

    不扫 ``repr(obj)`` 全串，避免把普通请求回显里的正文误判成超窗。
    """
    if isinstance(obj, str):
        return bool(_UPSTREAM_OVERFLOW_RE.search(obj))
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            if str(err.get("type") or "") in (
                    "context_length_exceeded", "model_context_window_exceeded"):
                return True
            if _is_overflow_payload(err):
                return True
        elif isinstance(err, str) and _UPSTREAM_OVERFLOW_RE.search(err):
            return True
        channel_type = obj.get("channel_error_type")
        if str(channel_type or "") in ("context_length_exceeded",):
            return True
        for key in ("code", "error_code", "type", "message", "detail", "error_msg"):
            val = obj.get(key)
            if isinstance(val, (str, int)) and not isinstance(val, bool) \
                    and _UPSTREAM_OVERFLOW_RE.search(str(val)):
                return True
        return False
    return False


def _exc_is_context_overflow(exc: HTTPException) -> bool:
    """上游（或 Trae 内部窗口短路）超窗拒绝：换窗口更大的候选有意义，且**不该打冷却**。

    ``exc.trae_sse_code == 4026`` 单独判：Trae 4026 映射成 403，且消息可能只写
    「请压缩上下文后重试」而没写「超限」字样，靠原始码最稳。
    """
    if getattr(exc, "trae_sse_code", None) == 4026:
        return True
    return _is_overflow_payload(exc.detail)


def _response_is_context_overflow(resp: JSONResponse) -> bool:
    try:
        body = json.loads(bytes(resp.body).decode("utf-8", "replace"))
    except (ValueError, TypeError, AttributeError):
        return False
    return _is_overflow_payload(body)


_RACCOON_KEEPALIVE_INTERVAL_S = 5.0


def _raccoon_keepalive_response(
    factory: collections.abc.Awaitable[StreamingResponse | JSONResponse],
    protocol: str,
) -> StreamingResponse:
    """等待 Raccoon 完整上游响应时先给下游发注释帧，避免客户端首包超时。"""

    async def generate():
        task = asyncio.ensure_future(factory)
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=_RACCOON_KEEPALIVE_INTERVAL_S)
                if task not in done:
                    yield ": keepalive\n\n"
            try:
                resp = task.result()
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {
                    "error": {"message": str(exc.detail), "type": "bad_gateway"}}
                if protocol == "anthropic":
                    error = detail.get("error", detail)
                    yield f"event: error\ndata: {json.dumps({'type': 'error', 'error': error}, ensure_ascii=False)}\n\n"
                else:
                    yield f"data: {json.dumps(detail, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                return
            if isinstance(resp, StreamingResponse):
                async for chunk in resp.body_iterator:
                    yield chunk
            else:
                yield resp.body
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "close"},
    )


def _record_order_terminal_failure(state: Any, model: str, protocol: str,
                                   exc: HTTPException | None, trace: list[dict[str, Any]],
                                   last_target: str, duration_ms: int = 0) -> None:
    """顺序链**全部失败**时只落**一条**终端失败指标（中间尝试只进 context_trace）。"""
    metrics = getattr(state, "metrics", None)
    if metrics is None or not hasattr(metrics, "record"):
        return
    pid, mid = _split_target(last_target) if last_target else ("model_order", model)
    status = int(getattr(exc, "status_code", 502) or 502) if exc is not None else 502
    detail = getattr(exc, "detail", None) if exc is not None else "model_order 所有候选均不可用"
    try:
        from .observability import _exc_text
        msg = _exc_text(detail)
    except Exception:
        msg = str(detail)[:300]
    try:
        metrics.record(
            provider=pid, model=mid, protocol=protocol, status=status,
            duration_ms=max(0, int(duration_ms)), error=msg[:400] or f"HTTP {status}",
            context_trace=trace,
        )
    except Exception:
        log.debug("record order terminal failure failed", exc_info=True)


async def _forward_with_order(
    state: Any,
    key: str,
    targets: list[str],
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None,
) -> StreamingResponse | JSONResponse:
    """按 ``targets`` 顺序尝试，未被提交即失败就换下一档。

    跳过两类候选：当前被 ``core.cooldown`` 标记的、被停用/不在可用时段的（决策：跳过并
    继续，而不是把整个模型打成 403）。

    全部候选都不可用/都失败时抛**最后一个**可换档失败（保留最有信息量的错误），而不是
    笼统报 502——客户端要能看到上游真因。

    每个候选都**原样透传完整请求**（不在本地按声明窗口 × 0.88 提前跳过、也不静默
    截断历史）——各通道声明窗口口径不一、部分通道不声明窗口，本地预算线会导致
    顺序第一的候选被无故跳过。只有上游**实际拒绝**（超窗/失败）且尚未向客户端
    输出字节时才自动 failover：超窗拒绝换下一档但**不打冷却**；只要还有候选因
    超窗以外的失败而没成功，优先报那个失败；全是超窗和被跳过时，才在末尾报 400
    ``context_length_exceeded`` 提示客户端 compact。
    """
    last_exc: HTTPException | None = None
    last_note = ""
    overflow_est = 0
    measurement = None
    last_dispatched_target = ""
    # 按原因记下被跳过的候选：``cooldown``（冷却中）/ ``gated``（管理页停用或不在
    # 可用时段）/ ``channel_blocked``（整条通道被上游风控拦截）。全部候选都被跳过、
    # last_exc 仍是 None 时，末尾按原因如实报（见下方三个分支）：只说「均处于冷却或
    # 时段限制」会让用户以为等一会儿就好，实际可能是得去 /ui 重新启用、或换通道/改
    # 客户端。同一个目标若因多种原因命中，只记第一次（循环里 skip 即 continue）。
    skipped_by_reason: dict[str, list[str]] = {}
    trace: list[dict[str, Any]] = []
    order_started = time.monotonic()
    for target in targets:
        provider_id, model = _split_target(target)
        candidate = {"provider": provider_id, "model": model, "stage": "order"}
        if cooldown_mod.is_marked(provider_id, model):
            diagnostic("model_order_skip", model=key, target=target, reason="cooldown")
            skipped_by_reason.setdefault("cooldown", []).append(target)
            trace.append(dict(candidate, reason="cooldown"))
            continue
        if _target_gated_out(state, provider_id, model):
            diagnostic("model_order_skip", model=key, target=target, reason="gated")
            skipped_by_reason.setdefault("gated", []).append(target)
            trace.append(dict(candidate, reason="gated"))
            continue
        # 别名别用 ``provider``：循环变量 ``provider_id`` 才是 diagnostic 里的
        # 通道字段；同名局部变量一旦被换成对象，json.dumps 会直接把整条
        # diagnostic 打断（见过一次），热路径上不值得冒这个险。
        has_capacity = getattr(state.providers.get(provider_id),
                               "has_model_capacity", None)
        if callable(has_capacity) and not has_capacity(model):
            # 通道自己的账号冷却可能远长于通用目标冷却，重复尝试不能缩短它。
            diagnostic("model_order_skip", model=key, target=target, reason="cooldown")
            skipped_by_reason.setdefault("cooldown", []).append(target)
            trace.append(dict(candidate, reason="cooldown"))
            continue
        if _target_blocked(provider_id, model):
            diagnostic("model_order_skip", model=key, target=target,
                       reason="channel_blocked",
                       remaining_s=cooldown_mod.remaining(provider_id, "*"))
            skipped_by_reason.setdefault("channel_blocked", []).append(target)
            trace.append(dict(candidate, reason="channel_blocked"))
            continue
        # 不在本地按声明窗口预检跳过（见 docstring）：只取窗口作观测快照传给
        # metrics，不做预算判定；strict_window=True + context_trace 非 None 同时
        # 保证 _dispatch_once 不会静默截断历史，body 原样发给上游。
        channel = state.providers.get(provider_id)
        if channel is None and provider_id == "codebuddy":
            channel = _default_codebuddy
        window = context_guard.window_from_models(channel, model)
        if measurement is None:
            measurement = context_guard.measure_body(body)
        check = context_guard.preflight(measurement, provider_id, model, protocol, window)
        check["stage"] = "order"
        last_dispatched_target = target
        try:
            _tok = _record_failures_var.set(False)
            try:
                resp = await _dispatch_once(
                    state, provider_id, model, body, protocol, original,
                    strict_window=True, context_trace=[*trace, check])
            finally:
                _record_failures_var.reset(_tok)
        except HTTPException as exc:
            overflow_exc = _exc_is_context_overflow(exc)
            local_skip = bool(getattr(exc, "local_context_skip", False))
            reason = ("local_context_precheck" if local_skip
                      else ("upstream_context_overflow" if overflow_exc
                            else f"http_{exc.status_code}"))
            check = getattr(exc, "context_check", check)
            trace.append(dict(check, reason=reason))
            if overflow_exc:
                # 上游明确说超窗：换下一个候选（窗口可能更大）。请求太大不是通道
                # 故障，绝不 mark_failed 打冷却。状态码可能是 400（OpenAI/豆包 502
                # 包 613020001）、403（Trae 4026）或 413。
                overflow_est = max(overflow_est, int(check.get("estimated_tokens") or 0))
                last_exc = exc
                last_note = f"HTTP {exc.status_code} upstream_context_overflow"
                diagnostic("model_order_failover", model=key, target=target,
                           status=exc.status_code,
                           reason=("local_context_precheck" if local_skip else "upstream_context_overflow"))
                continue
            if exc.status_code not in _RETRYABLE_STATUS:
                # 「本通道自己用不了」（qoder 跨区、管理页停用、不在可用时段、
                # trae 1005 无权益）：换下一个候选**正是解法**。
                # 不打冷却——通道没坏，是配置/时机问题，冷却只会让它在窗口过后
                # 还要多等一轮。必须放在下面 channel_block 之前判断：两者都是
                # 400/403，但一个该冷却、一个不该。
                if _exc_is_channel_unavailable(exc):
                    last_exc = exc
                    last_note = f"HTTP {exc.status_code} channel_unavailable"
                    trace[-1]["reason"] = "channel_unavailable"
                    diagnostic("model_order_failover", model=key, target=target,
                               status=exc.status_code, reason="channel_unavailable")
                    continue
                # 「本代理发现这条通道不认识这个模型」（如 raccoon 种子缺模型时的
                # 请求前校验 400）：也是「这条通道自己用不了」，换下一档正是解法。
                # 同样不打冷却——真缺的是目录，不是通道坏了，冷却只会让恢复更慢。
                # 必须放在下面 `raise` 之前，且**只**认本代理自抛的（见函数 docstring：
                # 上游透传的 invalid_request_error 仍照旧上抛，避免掩盖真参数错）。
                if _exc_is_local_unknown_model(exc, state.providers.get(provider_id), model):
                    last_exc = exc
                    last_note = f"HTTP {exc.status_code} channel_unknown_model"
                    trace[-1]["reason"] = "channel_unknown_model"
                    diagnostic("model_order_failover", model=key, target=target,
                               status=exc.status_code, reason="channel_unknown_model")
                    continue
                # 渠道风控拦截（400 + 业务码，如 codebuddy 11128「unapproved
                # channel」）：换账号、换模型都没用，但**换通道**正是解法——
                # 与 405 同理。不标记的话，被风控挡死的那一档会一直排在首位，
                # 每个请求都白撞一次（dsh 2026-11-07 事故：02:05 之后每条请求
                # 都先 400，model_order 里配的另外 5 档一次都没试过）。
                if not _exc_is_channel_block(exc):
                    trace.append(dict(check, reason=f"http_{exc.status_code}"))
                    _record_order_terminal_failure(state, key, protocol, exc, trace, target, int((time.monotonic() - order_started) * 1000))
                    raise  # 确定性错误（参数/模型不存在等）：换谁都没用，原样上抛
                last_exc = exc
                last_note = f"HTTP {exc.status_code} channel_block"
                trace[-1]["reason"] = "channel_block"
                # 标记 + 记 channel_blocked（provider 自身已经记过一笔，幂等）。
                _note_channel_block(provider_id, exc)
                diagnostic("model_order_failover", model=key, target=target,
                           status=exc.status_code, reason="channel_block")
                continue
            last_exc = exc
            last_note = f"HTTP {exc.status_code}"
            # 本机 DNS 解析失败是**机器级**故障（对所有通道同时生效、通常秒级自愈），
            # 不是这个上游的毛病。打 5 分钟冷却会把一次抖动放大成整模型不可用，
            # 且期间连「再探一次」的机会都没有——照常换下一档，但**不标记**。
            # 各 provider 会把 httpx 异常转成 HTTPException(502)，所以必须沿
            # __cause__ 链判断（见 core.errors.is_local_dns_failure）。
            dns_failure = is_local_dns_failure(exc)
            empty_content = _exc_is_empty_content(exc)
            # 通道内部还有账号时，单号失败不该升级成通道级冷却。
            pool_skip = False
            if empty_content:
                # 上游 200 但没产出真负载：账号/通道本身健康，只走软退避。
                cooldown_mod.mark_empty_content(provider_id, model)
            elif not dns_failure and not _exc_is_channel_unavailable(exc):
                # 同上：通道不可用不打冷却。这个分支在 channel_unavailable 的
                # continue 之后本不该被走到，但 _RETRYABLE_STATUS 里若有 4xx
                # 就会先落到这里——留个显式判断，别依赖执行顺序。
                # 通道内部还有后备账号时也不冷却（见 _should_mark_target_failed）。
                if _should_mark_target_failed(
                        exc, state.providers.get(provider_id), model,
                        upstream_float=_exc_is_upstream_float(exc)):
                    cooldown_mod.mark_failed(provider_id, model, status=exc.status_code)
                else:
                    pool_skip = True
            diagnostic("model_order_failover", model=key, target=target,
                       status=exc.status_code, cooldown_skipped=dns_failure,
                       empty_content=empty_content, pool_skip=pool_skip)
            continue
        except _RETRYABLE_EXC as exc:  # httpx 传输层 / OSError：上游不可达
            # 注意：asyncio.CancelledError 是 BaseException 子类，不被这里捕获——
            # 客户端断连必须原样向上传播，不能当成可换档失败重试。
            # 其余 Exception（TypeError/KeyError 等）同样不在这里捕获，原样上抛成 500：
            # 那是代码 bug，不该被换档掩盖（见 _RETRYABLE_EXC 注释）。
            trace.append(dict(check, reason="transport_error"))
            last_note = f"{type(exc).__name__}"
            # 与上面的 HTTPException 分支同理：本机 DNS 故障是机器级的，不打标记。
            # 通道没把 httpx 异常包装成 HTTPException 时走的就是这条路（见
            # core.errors.is_local_dns_failure）。
            dns_failure = is_local_dns_failure(exc)
            # 传输层异常**不**走「池里还有号就不冷却」：见
            # _should_mark_target_failed 的第 3 条——raccoon 已经把每个号都试过
            # 才抛到这里，它本身就是「池子用完」的证据。
            if not dns_failure:
                cooldown_mod.mark_failed(provider_id, model)
            diagnostic("model_order_failover", model=key, target=target,
                       error=type(exc).__name__, cooldown_skipped=dns_failure)
            continue
        status = _retryable_failure(resp)
        if status is None:
            # 真负载成功：清掉该目标的失败/空内容计数，让「上午抖两次、下午再抖
            # 一次」不被算成连续三次而误进退避档（见 cooldown.note_success）。
            cooldown_mod.note_success(provider_id, model)
            return resp  # 成功，或已提交语义的流（不换档）
        resp_overflow = _response_is_context_overflow(resp)
        trace.append(dict(check, reason=("upstream_context_overflow" if resp_overflow
                                         else f"http_{status}")))
        last_note = f"HTTP {status}" + (" upstream_context_overflow" if resp_overflow else "")
        if resp_overflow:
            overflow_est = max(overflow_est, int(check.get("estimated_tokens") or 0))
            last_exc = HTTPException(status_code=status, detail={"error": {
                "message": f"上游返回 {status} 上下文超限", "type": "context_length_exceeded"}})
        # 「本通道自己用不了」（跨区/无权益/停用）与「上游超窗」**都不打冷却**：
        # 前者通道没坏，后者是请求本身装不下，冷却只会让窗口期过后还要多等一轮。
        channel_unavailable = _response_is_channel_unavailable(resp) or resp_overflow
        pool_skip = False
        if not channel_unavailable:
            if _should_mark_target_failed(
                    None, state.providers.get(provider_id), model,
                    upstream_float=True):
                cooldown_mod.mark_failed(provider_id, model, status=status)
            else:
                pool_skip = True
        diagnostic("model_order_failover", model=key, target=target,
                   status=status, cooldown_skipped=channel_unavailable,
                   pool_skip=pool_skip)

    blocked_targets = skipped_by_reason.get("channel_blocked", [])
    gated_targets = skipped_by_reason.get("gated", [])
    cooled_targets = skipped_by_reason.get("cooldown", [])
    all_skipped = len(cooled_targets) + len(gated_targets) \
        + len(blocked_targets) == len(targets)
    # 上游报的超窗可能是 403（Trae 4026）/ 502（豆包 613020001）等任意状态码；
    # 当它是本轮最后且唯一的失败（last_note 以 context_overflow 结尾）时，
    # 统一包装成客户端认得的 400 context_length_exceeded。
    # 本轮只要派发过候选且最终失败（last_exc / 超窗 / 风控 / 全部跳过），只在这里
    # 统一落一条失败指标（context_trace 里保留每个尝试过的候选及失败原因），
    # 中间换档成功的请求列表里只有一条 200 成功主日志。
    failed_dispatched = bool(last_dispatched_target)
    if last_exc is not None and last_note.endswith("context_overflow"):
        _record_rejection(state, key, protocol, trace)
        est_hint = f"请求估算 ~{overflow_est} tokens，" if overflow_est else ""
        msg = (f"{est_hint}所有尝试的候选均因输入超出其上下文预算或上游容量而被拒绝，请压缩/新开会话后重试。")
        has_skipped = bool(gated_targets or cooled_targets or blocked_targets)
        if has_skipped and not all_skipped:
            skipped = [*gated_targets, *cooled_targets, *blocked_targets]
            msg += (f"另外，候选 {('、'.join(skipped))} 被停用、不在可用时段、处于冷却"
                    "或被上游风控拦截，本轮未派发——compact 之后若仍失败，"
                    "请到管理页 /ui 检查这些候选。")
        if failed_dispatched:
            _record_order_terminal_failure(
                state, key, protocol,
                ContextWindowExceeded(status_code=400, detail={"error": {"message": msg, "type": "context_length_exceeded"}}),
                trace, last_dispatched_target, int((time.monotonic() - order_started) * 1000))
        raise ContextWindowExceeded(
            status_code=400,
            detail={"error": {"message": msg, "type": "context_length_exceeded"}},
        )
    if last_exc is not None:
        if failed_dispatched:
            _record_order_terminal_failure(state, key, protocol, last_exc, trace, last_dispatched_target, int((time.monotonic() - order_started) * 1000))
        raise last_exc
    if blocked_targets:
        # 不落回被挡的通道硬撞（那只会再吃一次 400），直接把这个事实报出来。
        # 同一请求里也有被停用/冷却的候选时一并列出，省得再排查一轮。
        others = [t for t in (*gated_targets, *cooled_targets)]
        raise HTTPException(
            status_code=502,
            detail={
                "error": {
                    "message": (f"模型 {key} 的候选里有 {len(blocked_targets)} 条通道"
                                "被上游风控整条拦截（如 400+11128 unapproved "
                                "channel），且其余候选均不可用。请换一条通道，"
                                "或调整客户端的请求特征后重试。"
                                + (f"其余不可用候选：{'、'.join(others)}。" if others else "")),
                    "type": "channel_blocked",
                }
            },
        )
    if all_skipped:
        parts: list[str] = []
        if gated_targets:
            parts.append(f"被停用或不在可用时段（{'、'.join(gated_targets)}），"
                         "请在管理页 /ui 重新启用或调整可用时段")
        if cooled_targets:
            parts.append(f"处于冷却（{'、'.join(cooled_targets)}），冷却结束后可重试")
        raise HTTPException(
            status_code=502,
            detail={
                "error": {
                    "message": (f"模型 {key} 的候选上游全部不可用："
                                + "；".join(parts) + "。"),
                    "type": "upstream_unavailable",
                }
            },
        )
    raise HTTPException(
        status_code=502,
        detail={
            "error": {
                "message": (f"模型 {key} 的候选上游全部不可用"
                            + (f"（最后失败：{last_note}）" if last_note else
                               "（均处于冷却或被停用/时段限制）")),
                "type": "upstream_unavailable",
            }
        },
    )


async def forward_chat(
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None = None,
) -> StreamingResponse | JSONResponse:
    """转发 chat 请求到上游，支持流式和非流式。

    多 provider 路由（优先级从高到低）：
    1. 显式前缀：``model: "<provider-id>/<model-name>"``，如
       ``trae/DeepSeek-V4-Flash``、``doubao/doubao-think``、
       ``codebuddy/glm-5.3``；前缀命中已启用 provider（或 codebuddy）时，
       剥掉前缀再转发，强制走指定通道。
    2. **候选顺序**：``state.model_order`` 里为该模型配了候选列表时，按序尝试，
       未提交即失败就换下一档（见 :func:`_forward_with_order` 与模块 docstring）。
    3. 自动匹配：模型 id 命中某个非默认 provider 的 models() 列表
       （如豆包/Trae 模型），走该 provider 的 forward。
    4. 兜底通道：都未命中时，走 ``state.default_provider``（默认 codebuddy，
       可通过 --default-provider / PROXY_DEFAULT_PROVIDER 改为 trae 等）。

    请求未带 ``model`` 字段时，用管理页设置的默认启用模型
    （``state.default_model``，settings.py 持久化）补齐后再路由。
    所有路径统一经 :func:`_instrument` 记录请求指标（/ui 图表数据源）。
    """
    state = get_state()

    # ---- 工具定义去重（所有入口统一兜底）----
    # 上游 codebuddy 对**同名工具**直接拒 400/11152「the tool name is invalid
    # or duplicated」，且 ``retry_policy.retry: false``——换档也不会成功（400 属
    # 确定性错误，见 ``_RETRYABLE_STATUS``），客户端只会看到一句
    # 「Upstream API error (HTTP 400)」，真因完全不可见。
    #
    # 触发源是客户端而不是本仓库：部分 Agent 客户端用 ``toolUpdate: addition-only``
    # 之类的策略，只往历史里**追加**工具、从不合并，对话一长同一个工具就在
    # ``tools`` 里出现多次（实测同名 27 个即 400）。
    # 客户端侧改配置不一定及时生效，所以在这里按**工具名**去重：保留首次出现
    # 的定义（后面的重复项是同一工具的再次声明，没有新信息）。
    #
    # 只对 openai/anthropic 这类带 ``tools`` 数组的协议生效；不是列表就原样放过，
    # 绝不为「修重复」引入新的 500。
    body = _dedupe_tools(body)

    # ---- 竞品客户端身份声明脱敏（所有通道统一兜底）----
    # 上游渠道方会挡「别的 Agent 借我的额度跑」，但**每个通道的表现不同**：
    # codebuddy 是 400/11128 秒回，qoder 是长时间无首字节（软性挂起）。后者尤其
    # 难查——客户端只看到自己卡死、没有任何报错。2026-11-27 的 dsh + hungerg
    # 事故就是这样排了一轮无效方向才定位到 system prompt 里的一句话。
    #
    # 放在这里而不是各 provider 内部：这是**跨通道的同一件事**，逐个通道加
    # 必然漏（codebuddy 有、qoder 没有，于是同一个 dsh 会话在两个通道上一个
    # 报错、一个挂死）。与 ``_dedupe_tools`` 同层：都是「出站前把客户端特征
    # 抹平」的兜底，且都对 body 做无副作用浅拷贝。
    #
    # provider 内部已有的同类处理（codebuddy 的 ``_neutralize_leading_system``）
    # 保留不动：它的扫描面更宽（所有 system/assistant 消息、逐 text 块），
    # 覆盖本函数刻意不碰的位置。两者幂等，重复命中只是把占位再替换一次。
    if isinstance(body.get("messages"), list):
        neutralized = neutralize_agent_identity(body["messages"])
        if neutralized is not body["messages"]:
            body = {**body, "messages": neutralized}

    # ---- 默认模型：客户端未指定 model 时补齐 ----
    requested_model = body.get("model")
    if not requested_model:
        default_model = getattr(state, "default_model", None)
        if default_model:
            body = {**body, "model": default_model}
            requested_model = default_model

    # 软上限按客户端请求名匹配，必须早于剥前缀和顺序换档；默认不估算。
    if isinstance(requested_model, str):
        limit = (getattr(state, "input_limits", None) or {}).get(requested_model.strip().lower())
        if limit:
            measured = context_guard.measure_body(body)
            estimate = measured["raw_tokens"]
            if estimate > limit:
                check = dict(measured, provider="local", model=requested_model, protocol=protocol,
                             stage="input_limit", reason="input_limit", estimated_tokens=estimate,
                             input_budget=limit)
                diagnostic("input_limit", **check)
                _record_rejection(state, requested_model, protocol, [check])
                raise ContextWindowExceeded(status_code=400, detail={"error": {
                    "type": "context_length_exceeded",
                    "message": f"输入估算 {estimate} tokens，超过本地软上限 {limit}。请压缩会话或调整输入上限。"}})

    # ---- 多 provider 路由 ----
    providers = getattr(state, "providers", {}) or {}
    provider = None

    # 1) 显式 provider 前缀：provider/model
    explicit_prefix = False  # 客户端自己指定的通道 → 严格按声明窗口预检
    if isinstance(requested_model, str) and "/" in requested_model:
        explicit_prefix = True
        prefix, real_model = requested_model.split("/", 1)
        if prefix in providers:
            # 严格分离：扩展目录模型（仅 traepat 有）写 trae/ 前缀时直接报错提示，
            # 不做静默克底；个人目录模型两边都有，trae/ 前缀仍走个人账号
            if prefix == "trae" and "traepat" in providers:
                from buddy_proxy.trae.pat import pat_gateway_is_plus
                if pat_gateway_is_plus(real_model):
                    raise HTTPException(
                        status_code=400,
                        detail=f"模型 {real_model} 属于 traepat 通道（服务账号），"
                               f"请使用 model: traepat/{real_model}")
            provider = providers[prefix]
            # 剥掉前缀后再转发（上游不认识 "trae/" 前缀）
            body = {**body, "model": real_model}
            requested_model = real_model
        elif prefix == "codebuddy":
            # 显式强制走默认 CodeBuddy 通道，跳过 provider 自动匹配与兜底
            body = {**body, "model": real_model}
            diagnostic("provider_route", provider="codebuddy", model=real_model,
                       protocol=protocol, via="prefix")
            return await _dispatch_once(
                state, "codebuddy", real_model, body, protocol, original,
                strict_window=True)
        elif (prefix in settings_mod.KNOWN_PROVIDER_IDS
              or prefix in settings_mod.PROVIDER_ID_TO_FLAG):
            # 认得出是通道名、但该通道这次没启用（启动没加 --mimo 之类）。
            # 必须在这里报错——否则整个 name 会原样漏到兜底通道，被上游
            # 拒成 11102「service info not found」，看起来像模型名拼错了，
            # 真因（通道没开）完全看不见。
            # 提示按 **flag 名**给：``gemini-cli/`` 的真实开关是 ``--gemini``，
            # 而 ``gemini-cli`` 不在 KNOWN_PROVIDER_IDS 里，通用兜底会编出
            # 一个不存在的 ``--gemini-cli``（实测踩过）。
            flag = settings_mod.PROVIDER_ID_TO_FLAG.get(prefix, prefix)
            raise HTTPException(
                status_code=400,
                detail={
                    "error": {
                        "message": f"通道 {prefix} 未启用（当前请求带 {prefix}/ 前缀）。"
                                   f"{settings_mod.provider_enable_hint(flag)}，然后重启网关"
                                   + ("；也可以在管理页「设置 → 通道」里勾选它再重启。"
                                      if flag in settings_mod.FLAG_PROVIDER_IDS else "。"),
                        "type": "provider_disabled",
                    }
                },
            )

    # 2) 候选顺序：为该模型配了 model_order 时按序尝试（未配则整段跳过，行为与历史一致）
    if provider is None:
        order = getattr(state, "model_order", None) or {}
        if isinstance(order, dict):
            owner = _resolve_auto(state, requested_model)
            # 键口径：优先「请求实际解析到的归属」；解析不到时回落到默认通道
            owner_id = owner.id if owner is not None else "codebuddy"
            owner_model = (_resolved_model_id(owner, requested_model)
                           if owner is not None else requested_model)
            # **裸名键优先**：UI 现在写的是裸名（一个模型名一条配置，对所有发布它的
            # 通道都生效），用户手写配置也常用这个形态。归属通道是运行时才知道的实现
            # 细节（同一个名字哪个通道先认领它就归谁），让用户预先写死既反直觉、又会在
            # 解析结果变化时静默失效。
            #
            # 顺序不能反：老配置里可能同时留着 `<通道>/<名>` 的旧键和一版新写的裸键，
            # 先查旧键会让它把新配置**整个遮住**（用户改了顺序却毫无效果）。
            # 按 `requested_model` 与解析后的裸名各试一次。
            bare_keys = []
            for cand in (str(requested_model), owner_model):
                cand = (cand or "").strip()
                if cand and "/" not in cand and cand not in bare_keys:
                    bare_keys.append(cand)
            # 候选键（本函数唯一决定 model_order 用哪条记录的地方）：
            # 先裸名，再退回 `<归属通道>/<名>`（客户端已带前缀时 owner 已被剥）
            keys = [*bare_keys,
                    settings_mod.model_key(owner_id, owner_model),
                    settings_mod.model_key(owner_id, str(requested_model))]
            targets: Any = None
            key = keys[0]
            for candidate in dict.fromkeys(k for k in keys if k):
                hit = order.get(candidate)
                if hit:
                    targets, key = hit, candidate
                    break
            if targets:
                diagnostic("model_order_try", model=key, targets=len(targets))
                forwarding = _forward_with_order(
                    state, key, list(targets), body, protocol, original)
                if body.get("stream") and any(
                        _split_target(target)[0] == "raccoon" for target in targets):
                    return _raccoon_keepalive_response(forwarding, protocol)
                return await forwarding

    # 3) 自动匹配模型 id（仅在未显式指定前缀时；前缀路由的结果不能被覆盖）
    if provider is None:
        provider = _resolve_auto(state, requested_model)

    if provider is not None:
        # 显式 ``<provider>/`` 前缀 = 客户端自己指定的通道，按它的声明窗口严格
        # 预检（见 :class:`ContextWindowExceeded`）。
        forwarding = _dispatch_once(
            state, provider.id, requested_model, body, protocol, original,
            strict_window=explicit_prefix)
        if provider.id == "raccoon" and body.get("stream"):
            return _raccoon_keepalive_response(forwarding, protocol)
        return await forwarding

    # 4) 模型只存在于已停用通道：明确拒绝，不能把它当「未知模型」漏给默认
    # CodeBuddy。否则用户看到的是 CodeBuddy 的 11102/超时，而不是真实的
    # 「唯一提供者已被你停用」。有任一启用通道认识它时仍走下面的正常兜底。
    disabled = getattr(state, "disabled_providers", None) or set()
    disabled_owners: list[str] = []
    for pid, candidate in providers.items():
        if pid not in disabled:
            continue
        try:
            if candidate.accepts_model(requested_model, aliases=True):
                disabled_owners.append(pid)
        except Exception:  # noqa: BLE001 - 诊断路径不能把原本可走的兜底弄挂
            continue
    if disabled_owners:
        names = "、".join(disabled_owners)
        raise HTTPException(
            status_code=403,
            detail={"error": {
                "message": (f"模型 {requested_model} 仅由已停用通道提供"
                            f"（{names}）；请在管理页重新启用后再调用"),
                "type": "provider_disabled",
            }},
        )

    # 5) 兜底通道：未命中任何 provider 模型列表时，按配置的默认通道转发
    default_provider_id = getattr(state, "default_provider", "codebuddy")
    if default_provider_id in providers and default_provider_id not in disabled:
        diagnostic("provider_route", provider=default_provider_id,
                   model=requested_model, protocol=protocol, via="default")
        forwarding = _dispatch_once(
            state, default_provider_id, requested_model, body, protocol, original)
        if default_provider_id == "raccoon" and body.get("stream"):
            return _raccoon_keepalive_response(forwarding, protocol)
        return await forwarding

    # 默认 CodeBuddy 路径（对称封装，与其它 provider 一致）
    return await _dispatch_once(
        state, "codebuddy", requested_model, body, protocol, original)
