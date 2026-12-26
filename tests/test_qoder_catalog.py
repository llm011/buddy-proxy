def test_qwen4_max_comes_from_the_upstream_catalog():
    """``qwen4-max`` 由上游目录的 ``qmodel_latest`` 映射而来。

    2026-11-12 上游目录里还没有它，当时靠 ``LOCAL_EXTRA_MODELS`` 补一条；
    2026-11-17 上游把 ``qmodel_latest`` 原地改名成 ``Qwen4-Max``，正常映射
    就够了。本地补充那条如果留着，会在目录里多出一条缺上下文字段的同名
    条目，所以必须清掉。
    """
    from buddy_proxy.qoder.catalog import LOCAL_EXTRA_MODELS, MODEL_IDS, public_model_id

    assert MODEL_IDS["qmodel_latest"] == "qwen4-max"
    assert public_model_id({"key": "qmodel_latest", "display_name": "Qwen4-Max"}) == "qwen4-max"
    keys = [str(m.get("key") or "") for m in LOCAL_EXTRA_MODELS]
    assert "qwen4-max" not in keys


def test_qwen4_max_preview_maps_but_is_hidden():
    """预览档用户点名不要：照常映射成对外 id，但由 ``HIDDEN_KEYS`` 摘掉。

    隐藏 ≠ 停用——直接点名 ``qwen4-max-preview`` 仍解析得到上游 key。
    """
    from buddy_proxy.qoder.catalog import HIDDEN_KEYS, MODEL_IDS

    assert MODEL_IDS["qmodel_latest_preview"] == "qwen4-max-preview"
    assert "qmodel_latest_preview" in HIDDEN_KEYS


def test_local_extra_models_do_not_invent_metadata():
    """补充条目不编造上游没给的能力字段。

    上游没声明 max_input / 是否支持图片，就不该填一个数字——客户端会当真，
    长上下文请求可能被误判。
    """
    from buddy_proxy.qoder.catalog import LOCAL_EXTRA_MODELS

    for m in LOCAL_EXTRA_MODELS:
        assert not m.get("max_input_tokens"), f"{m.get('key')} 不该编造上下文窗口"
        assert not m.get("is_vl"), f"{m.get('key')} 不该断言支持图片"


def test_fallback_catalog_knows_qwen4_max():
    """兜底目录（上游拉不到时用）也要是当前一代，别还挂着 Qwen3.7-Max 的名字。"""
    from buddy_proxy.qoder.catalog import FALLBACK_MODELS, public_model_id

    by_key = {str(m.get("key")): m for m in FALLBACK_MODELS}
    assert public_model_id(by_key["qmodel_latest"]) == "qwen4-max"
    assert by_key["qmodel_latest"]["price_factor"] == 0.4


def test_new_models_have_stable_public_ids_and_measured_rates():
    """新模型必须有稳定对外 id，并在断网兜底时保留实测倍率与能力。"""
    from buddy_proxy.qoder.catalog import (
        Catalog, MODEL_IDS, is_hidden, public_model_id, to_openai_model,
    )

    by_key = {str(m.get("key")): m for m in Catalog.fallback()}
    # 2026-12-01 上游原地改名：``jmodel`` 的 display_name 从 Step-5-Preview 变
    # Step-5，倍率 0.3→0.18；``hmodel``（HungerG）已从两区目录彻底消失，同一份
    # 权重现在以 jmodel 提供。所以这里只断言 jmodel，并显式锁住「hmodel 不再
    # 出现在兜底表」——它要是被谁加回来，客户端点名就会撞上一条上游不认的记录。
    expected = {
        "gmodel_latest": ("glm-5.4", "GLM-5.4", 0.8),
        "jmodel": ("step-5", "Step-5", 0.18),
    }
    for key, (public_id, display_name, rate) in expected.items():
        assert MODEL_IDS[key] == public_id
        assert public_model_id(by_key[key]) == public_id
        assert not is_hidden(by_key[key])
        model = to_openai_model(by_key[key], "qoder")
        assert model["id"] == f"qoder/{public_id}"
        assert model["name"] == display_name
        assert model["credits"] == rate

    assert "hmodel" not in by_key, "HungerG 已被上游撤掉，兜底表不该再留"
    assert "hmodel" not in MODEL_IDS

    step = by_key["jmodel"]
    assert step["is_reasoning"] is True
    assert step["is_vl"] is True
    assert step["max_input_tokens"] == 1000000
    step_model = to_openai_model(step, "qoder")
    assert step_model["images"] is True
    assert step_model["tool_call"] is True, "Step-5 实测支持 tool_calls，丢了 agent 会罢工"
    assert step_model["context_window"] == 1000000
    from buddy_proxy.qoder.config import REGIONS

    catalog = Catalog(REGIONS["cn"])
    assert catalog.resolve_key("qoder/Step-5") == "jmodel"
    assert catalog.resolve_key("step-5") == "jmodel"
    # 老配置里写 hungerg 的老客户端必须还能调通（别名指到 jmodel）
    assert catalog.resolve_key("hungerg") == "jmodel"


