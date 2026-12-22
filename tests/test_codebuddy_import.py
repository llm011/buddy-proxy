"""codebuddy JSON 导入（``codebuddy_provider.importer`` + ``/ui/api/codebuddy/accounts/import``）。

盯四件事（用户 2026-12-09 的四个要求：选文件导入、按 IDE 导出格式、支持批量、
重复就忽略）：

- **格式**：单个 session / session 数组 / 多份 JSON 首尾相接三种都认；
  缺 ``auth.accessToken``、坏 JSON、空内容要给出**可读原因**而不是静默 0 个。
- **单位**：IDE 落盘的 ``auth.expiresAt`` 是**秒**，store 里存毫秒——写错单位
  会让账号永远被判已过期。
- **重复即跳过**：已有账号（同区 uid 或 refresh_token 撞上）**不覆盖**，
  token 与别名都得原样保住；本批内部重复也要去重。
- **区隔离**：``auth.realm`` 决定 cn/global；同 uid 的海外账号不能并进 CN。

全部离线：凭据目录由 conftest 的 ``CODEBUDDY_STATE_DIR`` 指到 tmp，不触网。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from buddy_proxy.codebuddy_provider import credentials, importer
from buddy_proxy.web.ui import channels


@pytest.fixture
def client():
    return TestClient(channels.app)


def _session(uid: str, *, token: str = "", rt: str = "", realm: str = "cn",
             expires_at: int = 1799080889, nickname: str = "",
             domain: str = "www.codebuddy.cn") -> dict:
    """一份 IDE 导出的 session（就是用户 ``85244887261.json`` 的形状）。"""
    return {
        "account": {"uid": uid, "enterpriseId": "", "nickname": nickname},
        "auth": {
            "accessToken": token or f"at-{uid}",
            "refreshToken": rt or f"rt-{uid}",
            "domain": domain,
            "expiresAt": expires_at,
            "realm": realm,
        },
    }


def _dump(*sessions: dict) -> str:
    return json.dumps(sessions[0] if len(sessions) == 1 else list(sessions))


def _workbuddy(uid: str, *, token: str = "", rt: str = "", realm: str = "cn",
               expires_at_ms: int = 1800278914000, domain: str = "www.codebuddy.cn",
               nickname: str = "566****3", email: str = "566****3",
               with_auth_raw: bool = True) -> dict:
    """WorkBuddy 导出（``56621433.json``）的扁平账号项：无 ``auth`` 层，数组元素。"""
    item: dict = {
        "id": "workbuddy_" + uid.replace("-", ""),
        "email": email,
        "uid": uid,
        "nickname": nickname,
        "access_token": token or f"wb-at-{uid}",
        "refresh_token": rt or f"wb-rt-{uid}",
        "token_type": "Bearer",
        "expires_at": expires_at_ms,  # 顶层是毫秒（13 位）
        "domain": domain,
        "status": "normal",
    }
    if with_auth_raw:
        item["auth_raw"] = {
            "accessToken": token or f"wb-at-{uid}",
            "refreshToken": rt or f"wb-rt-{uid}",
            "expiresAt": expires_at_ms // 1000,  # auth_raw 是秒
            "domain": domain,
            "realm": realm,
        }
    return item


# ---------------------------------------------------------------------------
# parse_sessions：三种写法 + 错误可读
# ---------------------------------------------------------------------------

def test_parse_single_object():
    assert importer.parse_sessions(_dump(_session("u1"))) == [_session("u1")]


def test_parse_array():
    got = importer.parse_sessions(_dump(_session("u1"), _session("u2")))
    assert [s["account"]["uid"] for s in got] == ["u1", "u2"]


def test_parse_concatenated_objects():
    text = json.dumps(_session("u1")) + "\n\n" + json.dumps(_session("u2"))
    got = importer.parse_sessions(text)
    assert [s["account"]["uid"] for s in got] == ["u1", "u2"]


def test_parse_drops_items_without_access_token():
    """数组里混进没有 accessToken 的项：跳过那些，别整批拒绝。"""
    text = json.dumps([_session("u1"), {"account": {"uid": "u2"}}, {"auth": {}}])
    got = importer.parse_sessions(text)
    assert [s["account"]["uid"] for s in got] == ["u1"]


def test_parse_collect_rejects_reports_dropped_array_items():
    """PR #523 review：静默丢掉会让用户以为导全了——collect_rejects 必须给出原因。"""
    text = json.dumps([_session("u1"), {"account": {"uid": "u2"}}, {"auth": {}},
                       _session("u3"), ["not", "an", "object"]])
    got, rejects = importer.parse_sessions(text, collect_rejects=True)
    assert [s["account"]["uid"] for s in got] == ["u1", "u3"]
    # 位置与原因都要给：第 2 项缺 auth、第 3 项缺 accessToken、第 5 项不是对象
    assert [r["label"] for r in rejects] == ["第 2 项", "第 3 项", "第 5 项"]
    assert "auth" in rejects[0]["reason"]
    assert "accessToken" in rejects[1]["reason"]
    assert "对象" in rejects[2]["reason"]


