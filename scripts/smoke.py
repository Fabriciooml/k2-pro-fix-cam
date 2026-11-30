"""Smoke test against a real printer.

Starts the app in-process, fetches a snapshot and a few MJPEG frames over HTTP, and
exits non-zero on failure.

    PRINTER_IP=192.168.31.45 uv run python scripts/smoke.py

Note: the printer limits concurrent camera viewers; close other camera tabs first.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import httpx
import uvicorn

from k2_pro_fix_cam.app import build_app
from k2_pro_fix_cam.config import Settings

PORT = 18080
FRAMES_WANTED = 5


async def main() -> int:
    settings = Settings()  # type: ignore[call-arg]
    print(f"printer={settings.printer_ip} protocol={settings.printer_protocol}")
    server = uvicorn.Server(
        uvicorn.Config(build_app(), host="127.0.0.1", port=PORT, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.1)
    base = f"http://127.0.0.1:{PORT}"
    ok = True
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"{base}/healthz")
            print("healthz", r.status_code)
            ok &= r.status_code == 200

            t0 = time.monotonic()
            r = await client.get(f"{base}/snapshot")
            print(f"snapshot {r.status_code} {len(r.content)}B in {time.monotonic() - t0:.1f}s")
            if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff":
                Path("smoke-snapshot.jpg").write_bytes(r.content)
                print("saved smoke-snapshot.jpg")
            else:
                print("FAIL snapshot:", r.text[:200])
                ok = False

            frames = 0
            async with client.stream("GET", f"{base}/feed") as resp:
                print("feed", resp.status_code, resp.headers.get("content-type"))
                ok &= resp.status_code == 200
                buf = b""
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    frames = buf.count(b"--k2frame")
                    if frames >= FRAMES_WANTED:
                        break
            print(f"feed frames: {frames}")
            ok &= frames >= FRAMES_WANTED

            print("status", (await client.get(f"{base}/status")).json())
            metrics = (await client.get(f"{base}/metrics")).text
            ok &= "k2cam_frames_total" in metrics
    finally:
        server.should_exit = True
        await task
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
