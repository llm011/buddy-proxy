#!/usr/bin/env bash
# proxy.sh - manage the buddy-proxy (buddy_proxy) FastAPI server
#
# Usage:
#   ./proxy.sh start    [-p PORT] [-H HOST]     # 后台启动 (默认 127.0.0.1:8787，仅本机可访问)
#   ./proxy.sh stop     [-p PORT] [-H HOST]     # 停止（非默认端口/host 需带同样参数）
#   ./proxy.sh restart  [-p PORT] [-H HOST]     # 重启
#   ./proxy.sh status                            # 查看状态
#   ./proxy.sh logs                              # 跟踪日志
#   ./proxy.sh ui                                # 确保在跑并打开管理页 http://127.0.0.1:8787/ui
#   ./proxy.sh login    [provider] [--no-browser] [--region cn|global] # 登录上游账号（默认 codebuddy；
#                                                # provider: codebuddy(=workbuddy, =codebuddyintl 海外)/trae(=traeintl 海外)/zcode/glm/ark/deepseek/minimax/doubao/doubaowork/dumate/comate/qwenpc/mimo/qoder(=qoderintl 海外)/gemini/antigravity/kimi/raccoon/codex/copilot/yuntoken/kiro/loomy/inkstone）
#                                                # --region 仅 trae/qoder/codebuddy 生效（两区账号不通用；交互终端不给会问一句）
#                                                # 登录成功后若网关在运行，需 restart 生效
#
# 支持环境变量（start 命令生效）：
#   PROXY_PORT, PROXY_HOST, PROXY_EXTRA_ARGS (附加传给 python -m buddy_proxy)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 日志/状态目录：统一放项目根 logs/（应用层 logger 按天滚动）
LOG_DIR="$SCRIPT_DIR/logs"
mkdir -p "$LOG_DIR"

# 默认配置
# HOST 默认 127.0.0.1：只监听回环，本机可用、局域网访问不到。
# `/v1/*` 模型代理端点**本身没有鉴权**，一旦绑 0.0.0.0，同网段任何人都能
# 白嫖你的订阅额度（用户 2026-11-23 实报「局域网可访问，不太安全」）。
# 确需 LAN 访问时显式指定：./proxy.sh start -H 0.0.0.0（自负风险，建议加
# 防火墙/反向代理鉴权）。
PROXY_HOST="${PROXY_HOST:-127.0.0.1}"
PROXY_PORT="${PROXY_PORT:-8787}"
# 默认启用 ZCode（glm-* 编码通道，必须最先注册以免被 trae 截走）+ Trae
# + 豆包（CDP 直连）+ MiMo（小米桌面登录态）+ Qoder（千问/GLM/Kimi 等）+
# Antigravity（Google 免费额度，Gemini 3.x / Claude / GPT-OSS）；
# 可用 PROXY_EXTRA_ARGS 覆盖，或命令行追加参数（如 --default-provider trae）。
#
# 兜底通道用 codebuddy：它是唯一恒在的通道（无需任何 flag 注册），不会因为
# 某个 flag 被拿掉就失效。早先这里写的是 trae——但 settings.json 的
# ``default_provider`` 会覆盖本参数（见 __main__.py「管理页设置优先于 CLI」）。
# 这一行必须与 ``buddy`` 的 EXTRA_ARGS **整串**相同：tests/test_login_cli.py
# 逐字比对，加通道 flag 只改一边 CI 就红。
EXTRA_ARGS="${PROXY_EXTRA_ARGS:---desensitize --trae --doubao --doubaowork --dumate --comate --joycode --zcode --glm --ark --deepseek --minimax --minimax-code --aistudio --yuntoken --zcode-start --mimo --qoder --antigravity --agy-safe --kimi --raccoon --codex --copilot --kiro --qwenpc --loomy --inkstone --codearts --default-provider codebuddy}"

