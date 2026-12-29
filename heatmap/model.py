"""Filtering, AP summaries, and cell-grid aggregation for survey data.

All functions operate on the normalized DataFrame produced by
:mod:`heatmap.wigle_csv` and return new DataFrames (never mutate input).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

#: Human-readable labels for encryption classification flags.
ENC_LABELS = {
    "open": "Open",
    "wep": "WEP",
    "wpa": "WPA",
    "wpa2": "WPA2",
    "wpa3": "WPA3",
    "enterprise": "Enterprise",
    "owe": "OWE",
    "unknown": "Unknown",
    "ble": "BLE",
}

#: Bit positions used by the HTML renderer's compact enc encoding.
ENC_BITS = {
    "open": 1,
    "wep": 2,
    "wpa": 4,
    "wpa2": 8,
    "wpa3": 16,
    "enterprise": 32,
    "owe": 64,
    "unknown": 128,
    "ble": 256,
}

BANDS = ("2.4", "5", "6")

M_PER_DEG_LAT = 110574.0
M_PER_DEG_LON_EQ = 111320.0

#: Signal-strength color ramp shared by both renderers, weak -> strong:
#: light blue, blue, green, yellow, orange, red.  Reddest = best signal.
#: Stops are saturated enough to stay visible over a light basemap; below
#: the light-blue end the field fades to nothing (no obs, or fringe alpha).
SIGNAL_STOPS = ["#9ecae1", "#2c7bb6", "#66bd63", "#fee391", "#fd8d3c", "#e31a1c"]


def to_epoch(value) -> int | None:
    """Normalize a CLI/user time value to epoch seconds (UTC).

    Accepts epoch ints/floats, ``datetime`` (naive assumed UTC), and ISO-ish
    strings via :func:`heatmap.wigle_csv.parse_timestamp`.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp())
    from .wigle_csv import parse_timestamp

    return parse_timestamp(value)


def apply_filters(
    df: pd.DataFrame,
    ssid_regex: str | None = None,
    bssids=None,
    bands=None,
    enc=None,
    since=None,
    until=None,
    bbox=None,
    min_accuracy: float | None = None,
    rssi_min: float | None = None,
    rssi_max: float | None = None,
) -> pd.DataFrame:
    """Apply the standard filter set to a normalized survey DataFrame.

    Parameters
    ----------
    ssid_regex:
        Case-insensitive regex matched against SSIDs (hidden SSIDs never match).
    bssids:
        One BSSID or an iterable of BSSIDs (case-insensitive, exact match).
    bands:
        Iterable of band labels to keep ("2.4", "5", "6"). Rows with an
        unknown band are dropped when this filter is active.
    enc:
        Iterable of encryption flags; a row matches when its flag set
        intersects the selection (so a WPA3/WPA2 transition network matches
        both ``wpa2`` and ``wpa3``).
    since / until:
        Inclusive epoch-second bounds on ``ts`` (see :func:`to_epoch`).
    bbox:
        ``(west, south, east, north)`` inclusive lon/lat bounds.
    min_accuracy:
        Drop rows whose GPS accuracy exceeds this many meters (rows with
        unknown accuracy are kept).
    rssi_min / rssi_max:
        Inclusive dBm bounds.
    """
    out = df
    if ssid_regex:
        out = out[out["ssid"].str.contains(ssid_regex, case=False, regex=True, na=False)]
    if bssids is not None:
        if isinstance(bssids, str):
            bssids = [bssids]
        want = {str(b).strip().upper() for b in bssids}
        out = out[out["bssid"].isin(want)]
    if bands:
        want = {str(b) for b in bands}
        out = out[out["band"].isin(want)]
    if enc:
        want = {str(e) for e in enc}
        out = out[out["enc"].map(lambda s: bool(set(s) & want))]
    since = to_epoch(since)
    until = to_epoch(until)
    if since is not None:
        out = out[out["ts"] >= since]
    if until is not None:
        out = out[out["ts"] <= until]
    if bbox is not None:
        w, s, e, n = bbox
        out = out[
            (out["lon"] >= w) & (out["lon"] <= e)
            & (out["lat"] >= s) & (out["lat"] <= n)
        ]
    if min_accuracy is not None:
        out = out[out["acc"].isna() | (out["acc"] <= min_accuracy)]
    if rssi_min is not None:
        out = out[out["rssi"] >= rssi_min]
    if rssi_max is not None:
        out = out[out["rssi"] <= rssi_max]
    return out


def data_bounds(df: pd.DataFrame, pad_m: float = 60.0, pad_frac: float = 0.08):
    """Return ``(lon_min, lat_min, lon_max, lat_max)`` padded around the data.

    Padding is ``max(pad_m, pad_frac * span)`` on each side, in meters
    (converted to degrees at the data's mean latitude).
    """
    if df.empty:
        raise ValueError("cannot compute bounds of an empty DataFrame")
    lat_min, lat_max = float(df["lat"].min()), float(df["lat"].max())
    lon_min, lon_max = float(df["lon"].min()), float(df["lon"].max())
    lat0 = (lat_min + lat_max) / 2.0
    m_per_deg_lon = M_PER_DEG_LON_EQ * math.cos(math.radians(lat0))
    span_lon = max(lon_max - lon_min, 1e-9)
    span_lat = max(lat_max - lat_min, 1e-9)
    pad_lat = max(pad_m, pad_frac * span_lat * M_PER_DEG_LAT) / M_PER_DEG_LAT
    pad_lon = max(pad_m, pad_frac * span_lon * m_per_deg_lon) / m_per_deg_lon
    return (
        lon_min - pad_lon,
        lat_min - pad_lat,
        lon_max + pad_lon,
        lat_max + pad_lat,
    )


