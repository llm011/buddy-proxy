"""管理 UI：各通道专属管理接口（qoder / traepat / codebuddy 等）。

原 ``web/ui.py`` 拆分：2026-12-06 按通道拆成本子包，每个通道一个模块。

- ``qoder.py`` / ``traepat.py`` / ``antigravity.py``
- ``trae.py`` / ``raccoon.py`` / ``codebuddy.py``
- ``runninghub.py`` / ``codearts.py`` / ``comate.py``
- ``inkstone.py`` / ``kimi.py`` / ``codex.py`` / ``doubaowork.py``
- ``dumate.py`` / ``joycode.py`` / ``kiro.py`` / ``copilot.py``

共用工具函数在 ``helpers.py``。

## 为什么这里要重新导出全部东西

拆包前所有接口都在一个模块里，测试和老代码直接 ``from ...ui import channels``
然后 ``channels.ui_xxx`` / ``monkeypatch.setattr(channels, "_helper", ...)``。
为了不让那些调用点全改一遍，本模块重新导出一遍函数名。

**顺带一个坑**：子模块里取 ``get_state`` / ``_ensure_local`` 这些要走
``from .. import channels as _channels`` 再 ``_channels.get_state()``，
不能各自 ``from buddy_proxy.core.state import get_state``——否则测试
``monkeypatch.setattr(channels, "get_state", ...)`` 打不上补丁（patch 的
是父包属性，子模块手里还攥着原来的函数对象）。
"""

# 这两个必须在导入子模块**之前**绑定：子模块在 import 期就会
# `from .. import channels`，此时父包还没跑完，取不到就会 AttributeError。
from buddy_proxy.core.state import app, get_state  # noqa: F401
from ..common import _ensure_local  # noqa: F401  # 测试 monkeypatch channels._ensure_local

# 注意：**不要**把 ``helpers._ensure_local``（转发壳）也导进来。它转发的目标
# 就是 ``channels._ensure_local``；两边同名一导就自递归，每个 /ui 接口 500。
from .helpers import (  # noqa: F401
    _invalidate_quota_cache,
    _local_str_to_epoch,
    _query_int,
)

# 导入各通道模块，让 @app 装饰器注册路由
from . import (  # noqa: F401
    agy_safe,
    antigravity,
    codearts,
    codebuddy,
    codex,
    doubaowork,
    doubaowork_credits,
    comate,
    copilot,
    dumate,
    inkstone,
    joycode,
    kimi,
    kiro,
    qoder,
    raccoon,
    runninghub,
    trae,
    traepat,
)

