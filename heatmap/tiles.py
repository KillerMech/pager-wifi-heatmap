"""OSM XYZ tile fetching (with local cache) and Web Mercator projection.

Tiles are cached under ``~/.cache/pager-wifi-heatmap/tiles/<provider>/...``
so repeated renders of the same area make no network requests.  A modest
rate limit and a descriptive User-Agent keep us within OpenStreetMap tile
usage policy; attribution is the renderer's responsibility.
"""

from __future__ import annotations

import math
import time
from pathlib import Path

import requests
from PIL import Image

TILE = 256

USER_AGENT = (
    "pager-wifi-heatmap/0.1 (WiFi AP survey heatmap renderer; "
    "personal/authorized use; +https://github.com/"
)

#: provider name -> (url template, attribution, subdomains, max zoom)
#: CARTO was removed: their raster basemaps now serve an "API KEY REQUIRED"
#: placeholder to anonymous traffic, which is useless for heatmaps.
PROVIDERS = {
    "osm": (
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "\u00a9 OpenStreetMap contributors",
        "",
        19,
    ),
    "opentopomap": (
        "https://tile.opentopomap.org/{z}/{x}/{y}.png",
        "\u00a9 OpenStreetMap contributors, SRTM | \u00a9 "
        "<a href=\"https://opentopomap.org\">OpenTopoMap</a> (CC-BY-SA)",
        "",
        17,
    ),
}


def max_zoom(provider: str) -> int:
    """Maximum zoom level a provider actually serves."""
    return PROVIDERS[provider][3]

CACHE_DIR = Path.home() / ".cache" / "pager-wifi-heatmap" / "tiles"


class TileError(Exception):
    """Raised when a tile cannot be fetched after retries."""


# ---------------------------------------------------------------------------
# Web Mercator projection (EPSG:3857 pixel space)
# ---------------------------------------------------------------------------

def lon_to_px(lon: float, z: int) -> float:
    return (lon + 180.0) / 360.0 * (TILE << z)


def lat_to_px(lat: float, z: int) -> float:
    lat = max(-85.05112878, min(85.05112878, lat))
    rad = math.radians(lat)
    return (1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) / 2.0 * (TILE << z)


def px_to_lon(px: float, z: int) -> float:
    return px / (TILE << z) * 360.0 - 180.0


def px_to_lat(py: float, z: int) -> float:
    n = math.pi * (1.0 - 2.0 * py / (TILE << z))
    return math.degrees(math.atan(math.sinh(n)))


def meters_per_pixel(lat: float, z: int) -> float:
    return 156543.03392804097 * math.cos(math.radians(lat)) / (2 ** z)


def fit_zoom(
    lon_min: float,
    lat_min: float,
    lon_max: float,
    lat_max: float,
    width_px: int,
    height_px: int,
    max_zoom: int = 19,
    min_zoom: int = 3,
) -> int:
    """Largest zoom at which the bbox fits inside ``width_px`` x ``height_px``."""
    for z in range(max_zoom, min_zoom - 1, -1):
        w = lon_to_px(lon_max, z) - lon_to_px(lon_min, z)
        h = lat_to_px(lat_min, z) - lat_to_px(lat_max, z)
        if w <= width_px and h <= height_px:
            return z
    return min_zoom


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def _tile_url(provider: str, z: int, x: int, y: int) -> tuple[str, str]:
    url_tpl, _, subdomains, _maxz = PROVIDERS[provider]
    sub = subdomains[(x + y) % len(subdomains)] if subdomains else ""
    url = (
        url_tpl.replace("{z}", str(z))
        .replace("{x}", str(x))
        .replace("{y}", str(y))
        .replace("{s}", sub)
        .replace("{r}", "")  # never fetch retina tiles: compositing assumes 256px
    )
    return url, sub


def fetch_tile_raw(
    provider: str,
    z: int,
    x: int,
    y: int,
    session: requests.Session | None = None,
    timeout: float = 15.0,
    retries: int = 2,
    min_interval: float = 0.04,
) -> bytes:
    """Fetch one tile (cache-first), returning raw PNG bytes.

    Raises :class:`TileError` on failure.  Used by the local tile proxy.
    """
    if provider not in PROVIDERS:
        raise TileError(f"unknown tile provider: {provider}")
    cache = CACHE_DIR / provider / str(z) / str(x) / f"{y}.png"
    if cache.exists():
        return cache.read_bytes()
    http = session or requests
    url, _ = _tile_url(provider, z, x, y)
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            time.sleep(min_interval)
            resp = http.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            if resp.status_code == 200:
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(".tmp")
                tmp.write_bytes(resp.content)
                tmp.replace(cache)
                return resp.content
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise TileError(f"HTTP {resp.status_code} for {url}")
        except TileError:
            raise
        except Exception as exc:  # network errors etc.
            last_err = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
    raise TileError(f"failed to fetch {url}: {last_err}")


def fetch_tile(
    provider: str,
    z: int,
    x: int,
    y: int,
    session: requests.Session | None = None,
    timeout: float = 15.0,
    retries: int = 2,
    min_interval: float = 0.04,
) -> Image.Image:
    """Fetch one tile (cache-first) as a PIL image."""
    import io

    return Image.open(io.BytesIO(fetch_tile_raw(
        provider, z, x, y, session=session, timeout=timeout,
        retries=retries, min_interval=min_interval,
    ))).convert("RGB")


def composite_tiles(
    provider: str,
    z: int,
    x_min: int,
    x_max: int,
    y_min: int,
    y_max: int,
    session: requests.Session | None = None,
    on_error=None,
) -> Image.Image:
    """Fetch and stitch a tile range into one RGB image.

    ``x_min``/``y_min``/``x_max``/``y_max`` are inclusive.  Missing tiles
    render as light gray (and are reported via *on_error* when given) so a
    partial network failure degrades gracefully instead of crashing.
    """
    w = (x_max - x_min + 1) * TILE
    h = (y_max - y_min + 1) * TILE
    canvas = Image.new("RGB", (w, h), (222, 222, 222))
    session = session or requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            try:
                img = fetch_tile(provider, z, x, y, session=session)
                canvas.paste(img, ((x - x_min) * TILE, (y - y_min) * TILE))
            except TileError as exc:
                if on_error is not None:
                    on_error(exc)
    return canvas


def tile_range_for_bbox(
    provider: str,
    z: int,
    lon_min: float,
    lat_min: float,
    lon_max: float,
    lat_max: int | float,
) -> tuple[int, int, int, int]:
    """Inclusive tile range covering a lon/lat bbox at zoom *z*."""
    x_min = int(math.floor(lon_to_px(lon_min, z) / TILE))
    x_max = int(math.floor(lon_to_px(lon_max, z) / TILE))
    # y grows southward; lat_max is the northern edge.
    y_min = int(math.floor(lat_to_px(lat_max, z) / TILE))
    y_max = int(math.floor(lat_to_px(lat_min, z) / TILE))
    return x_min, x_max, y_min, y_max
