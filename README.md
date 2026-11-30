# k2-pro-fix-cam

Serve the Creality K2 Pro camera as plain HTTP endpoints, so Fluidd, Home Assistant,
VLC or any browser can use it:

| Endpoint     | What                                                         |
|--------------|--------------------------------------------------------------|
| `/`          | Small viewer page                                            |
| `/feed`      | MJPEG stream (`multipart/x-mixed-replace`)                   |
| `/snapshot`  | Single JPEG                                                  |
| `/status`    | JSON: upstream state, viewers, fps, resolution, last error   |
| `/healthz`   | Liveness (always OK while the process runs)                  |
| `/metrics`   | Prometheus metrics                                           |

The service pulls the printer's WebRTC/H.264 video **once** and shares it with every
viewer. It connects only while someone is watching and disconnects `IDLE_TIMEOUT`
seconds after the last viewer leaves. There is **no authentication**: run it on a
trusted LAN only.

## Run with Docker Compose

```bash
cp .env.example .env      # set PRINTER_IP
docker compose up -d
open http://localhost:8080
```

The container only needs outbound access to the printer (HTTP, WebSocket and WebRTC/UDP);
bridge networking works. If your network blocks it, use `network_mode: host` instead.

## Configuration (environment variables)

| Variable                | Default | Meaning                                              |
|-------------------------|---------|------------------------------------------------------|
| `PRINTER_IP`            | -       | **Required.** Private IPv4 of the printer            |
| `PRINTER_PROTOCOL`      | `token` | `token` (current) or `legacy` (older firmware)       |
| `PRINTER_WS_PORT`       | `9999`  | Token WebSocket port                                 |
| `PRINTER_LEGACY_PORT`   | `8000`  | Signaling port in legacy mode                        |
| `IDLE_TIMEOUT`          | `30`    | Seconds to keep the session after the last viewer    |
| `FEED_MAX_FPS`          | `15`    | Cap for the MJPEG frame rate                         |
| `JPEG_QUALITY`          | `80`    | JPEG quality (1-100)                                 |
| `SNAPSHOT_TIMEOUT`      | `10`    | Seconds to wait for a first frame before HTTP 503    |
| `STALL_TIMEOUT`         | `20`    | Seconds without frames before reconnecting           |
| `RECONNECT_MAX_BACKOFF` | `30`    | Max seconds between reconnect attempts               |
| `PORT` / `HOST`         | `8080` / `0.0.0.0` | Listen address                            |
| `LOG_LEVEL`             | `INFO`  |                                                      |

## Fluidd

Webcam settings: service **MJPEG-Streamer**, stream URL `http://<host>:8080/feed`,
snapshot URL `http://<host>:8080/snapshot`.

## Home Assistant

Add the **Generic Camera** integration: still image URL `http://<host>:8080/snapshot`,
stream source `http://<host>:8080/feed`.

## Notes on the printer

- The K2 serves a limited number of simultaneous camera sessions. Point every dashboard
  at this service instead of the printer; it keeps a single upstream session.
- The printer ignores the DTLS handshake unless the WebRTC offer looks like Chrome's
  (placeholder `m=`/`c=` lines and candidate, `ice-options:trickle`). `printer.py`
  rewrites aiortc's offer accordingly and also repairs the printer's SDP answer.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
PRINTER_IP=192.168.1.50 uv run python scripts/smoke.py   # needs a real printer
```

Built from [python-components](https://github.com/lucassant95/python-components),
[fastapi-component](https://github.com/lucassant95/fastapi-component) and
[prometheus-component](https://github.com/lucassant95/prometheus-component). Releases:
tag `vX.Y.Z` to publish `ghcr.io/<owner>/k2-pro-fix-cam` (amd64 + arm64); pushes to `main`
publish the `main` tag.

## License

MIT
