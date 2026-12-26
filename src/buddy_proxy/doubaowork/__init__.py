"""豆包工作（DoubaoWork）多模型 **纯 HTTP 直连** 渠道 —— 子包说明。

与老的 ``buddy_proxy.doubao``（CDP 驱动豆包工作 App 内置 Chromium）不同：

- 本渠道自己用 stdlib ``urllib`` 直接 POST ``https://www.doubao.com/chat/completion``，
  **不依赖浏览器进程 / CDP 在线**；
- 通过 ``model_item_key``（``person-*`` / 数字 / ``ap/*``）路由到豆包工作模式下的
  多模型（DeepSeek / Kimi / GLM / 豆包 …）；
- 凭据是豆包登录态 Cookie（``sessionid`` 等），从本机豆包桌面端一次性导入后落盘到
  ``~/.buddy-proxy/doubaowork/accounts/``，支持多账号池 + 失效/限流自动切换。

模块划分：

- ``catalog``   —— 静态模型目录 + 给定 ``model_item_key`` 的解析
- ``protocol``  —— 请求体构造 + SSE 事件解析 + 文本/思考提取
- ``credentials`` —— Cookie 账号池（导入 / 读取 / 标记失效）
- ``client``    —— 纯 HTTP 会话（请求 / 流式读取 / 错误分类 / 账号轮换）
- ``provider``  —— ``BaseProvider`` 实现（路由、协议转换、健康信息、额度）
"""

__all__ = ["DEFAULT_BOT_ID"]

#: 豆包网页/桌面端默认 bot id（与 CDP 通道、官方 CLI 一致）。
DEFAULT_BOT_ID = "7338286299411103781"
