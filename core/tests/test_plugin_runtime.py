"""Behavior tests for core runtime plugin discovery, caching, and fallback registration."""

from __future__ import annotations

from pathlib import Path

import pytest

from pixfabrica_core.composition.effect_registry import _EFFECT_REGISTRY
from pixfabrica_core.composition.registry import _CLIP_TYPE_REGISTRY, _SETTING_REGISTRY
from pixfabrica_core.plugins import runtime as plugin_runtime
from pixfabrica_core.plugins.runtime import clear_loaded_plugins_cache, ensure_plugins_loaded


@pytest.fixture(autouse=True)
def _reset_runtime_cache():
    clear_loaded_plugins_cache()
    yield
    clear_loaded_plugins_cache()


def test_ensure_plugins_loaded_caches_disk_scan_and_refreshes_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_discover = plugin_runtime.discover_plugins
    calls = 0

    def counting_discover(plugins_dir: Path | None = None):
        nonlocal calls
        calls += 1
        return real_discover(plugins_dir)

    monkeypatch.setattr(plugin_runtime, "discover_plugins", counting_discover)

    first = ensure_plugins_loaded()
    second = ensure_plugins_loaded()
    assert calls == 1
    assert first == second
    assert first.registered_count > 0
    assert not first.used_installed_fallback

    refreshed = ensure_plugins_loaded(refresh=True)
    assert calls == 2
    assert refreshed.registered_count == first.registered_count


def test_ensure_plugins_loaded_repopulates_cleared_registries_from_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_discover = plugin_runtime.discover_plugins
    calls = 0

    def counting_discover(plugins_dir: Path | None = None):
        nonlocal calls
        calls += 1
        return real_discover(plugins_dir)

    monkeypatch.setattr(plugin_runtime, "discover_plugins", counting_discover)

    ensure_plugins_loaded()
    assert calls == 1

    saved_clips = dict(_CLIP_TYPE_REGISTRY)
    saved_settings = dict(_SETTING_REGISTRY)
    saved_effects = dict(_EFFECT_REGISTRY)
    _CLIP_TYPE_REGISTRY.clear()
    _SETTING_REGISTRY.clear()
    _EFFECT_REGISTRY.clear()
    try:
        ensure_plugins_loaded(refresh=False)
        assert calls == 1
        assert "std-solid-background" in _CLIP_TYPE_REGISTRY
        assert "std-basic-themes" in _SETTING_REGISTRY
        assert _EFFECT_REGISTRY
    finally:
        _CLIP_TYPE_REGISTRY.update(saved_clips)
        _SETTING_REGISTRY.update(saved_settings)
        _EFFECT_REGISTRY.update(saved_effects)


def test_ensure_plugins_loaded_uses_installed_fallback_when_dir_empty(tmp_path: Path) -> None:
    saved_clips = dict(_CLIP_TYPE_REGISTRY)
    saved_settings = dict(_SETTING_REGISTRY)
    saved_effects = dict(_EFFECT_REGISTRY)
    _CLIP_TYPE_REGISTRY.clear()
    _SETTING_REGISTRY.clear()
    _EFFECT_REGISTRY.clear()
    try:
        loaded = ensure_plugins_loaded(tmp_path)
        assert loaded.discovered == ()
        assert loaded.failed == ()
        assert loaded.used_installed_fallback is True
        assert loaded.registered_count > 0
        assert "std-solid-background" in _CLIP_TYPE_REGISTRY
        assert "std-basic-themes" in _SETTING_REGISTRY
        assert _EFFECT_REGISTRY
    finally:
        _CLIP_TYPE_REGISTRY.update(saved_clips)
        _SETTING_REGISTRY.update(saved_settings)
        _EFFECT_REGISTRY.update(saved_effects)