# 优先使用项目自带 .venv（uv 已装好依赖），否则退回系统 python
if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
elif command -v uv >/dev/null 2>&1; then
    PYTHON_BIN="uv run python"
else
    PYTHON_BIN="python3"
fi

# 跨 worktree 的全局状态目录：按端口隔离（~/.buddy-proxy/instances/<port>/）。
# 原先把 PID_FILE 放各自仓库 logs/ 下，worktree A 的 restart 读的是自己那份
# （可能过期）的 pid，再靠全机 pattern_kill 把正式 8787 无差别 kill -9——这是
# 2026-12-27 晚「一晚十几次莫名重启、进程只活 6~30s」的根因。现在 pid/锁/
# supervisor 控制 socket 全部放这个共享目录，可由 BUDDY_PROXY_STATE_DIR 覆盖
# （测试用 tmp_path 隔离，绝不碰真实状态）。
STATE_ROOT="${BUDDY_PROXY_STATE_DIR:-$HOME/.buddy-proxy}"
INSTANCE_DIR="$STATE_ROOT/instances/$PROXY_PORT"
mkdir -p "$INSTANCE_DIR" 2>/dev/null || true

# 共享 pid 文件（supervisor 或 legacy worker 的 pid；由 gatewayctl 写入）
GLOBAL_PID_FILE="$INSTANCE_DIR/proxy.pid"

# 状态/日志文件（均在 logs/ 下）
PID_FILE="$LOG_DIR/proxy.pid"
LOG_FILE="$LOG_DIR/proxy.sh.log"

