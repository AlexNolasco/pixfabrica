"""Unified runtime plugin discovery, caching, and global registry population."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pixfabrica_core.composition.effect_registry import register_effect
from pixfabrica_core.composition.registry import register_clip_type, register_setting_type
from pixfabrica_core.plugins import plugin_clip_types
from pixfabrica_core.plugins.discovery import DiscoveredPlugin, FailedPlugin, discover_plugins

log = logging.getLogger("pixfabrica.core.plugins.runtime")

_BUILTIN_FALLBACK_PLUGINS: tuple[tuple[str, str], ...] = (
    ("pixfabrica_std", "pixfabrica-std"),
    ("pixfabrica_std_effects", "pixfabrica-std-effects"),
)


@dataclass(frozen=True, slots=True)
class LoadedPlugins:
    """Snapshot of discovered plugins and registration totals for a plugins directory."""

    discovered: tuple[DiscoveredPlugin, ...]
    failed: tuple[FailedPlugin, ...]
    registered_count: int
    used_installed_fallback: bool = False


@dataclass(frozen=True, slots=True)
class _CachedLoad:
    loaded: LoadedPlugins
    plugin_classes: tuple[type[Any], ...]


_cache_lock = threading.Lock()
_loaded_cache: dict[Path | None, _CachedLoad] = {}


def _cache_key(plugins_dir: Path | str | None) -> Path | None:
    if plugins_dir is None:
        return None
    return Path(plugins_dir).resolve()


def register_plugin_classes(plugin_class: type[Any]) -> int:
    """Register all clip types, project settings, and effects exposed by *plugin_class*."""
    count = 0
    for clip_cls in plugin_clip_types(plugin_class):
        register_clip_type(clip_cls)
        count += 1
    for cfg_cls in getattr(plugin_class, "project_settings", []) or []:
        register_setting_type(cfg_cls)
        count += 1
    for effect_cls in getattr(plugin_class, "effects", []) or []:
        register_effect(effect_cls)
        count += 1
    return count


def _load_installed_builtin_classes() -> list[type[Any]]:
    """Import built-in Plugin classes from installed packages when plugins/ scan finds none."""
    classes: list[type[Any]] = []
    for module_name, label in _BUILTIN_FALLBACK_PLUGINS:
        try:
            module = __import__(module_name, fromlist=["Plugin"])
            plugin_cls = module.Plugin
        except (ImportError, AttributeError):
            continue
        classes.append(plugin_cls)
        log.info("loaded installed fallback plugin %s", label)
    return classes


def clear_loaded_plugins_cache() -> None:
    """Clear cached plugin discovery snapshots (useful in tests and hot reloads)."""
    with _cache_lock:
        _loaded_cache.clear()


def ensure_plugins_loaded(
    plugins_dir: Path | str | None = None,
    *,
    refresh: bool = False,
) -> LoadedPlugins:
    """Discover plugins (cached unless *refresh=True*) and populate all core registries.

    On cache hits, disk scanning is skipped while cached plugin classes are still
    idempotently registered into the in-memory registries so callers always see
    a populated registry even if test fixtures cleared registry dicts.
    """
    key = _cache_key(plugins_dir)
    with _cache_lock:
        cached = None if refresh else _loaded_cache.get(key)
        if cached is not None:
            for plugin_cls in cached.plugin_classes:
                register_plugin_classes(plugin_cls)
            return cached.loaded

    discovered, failed = discover_plugins(key)
    for item in failed:
        log.warning("plugin load failed: %s - %s", item.package_name, item.error)

    plugin_classes: list[type[Any]] = [item.plugin_class for item in discovered]
    registered = 0
    for plugin_cls in plugin_classes:
        registered += register_plugin_classes(plugin_cls)

    used_fallback = False
    if registered == 0:
        fallback_classes = _load_installed_builtin_classes()
        for plugin_cls in fallback_classes:
            registered += register_plugin_classes(plugin_cls)
        if registered > 0:
            used_fallback = True
            plugin_classes.extend(fallback_classes)
    elif registered:
        log.info("registered %d plugin type(s) from %d plugin(s)", registered, len(discovered))

    loaded = LoadedPlugins(
        discovered=tuple(discovered),
        failed=tuple(failed),
        registered_count=registered,
        used_installed_fallback=used_fallback,
    )
    entry = _CachedLoad(loaded=loaded, plugin_classes=tuple(plugin_classes))
    with _cache_lock:
        _loaded_cache[key] = entry
    return loaded
