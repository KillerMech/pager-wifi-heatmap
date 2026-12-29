"""Server-side PNG heatmap rendering: OSM tiles + matplotlib heat raster.

The map is drawn in lon/lat (plate carree) space, which is accurate enough
for city-scale survey areas.  The heat layer is a cell-grid raster (mean RSSI
or unique-AP density) smoothed with a normalized Gaussian so empty cells do
not bleed into coverage gaps.
"""

from __future__ import annotations

import math
from pathlib import Path

import matplotlib
import matplotlib.colors

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from . import tiles  # noqa: E402
from .model import SIGNAL_STOPS, cell_grid, data_bounds, dense_raster  # noqa: E402

#: Signal-strength ramp, shared with the HTML renderer: light blue (weak)
#: through yellow/orange to red (strong).  Reddest = best signal.
_RSSI_CMAP = matplotlib.colors.LinearSegmentedColormap.from_list(
    "signal", SIGNAL_STOPS)
_DENSITY_CMAP = "YlOrRd"
_RSSI_VMAX, _RSSI_VMIN = -30.0, -95.0

_NICE_SCALE_M = (10, 20, 50, 100, 200, 500, 1000, 2000, 5000)


def render_png(
    df,
    out_path: str | Path,
    *,
    cell_m: float | None = None,
    mode: str = "rssi",
    provider: str = "osm",
    basemap: bool = True,
    width: int = 1800,
    dpi: int = 150,
    title: str | None = None,
    subtitle: str | None = None,
    bbox=None,
    show_track: bool = True,
    show_points: bool = False,
    session=None,
):
    """Render *df* to a PNG heatmap at *out_path*.

    Parameters
    ----------
    cell_m:
        Heat-grid cell size in meters. Default: auto (~span/120, clamped
        4-25 m, but never smaller than ~4 image pixels) so sparse and dense
        surveys, street-level and city-wide extents, all look reasonable.
    mode:
        ``"rssi"`` (mean signal per cell) or ``"density"`` (unique APs per cell).
    basemap:
        Fetch basemap tiles (see :mod:`heatmap.tiles` providers). ``False``
        draws a plain background (offline).
    bbox:
        Optional ``(west, south, east, north)`` extent override.

    Returns a small stats dict (zoom, tiles, extent, cell size).
    """
    if df.empty:
        raise ValueError("cannot render an empty DataFrame")

    # ---- extent & zoom ----------------------------------------------------
    if bbox is None:
        bbox = data_bounds(df)
    w, s, e, n = bbox
    lon_span, lat_span = max(e - w, 1e-6), max(n - s, 1e-6)
    lat0 = (s + n) / 2.0
    aspect = lat_span / (lon_span * math.cos(math.radians(lat0)))  # h/w in "real" terms
    height = int(max(width * 0.45, min(width * 1.6, width * aspect)))
    z = tiles.fit_zoom(w, s, e, n, width, height)
    z = min(z, tiles.max_zoom(provider))  # providers cap zoom (e.g. OpenTopoMap 17)

    # ---- background -------------------------------------------------------
    tile_errors: list = []
    n_tiles = 0
    if basemap:
        x_min, x_max, y_min, y_max = tiles.tile_range_for_bbox(provider, z, w, s, e, n)
        # Cap tile count as a safety net.
        while (x_max - x_min + 1) * (y_max - y_min + 1) > 400:
            z -= 1
            x_min, x_max, y_min, y_max = tiles.tile_range_for_bbox(provider, z, w, s, e, n)
        bg = tiles.composite_tiles(
            provider, z, x_min, x_max, y_min, y_max, session=session,
            on_error=tile_errors.append,
        )
        n_tiles = (x_max - x_min + 1) * (y_max - y_min + 1)
        # Extent of the stitched canvas in lon/lat.
        img_lon_min = tiles.px_to_lon(x_min * tiles.TILE, z)
        img_lon_max = tiles.px_to_lon((x_max + 1) * tiles.TILE, z)
        img_lat_min = tiles.px_to_lat((y_max + 1) * tiles.TILE, z)
        img_lat_max = tiles.px_to_lat(y_min * tiles.TILE, z)
    else:
        img_lon_min, img_lon_max, img_lat_min, img_lat_max = w, e, s, n

    # ---- heat raster ------------------------------------------------------
    if cell_m is None:
        cell_m = float(np.clip(max(lon_span, lat_span) * 111320.0 / 120.0, 4.0, 25.0))
        # Keep heat readable at the chosen zoom: on wide extents the 4-25 m
        # cells shrink to sub-pixel, so grow them to ~4 px on the image.
        cell_m = max(cell_m, max(lon_span, lat_span) * 111_320.0 / width * 4.0)
    # Memory guard: coarsen cells until the heat grid is bounded, so a stray
    # far-away fix (planetary bbox) can't allocate a gigantic raster.
    max_cells = 25_000_000  # ~5000 x 5000
    while True:
        n_rows = math.ceil(lat_span * 110_574.0 / cell_m)
        n_cols = math.ceil(lon_span * 111_320.0 * math.cos(math.radians(lat0)) / cell_m)
        if n_rows * n_cols <= max_cells or cell_m >= 10_000.0:
            break
        cell_m *= 2.0
    cells, grid_meta = cell_grid(df, cell_m=cell_m, bbox=bbox, mode=mode)
    raster = dense_raster(cells, grid_meta, sigma_cells=2.5)
    finite = raster[np.isfinite(raster)]
    if finite.size:
        lo_p, hi_p = np.percentile(finite, [2, 98])
    else:
        lo_p, hi_p = (_RSSI_VMIN, _RSSI_VMAX) if mode == "rssi" else (0.0, 1.0)
    if mode == "rssi":
        vmin = max(float(lo_p) - 5.0, _RSSI_VMIN - 10.0)
        vmax = min(float(hi_p) + 5.0, _RSSI_VMAX + 10.0)
        cmap = _RSSI_CMAP
        cbar_label = "Mean RSSI (dBm)"
    else:
        vmin, vmax = 0.0, max(float(hi_p), 1.0)
        cmap = _DENSITY_CMAP
        cbar_label = "Unique APs per cell"
    if vmax <= vmin:
        vmax = vmin + 1.0
    cmap = plt.get_cmap(cmap).copy()
    try:
        # NaN cells render transparent.
        cmap = cmap.with_extremes(bad=(0.0, 0.0, 0.0, 0.0))
    except (AttributeError, TypeError):
        cmap.set_bad(alpha=0.0)

    # ---- figure -----------------------------------------------------------
    fig_w_in = width / dpi
    fig_h_in = height / dpi
    fig, ax = plt.subplots(figsize=(fig_w_in, fig_h_in), dpi=dpi)
    fig.patch.set_facecolor("#202020")
    ax.set_facecolor("#2a2a2a")

    if basemap:
        ax.imshow(
            np.asarray(bg),
            extent=(img_lon_min, img_lon_max, img_lat_min, img_lat_max),
            interpolation="bilinear",
            zorder=1,
        )
    im = ax.imshow(
        raster,
        extent=(
            grid_meta["lon_min"],
            grid_meta["lon_min"] + grid_meta["ncol"] * grid_meta["dlon"],
            grid_meta["lat_min"],
            grid_meta["lat_min"] + grid_meta["nrow"] * grid_meta["dlat"],
        ),
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        alpha=0.72,
        interpolation="bilinear",
        zorder=3,
    )

    if show_track and len(df) > 1:
        for seg in _track_segments(df):
            lons, lats = zip(*seg)
            ax.plot(
                lons, lats,
                color="#111111", lw=2.6, alpha=0.55, zorder=4,
                solid_capstyle="round",
            )
            ax.plot(
                lons, lats,
                color="#66aaff", lw=1.2, alpha=0.9, zorder=5,
                solid_capstyle="round",
            )

    if show_points:
        pts = df if len(df) <= 20000 else df.iloc[:: max(1, len(df) // 20000)]
        ax.scatter(
            pts["lon"], pts["lat"],
            c=pts["rssi"].to_numpy(dtype=float),
            cmap=_RSSI_CMAP, vmin=_RSSI_VMIN, vmax=_RSSI_VMAX,
            s=5, alpha=0.5, linewidths=0, zorder=6,
        )

    # ---- scale bar ----------------------------------------------------------
    m_per_deg_lon = 111320.0 * math.cos(math.radians(lat0))
    extent_w_deg = img_lon_max - img_lon_min
    px_per_deg = width / extent_w_deg
    target_px = 140.0
    nice_m = next(
        (m for m in _NICE_SCALE_M if m * px_per_deg / m_per_deg_lon >= target_px * 0.6),
        _NICE_SCALE_M[-1],
    )
    bar_deg = nice_m / m_per_deg_lon
    x0 = img_lon_min + 0.03 * extent_w_deg
    y0 = img_lat_min + 0.04 * (img_lat_max - img_lat_min)
    ax.plot([x0, x0 + bar_deg], [y0, y0], color="#111111", lw=5, zorder=7,
            solid_capstyle="butt")
    ax.plot([x0, x0 + bar_deg], [y0, y0], color="#ffffff", lw=2.5, zorder=8,
            solid_capstyle="butt")
    ax.text(x0 + bar_deg / 2, y0 + 0.012 * (img_lat_max - img_lat_min),
            _fmt_scale(nice_m), ha="center", va="bottom", color="#ffffff",
            fontsize=9, fontweight="bold", zorder=9,
            path_effects=_stroke("#111111"))

    # ---- attribution ---------------------------------------------------------
    attr = tiles.PROVIDERS.get(provider, ("", "Map data", ""))[1] if basemap else ""
    if attr:
        ax.text(
            0.995, 0.008, attr, transform=ax.transAxes, ha="right", va="bottom",
            fontsize=7, color="#333333", zorder=10,
            bbox=dict(boxstyle="round,pad=0.25", fc="#ffffff", ec="none", alpha=0.75),
        )

    # ---- colorbar ---------------------------------------------------------------
    cbar = fig.colorbar(im, ax=ax, shrink=0.72, pad=0.012)
    cbar.set_label(cbar_label, color="#e8e8e8", fontsize=9)
    cbar.ax.tick_params(colors="#e8e8e8", labelsize=8)
    cbar.outline.set_visible(False)

    # ---- title ---------------------------------------------------------------------
    if title:
        head = title
    else:
        head = "WiFi AP heatmap"
    sub = subtitle or _default_subtitle(df, mode, cell_m)
    ax.set_title(
        f"{head}\n{sub}",
        color="#f0f0f0", fontsize=12, loc="left", pad=10,
    )
    ax.set_axis_off()
    fig.tight_layout(pad=0.6)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=fig.get_facecolor())
    plt.close(fig)

    return {
        "zoom": z,
        "tiles": n_tiles if basemap else 0,
        "tile_errors": len(tile_errors),
        "cell_m": cell_m,
        "mode": mode,
        "bbox": bbox,
        "path": str(out_path),
    }


def _stroke(color: str):
    import matplotlib.patheffects as pe

    return [pe.withStroke(linewidth=2.5, foreground=color)]


#: Consecutive fixes farther apart than this (meters) are GPS glitches or
#: session teleports, not travel; tracks split there instead of drawing a
#: straight line across the map.
TRACK_JUMP_M = 100.0

#: Consecutive fixes implying a speed above this (m/s) are GPS jitter — a
#: stationary pager wobbles tens of meters per second — not travel.  Without
#: this gate, jitter around a listening spot renders as a radial scribble.
TRACK_MAX_MPS = 35.0

#: Wobble (stay-point) gate: over WOBBLE_WINDOW_S seconds, a stretch whose
#: net displacement is under WOBBLE_RATIO of its path length is a parked
#: pager with a loose GPS fix, not travel.  Speed alone cannot separate
#: wobble from driving (wobble is fast but zero-mean), so links into wobble
#: points are dropped.
WOBBLE_WINDOW_S = 20.0
WOBBLE_MIN_PATH_M = 60.0
WOBBLE_RATIO = 0.25


def _track_segments(df: pd.DataFrame) -> list[list[tuple[float, float]]]:
    """Per-source GPS tracks split at impossible jumps.

    Returns a list of ``[(lon, lat), ...]`` segments, one per contiguous
    stretch within a single source file (sorted by timestamp).
    """
    segments: list[list[tuple[float, float]]] = []
    for _, grp in df.groupby("src", sort=False):
        grp = grp.sort_values("ts")
        fixes = _collapse_same_ts([(int(t), float(lat), float(lon))
                                   for t, lat, lon
                                   in zip(grp["ts"], grp["lat"], grp["lon"])])
        wobble = _wobble_flags(fixes)
        cur: list[tuple[float, float]] = []
        prev = None
        prev_ts = 0
        for i, (ts, lat, lon) in enumerate(fixes):
            if wobble[i]:
                # If the stay-point continues past this fix, the last point
                # kept by the previous segment dangles inside the wobble
                # zone (the episode's first link is undetectable): drop it.
                if i + 1 < len(wobble) and wobble[i + 1] and len(cur) > 1:
                    cur.pop()
                if len(cur) > 1:
                    segments.append(cur)
                cur = []
            if prev is not None:
                dm = (lat - prev[1]) * 110_574.0
                dl = (lon - prev[0]) * 111_320.0 * math.cos(math.radians(lat))
                dist = math.hypot(dm, dl)
                dt = ts - prev_ts
                # m/s when time advances; raw meters when timestamps tie
                # (a same-second teleport is a glitch, a duplicate fix is not).
                speed = dist / dt if dt > 0 else dist
                if dist > TRACK_JUMP_M or speed > TRACK_MAX_MPS:
                    if len(cur) > 1:
                        segments.append(cur)
                    cur = []
            cur.append((lon, lat))
            prev = (lon, lat)
            prev_ts = ts
        if len(cur) > 1:
            segments.append(cur)
    return segments


def _collapse_same_ts(fixes: list[tuple[int, float, float]]) -> list[tuple[int, float, float]]:
    """Merge fixes sharing a timestamp into one centroid.

    The pager logs several scans per second; a same-second burst is a single
    GPS measurement carrying intra-burst wobble.  Averaging it removes the
    wobble at the source instead of drawing it as a scribble.
    """
    out: list[list] = []
    for ts, lat, lon in fixes:
        if out and out[-1][0] == ts:
            out[-1][1] += (lat - out[-1][1]) / 2.0
            out[-1][2] += (lon - out[-1][2]) / 2.0
        else:
            out.append([ts, lat, lon])
    return [(int(t), lat, lon) for t, lat, lon in out]


def _wobble_flags(fixes: list[tuple[int, float, float]]) -> list[bool]:
    """Mark fixes where net displacement over a sliding window is a small
    fraction of path length: a parked pager, not travel."""

    def dist_m(a: tuple[float, float], b: tuple[float, float]) -> float:
        dm = (b[0] - a[0]) * 110_574.0
        dl = (b[1] - a[1]) * 111_320.0 * math.cos(math.radians(b[0]))
        return math.hypot(dm, dl)

    flags = [False] * len(fixes)
    j = 0
    path = 0.0
    for i in range(1, len(fixes)):
        d_link = dist_m(fixes[i - 1][1:], fixes[i][1:])
        dt = fixes[i][0] - fixes[i - 1][0]
        speed = d_link / dt if dt > 0 else d_link
        if d_link > TRACK_JUMP_M or speed > TRACK_MAX_MPS:
            j = i  # teleport: restart the window so the jump never
            path = 0.0  # poisons the path length of honest links after it
            continue
        path += d_link
        while j < i and fixes[i][0] - fixes[j][0] > WOBBLE_WINDOW_S:
            path -= dist_m(fixes[j][1:], fixes[j + 1][1:])
            j += 1
        net = dist_m(fixes[j][1:], fixes[i][1:])
        if path > WOBBLE_MIN_PATH_M and net < WOBBLE_RATIO * path:
            flags[i] = True
    # Second pass: an oscillating wobble flags every other fix; a point with
    # wobble-flagged neighbours on both sides is inside the same stay-point,
    # so flag it too (repeat until stable).
    changed = True
    while changed:
        changed = False
        for i in range(1, len(fixes) - 1):
            if not flags[i] and flags[i - 1] and flags[i + 1]:
                flags[i] = True
                changed = True
    return flags


def _fmt_scale(m: float) -> str:
    return f"{m} m" if m < 1000 else f"{m / 1000:g} km"


def _default_subtitle(df, mode: str, cell_m: float) -> str:
    n_obs = len(df)
    n_aps = df["bssid"].nunique()
    t0, t1 = df["ts"].min(), df["ts"].max()
    span = _fmt_span(int(t1) - int(t0))
    return (
        f"{n_obs:,} observations · {n_aps} APs · span {span} UTC · "
        f"heat: {'mean RSSI' if mode == 'rssi' else 'AP density'} @ {cell_m:.0f} m cells"
    )


def _fmt_span(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
