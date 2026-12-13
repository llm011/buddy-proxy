"""请求指标的共享常量、usage 归一化与 SSE 协议提取。"""

from __future__ import annotations

import contextvars
import json
import time
from typing import Any, Optional

# 内存里保留的最近请求明细条数（「最近请求」表格用）
MAX_RECENT = 200
#: 模型页「平均耗时」取最近多少次实测（用户 2026-10-25 要求：近三次）。
RECENT_LATENCY_N = 3
# 启动时回读 metrics.jsonl 的尾部字节数（单条约 200B，约万条请求）
_TAIL_BYTES = 2_000_000
# 聚合只保留最近 N 天，更早的启动回读时丢弃
KEEP_DAYS = 30

# 请求级账号 holder（traepat 多账号 failover 用；其余 provider 单账号不写）。
# 请求开始时 _instrument 放入空 dict，pat.py 选定账号后在深处写入 account id。
# 之所以是「ContextVar 持有可变 dict」而非直接赋值：流式路径的写入发生在
# SSE 读线程/to_thread worker 里，ContextVar 赋值不跨线程传播，但同一 dict
# 对象的变更全局可见，_instrument 落库时从同一对象读回。
ACCOUNT_META: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "account_meta", default=None)


def _date_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def is_error(rec: dict[str, Any]) -> bool:
    """一条记录算不算失败。

    日志里 ``status`` 缺失时视为成功（老记录没这字段），``error`` 字段有值
    就算失败——网关会把上游异常折成 200+error，只看状态码会漏掉这类。

    放在协议层而不是 ``MetricsCollector`` 里：``log_matches`` 的「只看异常」
    筛选要调它，而 ``metrics.py`` 已经导入了本模块——放那边会绕成循环导入。
    ``metrics.py`` 再把它导出一次，``cli.logs`` 等历史调用点不用改。

    公开名供 ``cli.logs`` 的 ``-f`` 复用：统计里的「错误 N」和实时流里标红的行
    必须是同一批，口径抄一份迟早漂移。
    """
    try:
        code = int(rec.get("status") if rec.get("status") is not None else 200)
    except (TypeError, ValueError):
        code = 200
    return code >= 400 or bool(rec.get("error"))


def log_matches(
    rec: dict[str, Any],
    *,
    start: Optional[str] = None,
    end: Optional[str] = None,
    providers: Optional[list[str]] = None,
    models: Optional[list[str]] = None,
    clients: Optional[list[str]] = None,
    accounts: Optional[list[str]] = None,
    only_error: bool = False,
) -> bool:
    """一条日志行是否落在筛选条件内（组内 OR、组间 AND）。

    放在协议层而不是 ``MetricsCollector`` 里：``query_logs``（分页列表）和
    ``logs_scan``（统计）必须用**同一个判据**。两处各写一份，最典型的事故是
    ``buddy logs -p trae`` 的合计与 ``/ui/api/logs`` 的列表对不上——用户只会
    看到「同一天同通道两个数」这种无法解释的差异。

    日期用 ``_date_str(ts)`` 比较（本地时区、YYYY-MM-DD 定长可直接比大小），
    与 ``_logs_in_range`` 的按文件日期裁剪同口径。

    ``only_error``：只留失败行，判据就是 :func:`is_error`（status>=400 或
    有 error 字段）。**不要**在这里另写一套 ``status >= 400``——网关会把上游
    异常折成 200+error，只看状态码会把这类漏掉，于是「只看异常」筛出来的行
    比表里标红的少。
    """
    ts = rec.get("ts")
    if start or end:
        if not isinstance(ts, (int, float)):
            return False
        day = _date_str(float(ts))
        if start and day < start:
            return False
        if end and day > end:
            return False
    if only_error and not is_error(rec):
        return False
    for key, allowed in (
        ("provider", providers),
        ("model", models),
        ("client", clients),
        ("account", accounts),
    ):
        if not allowed:
            continue
        if (rec.get(key) or "") not in allowed:
            return False
    return True


