"""Graph validation helpers for the compose agent."""

from __future__ import annotations

from typing import Any

from pixfabrica_api.compose_layout_lints import compose_layout_lints
from pixfabrica_api.compose_track_kind import track_kind_errors_for_graph, track_kind_errors_for_job
from pixfabrica_api.graph_admission import admit_render_job
from pixfabrica_core.clips import RenderJob
from pixfabrica_core.composition.unknown import find_unknown_plugins


def unknown_clip_types(job: RenderJob) -> list[str]:
    """Return unknown clip type ids in *job* (kept for direct callers/tests)."""
    return [
        ref.type_id or "<missing clip_type>"
        for ref in find_unknown_plugins(job)
        if ref.kind == "clip"
    ]


def validate_graph_for_compose(graph: dict[str, Any]) -> dict[str, Any]:
    """Validate a web/render job graph for compose tools (no HTTP exceptions)."""
    track_kind_errors = track_kind_errors_for_graph(graph)
    if track_kind_errors:
        return {"ok": False, "errors": track_kind_errors}

    admission = admit_render_job(graph)
    if not admission.ok or admission.job is None:
        result: dict[str, Any] = {
            "ok": False,
            "errors": [admission.error_detail or "invalid graph"],
        }
        if admission.error_code is not None:
            result["code"] = admission.error_code
        return result

    job = admission.job
    track_kind_errors = track_kind_errors_for_job(job)
    if track_kind_errors:
        return {"ok": False, "errors": track_kind_errors}

    warnings, hints = compose_layout_lints(job)
    ok_result: dict[str, Any] = {
        "ok": True,
        "title": job.title,
        "track_count": len(job.tracks),
        "sound_count": len(job.sounds),
        "duration": job.duration,
    }
    if warnings:
        ok_result["warnings"] = warnings
    if hints:
        ok_result["hints"] = hints
    return ok_result