# 带时间戳：2026-12-26 排查「莫名重启」时 proxy.sh.log 全是无时间戳的行，
# 只能靠上下文的请求日志反推重启时刻——以后 `proxy.sh start/restart/stop`
# 每一条都能直接对时间线。
log() { printf '[proxy.sh] %s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

read_pid() {
    if [[ -f "$PID_FILE" ]]; then
        cat "$PID_FILE"
    else
        echo ""
    fi
}

is_running() {
    local pid="$1"
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

# 端口实况是唯一事实：pid 文件可能指向已死/僵死/被复用的进程
find_port_pid() {
    lsof -ti tcp:"$PROXY_PORT" -sTCP:LISTEN 2>/dev/null | head -1
}

# 防 PID 复用误判：确认该 pid 确实是我们的 buddy_proxy 服务进程。
# 必须带「-m buddy_proxy」：start_detached 的 watcher 是 `python -c '<脚本>'`，
# 它的 cmdline 里也有 buddy_proxy（脚本文本 + 以前拼在 argv 里的参数）——
# 只按「含 buddy_proxy」匹配会把 watcher 也认成服务进程，进而被 kill，
# watcher 一死就没人补记 launcher_exit（SIGKILL 时服务自己写不了日志）。
is_proxy_cmd() {
    ps -o command= -p "$1" 2>/dev/null | grep -Eq '(^|[[:space:]])-m[[:space:]]+buddy_proxy([[:space:]]|$)'
}

# 「该 pid 还活着且仍是我们这个服务进程」：stop 等待循环里防 PID 复用时
# 把「已死但 pid 被别的进程复用」误当成还没退，白等 45s。
is_proxy_alive() {
    local p="$1"
    is_running "$p" && is_proxy_cmd "$p"
}

# 兜底清理：只杀真正的 buddy_proxy 服务进程（python … -m buddy_proxy --host H --port P）。
#
# 绝不能用 `pkill -9 -f "buddy_proxy --host H --port P"`：watcher 的 cmdline 里也带
# 这个子串，pkill 会把服务进程和 watcher 一起 SIGKILL → watcher 来不及写
# launcher_exit，下次再「莫名挂掉」就查不到是被谁杀的（2026-12-27 实测踩过）。
# 而且调用方若用 `sh -c '... pkill -f "buddy_proxy --host ..."'`，它自己的 cmdline
# 也带这个 pattern，pkill 有可能把调用方自己带走。
#
# 改为：遍历所有进程，逐个核对 ps cmdline —— 必须是「python 可执行文件 + -m buddy_proxy」
# （不是 `python -c` 的 watcher），并排除本 shell 自身；命中才 kill -9 单个 pid。
pattern_kill() {
    local self_pid="$$" line pid cmd ps_out
    # 进程替换 < <(...) 在 POSIX sh（macOS 的 sh 是 bash 3.2 --posix，proxy.sh 被
    # `sh proxy.sh` 调用）里是语法错误——用命令替换取快照再逐个过。
    ps_out="$(ps -eo pid=,command= 2>/dev/null || true)"
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        pid="${line%% *}"
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        [[ "$pid" == "$self_pid" ]] && continue
        cmd="${line#* }"
        # 只认 `-m buddy_proxy`，且 host/port 与本实例一致（不误伤其它端口实例）
        [[ "$cmd" =~ (^|[[:space:]])-m[[:space:]]+buddy_proxy([[:space:]]|$) ]] || continue
        [[ "$cmd" == *"--host $PROXY_HOST --port $PROXY_PORT"* ]] || continue
        # 拒掉 `python -c` 的 watcher/wrapper（其 cmdline 里没有 -m buddy_proxy 时已被上面筛掉，
        # 这里再兜一道：-c 出现在 -m 之前的不算服务进程）
        [[ "$cmd" =~ python[^[:space:]]*[[:space:]]+-c[[:space:]] ]] && continue
        kill -9 "$pid" 2>/dev/null || true
    done <<< "$ps_out"
    return 0
}

# 以后台独立会话启动命令，并把「真正在跑的那个进程」的 pid 写到 stdout。
#
# 为什么不能直接 `nohup ... &`：那样起的进程仍在调用方 shell 的进程组/会话里。
# 调用方 shell 被整体收掉（终端关闭、IDE/Orca 回收会话、进程组收到 SIGTERM）时，
# 内核会把 SIGTERM 送给整个进程组——buddy_proxy 随即走 uvicorn 优雅关闭，
# 等 30s 排空在飞请求后 `Cancel running task(s), timeout graceful shutdown
# exceeded` 退出，用户看到的就是「服务莫名挂掉」。
#
# 做法：fork 出子进程 → setsid()（pgid==pid、sid==pid，脱离调用方进程组/会话）
# → execvp 换成目标命令。fork 出来的那个进程最后 exec 成 buddy_proxy 本身，
# 所以拿到的 pid 就是真正的服务进程，不是 wrapper。macOS 没有 util-linux 的
# setsid 命令，os.setsid 两边都能用（util-linux 的 setsid 要么 fork 要么
# setsid 后 exec，同效）。命令参数原样走 argv，不经过 shell 拼串。
#
# pid 的传递：父进程把 pid 写进一个临时文件再退出，调用方读文件拿 pid。
# 不要试图从 stdout / 命令替换里拿——后台任务和替换端共用同一个管道，
# 子进程 fork 出来之后还握着它，父 bash `wait` 等到的是「服务自己退出」。
start_detached() {
    # $PYTHON_BIN 可能是 "uv run python" 这种带空格的串（脚本顶部的 uv 分支）：
    # 按词拆成数组再拼 -c，uv-only 环境也能走到真正的 python（"${arr[@]}" 见下）。
    local -a py_cmd=()
    local venv_py="$SCRIPT_DIR/.venv/bin/python"
    if [[ -x "$venv_py" ]]; then
        py_cmd=("$venv_py")
    else
        # shellcheck disable=SC2206  # 这两个分支本来就是要按空格拆的命令串
        py_cmd=($PYTHON_BIN)
    fi
    # 服务本身的 stdout/stderr 进日志；pid 走临时文件回传。
    local pid_file
    pid_file="$(mktemp "${TMPDIR:-/tmp}/buddy-proxy-pid.XXXXXX")" || return 1
    # 把子进程 argv 编成 base64 走环境变量，**不**拼在 watcher 的 argv 末尾。
    # 否则 watcher 的 cmdline 里会出现 `buddy_proxy --host 127.0.0.1 --port 8787`
    # 连续子串，`pkill -f "buddy_proxy --host ..."` 会把 watcher 一起杀掉
    # （watcher 一死就没人写 launcher_exit，SIGKILL 无从查证）。
    local cmd_b64
    cmd_b64="$(printf '%s\0' "$@" | base64 | tr -d '\n')" || return 1
    # PYTHONPATH 保留调用方已有的值（测试/虚拟环境可能已把 src 挂进来），
    # 只在前面补上本仓库的 src。
    PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$SCRIPT_DIR/src" \
        BUDDY_DETACH_CMD_B64="$cmd_b64" \
        "${py_cmd[@]}" -c '
import base64, os, sys
pid_file = sys.argv[1]
raw = base64.b64decode(os.environ.pop("BUDDY_DETACH_CMD_B64", ""))
cmd = [a.decode() for a in raw.split(b"\0") if a]
pid = os.fork()
if pid == 0:
    try:
        os.setsid()
    except OSError as exc:
        # 理论上不会失败（子进程不是进程组长），真失败了就喊出来——否则
        # 服务留在调用方进程组里，修复悄悄失效谁都不知道。
        sys.stderr.write(f"start_detached: setsid failed: {exc}\n")
        sys.stderr.flush()
        os._exit(126)
    try:
        os.execvp(cmd[0], cmd)
    finally:
        os._exit(127)  # exec 失败：别让失败的控制流退回到父进程里
# ---- 父进程：watcher ----
# 调用方不能 wait 我们（我们要留守等子进程），所以由调用方轮询 pid 文件；
# 我们写完 pid 文件就 setsid 脱离、然后 waitpid 子进程。
with open(pid_file, "w") as fh:
    fh.write(str(pid))
    fh.flush()
os.setsid()
# 等真正的服务进程退出：SIGKILL 时它自己来不及写任何日志（-9 只有当爹的看得见），
# 于是下次「莫名挂掉」能直接从 lifecycle.jsonl 读出是被信号杀死的还是自己报错退的。
_, status = os.waitpid(pid, 0)
code = os.waitstatus_to_exitcode(status)
try:
    from buddy_proxy.core.lifecycle import record_launcher_exit
    record_launcher_exit(child_pid=pid, returncode=code)
except Exception:
    pass
os._exit(0)
' "$pid_file" < /dev/null >>"$LOG_FILE" 2>&1 9>&- &
    # 不能 wait 这个后台进程：它是留守 watcher，会一直等子进程退出。
    # 改为轮询 pid 文件（watcher 写完就 flush，最多等 5s 兜底）。
    # 实际通常 1~2 次（0.02s 粒度）就拿到；轮询间隔小而次数多，避免无谓等待。
    local _i pid=""
    for _i in $(seq 1 250); do
        pid="$(cat "$pid_file" 2>/dev/null || true)"
        [[ -n "$pid" ]] && break
        sleep 0.02
    done
    rm -f "$pid_file"
    [[ "$pid" =~ ^[0-9]+$ ]] && printf '%s\n' "$pid"
}

usage() {
    grep '^# ' "$0" | sed 's/^# //'
    exit 1
}

parse_common() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -p|--port)  PROXY_PORT="$2"; shift 2 ;;
            -H|--host)  PROXY_HOST="$2"; shift 2 ;;
            --port=*)   PROXY_PORT="${1#*=}"; shift ;;
            --host=*)   PROXY_HOST="${1#*=}"; shift ;;
            *)          EXTRA_ARGS="$EXTRA_ARGS $1"; shift ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# 生命周期控制：委托给 Python 侧（buddy_proxy.core.gatewayctl）
