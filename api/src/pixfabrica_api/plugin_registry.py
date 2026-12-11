"""API facade over core runtime plugin discovery and registration."""

from __future__ import annotations

from pixfabrica_core.plugins.discovery import DiscoveredPlugin, FailedPlugin
from pixfabrica_core.plugins.runtime import ensure_plugins_loaded


def register_discovered_plugins(
    *,
    force: bool = False,
) -> tuple[list[DiscoveredPlugin], list[FailedPlugin]]:
    """Discover plugins and populate the global clip/setting/effect registries."""
    loaded = ensure_plugins_loaded(refresh=force)
    return list(loaded.discovered), list(loaded.failed)


def ensure_plugins_registered() -> None:
    """Ensure all discovered plugins are registered without rescanning disk on every call."""
    ensure_plugins_loaded(refresh=False)
