"""Preview WebSocket endpoint.

WS /preview

Receives JSON messages from the client:
  { "graph": <Graph JSON>, "t": <float seconds>, "fps": <float> }  - full (first / after edit)
  { "t": <float seconds>, "fps": <float> }                         - lightweight scrub/play

Renders a single frame at time `t` at preview resolution and sends back raw RGBA
bytes. The client blits them onto a <canvas> with putImageData().

Session state (graph/audio hash caching, narrow reprepare, GL teardown) lives in
``PreviewSession`` inside ``pixfabrica_api.preview_runtime``.
"""

from __future__ import annotations

import json
import logging
import struct
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from uvicorn.protocols.utils import ClientDisconnected

from pixfabrica_api.preview_runtime import (
    PreviewSession,
    render_frame,
    skia_surface_rgba_bytes,
)
from pixfabrica_core.prepare_diagnostics import prepare_warnings_event
from pixfabrica_renderer.compositor import Compositor

log = logging.getLogger("pixfabrica.api.preview")

router = APIRouter(tags=["preview"])

# Backwards-compatible aliases for tests / clip preview route.
_skia_surface_rgba_bytes = skia_surface_rgba_bytes


def _render_frame(compositor: Compositor, t: float, fps: float) -> bytes:
    return render_frame(compositor, t, fps)


@router.websocket("/preview")
async def preview_ws(websocket: WebSocket) -> None:
    await websocket.accept()
    log.info("preview WebSocket connected")

    session = PreviewSession()
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)

            t = float(msg.get("t", 0.0))
            fps = float(msg.get("fps", 20.0))
            graph_data: dict[str, Any] | None = msg.get("graph")
            full_res = bool(msg.get("fullRes", False))

            if full_res:
                result = await session.render_full_res(graph_data=graph_data, t=t, fps=fps)
            else:
                result = await session.render_live(
                    graph_data=graph_data,
                    t=t,
                    fps=fps,
                    force_reprepare=bool(msg.get("reprepare", False)),
                )

            if not result.ok or result.frame is None:
                await websocket.send_text(json.dumps({"error": result.error}))
                continue

            header = struct.pack("<II", result.frame.width, result.frame.height)
            await websocket.send_bytes(header + result.frame.rgba)
            if result.frame.prepare_warnings is not None:
                await websocket.send_text(
                    json.dumps(prepare_warnings_event(result.frame.prepare_warnings))
                )

    except (WebSocketDisconnect, ClientDisconnected):
        log.info("preview WebSocket disconnected")
    except Exception as exc:
        log.error("preview WebSocket error - %s", exc, exc_info=True)
    finally:
        await session.close()