#
# 四层防护都在那边实现：
#   1) 常驻 supervisor 持有监听 socket，restart 走「先起新 worker、健康后优雅
#      退役旧 worker」的零停机滚动重载（不再先停后启，端口不空窗）；
#   2) worker 意外退出时 supervisor 自动拉起（指数退避）；
#   3) 端口级全局 flock 互斥 + restart 冷却，跨 worktree 不再互踩；
#   4) 彻底去掉全机 pattern_kill：只定向处理端口监听者/本实例 pid。
#
# 测试里 fake 的 python（shim）不认识 -m buddy_proxy.core.gatewayctl 时，
# `run_gatewayctl` 返回 127，调用方回落到本脚本的 legacy 实现（只给隔离
# 测试用；真实环境永远走 gatewayctl）。
# ---------------------------------------------------------------------------
run_gatewayctl() {
    PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}" \
        BUDDY_PROXY_STATE_DIR="$STATE_ROOT" \
        $PYTHON_BIN -m buddy_proxy.core.gatewayctl "$@"
}

# gatewayctl 的返回码映射：10=已运行（start 幂等成功）、20=节流、其它非 0=失败
_gatewayctl_rc_to_bool() {
    local rc="$1"
    case "$rc" in
        0|10) return 0 ;;
        *) return 1 ;;
    esac
}

