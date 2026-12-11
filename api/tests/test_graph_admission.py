"""Behavior tests across the unified hosted graph admission seam."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pixfabrica_api.catalog_cache import rebuild_catalog_cache
from pixfabrica_api.catalog_config import load_excluded_licenses
from pixfabrica_api.compose_graph import validate_graph_for_compose
from pixfabrica_api.graph_admission import admit_render_job
from pixfabrica_api.job_service import JobMetadata, JobService, JobStatus
from pixfabrica_api.jobs_settings import GRAPH_FILENAME, METADATA_FILENAME
from pixfabrica_api.main import app
from pixfabrica_core.capabilities.gl import GL_UNAVAILABLE_CODE
from pixfabrica_core.composition.registry import _CLIP_TYPE_REGISTRY
from pixfabrica_core.composition.unknown import UnknownClip
from pixfabrica_core.progress import RenderProgress

AUTH = {"Authorization": "Bearer pixfabrica-dev-token"}


def _skia_graph(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 1,
        "title": "Admission Test",
        "description": "Valid test graph",
        "width": 640,
        "height": 360,
        "fps": 24.0,
        "duration": 2.0,
        "tracks": [
            {
                "clip_type": "std-skia-track",
                "id": "track-1",
                "start": 0.0,
                "clips": [
                    {
                        "clip_type": "std-solid-background",
                        "id": "bg-1",
                        "start": 0.0,
                        "color": "background",
                    }
                ],
            }
        ],
        "sounds": [],
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
def _reset_caches() -> Iterator[None]:
    load_excluded_licenses.cache_clear()
    rebuild_catalog_cache()
    yield
    load_excluded_licenses.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_admit_render_job_enforces_canonical_policy_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pixfabrica_api.project_limits.MAX_DURATION_S", 1)
    monkeypatch.setattr("pixfabrica_api.gl_policy.gl_available", lambda: False)
    gl_over_limit = _skia_graph(
        duration=5.0,
        tracks=[{"clip_type": "std-gl-track", "id": "t1", "clips": []}],
    )

    result = admit_render_job(gl_over_limit)
    assert not result.ok
    assert result.error_code == "limit_duration_exceeded"

    no_limits = admit_render_job(gl_over_limit, check_limits=False)
    assert not no_limits.ok
    assert no_limits.error_code == GL_UNAVAILABLE_CODE


def test_admit_render_job_rejects_schema_version_mismatch() -> None:
    result = admit_render_job(_skia_graph(schema_version=99))
    assert not result.ok
    assert result.policy_error is None
    assert result.validation_error is not None
    assert "schema_version" in result.validation_error


def test_admit_render_job_rejects_unknown_effect_and_setting() -> None:
    unknown_fx_graph = _skia_graph(
        tracks=[
            {
                "clip_type": "std-skia-track",
                "id": "t1",
                "effects": [{"effect_type": "no-such-track-fx", "id": "tfx"}],
                "clips": [
                    {
                        "clip_type": "std-solid-background",
                        "id": "bg-1",
                        "effects": [{"effect_type": "no-such-clip-fx", "id": "cfx"}],
                    }
                ],
            }
        ]
    )
    fx_res = admit_render_job(unknown_fx_graph)
    assert not fx_res.ok
    assert fx_res.validation_error is not None
    assert "no-such-clip-fx" in fx_res.validation_error
    assert "no-such-track-fx" in fx_res.validation_error

    unknown_setting_graph = _skia_graph(
        theme={"setting_type": "no-such-theme", "id": "theme-1"},
    )
    setting_res = admit_render_job(unknown_setting_graph)
    assert not setting_res.ok
    assert setting_res.validation_error is not None
    assert "UnknownProjectSetting" in setting_res.validation_error


def test_create_job_rejects_unknown_plugin_and_bad_schema_version(client: TestClient) -> None:
    bad_plugin = _skia_graph(
        tracks=[
            {
                "clip_type": "std-skia-track",
                "id": "t1",
                "clips": [{"clip_type": "does-not-exist", "id": "c1"}],
            }
        ]
    )
    res_unknown = client.post("/jobs", json={"graph": bad_plugin}, headers=AUTH)
    assert res_unknown.status_code == 422
    assert "does-not-exist" in str(res_unknown.json()["detail"])

    res_schema = client.post(
        "/jobs",
        json={"graph": _skia_graph(schema_version=99)},
        headers=AUTH,
    )
    assert res_schema.status_code == 422
    assert "schema_version" in str(res_schema.json()["detail"])


def test_compose_validation_catches_unknown_effects_and_schema_version() -> None:
    unknown_fx_graph = _skia_graph(
        tracks=[
            {
                "clip_type": "std-skia-track",
                "id": "t1",
                "clips": [
                    {
                        "clip_type": "std-solid-background",
                        "id": "bg-1",
                        "effects": [{"effect_type": "no-such-fx", "id": "fx1"}],
                    }
                ],
            }
        ]
    )
    res_fx = validate_graph_for_compose(unknown_fx_graph)
    assert res_fx["ok"] is False
    assert any("no-such-fx" in err for err in res_fx["errors"])

    res_schema = validate_graph_for_compose(_skia_graph(schema_version=99))
    assert res_schema["ok"] is False
    assert any("schema_version" in err for err in res_schema["errors"])


def test_preview_ws_uses_unified_admission_for_live_and_full_res(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pixfabrica_api.gl_policy.gl_available", lambda: False)
    gl_graph = _skia_graph(tracks=[{"clip_type": "std-gl-track", "id": "t1", "clips": []}])
    bad_fx_graph = _skia_graph(
        tracks=[
            {
                "clip_type": "std-skia-track",
                "id": "t1",
                "clips": [
                    {
                        "clip_type": "std-solid-background",
                        "id": "bg-1",
                        "effects": [{"effect_type": "missing-fx", "id": "fx1"}],
                    }
                ],
            }
        ]
    )

    with client.websocket_connect("/preview") as ws:
        ws.send_text(json.dumps({"graph": gl_graph, "t": 0.0, "fps": 24.0}))
        live_gl_err = json.loads(ws.receive_text())
        assert live_gl_err["error"]["code"] == GL_UNAVAILABLE_CODE

        ws.send_text(json.dumps({"graph": bad_fx_graph, "t": 0.0, "fps": 24.0, "fullRes": True}))
        full_res_fx_err = json.loads(ws.receive_text())
        assert "missing-fx" in full_res_fx_err["error"]


def test_preview_clip_ws_enforces_gl_and_license_policies(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pixfabrica_api.gl_policy.gl_available", lambda: False)
    with client.websocket_connect("/preview/clip") as ws:
        ws.send_text(
            json.dumps(
                {
                    "track_kind": "gl",
                    "clip": {"clip_type": "std-star-dust-gl", "id": "c1", "enabled": True},
                    "width": 640,
                    "height": 360,
                    "fps": 24.0,
                    "t": 0.0,
                }
            )
        )
        msg = json.loads(ws.receive_text())
        assert isinstance(msg["error"], str)
        assert "OpenGL" in msg["error"]

    monkeypatch.setattr("pixfabrica_api.gl_policy.gl_available", lambda: True)
    monkeypatch.setenv("PIXFABRICA_CATALOG_EXCLUDED_LICENSES", "CC-BY-NC-SA-3.0")
    load_excluded_licenses.cache_clear()
    with client.websocket_connect("/preview/clip") as ws:
        ws.send_text(
            json.dumps(
                {
                    "track_kind": "gl",
                    "clip": {"clip_type": "std-star-dust-gl", "id": "c1", "enabled": True},
                    "width": 640,
                    "height": 360,
                    "fps": 24.0,
                    "t": 0.0,
                }
            )
        )
        msg = json.loads(ws.receive_text())
        assert isinstance(msg["error"], str)
        assert "license" in msg["error"].lower()


def test_job_service_run_job_registers_plugins_before_validating_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PIXFABRICA_JOBS_ROOT", str(tmp_path))
    job_id = "fresh-worker-job"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    (job_dir / GRAPH_FILENAME).write_text(json.dumps(_skia_graph()), encoding="utf-8")
    meta = JobMetadata(
        id=job_id,
        status=JobStatus.QUEUED,
        created_at="2026-12-11T00:00:00+00:00",
        title="Fresh worker",
        width=640,
        height=360,
        fps=24.0,
        duration_s=2.0,
    )
    (job_dir / METADATA_FILENAME).write_text(
        json.dumps(meta.model_dump(mode="json")),
        encoding="utf-8",
    )

    seen_clips: list[object] = []

    async def fake_render(job, output: Path, **_kwargs) -> AsyncIterator[RenderProgress]:
        seen_clips.extend(job.tracks[0].clips)
        output.write_bytes(b"\x00" * 8)
        yield RenderProgress(stage="done", frame=1, total=1, pct=100)

    monkeypatch.setattr("pixfabrica_api.job_service.render_job", fake_render)

    saved_registry = dict(_CLIP_TYPE_REGISTRY)
    _CLIP_TYPE_REGISTRY.clear()
    try:
        service = JobService()
        service._run_job(job_id)
    finally:
        _CLIP_TYPE_REGISTRY.update(saved_registry)

    assert len(seen_clips) == 1
    assert not isinstance(seen_clips[0], UnknownClip)
    final = service.get_job(job_id)
    assert final is not None
    assert final.status == JobStatus.DONE