def _credit_field(u: dict[str, Any]) -> Any:
    """取单次请求的积分消耗，兼容两种拼写。

    **CodeBuddy 给 ``credit``（单数），Qoder 给 ``credits``（复数）**——只读一个
    就会把另一家的数据整条丢掉（Qoder 的积分此前一直记成 null 就是这个原因，
    连 ``original_credits``/``billable`` 一起摆在 usage 里没人取）。
    两个都在时以 ``credit`` 为准（CodeBuddy 的实际扣费口径）。
    Qoder 限免模型会同时给理论成本 ``credits`` 和 ``billable=false``；此时
    实扣必须记 0，不能把并未扣除的理论成本写进用量日志。
    """
    if u.get("billable") is False:
        return 0.0
    # ``points_consumed`` 是 Loomy（讯飞 iModel 网关）的单次实扣积分，名字与
    # 上面几家都不同。不列进来，Loomy 的用量日志 credit 列恒为 null，面板上
    # 就只剩 token 没有花费。
    for key in ("credit", "credits", "original_credits", "points_consumed"):
        value = u.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def normalize_usage(u: dict[str, Any]) -> dict[str, Any]:
    """把 OpenAI / CodeBuddy / Anthropic 三种 usage 形态归一化。

    - prompt/completion：Anthropic 叫 input/output_tokens
    - 缓存：OpenAI 在 prompt_tokens_details.cached_tokens（prompt 含缓存），
      Anthropic 是 cache_read_input_tokens（input 不含缓存，单列），CodeBuddy
      还有一份只写在 prompt_cache_hit_tokens 里的命中数——统一输出 OpenAI
      口径：prompt_tokens = input + cache_read + cache_creation
    - credit：单次积分消耗。上游命名不统一（见 :func:`_credit_field`），
      都没有 → None（由上层决定是否估算）
    """
    details = (u.get("prompt_tokens_details")
               or u.get("input_tokens_details") or {})
    credit = _credit_field(u)
    prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    # CodeBuddy 命中缓存时常把 cached_tokens / details.cached_tokens 都留 0，
    # 只报 prompt_cache_hit_tokens（2026-11-14 hy4free 实测 hit=7168 而标准
    # 字段全 0）。依次兜底，标准字段非 0 时仍以它为准，避免两份数打架。
    cached = int(u.get("cached_tokens") or details.get("cached_tokens")
                 or u.get("cache_read_input_tokens")
                 or u.get("prompt_cache_hit_tokens") or 0)
    cache_write = int(u.get("cache_creation_input_tokens") or 0)
    # 只有 Anthropic 形态（input_tokens 单列、prompt_tokens 缺席）才需要把缓存
    # 加回 prompt。CodeBuddy 连未命中时也回 cache_read_input_tokens: 0，若按
    # 「字段存在」判断就会把命中数重复累加（prompt 已是含缓存的 OpenAI 口径）；
    # 缓存创建是 Anthropic 的 5m/1h 写入，出现正数同样要补进全量输入。
    # Anthropic 的 input 不含缓存、也不带 details；Responses 虽用 input_tokens，
    # 但 input_tokens_details.cached_tokens 已含在 input 里，按 Anthropic 补加会
    # 把 prompt 算多一份（原逻辑靠「无 cache_read 顶层字段」躲过，不能照搬）。
    has_input_details = bool(u.get("input_tokens_details")
                             or u.get("prompt_tokens_details"))
    anthropic_shape = (u.get("prompt_tokens") is None
                       and u.get("input_tokens") is not None
                       and not has_input_details)
    if anthropic_shape or cache_write:
        prompt += cached + cache_write
    # ``credit_derived``：usage 里的 credit 是**本地推算**的、不是上游接口返回的
    # 单次扣费（如 qwenpc 的「请求前后余额相减」）。上游自己不会发这个字段，
    # 只有我们的 provider 在写回 usage 时置位。按约定「不是接口返回的积分一律
    # 带 ≈」，observability 读到它就把 credit_estimated 标 True——否则 provider
    # 往 usage 里塞数就等于绕过了估算标记，面板上会和 kiro/qoder 的接口实扣
    # 长得一模一样。只认字面 ``True``，别让 "false"/1 这类脏值误判。
    out = {
        "prompt_tokens": prompt,
        "completion_tokens": int(u.get("completion_tokens") or u.get("output_tokens") or 0),
        "cached_tokens": cached,
        "credit": float(credit) if credit is not None else None,
    }
    if credit is not None and u.get("credit_derived") is True:
        out["credit_derived"] = True
    return out


