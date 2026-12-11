"""Shared preview compositor lifecycle - GL thread affinity, teardown, and PreviewSession."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import skia

from pixfabrica_api.graph_admission import GraphPolicyViolation, admit_render_job
from pixfabrica_api.server_config import MAX_PREVIEW_LONG_SIDE
from pixfabrica_core.audio.bus import AudioTimeline
from pixfabrica_core.audio.timeline_store import TimelineMemoryStore
from pixfabrica_core.clips import JobInfo, PrepareContext, RenderJob, TimeState
from pixfabrica_core.composition.track import TrackClip
from pixfabrica_core.job_effects import tracks_need_gl_context
from pixfabrica_core.prepare_diagnostics import PrepareDiagnostics
from pixfabrica_core.preview_dims import preview_dimensions
from pixfabrica_core.preview_invalidation import (
    ReprepareScope,
    job_uses_gl_tracks,
    preview_audio_prepare_hash,
    resolve_reprepare_scope,
    tracks_needing_prepare,
)
from pixfabrica_core.theme.typography import FontPalette
from pixfabrica_renderer.compositor import Compositor
from pixfabrica_renderer.prepare import prepare_job_inputs, scale_typography_for_surface

log = logging.getLogger("pixfabrica.api.preview_runtime")

_gl_executor: ThreadPoolExecutor | None = None
_gl_ops_lock = asyncio.Lock()


def compositor_uses_gl(compositor: Compositor) -> bool:
    return compositor.uses_gl


def _get_gl_executor() -> ThreadPoolExecutor:
    global _gl_executor
    if _gl_executor is None:
        _gl_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview-gl")
    return _gl_executor


async def release_compositor(compositor: Compositor | None) -> None:
    """Release GPU/Skia worker resources; GL teardown runs on the preview GL thread."""
    if compositor is None:
        return
    async with _gl_ops_lock:
        if compositor.uses_gl:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(_get_gl_executor(), compositor.release_worker_resources)
        else:
            compositor.release_worker_resources()


async def release_compositor_gl(compositor: Compositor | None) -> None:
    """Release only the GL context - keeps prepared Skia tracks alive for narrow reprepare."""
    if compositor is None or not compositor.uses_gl:
        return
    loop = asyncio.get_running_loop()
    async with _gl_ops_lock:
        await loop.run_in_executor(_get_gl_executor(), compositor.release_gl_context)


@dataclass(frozen=True, slots=True)
class PrepareOptions:
    scope: ReprepareScope = ReprepareScope.FULL
    reuse_audio_timeline: AudioTimeline | None = None
    old_tracks: list[TrackClip] | None = None


def typography_for_preview_surface(
    typography: FontPalette,
    *,
    job_height: int,
    preview_height: int,
    scale_to_preview: bool,
) -> FontPalette:
    """Return typography for a preview surface while preserving full-res snapshots."""
    return scale_typography_for_surface(
        typography,
        job_height=job_height,
        surface_height=preview_height,
        scale_to_surface=scale_to_preview,
    )


async def prepare_compositor(
    job: RenderJob,
    preview_w: int,
    preview_h: int,
    *,
    scale_typography_to_preview: bool = True,
    diagnostics: PrepareDiagnostics | None = None,
    timeline_store: TimelineMemoryStore | None = None,
    prepare_options: PrepareOptions | None = None,
) -> tuple[Compositor, PrepareDiagnostics]:
    """Run prepare() on all tracks; GL context create/use stay on one worker thread."""
    diag = diagnostics if diagnostics is not None else PrepareDiagnostics()
    opts = prepare_options or PrepareOptions()
    if tracks_need_gl_context(job.tracks, for_preview=True):
        loop = asyncio.get_running_loop()

        def run() -> tuple[Compositor, PrepareDiagnostics]:
            return asyncio.run(
                _prepare_job(
                    job,
                    preview_w,
                    preview_h,
                    scale_typography_to_preview=scale_typography_to_preview,
                    diagnostics=diag,
                    timeline_store=timeline_store,
                    prepare_options=opts,
                )
            )

        async with _gl_ops_lock:
            return await loop.run_in_executor(_get_gl_executor(), run)
    return await _prepare_job(
        job,
        preview_w,
        preview_h,
        scale_typography_to_preview=scale_typography_to_preview,
        diagnostics=diag,
        timeline_store=timeline_store,
        prepare_options=opts,
    )


async def _prepare_job(
    job: RenderJob,
    preview_w: int,
    preview_h: int,
    *,
    scale_typography_to_preview: bool,
    diagnostics: PrepareDiagnostics,
    timeline_store: TimelineMemoryStore | None = None,
    prepare_options: PrepareOptions | None = None,
) -> tuple[Compositor, PrepareDiagnostics]:
    opts = prepare_options or PrepareOptions()
    prepared = await prepare_job_inputs(
        job,
        width=preview_w,
        height=preview_h,
        fps=job.fps,
        for_preview=True,
        scale_typography_to_surface=scale_typography_to_preview,
        diagnostics=diagnostics,
        timeline_store=timeline_store,
        reuse_audio_timeline=opts.reuse_audio_timeline,
    )

    if opts.reuse_audio_timeline is not None:
        log.debug(
            "preview prepare: reusing audio timeline (%d buses)",
            len(prepared.audio_timeline),
        )

    merged_tracks, tracks_to_prepare = tracks_needing_prepare(
        job,
        scope=opts.scope,
        old_tracks=opts.old_tracks,
    )

    if tracks_to_prepare:
        prepare_results = await asyncio.gather(
            *[track.prepare(prepared.prepare_ctx) for track in tracks_to_prepare],
            return_exceptions=True,
        )
        for track, result in zip(tracks_to_prepare, prepare_results, strict=True):
            if isinstance(result, BaseException):
                log.warning(
                    "preview prepare: track %s failed - %s",
                    getattr(track, "id", type(track).__name__),
                    result,
                )
    elif opts.scope == ReprepareScope.GL_CONTEXT_ONLY:
        log.debug("preview prepare: reusing %d Skia track(s), GL only", len(merged_tracks))

    return (
        Compositor(
            merged_tracks,
            prepared.job_info,
            audio=prepared.audio_timeline,
            for_preview=True,
        ),
        diagnostics,
    )


def skia_surface_rgba_bytes(surface: skia.Surface) -> bytes:
    """Read Skia surface pixels as RGBA for canvas putImageData (Skia is BGRA on Windows)."""
    bgra = surface.toarray()
    rgba = bgra.copy()
    rgba[:, :, [0, 2]] = rgba[:, :, [2, 0]]
    return rgba.tobytes()


def render_frame(compositor: Compositor, t: float, fps: float) -> bytes:
    """Render one frame and return raw RGBA bytes."""
    frame = int(t * fps)
    surface = compositor.composite(TimeState(frame=frame, t=t))
    return skia_surface_rgba_bytes(surface)


async def prepare_clip_compositor(
    track: TrackClip,
    job_info: JobInfo,
    audio: AudioTimeline | None = None,
    diagnostics: PrepareDiagnostics | None = None,
    *,
    variable_warnings: list | None = None,
) -> tuple[Compositor, PrepareDiagnostics]:
    """Prepare a single-track compositor for clip preview (with optional demo audio)."""
    diag = diagnostics if diagnostics is not None else PrepareDiagnostics()
    if variable_warnings:
        diag.ingest(variable_warnings)
    uses_gl = tracks_need_gl_context([track], for_preview=True)

    async def build() -> tuple[Compositor, PrepareDiagnostics]:
        ctx = PrepareContext.from_env(
            job_info, audio=audio or {}, for_preview=True, diagnostics=diag
        )
        await track.prepare(ctx)
        return Compositor([track], job_info, audio=audio, for_preview=True), diag

    if uses_gl:
        loop = asyncio.get_running_loop()
        async with _gl_ops_lock:
            return await loop.run_in_executor(_get_gl_executor(), lambda: asyncio.run(build()))
    return await build()


async def render_preview_frame(compositor: Compositor, t: float, fps: float) -> bytes:
    """Composite one preview frame without blocking the API event loop."""
    loop = asyncio.get_running_loop()
    if compositor.uses_gl:
        async with _gl_ops_lock:
            return await loop.run_in_executor(_get_gl_executor(), render_frame, compositor, t, fps)
    return await loop.run_in_executor(None, render_frame, compositor, t, fps)


def _graph_hash(graph_data: dict[str, Any]) -> str:
    return hashlib.md5(json.dumps(graph_data, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class PreviewFrameResult:
    """Rendered RGBA preview frame and optional diagnostics from a prepare pass."""

    width: int
    height: int
    rgba: bytes
    prepare_warnings: PrepareDiagnostics | None = None


@dataclass(frozen=True, slots=True)
class PreviewStepResult:
    """Outcome of a single PreviewSession request (either a frame or a wire error)."""

    frame: PreviewFrameResult | None = None
    error: GraphPolicyViolation | str | None = None

    @property
    def ok(self) -> bool:
        return self.frame is not None and self.error is None


class PreviewSession:
    """Owns one connection's live preview compositor, hash caches, and GL teardown."""

    def __init__(self, *, max_preview_long_side: int | None = None) -> None:
        self._compositor: Compositor | None = None
        self._last_graph_hash: str | None = None
        self._last_audio_hash: str | None = None
        self._preview_w = 0
        self._preview_h = 0
        self._timeline_store = TimelineMemoryStore()
        self._max_preview_long_side = max_preview_long_side

    @property
    def has_compositor(self) -> bool:
        return self._compositor is not None

    @property
    def preview_size(self) -> tuple[int, int]:
        return (self._preview_w, self._preview_h)

    async def _reset_live_session(self) -> None:
        await release_compositor(self._compositor)
        self._compositor = None
        self._last_graph_hash = None
        self._last_audio_hash = None

    async def render_full_res(
        self,
        *,
        graph_data: dict[str, Any] | None,
        t: float,
        fps: float,
    ) -> PreviewStepResult:
        """Render a one-off full-resolution frame and invalidate the live session."""
        if not graph_data:
            return PreviewStepResult(error="graph_required")

        admission = admit_render_job(graph_data)
        if not admission.ok or admission.job is None:
            return PreviewStepResult(error=admission.ws_error or "invalid graph")

        job = admission.job
        snap_w, snap_h = int(job.width), int(job.height)
        snap_compositor: Compositor | None = None
        try:
            snap_compositor, _snap_diag = await prepare_compositor(
                job,
                snap_w,
                snap_h,
                scale_typography_to_preview=False,
                timeline_store=self._timeline_store,
            )
            frame_bytes = await render_preview_frame(snap_compositor, t, fps)
            return PreviewStepResult(
                frame=PreviewFrameResult(width=snap_w, height=snap_h, rgba=frame_bytes)
            )
        except Exception as exc:
            log.error("preview: fullRes render error at t=%.3f - %s", t, exc, exc_info=True)
            return PreviewStepResult(error=str(exc))
        finally:
            await release_compositor(snap_compositor)
            # Full-res prepare/render runs on the shared preview GL thread; the
            # live session compositor must be rebuilt before the next preview frame.
            await self._reset_live_session()

    async def render_live(
        self,
        *,
        graph_data: dict[str, Any] | None,
        t: float,
        fps: float,
        force_reprepare: bool = False,
    ) -> PreviewStepResult:
        """Render a live preview frame, repreparing only the narrowest affected scope."""
        prepare_warnings_to_send: PrepareDiagnostics | None = None

        if not graph_data:
            if self._compositor is None:
                return PreviewStepResult(error="graph_required")
        else:
            gh = _graph_hash(graph_data)
            graph_changed = gh != self._last_graph_hash

            if graph_changed or force_reprepare:
                admission = admit_render_job(graph_data)
                if not admission.ok or admission.job is None:
                    log.warning("preview: admission rejected - %s", admission.error_detail)
                    await self._reset_live_session()
                    return PreviewStepResult(error=admission.ws_error or "invalid graph")

                job = admission.job
                max_long_side = (
                    self._max_preview_long_side
                    if self._max_preview_long_side is not None
                    else MAX_PREVIEW_LONG_SIDE
                )
                self._preview_w, self._preview_h = preview_dimensions(
                    job.width,
                    job.height,
                    max_long_side=max_long_side,
                )

                audio_h = preview_audio_prepare_hash(graph_data)
                audio_changed = self._last_audio_hash is None or audio_h != self._last_audio_hash
                scope = resolve_reprepare_scope(
                    graph_changed=graph_changed,
                    force_reprepare=force_reprepare,
                    audio_hash_changed=audio_changed,
                    uses_gl=job_uses_gl_tracks(job),
                )

                reuse_audio: AudioTimeline | None = None
                old_tracks: list[TrackClip] | None = None
                if self._compositor is not None:
                    if scope in (ReprepareScope.SKIP_AUDIO, ReprepareScope.GL_CONTEXT_ONLY):
                        reuse_audio = self._compositor.audio_timeline
                    if scope == ReprepareScope.GL_CONTEXT_ONLY:
                        old_tracks = self._compositor.tracks

                try:
                    if scope == ReprepareScope.GL_CONTEXT_ONLY:
                        await release_compositor_gl(self._compositor)
                    else:
                        await release_compositor(self._compositor)
                    log.info(
                        "preview: reprepare scope=%s audio_changed=%s graph_changed=%s",
                        scope.value,
                        audio_changed,
                        graph_changed,
                    )
                    self._compositor, diag = await prepare_compositor(
                        job,
                        self._preview_w,
                        self._preview_h,
                        scale_typography_to_preview=True,
                        timeline_store=self._timeline_store,
                        prepare_options=PrepareOptions(
                            scope=scope,
                            reuse_audio_timeline=reuse_audio,
                            old_tracks=old_tracks,
                        ),
                    )
                    self._last_graph_hash = gh
                    self._last_audio_hash = audio_h
                    prepare_warnings_to_send = diag
                except Exception as exc:
                    log.error("preview: prepare failed - %s", exc, exc_info=True)
                    self._compositor = None
                    self._last_graph_hash = None
                    self._last_audio_hash = None
                    return PreviewStepResult(error=f"prepare failed: {exc}")

        if self._compositor is None:
            return PreviewStepResult(error="graph_required")

        try:
            frame_bytes = await render_preview_frame(self._compositor, t, fps)
        except Exception as exc:
            log.error("preview: render error at t=%.3f - %s", t, exc, exc_info=True)
            return PreviewStepResult(error=str(exc))

        return PreviewStepResult(
            frame=PreviewFrameResult(
                width=self._preview_w,
                height=self._preview_h,
                rgba=frame_bytes,
                prepare_warnings=prepare_warnings_to_send,
            )
        )

    async def close(self) -> None:
        """Release all compositor resources held by this session."""
        await self._reset_live_session()
