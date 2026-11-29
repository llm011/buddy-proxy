"""兼容旧导入路径；CDP WebSocket 实现已下沉到 core，供其它浏览器通道复用。"""

from buddy_proxy.core.cdp import WSClosed, _WS

__all__ = ["WSClosed", "_WS"]