class SSEUsageExtractor:
    """从上游 SSE 字节流里轻量提取 token usage 与 credit。

    兼容 OpenAI（usage 在末尾 chunk 一次性给）与 Anthropic
    （message_start 给 input、message_delta 累计 output）两种形态；
    跨 chunk 断行由内部缓冲处理；只对包含 "usage" 的行做 JSON 解析，
    高吞吐流的开销可忽略。
    """

    def __init__(self) -> None:
        self._buf = b""
        self.usage: dict[str, Any] = {}

    def feed(self, chunk: bytes | str) -> None:
        # 各 provider 产出类型不一：codebuddy/zcode 流是 bytes，trae 流是 str
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        self._buf += chunk
        lines = self._buf.split(b"\n")
        self._buf = lines.pop()[-1024 * 1024:]  # usage 键本身也可能跨 chunk
        for line in lines:
            line = line.strip()
            if b'"usage"' not in line:
                continue
            if line.startswith(b"data:"):
                line = line[5:].strip()
            try:
                payload = json.loads(line)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            u = payload.get("usage")
            if not isinstance(u, dict):
                message = payload.get("message")
                u = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(u, dict):
                # Responses 协议：response.completed 事件的 usage 在
                # payload["response"]["usage"]
                response = payload.get("response")
                u = response.get("usage") if isinstance(response, dict) else None
            if not isinstance(u, dict):
                continue
            try:
                normalized = normalize_usage(u)
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue
            for k, v in normalized.items():
                # ``credit_derived`` 是布尔标记不是数值：按「或」合并。
                # 走下面的 ``max(cur, v or 0)`` 会出两种错——先前帧带 True、
                # 后一帧没有时，``v or 0`` 让缺失值变 0 倒没事；但反过来
                # （先无后有、且 cur 恰为 False/None）max 会拿 0 当结果，
                # 标记就被静默抹掉，面板上余额差会冒充接口实扣。
                if k == "credit_derived":
                    self.usage[k] = bool(self.usage.get(k)) or bool(v)
                    continue
                # Anthropic 的 output_tokens 逐事件累计，取 max 即最终值
                cur = self.usage.get(k)
                self.usage[k] = v if cur is None else max(cur, v or 0)


class SSEErrorExtractor:
    """从上游 SSE 字节流里提取**带内错误**（provider 用正常 SSE 事件报的错）。

    **Why:** codebuddy 的 ``pipeline.stream_upstream`` 把上游错误做成了带内事件
    （``{"error": {...}}`` / ``event: error``）而不是抛异常——流因此**正常结束**，
    ``_metrics_stream`` 看不到任何异常、按 200 记账。2026-10-02 实测就是这样：
    一条 codebuddy 请求实际只发了 54 字节错误体、客户端什么都没收到，
    指标里却是 ``status=200, chunk_count=3, error=""`` 的漂亮记录（假绿灯）。
    UI 的失败率、模型可用性判断全建立在这份数据上，假绿灯会让排查彻底跑偏。

    只认**明确的错误信号**，不猜语义：Anthropic/OpenAI 的 ``error`` 事件、
    Responses 的 ``type: error``、doubao 的 ``{"type": "error"}``。正常内容里
    出现 "error" 这个词不算。
    """

    def __init__(self) -> None:
        self._buf = b""
        self.message: str = ""

    def feed(self, chunk: bytes | str) -> None:
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        # 必须先无条件缓冲再判断：「error」一词可能被 chunk 边界从中间劈开
        # （b'data: {"err' + b'or":...），先判后缓冲会让两半都漏掉。
        # 缓冲区只留最后一个残行，大小有界（与 SSEUsageExtractor 同一套纪律）。
        self._buf += chunk
        if b"error" not in self._buf:
            # 无错误的流残行也留不住太多字节：有换行就清掉已扫过的部分
            lines = self._buf.rsplit(b"\n", 1)
            self._buf = lines[-1] if len(lines) == 2 else self._buf
            return
        lines = self._buf.split(b"\n")
        self._buf = lines.pop()  # 残行留给下一个 chunk
        for line in lines:
            line = line.strip()
            # 行级过滤与缓冲区判断保持**同样区分大小写**：上游错误键按协议都是
            # 小写（"error" / event: error），大小写混判只会造成「缓冲区漏过、
            # 行级才认得」的静默不一致。
            if not line or b"error" not in line:
                continue
            if line.startswith(b"data:"):
                line = line[5:].strip()
            elif line.startswith(b"event:"):
                # Anthropic 的 `event: error` 只是**声明**下面 data 行是错误事件，
                # 真正的原因在 data 里。这里只做兜底标记（data 行解析出消息时会
                # 覆盖它），让「有 event 行但 data 解析失败」的情况也不至于漏报。
                if b"error" in line and not self.message:
                    self.message = "in-band error event"
                continue
            try:
                payload = json.loads(line)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            err = payload.get("error")
            if err is None and payload.get("type") == "error":
                err = payload.get("message") or payload
            if err is None:
                continue
            if isinstance(err, dict):
                err = err.get("message") or err.get("type") or "in-band error"
            # 第一个错误即真因，后续不覆盖；但兜底占位文案要让位给真实消息。
            # **不能**在这里提前 return：feed() 会被逐 chunk 反复调用以重组断行，
            # 中途跳出会丢字节。
            text = str(err)[:300]
            if not self.message or self.message == "in-band error event":
                self.message = text
