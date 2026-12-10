"""平台注册表。"""

from __future__ import annotations

from .base import PlatformAdapter

_REGISTRY: dict[str, type[PlatformAdapter]] = {}


def register(cls: type[PlatformAdapter]) -> type[PlatformAdapter]:
    if not cls.key:
        raise ValueError("PlatformAdapter subclass must define key")
    _REGISTRY[cls.key] = cls
    return cls


def get_platform(key: str) -> type[PlatformAdapter]:
    return _REGISTRY[key]


def available() -> list[str]:
    """按注册顺序返回已加载的平台。"""
    return list(_REGISTRY)