# 重新导出接口函数，保持向后兼容（测试直接调用 channels.ui_xxx）
from .agy_safe import (  # noqa: F401
    ui_agy_safe_accounts,
    ui_agy_safe_accounts_create,
    ui_agy_safe_accounts_delete,
    ui_agy_safe_accounts_order,
    ui_agy_safe_accounts_rename,
    ui_agy_safe_accounts_status,
    ui_agy_safe_accounts_switch_local,
    ui_agy_safe_login_cancel,
    ui_agy_safe_login_start,
    ui_agy_safe_login_submit,
    ui_agy_safe_models_refresh,
)
from .antigravity import ui_antigravity_accounts  # noqa: F401
from .antigravity import ui_antigravity_accounts_order  # noqa: F401
from .antigravity import ui_antigravity_accounts_delete  # noqa: F401
from .antigravity import ui_antigravity_accounts_rename  # noqa: F401
from .codearts import _codearts_accounts  # noqa: F401
from .codearts import ui_codearts_accounts  # noqa: F401
from .codearts import ui_codearts_accounts_import  # noqa: F401
from .codearts import ui_codearts_accounts_login  # noqa: F401
from .codearts import ui_codearts_accounts_order  # noqa: F401
from .codearts import ui_codearts_accounts_rename  # noqa: F401
from .codearts import ui_codearts_accounts_delete  # noqa: F401
from .codebuddy import ui_codebuddy_usage_logs  # noqa: F401
from .codebuddy import ui_loomy_usage_logs  # noqa: F401
from .codebuddy import ui_codebuddy_accounts  # noqa: F401
from .codebuddy import ui_codebuddyintl_accounts  # noqa: F401
from .codebuddy import ui_codebuddy_accounts_order  # noqa: F401
from .codebuddy import ui_codebuddy_accounts_rename  # noqa: F401
from .codebuddy import ui_codebuddy_accounts_delete  # noqa: F401
from .codebuddy import ui_codebuddy_accounts_import  # noqa: F401
from .codebuddy import ui_codebuddy_usage_records  # noqa: F401
from .codex import ui_codex_accounts  # noqa: F401
from .codex import ui_codex_accounts_order  # noqa: F401
from .codex import ui_codex_accounts_delete  # noqa: F401
from .codex import ui_codex_accounts_rename  # noqa: F401
from .codex import ui_codex_accounts_import  # noqa: F401
from .comate import _comate_status  # noqa: F401
from .comate import ui_comate_web_cookie  # noqa: F401
from .comate import ui_comate_account  # noqa: F401
from .comate import ui_comate_account_import  # noqa: F401
from .comate import ui_comate_account_delete  # noqa: F401
from .comate import ui_comate_accounts_order  # noqa: F401
from .comate import ui_comate_accounts_rename  # noqa: F401
from .copilot import _copilot_modules  # noqa: F401
from .copilot import ui_copilot_accounts  # noqa: F401
from .copilot import ui_copilot_accounts_order  # noqa: F401
from .copilot import ui_copilot_accounts_delete  # noqa: F401
from .copilot import ui_copilot_accounts_rename  # noqa: F401
from .copilot import ui_copilot_accounts_import  # noqa: F401
from .copilot import ui_copilot_gh_accounts  # noqa: F401
from .copilot import ui_copilot_accounts_import_gh  # noqa: F401
from .copilot import ui_copilot_models_refresh  # noqa: F401
from .doubaowork import (  # noqa: F401
    ui_doubaowork_accounts,
    ui_doubaowork_accounts_delete,
    ui_doubaowork_accounts_order,
    ui_doubaowork_accounts_refresh_nicknames,
    ui_doubaowork_accounts_rename,
    ui_doubaowork_import,
    ui_doubaowork_import_local,
)
from .dumate import _dumate_account_info, _dumate_account_info_cached  # noqa: F401
from .dumate import ui_dumate_status  # noqa: F401
from .dumate import ui_dumate_accounts  # noqa: F401
from .dumate import ui_dumate_usage_records  # noqa: F401
from .dumate import ui_dumate_accounts_delete  # noqa: F401
from .dumate import ui_dumate_accounts_order  # noqa: F401
from .inkstone import _inkstone_reload_accounts  # noqa: F401
from .inkstone import ui_inkstone_accounts  # noqa: F401
from .inkstone import ui_inkstone_accounts_import  # noqa: F401
from .inkstone import ui_inkstone_accounts_login  # noqa: F401
from .inkstone import ui_inkstone_accounts_order  # noqa: F401
from .inkstone import ui_inkstone_accounts_rename  # noqa: F401
from .inkstone import ui_inkstone_accounts_delete  # noqa: F401
from .inkstone import ui_inkstone_usage_logs  # noqa: F401
from .joycode import ui_joycode_status  # noqa: F401
from .joycode import ui_joycode_accounts  # noqa: F401
from .joycode import ui_joycode_accounts_delete  # noqa: F401
from .joycode import ui_joycode_accounts_order  # noqa: F401
from .kimi import ui_kimi_accounts  # noqa: F401
from .kimi import ui_kimi_accounts_order  # noqa: F401
from .kimi import ui_kimi_accounts_delete  # noqa: F401
from .kimi import ui_kimi_accounts_rename  # noqa: F401
from .kimi import ui_kimi_accounts_import  # noqa: F401
from .kiro import _kiro_state_payload  # noqa: F401
from .kiro import ui_kiro_accounts  # noqa: F401
from .kiro import ui_kiro_auth_files  # noqa: F401
from .kiro import ui_kiro_import  # noqa: F401
from .kiro import ui_kiro_login_start  # noqa: F401
from .kiro import ui_kiro_login_poll  # noqa: F401
from .kiro import ui_kiro_accounts_order  # noqa: F401
from .kiro import ui_kiro_account_delete  # noqa: F401
from .kiro import ui_kiro_account_rename  # noqa: F401
from .qoder import ui_qoder_auth  # noqa: F401
from .qoder import ui_qoder_accounts  # noqa: F401
from .qoder import ui_qoder_accounts_order  # noqa: F401
from .qoder import ui_qoder_accounts_rename  # noqa: F401
from .qoder import ui_qoder_accounts_delete  # noqa: F401
from .qoder import ui_qoder_models_refresh  # noqa: F401
from .raccoon import _raccoon_probe_state  # noqa: F401
from .raccoon import ui_raccoon_usage_logs  # noqa: F401
from .raccoon import ui_raccoon_accounts  # noqa: F401
from .raccoon import ui_raccoon_accounts_import  # noqa: F401
from .raccoon import ui_raccoon_accounts_clear_cooldown  # noqa: F401
from .raccoon import ui_raccoon_accounts_order  # noqa: F401
from .raccoon import ui_raccoon_accounts_delete  # noqa: F401
from .raccoon import ui_raccoon_accounts_rename  # noqa: F401
from .raccoon import ui_raccoon_accounts_change_password  # noqa: F401
from .raccoon import ui_raccoon_accounts_relogin  # noqa: F401
from .runninghub import _rh_email_account, _new_local_task_id  # noqa: F401
from .runninghub import ui_runninghub_accounts  # noqa: F401
from .runninghub import ui_runninghub_accounts_import  # noqa: F401
from .runninghub import ui_runninghub_accounts_refresh  # noqa: F401
from .runninghub import ui_runninghub_daily_gift_status  # noqa: F401
from .runninghub import ui_runninghub_daily_gift_claim  # noqa: F401
from .runninghub import ui_runninghub_accounts_relogin  # noqa: F401
from .runninghub import ui_runninghub_accounts_order  # noqa: F401
from .runninghub import ui_runninghub_accounts_rename  # noqa: F401
from .runninghub import ui_runninghub_accounts_delete  # noqa: F401
from .runninghub import ui_runninghub_workflows  # noqa: F401
from .runninghub import ui_runninghub_workflows_import  # noqa: F401
from .runninghub import ui_runninghub_workflows_delete  # noqa: F401
from .runninghub import ui_runninghub_workflows_rename  # noqa: F401
from .runninghub import ui_runninghub_workflows_run  # noqa: F401
from .runninghub import ui_runninghub_tasks_submit  # noqa: F401
from .runninghub import ui_runninghub_tasks  # noqa: F401
from .runninghub import ui_runninghub_task_detail  # noqa: F401
from .runninghub import ui_runninghub_tasks_cancel  # noqa: F401
from .runninghub import ui_runninghub_tasks_archive  # noqa: F401
from .runninghub import ui_runninghub_tasks_delete  # noqa: F401
from .runninghub import ui_runninghub_upload  # noqa: F401
from .trae import ui_trae_accounts  # noqa: F401
from .trae import ui_trae_accounts_order  # noqa: F401
from .trae import ui_trae_accounts_delete  # noqa: F401
from .trae import ui_trae_accounts_rename  # noqa: F401
from .trae import ui_trae_usage_logs  # noqa: F401
from .traepat import ui_traepat_model_status_cached  # noqa: F401
from .traepat import ui_traepat_model_status  # noqa: F401
from .traepat import ui_traepat_accounts  # noqa: F401
from .traepat import ui_traepat_accounts_order  # noqa: F401
from .traepat import ui_traepat_accounts_rename  # noqa: F401
from .traepat import ui_traepat_accounts_internal  # noqa: F401
from .traepat import ui_traepat_accounts_delete  # noqa: F401
from .traepat import ui_traepat_refresh_tokens  # noqa: F401
from .traepat import ui_traepat_import_ide  # noqa: F401