def test_catalog_merges_app_and_cli_client_views(monkeypatch):
    """ct=0 补 HungerG/Fast，ct=5 补国际版旧模型，两路必须取并集。"""
    import asyncio

    from buddy_proxy.qoder.catalog import Catalog
    from buddy_proxy.qoder.config import REGIONS
    from buddy_proxy.qoder.credentials import Credential

    hunger = {"key": "hmodel", "display_name": "HungerG", "price_factor": 0.0,
              "is_free": True, "is_reasoning": True, "is_vl": True,
              "max_input_tokens": 1000000}
    payloads = {
        "0": {"assistant": [hunger], "chat": [
            {"key": "fast", "display_name": "Fast", "price_factor": 0.6},
            {"key": "qfmodel", "display_name": "Qwen3.8-Flash", "price_factor": 0.04},
        ]},
        "5": {"chat": [
            {"key": "cmodel", "display_name": "Cantus"},
            {"key": "qfmodel", "display_name": "Qwen3.8-Flash", "price_factor": 0.5},
        ]},
    }
    calls = []

    def fake_sign(*args, **kwargs):
        client_type = kwargs["client_type"]
        return "", {"X-Test-Client-Type": client_type}

    class Response:
        status_code = 200
        text = ""

        def __init__(self, client_type):
            self.client_type = client_type

        def json(self):
            return payloads[self.client_type]

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, *, headers):
            client_type = headers["X-Test-Client-Type"]
            calls.append(client_type)
            return Response(client_type)

    monkeypatch.setattr("buddy_proxy.qoder.catalog.sign", fake_sign)
    monkeypatch.setattr("buddy_proxy.qoder.catalog.httpx.AsyncClient", Client)
    entries = asyncio.run(Catalog(REGIONS["cn"])._fetch_remote(Credential(token="dt-test")))
    by_key = {entry["key"]: entry for entry in entries}

    assert calls == ["0", "5"]
    # ``hunger`` 现在是**上游已经下线的**模型，用它只为验证两路视图取并集；
    # 兜底表里没有它，但远端一旦返回就必须原样合并进来（不能因为「我们表里
    # 没有」就丢掉——那会让账号可见的模型凭空消失）。
    assert by_key["hmodel"] == hunger
    assert by_key["fast"]["price_factor"] == 0.6
    assert by_key["cmodel"]["display_name"] == "Cantus"
    assert by_key["qfmodel"]["price_factor"] == 0.04, "同 key 以 ct=0 的当前倍率为准"


# ---------------------------------------------------------------------------
# 2026-12-27：Qoder CN 0.6.12 实时目录对齐 + ideVersion / Cosy-Version 版本核实
# ---------------------------------------------------------------------------


def test_ide_version_aligned_to_0612_and_cosy_version_kept():
    """桌面端版本对齐 0.6.12；CLI 协议版本 COSY_VERSION 不能被改成 0.6.12。

    2026-12-27 核实本机 /Applications/Qoder CN.app（0.6.12，build-manifest
    productVersion=0.6.12、app/package.json version=0.6.12）：
    - 桌面主进程 electronMain.js 签 COSY 请求时 ``cosyVersion`` 与 ``ideVersion``
      都取 ``app.getVersion()`` = 0.6.12，``Cosy-Version`` 头也是 0.6.12；
    - 内嵌 agent worker 的 CLIENT_VERSION 默认 ``1.2.2-hotfix.2``（SDK 版本），
      主进程启动 worker 时用 ``<PREFIX>_CLIENT_VERSION=applicationVersion`` 覆盖成 0.6.12。

    但我们走 CLI 聊天面（business.product=cli），``COSY_VERSION=1.1.57`` 是
    CLI 协议版本，实测 0.6.12 后仍被网关接受——不能盲目改成 0.6.12。
    """
    import json
    import base64

    from buddy_proxy.qoder.config import COSY_VERSION, IDE_VERSION
    from buddy_proxy.qoder.cosy import build_payload, sign

    assert IDE_VERSION == "0.6.12"
    assert COSY_VERSION == "1.1.57", "CLI 协议版本不能被改成桌面版本号"
    payload = json.loads(build_payload("info"))
    assert payload["ideVersion"] == "0.6.12"
    assert payload["cosyVersion"] == "1.1.57"

    # sign() 产出的 Authorization payload 里 ideVersion 也是 0.6.12（原来空串）
    _, headers = sign("https://h/algo/a", "x", "u", "t", "m")
    b64 = headers["Authorization"].split(".")[1]
    b64 += "=" * (-len(b64) % 4)
    p = json.loads(base64.b64decode(b64))
    assert p["ideVersion"] == "0.6.12"
    assert p["cosyVersion"] == "1.1.57"
    # Cosy-Version 头仍是 CLI 协议版本（不能改成 0.6.12）
    assert headers["Cosy-Version"] == "1.1.57"


