import asyncio

import pytest

from k2_pro_fix_cam.config import Settings
from k2_pro_fix_cam.printer import PrinterError, browser_style_offer, normalize_answer_sdp


async def test_healthz_never_touches_printer(env):
    client, fake, _ = env
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert fake.opened == 0


async def test_snapshot_is_jpeg(env):
    client, fake, _ = env
    r = await client.get("/snapshot")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content[:3] == b"\xff\xd8\xff"
    assert fake.opened == 1


async def test_snapshot_503_when_no_frames(env):
    client, fake, _ = env
    fake.silent = True
    r = await client.get("/snapshot")
    assert r.status_code == 503
    assert "no frame" in r.json()["detail"]


async def test_snapshot_503_reports_connect_error(env):
    client, fake, _ = env
    fake.connect_error = PrinterError("token refused")
    r = await client.get("/snapshot")
    assert r.status_code == 503
    assert "token refused" in r.json()["detail"]


async def test_feed_streams_mjpeg_parts(live):
    client, _ = live
    async with client.stream("GET", "/feed") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("multipart/x-mixed-replace; boundary=k2frame")
        buf = b""
        async for chunk in r.aiter_bytes():
            buf += chunk
            if buf.count(b"--k2frame") >= 3:
                break
    assert b"Content-Type: image/jpeg" in buf


async def test_feed_503_when_no_frames(env):
    client, fake, _ = env
    fake.silent = True
    r = await client.get("/feed")
    assert r.status_code == 503


async def test_one_upstream_session_for_many_viewers(env):
    client, fake, _ = env
    results = await asyncio.gather(*(client.get("/snapshot") for _ in range(5)))
    assert all(r.status_code == 200 for r in results)
    assert fake.opened == 1


async def test_session_closes_after_idle_and_reopens(env):
    client, fake, _ = env
    assert (await client.get("/snapshot")).status_code == 200
    await asyncio.sleep(2.0)  # idle_timeout is 0.6s
    assert fake.sessions[0].closed
    assert (await client.get("/status")).json()["state"] == "idle"
    assert (await client.get("/snapshot")).status_code == 200
    assert fake.opened == 2


async def test_reconnects_after_upstream_failure(live):
    client, fake = live
    fake.fail_after = 3
    async with client.stream("GET", "/feed") as r:
        buf = b""
        async for chunk in r.aiter_bytes():
            buf += chunk
            if fake.opened >= 2:
                break
    assert fake.opened >= 2


async def test_status_and_metrics(env):
    client, _, _ = env
    await client.get("/snapshot")
    status = (await client.get("/status")).json()
    assert status["width"] == 64 and status["height"] == 36
    metrics = (await client.get("/metrics")).text
    assert "k2cam_frames_total" in metrics


async def test_index_served(env):
    client, _, _ = env
    r = await client.get("/")
    assert r.status_code == 200
    assert "K2 Pro Camera" in r.text


def test_settings_reject_public_ip():
    with pytest.raises(ValueError):
        Settings(printer_ip="8.8.8.8")
    with pytest.raises(ValueError):
        Settings(printer_ip="printer.local")


def test_normalize_answer_drops_unoffered_and_merges_fmtp():
    answer = "\r\n".join(
        [
            "v=0",
            "m=video 9 UDP/TLS/RTP/SAVPF 96 101",
            "a=fmtp:96 profile-level-id=42e01f",
            "a=fmtp:101 profile-level-id=42e01f;packetization-mode=1",
            "a=fmtp:101 x-google-max-bitrate=6000",
            "a=rtpmap:96 H264/90000",
            "a=rtpmap:101 H264/90000",
            "a=sendonly",
        ]
    )
    out = normalize_answer_sdp(answer, {101})
    assert "m=video 9 UDP/TLS/RTP/SAVPF 101" in out
    assert "96" not in out.replace("profile-level-id", "")
    assert out.count("a=fmtp:101") == 1
    assert "profile-level-id=42e01f;packetization-mode=1;x-google-max-bitrate=6000" in out


def test_browser_style_offer():
    sdp = "\r\n".join(
        [
            "m=video 44135 UDP/TLS/RTP/SAVPF 101",
            "c=IN IP4 192.168.31.6",
            "a=candidate:abc 1 udp 2130706431 192.168.31.6 44135 typ host",
            "a=candidate:def 1 udp 2130706431 172.17.0.1 5001 typ host",
            "a=end-of-candidates",
            "a=ice-ufrag:abcd",
            "a=ice-pwd:secret",
            "a=setup:actpass",
        ]
    )
    out = browser_style_offer(sdp)
    assert "m=video 9 UDP/TLS/RTP/SAVPF 101" in out
    assert "c=IN IP4 0.0.0.0" in out
    assert out.count("a=candidate:") == 1 and "192.0.2.1" in out
    assert "192.168.31.6" not in out and "172.17.0.1" not in out
    assert "end-of-candidates" not in out
    assert "a=ice-options:trickle" in out
