"""MacCMS 平台适配器包 — 导入即注册 :class:`MaccmsAdapter`。"""

from __future__ import annotations

from ...core.registry import PlatformRegistry
from .adapter import MaccmsAdapter

# Side-effect: register the adapter on import.
PlatformRegistry.register(MaccmsAdapter())

__all__ = ["MaccmsAdapter"]
