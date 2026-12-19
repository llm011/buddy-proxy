"""请求指标收集：内存聚合、JSONL 落盘、启动回读与图表快照。

usage / SSE 协议提取及共享常量位于 ``metrics_protocol``；这里保留原有公共
导入路径，供转发层和管理 UI 使用。
"""
from __future__ import annotations

import collections
import json
import math
import os
import pathlib
import threading
import time
import uuid
from typing import Any, Optional

from . import reconciliation, usage_watch
from .metrics_protocol import (
    _TAIL_BYTES, ACCOUNT_META, KEEP_DAYS, MAX_RECENT, RECENT_LATENCY_N,
    SSEErrorExtractor, SSEUsageExtractor, _credit_field, _date_str,
    is_error, log_matches, normalize_usage,
)

#: 本模块内沿用的短名（历史调用点很多，不必全部改名）。
#:
#: 直接绑协议层那个函数对象，**不要再包一层**
#: ``def is_error(): return _is_error(rec)``——那样 ``_is_error`` 会解析回
#: 包装函数自己，成为无限递归。
_is_error = is_error

#: 前缀复用率的上限。理论上「上一轮的 prompt 全部命中」是 1.0，但上游的
#: token 计数有 ±几十的抖动（分块边界、tokenizer 版本），实测会略超 1.0；
#: 不截断的话界面会出现「复用 100.4%」这种明显不合理的数字。
_PREFIX_REUSE_MAX = 1.0


def _safe_context_trace(trace: list[dict] | None) -> list[dict]:
    """只复制候选摘要，避免后续换档改写既有记录或携带请求正文。"""
    if not isinstance(trace, list):
        return []
    result = []
    for candidate in trace:
        if not isinstance(candidate, dict):
            continue
        item = {}
        for key in ("provider", "model", "protocol", "phase", "stage", "reason"):
            value = candidate.get(key)
            if isinstance(value, str) and value:
                item[key] = value[:160]
        for key in ("raw_tokens", "estimated_tokens", "window", "input_budget", "samples", "factor",
                    "message_count", "messages_length", "tools_length", "system_length",
                    "prompt_length", "input_length", "response_format_length", "tool_choice_length"):
            value = candidate.get(key)
            if type(value) is int or (isinstance(value, float) and math.isfinite(value)):
                item[key] = value
        if item:
            result.append(item)
    return result


