"""Trae 常量与配置：区域、URL、版本头、模型映射、环境开关、调试/心跳工具。"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# ───────────────────────── Trae 常量 ─────────────────────────

BASE_URL_CN = "https://trae-api-cn.mchost.guru"
BASE_URL_SG = "https://a0ai-api-sg.byteintlapi.com"
X_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"


# ───────────────────────── 区域（国内版 / 海外版） ─────────────────────────
#
# Trae 有两套**账号互不通用**的区域，各有一套域名（照 qoder 的 Region 模式）。
# 下面每个端点都是 2026-10-05 无凭据探测的实测结论（能区分「端点存在但没鉴权」
# 与「路由根本不存在」，判据见各行注释）：
#
# - **chat 网关**：两侧同一组路径（``/api/agent/v3/llm_utils_chat`` 等）都回
#   401 + ``code 1001``（= 端点在、只是没带 token），路径与错误结构完全一致，
#   所以 transport 只需换 base URL。
# - **额度**：同一个 ``ide_user_ent_usage`` 接口，但**版本号不同**——CN 是
#   ``/trae/api/v2/``，海外只有 ``/trae/api/v1/``（v2 在海外是 Akamai TLB 层
#   404，不是应用级）。两侧响应都带 ``is_dollar_usage_billing`` flag。
# - **签到**：CN 的 ``/trae/api/v2/ug/checkin_credits/{status,claim}`` 回
#   200 + ``code 1001``（路由在）；海外在 grow-normal / growsg-normal /
#   api.trae.ai 三处**全部回应用级 404 "Page not found"** —— 海外版没有签到
#   系统，故 ``has_checkin=False``，自动签到必须跳过海外账号（否则会天天打
#   一串 404 进 checkin.jsonl 污染日历）。
# - **计费口径**：CN 是**积分制**（``is_credits_billing``，权益包
#   ``currency=1`` + ``credits_limit`` / ``credits_amount``）；海外是**美元
#   Usage 余额制**（官网 pricing 实测：Free $1 一次性不刷新、Pro $20、
#   Pro+ $60、Ultra $200，按 token 折算成 Usage 扣减、订阅期开始时刷新；
#   ``is_pay_freshman`` 时新人一次性赠 $3）。额度展示必须分叉，把美元报成
#   「积分」会误导。
# - **package-type 头**：CN ``stable_cn`` / 海外 ``stable_i18n``。

@dataclass(frozen=True)
class TraeRegion:
    """一个区域的端点集合（对齐 ``qoder.config.Region`` 的口径）。"""

    key: str
    label: str
    #: chat 网关基址（``BASE_URL_CN`` / ``BASE_URL_SG``）。
    chat_base: str
    #: UG（user growth）基址：额度 / 签到都挂它下面。
    ug_base: str
    #: 额度接口的版本号（CN ``v2`` / 海外 ``v1``，见上方实测注释）。
    ug_usage_version: str
    #: OAuth 域（ExchangeToken / GetUserInfo）。**不是** chat 网关：
    #: 聊天走它会 404（2026-09 实测，见 trae_work_login.OUT_PATH 旁注释）。
    oauth_api: str
    #: 浏览器授权页基址。
    auth_host: str
    #: ``package-type`` 头的值。
    package_type: str
    #: 上游有没有每日签到（海外实测无 → False）。
    has_checkin: bool
    #: 计费口径：``credits``（积分）/ ``dollar``（美元 Usage 余额）。
    billing: str

    def usage_url(self) -> str:
        """权益/额度用量接口。"""
        return f"{self.ug_base}/trae/api/{self.ug_usage_version}/pay/ide_user_ent_usage"

    def usage_logs_url(self) -> str:
        """会话级消耗明细接口（官网 dashboard#usage 背后那个）。

        CN 在 ``api.trae.cn`` 的 v1；海外目前只在 ``growsg-normal`` /
        ``grow-normal`` 上路由通（``api.trae.ai`` 是 TLB 404），但实测海外
        账号返回 total=0——是否真正支持待一个确认有海外消耗的账号验证。
        统一走 v1，不要用额度接口的 ug_usage_version（海外额度是 v1、会话明细
        v2 是 404，两者版本号不共享）。
        """
        return f"{self.ug_base}/trae/api/v1/pay/query_user_usage_group_by_session"

    def checkin_url(self, action: str) -> str:
        """签到接口（``action`` = ``status`` / ``claim``）；无签到的区域不应调用。"""
        return f"{self.ug_base}/trae/api/v2/ug/checkin_credits/{action}"

    def exchange_token_url(self) -> str:
        """refreshToken → access_token。"""
        return f"{self.oauth_api}/cloudide/api/v3/trae/oauth/ExchangeToken"

    def user_info_url(self) -> str:
        return f"{self.oauth_api}/cloudide/api/v3/trae/GetUserInfo"

    def authorization_url(self) -> str:
        return f"https://{self.auth_host}/authorization"


#: 已知区域。默认区域可由 ``TRAE_REGION`` 环境变量覆盖。
TRAE_REGIONS: dict[str, TraeRegion] = {
    "cn": TraeRegion(
        key="cn",
        label="Trae 国内版",
        chat_base=BASE_URL_CN,
        ug_base="https://api.trae.cn",
        ug_usage_version="v2",
        oauth_api="https://api.trae.com.cn",
        auth_host="www.trae.cn",
        package_type="stable_cn",
        has_checkin=True,
        billing="credits",
    ),
    "global": TraeRegion(
        key="global",
        label="Trae 海外版",
        chat_base=BASE_URL_SG,
        ug_base="https://growsg-normal.trae.ai",
        ug_usage_version="v1",
        oauth_api="https://api.trae.ai",
        auth_host="www.trae.ai",
        package_type="stable_i18n",
        has_checkin=False,
        billing="dollar",
    ),
}

#: 默认区域 key。
DEFAULT_TRAE_REGION = "cn"


def default_trae_region_key() -> str:
    """默认区域：``TRAE_REGION`` 显式指定 > ``cn``。

    两区账号不通用（连错域 401），所以区域必须显式可配；缺省按 CN——
    历史账号全是 CN，这样迁移前的凭据行为不变。
    """
    env = (os.environ.get("TRAE_REGION") or "").strip().lower()
    return env if env in TRAE_REGIONS else DEFAULT_TRAE_REGION


def resolve_trae_region(key: str | None = None) -> TraeRegion:
    """按 key 取区域；空/未知 key 回退默认区域（不抛——配置层容错）。"""
    k = (key or default_trae_region_key()).strip().lower()
    return TRAE_REGIONS.get(k) or TRAE_REGIONS[default_trae_region_key()]


def resolve_trae_region_by_chat_base(base_url: str) -> TraeRegion:
    """由 chat 网关 base URL 反查区域（legacy 单账号分支用）。

    legacy 分支（``TRAE_TOKEN`` / 本机登录态）没有账号级 region 字段，只有
    一个 base_url，据此反查即可选出对的模型表。认不出（自定义网关/测试
    mock）就回退默认区域——模型名原样透传，不会比现状更差。
    """
    needle = (base_url or "").rstrip("/")
    for reg in TRAE_REGIONS.values():
        if needle and needle == reg.chat_base.rstrip("/"):
            return reg
    return resolve_trae_region()

# Trae Work (SOLO) 客户端版本。
# 注意：服务端按版本号 gating 新模型——旧版本（0.1.43/20260716）请求 glm-5.3
# 等新模型会被拒为 4001 "param is invalid"；升级后才返回真实路由（实测）。
#
# 2026-12-27 对齐本机 Trae CN 3.4.44（官方 product.json：appVersion=3.4.44，
# tronBuildVersion=2.3.124243，vscodeVersion=1.107.1，commit a2807e15…）：
# 这些值过去是手编的（0.2.0 / 20260901），官方客户端实际发的是 UA
# `Trae/<appVersion>` 与 `x-ide-version-code: <versionCode>`（见下）。
_TRAE_APP_VERSION = "3.4.44"
# 官方客户端 3.4.44 的 `traeVersionCode`（product.json）。旧值 20260901 是编的。
_TRAE_APP_VERSION_CODE = "20250325"

# X-Ide-Version-Code 单独可调：官方 3.4.44 客户端实际发的是
# `x-ide-version-code: 20260212` —— 取自 ai-completion 的 domain config
# `versionCode`（extension.js 内置的 prod 配置 × 7 个环境全是 20260212；本机
# 客户端日志 completion.log 的请求头 `"x-ide-version-code":"20260212"` 实锤）。
# 2026-09 实测上游按这个头逐模型门控能力（20260401 下新一代模型整表 4001），
# 此值要跟随真实 Trae 客户端版本更新（可用环境变量覆盖）。
_TRAE_IDE_VERSION_CODE = os.environ.get("WB_TRAE_IDE_VERSION_CODE", "20260212")

# 原生 function calling 通道（2026-09 实测全模型可用，glm-5-turbo 除外——不在
# chat_v3 通道，自动走文本协议兜底）。WB_TRAE_NATIVE_TOOLS=0 可整体关闭。
_NATIVE_TOOLS_ENABLED = os.environ.get("WB_TRAE_NATIVE_TOOLS", "1").lower() not in ("0", "false", "off")
_NATIVE_FUNCTION = os.environ.get("WB_TRAE_NATIVE_FUNCTION", "chat_v3")

# 3 级端点回退（与 trae-local-api 一致）
ENDPOINTS = [
    "/api/agent/v3/llm_utils_chat",
    "/api/ide/v1/chat",
    "/api/agent/v3/create_agent_task",
]

# Trae Work 通道同端点最大尝试次数（含首次）：覆盖 IncompleteRead 等瞬态断流
_WORK_CHAT_MAX_ATTEMPTS = 3

# 模型名映射：外部别名 -> Trae 内部 config_name（大小写敏感，须与下方实测白名单一致）
MODEL_MAP: dict[str, str] = {
    # "claude-opus-4-7": "glm-5.3",
    # "claude-opus-4-6": "glm-5.3",
    # "claude-opus-4-5": "glm-5.3",
    # "claude-sonnet-4-6": "glm-5.3",
    # "claude-sonnet-4-5": "glm-5.3",
    # "claude-sonnet-4": "glm-5.3",
    # "claude-3.5-sonnet": "glm-5.3",
    # "claude-3.7-sonnet": "glm-5.3",
    # "claude-haiku-4-5": "DeepSeek-V4-Flash",
    # "mimo-v2.5-pro": "glm-5.3",
    # "mimo-v2.5": "glm-5.3",
    # "gpt-4o": "DeepSeek-V4-Pro",
    # "gpt-4o-mini": "DeepSeek-V4-Flash",
    # "gpt-4.1": "DeepSeek-V4-Pro",
    # "auto": "glm-5.3",
    # 大小写容错：Trae config_name 大小写不统一（DeepSeek-/Doubao- 为大写前缀），
    # 而 OpenAI 生态习惯全小写；小写请求若不在此映射，会落回默认 CodeBuddy 通道
    # （报错表现为 CodeBuddy 上游的安全审核/路由错误，而非 Trae 响应）
    # 对外模型 ID 一律小写；这里仅把上游要求大小写敏感的 config_name 转回原样。
    # 反例警示：不是所有上游名都要转大写——2026-10-07 实测 step-5-preview
    # 只认全小写（大写 4001），收录新模型前先 probe 原样名能不能通。
    # 2026-12-04 复测：上游已直接接受 step-5，那条小写要求随之作废。
    "deepseek-v4-pro": "DeepSeek-V4-Pro",
    "doubao-seed-evolving": "Doubao-Seed-Evolving",
    "doubao-seed-2.1-pro": "Doubao-Seed-2.1-Pro",
    "doubao-seed-2.1-turbo": "Doubao-Seed-2.1-Turbo",
    "doubao-seed-code": "Doubao-Seed-Code",
    # 上游把「官方直连」两条独立条目挂在 -Official 后缀下（大小写敏感）。
    # 对外 id 用小写：一是与全站目录口径一致，二是避开与 deepseek-v4-pro /
    # deepseek-v4-flash 的裸名撞车（后者不在目录里，但客户端可能照写）。
    "deepseek-v4-flash-official": "DeepSeek-V4-Flash-Official",
    "deepseek-v4-pro-official": "DeepSeek-V4-Pro-Official",
    # 2026-12-27 v5/generate 新模型（模型名大小写见上游 model_list_map 的 name）。
    "deepseek-v4.1-flash-1214": "deepseek-v4.1-flash-1214",
    "doubao-seed-2.2-turbo": "doubao-seed-2.2-turbo",
    "kimi-k3.2-flash": "kimi-k3.2-flash",
    "minimax-m4-highspeed": "minimax-m4-highspeed",
    # 2026-12-04 删掉 ``"step-5": "step-5-preview"``：上游已直接接受
    # ``step-5``（native chat_v3 与 solo_work_lite 两条链路实测都出流，
    # ``provider_model_name`` 同为 ep-20261130222440-s2fjg，自述阶跃星辰
    # Step），别名机制没有存在理由。留着它会让 /v1/models 多一条
    # "Trae 别名 -> step-5-preview" 条目，客户端看着像被引流到旧名。
    # 2026-10-07 那次「新名 4001」是上游当时的状态，不是永久结论——
    # 改前请重新 probe，别照这条注释以为 step-5 一定通。
}

# 国内 Trae Work 模型目录，按原目录展示顺序平铺。
# 对外 ID 统一小写；大小写敏感的上游 config_name 由 MODEL_MAP 转换。
# 各项均为 2026-09 实测通过值（Work 凭证 + llm_utils_chat 端点）。
# kimi-k3 需会员 Pro+/Ultra/Express（免费账号 1005）；付费账号实测可用
# （2026-09-06 chat_v3 出流正常），故收录。
#
# glm-5.3-flashx（2026-09-30 补录）：上游已放行但本表原先漏收——它不在
# MODEL_MAP 里、模型名原样透传，所以「能通却不出现在 /v1/models」。
# 实测判定依据（三条一起看才排除了「别名模糊匹配」的解释）：
#   1. 源码中无任何 flashx 映射（原样透传，上游自己认这个名字）；
#   2. 上游精确匹配：glm-5.3-flashxx / glm-5.3-flashX 均被 4001
#      "param is invalid" 拒绝——若按前缀或大小写不敏感解析，这两个不会死；
#   3. 连续多次 200 且回真实 usage，自述为 Z.ai GLM 系。
# 注意 zcode 通道对同一模型返回 1311「套餐暂未开放」，别被名字相近误导：
# 两个通道是各自独立的授权，这里能通不代表 zcode 也能通。
#
# deepseek-v4.1-flash（2026-09-30 补录）：与 flashx 同一批漏收——源码无映射、
# 原样透传、上游已放行。它是新一代视觉模型（原生读图 + 1M ctx，上一代
# DeepSeek-V4-Pro 不支持图片输入）。
# **它确实是 V4.1 权重而不是 V4-Flash**（名字被上游接受 ≠ 服务的真是这个
# 模型，还得靠能力指纹区分——self-report 不可靠，V4-Flash 会自称
# "deepseek-chat"）。判定试验（各 5 张纯色 1x1 PNG 问颜色）：
#   deepseek-v4.1-flash  5/5 全对（红/绿/蓝/黄/青），且能读图答题；
#   deepseek-v4-flash    1/5，唯一"对"的那次是把固定幻觉"蓝色"撞上了蓝图；
#                        去掉图片它也答"蓝色"，直接问则承认「无图」。
# 若这个名字背后真是 V4-Flash 权重，视觉表现应与对照组一样烂——它没有。
# 另：上游对该名**精确匹配**（deepseek-v4.1 / v41 / 大写变体 / -flashx
# 全部 4001），说明走的是独立路由而非别名模糊匹配。
# Work 通道（solo_work_lite，即文本协议回落时经 ~/.ethan/trae_work.json
# 转投的那条）未实测——native chat_v3 已通，用不上；**不要**凭猜测往
# _WORK_FUNCTION_OVERRIDE 加条目，真失败时让它诚实地 4001 冒出来。
MODEL_IDS: list[str] = [
    "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx",
    "deepseek-v4.1-flash", "doubao-seed-evolving", "kimi-k3",
    "doubao-seed-2.1-pro", "deepseek-v4-pro", "qwen3.8-max",
    "doubao-seed-2.1-turbo", "minimax-m3", "kimi-k2.6", "glm-5.1",
    "step-5", "doubao-seed-code",
    # 2026-10-12 probe 实测收录（见下注）
    "mimo-v2.6-flash", "mimo-v2.6-pro", "qwen-3.7-plus",
    "kimi-k2.8-preview", "qwen3.8-flash",
    # 2026-10-25 probe 实测收录（来源＝客户端「模型倍率」面板 + 目录接口）。
    # kimi-k3.1-pro 目录可见、但本机两个 CN 账号实测都回 1005（extra.plan=1，
    # 会员档位不足）——名字与倍率照面板收，能不能调由上游按账号诚实裁决。
    "kimi-k3.1-pro", "minimax-m3.1-flash",
    "glm-5.2", "deepseek-v4-flash-official", "deepseek-v4-pro-official",
    # 2026-11-17 面板与目录（get_detail_param）同步收录：目录 id=name=qwen4-max
    # （rate=0.69），面板带「会员档位不足」灰锁，本机 CN 账号 native chat_v3
    # 实测回 1005（extra.plan=1，同 kimi-k3.1-pro）——名字与倍率照面板/目录收，
    # 能不能调由上游按账号诚实裁决。
    "qwen4-max",
    # 2026-11-23 get_detail_param 新增条目（rate=1.91，全目录最贵；200k 上下文、
    # 多模态）。本机两个 CN 账号实测 1005（extra.plan=1，同上）——按既有约定
    # 「目录可见即收录、可用性交给真请求裁决」照收。
    "kimi-k3.1-pro-highspeed",
    # 2026-11-24 收录。四个 CN 账号（含付费 Ethan1）native chat_v3 实测全部 200
    # 出流，读图也验过（512px 纯蓝图答「深蓝色」）。
    #
    # ⚠ 请求体**不能带 config_name**，否则上游回 1005「套餐权益不足」——看着像
    # 账号权限问题，实际是那个历史字段的锅，见 native_tools._NATIVE_NO_CONFIG_NAME。
    #
    # 用户 2026-11-24 明确要求：5.4 与 5.3 家族**并存**，不许代际收敛顶掉 5.3。
    # 见 provider._COEXIST_GENERATIONS。
    "glm-5.4",
    # 2026-12-04 用户面板截图 + 目录刷新双证：MiniMax-M4 上架，同日上游把
    # minimax-m3.1-flash 从目录移除。M4 实测单轮/读图/工具调用全通（chat_v3
    # 默认档即可，不进 _WORK_FUNCTION_OVERRIDE）。
    "minimax-m4",
    # 2026-12-27 v5/generate 通道实测收录（Ethan1 会员 Lite）：
    # kimi-k3.2-flash（1.8s 出流）、minimax-m4-highspeed、deepseek-v4.1-flash-1214、
    # doubao-seed-2.2-turbo 全部 200 出流。后两者 solo_agent_lite 会 500
    # 「V5 request failed」，需 solo_agent_remote（v5_chat 自动翻转并记住）。
    "kimi-k3.2-flash",
    "minimax-m4-highspeed",
    "deepseek-v4.1-flash-1214",
    "doubao-seed-2.2-turbo",
]

#: 上游目录里**已不再对外展示**的旧 config_name -> 当前对外 id。
#:
#: 2026-12-04：上游目录里 Step-5 那条的 ``config_name`` 仍是
#: ``step-5-preview``，只有 ``display_name`` 改成了 ``Step-5``——而
#: ``refresh_models`` 的 ``known`` 只认 :data:`MODEL_IDS` 里的名字。step-5
#: 进了底表、step-5-preview 不在，就会被当成「未知新名字」走
#: ``_verify_candidates`` 探测后收进 ``_discovered``，于是 /v1/models 里冒出
#: 第二条 ``step-5-preview``（还带着 ``name: "Step-5"``）。用户点一次「刷新
#: 目录」就复现，正是「被引流到 preview」那个症状。
#:
#: 这张表让刷新侧把旧 config_name 归一到当前对外 id：**不进** ``_discovered``。
#: 判定按上游 config_name（小写归一）而非展示名——展示名客户端随时会改。
#:
#: ⚠ 只登记「对外已改名、旧名不再展示」的条目。别把正常模型塞进来：那会让
#: 它永远拿不到目录下发的倍率与上下文元数据，退化成静态底表值。
CATALOG_SUPERSEDED: dict[str, str] = {
    "step-5-preview": "step-5",
}

# 模型积分倍率：整理自知识库《模型及成本整理-workbuddy-trae-含选用建议》
# （2026-09-05 版，WorkBuddy 定价截图）。别名（如 deepseek-v4-flash）由
# models() 按 MODEL_MAP 解析到内部名后取同一倍率。
# glm-5 / glm-5-turbo / glm-5.1 / kimi-k2.6 官方最新价目已下架，未收录。
# glm-5.3-flashx / deepseek-v4.1-flash：2026-09-30 由用户从 WorkBuddy 客户端
# 「模型倍率」面板截图取得（x0.31 / x0.08）。同图里 glm-5.3-flash x0.06 /
# kimi-k3 x1.83 / minimax-m3 x0.26 / qwen3.8-max x1.50 与本表完全吻合，口径一致。
# 注意同图部分旧模型与本表有小差（glm-5.3 / glm-5.2 显示 0.39、DeepSeek-V4-Flash
# 显示 0.10，均带「会员5折」徽章；V4-Pro 带「闲时折扣」徽章）——疑似促销期浮动，
# 本表维持知识库原值未动；若要跟价需定期截图更新，静态表追不动动态折扣。
# 2026-10-06 用户从客户端「模型倍率」面板截图全量跟价：Seed 系四档大动
# （Evolving / 2.1-Pro 0.77→0.08 带「限时 1 折」徽章；2.1-Turbo 0.10→0.20、
# Seed-Code 0.03→0.06 带「专属补贴」徽章）——促销/补贴价，回原价时以最新
# 截图为准再跟。面板里 Seed-2.1-Pro 显示为「Seed-2.1-Pro-0915」（带日期
# 后缀的版本名）；转发 config_name 维持实测通过的 Doubao-Seed-2.1-Pro，
# 若哪天上游只认带后缀的新名（4001）再实测补映射，**勿凭截图改名**。
# Step-5(x0.48)：用户确认上游新上架，同批收录（倍率同图）。
# 2026-10-07 probe 补实测：config_name 是**全小写 step-5-preview**（原样透传、
# 无 MODEL_MAP 映射）——大写 Step-5-Preview / Step5-Preview / Step-5.5-Preview
# 全部 4001 "param is invalid"（收录当天只进了倍率表、聊天没实测，首次转发即
# 4001 就是这么来的）。与 deepseek-v4.1-flash 同款「上游精确匹配小写字面量」，
# **不得**凭面板显示名加大写映射——那会把能用的名字改死。
# 2026-12-04 复测推翻上面这段：上游已直接接受 ``step-5``（native + work 两路
# 出流，同一份权重 ep-20261130222440-s2fjg），对外名随之改成 step-5、
# step-5-preview 从目录移除。小写那段的**结论**（别照面板显示名加大写映射）
# 仍然成立——现在 step-5 也是全小写才通。
# 2026-10-12 面板更新后 probe 补实测收录 5 个：mimo-v2.6-flash / mimo-v2.6-pro /
# qwen-3.7-plus（**带连字符**——qwen3.7-plus 精确匹配 4001，上游只认连字符名）
# 三个 solo_work_lite 直通；kimi-k2.8-preview / qwen3.8-flash 两个 solo_work_lite
# 4001、chat_v3 出流（进覆盖表）。仍拒收：qwen3.7-plus(无连字符) / kimi-k2.8 /
# 大写变体全 4001——名字以实测为准，勿照面板显示名抄。
MODEL_CREDITS: dict[str, str] = {
    # 2026-12-04 面板跟价：新增 MiniMax-M4（0.26×，与上游目录刷新拿到的
    # consumption_rate 一致）。同日目录刷新显示上游已下架 minimax-m3.1-flash
    # （removed 列表），这里不手工删——代际收敛会把它从列表摘掉，点名仍可调，
    # 库里那条历史倍率也还能对上老日志。
    "minimax-m4": "x0.26",
    # 2026-11-01 用目录接口（get_detail_param 的 consumption_rate 当前值）重核
    # 全表。Seed 两档的「限时 1 折」促销已于 **2026-10-15 23:59 到期**
    # （activity_discount.limited.end_at=1792079940，今天已过），current 回到
    # 原价 0.8——底表停在促销值 0.08 会让日志里的倍率标签和积分估算一起少算
    # 十倍，故跟到 0.80。glm-5.3-flash 0.06→0.08、deepseek-v4.1-flash
    # 0.08→0.06（基价 0.16→0.12，五折后 0.06）同为目录当前值。
    # 2026-11-05 用户「模型倍率」面板截图跟价：同图 5 项里 4 项与本表一致
    # （Seed-Evolving 0.80 / GLM-5.3-Flash 0.08 / GLM-5.3-FlashX 0.31 /
    # DeepSeek-V4.1-Flash 0.06），**只有 glm-5.3 0.39→0.58**（仍带「会员 7.5 折」
    # 徽章）；0.58 正是本表注释里记的「原价档」（0.39 是补贴档、0.78 是另一
    # 会员档），本次上的是原价档，故跟它。徽章写 7.5 折、实付 0.58 对应原价
    # ≈0.77，与该档 0.78 自洽。面板价随档位/活动浮动，以最新截图为准。
    "doubao-seed-evolving": "x0.80",
    "doubao-seed-2.1-pro": "x0.80",
    # turbo / seed-code / glm-5.3 上游按**会员档位**分桶（同一份目录，订阅会员
    # 五折、走补贴的账号半价）：本机两个 CN 号实测 turbo 0.10/0.20、
    # seed-code 0.03/0.06、glm-5.3 0.39/0.78。静态表只放得下一个值，原先维持
    # 人工核过的补贴档 0.39；2026-11-05 面板截图跟价到 **0.58**（见下），
    # 未按账号分叉——真要分叉得改成 per-account 表，不值得为展示倍率动结构。
    # 2026-11-17 面板跟价：turbo 0.20→0.10、seed-code 0.06→0.03（同带
    # 「会员 2.5 折」徽章，两个账号档位一致，不再像上次那样分叉）。
    "doubao-seed-2.1-turbo": "x0.10",
    "doubao-seed-code": "x0.03",
    "step-5": "x0.48",
    "glm-5.3-flash": "x0.08",
    "glm-5.3-flashx": "x0.31",
    "glm-5.3": "x0.78",
    "deepseek-v4.1-flash": "x0.06",
    "kimi-k3": "x1.83",
    # deepseek-v4-pro（非 -Official）已不在目录里（config_switch=False 或
    # is_invisible），保留旧值只为历史行/客户端点名时取倍率。
    # 2026-12-01 面板截图跟价：0.72→0.36（「闲时折扣」半价，与 -Official
    # 那条同价同口径——见下方 deepseek-v4-pro-official 注释）。
    "deepseek-v4-pro": "x0.36",
    # 2026-11-17 面板：MiniMax-M3 显示 0.26（与旧值一致，补一句免得下次再疑）；
    # minimax-m3.1-flash 0.09 同面板一致。
    "minimax-m3": "x0.26",
    "qwen3.8-max": "x1.50",
    # 2026-10-12 用户从客户端「模型倍率」面板截图跟价/收录
    "mimo-v2.6-flash": "x0.06",
    "mimo-v2.6-pro": "x0.15",
    "kimi-k2.8-preview": "x0.98",
    "qwen3.8-flash": "x0.08",
    "qwen-3.7-plus": "x0.25",
    # 2026-10-25 用户从客户端「模型倍率」面板截图 + 目录接口 consumption_rate
    # 双向核对（kimi-k3 1.83 / minimax-m3.1-flash 0.09 / kimi-k3.1-pro 1.20 /
    # qwen3.8-max 1.50 等面板值与接口逐条吻合，故接口值可直接抄）：
    #   - kimi-k3.1-pro x1.20：面板带「会员档位不足」灰锁，见 MODEL_IDS 注；
    #   - minimax-m3.1-flash x0.09：native chat_v3 实测出流 + tool_calls 正常；
    #   - glm-5.2 x0.78 / deepseek-v4-flash-official x0.20 /
    #     deepseek-v4-pro-official x0.72：目录里 is_new 前就已上架（后者两条上游
    #     名为 `-Official` 后缀的独立条目）、此前漏收，三条均实测 200 出流
    #     （对外 id 统一小写；转发时按 MODEL_MAP 还原上游大写 config_name）。
    "kimi-k3.1-pro": "x1.20",
    "minimax-m3.1-flash": "x0.09",
    "glm-5.2": "x0.78",
    "deepseek-v4-flash-official": "x0.20",
    # -Official 的 V4-Pro 是**闲时折扣**（activity_discount 的 off_peak 分支）：
    # 每天 00:00-08:00 与 22:00-24:00 半价，0.72→0.36。表里放**折扣价**，与面板
    # 展示口径一致（面板显示的就是目录报告的「当前实付」consumption_rate）。
    # V4-Flash-Official 已不在本次目录里（config_switch/is_invisible 过滤掉了），
    # 无从核对，沿用旧值 x0.20 不动。
    "deepseek-v4-pro-official": "x0.36",
    # 2026-11-17 用户「模型倍率」面板截图 + CN 目录（get_detail_param）交叉核对：
    # Seed-2.1-Turbo 0.10（带「会员 2.5 折」徽章）、Seed-Code 0.03（同徽章）、
    # GLM-5.3 0.78、MiniMax-M3 0.26；DeepSeek-V4.1-Flash 0.06 与本表一致未动。
    # qwen4-max 在面板上是灰锁看不到数字，目录接口 consumption_rate 实测为 0.69
    # （同 qwen3.8-flash 一样是会员档位不足灰锁，能不能调由上游按账号裁决）。
    "qwen4-max": "x0.69",
    # 2026-11-23 CN 目录新增条目，consumption_rate 实测 1.91（全目录最贵，
    # 高于 kimi-k3 的 1.83）。与 kimi-k3.1-pro 同状态：名字有效、本机账号
    # 1005 档位不足。
    "kimi-k3.1-pro-highspeed": "x1.91",
    # 2026-11-24：用户「模型倍率」面板显示 GLM-5.4 为 0.69x（带「订阅优先」徽章），
    # 与 codebuddy 侧同值。CN 目录 consumption_rate 报 0.78，以面板为准。
    # 2026-12-01 面板截图跟价：0.69→0.78——「订阅优先」徽章没再出现，
    # 面板与目录 consumption_rate 原值一致了，跟面板。
    "glm-5.4": "x0.78",
    # 2026-12-27 v5/generate 实测收录（倍率来源：客户端 state.vscdb model_list_map
    # features.consumption_rate.data.rate）：kimi-k3.2-flash 0.13、
    # minimax-m4-highspeed 0.75、deepseek-v4.1-flash-1214 0.06（闲时半价）、
    # doubao-seed-2.2-turbo 0.05（会员 2.5 折）。
    "kimi-k3.2-flash": "x0.13",
    "minimax-m4-highspeed": "x0.75",
    "deepseek-v4.1-flash-1214": "x0.06",
    "doubao-seed-2.2-turbo": "x0.05",
    # glm-5.3 面板 0.39（带「会员5折」徽章，原 0.40 小差）；deepseek-v4-flash
    # 0.10（「闲时折扣」）不进表——内部目录只有 deepseek-v4.1-flash
}

#: v5/generate 的 ``run_context.agent.model_name`` 要发**展示名**（不是小写 id）。
#: 只有与 id 不同（大小写以外）的才列；缺省用 id 本身。
V5_MODEL_DISPLAY_NAMES: dict[str, str] = {
    "kimi-k3.2-flash": "Kimi-K3.2-Flash",
    "minimax-m4-highspeed": "MiniMax-M4-Highspeed",
    "deepseek-v4.1-flash-1214": "DeepSeek-V4.1-Flash-1214",
    "doubao-seed-2.2-turbo": "Seed-2.2-Turbo",
    "kimi-k3": "Kimi-K3",
    "glm-5.4": "GLM-5.4",
    "glm-5.3": "GLM-5.3",
    "doubao-seed-code": "Doubao-Seed-Code",
    "deepseek-v4.1-flash": "DeepSeek-V4.1-Flash",
}

#: 目录刷新抄回来的展示名（`_discovered[mid]["display_name"]` 的来源之一）。
#: 与 ``V5_MODEL_DISPLAY_NAMES`` 分开：这是运行期数据，刷新覆盖。
DISCOVERED_DISPLAY_NAMES: dict[str, str] = {}

# 支持图片输入的模型（内部 config_name 口径）。
# 这些模型上游 llm_utils_chat 接受 OpenAI 风格 image_url（data URL）block。
#
# 注意：Trae 目录里的 DeepSeek-V4-Flash / V4-Pro **不支持**图片输入；
# 带图片能力的是新一代 deepseek-v4.1-flash（2026-09-30 实测收录：5 张纯色
# 1x1 PNG 问颜色 5/5 全对，且对照组 deepseek-v4-flash 确认读不了图——
# 判定过程见上方注释）。注意内部名是**全小写**
# ``deepseek-v4.1-flash``，大写 DeepSeek-V4.1-Flash 会被上游 4001。
# 若声明与实际不符，会导致 /v1/models 把纯文本模型报成可读图，客户端盲发
# 图片 → 上游 4001。
#
# 反向的漏报同样有害：未声明时 /v1/models 报 input_modalities=["text"]，
# 外部客户端（agent/IDE）据此自行判断（典型做法是按模型名匹配关键词）会
# 误剥图片，表现为「不支持读图」——即使模型本身支持。
#
# 未在此列表中的模型一律按不支持处理（保守）。
MODEL_SUPPORTS_IMAGES: set[str] = {
    "deepseek-v4.1-flash", "glm-5.4", "minimax-m4",
    "kimi-k3.2-flash", "minimax-m4-highspeed",
    "deepseek-v4.1-flash-1214", "doubao-seed-2.2-turbo",
}

# 实测计价（2026-09-30，官方「使用记录」对账法）：模型 -> (输入单价, 输出单价, 校准倍率)。
# 单价单位：积分/token，是**校准时刻的绝对值**（已含当时倍率与折扣）。
#
# 估算式：credits ≈ (in_rate×P + out_rate×C) × 当前倍率 / 校准倍率
# 「当前倍率」取 MODEL_CREDITS（人工跟官方倍率面板的那张表）——面板调价时
# 只改 MODEL_CREDITS，估算自动等比跟进，**不用重跑对账、不用改代码**。
# 元组第三项「校准倍率」是解单价当日 MODEL_CREDITS 的值（现为 x0.31/x0.08），
# 必须与校准时的面板值一致；哪天重跑对账，单价与校准倍率要**成对**更新。
# 注意：单看倍率比值无法区分「上游调倍率」与「上游调基价/折扣起止」——前者
# 估算自动跟对，后者会跟错（按比例缩放），偏差大到对不上账单时重跑对账即可。
#
# 背景：MODEL_CREDITS 的「100×倍率/1M 总 tokens」公式对这两个模型**不成立**——
# 官方真实计费对输入/输出分开计价（out ≈ 4×in），按面板倍率线性折算会差约 9 倍
# （flashx 247 tokens 官方收 0.07，公式只算出 0.008）。上表 x0.31/x0.08 保留作
# 目录展示（官方面板相对倍率），**积分估算走本表**。
#
# 测法：构造「大输入小输出」+「小输入大输出」各一条，与官方账单积分构成二元
# 方程组解出单价；再用其余官方记录回代验证——9 条命中 8 条（唯一偏差 0.0753
# vs 0.07，骑在舍入边界上，上游疑似 floor 而非 round）。
# 附带发现：
# - deepseek-v4.1-flash 在官方账单挂在「DeepSeek-V4-Flash 正式版」名下（计费
#   产品族归属，不代表权重是 V4——能力指纹已证是 V4.1）；
# - 面板 x0.08 带「会员5折」徽章；若按未折价 0.16 归一，两模型隐含基价接近
#   （in ≈2.1~2.6e-4、out ≈8.7~9.1e-4 /token/倍率）——猜测 5 折在账单外补偿，
#   未证实，勿当结论引用。若某天徽章消失、面板翻回 0.16，等比缩放会把估算
#   翻倍：真打折结束则跟对，若只是徽章口径变化则跟错（届时对账见真章）；
# - 断连的请求上游照常计费（实测一次 RemoteDisconnected 仍出账 2.16），对账时
#   注意本侧 metrics 没有它的 token 记录。
# 局限：in 价未细分缓存命中折扣（Claude Code 类大缓存流量会被高估），待有缓存
# 账单样本再拆。其余 trae 模型仍走倍率公式（其校准为 2026-09-05，若有偏差可用
# 同法复测）。
MEASURED_CREDIT_RATES: dict[str, tuple[float, ...]] = {
    # 元组两种形状（向后兼容，按长度分派）：
    #   (输入价, 输出价, 校准倍率)              —— 不分缓存，全部输入按全价
    #   (未命中输入价, 输出价, 校准倍率, 命中输入价)
    #
    # 2026-10-12 二次对账（Claude Code 长会话流量，官方账单 02:57-02:58 的
    # 16 条 vs 本侧 metrics 同窗口逐条比价）：官方单条 2.04~2.33，对 prompt
    # 87k→95k / comp 38→1663 均不敏感；旧单价（7.98e-5/2.81e-4，2026-09-30
    # 校准）在该形态下估算 ~7.3/条，高出官方 3.4 倍。二元最小二乘重解：
    # in=2.351e-5（0.30x）、out=7.242e-5（0.26x）——两价同比缩 ~0.28，
    # 方向与「旧校准样本无缓存流量、本次全是大缓存会话」一致。
    #
    # 2026-11-05 用户从官方「使用记录」截图 12 条实测积分逐条对账（DeepSeek-V4
    # 1-Flash，72k→79k 连续增长的 agent 长会话）：旧表把整个 prompt 按全价算，
    # 合计估 37.05 / 实扣 4.46（**高估 8.3 倍**）。关键发现是**上游确实按缓存
    # 计费**，只是 `token_usage` 里的 `cache_read_input_tokens` 恒为 0（实测 80k
    # prompt 连发、固定 session_id、原生 chat_v3 通道全是 0，字段有但不上报）。
    # 于是改按「**会话增量**」近似缓存命中：同账号同模型上一条 prompt 是 P0，
    # 本次 P，则未命中 = max(P-P0, 0)、命中 = P - 未命中（见 estimate_credit）。
    # 三档联合最小二乘（12 条全用）解出 miss=39.93/M、hit=0.835/M、out=158.73/M，
    # 回代 12 条合计 4.46 对 4.46、逐条残差 ≤0.005。
    #
    # 注意：增量口径假设「prompt 增长即会话延续」。并行多会话交错时会把命中算
    # 少（高估），但相比过去一刀切全价（全量实测高估 ~16.7 倍）仍是质变；真遇到
    # 上游开始上报 cache_read，则优先用上游值（estimate_credit 已按此分支）。
    "glm-5.3-flashx": (2.351e-5, 7.242e-5, 0.31),
    # 单价是**实测当日倍率 x0.06 下的绝对值**，故校准倍率必须写 0.06（不是旧
    # 注释里的 0.08）——写错会被 estimate_credit 再乘一次 0.06/0.08=0.75，
    # 估算整体低 25%（本次改表时就踩过）。三值换算成每 M：39.93 / 158.73 / 0.835。
    "deepseek-v4.1-flash": (3.993e-5, 1.5873e-4, 0.06, 8.35e-7),
}

# 部分模型在 solo_work_lite function 下不可用（服务端 4001），需改用 chat_v3。
# 实测（2026-09-03）：glm-5.1 / Doubao-Seed-Code 仅在 chat_v3 下可路由；
# glm-5.3-flash 同理——solo_work_lite 报 4001 "param is invalid"，
# chat_v3 正常出流（会话 s_20260903_2108_4190 即踩此坑）。
_WORK_FUNCTION_OVERRIDE: dict[str, str] = {
    "glm-5.1": "chat_v3",
    "Doubao-Seed-Code": "chat_v3",
    "glm-5.3-flash": "chat_v3",
    # 2026-10-12 probe：solo_work_lite 4001、chat_v3 出流
    "kimi-k2.8-preview": "chat_v3",
    "qwen3.8-flash": "chat_v3",
}

# 海外（global）的同款表。实测（2026-10-06）：GPT-5.6 系 / GLM / Kimi-K2.x /
# MiniMax 在 solo_work_lite 下 4001「param is invalid」、chat_v3 正常出流；
# GPT-6 系（sol/luna）/ GPT-5.x / kimi-k3 走 CN 同款默认 solo_work_lite 即可，
# 不进此表。两区的 function 绑定**互不通用**（CN 的 glm-5.3-flash 在
# solo_work_lite 4001，海外同名不存在；海外 glm-5.2 需要 chat_v3 而 CN 同名
# 不需要），所以按区域分表，取用走 work_function_override()。
#
# 只服务文本兜底通道（transport._send_trae_work_chat，默认 solo_work_lite）；
# **native 主通道不分表**（native_tools 固定 function=chat_v3）——2026-10-06
# 复测 chat_v3 对 gpt-6-sol / kimi-k3 亦 200 出流（gpt-5.6 系本就需要
# chat_v3），海外已收录模型在 chat_v3 下广谱可用，native 直通无回落。
#
# 【2026-10-07 更新】GPT-6 系（sol/luna）的 solo_work_lite 也整体 4001 了
# （文本兜底连非流式都被拒），且 chat_v3 的**流式**请求被上游整体拒绝
# （同 body 非流式 200，非频率限制——100+ 次请求按 stream 标志完美二分）。
# 海外模型现全靠 native chat_v3 非流式兜底：流式被拒时 provider 自动降级
# 非流式重试（见 provider._stream 的 4001 分支），文本协议只作最后防线。
_WORK_FUNCTION_OVERRIDE_INTL: dict[str, str] = {
    "gpt-5.6-sol": "chat_v3",
    "gpt-5.6-terra": "chat_v3",
    "gpt-5.6-luna": "chat_v3",
    "glm-5.2": "chat_v3",
    "minimax-m3": "chat_v3",
    # 2026-10-12 实测：solo_work_lite 4001、chat_v3 出流
    "gpt-5.5": "chat_v3",
    "gpt-6-astra": "chat_v3",
}


def work_function_override(region_key: str) -> dict[str, str]:
    """该区域的 Work function 覆盖表（未收录的模型走 solo_work_lite 默认）。"""
    if (region_key or "cn").strip().lower() == "global":
        return _WORK_FUNCTION_OVERRIDE_INTL
    return _WORK_FUNCTION_OVERRIDE

# ───────────────── 海外版（global）模型目录 ─────────────────
#
# 海外版是**另一套模型池**（Claude / GPT / Gemini 系为主），与上面 CN 表里的
# GLM / Doubao / Qwen 几乎不重叠，所以四张表都必须分开——CN 的 config_name、
# 分级、倍率、图片能力全是 CN 侧实测值，套到海外会两头出错（把海外没有的模型
# 报成可用 → 客户端请求后上游 4001；把海外模型漏报 → /v1/models 里看不见）。
#
# 这三张表只能由「拿海外账号真发请求」的结果填，不能照 CN 表推、也不能照
# 官网价目表抄——`deepseek-v4.1-pro` 就是反例（价目表上有、上游精确匹配拒绝）。
# 收录判据与 CN 侧一致：**上游认这个名字并回真实 usage**，必要时再补能力指纹。
# 表缺某个名字时模型名原样透传，上游不认就诚实地 4001 冒出来，
# 比猜一个名字糊弄过去好。
#
# 【2026-10-06 已填，probe 实录见下】
#
# 海外 config_name 全部为 2026-10-06 实测通过值（Work 凭证 + global 账号 +
# llm_utils_chat 端点，上游精确匹配 + 真实 reasoning/usage 才收录）。
# 两点与 CN 侧不同：
#
# 1. **海外端点要求 messages[].content 是内容块数组**（`[{"type": "text",
#    "text": ...}]`，Go 侧 `[]*idecopilot.LLMRawMessageContent`），纯字符串
#    直接 400 反序列化错——CN 两种都收。见 transport._intl_content_blocks。
# 2. **function 绑定与 CN 不同**：GPT-5.6 系 / GLM / Kimi-K2.x / MiniMax 在
#    CN 默认的 solo_work_lite 下 4001「param is invalid」，必须走 chat_v3
#    （与 CN 的 glm-5.1 同款现象）——见 _WORK_FUNCTION_OVERRIDE_INTL。
#    GPT-6 系（sol/luna）/ GPT-5.x / kimi-k3 则 solo_work_lite 直接可用。
#
# 反例记录（同日实测，三种 function 全 4001，**别再盲试**）：
#   （已推翻）`gpt-6-astra` 2026-10-06 曾记「三种 function 全拒」，实为
#   当日只试了 solo_work_lite 变体；2026-10-12 复测 chat_v3 出流，已收录。
#   `glm-5.3` / `glm-5.3-flash`（海外只有 GLM-5.2）；`deepseek-v4.1-flash` /
#   `DeepSeek-V4-Flash`；`gemini-3.1-pro-preview` / `gemini-3-flash-preview`；
#   `Seed-2.1-Turbo` / `Doubao-Seed-2.1-Turbo`。
# 上游对该端点的 model 名**精确匹配**（大小写/变体全 4001），与 CN 一致。
#
# 实测通但**用户决定不收录**（2026-10-06：模型太老）：`kimi-k2.7-code` /
# `kimi-k2.5` / `minimax-m2.7`（三者 chat_v3 均实测出流）；`gpt-5.2`（2026-10-07
# 用户点名移除：GPT-6/5.6 系在场没啥用）。别当漏收补回来。
MODEL_MAP_INTL: dict[str, str] = {}
MODEL_IDS_INTL: list[str] = [
    "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna", "gpt-6-astra",
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-5.5", "gpt-5.4", "kimi-k3", "glm-5.2", "minimax-m3",
]
# 海外是**美元额度制**（Basic 用量 $N/月；`premium_model_fast_request_limit`
# 只是快速请求档位的能力位，不是可花额度——用户 2026-10-25 纠正），没有 CN 的
# 积分倍率概念——留空，额度展示走 _quota_items 的海外分支（见 provider.py）。
MODEL_CREDITS_INTL: dict[str, str] = {}
# 图片能力未实测（probe 只发了纯文本）；空集 = 模型目录里不声明读图，
# 请求带图会被上游诚实拒绝，好过瞎声明。
MODEL_SUPPORTS_IMAGES_INTL: set[str] = set()

def model_tables(region_key: str = "cn"):
    """该区域的模型表（映射 / 模型目录 / 倍率 / 图片能力）。

    按 key **现取**模块级变量，不在导入时快照成列表：目录整体重新赋值时，
    调用方也会读取到最新配置。
    """
    if (region_key or "cn").strip().lower() == "global":
        return (MODEL_MAP_INTL, MODEL_IDS_INTL, MODEL_CREDITS_INTL,
                MODEL_SUPPORTS_IMAGES_INTL)
    return (MODEL_MAP, MODEL_IDS, MODEL_CREDITS, MODEL_SUPPORTS_IMAGES)


#: 目录刷新（「↻ 重新拉取」）抄回来的倍率：模型 id -> "x0.09" 这类展示串。
#: 只对 **CN** 生效——海外是次数制、没有倍率概念（见 MODEL_CREDITS_INTL）。
#: 与 ``MODEL_CREDITS`` 分开存：静态表是人工核过的底表（含活动/补贴备注），
#: 这里只放「上游 consumption_rate 原值」，两者由 ``credit_multiplier`` 合成，
#: 刷新不清空、重启即回底表（内存态，同 intl 的目录快照生命周期）。
DISCOVERED_CREDITS: dict[str, str] = {}


def credit_multiplier(region_key: str, model: str) -> str | None:
    """模型倍率的唯一取值口：刷新抄回的值优先，其次静态底表。

    ``model`` 可以是内部名或对外 id——两者在 ``MODEL_MAP`` 里成对出现时取同一
    倍率（与 ``models()`` 的别名口径一致）。大小写按上游 config_name 匹配，
    再退化到小写（DeepSeek-V4-Pro-Official 这类大写前缀别名）。
    """
    region = (region_key or "cn").strip().lower()
    model_map, _, credits, _ = model_tables(region)
    internal = model_map.get(model, model)
    for key in (internal, internal.lower()):
        value = credits.get(key)
        if value:
            return value
        if region == "cn":
            value = DISCOVERED_CREDITS.get(key)
            if value:
                return value
    return None


def map_model_for(region_key: str, requested: str) -> str:
    """按区域解析外部模型名 -> 上游 config_name（未命中则原样透传）。"""
    return model_tables(region_key)[0].get(requested, requested)


def _map_model(requested: str) -> str:
    return MODEL_MAP.get(requested, requested)



_DEBUG_SENSITIVE_KEYS = {"raw", "body", "content", "messages", "token", "uid", "tool_calls", "arguments"}


def _debug_dump(event: str, **kwargs: Any) -> None:
    """WB_DEBUG_DUMP=1 时记录安全诊断摘要，绝不落请求或响应原文。

    惰性 import state 避免模块级循环依赖；失败静默（调试设施不能影响主流程）。
    保留敏感文本的长度和短哈希，供关联同一故障使用。
    """
    if not os.environ.get("WB_DEBUG_DUMP"):
        return
    safe: dict[str, Any] = {}
    for key, value in kwargs.items():
        if key in _DEBUG_SENSITIVE_KEYS:
            raw = str(value).encode("utf-8", errors="replace")
            safe[f"{key}_bytes"] = len(raw)
            safe[f"{key}_sha256"] = hashlib.sha256(raw).hexdigest()[:16]
        else:
            safe[key] = value
    try:
        from ..core.state import get_state
        get_state().write_log(event, **safe)
    except Exception:
        pass


# 等待上游期间的心跳间隔（秒）；0 = 关闭心跳。
# 背景：Trae 上游是「整段缓冲」模式——send_trae_chat 同步读完整个 SSE 才返回，
# 生成期间客户端收不到任何数据。长生成（深度 review 大报告等）会触发下游
# 单 chunk 超时（实测 Ethan _CHUNK_TIMEOUT=120s → 回合中止、落库空回复）。
# _stream 在等待时按此间隔发一条 reasoning_content 心跳提示，既喂饱下游
# 超时计时器（续命），又让下游 UI 知道中转还在等。45s 意味着 120s 超时窗口
# 内至少有 2 次心跳，单次 SSE 分包延迟也不会误杀；每条 ~30 字节，开销可忽略。
TRAE_HEARTBEAT_INTERVAL = max(0, int(os.environ.get("WB_TRAE_HEARTBEAT_INTERVAL", "45")))
# 首个或相邻两个真实语义事件之间的最长等待；协议注释/保活不算模型进展。
TRAE_SEMANTIC_TIMEOUT = max(1, int(os.environ.get("WB_TRAE_SEMANTIC_TIMEOUT", "180")))
# 非流式请求整读的总时长上限。urllib 的 timeout 只约束单次 socket 阻塞，
# 上游慢速滴字（keepalive/分块）时 read() 会被无限拖延（实测 PAT 挂过 17min
# 才 502、零输出）。到点主动断开回 504。取值权衡：traepat 非流式健康请求
# p99≈310s、max≈622s（thinking 模型长生成），默认 300s 会牺牲极少数超长
# 成功换取挂死下界；批量场景可调大。
TRAE_NONSTREAM_MAX_S = max(60, int(os.environ.get("WB_TRAE_NONSTREAM_MAX_S", "300")))


def _heartbeat_text(waited: int) -> str:
    return f"⏳ [trae 中转] 上游模型仍在生成，已等待 {waited}s（流保持存活）…"