_AP_SUMMARY_COLUMNS = [
    "bssid", "ssids", "n_obs", "first_seen", "last_seen", "rssi_min",
    "rssi_max", "rssi_mean", "bands", "channels", "enc", "hidden",
]


def ap_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Per-BSSID summary, sorted by observation count (descending)."""
    if df.empty:
        return pd.DataFrame(columns=_AP_SUMMARY_COLUMNS)
    g = df.groupby("bssid", sort=False)
    out = pd.DataFrame({
        "ssids": g["ssid"].apply(
            lambda s: ", ".join(sorted({x for x in s if x})) or "(hidden)"
        ),
        "n_obs": g.size(),
        "first_seen": g["ts"].min(),
        "last_seen": g["ts"].max(),
        "rssi_min": g["rssi"].min(),
        "rssi_max": g["rssi"].max(),
        "rssi_mean": g["rssi"].mean().round(1),
        "bands": g["band"].apply(
            lambda s: "/".join(sorted({str(x) for x in s if pd.notna(x)})) or "?"
        ),
        "channels": g["ch"].apply(
            lambda s: ",".join(str(int(x)) for x in sorted({int(x) for x in s if pd.notna(x)}))
        ),
        "hidden": g["ssid"].apply(lambda s: all((not x) for x in s)),
    })
    out["enc"] = g["enc"].apply(lambda ss: "+".join(sorted(set().union(*ss)))).values
    return out.sort_values("n_obs", ascending=False).reset_index()[_AP_SUMMARY_COLUMNS]


def cell_grid(
    df: pd.DataFrame,
    cell_m: float = 10.0,
    bbox=None,
    mode: str = "rssi",
):
    """Bin observations into square geographic cells.

    Returns ``(cells, meta)`` where *cells* has columns ``la``, ``lo`` (cell
    indices), ``lat``, ``lon`` (cell centers), ``n_obs``, ``n_aps``,
    ``rssi_mean``, ``rssi_max``, and ``value`` (the selected mode: mean RSSI
    or unique-AP count), and *meta* describes the grid geometry.
    """
    if df.empty:
        empty = pd.DataFrame(
            columns=["la", "lo", "lat", "lon", "n_obs", "n_aps",
                     "rssi_mean", "rssi_max", "value"]
        )
        return empty, {"cell_m": cell_m, "mode": mode}
    if bbox is None:
        lon_min, lat_min, lon_max, lat_max = data_bounds(df, pad_m=cell_m, pad_frac=0.0)
    else:
        w, s, e, n = bbox
        lon_min, lat_min, lon_max, lat_max = w, s, e, n
    lat0 = (lat_min + lat_max) / 2.0
    m_per_deg_lon = M_PER_DEG_LON_EQ * math.cos(math.radians(lat0))
    dlat = cell_m / M_PER_DEG_LAT
    dlon = cell_m / m_per_deg_lon
    la = np.floor((df["lat"].to_numpy() - lat_min) / dlat).astype(np.int64)
    lo = np.floor((df["lon"].to_numpy() - lon_min) / dlon).astype(np.int64)
    work = df.assign(_la=la, _lo=lo)
    g = work.groupby(["_la", "_lo"], sort=False)
    cells = pd.DataFrame({
        "n_obs": g.size(),
        "n_aps": g["bssid"].nunique(),
        "rssi_mean": g["rssi"].mean(),
        "rssi_max": g["rssi"].max(),
    }).reset_index()
    cells["lat"] = lat_min + (cells["_la"].to_numpy() + 0.5) * dlat
    cells["lon"] = lon_min + (cells["_lo"].to_numpy() + 0.5) * dlon
    cells["value"] = cells["rssi_mean"] if mode == "rssi" else cells["n_aps"].astype(float)
    meta = {
        "cell_m": cell_m,
        "mode": mode,
        "lat_min": lat_min,
        "lon_min": lon_min,
        "dlat": dlat,
        "dlon": dlon,
        "nrow": int(cells["_la"].max()) + 1,
        "ncol": int(cells["_lo"].max()) + 1,
    }
    return cells, meta


def dense_raster(cells: pd.DataFrame, meta: dict, sigma_cells: float = 2.0):
    """Flatten occupied cell values into a smoothed 2-D raster.

    Returns an ``(nrow, ncol)`` float array with row 0 at the **north** edge
    (image convention) and NaN where no data (or negligible smoothing weight)
    exists.  Uses a normalized Gaussian convolution so empty cells do not
    bleed values into coverage gaps.
    """
    from scipy.ndimage import gaussian_filter

    nrow, ncol = meta["nrow"], meta["ncol"]
    values = np.full((nrow, ncol), np.nan)
    if cells.empty:
        return values
    la = cells["_la"].to_numpy()
    lo = cells["_lo"].to_numpy()
    # Clip to grid (defensive) and flip rows so index 0 = north.
    la = np.clip(la, 0, nrow - 1)
    lo = np.clip(lo, 0, ncol - 1)
    vals = cells["value"].to_numpy(dtype=float)
    values[(nrow - 1) - la, lo] = vals
    mask = np.isfinite(values)
    filled = np.where(mask, values, 0.0)
    sigma = max(sigma_cells, 0.5)
    sm_vals = gaussian_filter(filled * mask, sigma=sigma)
    sm_mask = gaussian_filter(mask.astype(float), sigma=sigma)
    out = np.where(sm_mask > 1e-3, sm_vals / np.maximum(sm_mask, 1e-9), np.nan)
    return out
