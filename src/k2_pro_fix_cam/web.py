"""HTTP routes: viewer page, MJPEG feed, JPEG snapshot, status and health."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi_component import component
from python_components import Component

from .frames import NoFrameError

STATIC = Path(__file__).parent / "static"
BOUNDARY = "k2frame"
NO_STORE = {"Cache-Control": "no-store, max-age=0"}


class Web(Component):
    """Owns the HTTP routes; discovered by ``create_app`` via ``routes()``."""

    def __init__(self) -> None:
        super().__init__()
        self.config = None  # injected
        self.frames = None  # injected

    def start(self) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def routes(self) -> APIRouter:
        router = APIRouter()

        @router.get("/", include_in_schema=False)
        async def index():
            return FileResponse(STATIC / "index.html", headers=NO_STORE)

        @router.get("/healthz")
        async def healthz():
            # Liveness only: a printer outage must not get the pod restarted.
            return {"status": "ok"}

        @router.get("/status")
        async def status(frames=Depends(component("frames"))):
            return JSONResponse(asdict(frames.status()), headers=NO_STORE)

        @router.get("/snapshot")
        async def snapshot(
            frames=Depends(component("frames")), config=Depends(component("config"))
        ):
            try:
                jpeg = await frames.snapshot(config.settings.snapshot_timeout)
            except NoFrameError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            return Response(jpeg, media_type="image/jpeg", headers=NO_STORE)

        @router.get("/feed")
        async def feed(
            request: Request,
            frames=Depends(component("frames")),
            config=Depends(component("config")),
        ):
            timeout = config.settings.snapshot_timeout
            # Ride out one stall plus one reconnect backoff before giving up on the stream.
            outage_limit = (
                config.settings.stall_timeout + config.settings.reconnect_max_backoff + timeout
            )
            # Fail fast with a proper status instead of an empty 200 stream.
            async with frames.watch():
                try:
                    seq, jpeg = await frames.next_jpeg(-1, timeout)
                except NoFrameError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc

            async def stream():
                nonlocal seq, jpeg
                async with frames.watch():
                    try:
                        while True:
                            yield (
                                (
                                    f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                                    f"Content-Length: {len(jpeg)}\r\n\r\n"
                                ).encode()
                                + jpeg
                                + b"\r\n"
                            )
                            if await request.is_disconnected():
                                return
                            seq, jpeg = await frames.next_jpeg(seq, outage_limit)
                    except (NoFrameError, asyncio.CancelledError):
                        return

            return StreamingResponse(
                stream(),
                media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                headers=NO_STORE,
            )

        return router
