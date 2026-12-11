"""render_job() — the single entry point for rendering a RenderJob to video.

Both the CLI and the API call this function. It is an async generator that
yields RenderProgress events so callers can stream progress (Rich bar / WebSocket).

Blocking note: the serial frame loop (compositor.composite + writer.write_frame) is
synchronous. For API use, run this generator inside asyncio.get_event_loop()
.run_in_executor() or a background Task to avoid blocking the event loop.

Parallelism: when ``job.parallelism == "multi"``, render_job() dispatches to a
ProcessWorkerPool sized to ``cpu_count - 2`` (min 1). It auto-falls back to the
serial loop for very short jobs (below a small frame threshold), single-CPU
systems, or pool-init failures.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pixfabrica_core.clips import JobInfo, PrepareContext, RenderJob, TimeState
from pixfabrica_core.composition.track import GLEffectTrack, GLTrack
from pixfabrica_core.errors import RenderError, RenderErrorCode
from pixfabrica_core.job_effects import (
    job_requires_single_process,
    resolve_parallelism,
    tracks_need_gl_context,
)
from pixfabrica_core.progress import RenderProgress
from pixfabrica_renderer.audio_mix import mix_sounds
from pixfabrica_renderer.compositor import Compositor
from pixfabrica_renderer.gl_probe import gl_available
from pixfabrica_renderer.parallel import ParallelFrameRunner, ProcessWorkerPool
from pixfabrica_renderer.parallel.snapshot import encode_render_snapshot, validate_render_plugins
from pixfabrica_renderer.prepare import prepare_job_inputs
from pixfabrica_renderer.video import VideoWriter

if TYPE_CHECKING:
    pass

log = logging.getLogger("pixfabrica.renderer.render")


# Below this many frames, multi-worker spawn + per-worker prepare cost
# more than the serial render itself. Picked to comfortably cover the
# "preview-to-mp4" workflow (≤ 1 s clips).
_MULTI_FALLBACK_FRAME_THRESHOLD = 60

# Leave 2 cores for the OS, ffmpeg encoder, and the parent's drain thread.
_RESERVED_CORES = 2


def _resolve_worker_count() -> int:
    """Honor user wish for "no artificial cap": use all but 2 cores, min 1."""
    cpu = os.cpu_count() or 1
    return max(1, cpu - _RESERVED_CORES)


def _should_use_multi(job: RenderJob, total_frames: int, workers: int) -> bool:
    """Apply the auto-fallback rules from the design pass."""
    if resolve_parallelism(job) != "multi":
        return False
    if workers < 2:
        log.info("parallelism=multi requested but only %d worker available — using single", workers)
        return False
    if total_frames < _MULTI_FALLBACK_FRAME_THRESHOLD:
        log.info(
            "parallelism=multi requested but only %d frames (< %d) — using single",
            total_frames,
            _MULTI_FALLBACK_FRAME_THRESHOLD,
        )
        return False
    return True


async def render_job(
    job: RenderJob,
    output: Path,
    *,
    width: int | None = None,
    height: int | None = None,
    fps: float | None = None,
    cancel: threading.Event | None = None,
    plugins_dir: str | None = None,
) -> AsyncIterator[RenderProgress]:
    """Render *job* to *output*, yielding progress events.

    CLI overrides (width/height/fps) apply to VideoWriter and Compositor only —
    the job model is not re-validated, so tracks keep their design-time layout.

    Raises:
        RenderError: on any known failure (plugin, param, asset, FFmpeg, etc.)
    """
    validate_render_plugins(job)
    if not gl_available() and tracks_need_gl_context(job.tracks):
        raise RenderError(
            RenderErrorCode.GL_UNAVAILABLE,
            {"detail": "Install GPU drivers or run on a host with OpenGL support."},
        )
    if job_requires_single_process(job) and job.parallelism == "multi":
        log.warning("singleton effect present — forcing parallelism=single for this render")

    effective_width = width if width is not None else job.width
    effective_height = height if height is not None else job.height
    effective_fps = fps if fps is not None else job.fps
    total_frames = round(job.duration * effective_fps)

    yield RenderProgress(stage="prepare", frame=0, total=total_frames, pct=0)

    # ── Prepare phase ────────────────────────────────────────────────────────

    try:
        prepared = await prepare_job_inputs(
            job,
            width=effective_width,
            height=effective_height,
            fps=effective_fps,
            for_preview=False,
            scale_typography_to_surface=True,
            cancel=cancel,
            plugins_dir=plugins_dir,
        )
    except OSError as exc:
        raise RenderError(
            RenderErrorCode.MISSING_ASSET,
            {"path": str(exc.filename or ""), "detail": exc.strerror},
        ) from exc

    ji = prepared.job_info
    audio_timeline = prepared.audio_timeline
    prepare_ctx = prepared.prepare_ctx

    # ── Audio mix ────────────────────────────────────────────────────────────

    audio_path = mix_sounds(job.sounds, job.duration, prepare_ctx.temp_dir / "mixed.wav")

    workers = _resolve_worker_count()
    use_multi = _should_use_multi(job, total_frames, workers)
    parallelism_effective: Literal["single", "multi"] = "multi" if use_multi else "single"
    try:
        # Serial (or multi fallback): parent process owns job.tracks and must
        # prepare them before Compositor touches them.
        #
        # True multi: each worker deserializes its own job copy and runs the
        # same prepare() there (GL/Skia contexts cannot be shared across
        # processes). Running prepare again in the parent only duplicates CPU,
        # cache I/O, and log noise — skip it. If the pool fails to start, we
        # prepare below right before the serial fallback loop.
        #
        # Note: after a successful multi render, in-memory ``job.tracks`` in
        # this process may not hold prepare-time caches (images, GL programs,
        # precomputed arrays); only worker copies do.
        if not use_multi:
            await asyncio.gather(*[t.prepare(prepare_ctx) for t in job.tracks])
        else:
            log.debug(
                "skipping parent visual prepare — %d worker process(es) will prepare",
                workers,
            )
            await asyncio.gather(*[t.ensure_layout(prepare_ctx) for t in job.tracks])
    except OSError as exc:
        raise RenderError(
            RenderErrorCode.MISSING_ASSET,
            {"path": str(exc.filename or ""), "detail": exc.strerror},
        ) from exc

    # ── Render loop ──────────────────────────────────────────────────────────

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RenderError(
            RenderErrorCode.OUTPUT_WRITE_ERROR, {"path": str(output), "detail": str(exc)}
        ) from exc

    try:
        with VideoWriter(
            output,
            effective_width,
            effective_height,
            effective_fps,
            audio_path,
            export_quality=job.export_quality,
            video_encoder=job.video_encoder,
        ) as writer:
            if use_multi:
                async for evt in _render_loop_parallel(
                    job,
                    ji,
                    audio_timeline,
                    writer,
                    total_frames,
                    workers,
                    cancel,
                    plugins_dir,
                    prepare_ctx,
                ):
                    yield evt
            else:
                async for evt in _render_loop_serial(
                    job,
                    ji,
                    audio_timeline,
                    writer,
                    total_frames,
                    effective_fps,
                    cancel,
                    parallelism_effective,
                ):
                    yield evt

    except RenderError:
        raise
    except RuntimeError as exc:
        raise RenderError(RenderErrorCode.FFMPEG_FAILURE, {"detail": str(exc)}) from exc
    except OSError as exc:
        raise RenderError(
            RenderErrorCode.OUTPUT_WRITE_ERROR, {"path": str(output), "detail": str(exc)}
        ) from exc

    yield RenderProgress(stage="done", frame=total_frames, total=total_frames, pct=100)


async def _render_loop_serial(
    job: RenderJob,
    ji: JobInfo,
    audio_timeline: dict,
    writer: VideoWriter,
    total_frames: int,
    effective_fps: float,
    cancel: threading.Event | None,
    parallelism_effective: Literal["single", "multi"],
) -> AsyncIterator[RenderProgress]:
    """Original in-process loop. Used when parallelism="single" or fallback."""
    compositor = Compositor(job.tracks, ji, audio=audio_timeline)
    tagged_parallelism = False
    for frame in range(total_frames):
        if cancel and cancel.is_set():
            yield RenderProgress(
                stage="cancelled",
                frame=frame,
                total=total_frames,
                pct=int(frame / total_frames * 100),
            )
            raise RenderError(RenderErrorCode.CANCELLED)

        surface = compositor.composite(TimeState(frame=frame, t=frame / effective_fps))
        writer.write_frame(surface)

        pct = int((frame + 1) / total_frames * 100)
        if not tagged_parallelism:
            tagged_parallelism = True
            yield RenderProgress(
                stage="render",
                frame=frame + 1,
                total=total_frames,
                pct=pct,
                parallelism_effective=parallelism_effective,
            )
        else:
            yield RenderProgress(stage="render", frame=frame + 1, total=total_frames, pct=pct)


async def _render_loop_parallel(
    job: RenderJob,
    ji: JobInfo,
    audio_timeline: dict,
    writer: VideoWriter,
    total_frames: int,
    workers: int,
    cancel: threading.Event | None,
    plugins_dir: str | None,
    prepare_ctx: PrepareContext,
) -> AsyncIterator[RenderProgress]:
    """Multi-process render loop driven by ParallelFrameRunner."""
    if any(isinstance(t, (GLTrack, GLEffectTrack)) for t in job.tracks):
        log.warning(
            "parallelism=multi with GL or GL effect tracks — speedup is driver-dependent. "
            "If you see worse-than-single performance, set parallelism='single'."
        )

    snapshot = encode_render_snapshot(job, ji, audio_timeline)

    pool: ProcessWorkerPool | None = None
    try:
        pool = ProcessWorkerPool(
            size=workers,
            snapshot=snapshot,
            plugins_dir=plugins_dir,
        )
        try:
            await pool.start_staggered()
        except Exception as exc:
            log.warning("worker pool failed to start (%s); falling back to serial render", exc)
            await pool.shutdown()
            pool = None
            # Parent skipped visual prepare expecting workers to do it — run now.
            try:
                await asyncio.gather(*[t.prepare(prepare_ctx) for t in job.tracks])
            except OSError as ose:
                raise RenderError(
                    RenderErrorCode.MISSING_ASSET,
                    {"path": str(ose.filename or ""), "detail": ose.strerror},
                ) from ose
            async for evt in _render_loop_serial(
                job,
                ji,
                audio_timeline,
                writer,
                total_frames,
                ji.fps,
                cancel,
                "single",
            ):
                yield evt
            return

        runner = ParallelFrameRunner(pool=pool, total_frames=total_frames)
        tagged_parallelism = False
        async for evt in runner.run(writer, cancel=cancel):
            if not tagged_parallelism and evt.stage == "render":
                evt = evt.model_copy(update={"parallelism_effective": "multi"})
                tagged_parallelism = True
            yield evt
    finally:
        if pool is not None:
            await pool.shutdown()
