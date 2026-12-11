"""Behavior tests for PreviewSession lifecycle and /preview WebSocket transport."""

from __future__ import annotations

import json
import struct

import pytest
from fastapi.testclient import TestClient

from pixfabrica_api.catalog_cache import rebuild_catalog_cache
from pixfabrica_api.main import app
from pixfabrica_api.preview_runtime import PreviewSession
from pixfabrica_std.config.basic_themes import get_named_palette


def _skia_graph(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 1,
        "title": "Preview Session Test",
        "description": "Session lifecycle test",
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
def _catalog() -> None:
    rebuild_catalog_cache()


@pytest.mark.asyncio
async def test_preview_session_lifecycle_scrub_reprepare_and_full_res_invalidation() -> None:
    session = PreviewSession(max_preview_long_side=320)
    try:
        missing = await session.render_live(graph_data=None, t=0.0, fps=24.0)
        assert not missing.ok
        assert missing.error == "graph_required"

        first = await session.render_live(graph_data=_skia_graph(), t=0.0, fps=24.0)
        assert first.ok and first.frame is not None
        assert (first.frame.width, first.frame.height) == (320, 180)
        assert len(first.frame.rgba) == 320 * 180 * 4
        assert first.frame.prepare_warnings is not None
        assert session.has_compositor

        # Scrub reuses prepared compositor and emits no new prepare warnings.
        scrub = await session.render_live(graph_data=None, t=0.5, fps=24.0)
        assert scrub.ok and scrub.frame is not None
        assert (scrub.frame.width, scrub.frame.height) == (320, 180)
        assert scrub.frame.prepare_warnings is None

        # Full-res snapshot returns full job dimensions and invalidates live session.
        full = await session.render_full_res(graph_data=_skia_graph(), t=0.5, fps=24.0)
        assert full.ok and full.frame is not None
        assert (full.frame.width, full.frame.height) == (640, 360)
        assert len(full.frame.rgba) == 640 * 360 * 4
        assert not session.has_compositor

        after_full_scrub = await session.render_live(graph_data=None, t=0.5, fps=24.0)
        assert not after_full_scrub.ok
        assert after_full_scrub.error == "graph_required"
    finally:
        await session.close()
    assert not session.has_compositor


@pytest.mark.asyncio
async def test_preview_session_resolves_theme_setting_for_render_parity() -> None:
    expected = get_named_palette("rose", "light").background
    r_exp, g_exp, b_exp, _ = expected.rgba
    graph = _skia_graph(
        theme={
            "setting_type": "std-basic-themes",
            "id": "theme-1",
            "theme": "rose",
            "variant": "light",
        }
    )

    session = PreviewSession(max_preview_long_side=160)
    try:
        res = await session.render_live(graph_data=graph, t=0.0, fps=24.0)
        assert res.ok and res.frame is not None
        r, g, b, a = res.frame.rgba[0], res.frame.rgba[1], res.frame.rgba[2], res.frame.rgba[3]
        assert abs(r - round(r_exp * 255)) <= 1
        assert abs(g - round(g_exp * 255)) <= 1
        assert abs(b - round(b_exp * 255)) <= 1
        assert a == 255
    finally:
        await session.close()


def test_preview_ws_round_trip_live_scrub_and_full_res() -> None:
    client = TestClient(app)
    graph = _skia_graph(width=640, height=360)

    with client.websocket_connect("/preview") as ws:
        ws.send_text(json.dumps({"graph": graph, "t": 0.0, "fps": 24.0}))
        raw_frame = ws.receive_bytes()
        w, h = struct.unpack("<II", raw_frame[:8])
        assert w > 0 and h > 0
        assert len(raw_frame) == 8 + w * h * 4

        warnings_evt = json.loads(ws.receive_text())
        assert warnings_evt["event"] == "prepare_warnings"

        ws.send_text(json.dumps({"t": 0.5, "fps": 24.0}))
        scrub_frame = ws.receive_bytes()
        sw, sh = struct.unpack("<II", scrub_frame[:8])
        assert (sw, sh) == (w, h)
        assert len(scrub_frame) == 8 + sw * sh * 4

        ws.send_text(json.dumps({"graph": graph, "t": 0.5, "fps": 24.0, "fullRes": True}))
        snap_frame = ws.receive_bytes()
        fw, fh = struct.unpack("<II", snap_frame[:8])
        assert (fw, fh) == (640, 360)
        assert len(snap_frame) == 8 + fw * fh * 4
