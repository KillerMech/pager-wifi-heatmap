"""Local static server + tile proxy for offline-proof HTML maps.

``heatmap serve DIR`` serves a render directory over HTTP on 127.0.0.1 and
proxies basemap tiles through :mod:`heatmap.tiles` (compliant User-Agent,
local cache, rate limiting).  Browsers then fetch tiles from localhost
instead of directly from tile CDNs, which sidesteps browser-side egress
problems: VPN/proxy extensions whose exit IPs tile servers block, strict
usage policies, or provider-side key requirements.

The rendered HTML detects it is being served over http(s) and switches its
basemap URLs to the local proxy automatically.
"""

from __future__ import annotations

import io
import re
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import tiles

_TILE_RE = re.compile(r"^/tiles/([a-z0-9-]+)/(\d+)/(\d+)/(\d+)\.png$")

MAX_ZOOM = 19


def _make_handler(directory: Path):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def do_GET(self):
            m = _TILE_RE.match(self.path.split("?", 1)[0])
            if m is None:
                return super().do_GET()
            provider = m.group(1)
            z, x, y = (int(m.group(i)) for i in (2, 3, 4))
            if provider not in tiles.PROVIDERS or not (0 <= z <= MAX_ZOOM):
                self.send_error(404, "unknown tile provider or zoom")
                return
            limit = 1 << z
            if not (0 <= x < limit and 0 <= y < limit):
                self.send_error(404, "tile coordinate out of range")
                return
            try:
                data = tiles.fetch_tile_raw(provider, z, x, y)
            except tiles.TileError as exc:
                self.send_error(502, f"tile fetch failed: {exc}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass  # keep the console quiet; browsers open many connections

    return Handler


def serve(directory: str | Path, port: int = 8080) -> ThreadingHTTPServer:
    """Start (but do not run) a serving HTTP server bound to 127.0.0.1."""
    handler = _make_handler(Path(directory))
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def serve_forever(directory: str | Path, port: int = 8080) -> int:
    httpd = serve(directory, port)
    actual = httpd.server_address[1]
    print(f"Serving {Path(directory).resolve()} at http://127.0.0.1:{actual}/")
    print(f"Basemap tiles are proxied locally (cache: {tiles.CACHE_DIR}).")
    print(f"Open http://127.0.0.1:{actual}/map.html — Ctrl-C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
    return 0
