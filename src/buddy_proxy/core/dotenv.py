"""仓库 .env 的轻量解析器。

启动入口需要把 .env 注入 ``os.environ``；doctor / 诊断模块又必须在不导入
FastAPI 服务链的情况下只读比对 .env 与当前环境。把解析器放在 core 而不是
``__main__`` 里，是为了让两条链路使用同一套多行 JSON 词法，避免诊断看到的
账号集合和服务实际加载的集合不一致。
"""

from __future__ import annotations

import pathlib


def parse_dotenv_text(text: str) -> list[tuple[str, str]]:
    """解析 .env 文本，返回保留重复键顺序的 ``(key, value)`` 列表。

    值以 ``[`` / ``{`` 开头时连续收集后续行，直到 JSON 括号深度回到 0。
    深度扫描会跳过双引号字符串内部，因此 bearer/token 里出现的括号不会误截断。
    """
    pairs: list[tuple[str, str]] = []
    pending_key: str | None = None
    pending_value: list[str] = []
    openers, closers = "[{", "]}"
    depth = 0
    in_string = False  # 是否处于 JSON 双引号字符串内（跨行保持）
    escaped = False  # 上一个字符是否为字符串内的反斜杠转义

    def scan_depth(line: str, current_depth: int) -> int:
        """按 JSON 词法累计括号深度：只数字符串外的 []{}，忽略串内括号。"""
        nonlocal in_string, escaped
        for ch in line:
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch in openers:
                current_depth += 1
            elif ch in closers:
                current_depth -= 1
        return current_depth

    def flush() -> None:
        nonlocal pending_key, pending_value, depth, in_string, escaped
        if pending_key is not None:
            pairs.append((pending_key, "\n".join(pending_value)))
        pending_key, pending_value, depth = None, [], 0
        in_string, escaped = False, False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if pending_key is not None:
            # 续行原样收集（串内可能含 #，不能按注释跳过）；深度按词法累计。
            pending_value.append(line)
            depth = scan_depth(line, depth)
            if depth <= 0 and not in_string:
                flush()
            continue
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value and value[0] in openers:
            pending_key, pending_value = key, [value]
            depth = scan_depth(value, 0)
            if depth <= 0 and not in_string:
                flush()
            continue
        if key:
            pairs.append((key, value))
    flush()
    return pairs


def read_dotenv_pairs(path: str | pathlib.Path) -> list[tuple[str, str]]:
    """读取并解析 .env；文件不存在时返回空列表。"""
    env_path = pathlib.Path(path)
    if not env_path.exists():
        return []
    return parse_dotenv_text(env_path.read_text("utf-8"))