def test_parse_collect_rejects_keeps_good_sessions_when_tail_is_broken():
    """拼接文件尾部截断：前面已解析出来的好 session 要保住，不能整份连坐作废。"""
    text = json.dumps(_session("u1")) + "\n" + json.dumps(_session("u2")) + "\n{broken"
    got, rejects = importer.parse_sessions(text, collect_rejects=True)
    assert [s["account"]["uid"] for s in got] == ["u1", "u2"]
    assert len(rejects) == 1
    assert rejects[0]["label"] == "第 3 份"
    assert "解析失败" in rejects[0]["reason"]


def test_parse_collect_rejects_on_concatenated_item_missing_token():
    """拼接文件里某一份缺 accessToken：好的留下，坏的那份记原因。"""
    bad = _session("u2")
    bad["auth"]["accessToken"] = ""
    text = (json.dumps(_session("u1")) + "\n"
            + json.dumps(bad) + "\n"
            + json.dumps(_session("u3")))
    got, rejects = importer.parse_sessions(text, collect_rejects=True)
    assert [s["account"]["uid"] for s in got] == ["u1", "u3"]
    assert [r["label"] for r in rejects] == ["第 2 份"]
    assert "accessToken" in rejects[0]["reason"]


def test_parse_collect_rejects_returns_reason_when_nothing_usable():
    """一份都解析不出来时 collect_rejects 不抛——原因进 rejects，由调用方回给用户。"""
    got, rejects = importer.parse_sessions(json.dumps([{"auth": {}}]), collect_rejects=True)
    assert got == []
    assert len(rejects) == 1
    assert "accessToken" in rejects[0]["reason"]


def test_parse_collect_rejects_on_single_object_without_token():
    """单对象缺 accessToken：同样走 rejects，不是抛异常。"""
    got, rejects = importer.parse_sessions(
        json.dumps({"account": {"uid": "u1"}}), collect_rejects=True)
    assert got == []
    assert [r["label"] for r in rejects] == ["第 1 份"]
    assert "auth" in rejects[0]["reason"]


def test_parse_collect_rejects_returns_empty_for_empty_content():
    """空内容仍抛——这不是「丢了某几项」，而是整份没有内容。"""
    with pytest.raises(importer.ImportError_) as exc:
        importer.parse_sessions("", collect_rejects=True)
    assert "内容为空" in str(exc.value)


@pytest.mark.parametrize("text,needle", [
    ("", "内容为空"),
    ("{not json", "解析失败"),
    (json.dumps({"account": {"uid": "u1"}}), "accessToken"),
    (json.dumps([{"foo": 1}]), "accessToken"),
])
def test_parse_rejects_with_readable_reason(text, needle):
    with pytest.raises(importer.ImportError_) as exc:
        importer.parse_sessions(text)
    assert needle in str(exc.value)