def test_ide_version_env_override(monkeypatch):
    """QODER_IDE_VERSION 可覆盖 ideVersion（测试/兼容旧客户端）。"""
    from buddy_proxy.qoder.cosy import build_payload

    monkeypatch.setenv("QODER_IDE_VERSION", "0.5.0")
    import json

    assert json.loads(build_payload("i"))["ideVersion"] == "0.5.0"


def test_campaign_cosy_version_aligned_to_desktop_version():
    """活动面 /sash 的 Cosy-Version 对齐桌面端版本 0.6.12（原来是 0.4.3）。"""
    from buddy_proxy.qoder.campaigns import CAMPAIGN_COSY_VERSION
    from buddy_proxy.qoder.config import IDE_VERSION

    assert CAMPAIGN_COSY_VERSION == IDE_VERSION == "0.6.12"


def test_0612_live_catalog_models_registered():
    """2026-12-27 Qoder CN 0.6.12 实时目录（16 条）的变动落到兜底表/MODEL_IDS。

    - ``xmodel`` = MiMo-V2.6-Pro（新模型，1M 窗口，0.1×）
    - ``kmodel`` 原地改名为 Kimi-K3.2-Flash（0.1×，180k），从 HIDDEN_KEYS 摘掉
    - ``fast`` 档位（Fast，0.6×，200k）进 TIER_MODELS
    - ``mmodel_latest`` 倍率 0.16 → 0.2
    """
    from buddy_proxy.qoder.catalog import (
        FALLBACK_MODELS,
        HIDDEN_KEYS,
        MODEL_IDS,
        TIER_MODELS,
        is_hidden,
        public_model_id,
    )

    by_key = {str(m.get("key")): m for m in FALLBACK_MODELS}
    assert MODEL_IDS["xmodel"] == "mimo-v2.6-pro"
    assert public_model_id(by_key["xmodel"]) == "mimo-v2.6-pro"
    assert by_key["xmodel"]["max_input_tokens"] == 1000000
    assert by_key["xmodel"]["price_factor"] == 0.1

    assert MODEL_IDS["kmodel"] == "kimi-k3.2-flash"
    assert by_key["kmodel"]["display_name"] == "Kimi-K3.2-Flash"
    assert by_key["kmodel"]["price_factor"] == 0.1
    assert "kmodel" not in HIDDEN_KEYS, "kmodel 现在是当前代的 Kimi-K3.2-Flash，不能再隐藏"
    assert not is_hidden(by_key["kmodel"])

    assert by_key["mmodel_latest"]["price_factor"] == 0.2

    tiers = {str(m.get("key")): m for m in TIER_MODELS}
    assert "fast" in tiers
    assert tiers["fast"]["display_name"] == "Fast"
    assert tiers["fast"]["price_factor"] == 0.6
    assert tiers["fast"].get("enable") is not False


def test_fast_tier_listed_but_auto_still_yielded():
    """``fast`` 是 Qoder 独占档位，照常展示；``auto`` 仍让给 CodeBuddy 不展示。"""
    from buddy_proxy.qoder.config import REGIONS
    from buddy_proxy.qoder.provider import QoderProvider

    p = QoderProvider(REGIONS["cn"])
    ids = {m["id"] for m in p.models()}
    assert "qoder/fast" in ids
    assert "qoder/auto" not in ids, "auto 仍归 CodeBuddy（TIER_MODELS enable=False）"
    # accept：fast 可被精确认领；auto 两轮都让开
    assert p.accepts_model("fast", aliases=False) is True
    assert p.accepts_model("auto", aliases=False) is False
    assert p.accepts_model("auto", aliases=True) is False


def test_legacy_kimi_k28_preview_alias_still_resolves():
    """老配置写的 ``kimi-k2.8-preview`` 现在指到 kmodel（Kimi-K3.2-Flash）。"""
    from buddy_proxy.qoder.catalog import Catalog
    from buddy_proxy.qoder.config import REGIONS

    cat = Catalog(REGIONS["cn"])
    assert cat.resolve_key("kimi-k2.8-preview") == "kmodel"
    assert cat.resolve_key("kimi-k3.2-flash") == "kmodel"
