"""Behavior tests for shared prepare_job_inputs, Compositor contract, and Skia+GL single draw."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

import pytest
import skia

from pixfabrica_core.audio.bus import AudioBusFrame
from pixfabrica_core.clips import JobInfo, RenderContext, RenderJob, TimeState
from pixfabrica_core.clips.visual import ClipSkia
from pixfabrica_core.composition.effect_def import EffectContext, GLEffect
from pixfabrica_core.composition.registry import register_clip_type, register_setting_type
from pixfabrica_core.graphics import Rect
from pixfabrica_core.theme.color import ColorPalette
from pixfabrica_core.theme.typography import FontPalette
from pixfabrica_renderer.compositor import Compositor
from pixfabrica_renderer.effect_pipeline import render_skia_clip_with_effects
from pixfabrica_renderer.prepare import prepare_job_inputs
from pixfabrica_std.background.solid_background import SolidBackground
from pixfabrica_std.config.basic_themes import BasicThemes, get_named_palette
from pixfabrica_std.config.default_typography import DefaultTypography


class _CountingSkiaClip(ClipSkia):
    clip_type: ClassVar[str] = "test-counting-skia"
    draw_calls: int = 0
    seen_overscans: list[float] = []

    def draw(self, ctx: RenderContext) -> None:
        self.draw_calls += 1
        self.seen_overscans.append(ctx.overscan)
        paint = skia.Paint(Color=skia.ColorRED)
        ctx.canvas.drawRect(skia.Rect.MakeWH(ctx.bounds.width, ctx.bounds.height), paint)


class _NoOpGLEffect(GLEffect):
    effect_type: ClassVar[str] = "test-noop-gl-effect"
    skip_in_preview: ClassVar[bool] = False

    def apply(self, ctx: EffectContext) -> None:
        pass


@dataclass
class _FakePlugin:
    plugin_class: type[Any]


def _job_with_theme_and_typography() -> RenderJob:
    register_clip_type(SolidBackground)
    register_setting_type(BasicThemes)
    register_setting_type(DefaultTypography)
    return RenderJob.model_validate(
        {
            "title": "Prepare Parity",
            "description": "Theme and typography parity",
            "width": 1280,
            "height": 720,
            "fps": 24.0,
            "duration": 2.0,
            "theme": {
                "setting_type": "std-basic-themes",
                "id": "theme-1",
                "theme": "rose",
                "variant": "light",
            },
            "typography_setting": {
                "setting_type": "std-default-typography",
                "id": "typo-1",
                "family": "Georgia",
                "mono_family": "Courier New",
            },
            "tracks": [
                {
                    "clip_type": "std-skia-track",
                    "id": "track-1",
                    "clips": [
                        {
                            "clip_type": "std-solid-background",
                            "id": "bg-1",
                            "color": "background",
                        }
                    ],
                }
            ],
            "sounds": [],
        }
    )


@pytest.mark.asyncio
async def test_prepare_job_inputs_resolves_theme_typography_and_contributors_in_both_modes() -> None:
    calls: list[bool] = []

    class _RecordingContributor:
        @classmethod
        def applies(cls, _job: RenderJob) -> bool:
            return True

        @classmethod
        def materialize(cls, _job: RenderJob, ctx) -> None:
            calls.append(ctx.for_preview)

    class _Plugin:
        job_asset_contributors = [_RecordingContributor]

    job = _job_with_theme_and_typography()
    expected_palette = get_named_palette("rose", "light")

    render_inputs = await prepare_job_inputs(
        job,
        width=1280,
        height=720,
        fps=24.0,
        for_preview=False,
        scale_typography_to_surface=True,
        discovered_plugins=[_FakePlugin(_Plugin)],
    )
    preview_inputs = await prepare_job_inputs(
        job,
        width=480,
        height=270,
        fps=24.0,
        for_preview=True,
        scale_typography_to_surface=True,
        discovered_plugins=[_FakePlugin(_Plugin)],
    )
    snapshot_inputs = await prepare_job_inputs(
        job,
        width=1280,
        height=720,
        fps=24.0,
        for_preview=True,
        scale_typography_to_surface=False,
        discovered_plugins=[_FakePlugin(_Plugin)],
    )

    assert calls == [False, True, True]
    assert render_inputs.job_info.colors == expected_palette
    assert preview_inputs.job_info.colors == expected_palette
    assert snapshot_inputs.job_info.colors == expected_palette
    assert render_inputs.job_info.typography.body_medium.family == "Georgia"
    assert preview_inputs.job_info.typography.mono_medium.family == "Courier New"
    assert snapshot_inputs.job_info.typography.body_medium.size == pytest.approx(
        render_inputs.job_info.typography.body_medium.size
    )
    assert preview_inputs.job_info.typography.body_medium.size == pytest.approx(
        render_inputs.job_info.typography.body_medium.size * (270 / 720)
    )


@pytest.mark.asyncio
async def test_prepare_job_inputs_reuses_audio_timeline_without_repreparing() -> None:
    job = _job_with_theme_and_typography()
    reused = {"main": [AudioBusFrame.zero()]}
    prepared = await prepare_job_inputs(
        job,
        width=480,
        height=270,
        fps=24.0,
        for_preview=True,
        reuse_audio_timeline=reused,
        discovered_plugins=[],
    )
    assert prepared.audio_timeline is reused


def test_compositor_exposes_public_read_only_state() -> None:
    job = _job_with_theme_and_typography()
    audio = {"main": [AudioBusFrame.zero()]}
    ji = JobInfo(
        title=job.title,
        description=job.description,
        width=320,
        height=180,
        fps=24.0,
        duration=2.0,
        colors=job.colors,
        typography=job.typography,
        locale=job.locale,
    )
    compositor = Compositor(job.tracks, ji, audio=audio, for_preview=True)
    try:
        assert compositor.uses_gl is False
        assert compositor.audio_timeline is audio
        assert compositor.tracks == job.tracks
        assert compositor.tracks is not job.tracks
    finally:
        compositor.release_worker_resources()


def test_render_skia_clip_with_gl_effect_draws_clip_once_and_preserves_overscan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_surfaces: list[skia.Surface] = []

    def fake_gl_chain(
        *,
        clip,
        bounds,
        canvas,
        gl_ctx,
        job_info,
        time,
        audio,
        audio_bus_frame,
        for_preview,
        overscan=0.0,
        offscreen=None,
    ) -> None:
        del clip, bounds, canvas, gl_ctx, job_info, time, audio, audio_bus_frame, for_preview
        assert overscan == pytest.approx(0.15)
        assert offscreen is not None
        captured_surfaces.append(offscreen)

    monkeypatch.setattr(
        "pixfabrica_renderer.effect_pipeline.render_skia_parent_gl_chain",
        fake_gl_chain,
    )

    clip = _CountingSkiaClip(
        id="c1",
        start=0.0,
        duration=2.0,
        effects=[_NoOpGLEffect(id="fx1", enabled=True)],
        seen_overscans=[],
    )
    surface = skia.Surface(64, 64)
    ji = JobInfo(
        title="t",
        description="",
        width=64,
        height=64,
        fps=24.0,
        duration=2.0,
        colors=ColorPalette(),
        typography=FontPalette(),
        locale="en",
    )

    render_skia_clip_with_effects(
        clip=clip,
        bounds=Rect(0, 0, 64, 64),
        canvas=surface.getCanvas(),
        job_info=ji,
        time=TimeState(frame=0, t=0.0),
        audio={},
        audio_bus_frame=AudioBusFrame.zero(),
        for_preview=False,
        gl_ctx=object(),  # type: ignore[arg-type]
        overscan=0.15,
    )

    assert clip.draw_calls == 1
    assert clip.seen_overscans == [pytest.approx(0.15)]
    assert len(captured_surfaces) == 1