def _safe_trae_attempts(attempts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """将公开 metrics API 的 Trae 尝试摘要收敛为可安全落盘的标量。"""
    if not isinstance(attempts, list):
        return []
    text_limits = {
        "request_id": 80, "session_id": 80, "transport": 16, "model": 80,
        "account": 40, "endpoint": 80, "outcome": 40,
    }
    normalized: list[dict[str, Any]] = []
    for attempt in attempts[:8]:
        if not isinstance(attempt, dict):
            continue
        item = {key: str(attempt.get(key) or "")[:limit] for key, limit in text_limits.items()}
        item["max_mode"] = bool(attempt.get("max_mode"))
        try:
            item["duration_ms"] = max(0, int(attempt.get("duration_ms") or 0))
        except (TypeError, ValueError):
            item["duration_ms"] = 0
        normalized.append(item)
    return normalized


def _prefix_reuse(cached: int, prev_prompt: Optional[int]) -> Optional[float]:
    """``cached / prev_prompt``，保留 4 位小数；无法计算时 None。

    与 ``cached_tokens / prompt_tokens`` 的区别见 ``record`` 里的注释：分母必须是
    **上一轮**的 prompt，否则增长型会话会恒等于 50%，读不出「缓存有没有失效」。

    为 None 的两种情况（都要能区分于「0% 复用」）：
    - 没有上一轮（会话首请求、进程刚重启、换了账号或模型）→ 无从比较；
    - 上一轮 prompt <= 0（异常数据）。

    首请求返回 None 而不是 0.0 很重要：0.0 会被读成「缓存全部失效」，而事实是
    「还没有可比对象」。计划统计时两者混在一起会把首请求计入失败率。
    """
    if not isinstance(prev_prompt, int) or prev_prompt <= 0:
        return None
    if cached <= 0:
        return 0.0
    return round(min(cached / prev_prompt, _PREFIX_REUSE_MAX), 4)


def _sum_credits(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """把一批日志行的积分拆成「上游实扣」与「本地估算」两个合计。

    口径与 :meth:`MetricsCollector._bucket_add` / ``credits_daily`` 完全一致：
    按 ``credit_estimated`` 分流，可加，不可加的（None/非数字）跳过。两边口径
    必须一样，否则「图表说 A、按钮说 B」会被当成 bug 反复查。

    分开返回而不是合成一个数的理由：两者含义不同——实扣是上游真的扣了钱，
    估算只是本地按单价×token 推出来的。合成一个总和会把「估的」当「真花的」，
    用户做月度对账时会被误导。

    返回::

        {"count": N,          参与累加的行数（有有效积分值的）
         "actual": x,         上游实扣合计
         "estimated": y,      本地估算合计
         "total": x + y}      两者之和（前端默认展示这个，并标明其中估算占多少
    """
    actual = 0.0
    estimated = 0.0
    counted = 0
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        value = rec.get("credit")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        counted += 1
        if rec.get("credit_estimated"):
            estimated += float(value)
        else:
            actual += float(value)
    return {
        "count": counted,
        "actual": round(actual, 4),
        "estimated": round(estimated, 4),
        "total": round(actual + estimated, 4),
    }


class MetricsCollector:
    """线程安全的请求指标收集器。"""

    def __init__(self, log_path: Optional[os.PathLike | str] = None):
        self.log_path = pathlib.Path(log_path) if log_path else None
        self._lock = threading.Lock()
        # (date, provider, model, account) -> 聚合桶
        #
        # 为什么键里带 account：总览「积分消耗」展开某个通道时要按账号看谁花了
        # 多少（2026-12-08 用户报「展开去看不同账号的消耗，这功能没了」）。原键
        # 只有 date/provider/model，账号维度在聚合时就丢了，前端无论怎么展开都
        # 变不出来。**积分**才是需要账号维度的那张表；耗时/Top10 仍然按
        # provider/model 汇总（见 snapshot），所以多这一维不改变它们的口径。
        self._daily: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._recent: collections.deque = collections.deque(maxlen=MAX_RECENT)
        # 本地拒绝不能挤掉 _recent 中供 24h 统计使用的上游请求。
        self._memory_logs = collections.deque(maxlen=MAX_RECENT) if self.log_path is None else None
        # (provider, model) -> 最近 N 次耗时（新→旧的 deque）。模型页那张表里的
        # 「平均耗时」要的是**近三次实测**：14 天均值在模型换代/上游调参后
        # 和当下的体感差得太远（用户 2026-10-25 反馈）。
        self._recent_ms: dict[tuple[str, str], collections.deque] = {}
        # 请求日志页饼图用：(date, provider, model) -> [次数, 错误数]。
        # 与 _daily 分开放：饼图按天*全量*重算，不需要 token/耗时，独立计数表
        # 更薄、更好整表裁剪（见 model_distribution）。
        self._model_counts: dict[tuple[str, str, str], list[int]] = {}
        # 计数表覆盖的最早日期（启动回填后确定）；None = 还没数据/内存模式
        # (provider, model, account) -> 上一次成功请求的 prompt_tokens。
        # 前缀复用率的分母（见 record）。按**账号**分键是必须的：缓存按账号隔离
        # （实测 deepseek 换号后 0 命中，glm/kimi 则跨号共享），混在一起算会把
        # 「换了账号所以没命中」误读成「缓存失效」。进程内、不落盘：重启后第一轮
        # 没有上一轮可比，prefix_reuse 落 null——这比编一个 0 诚实。
        self._prev_prompt: dict[tuple[str, str, str], int] = {}
        # (provider, model) -> 上一次成功请求的账号 + 该账号上一轮的 prompt。
        # 用来**检测换号**：换号后的第一条请求，cached 应该等于上一轮（另一个
        # 账号）的 prompt，才说明「缓存跨账号共享」。这是
        # load_balance.record_swap_reuse 的唯一数据来源——判断「该模型能不能
        # 参与账号轮转」全靠它（见 core/load_balance 的缓存隔离名单）。
        self._prev_by_model: dict[tuple[str, str], tuple[str, int]] = {}
        self._mix_floor: Optional[str] = None
        # 当前写入文件所属日期（跨天首次写入时触发滚动归档）
        self._rot_date = _date_str(time.time())
        self._load_tail()

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    def record_context_rejection(self, *, model: str, protocol: str, context_trace: list[dict]) -> None:
        trace = _safe_context_trace(context_trace)
        if not trace or not all(item.get("reason") for item in trace):
            return
        rec = {
            "log_id": uuid.uuid4().hex, "ts": round(time.time(), 3),
            "provider": "local", "model": model, "protocol": protocol,
            "status": 400,
            "error": "input_limit" if trace[-1].get("reason") == "input_limit" else "context_window_exceeded",
            "local_rejection": True, "context_trace": trace,
        }
        if self._memory_logs is not None:
            with self._lock:
                self._memory_logs.append(rec)
        self._append_log(rec)

    def record(
        self,
        provider: str,
        model: str,
        protocol: str = "",
        status: int = 200,
        duration_ms: int = 0,
        stream: bool = False,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        error: str = "",
        chunk_count: int = 0,
        ttft_ms: Optional[int] = None,
        cached_tokens: int = 0,
        credit: Optional[float] = None,
        credit_estimated: bool = False,
        client: str = "",
        account: str = "",
        trae_client_request_id: str = "",
        trae_request_id: str = "",
        trae_session_id: str = "",
        trae_final_transport: str = "",
        trae_attempts: list[dict[str, Any]] | None = None,
        context_trace: list[dict] | None = None,
        usage_trace: dict | None = None,
    ) -> None:
        ts = time.time()
        rec = {
            # 对账覆盖层的稳定坐标；原始行只追加，不回写这个值。
            "log_id": uuid.uuid4().hex,
            "ts": round(ts, 3),
            "provider": provider or "codebuddy",
            "model": model or "(unknown)",
            "protocol": protocol,
            "status": int(status),
            "duration_ms": int(duration_ms),
            "ttft_ms": int(ttft_ms) if ttft_ms is not None else None,
            "stream": bool(stream),
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
            "cached_tokens": int(cached_tokens or 0),
            # 前缀复用率：本次命中的 cache 量 ÷**上一轮同账号同模型**的 prompt 大小。
            #
            # 为什么不能直接用 ``cached_tokens / prompt_tokens``：prompt 是**含
            # 缓存**的 OpenAI 口径，而 agent 类客户端的会话是持续增长的——上一轮
            # 100k 全命中、这一轮 200k，比值恒为 50%，看起来像「缓存只能覆盖一半」，
            # 实际是分母翻倍把真相摊薄了。按「上一轮 prompt」当分母，比值就能直接
            # 读成「上一轮的内容这次还在不在缓存里」：1.0 = 完整延续，0 = 缓存失效
            # 或换了账号。2026-11-10 排查多账号缓存时正是被 50% 这个数字带偏过。
            #
            # ``prev_prompt_tokens`` 由转发层给出（它才知道「同一会话」是谁——
            # provider+model+account 三元组，且必须按时间序取**紧邻的那一条**）；
            # 拿不到时留 None，前端显示「—」而不是编一个 0。
            # 两项都在下方 with self._lock 里补齐（要读上一条记录，必须同临界区）
            "prefix_reuse": None,
            "prev_prompt_tokens": None,
            "credit": credit,
            "credit_estimated": bool(credit_estimated),
            "chunk_count": int(chunk_count or 0),
            "error": (error or "")[:300],
            "client": (client or "")[:40],
            "account": (account or "")[:40],
            "trae_client_request_id": (trae_client_request_id or "")[:64],
            "trae_request_id": (trae_request_id or "")[:80],
            "trae_session_id": (trae_session_id or "")[:80],
            "trae_final_transport": (trae_final_transport or "")[:16],
            # 公共 API 再次规范化，避免非 JSON 值令整条 JSONL 指标静默丢失。
            "trae_attempts": _safe_trae_attempts(trae_attempts),
        }
        if isinstance(usage_trace, dict):
            rec["usage_trace"] = usage_watch.safe_trace(usage_trace)
        if trace := _safe_context_trace(context_trace):
            rec["context_trace"] = trace
        with self._lock:
            # 前缀复用率必须在**同一把锁**里算并更新上一条记录：转发是并发的，
            # 锁外读「上一轮 prompt」会被另一个请求插队改写，算出别人的分母。
            key = (rec["provider"], rec["model"], rec.get("account") or "")
            prev_prompt = self._prev_prompt.get(key)
            rec["prev_prompt_tokens"] = prev_prompt
            rec["prefix_reuse"] = _prefix_reuse(rec["cached_tokens"], prev_prompt)
            if rec["prompt_tokens"] > 0:
                self._prev_prompt[key] = rec["prompt_tokens"]
            # 换号检测：同一 (provider, model) 上一条是**别的账号**时，用那条的
            # prompt 当分母再算一次复用率，喂给负载均衡的观测表。
            #
            # 为什么不复用上面那个 prefix_reuse：它的分母是「同账号上一轮」，
            # 换号时必然取不到（键里带 account），于是恰好给出 None——而这里
            # 要回答的正是「换到新账号后，旧账号建立的前缀还在不在」。
            # 两个问题的分母不同，必须分开算。
            mkey = (rec["provider"], rec["model"])
            acct_now = rec.get("account") or ""
            prev_pair = self._prev_by_model.get(mkey)
            swap_prev_prompt = None
            if prev_pair and acct_now and prev_pair[0] and prev_pair[0] != acct_now:
                swap_prev_prompt = prev_pair[1]
            rec["swap_prev_prompt_tokens"] = swap_prev_prompt
            if swap_prev_prompt:
                rec["swap_prefix_reuse"] = _prefix_reuse(
                    rec["cached_tokens"], swap_prev_prompt)
                if isinstance(rec["swap_prefix_reuse"], (int, float)):
                    self._observe_swap(rec)
            else:
                rec["swap_prefix_reuse"] = None
            if rec["prompt_tokens"] > 0:
                self._prev_by_model[mkey] = (acct_now, rec["prompt_tokens"])
            self._recent.append(rec)
            if self._memory_logs is not None:
                self._memory_logs.append(rec)
            self._bucket_add(
                self._bucket(_date_str(ts), rec["provider"], rec["model"],
                             rec.get("account") or ""),
                rec)
            self._count_add(rec)
            self._recent_add(rec)
        self._append_log(rec)

    @staticmethod
    def _observe_swap(rec: dict[str, Any]) -> None:
        """把一次换号观测喂给 core.load_balance（调用方须持有 self._lock）。

        延迟导入：``core.load_balance`` 反过来不 import metrics，但这条依赖是
        「指标 → 路由」的反向耦合，放在模块顶层会让两个核心模块互相纠缠；
        这里只在一个低频分支（换号，几分钟一次）里付出一次 import 开销。

        任何异常都吞掉：观测是优化，绝不能因为它把请求记录搞挂。
        """
        try:
            from . import load_balance as lb_mod

            value = rec.get("swap_prefix_reuse")
            if isinstance(value, (int, float)):
                lb_mod.record_swap_reuse(rec.get("provider") or "",
                                         rec.get("model") or "", float(value))
        except Exception:  # noqa: BLE001 - 见 docstring
            pass

    def _recent_add(self, rec: dict[str, Any]) -> None:
        """近三次耗时环 +1（调用方须持有 self._lock 或处于构造期）。"""
        if int(rec.get("duration_ms") or 0) <= 0:
            return
        key = (rec.get("provider") or "codebuddy", rec.get("model") or "(unknown)")
        ring = self._recent_ms.get(key)
        if ring is None:
            ring = self._recent_ms[key] = collections.deque(maxlen=RECENT_LATENCY_N)
        ring.appendleft(int(rec["duration_ms"]))

    def _count_add(self, rec: dict[str, Any]) -> None:
        """饼图计数表 +1（调用方须持有 self._lock 或处于构造期）。"""
        key = (_date_str(rec.get("ts") or time.time()),
               rec.get("provider") or "codebuddy",
               rec.get("model") or "(unknown)")
        slot = self._model_counts.get(key)
        if slot is None:
            slot = self._model_counts[key] = [0, 0]
        slot[0] += 1
        if _is_error(rec):
            slot[1] += 1

    def _bucket(self, date: str, provider: str, model: str,
                account: str = "") -> dict[str, Any]:
        key = (date, provider, model, account or "")
        b = self._daily.get(key)
        if b is None:
            b = {
                "count": 0,
                "errors": 0,
                "duration_ms_sum": 0,
                "duration_ms_max": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "credit_sum": 0.0,
                "credit_est_sum": 0.0,
                "last_ts": 0.0,
            }
            self._daily[key] = b
        return b

    @staticmethod
    def _bucket_add(b: dict[str, Any], rec: dict[str, Any]) -> None:
        b["count"] += 1
        b["errors"] += 1 if _is_error(rec) else 0
        b["duration_ms_sum"] += rec["duration_ms"]
        b["duration_ms_max"] = max(b["duration_ms_max"], rec["duration_ms"])
        b["prompt_tokens"] += rec["prompt_tokens"]
        b["completion_tokens"] += rec["completion_tokens"]
        # 实扣和本地估算分开累计，不能把不同可信度的积分混成一个数。
        credit = rec.get("credit")
        if isinstance(credit, (int, float)) and not isinstance(credit, bool):
            key = "credit_est_sum" if rec.get("credit_estimated") else "credit_sum"
            b[key] = b.get(key, 0.0) + credit
        b["last_ts"] = max(b["last_ts"], rec.get("ts", 0))

    def _dated_name(self, date: str) -> pathlib.Path:
        """归档文件路径：metrics.jsonl -> metrics.jsonl.YYYY-MM-DD。"""
        return self.log_path.parent / (self.log_path.name + "." + date)

    def _rotate(self, today: str) -> None:
        """跨天滚动（与其他日志同口径：按天分片，保留 KEEP_DAYS 天）。

        昨日数据改名归档；顺带清理超期归档。写入前调用，每天至多触发一次。
        """
        prev_date = self._rot_date
        self._rot_date = today
        try:
            if self.log_path.exists() and self.log_path.stat().st_size > 0:
                target = self._dated_name(prev_date)
                if target.exists():
                    # 同名归档已存在（时钟回拨等同日二次滚动）：并入而非覆盖，避免丢数据
                    with open(self.log_path, encoding="utf-8") as src, \
                            open(target, "a", encoding="utf-8") as dst:
                        dst.write(src.read())
                    self.log_path.unlink()
                else:
                    os.replace(self.log_path, target)
        except OSError:
            pass
        cutoff = time.time() - KEEP_DAYS * 86400
        for p in self.log_path.parent.glob(self.log_path.name + ".*"):
            suffix = p.name[len(self.log_path.name) + 1:]
            try:
                ts = time.mktime(time.strptime(suffix, "%Y-%m-%d"))
            except ValueError:
                continue  # 非日期后缀的文件不动
            if ts < cutoff:
                try:
                    p.unlink()
                except OSError:
                    pass

    def _append_log(self, rec: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            today = _date_str(time.time())
            if self._rot_date != today:
                self._rotate(today)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass  # 指标落盘失败不影响转发

    # ------------------------------------------------------------------
    # 启动恢复：回读文件尾部
    # ------------------------------------------------------------------

    def _read_tail(self, path: pathlib.Path) -> list[dict[str, Any]]:
        """回读单个文件尾部（最多 _TAIL_BYTES 字节）的 JSONL 记录。"""
        if not path.exists():
            return []
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - _TAIL_BYTES))
                blob = f.read().decode("utf-8", errors="replace")
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for line in blob.splitlines()[1 if size > _TAIL_BYTES else 0:]:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def _load_tail(self) -> None:
        if self.log_path is None:
            return
        # 昨日归档 + 当前文件都读：跨天滚动后，最近记录可能分布在两个文件
        yesterday = self._dated_name(_date_str(time.time() - 86400))
        cutoff = time.time() - KEEP_DAYS * 86400
        with self._lock:
            for path in (yesterday, self.log_path):
                for rec in self._read_tail(path):
                    if rec.get("local_rejection") or rec.get("ts", 0) < cutoff:
                        continue
                    self._recent.append(rec)
                    # 「近 3 次耗时」也靠回读才有内容：只在 record() 里灌环的话，
                    # 进程一重启整列就空到下一次同模型请求（模型页最常看的恰是
                    # 刚重启后的状态）。_read_tail 按文件顺序给的是旧→新，
                    # appendleft 正好让最新的落在最前，与实时路径口径一致。
                    self._recent_add(rec)
                    # 前缀复用率的分母：回读时按「文件顺序（旧→新）」覆盖，
                    # 循环结束时留下的就是最新那条的 prompt。这样重启后第一次
                    # 请求仍有可比对象，不会因为进程重启就把全部首请求标成「—」
                    # （用户几乎每天重启一次代理，那会让这一列一半是空的）。
                    if rec.get("prompt_tokens"):
                        pk = (rec.get("provider") or "codebuddy",
                              rec.get("model") or "(unknown)")
                        self._prev_prompt[(*pk, rec.get("account") or "")] = int(rec["prompt_tokens"])
                        # 换号检测的分母同样要回读，否则重启后要等两次请求
                        # 才能重新建立「上一个账号是谁」的认知。
                        self._prev_by_model[pk] = (rec.get("account") or "",
                                                   int(rec["prompt_tokens"]))
                    normalized = {
                        "status": rec.get("status", 200),
                        "duration_ms": rec.get("duration_ms", 0),
                        "prompt_tokens": rec.get("prompt_tokens", 0),
                        "completion_tokens": rec.get("completion_tokens", 0),
                        "error": rec.get("error", ""),
                        "credit": rec.get("credit"),
                        "credit_estimated": rec.get("credit_estimated", False),
                    }
                    # 这一段桶只是启动期的临时值，随后会被 _rebuild_mix_counts
                    # 的整体重建覆盖（见 :meth:`_backfill_mix_archives`），所以
                    # 不在这条热路径上读对账覆盖层——重建那份才是要保留的。
                    self._bucket_add(
                        self._bucket(_date_str(rec["ts"]), rec.get("provider", ""),
                                     rec.get("model", ""), rec.get("account") or ""),
                        normalized,
                    )
        self._backfill_mix_archives()

    def _rebuild_mix_counts(self) -> None:
        """整读所有在期文件，重建饼图计数表 + 按天聚合桶（调用方须持有 self._lock）。

        ``_load_tail`` 的 ``_recent`` / ``_recent_ms`` / ``_prev_prompt`` 只能读
        尾部（2MB 截断，且每次请求都会 append，没法续读）——这些留给它没问题，
        它们本来就是「最近」语义。但**按天聚合桶 ``_daily`` 不该跟尾部走**：
        它要回答的是「所选日期范围内发生了什么」，而日期范围可以拉到 30 天。

        真实症状（2026-11-29，用户报「图也有混乱」）：``_load_tail`` 只回读
        昨日归档 + 当前文件，于是总览页选「14 天」时，请求趋势图里只有**最后两
        天**有柱子，前面 12 天全是 0，Top10 和耗时图同理。而饼图（读
        ``_model_counts``，本方法全量重建）却是完整的——同屏两张图一个 3606、
        一个 31971，差 8.9 倍，用户无从判断哪个对。

        所以这里把 ``_daily`` 也一起全量重建：**同一轮文件扫描**，多算几个累加
        字段几乎零成本（本来每个文件都已在逐行 json 解析），却让趋势图/Top10/
        耗时图/积分图/饼图/日志表「共 N 条」全部共享同一份历史口径。

        用「整文件」而非「尾部」还顺带修掉另一个静默错误：归档超过 2MB 时尾部
        只会少算前半段，且没有任何标记能提示。重复读同一份文件则会翻倍，所以
        两个表都一律先清空再重建。

        **重建时必须带上对账覆盖层**（2026-12-08 修）：原始行只有上游回传的
        ``credit``，raccoon 这类通道压根不回传，用户对完账后真实扣减只存在
        ``metrics.jsonl.reconciliation.json`` 里。之前只有 ``_logs_in_range``
        在读日志时合并覆盖层，``_daily`` 桶（启动回灌 + 本方法重建）完全没走
        这一步，于是「对账完的积分」永远进不了总览「积分消耗」图——raccoon 明明
        有真实消耗，却一直挂在「0 / 未上报」里。

        合并范围与 :meth:`_logs_in_range` 一致：先 :func:`reconciliation.identify`
        给全批行补稳定 ``log_id``（指纹序号**必须在整批上算**，逐文件算会让
        同内容行的序号错位），再按覆盖层 key 查一次。
        """
        self._model_counts.clear()
        # 与 _model_counts 同步清空：_load_tail 刚按「尾部」灌过一部分，
        # 这里整份重来，否则同一批记录会被算两遍（尾部那份 + 全量这份）。
        self._daily.clear()
        if self.log_path is None:
            return
        cutoff = time.time() - KEEP_DAYS * 86400
        records: list[dict[str, Any]] = []
        for path in (self.log_path, *sorted(self.log_path.parent.glob(self.log_path.name + ".*"))):
            for rec in self._read_all(path):
                if rec.get("local_rejection") or rec.get("ts", 0) < cutoff:
                    continue
                records.append(rec)
        # 整批 identify + 合并覆盖层：步骤顺序不能反，identify 会就地补
        # ``log_id``，而 apply 正是按它查表。两者都只在该批内存行上生效，
        # 不回写原始日志（原始 JSONL 是审计记录）。
        reconciliation.apply(records, self.log_path)
        for rec in records:
            self._count_add(rec)
            # 按天聚合桶：字段从原始记录取，缺失的按 _bucket_add 的既有约定
            # 兜底（与 _load_tail 里那份 normalized 保持一致的口径）。
            self._bucket_add(
                self._bucket(
                    _date_str(rec.get("ts") or time.time()),
                    rec.get("provider") or "codebuddy",
                    rec.get("model") or "(unknown)",
                    rec.get("account") or "",
                ),
                {
                    "status": rec.get("status", 200),
                    "duration_ms": rec.get("duration_ms", 0) or 0,
                    "prompt_tokens": rec.get("prompt_tokens", 0) or 0,
                    "completion_tokens": rec.get("completion_tokens", 0) or 0,
                    "error": rec.get("error", ""),
                    # 覆盖层已经把 credit / credit_estimated 就地改写了，
                    # 这里读到的就是「对账后的实扣」，不再是原始的空值。
                    "credit": rec.get("credit"),
                    "credit_estimated": rec.get("credit_estimated", False),
                    # last_ts 取的是这个字段：不回填的话每个桶的 last_ts
                    # 恒为 0，「最近一次请求」列会整列显示成 1970。
                    "ts": rec.get("ts", 0) or 0,
                },
            )
        self._mix_floor = min((k[0] for k in self._model_counts), default=None)

    def reload_reconciliation(self) -> None:
        """对账落盘后立刻把覆盖层合并进 ``_daily``，不必等重启。

        用户 2026-12-08 的抱怨是「对完账图里没反应」。如果只靠启动重建，
        他在同一次会话里做完对账、回到总览，看到的还是旧值——会以为对账没成功，
        再对一遍（覆盖层重复认领同一笔流水会出错）。所以保存完成后主动刷一次。

        只重建 ``_daily``（积分/耗时那套聚合）与 ``_model_counts``——两者本来
        就在 :meth:`_rebuild_mix_counts` 里一起重算，成本是「整读 30 天日志」，
        对账是用户手动触发的低频操作，这个代价可接受；换成实时路径每来一条
        就查一次覆盖层才是真正的热路径开销。
        """
        if self.log_path is None:
            return
        with self._lock:
            self._rebuild_mix_counts()

    def _backfill_mix_archives(self) -> None:
        """启动时从文件重建饼图计数表（只建 ``_model_counts``，见 :meth:`_rebuild_mix_counts`）。

        ``_load_tail`` 只回读昨日归档 + 当前文件尾部（供内存最近的表格/聚合），
        但请求日志页的日期范围可以拉到 30 天——只靠那份回读的话，切到「30 天」
        饼图就只剩今天，跟下面的日志表（服务端会扫全部归档）对不上；而且尾部
        截断在归档超过 2MB 时会静默少算前半段。

        只做**计次**，不复原 token/耗时聚合（那些仍只跟尾部走），所以代价仅是
        一次逐行 json 解析：几十万行级，启动多花百毫秒量级，换每次查询零成本——
        **运行时（30s 轮询）仍不碰磁盘**，这才是用户担心的那部分。
        """
        with self._lock:
            self._rebuild_mix_counts()

    # ------------------------------------------------------------------
    # 查询（/ui/api/logs）：按日期范围分页读日志文件（含 30 天归档）
    # ------------------------------------------------------------------

    def _read_all(self, path: pathlib.Path) -> list[dict[str, Any]]:
        """整读单个 JSONL 文件（非尾部截断，供分页查询用）。"""
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        out.append(rec)
        except OSError:
            return out
        return out

    def _logs_in_range(self, start: Optional[str],
                       end: Optional[str], *, include_local: bool = False) -> list[dict[str, Any]]:
        """读出落在 [start, end] 的全部日志行（ts 倒序）。

        ``query_logs`` 与 ``logs_scan`` 共用：抽出来是为了让「翻页看日志」和
        「扫全量做统计」读到**同一批行**——两处各拼一份文件选择逻辑，一旦
        归档路径/日期裁剪口径漂移，用户就会看到「列表里有的条目统计里没有」
        这种最难解释的错。
        """
        if self.log_path is None:
            with self._lock:
                rows = list(reversed(self._memory_logs if include_local else self._recent))
                reconciliation.apply(rows, None)
                return rows
        # 当前文件的日期 + 所有归档日期，取落在 [start, end] 的文件整读
        today = _date_str(time.time())
        files: list[pathlib.Path] = [self.log_path]
        for p in self.log_path.parent.glob(self.log_path.name + ".*"):
            suffix = p.name[len(self.log_path.name) + 1:]
            try:
                time.strptime(suffix, "%Y-%m-%d")
            except ValueError:
                continue  # 非日期后缀的文件跳过
            if (start and suffix < start) or (end and suffix > end):
                continue
            files.append(p)
        # 当前文件写的是「今天」，若范围不含今天则不必读它
        if end and today > end:
            files = [f for f in files if f is not self.log_path]
        rows = []
        for path in files:
            rows.extend(r for r in self._read_all(path) if include_local or not r.get("local_rejection"))
        rows.sort(key=lambda r: r.get("ts", 0), reverse=True)
        reconciliation.apply(rows, self.log_path)
        return rows

    def usage_watch(self, hours: int = 24) -> dict[str, Any]:
        now = round(time.time(), 3)  # 与 record 的毫秒精度对齐
        start = now - hours * 3600
        rows = self._logs_in_range(_date_str(start), None)
        return usage_watch.aggregate(r for r in reversed(rows) if start <= r.get("ts", 0) <= now)

    def query_logs(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
        providers: Optional[list[str]] = None,
        models: Optional[list[str]] = None,
        clients: Optional[list[str]] = None,
        accounts: Optional[list[str]] = None,
        only_error: bool = False,
    ) -> dict[str, Any]:
        """按日期范围（YYYY-MM-DD，含端点）分页读日志文件，按 ts 倒序返回。

        数据源：当前 metrics.jsonl + 落在 [start, end] 的按天归档文件。未落盘
        （log_path=None）时退回内存 recent。范围缺省为最近 KEEP_DAYS 天。
        providers/models/clients：非空时按白名单过滤（组内 OR，供 UI 快速筛选）。
        ``only_error``：只留失败行（判据见 :func:`is_error`，含 200+error 那种）。
        响应额外带 ``clients``：日期范围内出现过的非空客户端值（按出现次数
        降序），供前端生成「客户端」筛选按钮——候选不随已选筛选收缩。
        """
        page_size = max(1, min(int(page_size or 20), 200))
        page = max(1, int(page or 1))

        rows = self._logs_in_range(start, end, include_local=True)

        # 「客户端」筛选候选：日期范围内出现过的非空 client 值，按出现次数
        # 降序（与 UI 通道/模型候选「按流量排序」的口径一致）。必须在白名单
        # 过滤**之前**收集，否则一选中某个筛选，其余候选按钮就消失了。
        # 旧记录 client 为空串，跳过（它们无法也不必参与筛选）。
        client_counts: dict[str, int] = {}
        account_counts: dict[str, int] = {}
        prov_set = set(providers) if providers else None
        for r in rows:
            d = _date_str(r.get("ts", 0))
            if (start and d < start) or (end and d > end):
                continue
            c = (r.get("client") or "").strip()
            if c:
                client_counts[c] = client_counts.get(c, 0) + 1
            if prov_set and (r.get("provider") or "") in prov_set:
                a = (r.get("account") or "").strip()
                if a:
                    account_counts[a] = account_counts.get(a, 0) + 1
        client_list = [c for c, _ in
                       sorted(client_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        account_list = [a for a, _ in
                        sorted(account_counts.items(), key=lambda kv: (-kv[1], kv[0]))]

        # 逐条按日期范围 + 通道/模型/客户端白名单过滤（内存 recent 分支也走这里）
        if start or end or providers or models or clients or accounts or only_error:
            rows = [r for r in rows if log_matches(
                r, start=start, end=end, providers=providers, models=models,
                clients=clients, accounts=accounts, only_error=only_error)]

        upstream = [r for r in rows if not r.get("local_rejection")]
        total = len(rows)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        lo = (page - 1) * page_size
        return {
            "rows": rows[lo:lo + page_size],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": pages,
            "clients": client_list,
            "accounts": account_list,
            "from_disk": self.log_path is not None,
            # 筛选后**全量**积分合计（不是当前页的）。放在这里而不是单独接口，
            # 是因为它必须与 rows 用**同一批过滤后的行**算——两处各算一次，
            # 一旦筛选口径漂移，用户会看到「列表和合计对不上」这种最难查的错。
            #
            # 为什么不在前端累加：本接口是服务端分页，前端只拿到当前页 20 条，
            # 拿不到全量。真要在前端加就得把整页数据都传下去，那才是把开销
            # 摊到每次翻页上（用户明确否决的方案）。
            # ``rows``：这一批筛选后**有没有行**。前端要靠它区分两种「没有积分」：
            # 有行但上游没报消耗（该给个说明）、vs 压根没数据（按钮没意义）。
            # 只给 count 的话两种情况都是 0，前端只能猜。
            "credit_total": {**_sum_credits(upstream), "rows": len(upstream)},
        }

    # ------------------------------------------------------------------
    # 查询（积分累加按钮）
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 查询（`buddy logs` 统计视图）
    # ------------------------------------------------------------------

    def logs_scan(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        providers: Optional[list[str]] = None,
        models: Optional[list[str]] = None,
        clients: Optional[list[str]] = None,
        accounts: Optional[list[str]] = None,
        detail_limit: int = 20,
    ) -> dict[str, Any]:
        """按筛选条件扫全量日志行，给出统计 + 末尾明细。

        与 ``query_logs`` 读同一批行（共用 ``_logs_in_range`` + ``log_matches``），
        区别只在**聚合**而不分页：``query_logs`` 的 page_size 上限 200，拿它做
        「本月一共多少请求、p95 多少」既读不全也无法算分位数。

        为什么统计不在服务里做：``buddy logs`` 要能在服务没起（或挂了）时查历史
        ——那恰恰是最需要看日志的时刻。所以数据源是磁盘上的 metrics.jsonl，
        不依赖 HTTP 接口。

        分位数用**最近秩法**（``sorted[ceil(p*n)-1]``），不插值：耗时分位数的
        用途是「用户能忍到的那个阈值」，插值会算出一个实际没出现过的耗时。
        """
        rows = self._logs_in_range(start, end)
        matched: list[dict[str, Any]] = []
        for r in rows:
            if log_matches(r, start=start, end=end, providers=providers,
                           models=models, clients=clients, accounts=accounts):
                matched.append(r)

        durations = sorted(
            int(r["duration_ms"]) for r in matched
            if isinstance(r.get("duration_ms"), (int, float)))
        ttfts = sorted(
            int(r["ttft_ms"]) for r in matched
            if isinstance(r.get("ttft_ms"), (int, float)))

        def pct(sorted_vals: list[int], p: float) -> Optional[int]:
            if not sorted_vals:
                return None
            idx = max(0, -(-int(p * 100) * len(sorted_vals) // 100) - 1)
            return sorted_vals[min(idx, len(sorted_vals) - 1)]

        errors = [r for r in matched if _is_error(r)]
        prompt = sum(int(r.get("prompt_tokens") or 0) for r in matched)
        completion = sum(int(r.get("completion_tokens") or 0) for r in matched)
        cached = sum(int(r.get("cached_tokens") or 0) for r in matched)

        def providers_for(account: str) -> set[str]:
            """同一个账号 id 出现在哪些通道下。

            failover 会在通道之间挑号，而各家生成账号 id 的方式不同（UUID、
            邮箱、``acct-xxx``），不同通道撞上同一个字符串并不代表是同一个
            账号——展示时必须带通道，否则「哪个号在报错」会被合并成一行。
            """
            return {(r.get("provider") or "") for r in matched
                    if (r.get("account") or "(unknown)") == account}

        def group(key: str, top: Optional[int] = None) -> list[dict[str, Any]]:
            """按某字段计数 + 错误数 + 耗时合计，按请求数降序。

            没有 ``group()`` 之前每个维度都手写一遍循环，加一个维度就要复制
            十行；统一成一个生成器后，第 5 个维度（天）也只是多传个取键函数。
            """
            buckets: dict[str, dict[str, Any]] = {}
            for r in matched:
                name = r.get(key) or "(unknown)"
                b = buckets.setdefault(name, {"name": name, "count": 0,
                                             "errors": 0, "duration_ms_sum": 0})
                b["count"] += 1
                if _is_error(r):
                    b["errors"] += 1
                if isinstance(r.get("duration_ms"), (int, float)):
                    b["duration_ms_sum"] += int(r["duration_ms"])
            out = sorted(buckets.values(), key=lambda b: (-b["count"], b["name"]))
            for b in out:
                b["avg_ms"] = round(b["duration_ms_sum"] / b["count"]) if b["count"] else 0
            return out[:top] if top else out

        status_family: dict[str, int] = {}
        for r in matched:
            code = int(r.get("status") or 0)
            fam = f"{code // 100}xx" if code else "unknown"
            status_family[fam] = status_family.get(fam, 0) + 1

        by_day: dict[str, dict[str, Any]] = {}
        for r in matched:
            ts = r.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            d = _date_str(float(ts))
            b = by_day.setdefault(d, {"date": d, "count": 0, "errors": 0,
                                      "duration_ms_sum": 0})
            b["count"] += 1
            if _is_error(r):
                b["errors"] += 1
            if isinstance(r.get("duration_ms"), (int, float)):
                b["duration_ms_sum"] += int(r["duration_ms"])

        total = len(matched)
        return {
            "total": total,
            "errors": len(errors),
            "success_rate": round((total - len(errors)) / total, 4) if total else None,
            "duration_ms": {
                "avg": round(sum(durations) / len(durations)) if durations else None,
                "p50": pct(durations, 0.50),
                "p90": pct(durations, 0.90),
                "p95": pct(durations, 0.95),
                "p99": pct(durations, 0.99),
                "max": durations[-1] if durations else None,
            },
            "ttft_ms": {
                "avg": round(sum(ttfts) / len(ttfts)) if ttfts else None,
                "p50": pct(ttfts, 0.50),
                "p95": pct(ttfts, 0.95),
            },
            "tokens": {
                "prompt": prompt,
                "completion": completion,
                "cached": cached,
                # 缓存命中率用 cached / prompt。prompt 是含缓存的 OpenAI 口径
                # （见 normalize_usage），所以这个比值就是「这次输入里多少是
                # 命中缓存不花钱的」，与上游计费口径一致。
                "cache_hit_rate": round(cached / prompt, 4) if prompt else None,
            },
            "credit": _sum_credits(matched),
            "by_provider": group("provider"),
            "by_model": group("model", top=10),
            "by_client": group("client"),
            # 按账号分组时把「同一个 id 出现在哪些通道」一起带上：渲染侧要据此
            # 判断列怎么摆（见 cli/logs._account_table）。这里不截断 id：`--json`
            # 输出的就是这份数据，截了脚本就没法拿它当 key；宽度是展示问题，
            # 归渲染层管。
            "by_account": [{**g, "providers": sorted(providers_for(g["name"]))}
                           for g in group("account")],
            "by_status": [{"name": k, "count": v}
                          for k, v in sorted(status_family.items())],
            "by_day": [by_day[d] for d in sorted(by_day)],
            "rows": matched[:max(0, detail_limit)],
            "filters": {
                "start": start, "end": end,
                "providers": providers or [], "models": models or [],
                "clients": clients or [], "accounts": accounts or [],
            },
            "from_disk": self.log_path is not None,
        }

    # ------------------------------------------------------------------
    # 查询（发送追踪详情弹窗）：同通道/模型/客户端的耗时趋势点
    # ------------------------------------------------------------------

    def trace_series(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        providers: Optional[list[str]] = None,
        models: Optional[list[str]] = None,
        clients: Optional[list[str]] = None,
        *,
        max_points: int = 12000,
    ) -> dict[str, Any]:
        """返回落在筛选条件下的 TTFT / 总耗时时间序列（ts 升序）。

        数据源与 ``logs_scan`` 共用 ``_logs_in_range`` + ``log_matches``：
        「发送追踪详情」里看到的曲线必须和日志表是同一批行，否则筛选口径
        一漂移，用户就会看到弹窗里的点比列表少。默认排除 local_rejection
        （本地拒绝没有真实上游耗时，混进曲线会把 p50 拉平）。

        每个采样点尽量保留原样，不按秒/分钟聚合：一条请求一个点，TTFT 缺失
        时前端把线断开（``ttft_ms: null``），而不是拿 0 顶替。超过
        ``max_points`` 才按时间等分桶，每桶保留耗时与 TTFT 的极值点——抽稀
        只允许丢冗余中间点，长尾极值不能丢，否则用户点开曲线看到的「最慢
        那一次」会凭空消失。
        """
        rows = self._logs_in_range(start, end)
        matched: list[dict[str, Any]] = []
        for r in rows:
            if not isinstance(r.get("ts"), (int, float)):
                continue
            if not log_matches(r, start=start, end=end, providers=providers,
                               models=models, clients=clients):
                continue
            matched.append(r)
        matched.sort(key=lambda r: r["ts"])

        def metric(v: Any) -> Optional[int]:
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        points: list[dict[str, Any]] = []
        for r in matched:
            ttft = metric(r.get("ttft_ms"))
            dur = metric(r.get("duration_ms"))
            if ttft is None and dur is None:
                continue
            points.append({"ts": r["ts"], "ttft_ms": ttft, "duration_ms": dur})

        total = len(points)
        drawn = total
        downsampled = False
        if total > max(1, int(max_points or 0)):
            buckets = max(1, int(max_points) // 4)
            t0 = points[0]["ts"]
            t1 = points[-1]["ts"]
            span = (t1 - t0) or 1.0
            # 首尾点固定保留：桶内极值可能恰好落在中间，丢掉端点会让 x 轴
            # 两端的时间悄悄收缩，看起来像那段时间没有请求。
            keep: set[int] = {0, len(points) - 1}
            bucket_rows: list[list[int]] = [[] for _ in range(buckets)]
            for i, p in enumerate(points):
                bi = min(buckets - 1, int((p["ts"] - t0) / span * buckets))
                bucket_rows[bi].append(i)
            for idxs in bucket_rows:
                if not idxs:
                    continue
                dims = ("duration_ms", "ttft_ms")
                for key in dims:
                    vals = [(points[i][key], i) for i in idxs
                            if points[i][key] is not None]
                    if not vals:
                        continue
                    keep.add(min(vals)[1])
                    keep.add(max(vals)[1])
            points = [points[i] for i in sorted(keep)]
            drawn = len(points)
            downsampled = True
        return {
            "points": points,
            "total": total,
            "drawn": drawn,
            "downsampled": downsampled,
            "ttft_count": sum(1 for p in points if p["ttft_ms"] is not None),
            "duration_count": sum(1 for p in points if p["duration_ms"] is not None),
        }

    # ------------------------------------------------------------------
    # 查询（请求日志页头部饼图）：按日期范围聚合各模型请求次数
    # ------------------------------------------------------------------

    def model_distribution(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        limit: int = 12,
        providers: Optional[list[str]] = None,
        models: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """按日期范围（YYYY-MM-DD，含端点）汇总**各模型**的请求次数。

        口径：扇区按模型名（同模型名跳通道合并），每行附 ``providers`` 供悬浮框
        展开各通道明细。providers/models 与 :meth:`query_logs` 同语义（非空时
        按白名单过滤、组内 OR），前端用它让饼图跟着日志表的筛选一起收缩。

        只读内存里的 ``_model_counts``（构造时已从 30 天内的归档 + 当前文件
        重建）：**不扫磁盘**，所以 30 秒轮询时开销与 /ui/api/stats 同量级。
        仍可能不全的情形：归档文件超过 KEEP_DAYS/被手动删除，或窗口起点早于
        计数表下沿（此时 ``partial=True``，前端在副标题标「≈」）。

        limit：返回前 limit 大的模型（按次数降序），其余并入 ``other``
        （前端画成一块灰色扇区，tooltip 里看明细次数），避免扇区多到无法辨认。
        """
        limit = max(1, int(limit or 12))
        with self._lock:
            # 先按「裸模型名」归并（用户问的是「各**模型**占比」，同一个
            # glm-5.3-flash 在 codebuddy/trae/zcode 各占一行会把饼图切成
            # 四个同名扇区，读不出「这个模型到底用了多少」）；同时保留
            # 按通道的明细（providers）供 tooltip 展开。
            per: dict[str, dict[str, Any]] = {}
            for (date, provider, model), (count, errors) in self._model_counts.items():
                if (start and date < start) or (end and date > end):
                    continue
                if providers and provider not in providers:
                    continue
                if models and model not in models:
                    continue
                row = per.get(model)
                if row is None:
                    row = per[model] = {"model": model, "count": 0, "errors": 0,
                                        "providers": {}}
                row["count"] += count
                row["errors"] += errors
                slot = row["providers"].get(provider)
                if slot is None:
                    slot = row["providers"][provider] = [0, 0]
                slot[0] += count
                slot[1] += errors

        rows = list(per.values())
        for row in rows:
            row["providers"] = [
                {"provider": p, "count": c, "errors": e}
                for p, (c, e) in sorted(row["providers"].items(),
                                        key=lambda kv: (-kv[1][0], kv[0]))
            ]
            # 主通道：次数最多的那个（图例上显示成小角标）
            row["provider"] = row["providers"][0]["provider"] if row["providers"] else ""
        rows.sort(key=lambda r: (-r["count"], r["model"]))
        total = sum(r["count"] for r in rows)
        total_errors = sum(r["errors"] for r in rows)

        # 计数表下沿：比这个日期更早的窗口天数根本没扫过，次数会缺——
        # 前端在副标题标「≈」提醒对不上日志表的「共 N 条」。
        # 无数据 / 无落盘（内存模式）时没有「缺」可言，不标。
        partial = bool(self._mix_floor and start and start < self._mix_floor)

        top = rows[:limit]
        rest = rows[limit:]
        other = None
        if rest:
            other = {
                "count": sum(r["count"] for r in rest),
                "errors": sum(r["errors"] for r in rest),
                "models": [{"provider": r["provider"], "model": r["model"],
                            "count": r["count"]} for r in rest],
            }
        return {
            "start": start,
            "end": end,
            "total": total,
            "errors": total_errors,
            "models": top,
            "other": other,
            "models_total": len(rows),
            "partial": partial,
        }

    # ------------------------------------------------------------------
    # 查询（/ui/api/stats）

    def snapshot(self, days: int = 30) -> dict[str, Any]:
        """返回按模型聚合 + 按天序列 + 逐天×逐模型明细 + 最近请求明细。"""
        now = time.time()
        with self._lock:
            daily = {k: dict(v) for k, v in self._daily.items()}
            recent = list(self._recent)

        # ---- 按模型聚合（全部保留窗口内） ----
        # 注意：桶已按账号拆开，这里**必须**再合回 (provider, model)。耗时/Top10/
        # 饼图的既有口径都是「这个模型」，多账号拆开会让同一个模型在表里出现
        # 多行、请求数凭空变少。
        per_model: dict[tuple[str, str], dict[str, Any]] = {}
        for (date, provider, model, _account), b in daily.items():
            agg = per_model.setdefault(
                (provider, model),
                {
                    "provider": provider,
                    "model": model,
                    "count": 0,
                    "errors": 0,
                    "duration_ms_sum": 0,
                    "duration_ms_max": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "last_ts": 0.0,
                },
            )
            agg["count"] += b["count"]
            agg["errors"] += b["errors"]
            agg["duration_ms_sum"] += b["duration_ms_sum"]
            agg["duration_ms_max"] = max(agg["duration_ms_max"], b["duration_ms_max"])
            agg["prompt_tokens"] += b["prompt_tokens"]
            agg["completion_tokens"] += b["completion_tokens"]
            agg["last_ts"] = max(agg["last_ts"], b["last_ts"])
        # 近 N 次耗时：随本次 snapshot 一起快照，供模型页「平均耗时」列用
        with self._lock:
            recent_ms = {k: list(v) for k, v in self._recent_ms.items()}
            # 前缀复用率同样只能从 recent 取：它出生在 record() 的锁内，
            # 没进 _daily 桶（按天的均值对这个指标没意义——首请求没有分母，
            # 把 None 当 0 混进平均值会系统性地压低命中率）。
            reuse_recent = [
                (rec.get("provider") or "codebuddy",
                 rec.get("model") or "(unknown)",
                 rec["prefix_reuse"])
                for rec in self._recent
                if isinstance(rec.get("prefix_reuse"), (int, float))
            ]
        # (provider, model) -> 前缀复用率中位数 / 样本数。
        #
        # 用**中位数**不用均值：复用率的分布是双峰的（1.0 与 0.0 各占一堆），
        # 均值会给出「0.5」这种实际不存在的情况，读起来像「缓存半效」。
        # 中位数则稳定落在其中一峰上，正好回答「这个模型换号后缓存还在不在」。
        reuse_by_model: dict[tuple[str, str], tuple[float, int]] = {}
        buckets: dict[tuple[str, str], list[float]] = {}
        for provider, model, value in reuse_recent:
            buckets.setdefault((provider, model), []).append(float(value))
        for key, vals in buckets.items():
            vals.sort()
            n = len(vals)
            mid = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
            reuse_by_model[key] = (round(mid, 4), n)

        models = []
        for agg in per_model.values():
            count = agg["count"]
            agg["avg_ms"] = round(agg.pop("duration_ms_sum") / count) if count else 0
            ring = recent_ms.get((agg["provider"], agg["model"]))
            agg["recent_count"] = len(ring) if ring else 0
            if ring:
                # 「近三次」保留明细分值，前端的 tooltip 能逐条显示
                agg["recent_ms"] = ring
                agg["recent_avg_ms"] = round(sum(ring) / len(ring))
            else:
                # 空环时留 None：前端按 recent_count 判「没有近几次样本」显示 —，
                # 不能悄悄退回 14 天均值——那正是用户嫌「跟近期差太大」的数值。
                agg["recent_avg_ms"] = None
            got = reuse_by_model.get((agg["provider"], agg["model"]))
            agg["prefix_reuse_median"] = got[0] if got else None
            agg["prefix_reuse_samples"] = got[1] if got else 0
            models.append(agg)
        models.sort(key=lambda m: -m["count"])

        # ---- 按天序列（零填充，图表连续）+ 逐天×逐模型明细 ----
        # model_daily 直接导出 self._daily 桶（前端按所选日期范围重算耗时/Top10）；
        # 只保留落在近 days 天窗口内的桶，与 day_list 同口径。
        day_list = []
        for offset in range(days - 1, -1, -1):
            day_start = now - offset * 86400
            date = _date_str(day_start)
            day_list.append({"date": date, "total": 0, "errors": 0,
                             "duration_ms_sum": 0, "by_provider": {}})
        by_date = {d["date"]: d for d in day_list}
        model_daily = []
        for (date, provider, model, account), b in daily.items():
            d = by_date.get(date)
            if d is None:
                continue
            d["total"] += b["count"]
            d["errors"] += b["errors"]
            d["duration_ms_sum"] += b["duration_ms_sum"]
            d["by_provider"][provider] = d["by_provider"].get(provider, 0) + b["count"]
            model_daily.append({
                "date": date,
                "provider": provider,
                "model": model,
                # 账号维度只服务于积分图（「展开看不同账号花了多少」）；
                # 空字符串表示这一行不归属任何已知账号（老数据/无账号通道）。
                "account": account,
                "count": b["count"],
                "errors": b["errors"],
                "duration_ms_sum": b["duration_ms_sum"],
                "duration_ms_max": b["duration_ms_max"],
                "prompt_tokens": b["prompt_tokens"],
                "completion_tokens": b["completion_tokens"],
                "credit_sum": b.get("credit_sum", 0.0),
                "credit_est_sum": b.get("credit_est_sum", 0.0),
                "last_ts": b["last_ts"],
            })

        # ---- 24h 汇总 + 最近请求 ----
        # 口径限制：24h 汇总基于 recent deque（上限 MAX_RECENT 条）。24h 内请求
        # 超过上限时会少算——「最近请求」表格同样只基于这 MAX_RECENT 条。对单机自用
        # 够用；如需精确按小时分桶，需要额外状态，暂不做。
        total_24h = errors_24h = 0
        dur_sum_24h = 0
        for rec in recent:
            if rec.get("ts", 0) >= now - 86400:
                total_24h += 1
                dur_sum_24h += rec.get("duration_ms", 0)
                if _is_error(rec):
                    errors_24h += 1

        return {
            "models": models,
            "daily": day_list,
            "model_daily": model_daily,
            "recent": list(reversed(recent)),
            "summary": {
                "total_24h": total_24h,
                "errors_24h": errors_24h,
                "avg_ms_24h": round(dur_sum_24h / total_24h) if total_24h else 0,
            },
        }
