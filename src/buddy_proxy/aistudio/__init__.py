"""Google AI Studio（Gemini 官方 API key）通道 —— ``aistudio``。

与同仓库的 :mod:`buddy_proxy.gemini`（``gemini-cli``，OAuth Code Assist **免费额度**，
打 ``cloudcode-pa.googleapis.com/v1internal``）是**两条不同的路**：

- 本通道用 AI Studio 签发的 **API key**（``x-goog-api-key``），打
  ``generativelanguage.googleapis.com/v1beta``，**按次计费**（账户余额扣费）。
- 协议同为 Gemini 原生 ``contents`` 形状，所以请求/响应转换直接复用
  :mod:`buddy_proxy.gemini.convert`，不另写一套。

模型对外名**带 ``aistudio/`` 前缀**（如 ``aistudio/gemini-4-hydrogen``）：
``gemini-4-hydrogen`` 这个裸名同时被 antigravity / copilot 声明，裸名请求会先落到
它们身上（antigravity 是免费额度）——用户以为在花 AI Studio 的钱、实际走错通道。
前缀路径在 ``forward_chat`` 里直接命中，不经过裸名匹配。
"""