# 本次管理调用是否跑在「gatewayctl 真正可用」的环境里：假 python shim
# （测试里的 .venv/bin/python，只会处理 -m buddy_proxy）不认识 gatewayctl，
# 回落 legacy bash 实现（锁由上面的 exec 段持有，测试的钩子才能观测到）。
# 结果在本 shell 进程内缓存（一次 `proxy.sh` 调用只探一次，不给每条命令多
# 加一次 python 启动开销）。
GATEWAYCTL_AVAILABLE_CACHE=""
gatewayctl_available() {
    [[ "${BUDDY_PROXY_LEGACY_MODE:-}" == "1" ]] && return 1
    if [[ -z "$GATEWAYCTL_AVAILABLE_CACHE" ]]; then
        if PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}" \
            $PYTHON_BIN -m buddy_proxy.core.gatewayctl --help >/dev/null 2>&1; then
            GATEWAYCTL_AVAILABLE_CACHE="1"
        else
            GATEWAYCTL_AVAILABLE_CACHE="0"
        fi
    fi
    [[ "$GATEWAYCTL_AVAILABLE_CACHE" == "1" ]]
}

cmd_start() {
    parse_common "$@"
    # launchd 服务（com.buddy.proxy）在管本端口时禁止 nohup 野起：nohup 实例和
    # KeepAlive 会抢同一个端口，拉起即 errno 48 死循环（2026-10-06 实测 388 次
    # spawn 全灭），最后留下「探活假成功、野实例一死就全挂」的烂摊子。统一走 buddy。
    # 显式换端口（-p）不拦：8788 这类调试实例是合法用法。
    if [[ "$PROXY_PORT" == "8787" ]] \
        && [[ -f "$HOME/Library/LaunchAgents/com.buddy.proxy.plist" ]] \
        && launchctl print "gui/$UID/com.buddy.proxy" >/dev/null 2>&1; then
        log "ERROR: ${PROXY_PORT} 已由 launchd 服务 com.buddy.proxy 管理，请用 buddy start / buddy restart"
        log "（proxy.sh 野起的 nohup 实例会和 KeepAlive 抢端口，见 buddy 里 evict_port_squatters 的注释）"
        return 1
    fi
    # 走 gatewayctl（supervisor 模式）；fake python 不认识时回落 legacy
    if gatewayctl_available; then
        local rc=0
        run_gatewayctl start --host "$PROXY_HOST" --port "$PROXY_PORT" \
            --state-dir "$STATE_ROOT" --log-dir "$LOG_DIR" -- $EXTRA_ARGS || rc=$?
        _gatewayctl_rc_to_bool "$rc"
        return $?
    fi
    cmd_start_legacy "$@"
}

