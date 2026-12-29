"""Site adapter registry for farm-agent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from adapters.base import (
    AdapterError,
    CaptchaDetectedError,
    DiscoveredTask,
    SessionLoggedOutError,
    SiteAdapter,
    StatusCheckResult,
    TaskExecutionResult,
)
from adapters.generic_web import GenericWebAdapter
from adapters.pr_social import PrSocialAdapter
from core.config import SiteConfig, normalize_site_key

ADAPTER_REGISTRY: dict[str, type[SiteAdapter]] = {
    "generic_web": GenericWebAdapter,
    "pr_social": PrSocialAdapter,
}


def register_adapter(site_key: str, adapter_cls: type[SiteAdapter]) -> None:
    """Register a SiteAdapter subclass under a normalized site key."""
    key = normalize_site_key(site_key)
    ADAPTER_REGISTRY[key] = adapter_cls


def list_adapters() -> list[str]:
    """Return sorted list of registered adapter site keys."""
    return sorted(ADAPTER_REGISTRY.keys())


def get_adapter_class(site_key: str) -> type[SiteAdapter]:
    """Lookup an adapter class by site key."""
    key = normalize_site_key(site_key)
    if key not in ADAPTER_REGISTRY:
        available = ", ".join(list_adapters()) or "(kosong)"
        raise KeyError(
            f"Adapter tidak terdaftar untuk situs {site_key!r} (key: {key!r}). "
            f"Adapter tersedia: {available}"
        )
    return ADAPTER_REGISTRY[key]


def create_adapter(
    site_key: str,
    site_config: SiteConfig,
    screenshots_dir: Path,
    **kwargs: Any,
) -> SiteAdapter:
    """Instantiate the registered adapter for a site."""
    adapter_cls = get_adapter_class(site_key)
    return adapter_cls(site_config=site_config, screenshots_dir=screenshots_dir, **kwargs)


__all__ = [
    "ADAPTER_REGISTRY",
    "AdapterError",
    "CaptchaDetectedError",
    "DiscoveredTask",
    "GenericWebAdapter",
    "PrSocialAdapter",
    "SessionLoggedOutError",
    "SiteAdapter",
    "StatusCheckResult",
    "TaskExecutionResult",
    "create_adapter",
    "get_adapter_class",
    "list_adapters",
    "register_adapter",
]