# ---------------------------------------------------------------------------
# import_sessions：字段映射 + 单位 + 去重
# ---------------------------------------------------------------------------

def test_import_maps_fields_and_converts_seconds_to_ms():
    """``expiresAt`` 是秒，store 存毫秒——写错单位账号就永远「已过期」。"""
    result = importer.import_sessions([_session("u1")], labels=["85244887261"])
    assert len(result["imported"]) == 1
    ref = credentials.list_accounts()[0]
    cred = credentials.load_account_cred(ref.id)
    assert cred["token"] == "at-u1"
    assert cred["refresh_token"] == "rt-u1"
    assert cred["uid"] == "u1"
    assert cred["region"] == "cn"
    assert cred["domain"] == "www.codebuddy.cn"
    assert cred["expires_at_ms"] == 1799080889 * 1000
    assert cred["source"] == "import"


def test_import_keeps_millisecond_expiry_as_is():
    """13 位（毫秒）原样用，别再乘一次 1000。"""
    importer.import_sessions([_session("u1", expires_at=1799080889000)])
    cred = credentials.load_account_cred(credentials.list_accounts()[0].id)
    assert cred["expires_at_ms"] == 1799080889000


def test_import_falls_back_to_file_name_when_nickname_empty():
    """样例 JSON 的 nickname 是空串——面板上得有个能认出来的名字。"""
    importer.import_sessions([_session("u1", nickname="")], labels=["85244887261"])
    ref = credentials.list_accounts()[0]
    assert ref.nickname == "85244887261"
    # label 只当显示名兜底，不参与身份判断，也不写进凭据之外的地方
    assert credentials.load_account_cred(ref.id)["nickname"] == "85244887261"


def test_import_keeps_nickname_from_json_when_present():
    importer.import_sessions([_session("u1", nickname="杰森")], labels=["85244887261"])
    assert credentials.list_accounts()[0].nickname == "杰森"


def test_import_batch_adds_every_account():
    result = importer.import_sessions(
        [_session("u1"), _session("u2"), _session("u3")], labels=["a", "b", "c"])
    assert len(result["imported"]) == 3
    assert {a.uid for a in credentials.list_accounts()} == {"u1", "u2", "u3"}


def test_import_skips_existing_account_without_overwriting_token():
    """重复就忽略：撞上已有账号时 token 必须原样保住（不能走 upsert 覆盖）。"""
    importer.import_sessions([_session("u1", token="OLD", rt="OLD-RT")])
    ref = credentials.list_accounts()[0]

    result = importer.import_sessions([_session("u1", token="NEW", rt="NEW-RT")])
    assert result["imported"] == []
    assert len(result["skipped"]) == 1
    assert result["skipped"][0]["account_id"] == ref.id
    # 关键：磁盘上的凭据没被顶掉
    cred = credentials.load_account_cred(ref.id)
    assert cred["token"] == "OLD"
    assert cred["refresh_token"] == "OLD-RT"
    assert len(credentials.list_accounts()) == 1


def test_import_skips_when_only_refresh_token_matches():
    """uid 变了但 refresh_token 相同：仍是同一账号，照样跳过。"""
    importer.import_sessions([_session("u1", rt="SHARED-RT")])
    result = importer.import_sessions([_session("u-other", rt="SHARED-RT")])
    assert result["imported"] == []
    assert len(result["skipped"]) == 1
    assert len(credentials.list_accounts()) == 1


def test_import_dedupes_within_one_batch():
    """一批里同一个账号出现两次：只进一个，不能写成两个顺位。"""
    result = importer.import_sessions([_session("u1"), _session("u1", token="t2")])
    assert len(result["imported"]) == 1
    assert len(result["skipped"]) == 1
    assert len(credentials.list_accounts()) == 1