# legacy 启动（无 supervisor；仅 fake-python 测试兜底与「降级」用）
cmd_start_legacy() {
    local port_pid
    port_pid="$(find_port_pid || true)"
    if [[ -n "$port_pid" ]]; then
        if is_proxy_cmd "$port_pid"; then
            log "already running (pid=$port_pid, listening on $PROXY_HOST:$PROXY_PORT)"
            return 0
        fi
        log "ERROR: port $PROXY_PORT occupied by pid=$port_pid (not buddy-proxy):"
        ps -o command= -p "$port_pid" | head -1
        return 1
    fi

    # 端口空闲但可能有「不监听的僵尸实例」或过期 pid 文件：先清理再启动
    local old
    old="$(read_pid)"
    if [[ -n "$old" ]]; then
        if is_running "$old" && is_proxy_cmd "$old"; then
            log "cleaning hung instance pid=$old (alive but not listening)"
            kill -9 "$old" 2>/dev/null || true
            sleep 1
        elif ! is_running "$old"; then
            log "removing stale pid file (pid=$old not running)"
        fi
    fi
    rm -f "$PID_FILE"

    log "starting buddy-proxy on $PROXY_HOST:$PROXY_PORT ..."
    # 走源文件 src/ 运行，避开本机 setuptools env 的 EEXIST 环境 bug（uv sync 构建可编辑安装时触发）
    local new_pid
    new_pid="$(start_detached $PYTHON_BIN -m buddy_proxy \
        --host "$PROXY_HOST" \
        --port "$PROXY_PORT" \
        --log-file "$LOG_DIR/buddy-proxy.jsonl" \
        $EXTRA_ARGS || true)"
    if [[ ! "$new_pid" =~ ^[0-9]+$ ]]; then
        log "FAILED to launch detached process, see $LOG_FILE"
        tail -n 20 "$LOG_FILE" || true
        return 1
    fi

    echo "$new_pid" > "$PID_FILE"
    # 等最多 5s 看是否存活
    for _ in 1 2 3 4 5; do
        sleep 1
        if ! is_running "$new_pid"; then
            log "FAILED to start, see $LOG_FILE"
            # 外部管理器可能已写入替代实例，失败者不能删掉别人的状态。
            [[ "$(read_pid)" != "$new_pid" ]] || rm -f "$PID_FILE"
            tail -n 20 "$LOG_FILE" || true
            return 1
        fi
    done
    log "started (pid=$new_pid), log: $LOG_FILE"
    return 0
}

cmd_stop() {
    parse_common "$@"
    if gatewayctl_available; then
        local rc=0
        run_gatewayctl stop --host "$PROXY_HOST" --port "$PROXY_PORT" \
            --state-dir "$STATE_ROOT" --log-dir "$LOG_DIR" || rc=$?
        [[ "$rc" -eq 0 ]] && return 0
        return 1
    fi
    cmd_stop_legacy
}

