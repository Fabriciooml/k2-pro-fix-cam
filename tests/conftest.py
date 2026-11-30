import asyncio
import fractions
import socket

import av
import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient

from k2_pro_fix_cam.app import build_app, build_system
from k2_pro_fix_cam.config import Config, Settings
from k2_pro_fix_cam.printer import Printer, PrinterError


def make_frame(n: int = 0, w: int = 64, h: int = 36) -> av.VideoFrame:
    frame = av.VideoFrame(w, h, "rgb24")
    for plane in frame.planes:
        plane.update(bytes([(n * 40) % 256]) * plane.buffer_size)
    frame.pts = n
    frame.time_base = fractions.Fraction(1, 30)
    return frame


class FakeSession:
    def __init__(self, frames: int | None, interval: float, fail_after: int | None = None):
        self.frames, self.interval, self.fail_after = frames, interval, fail_after
        self.closed = False

    async def pump(self, on_frame):
        n = 0
        while self.frames is None or n < self.frames:
            if self.fail_after is not None and n >= self.fail_after:
                raise PrinterError("transport closed")
            on_frame(make_frame(n))
            n += 1
            await asyncio.sleep(self.interval)
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


class FakePrinter(Printer):
    """Printer double: counts sessions, optionally fails to connect or never sends."""

    def __init__(self):
        super().__init__()
        self.opened = 0
        self.sessions: list[FakeSession] = []
        self.connect_error: Exception | None = None
        self.silent = False
        self.fail_after: int | None = None

    async def start(self):
        pass

    async def shutdown(self):
        pass

    async def open_session(self):
        self.opened += 1
        if self.connect_error:
            raise self.connect_error
        session = FakeSession(0 if self.silent else None, 0.02, self.fail_after)
        self.sessions.append(session)
        return session


@pytest.fixture
def settings():
    return Settings(
        printer_ip="192.168.31.45",
        idle_timeout=0.6,
        snapshot_timeout=1.0,
        stall_timeout=1.0,
        feed_max_fps=30,
        reconnect_max_backoff=0.3,
    )


@pytest.fixture
async def env(settings):
    system = build_system(Config(settings))
    fake = FakePrinter()
    system.system_map["printer"] = fake.using(["config"])
    app = build_app(system)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            yield client, fake, system


@pytest.fixture
async def live(settings):
    """Real HTTP server (httpx's ASGI transport buffers whole bodies, so no streaming)."""
    system = build_system(Config(settings))
    fake = FakePrinter()
    system.system_map["printer"] = fake.using(["config"])
    app = build_app(system)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            yield client, fake
    finally:
        server.should_exit = True
        await task