def test_import_keeps_alias_and_priority_of_existing_account():
    """跳过就是跳过——别名与顺位一个都不动。"""
    importer.import_sessions([_session("u1")])
    ref = credentials.list_accounts()[0]
    credentials.rename_account(ref.id, "我的主号")
    before = credentials.list_accounts()[0]

    importer.import_sessions([_session("u1", token="NEW")])

    after = credentials.list_accounts()[0]
    assert after.alias == "我的主号"
    assert after.priority == before.priority
    assert after.added_at == before.added_at


def test_import_region_global_is_not_merged_into_cn():
    """海外账号（同 uid）必须落在 global 区，不能并进 CN。"""
    importer.import_sessions([_session("u1", realm="cn")])
    result = importer.import_sessions([_session("u1", realm="global",
                                                 token="g", rt="gr",
                                                 domain="www.codebuddy.ai")])
    assert len(result["imported"]) == 1
    regions = {(a.uid, a.region) for a in credentials.list_accounts()}
    assert regions == {("u1", "cn"), ("u1", "global")}
    assert credentials.list_accounts()[1].id.startswith("intl-")


def test_import_region_falls_back_to_domain_when_realm_missing():
    s = _session("u1", domain="www.codebuddy.ai")
    s["auth"].pop("realm")
    importer.import_sessions([s])
    assert credentials.list_accounts()[0].region == "global"


def test_import_defaults_to_cn_without_realm_or_intl_domain():
    s = _session("u1")
    s["auth"].pop("realm")
    importer.import_sessions([s])
    assert credentials.list_accounts()[0].region == "cn"


def test_import_reports_missing_token_per_item():
    """单份缺 accessToken：记 failed，其余照常导入（不能整批拒绝）。"""
    bad = _session("u2")
    bad["auth"]["accessToken"] = ""
    result = importer.import_sessions([_session("u1"), bad])
    assert len(result["imported"]) == 1
    assert len(result["failed"]) == 1
    assert "accessToken" in result["failed"][0]["reason"]


def test_import_response_never_echoes_secrets():
    """导入接口的响应会进浏览器日志——token 一律不能出现。"""
    result = importer.import_sessions([_session("u1", token="SECRET-AT", rt="SECRET-RT")])
    blob = json.dumps(result, ensure_ascii=False)
    assert "SECRET-AT" not in blob
    assert "SECRET-RT" not in blob


def test_imported_cred_file_is_0600():
    importer.import_sessions([_session("u1")])
    path = credentials.account_cred_path(credentials.list_accounts()[0].id)
    assert path.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# HTTP 端点
# ---------------------------------------------------------------------------

def test_api_import_single_file(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={
        "items": [{"name": "85244887261.json", "content": _dump(_session("u1"))}]})
    assert r.status_code == 200
    body = r.json()
    assert len(body["imported"]) == 1
    # 文件名去掉扩展名后当显示名兜底
    assert body["imported"][0]["nickname"] == "85244887261"
    assert body["accounts"]["enabled"] is True
    assert body["accounts"]["accounts"][0]["uid"] == "u1"


def test_api_import_multiple_files(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={"items": [
        {"name": "a.json", "content": _dump(_session("u1"))},
        {"name": "b.json", "content": _dump(_session("u2"), _session("u3"))},
    ]})
    assert r.status_code == 200
    assert len(r.json()["imported"]) == 3


def test_api_import_skips_duplicates(client):
    payload = {"items": [{"name": "a.json", "content": _dump(_session("u1"))}]}
    assert len(client.post("/ui/api/codebuddy/accounts/import", json=payload).json()["imported"]) == 1
    again = client.post("/ui/api/codebuddy/accounts/import", json=payload).json()
    assert again["imported"] == []
    assert len(again["skipped"]) == 1
    assert len(again["accounts"]["accounts"]) == 1