cmd_stop_legacy() {
    local pid
    pid="$(read_pid)"
    local port_pid
    port_pid="$(find_port_pid || true)"

    if [[ -z "$pid" ]] && [[ -z "$port_pid" ]]; then
        log "not running"
        rm -f "$PID_FILE"
        return 0
    fi

    # 双保险：pid 文件指向的进程 + 真正占着端口的进程，都停
    if [[ -n "$pid" ]] && is_running "$pid"; then
        log "stopping pid=$pid ..."
        kill "$pid" 2>/dev/null || true
    fi
    if [[ -n "$port_pid" ]] && [[ "$port_pid" != "$pid" ]]; then
        log "stopping listener pid=$port_pid ..."
        kill "$port_pid" 2>/dev/null || true
    fi

    # 等进程真正退出（最多 45s）：进程已设 timeout_graceful_shutdown=30，
    # SIGTERM 后会给 in-flight 流排空 30s 才退。旧值 10s 会在流没排完时就
    # kill -9——kimi cli 正在读的流被硬掐，报 fetch failed。45 = 30 + 余量。
    for _ in $(seq 1 45); do
        sleep 1
        if [[ -n "$pid" ]]; then
            is_proxy_alive "$pid" || { rm -f "$PID_FILE"; log "stopped"; return 0; }
        elif ! is_running "$port_pid"; then
            rm -f "$PID_FILE"
            log "stopped"
            return 0
        fi
    done

    log "force killing (pid=$pid, listener=$port_pid)（45s 内未排空，放弃 graceful）"
    [[ -n "$pid" ]] && kill -9 "$pid" 2>/dev/null
    [[ -n "$port_pid" ]] && kill -9 "$port_pid" 2>/dev/null
    rm -f "$PID_FILE"
    return 0
}

cmd_restart() {
    parse_common "$@"
    if gatewayctl_available; then
        local rc=0
        run_gatewayctl restart --host "$PROXY_HOST" --port "$PROXY_PORT" \
            --state-dir "$STATE_ROOT" --log-dir "$LOG_DIR" -- $EXTRA_ARGS || rc=$?
        case "$rc" in
            0|10) return 0 ;;
            20) log "restart throttled (cooldown)"; return 0 ;;
            *) return 1 ;;
        esac
    fi
    cmd_restart_legacy "$@"
}

cmd_restart_legacy() {
    cmd_stop_legacy || true
    sleep 1
    cmd_start_legacy "$@"
}

cmd_status() {
    if gatewayctl_available; then
        local rc=0
        run_gatewayctl status --host "$PROXY_HOST" --port "$PROXY_PORT" \
            --state-dir "$STATE_ROOT" || rc=$?
        log "shell log: $LOG_FILE"
        log "jsonl log: $LOG_DIR/buddy-proxy.jsonl"
        [[ "$rc" -eq 0 ]] && return 0
        return 1
    fi
    local pid
    pid="$(read_pid)"
    if is_running "$pid"; then
        log "running (pid=$pid, $PROXY_HOST:$PROXY_PORT)"
        log "shell log: $LOG_FILE"
        log "jsonl log: $LOG_DIR/buddy-proxy.jsonl"
        return 0
    fi
    log "not running (pid_file=${pid:-none})"
    return 1
}

cmd_logs() {
    tail -n 100 -F "$LOG_FILE"
}

cmd_ui() {
    # 确保在跑（未跑则先启动），然后用浏览器打开管理页
    if ! cmd_status >/dev/null 2>&1; then
        cmd_start || return 1
    fi
    local url="http://127.0.0.1:${PROXY_PORT}/ui"
    log "opening $url"
    # 与 buddy open_ui 同因：系统 opener 可能一直不退出，不能拖住 proxy.sh ui。
    local opener
    if command -v open >/dev/null 2>&1; then
        opener=open
    elif command -v xdg-open >/dev/null 2>&1; then
        opener=xdg-open
    else
        echo "$url"
        return 0
    fi
    "$opener" "$url" </dev/null >/dev/null 2>&1 9>&- &
    local opener_pid=$!
    local opener_timeout="${BUDDY_OPEN_UI_TIMEOUT:-10}"
    (
        for ((i = 0; i < opener_timeout; i++)); do
            kill -0 "$opener_pid" 2>/dev/null || exit 0
            sleep 1
        done
        kill "$opener_pid" 2>/dev/null || true
    ) </dev/null >/dev/null 2>&1 9>&- &
}

