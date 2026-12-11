"""Behavior tests for core unknown-plugin inspection."""

from __future__ import annotations

from pixfabrica_core.clips import RenderJob
from pixfabrica_core.composition.registry import register_clip_type
from pixfabrica_core.composition.unknown import (
    UnknownPluginRef,
    UnknownProjectSetting,
    find_unknown_plugins,
    format_unknown_plugins_error,
)
from pixfabrica_std.background.solid_background import SolidBackground


def _base_job(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "title": "Unknown test",
        "description": "Test",
        "width": 640,
        "height": 360,
        "fps": 24,
        "duration": 2,
        "tracks": [],
        "sounds": [],
    }
    payload.update(overrides)
    return payload


def test_find_unknown_plugins_detects_clips_effects_and_settings() -> None:
    register_clip_type(SolidBackground)
    job = RenderJob.model_validate(
        _base_job(
            tracks=[
                {
                    "clip_type": "std-skia-track",
                    "id": "track-1",
                    "effects": [{"effect_type": "missing-track-fx", "id": "tfx1"}],
                    "clips": [
                        {
                            "clip_type": "std-solid-background",
                            "id": "bg-1",
                            "effects": [{"effect_type": "missing-clip-fx", "id": "cfx1"}],
                        },
                        {"clip_type": "missing-clip", "id": "c-2"},
                    ],
                }
            ],
        )
    )
    job = job.model_copy(
        update={
            "theme": UnknownProjectSetting(id="t1", raw_setting_type="missing-theme"),
            "typography_setting": UnknownProjectSetting(id="ty1", raw_setting_type="missing-typo"),
        }
    )

    unknowns = find_unknown_plugins(job)
    assert unknowns == [
        UnknownPluginRef("setting", "missing-theme"),
        UnknownPluginRef("setting", "missing-typo"),
        UnknownPluginRef("effect", "missing-track-fx"),
        UnknownPluginRef("effect", "missing-clip-fx"),
        UnknownPluginRef("clip", "missing-clip"),
    ]
    assert format_unknown_plugins_error(unknowns) == (
        "unknown clip type(s): missing-clip; "
        "unknown effect type(s): missing-clip-fx, missing-track-fx; "
        "unknown project setting(s): missing-theme, missing-typo"
    )


def test_find_unknown_plugins_empty_for_known_job() -> None:
    register_clip_type(SolidBackground)
    job = RenderJob.model_validate(
        _base_job(
            tracks=[
                {
                    "clip_type": "std-skia-track",
                    "id": "track-1",
                    "clips": [{"clip_type": "std-solid-background", "id": "bg-1"}],
                }
            ]
        )
    )
    assert find_unknown_plugins(job) == []
    assert format_unknown_plugins_error([]) == ""
