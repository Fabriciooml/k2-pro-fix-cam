"""Frame hub: demand-driven upstream session, latest JPEG, viewer accounting."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
from collections import deque
from dataclasses import dataclass, field

import av
from python_components import Component

log = logging.getLogger(__name__)


class NoFrameError(RuntimeError):
    """No frame became available in time."""


@dataclass
class Status:
    state: str = "idle"  # idle | connecting | live | retrying
    viewers: int = 0
    fps: float | None = None
    width: int | None = None
    height: int | None = None
    last_frame_age: float | None = None
    last_error: str | None = None
    reconnects: int = 0
    extra: dict = field(default_factory=dict)


def encode_jpeg(frame: av.VideoFrame, quality: int) -> bytes:
    buf = io.BytesIO()
    frame.to_image().save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class Frames(Component):
    """Owns the lifecycle of the printer session.

    The session is opened when the first viewer (or snapshot) arrives and closed
    ``idle_timeout`` seconds after the last one leaves. While wanted, failures are
    retried with exponential backoff.
    """

    def __init__(self) -> None:
        super().__init__()
        self.config = None  # injected
        self.printer = None  # injected
        self.metrics = None  # injected (optional)
        self._viewers = 0
        self._wanted = asyncio.Event()
        self._cond: asyncio.Condition | None = None
        self._jpeg: bytes | None = None
        self._seq = 0
        self._last_encode = 0.0
        self._last_frame_at: float | None = None
        self._times: deque[float] = deque(maxlen=60)
        self._size: tuple[int, int] | None = None
        self._state = "idle"
        self._last_error: str | None = None
        self._reconnects = 0
        self._encoding = False
        self._task: asyncio.Task | None = None
        self._stop = False

    # ---- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self._cond = asyncio.Condition()
        self._wanted = asyncio.Event()
        self._stop = False
        self._task = asyncio.create_task(self._supervise(), name="frames-supervisor")
        if self.metrics is not None:
            self._m_frames = self.metrics.counter("frames_total", "Decoded frames received")
            self._m_reconnects = self.metrics.counter(
                "upstream_reconnects_total", "Upstream session (re)connect attempts"
            )
            self._m_viewers = self.metrics.gauge("viewers", "Active feed viewers and snapshots")
            self._m_live = self.metrics.gauge("upstream_live", "1 while frames are flowing")

    async def shutdown(self) -> None:
        self._stop = True
        self._wanted.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    # ---- public API ------------------------------------------------------
    @contextlib.asynccontextmanager
    async def watch(self):
        """Register as a viewer for the duration of the context."""
        self._viewers += 1
        self._wanted.set()
        self._touch_metrics()
        try:
            yield
        finally:
            self._viewers -= 1
            self._touch_metrics()

    async def next_jpeg(self, after: int, timeout: float) -> tuple[int, bytes]:
        """Wait for a JPEG newer than sequence ``after``."""
        assert self._cond is not None
        try:
            async with asyncio.timeout(timeout):
                async with self._cond:
                    await self._cond.wait_for(lambda: self._seq > after and self._jpeg is not None)
                    return self._seq, self._jpeg  # type: ignore[return-value]
        except TimeoutError as exc:
            detail = f": {self._last_error}" if self._last_error else ""
            raise NoFrameError(f"no frame from printer within {timeout:g}s{detail}") from exc

    async def snapshot(self, timeout: float, max_age: float = 2.0) -> bytes:
        async with self.watch():
            if (
                self._jpeg is not None
                and self._state == "live"
                and self._last_frame_at is not None
                and time.monotonic() - self._last_frame_at <= max_age
            ):
                return self._jpeg
            _, jpeg = await self.next_jpeg(self._seq, timeout)
            return jpeg

    def status(self) -> Status:
        now = time.monotonic()
        fps = None
        if len(self._times) >= 2 and now - self._times[-1] < 3:
            span = self._times[-1] - self._times[0]
            fps = round((len(self._times) - 1) / span, 1) if span > 0 else None
        return Status(
            state=self._state,
            viewers=self._viewers,
            fps=fps,
            width=self._size[0] if self._size else None,
            height=self._size[1] if self._size else None,
            last_frame_age=round(now - self._last_frame_at, 1) if self._last_frame_at else None,
            last_error=self._last_error,
            reconnects=self._reconnects,
        )

    # ---- internals -------------------------------------------------------
    def _touch_metrics(self) -> None:
        if self.metrics is not None:
            self._m_viewers.set(self._viewers)

    def _on_frame(self, frame: av.VideoFrame) -> None:
        now = time.monotonic()
        self._last_frame_at = now
        self._times.append(now)
        self._size = (frame.width, frame.height)
        if self._state == "connecting":
            self._state = "live"
            self._last_error = None
        if self.metrics is not None:
            self._m_frames.inc()
        interval = 1.0 / self.config.settings.feed_max_fps
        if self._encoding or now - self._last_encode < interval:
            return
        self._last_encode = now
        self._encoding = True
        asyncio.get_running_loop().create_task(self._encode_and_publish(frame))

    async def _encode_and_publish(self, frame: av.VideoFrame) -> None:
        try:
            jpeg = await asyncio.to_thread(encode_jpeg, frame, self.config.settings.jpeg_quality)
            assert self._cond is not None
            async with self._cond:
                self._jpeg = jpeg
                self._seq += 1
                self._cond.notify_all()
        except Exception:
            log.exception("jpeg encode failed")
        finally:
            self._encoding = False

    async def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop:
            await self._wanted.wait()
            if self._stop:
                return
            if self._viewers == 0:
                self._wanted.clear()
                continue
            try:
                await self._run_session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                log.warning("upstream failed: %s", self._last_error)
                self._state = "retrying"
                if self.metrics is not None:
                    self._m_live.set(0)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self.config.settings.reconnect_max_backoff)
                continue
            # Session ended cleanly (idle) -> go back to waiting for demand.
            self._state = "idle"
            if self._viewers == 0:
                self._wanted.clear()

    async def _run_session(self) -> None:
        s = self.config.settings
        self._state = "connecting"
        self._reconnects += 1
        if self.metrics is not None:
            self._m_reconnects.inc()
        self._times.clear()
        self._last_frame_at = None
        session = await self.printer.open_session()
        log.info("upstream session open")
        started = time.monotonic()
        pump = asyncio.create_task(session.pump(self._on_frame))
        idle_since: float | None = None
        first = True
        try:
            while True:
                await asyncio.sleep(0.5)
                if pump.done():
                    pump.result()  # raises PrinterError etc.
                    raise RuntimeError("video track ended")
                now = time.monotonic()
                if self._last_frame_at is not None:
                    if first:
                        first = False
                        self._state = "live"
                        self._last_error = None
                        if self.metrics is not None:
                            self._m_live.set(1)
                    elif now - self._last_frame_at > s.stall_timeout:
                        raise RuntimeError(f"no frames for {s.stall_timeout:g}s")
                elif first and now - started > s.stall_timeout:
                    raise RuntimeError(f"no frames within {s.stall_timeout:g}s of connecting")
                if self._viewers == 0:
                    idle_since = idle_since or now
                    if now - idle_since >= s.idle_timeout:
                        log.info("idle for %gs; closing upstream", s.idle_timeout)
                        return
                else:
                    idle_since = None
        finally:
            pump.cancel()
            with contextlib.suppress(BaseException):
                await pump
            await session.close()
            if self.metrics is not None:
                self._m_live.set(0)
            self._times.clear()
