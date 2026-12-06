"""``aistudio`` 的注册壳。

**为什么单独一个包**：``buddy_proxy.aistudio``（上游转发）和这个壳必须在
**同一个包名**下，``forward_chat`` 的显式前缀路由才认得出：那边是

    prefix, real_model = model.split("/", 1)
    if prefix in providers:      # 这里的 providers 键由壳的 id 决定
        provider = providers[prefix]

而 ``provider.id`` 必须是纯净的 ``aistudio``，才能让裸名 ``gemini-4-*`` 在
``_resolve_auto`` 里**看起来跟 antigravity 一模一样**（没有任何含 ``aistudio``
的子串可被误匹配）——测试 ``tests/test_aistudio_proxy.py`` 专门拿真实的
``forward_chat`` 锁住这一点，避免「注册壳改了包名，裸名路由又悄悄跑回来」。

所以：``buddy_proxy.aistudio`` = 上游转发实现，``buddy_proxy.aistudio_proxy``
= 注册壳。两边的 id / name 必须一致，下面直接取过去，不复制字面量。
"""

from __future__ import annotations

from ..aistudio.provider import GeminiApiProvider as _Upstream


class AIStudioProvider(_Upstream):
    """转发逻辑一行不改，只把「对外身份」钉死，给启动注册用。"""

    id = "aistudio"
    name = "Google AI Studio (Gemini API key)"


__all__ = ["AIStudioProvider"]
