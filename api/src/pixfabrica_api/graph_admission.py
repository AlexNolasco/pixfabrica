"""Unified hosted graph admission - plugin registration, policy checks, and RenderJob validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from pixfabrica_api.gl_policy import GlPolicyErrorPayload, gl_graph_violation
from pixfabrica_api.license_policy import LicensePolicyErrorPayload, license_graph_violation
from pixfabrica_api.plugin_registry import ensure_plugins_registered
from pixfabrica_api.project_limits import LimitErrorPayload, graph_policy_violation
from pixfabrica_core.clips import CURRENT_SCHEMA_VERSION, RenderJob
from pixfabrica_core.composition.unknown import (
    find_unknown_plugins,
    format_unknown_plugins_error,
)

GraphPolicyViolation = LimitErrorPayload | GlPolicyErrorPayload | LicensePolicyErrorPayload

_CLIP_PREVIEW_TRACK_TYPES: dict[str, str] = {
    "skia": "std-skia-track",
    "gl": "std-gl-track",
}


@dataclass(frozen=True, slots=True)
class GraphAdmissionResult:
    """Outcome of admitting a raw graph JSON payload through hosted API rules."""

    job: RenderJob | None = None
    policy_error: GraphPolicyViolation | None = None
    validation_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.job is not None and self.policy_error is None and self.validation_error is None

    @property
    def error_code(self) -> str | None:
        if self.policy_error is not None:
            return str(self.policy_error["code"])
        return None

    @property
    def error_detail(self) -> str | None:
        if self.policy_error is not None:
            return str(self.policy_error["detail"])
        return self.validation_error

    @property
    def ws_error(self) -> GraphPolicyViolation | str | None:
        """Error payload matching the preview WebSocket wire contract."""
        if self.policy_error is not None:
            return self.policy_error
        return self.validation_error


def _schema_version_error(graph_data: dict[str, Any]) -> str | None:
    job_version = graph_data.get("schema_version", CURRENT_SCHEMA_VERSION)
    if job_version != CURRENT_SCHEMA_VERSION:
        return (
            f"unsupported schema_version {job_version!r} "
            f"(supported: {CURRENT_SCHEMA_VERSION})"
        )
    return None


def check_graph_policies(
    graph_data: dict[str, Any],
    *,
    check_limits: bool = True,
) -> GraphPolicyViolation | None:
    """Evaluate hosted graph policies in canonical order without raising HTTPException."""
    if check_limits:
        limit_err = graph_policy_violation(graph_data)
        if limit_err is not None:
            return limit_err
    gl_err = gl_graph_violation(graph_data)
    if gl_err is not None:
        return gl_err
    return license_graph_violation(graph_data)


def validate_graph_policies_or_http_error(
    graph_data: dict[str, Any],
    *,
    check_limits: bool = True,
) -> None:
    """Raise HTTP 422 when *graph_data* violates hosted policies."""
    violation = check_graph_policies(graph_data, check_limits=check_limits)
    if violation is not None:
        raise HTTPException(status_code=422, detail=violation)


def clip_preview_policy_violation(
    track_kind: str,
    clip_payload: dict[str, Any],
) -> GraphPolicyViolation | None:
    """Evaluate GL and license policies for an isolated clip preview message."""
    track_type = _CLIP_PREVIEW_TRACK_TYPES.get(track_kind, "std-skia-track")
    synthetic_graph: dict[str, Any] = {
        "tracks": [
            {
                "clip_type": track_type,
                "enabled": True,
                "clips": [clip_payload],
            }
        ]
    }
    return check_graph_policies(synthetic_graph, check_limits=False)


def load_render_job_for_execution(graph_data: dict[str, Any]) -> RenderJob:
    """Register plugins, verify schema_version, and deserialize a RenderJob."""
    ensure_plugins_registered()
    version_err = _schema_version_error(graph_data)
    if version_err is not None:
        raise ValueError(version_err)
    return RenderJob.model_validate(graph_data)


def admit_render_job(
    graph_data: dict[str, Any],
    *,
    check_limits: bool = True,
    check_unknown_plugins: bool = True,
) -> GraphAdmissionResult:
    """Run canonical hosted admission: plugins -> policy -> schema/model -> unknown plugins."""
    ensure_plugins_registered()

    policy_err = check_graph_policies(graph_data, check_limits=check_limits)
    if policy_err is not None:
        return GraphAdmissionResult(policy_error=policy_err)

    version_err = _schema_version_error(graph_data)
    if version_err is not None:
        return GraphAdmissionResult(validation_error=version_err)

    try:
        job = RenderJob.model_validate(graph_data)
    except Exception as exc:
        return GraphAdmissionResult(validation_error=str(exc))

    if check_unknown_plugins:
        unknowns = find_unknown_plugins(job)
        if unknowns:
            return GraphAdmissionResult(validation_error=format_unknown_plugins_error(unknowns))

    return GraphAdmissionResult(job=job)


def admit_render_job_or_http_error(
    graph_data: dict[str, Any],
    *,
    check_limits: bool = True,
    check_unknown_plugins: bool = True,
) -> RenderJob:
    """Admit a render job for REST endpoints, raising HTTP 422 on rejection."""
    result = admit_render_job(
        graph_data,
        check_limits=check_limits,
        check_unknown_plugins=check_unknown_plugins,
    )
    if result.policy_error is not None:
        raise HTTPException(status_code=422, detail=result.policy_error)
    if result.validation_error is not None or result.job is None:
        raise HTTPException(status_code=422, detail=result.validation_error or "invalid graph")
    return result.job
