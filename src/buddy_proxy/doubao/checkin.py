"""豆包每日签到：在独立的签到页面 session 中调用 campaign v3 接口。

2026-11-01 在 DoubaoWork 2.34.12 的签到 webview 实测：每日签到属于
``pc_incentive_task_mvp_v3``，任务 ``daily_signin``，不是旧实现猜测的
``/api/activity/*``。查询和领取都是 POST，body 必须带活动标识；只带 cookie
或沿用聊天接口的 aid 会得到参数错误。详情接口不需要 ``msToken`` /
``a_bogus``（同一请求去掉这两个参数仍返回 ``200 + code: 0``）。

状态查询复用用户已经打开的同源页面，或用 ``Target.createTarget`` 新建后台页。
领取则必须点击主 App 聊天页的「立即签到」按钮：2026-11-28 实测，同源子页面
里复刻的精简请求恒回 ``710010702``，主 App 原生按钮同一账号实领成功。新建页
只在本模块创建的范围内关闭，绝不关闭用户页面。
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from ..core.checkin import SOURCE_INFERRED, next_daily_reset
from .ws import _WS

log = logging.getLogger(__name__)

_ORIGIN = "https://www.doubao.com"
_PAGE_PATH = "/pc/agent-explore"
_PAGE_URL = _ORIGIN + _PAGE_PATH + "?scroll_to=tasks"
_DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
#: 仅供抓包工具标识旧直发接口；代理领取不得绕过主 App 原生按钮调用它。
_CLAIM_PATH = "/alice/ug/campaign/landing/checkin"
_LOGIN_PROBE = "/chat/completion"
_CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"
_TASK = "daily_signin"

#: 手动领取与后台刷新在不同线程运行；复用同一 target 时，不能让两个 CDP
#: session 的页面加载 / 请求 / 关闭交叉。RLock 允许领取入口先查状态再领取。
_PAGE_LOCK = threading.RLock()

#: 状态查询的兜底参数集（拿不到 App 已发请求的参数时用它）。``aid`` 与
#: ``doubao_device_platform`` / ``web_platform`` 必须分别使用豆包工作的
#: ``1044603`` / ``desktop``；旧值属于另一个活动页。
#:
#: 这些参数只保证查询可用。2026-11-28 实测，即使修正渠道号，在同源 iframe
#: 中直发领取请求仍回 ``710010702 系统错误``；主 App 的原生按钮带有完整设备
#: 上下文，才能实领成功，不能拿查询成功推断领取也可用。
_PAGE_QUERY = (
    "?version_code=20800&language=zh&device_platform=web"
    "&doubao_device_platform=desktop&aid=1044603&real_aid=1044603"
    "&pkg_type=release_version&pc_version=2.36.11&region=CN&sys_region=CN"
    "&samantha_web=1&web_platform=desktop&use-olympus-account=1&runtime=web"
)

#: 从页面 UA 取客户端版本。豆包桌面端的 UA 尾巴形如
#: ``... Chrome/147.0.0.0 Safari/537.36 SamanthaDoubaoWork/2.35.19``；
#: 取不到就返回空串（调用方保留兜底值，绝不因此失败）。
_UA_VERSION_JS = """
(() => {
  const m = /SamanthaDoubaoWork\\/([0-9]+(?:\\.[0-9]+)+)/.exec(navigator.userAgent || '');
  return m ? m[1] : '';
})()
"""

#: 从页面已发出的 ``/alice/ug/campaign`` 请求里取一份**真实**参数集。
#:
#: ⚠ 必须**排除我们自己发的请求**（自污染）。原来的实现取"最后一条"，而我们
#: 的 ``request()`` 也会往 ``performance`` 里写条目——于是第一次跑完就把
#: 参数集"锁死"成我们自己的（错误的）值，后面永远自动纠正不回来。这是"改一次
#: 好一次、隔天又坏"的第二个根因：只要有一轮用错了参数，错误值就被自我固化。
#:
#: 判据：只认带豆包工作渠道和完整设备上下文（``device_id`` / ``web_id`` /
#: ``web_tab_id``）的条目。代理精简请求也带 aid 和 desktop，只校验这两项
#: 仍会把旧版本参数固化。没有匹配项就返回空串，让调用方使用实时版本兜底。
_DETAIL_QUERY_JS = """
(() => {
  const es = performance.getEntriesByType('resource').filter(e => {
    if (!e.name.includes('/alice/ug/campaign')) return false;
    try {
      const p = new URL(e.name).searchParams;
      // 代理的精简请求也有 aid 和 desktop，必须有设备上下文才认作 App 请求。
      return p.get('aid') === '1044603'
          && p.get('doubao_device_platform') === 'desktop'
          && p.get('device_id') && p.get('web_id') && p.get('web_tab_id');
    } catch (err) { return false; }
  });
  if (!es.length) return '';
  const url = new URL(es[es.length - 1].name);
  url.searchParams.delete('msToken');
  url.searchParams.delete('a_bogus');
  return url.search;
})()
"""

_FETCH_JS = """
(async () => {
  try {
    const r = await fetch(%s, {
      method: 'POST', credentials: 'include',
      headers: {'Content-Type': 'application/json'}, body: %s,
    });
    const text = await r.text();
    let data;
    try { data = JSON.parse(text); %s } catch (e) {}
    return {http: r.status, body: data === undefined
      ? text.slice(0, 2000) : JSON.stringify(data).slice(0, 20000)};
  } catch (e) {
    return {http: 0, body: '', error: String(e && e.message || e).slice(0, 300)};
  }
})()
"""


class CheckinPage:
    """一个与聊天 WebSocket 隔离的签到页求值上下文（同步，线程内使用）。"""

    def __init__(self, client: Any, *, reuse_existing: bool = True, main_app: bool = False):
        self._client = client
        self._reuse_existing = reuse_existing
        self._main_app = main_app
        self._ws: _WS | None = None
        self._target_id = ""
        self._created = False
        self.query = _PAGE_QUERY

    def __enter__(self) -> CheckinPage:
        _PAGE_LOCK.acquire()
        try:
            self._open()
        except Exception:
            # __enter__ 失败时 Python 不会补调 __exit__，临时页必须在这里收掉。
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._created:
            # 只收自己创建的标签；绝不动用户已经打开的签到 webview。
            try:
                self._shared_cmd("Target.closeTarget", {"targetId": self._target_id})
            except Exception as exc:  # noqa: BLE001 - 清理失败不能覆盖查询结果
                log.debug("doubao checkin: close temporary page failed: %s", type(exc).__name__)
        if self._ws is not None:
            self._ws.close()
            self._ws = None
        _PAGE_LOCK.release()

    def _shared_cmd(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        ws = self._client._ws
        if ws is None:
            raise RuntimeError("CDP not connected")
        with self._client._ws_lock:
            return ws.cmd(method, params)

    def _connect(self, target: dict[str, Any]) -> None:
        ws_url = target.get("webSocketDebuggerUrl", "")
        marker = f":{self._client.port}"
        if not self._client.is_ready or marker not in ws_url:
            raise RuntimeError("checkin page has no usable CDP websocket")
        self._ws = _WS("127.0.0.1", self._client.port, ws_url.split(marker, 1)[1])
        self._target_id = str(target.get("id") or "")

    def _open(self) -> None:
        targets = self._client._fetch_targets()
        target = None
        # 查询优先复用同源 frame，不切换用户的聊天页；领取则只能使用主 App
        # 原生按钮。找不到聊天页时必须失败，不能静默退回必失败的 iframe 请求。
        if self._main_app:
            target = next((t for t in targets if _is_main_app_target(t)), None)
            if target is None:
                raise RuntimeError("main App chat page is required for checkin claim")
        elif self._reuse_existing:
            target = next((t for t in targets if _is_same_origin_target(t)), None)
            if target is None:
                target = next((t for t in targets if _is_checkin_target(t)), None)
        if target is None:
            result = self._shared_cmd(
                "Target.createTarget", {"url": _PAGE_URL, "background": True})
            target_id = (result.get("result") or {}).get("targetId")
            if not target_id:
                raise RuntimeError("could not create isolated checkin page")
            self._created = True
            self._target_id = target_id
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                target = next((t for t in self._client._fetch_targets()
                               if t.get("id") == target_id and t.get("webSocketDebuggerUrl")), None)
                if target is not None:
                    break
                time.sleep(0.2)
        if target is None:
            raise RuntimeError("new checkin page did not appear")
        self._connect(target)
        # 复用的 App 页面可能已加载很久，只等能读出预期 href；新建活动页仍等
        # readyState，避免页面脚本尚未就绪就开始查询。
        same_origin = _is_same_origin_target(target)
        main_app = _is_main_app_target(target)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            href = self.evaluate("location.href")
            ready = self.evaluate("document.readyState")
            ok_href = isinstance(href, str) and (
                (main_app and "doubaowork-chat/chat" in href)
                or (not main_app and (_is_checkin_url(href)
                                      or (same_origin and href.startswith(_ORIGIN))))
            )
            ok_ready = ready == "complete" or same_origin or main_app
            if ok_href and ok_ready:
                query = self.evaluate(_DETAIL_QUERY_JS)
                if isinstance(query, str) and query.startswith("?"):
                    self.query = query
                else:
                    # 页面还没发过 detail 资源：退回兜底参数集，但先把
                    # ``pc_version`` 换成**当前客户端真实版本**（从 UA 读），
                    # 免得写死值随着 App 升级慢慢过期。读不到 UA 就原样用兜底值。
                    self.query = self._query_with_live_version()
                return
            time.sleep(0.3)
        raise RuntimeError("checkin page did not finish loading")

    def _query_with_live_version(self) -> str:
        """兜底 query + 页面 UA 里的实时版本；取不到版本就返回兜底 query。

        只替换 ``pc_version`` 这一个参数：其余（aid / version_code /
        web_platform 等）是渠道标识，与版本无关，跟着 UA 猜反而更危险。
        """
        version = self.evaluate(_UA_VERSION_JS)
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
            return _PAGE_QUERY
        return re.sub(r"pc_version=[^&]*", f"pc_version={version}", _PAGE_QUERY)

    def evaluate(self, expr: str, timeout: float = 20.0) -> Any:
        if self._ws is None:
            raise RuntimeError("checkin page not connected")
        response = self._ws.cmd("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True,
        }, timeout=timeout)
        result = response.get("result", {})
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            description = (details.get("exception", {}).get("description")
                           or details.get("text"))
            return {"ERROR": str(description)[:500]}
        return result.get("result", {}).get("value")

    def click_checkin(self) -> None:
        """用 CDP 鼠标事件点击主 App 的原生按钮，只操作页面，不自行发请求。"""
        if self._ws is None:
            raise RuntimeError("checkin page not connected")
        pos = self.evaluate("""(() => {
          const button = [...document.querySelectorAll('button,[role="button"]')]
            .find(el => {
              const rect = el.getBoundingClientRect();
              const style = getComputedStyle(el);
              return /立即签到/.test(el.textContent || '')
                && !el.disabled && el.getAttribute('aria-disabled') !== 'true'
                && style.display !== 'none' && style.visibility !== 'hidden'
                && style.pointerEvents !== 'none' && rect.width > 0 && rect.height > 0;
            });
          if (!button) return null;
          button.scrollIntoView({block: 'center'});
          const rect = button.getBoundingClientRect();
          return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
        })()""")
        if not isinstance(pos, dict):
            raise RuntimeError("main App has no visible enabled checkin button")
        x, y = pos.get("x"), pos.get("y")
        if (not isinstance(x, (int, float)) or isinstance(x, bool)
                or not isinstance(y, (int, float)) or isinstance(y, bool)
                or not math.isfinite(x) or not math.isfinite(y) or x < 0 or y < 0):
            raise RuntimeError("main App checkin button has invalid coordinates")
        ws = self._ws
        # Runtime.evaluate 的 element.click() 不等价于真实鼠标输入；主 App 的
        # 签到链路上下文由原生点击触发，不能替换成 fetch 或模拟 JS click。
        ws.cmd("Page.bringToFront", {})
        for kind, button in (("mouseMoved", "none"),
                             ("mousePressed", "left"), ("mouseReleased", "left")):
            params: dict[str, Any] = {"type": kind, "x": x, "y": y, "button": button}
            if kind != "mouseMoved":
                params["clickCount"] = 1
            ws.cmd("Input.dispatchMouseEvent", params)

    def request(self, path: str, body: dict[str, Any], timeout: float,
                *, daily_task_only: bool = False) -> tuple[int, Any, str]:
        # 2026-11-12：App 2.36.3 把网络行为改了——聊天页（chrome://）里发
        # 相对路径会落到 SPA 首页（200+HTML），必须用绝对 URL 才带 httpOnly cookie。
        # 所以这里统一走绝对 URL，不再依赖页面 origin 判断。
        url = _ORIGIN + path + self.query
        # detail 的 example_cases 远超 20KB；只在页面内取签到任务，不能截断整份 JSON。
        select = (
            "const task = data.data && Array.isArray(data.data.tasks) "
            "? data.data.tasks.find(t => t.task_kind === 'daily_signin' "
            "&& t.campaign_code === 'daily_signin') : null; "
            "data = {code: data.code, data: {campaign_code: data.data "
            "&& data.data.campaign_code, tasks: task ? [task] : []}};"
        ) if daily_task_only else ""
        expr = _FETCH_JS % (
            json.dumps(url),
            json.dumps(json.dumps(body, separators=(",", ":"))),
            select,
        )
        raw = self.evaluate(expr, timeout=timeout)
        if not isinstance(raw, dict):
            return 0, None, ""
        try:
            status = int(raw.get("http") or 0)
        except (TypeError, ValueError):
            status = 0
        text = raw.get("body") or ""
        try:
            data = json.loads(text) if isinstance(text, str) and text else None
        except ValueError:
            data = None
        return status, data, text if isinstance(text, str) else ""


def _is_main_app_target(target: Any) -> bool:
    if not isinstance(target, dict):
        return False
    return (target.get("type") in ("page", "webview")
            and bool(target.get("webSocketDebuggerUrl"))
            and "doubaowork-chat/chat" in str(target.get("url") or ""))


def _is_checkin_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == "www.doubao.com" \
        and parsed.path.rstrip("/") == _PAGE_PATH


def _is_checkin_target(target: Any) -> bool:
    return (isinstance(target, dict) and target.get("type") in ("page", "webview")
            and bool(target.get("webSocketDebuggerUrl")) and _is_checkin_url(target.get("url")))


def _is_same_origin_target(target: Any) -> bool:
    """主 App 聊天界面里可用于状态查询的 ``https://www.doubao.com`` 子 frame。

    同源上下文能带 cookie 查询 detail，但在这里复刻领取请求仍恒回
    ``710010702``；领取必须走 :meth:`CheckinPage.click_checkin` 的主 App 原生按钮。
    """
    if not isinstance(target, dict):
        return False
    if target.get("type") not in ("iframe", "page", "webview"):
        return False
    if not target.get("webSocketDebuggerUrl"):
        return False
    url = target.get("url")
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == "www.doubao.com"


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return None


def _is_business_ok(status: int, data: Any) -> bool:
    if status != 200 or not isinstance(data, dict):
        return False
    try:
        return int(data.get("code")) == 0
    except (TypeError, ValueError):
        return False


def _is_html(body: Any) -> bool:
    if not isinstance(body, str):
        return False
    head = body.lstrip()[:15].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def login_state_from_probe(http: Any, data: Any, body: Any = None) -> bool | None:
    """聊天探针三态：401/明确过期码为未登录；200 + API JSON/SSE 为已登录。

    200 + HTML 只是 SPA 页面，不能证明登录；0、404、5xx、非 JSON 都是未知。
    """
    if not isinstance(http, int) or http == 0:
        return None
    if http == 401:
        return False
    if http == 200 and body is not None and data is None and _is_html(body):
        return None
    payloads = [data] if isinstance(data, dict) else []
    if isinstance(body, str) and not _is_html(body):
        # /chat/completion 是 SSE：200 的首包 heartbeat 后才是业务 error_code。
        candidates = [body, *(line[5:].strip() for line in body.splitlines()
                             if line.startswith("data:"))]
        for text in candidates:
            try:
                item = json.loads(text)
            except ValueError:
                continue
            if isinstance(item, dict):
                payloads.append(item)
    for item in payloads:
        code = item.get("code", item.get("error_code"))
        try:
            if code is not None and int(code) == 710012001:
                return False
        except (TypeError, ValueError):
            pass
    if http != 200 or not payloads:
        return None
    return True


def login_state(client: Any, timeout: float = 15.0) -> bool | None:
    """在豆包同源页面里探真实聊天路由，不使用 ``/api/chat/completion/chat``。"""
    try:
        with CheckinPage(client) as page:
            status, data, body = page.request(_LOGIN_PROBE, {}, timeout)
    except Exception as exc:  # noqa: BLE001 - 三态探针失败就是未知，不能冒到面板
        log.debug("doubao checkin login probe failed: %s", type(exc).__name__)
        return None
    return login_state_from_probe(status, data, body)


def _daily_task(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("campaign_code") != _CAMPAIGN_GROUP:
        return None
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return None
    matches = [task for task in tasks if isinstance(task, dict)
               and task.get("task_kind") == _TASK and task.get("campaign_code") == _TASK]
    if len(matches) != 1:
        return None
    return matches[0]


def _parse_status(payload: Any) -> dict[str, Any] | None:
    """只解析实测的 ``daily_signin.daily_checkin``，不从任务状态数字猜签到。"""
    task = _daily_task(payload)
    if task is None or task.get("campaign_group_code") != _CAMPAIGN_GROUP:
        return None
    daily = task.get("daily_checkin")
    if not isinstance(daily, dict):
        return None
    checked = _as_bool(daily.get("checked_in_today"))
    if checked is None:
        return None
    # 只在明确「今天未签 + 待领取」时开放 claim；未认识的 reward_status 不猜。
    # 页面代码：daily 未完成即可签到；reward_status 的其它数字不作猜测。
    claimable = not checked and task.get("task_status") in (1, 2, 4)
    days = [daily["last_checkin_date"]] if isinstance(daily.get("last_checkin_date"), str) else []
    reward = daily.get("reward")
    amount = reward.get("reward_amount") if isinstance(reward, dict) else None
    status = {
        "checked_in": checked,
        "claimable": claimable,
        "total_times": daily.get("total_days")
        if isinstance(daily.get("total_days"), int)
        and not isinstance(daily.get("total_days"), bool) else 0,
        "streak_days": daily.get("continuous_days")
        if isinstance(daily.get("continuous_days"), int)
        and not isinstance(daily.get("continuous_days"), bool) else 0,
        "sign_in_days": days,
        "checkin_dates": days,
        "next_ts": next_daily_reset(),
        "next_ts_source": SOURCE_INFERRED,
    }
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        status["daily_credit"] = amount
    return status


def _record_login_state(client: Any, state: bool | None) -> None:
    """同进程 provider 的面板提示可复用刚测得的登录态，不另发聊天页探针。"""
    try:
        client._login_state = state
    except Exception:  # noqa: BLE001 - 状态旁路失败不能影响真实签到查询
        pass


def fetch_checkin_status(client: Any, timeout: float = 20.0) -> tuple[dict[str, Any] | None, str]:
    """返回 ``(状态, detail 路径)``；失败保持 ``(None, "")``，不伪造未签到。"""
    try:
        with CheckinPage(client) as page:
            logged_in = login_state_from_probe(*page.request(_LOGIN_PROBE, {}, timeout))
            _record_login_state(client, logged_in)
            if logged_in is not True:
                if logged_in is False:
                    log.warning("doubao checkin: 豆包登录态无效，请在 App 里重新登录")
                else:
                    log.warning("doubao checkin: 登录探针未下结论，本轮不查签到")
                return None, ""
            status, data, body = page.request(
                _DETAIL_PATH, {"campaign_group_code": _CAMPAIGN_GROUP}, timeout,
                daily_task_only=True)
    except Exception as exc:  # noqa: BLE001 - 签到不可影响聊天和网关
        log.warning("doubao checkin: campaign page failed: %s", type(exc).__name__)
        return None, ""
    if not _is_business_ok(status, data):
        log.info("doubao checkin: campaign detail failed: http=%s body=%s", status, body[:300])
        return None, ""
    parsed = _parse_status(data)
    if parsed is None:
        log.info("doubao checkin: campaign detail has no recognisable daily_signin")
        return None, ""
    return parsed, _DETAIL_PATH


def claim_checkin(client: Any, status_path: str, timeout: float = 20.0) -> dict[str, Any] | None:
    """只点一次主 App 原生按钮，并以领取后的 detail 已签状态作为成功凭据。"""
    if status_path != _DETAIL_PATH:
        return None
    try:
        with CheckinPage(client, main_app=True) as page:
            status, data, _ = page.request(
                _DETAIL_PATH, {"campaign_group_code": _CAMPAIGN_GROUP}, timeout,
                daily_task_only=True)
            current = _parse_status(data) if _is_business_ok(status, data) else None
            if current is None:
                return None
            if current["checked_in"]:
                return current
            if not current["claimable"]:
                return None
            # 同源 iframe 的直发请求与主 App 的原生请求并不等价：2026-11-28
            # 前者三次均回 710010702，后者从可领 200 变为实领 200。只点一次，
            # 即使复查失败也不能盲点第二次；由下一轮先查状态再决定是否领取。
            page.click_checkin()
            deadline = time.monotonic() + max(timeout, 0)
            while True:
                status, data, _ = page.request(
                    _DETAIL_PATH, {"campaign_group_code": _CAMPAIGN_GROUP}, timeout,
                    daily_task_only=True)
                fresh = _parse_status(data) if _is_business_ok(status, data) else None
                if fresh is not None and fresh["checked_in"] and not fresh["claimable"]:
                    return fresh
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.5, remaining))
            log.warning("doubao checkin: click sent but recheck unconfirmed")
    except Exception as exc:  # noqa: BLE001 - 领取未确认，交给上层报错
        log.warning("doubao checkin: claim request failed: %s", type(exc).__name__)
    return None
