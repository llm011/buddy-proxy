"""仅对严格预检做进程内校准；调用方负责筛掉截断、失败和非实测用量。"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import count
from math import ceil, log
from threading import Lock
from typing import Any

_MAX_GROUPS = 512
_MIN_SAMPLES = 30
_SHADOW = 10
_generations = count(1)
_lock = Lock()


@dataclass
class _Group:
    generation: int = field(default_factory=lambda: next(_generations))
    ratios: deque[Fraction] = field(default_factory=lambda: deque(maxlen=100))
    factor: Fraction = Fraction(1)
    validated: int = 0

    @property
    def phase(self) -> str:
        if len(self.ratios) < _MIN_SAMPLES:
            return "cold"
        return "shadow" if self.validated < _SHADOW else "active"

    def candidate(self) -> Fraction:
        # nearest-rank P95；精确分数避免 ceil 在整数预算边界多算一个 token。
        p95 = sorted(self.ratios)[ceil(len(self.ratios) * 0.95) - 1]
        return min(Fraction(3, 2), max(Fraction(9, 10), p95 * Fraction(11, 10)))


_groups: OrderedDict[tuple[str, str, str, int], _Group] = OrderedDict()


def _key(check: dict[str, Any]):
    raw = check.get("raw_tokens")
    ids = (check.get("provider"), check.get("model"), check.get("protocol"))
    if type(raw) is not int or raw <= 0 or not all(
        isinstance(s, str) and 0 < len(s) <= 512 and s.strip() for s in ids
    ):
        return None
    # 等比桶保证同组最大输入量不超过最小输入量的 1.25 倍。
    return (*ids, int(log(raw, 1.25)))


def snapshot(check: dict[str, Any]) -> dict[str, Any]:
    raw = check["raw_tokens"]
    check.update(samples=0, phase="cold", factor=1.0, estimated_tokens=raw)
    key = _key(check)
    if key is None:
        return check
    with _lock:
        if key not in _groups:
            if len(_groups) >= _MAX_GROUPS:
                _groups.popitem(last=False)
            _groups[key] = _Group()
        _groups.move_to_end(key)
        group = _groups[key]
        check.update(generation=group.generation, samples=len(group.ratios), phase=group.phase,
                     factor=float(group.factor), shadow_samples=group.validated)
        if group.phase == "shadow":
            check["shadow_tokens"] = ceil(raw * group.factor)
        elif group.phase == "active":
            check["estimated_tokens"] = ceil(raw * group.factor)
    return check


def reset_calibration(check: dict[str, Any]) -> None:
    """明确超窗时废弃本组，避免在途响应重新激活旧系数。"""
    with _lock:
        _groups.pop(_key(check), None)


def clear() -> None:
    with _lock:
        _groups.clear()


def observe(check: dict[str, Any], actual_tokens: int) -> None:
    """每次成功派发只传一次含缓存的真实 prompt_tokens。"""
    if type(actual_tokens) is not int or not 0 < actual_tokens < 2**63:
        return
    key = _key(check)
    with _lock:
        group = _groups.get(key)
        if group is None or group.generation != check.get("generation"):
            return
        phase = check["phase"]
        if phase != "cold" and actual_tokens > check.get("shadow_tokens", check["estimated_tokens"]):
            del _groups[key]
            return
        group.ratios.append(Fraction(actual_tokens, check["raw_tokens"]))
        if len(group.ratios) == _MIN_SAMPLES:
            group.factor = group.candidate()
        elif group.phase == "shadow":
            # 冻结待验证系数；并发的冷启动回包不能充当随后十次验证。
            if phase == "shadow" and check["factor"] == float(group.factor):
                group.validated += 1
        elif group.phase == "active":
            candidate = group.candidate()
            if candidate < group.factor:
                group.validated = 0  # 滚动窗口给出更低系数，也要重新验证。
            group.factor = candidate
