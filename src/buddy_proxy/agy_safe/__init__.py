"""agy-safe provider：基于官方未修改的 ``agy`` CLI 的多 profile 隔离通道。

红线约定（绝对不可违反）：
- 不读取/提取任何 OAuth token 或 Keychain 凭据；
- 不直连 ``cloudcode-pa.googleapis.com`` 等上游私有接口；
- 不伪造 User-Agent / 客户端指纹，不修改/patch ``agy`` 二进制；
- 每个账号独占一个 profile 目录（``HOME=<profile_dir>`` +
  ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true`` + ``AGY_CLI_DISABLE_AUTO_UPDATE=true``
  + 顶层 ``--no-server``），绝不触碰主 macOS Keychain 登录态。
"""