cmd_login() {
    local provider="codebuddy"
    local extra=()
    # provider 白名单 = python 侧入口全集（auth/login.py 的 PROVIDER_ALIASES
    # + KNOWN_PROVIDERS）：python 认的名字这里都得放行，否则用户敲别名直接被
    # shell 拦下（codebuddyintl 实测漏过）。两边加名字要一起改，
    # tests/test_login_cli.py 的白名单同步测试会盯住。
    while [[ $# -gt 0 ]]; do
        case "$1" in
            codebuddy|codebuddyintl|cb|workbuddy|trae|traeintl|zcode|glm|ark|doubao|doubaowork|dumate|comate|joycode|qwenpc|mimo|qoder|qoderintl|qodercn|qoder-cn|quoder|qodor|qder|gemini|gemini-cli|antigravity|agy-safe|kimi|raccoon|codex|deepseek|minimax|minimax-code|yuntoken|kiro|loomy|inkstone|codearts|copilot)
                # 别名（workbuddy/cb/quoder 系、intl 系）原样透传，python 侧归一
                provider="$1" ;;
            --no-browser)
                extra+=("$1") ;;
            # trae/qoder 选区（cn/global）：两种写法都透传给 python 侧
            --region)
                [[ $# -ge 2 ]] || { log "--region 缺少取值（cn/global）"; exit 2; }
                extra+=("$1" "$2"); shift ;;
            --region=*)
                extra+=("$1") ;;
            *)
                log "未知参数: $1"
                usage
                ;;
        esac
        shift
    done
    if [[ "$provider" == "codebuddy" ]]; then
        log "开始 codebuddy 登录（workbuddy 同义）..."
    elif [[ "$provider" == "inkstone" ]]; then
        # 端砚不能在这里登录：网页登录强制阿里云验证码，脚本过不去。
        # 这条命令只是读桌面端已登录的凭据做体检，措辞不能说成「登录」。
        log "检查 inkstone 凭据（端砚不走命令行登录，授权在桌面端完成）..."
    else
        log "开始 $provider 登录...（别名由登录模块归一）"
    fi
    # 登录成功与否由 python 侧返回码决定；失败时这里原样透传非零退出码
    PYTHONPATH="$SCRIPT_DIR/src" $PYTHON_BIN -m buddy_proxy.auth.login "$provider" \
        ${extra[@]+"${extra[@]}"}
}

# macOS 没有 flock 命令，借 Python 标准库持内核锁后 exec 回 shell。
# 锁文件按端口放全局状态目录（跨 worktree 串行化 start/stop/restart，
# 原来按仓库共享，多 worktree 各锁各的等于没有互斥）；路径别名打开的是
# 同一 inode（同一 worktree 两个目录别名并发调用仍串行）。
# 不删锁文件（删除会让等待者锁住旧 inode）；FD 9 随管理 shell 退出释放，
# 后台进程必须关闭它，否则服务器会永久占锁。
if [[ "${1:-}" == "--lifecycle-locked" ]]; then
    shift  # 仅供下面的 exec 重入；不是环境标记，避免子命令意外继承跳过锁。
else
    case "${1:-}" in
        start|stop|restart|ui)
            exec $PYTHON_BIN - "$INSTANCE_DIR/proxy.lock" "$SCRIPT_DIR/proxy.sh" "$@" <<'PY'
import fcntl
import os
import sys

os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.dup2(fd, 9, inheritable=True)
if fd != 9:
    os.close(fd)
os.set_inheritable(9, True)
os.execvp("bash", ["bash", sys.argv[2], "--lifecycle-locked", *sys.argv[3:]])
PY
            ;;
    esac
fi

case "${1:-}" in
    start)   shift; cmd_start "$@" ;;
    stop)    shift; cmd_stop "$@" ;;
    restart) shift; cmd_restart "$@" ;;
    status)  cmd_status ;;
    logs)    cmd_logs ;;
    login)   shift; cmd_login "$@" ;;
    ui)      cmd_ui ;;
    -h|--help|help|"") usage ;;
    *)       usage ;;
esac
