"""K2 Pro camera client: signaling (token or legacy) + one aiortc WebRTC session."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
from collections.abc import Callable

import av
import httpx
from aiortc import (
    RTCConfiguration,
    RTCPeerConnection,
    RTCRtpReceiver,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from python_components import Component
from websockets.asyncio.client import ClientConnection, connect

log = logging.getLogger(__name__)

FrameCallback = Callable[[av.VideoFrame], None]


def normalize_answer_sdp(answer_sdp: str, offered: set[int]) -> str:
    """Make the K2's SDP answer acceptable to strict stacks such as aiortc.

    The printer (1) answers with an extra H.264 payload type that was never offered and
    (2) repeats ``a=fmtp`` for one payload, which makes parsers keep only the last line.
    Drop unoffered payloads and merge duplicate fmtp lines.
    """
    lines = answer_sdp.splitlines()
    m_line = next((line for line in lines if line.startswith("m=video")), None)
    if m_line is None:
        return answer_sdp
    parts = m_line.split(" ")
    drop = {int(x) for x in parts[3:] if x.isdigit() and int(x) not in offered}

    def payload(line: str) -> int | None:
        pt = line.split(":", 1)[1].split(" ", 1)[0]
        return int(pt) if pt.isdigit() else None

    fmtp: dict[int, list[str]] = {}
    for line in lines:
        if line.startswith("a=fmtp:") and (pt := payload(line)) is not None and pt not in drop:
            fmtp.setdefault(pt, []).append(line.split(" ", 1)[1].strip())

    out: list[str] = []
    written: set[int] = set()
    for line in lines:
        if line == m_line:
            line = " ".join(
                parts[:3] + [x for x in parts[3:] if not (x.isdigit() and int(x) in drop)]
            )
        elif line.startswith(("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:")):
            pt = payload(line)
            if pt in drop:
                continue
            if line.startswith("a=fmtp:"):
                if pt in written:
                    continue
                written.add(pt)
                line = f"a=fmtp:{pt} " + ";".join(fmtp[pt])
        out.append(line)
    return "\r\n".join(out) + "\r\n"


def browser_style_offer(sdp: str) -> str:
    """Rewrite aiortc's offer to look like the one Chrome sends.

    The K2 will not start its DTLS handshake for aiortc's raw offer. What matters
    (found by capturing Chrome's offer): the ``m=``/``c=`` lines must be the placeholder
    ``9`` / ``0.0.0.0`` instead of our real address, there must be a single placeholder host
    candidate (RFC 5737 TEST-NET-1, standing in for the mDNS name browsers send; the printer
    learns our real address from our connectivity checks), ``a=ice-options:trickle`` must be
    present, and ``a=end-of-candidates`` must be absent.
    """
    out: list[str] = []
    placed = False
    for line in sdp.splitlines():
        if line.startswith("m=video"):
            line = re.sub(r"^m=video \d+", "m=video 9", line)
        elif line.startswith("c=IN IP4"):
            line = "c=IN IP4 0.0.0.0"
        elif line.startswith("a=candidate:"):
            if placed:
                continue
            parts = line.split(" ")
            parts[0], parts[3], parts[4] = "a=candidate:1", "2113937151", "192.0.2.1"
            line = " ".join(parts) + " generation 0 network-cost 999"
            placed = True
        elif line == "a=end-of-candidates":
            continue
        out.append(line)
        if line.startswith("a=ice-pwd"):
            out.append("a=ice-options:trickle")
    return "\r\n".join(out) + "\r\n"


class PrinterError(RuntimeError):
    """Raised when the printer refuses or breaks a session."""


class PrinterSession:
    """A single connected WebRTC session. Created by :meth:`Printer.open_session`."""

    def __init__(
        self,
        pc: RTCPeerConnection,
        ws: ClientConnection | None,
        track_ready: asyncio.Future,
        closed: asyncio.Event,
    ):
        self._pc = pc
        self._ws = ws
        self._track_ready = track_ready
        self.closed = closed

    async def pump(self, on_frame: FrameCallback) -> None:
        """Read decoded frames until the track ends or the session fails."""
        track = await asyncio.wait_for(asyncio.shield(self._track_ready), timeout=10)
        log.info("video track received")
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError as exc:
                raise PrinterError("video track ended or transport closed") from exc
            on_frame(frame)

    async def close(self) -> None:
        self.closed.set()
        if self._ws is not None:
            with contextlib.suppress(Exception):  # best effort
                await self._ws.close()
        await self._pc.close()


class Printer(Component):
    """Opens WebRTC sessions to the printer. Holds no session state itself."""

    def __init__(self) -> None:
        super().__init__()
        self.config = None  # injected: Config component
        self._http: httpx.AsyncClient | None = None

    async def start(self) -> None:
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), follow_redirects=False, trust_env=False
        )

    async def shutdown(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    async def _get_token(self) -> tuple[str, ClientConnection]:
        s = self.config.settings
        ws = await asyncio.wait_for(connect(f"ws://{s.printer_ip}:{s.printer_ws_port}"), 10)
        try:
            await ws.send(json.dumps({"method": "get", "params": {"getToken": 1}}))
            async with asyncio.timeout(10):
                async for message in ws:
                    try:
                        data = json.loads(message)
                    except ValueError:
                        continue
                    token = data.get("videoToken") if isinstance(data, dict) else None
                    if isinstance(token, str) and token.strip():
                        return token.strip(), ws
        except BaseException:
            await ws.close()
            raise
        await ws.close()
        raise PrinterError("websocket closed before token")

    async def open_session(self) -> PrinterSession:
        """Negotiate a session. Frames flow once :meth:`PrinterSession.pump` runs."""
        s = self.config.settings
        token, ws = None, None
        if s.printer_protocol == "token":
            token, ws = await self._get_token()
            log.info("token received")

        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))  # LAN only: no external STUN
        track_ready: asyncio.Future = asyncio.get_running_loop().create_future()
        closed = asyncio.Event()

        tracks: list = []

        @pc.on("track")
        def _on_track(track):
            tracks.append(track)
            if track.kind == "video" and not track_ready.done():
                track_ready.set_result(track)

        @pc.on("connectionstatechange")
        async def _on_state():
            log.info("peer connection: %s", pc.connectionState)
            if pc.connectionState in {"failed", "closed"}:
                closed.set()
                for track in tracks:  # unblocks a pending track.recv()
                    track.stop()

        try:
            transceiver = pc.addTransceiver("video", direction="sendrecv")
            codecs = [
                c
                for c in RTCRtpReceiver.getCapabilities("video").codecs
                if c.mimeType.lower() == "video/h264"
            ]
            if not codecs:
                raise PrinterError("aiortc lacks H.264 support")
            transceiver.setCodecPreferences(codecs)
            await pc.setLocalDescription(await pc.createOffer())

            offer_sdp = pc.localDescription.sdp
            offer_sdp = browser_style_offer(offer_sdp)
            offer: dict = {"type": "offer", "sdp": offer_sdp}
            if token:
                offer["token"] = token
            if s.printer_protocol == "legacy":
                url = f"http://{s.printer_ip}:{s.printer_legacy_port}/call/webrtc_local"
            else:
                url = f"http://{s.printer_ip}/call/webrtc_local"
            response = await self._http.post(
                url,
                content=base64.b64encode(json.dumps(offer).encode()),
                headers={"Content-Type": "plain/text"},
            )
            log.info("signaling: HTTP %s", response.status_code)
            raw = response.text.strip()
            if response.status_code != 200 or not raw or raw == "{}":
                raise PrinterError(
                    f"empty or failed signaling response (HTTP {response.status_code})"
                )
            try:
                answer = json.loads(base64.b64decode(raw))
            except ValueError as exc:
                raise PrinterError("signaling response is not base64 JSON") from exc
            if answer.get("type") != "answer" or not isinstance(answer.get("sdp"), str):
                raise PrinterError("signaling response has no SDP answer")
            m_line = next(x for x in offer["sdp"].splitlines() if x.startswith("m=video"))
            offered = {int(x) for x in m_line.split(" ")[3:] if x.isdigit()}
            sdp = normalize_answer_sdp(answer["sdp"], offered)
            await pc.setRemoteDescription(RTCSessionDescription(sdp, "answer"))
        except BaseException:
            await pc.close()
            if ws is not None:
                await ws.close()
            raise
        return PrinterSession(pc, ws, track_ready, closed)
