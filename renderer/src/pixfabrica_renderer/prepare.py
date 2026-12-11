"""Shared job-input preparation seam used by both full renders and live preview."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pixfabrica_core.audio.bus import AudioTimeline, align_bus_timeline_to_job
from pixfabrica_core.audio.preview_prepare import sounds_for_preview_prepare
from pixfabrica_core.audio.sound import SoundClip
from pixfabrica_core.audio.timeline_store import TimelineMemoryStore
from pixfabrica_core.clips import JobInfo, PrepareContext, RenderJob
from pixfabrica_core.composition.config import ThemeContext
from pixfabrica_core.fonts.skia_resolver import warmup_typography_palette
from pixfabrica_core.job_assets import run_job_asset_contributor_phase
from pixfabrica_core.plugins.discovery import discover_plugins
from pixfabrica_core.prepare_diagnostics import PrepareDiagnostics
from pixfabrica_core.project_variables import merge_project_variable_warnings
from pixfabrica_core.theme.typography import FontPalette


@dataclass(frozen=True, slots=True)
class PreparedJobInputs:
    """Resolved job-level inputs shared across track prepare and compositing."""

    job_info: JobInfo
    audio_timeline: AudioTimeline
    prepare_ctx: PrepareContext
    total_frames: int
    diagnostics: PrepareDiagnostics | None


def scale_typography_for_surface(
    typography: FontPalette,
    *,
    job_height: int,
    surface_height: int,
    scale_to_surface: bool,
) -> FontPalette:
    """Scale job-resolution typography to *surface_height* when requested."""
    if not scale_to_surface:
        return typography
    safe_job_h = max(1, int(job_height))
    safe_surface_h = max(1, int(surface_height))
    factor = safe_surface_h / safe_job_h
    if factor == 1.0:
        return typography
    return typography.scale(factor)


def build_audio_timeline(
    sounds: list[SoundClip],
    *,
    total_frames: int,
    fps: float,
) -> AudioTimeline:
    """Align all ready, enabled sound timelines onto the job frame grid."""
    timeline: AudioTimeline = {}
    for sound in sounds:
        if (
            not sound.enabled
            or not sound.bus.strip()
            or not sound.is_ready
            or not sound.timeline
        ):
            continue
        timeline[sound.bus] = align_bus_timeline_to_job(
            sound.timeline,
            sound_start_seconds=sound.start,
            job_total_frames=total_frames,
            fps=fps,
        )
    return timeline


async def prepare_job_inputs(
    job: RenderJob,
    *,
    width: int,
    height: int,
    fps: float,
    for_preview: bool = False,
    scale_typography_to_surface: bool = True,
    cancel: threading.Event | None = None,
    diagnostics: PrepareDiagnostics | None = None,
    timeline_store: TimelineMemoryStore | None = None,
    reuse_audio_timeline: AudioTimeline | None = None,
    plugins_dir: str | None = None,
    discovered_plugins: list[Any] | None = None,
) -> PreparedJobInputs:
    """Resolve theme, typography, audio buses, and job asset contributors for *job*."""
    if diagnostics is not None:
        merge_project_variable_warnings(job, diagnostics)

    total_frames = max(1, round(job.duration * fps))

    colors = job.colors
    typography = scale_typography_for_surface(
        job.typography,
        job_height=job.height,
        surface_height=height,
        scale_to_surface=scale_typography_to_surface,
    )

    bootstrap_ji = JobInfo(
        title=job.title,
        description=job.description,
        width=width,
        height=height,
        fps=fps,
        duration=job.duration,
        colors=colors,
        typography=typography,
        locale=job.locale,
        output_width=job.width,
        output_height=job.height,
    )
    bootstrap_ctx = PrepareContext.from_env(
        bootstrap_ji,
        cancel=cancel,
        for_preview=for_preview,
        diagnostics=diagnostics,
        timeline_store=timeline_store,
    )

    if (job.theme is not None and job.theme.enabled) or (
        job.typography_setting is not None and job.typography_setting.enabled
    ):
        theme_ctx = ThemeContext(
            width=width,
            height=height,
            temp_dir=bootstrap_ctx.temp_dir,
            cache_dir=bootstrap_ctx.cache_dir,
            cancel=cancel,
        )
        if job.theme is not None and job.theme.enabled:
            colors = await job.theme.resolve(theme_ctx)
        if job.typography_setting is not None and job.typography_setting.enabled:
            base = await job.typography_setting.resolve(theme_ctx)
            target_h = height if scale_typography_to_surface else job.height
            typography = base.scale(target_h / job.reference_height)

    ji = JobInfo(
        title=job.title,
        description=job.description,
        width=width,
        height=height,
        fps=fps,
        duration=job.duration,
        colors=colors,
        typography=typography,
        locale=job.locale,
        output_width=job.width,
        output_height=job.height,
    )

    if reuse_audio_timeline is not None:
        audio_timeline = reuse_audio_timeline
    else:
        sounds_ctx = PrepareContext.from_env(
            ji,
            cancel=cancel,
            for_preview=for_preview,
            diagnostics=diagnostics,
            timeline_store=timeline_store,
        )
        sounds_to_prepare = sounds_for_preview_prepare(job) if for_preview else list(job.sounds)
        if sounds_to_prepare:
            await asyncio.gather(*[s.prepare(sounds_ctx) for s in sounds_to_prepare])
        audio_timeline = build_audio_timeline(job.sounds, total_frames=total_frames, fps=fps)

    prepare_ctx = PrepareContext.from_env(
        ji,
        cancel=cancel,
        audio=audio_timeline,
        for_preview=for_preview,
        diagnostics=diagnostics,
        timeline_store=timeline_store,
    )
    warmup_typography_palette(ji.typography)

    if discovered_plugins is None:
        plugins_path = Path(plugins_dir) if plugins_dir else None
        discovered_plugins, _ = discover_plugins(plugins_path)
    await run_job_asset_contributor_phase(job, prepare_ctx, discovered_plugins)

    return PreparedJobInputs(
        job_info=ji,
        audio_timeline=audio_timeline,
        prepare_ctx=prepare_ctx,
        total_frames=total_frames,
        diagnostics=diagnostics,
    )