def test_api_import_reports_bad_file_without_blocking_good_ones(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={"items": [
        {"name": "bad.json", "content": "{not json"},
        {"name": "good.json", "content": _dump(_session("u1"))},
    ]})
    assert r.status_code == 200
    body = r.json()
    assert len(body["imported"]) == 1
    assert len(body["failed"]) == 1
    assert body["failed"][0]["label"].startswith("bad")
    assert "解析失败" in body["failed"][0]["reason"]


def test_api_import_all_bad_returns_reasons(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={
        "items": [{"name": "bad.json", "content": "{not json"}]})
    assert r.status_code == 200
    body = r.json()
    assert body["imported"] == []
    assert len(body["failed"]) == 1
    assert body["accounts"] == []


def test_api_import_rejects_missing_items(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={})
    assert r.status_code == 400
    assert "items" in r.json()["detail"]["error"]["message"]


def test_api_import_rejects_non_json_body(client):
    r = client.post("/ui/api/codebuddy/accounts/import", content=b"not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400


@pytest.mark.parametrize("body", [[], "hi", 1, 1.5, True])
def test_api_import_rejects_non_object_body(client, body):
    """PR #523 review：body 只保证「不是坏 JSON」，不保证是对象——[] / "hi" / 1
    会让 body.get 抛 AttributeError 变成 500。"""
    r = client.post("/ui/api/codebuddy/accounts/import", json=body)
    assert r.status_code == 400, f"{body!r} 应该 400，实际 {r.status_code}"
    assert "对象" in r.json()["detail"]["error"]["message"]


def test_api_import_reports_dropped_array_items(client):
    """数组里缺 accessToken 的项要进 failed（带文件名与位置），不能静默消失。"""
    arr = [_session("u1"), {"account": {"uid": "x1"}}, {"auth": {}}, _session("u2")]
    r = client.post("/ui/api/codebuddy/accounts/import",
                    json={"items": [{"name": "mix.json", "content": json.dumps(arr)}]})
    assert r.status_code == 200
    body = r.json()
    assert len(body["imported"]) == 2
    assert len(body["failed"]) == 2
    labels = [f["label"] for f in body["failed"]]
    assert labels == ["mix · 第 2 项", "mix · 第 3 项"]
    assert all("accessToken" in f["reason"] or "auth" in f["reason"] for f in body["failed"])


def test_api_import_keeps_good_sessions_when_tail_broken(client):
    """拼接文件尾部截断：前面好的要进，不能整份文件连坐作废。"""
    text = json.dumps(_session("u1")) + "\n" + json.dumps(_session("u2")) + "\n{broken"
    r = client.post("/ui/api/codebuddy/accounts/import",
                    json={"items": [{"name": "cat.json", "content": text}]})
    assert r.status_code == 200
    body = r.json()
    assert {a["uid"] for a in body["imported"]} == {"u1", "u2"}
    assert len(body["failed"]) == 1
    assert body["failed"][0]["label"] == "cat · 第 3 份"
    assert "解析失败" in body["failed"][0]["reason"]
    assert len(body["accounts"]["accounts"]) == 2


def test_api_import_response_has_no_secrets(client):
    r = client.post("/ui/api/codebuddy/accounts/import", json={
        "items": [{"name": "a.json",
                   "content": _dump(_session("u1", token="SECRET-AT", rt="SECRET-RT"))}]})
    blob = r.text
    assert "SECRET-AT" not in blob
    assert "SECRET-RT" not in blob


def test_api_import_global_account_not_in_cn_snapshot(client):
    """海外账号按 realm 归 global 区，CN 快照里不该出现它。"""
    r = client.post("/ui/api/codebuddy/accounts/import", json={"items": [
        {"name": "cn.json", "content": _dump(_session("u1"))},
        {"name": "intl.json", "content": _dump(_session("g1", realm="global",
                                                         domain="www.codebuddy.ai"))},
    ]})
    assert r.status_code == 200
    assert len(r.json()["imported"]) == 2
    cn = client.get("/ui/api/codebuddy/accounts").json()["accounts"]
    assert [a["uid"] for a in cn] == ["u1"]
    gl = client.get("/ui/api/codebuddyintl/accounts").json()["accounts"]
    assert [a["uid"] for a in gl] == ["g1"]


# ---------------------------------------------------------------------------
# WorkBuddy 扁平导出（无 auth 层；数组；顶层 expires_at 是毫秒）
# ---------------------------------------------------------------------------

def test_parse_accepts_workbuddy_flat_array():
    """WorkBuddy 导出（``56621433.json``）：数组、每项扁平账号对象、没有 auth。"""
    wb = _workbuddy("6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4")
    got, rejects = importer.parse_sessions(json.dumps([wb]), collect_rejects=True)
    assert rejects == []
    assert len(got) == 1
    # parse 原样保留 payload（归一化在 import 时做）
    assert "auth" not in got[0] and got[0]["auth_raw"]["accessToken"]


def test_parse_rejects_workbuddy_item_without_any_token():
    """扁平项里 auth_raw 与 access_token 都空：给出可读原因，不静默丢。"""
    wb = _workbuddy("u1")
    wb["access_token"] = ""
    wb["auth_raw"]["accessToken"] = ""
    got, rejects = importer.parse_sessions(json.dumps([wb]), collect_rejects=True)
    assert got == []
    assert len(rejects) == 1
    assert "access_token" in rejects[0]["reason"]
    with pytest.raises(importer.ImportError_) as exc:
        importer.parse_sessions(json.dumps([wb]))
    assert "access_token" in str(exc.value)


def test_normalize_workbuddy_prefers_auth_raw_over_top_level():
    """``auth_raw`` 优先：顶层与 auth_raw 不一致时取 auth_raw。"""
    wb = _workbuddy("u1", token="RAW-AT", rt="RAW-RT", realm="global",
                    expires_at_ms=1800278914000, domain="www.codebuddy.ai")
    wb["access_token"] = "TOP-AT"
    wb["refresh_token"] = "TOP-RT"
    wb["domain"] = "www.codebuddy.cn"
    s = importer.normalize_session(wb)
    assert s["auth"]["accessToken"] == "RAW-AT"
    assert s["auth"]["refreshToken"] == "RAW-RT"
    assert s["auth"]["domain"] == "www.codebuddy.ai"
    assert s["auth"]["realm"] == "global"
    # auth_raw.expiresAt 是秒；归一化仍给秒，import 时再 ×1000
    assert s["auth"]["expiresAt"] == 1800278914
    assert s["account"] == {"uid": "u1", "nickname": "566****3"}


def test_normalize_workbuddy_falls_back_to_top_level_when_no_auth_raw():
    """没有 auth_raw：顶层 access_token / refresh_token / expires_at(ms) / domain 兜底。"""
    wb = _workbuddy("u1", with_auth_raw=False)
    wb["access_token"] = "TOP-AT"
    wb["refresh_token"] = "TOP-RT"
    wb["expires_at"] = 1800278914000
    s = importer.normalize_session(wb)
    assert s["auth"]["accessToken"] == "TOP-AT"
    assert s["auth"]["refreshToken"] == "TOP-RT"
    # 顶层是毫秒，归一成秒（session_to_cred 吃的单位），后面 import 再 ×1000 回来
    assert s["auth"]["expiresAt"] == 1800278914
    assert s["auth"]["domain"] == "www.codebuddy.cn"


def test_normalize_workbuddy_nickname_falls_back_to_masked_email():
    """nickname 空时用脱敏 email 当显示名；都空留空串（交给文件名兜底）。"""
    wb = _workbuddy("u1", nickname="", email="566****3")
    assert importer.normalize_session(wb)["account"]["nickname"] == "566****3"
    wb2 = _workbuddy("u2", nickname="", email="")
    assert importer.normalize_session(wb2)["account"]["nickname"] == ""


def test_normalize_workbuddy_accepts_seconds_in_top_level_expires_at():
    """顶层 expires_at 按值域判断单位：10 位秒也认，不再乘/除错。"""
    wb = _workbuddy("u1", with_auth_raw=False)
    wb["expires_at"] = 1800278914  # 秒，不是毫秒
    assert importer.normalize_session(wb)["auth"]["expiresAt"] == 1800278914
    importer.import_sessions([wb])
    cred = credentials.load_account_cred(credentials.list_accounts()[0].id)
    assert cred["expires_at_ms"] == 1800278914000


def test_normalize_workbuddy_accepts_camel_case_top_level():
    """顶层驼峰 accessToken / refreshToken / expiresAt（无 auth_raw）同样认，且和 _reject_reason 同口径。"""
    wb = _workbuddy("u1", with_auth_raw=False)
    wb.pop("access_token")
    wb.pop("refresh_token")
    wb.pop("expires_at")
    wb["accessToken"] = "CAMEL-AT"
    wb["refreshToken"] = "CAMEL-RT"
    wb["expiresAt"] = 1800278914
    assert importer._reject_reason(wb) == ""
    s = importer.normalize_session(wb)
    assert s["auth"]["accessToken"] == "CAMEL-AT"
    assert s["auth"]["refreshToken"] == "CAMEL-RT"
    assert s["auth"]["expiresAt"] == 1800278914


def test_normalize_session_leaves_codebuddy_shape_untouched():
    """老形状（有 auth 对象）原样返回，不补不猜。"""
    s = _session("u1", realm="global", domain="www.codebuddy.ai")
    assert importer.normalize_session(s) == s


def test_import_workbuddy_flat_item_maps_fields_and_ms_expiry():
    """WorkBuddy 扁平项能导入：字段映射对、顶层 expires_at(ms) 原样是毫秒。"""
    wb = _workbuddy("6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4", expires_at_ms=1800278914000)
    result = importer.import_sessions([wb], labels=["56621433"])
    assert len(result["imported"]) == 1
    assert result["failed"] == []
    ref = credentials.list_accounts()[0]
    cred = credentials.load_account_cred(ref.id)
    assert cred["token"] == "wb-at-6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    assert cred["refresh_token"] == "wb-rt-6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    assert cred["uid"] == "6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    assert cred["region"] == "cn"
    assert cred["domain"] == "www.codebuddy.cn"
    assert cred["expires_at_ms"] == 1800278914000
    assert cred["source"] == "import"
    assert ref.nickname == "566****3"


def test_import_workbuddy_without_auth_raw_uses_top_level_token_and_ms():
    """没有 auth_raw 的扁平项：顶层 access_token + 13 位 expires_at 也能导。"""
    wb = _workbuddy("u1", with_auth_raw=False, expires_at_ms=1800278914000)
    result = importer.import_sessions([wb])
    assert len(result["imported"]) == 1
    cred = credentials.load_account_cred(credentials.list_accounts()[0].id)
    assert cred["token"] == "wb-at-u1"
    assert cred["expires_at_ms"] == 1800278914000


def test_import_workbuddy_region_from_auth_raw_realm_and_domain_fallback():
    """realm 来自 auth_raw.realm；没 realm 按 domain 猜（codebuddy.ai → global）。"""
    importer.import_sessions([_workbuddy("g1", realm="global", domain="www.codebuddy.ai")])
    assert credentials.list_accounts()[0].region == "global"
    wb = _workbuddy("g2", domain="www.codebuddy.ai")
    wb["auth_raw"].pop("realm")
    importer.import_sessions([wb])
    by_uid = {a.uid: a for a in credentials.list_accounts()}
    assert by_uid["g2"].region == "global"


def test_import_workbuddy_dedupes_against_existing_and_within_batch():
    """WorkBuddy uid/refresh_token 与老形状同一套查重：已有跳过、本批去重。"""
    uid = "6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    importer.import_sessions([_session(uid, rt="SHARED-RT", token="OLD")])
    ref = credentials.list_accounts()[0]

    result = importer.import_sessions([_workbuddy(uid, rt="SHARED-RT", token="NEW")])
    assert result["imported"] == []
    assert result["skipped"][0]["account_id"] == ref.id
    assert credentials.load_account_cred(ref.id)["token"] == "OLD"
    assert len(credentials.list_accounts()) == 1

    result2 = importer.import_sessions([_workbuddy("u3"), _workbuddy("u3", token="t2")])
    assert len(result2["imported"]) == 1
    assert len(result2["skipped"]) == 1


def test_import_session_skips_when_workbuddy_flat_already_imported():
    """反方向也去重：先导 WorkBuddy 扁平项，再来同 uid 的老 session 形状照样跳过。"""
    uid = "6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    importer.import_sessions([_workbuddy(uid, token="WB-AT", rt="WB-RT")])
    ref = credentials.list_accounts()[0]

    result = importer.import_sessions([_session(uid, token="OLD-AT", rt="OLD-RT")])
    assert result["imported"] == []
    assert result["skipped"][0]["account_id"] == ref.id
    assert credentials.load_account_cred(ref.id)["token"] == "WB-AT"
    assert len(credentials.list_accounts()) == 1


def test_import_workbuddy_response_never_echoes_secrets():
    result = importer.import_sessions(
        [_workbuddy("u1", token="SECRET-WB-AT", rt="SECRET-WB-RT")])
    blob = json.dumps(result, ensure_ascii=False)
    assert "SECRET-WB-AT" not in blob
    assert "SECRET-WB-RT" not in blob


def test_api_import_workbuddy_flat_file(client):
    """HTTP 端点走同一路径：WorkBuddy 导出文件（数组）能导入。"""
    content = json.dumps([_workbuddy("6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4")])
    r = client.post("/ui/api/codebuddy/accounts/import",
                    json={"items": [{"name": "56621433.json", "content": content}]})
    assert r.status_code == 200
    body = r.json()
    assert len(body["imported"]) == 1
    assert body["imported"][0]["uid"] == "6cad4dd7-fe0f-4ebc-8920-e5f98b70e4e4"
    assert body["failed"] == []


def test_api_import_returns_quota_only_when_something_was_added(client, monkeypatch):
    """有新增时带回重查后的 quota（前端就地重绘）；全跳过时不带、也不再作废缓存。"""
    calls = []

    class _Manager:
        def invalidate_quota(self, pid: str) -> int:
            calls.append(("invalidate", pid))
            return 0

        async def snapshot(self, disabled, fast_only=False):
            return {"providers": [{"id": "codebuddy", "quota": {"supported": True, "items": [
                {"label": "CodeBuddy #1 · 新账号"}]}}]}

    monkeypatch.setattr(channels, "get_state",
                        lambda: type("S", (), {"benefits": _Manager(),
                                               "disabled_providers": set()})())
    payload = {"items": [{"name": "a.json", "content": _dump(_session("u1"))}]}
    first = client.post("/ui/api/codebuddy/accounts/import", json=payload).json()
    assert first["imported"], "第一次导入应有新增"
    assert first["quota"]["id"] == "codebuddy", "有新增要带 quota 让前端就地重绘"
    assert first["quota"]["quota"]["items"][0]["label"] == "CodeBuddy #1 · 新账号"
    assert ("invalidate", "codebuddy") in calls

    calls.clear()
    again = client.post("/ui/api/codebuddy/accounts/import", json=payload).json()
    assert again["imported"] == [] and again["skipped"]
    assert "quota" not in again, "全跳过不该白打一轮上游，也不带 quota"
    assert calls == [], "全跳过不动作废"
