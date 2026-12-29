"""Bluetooth LE / BT detection analysis for WiFi Pineapple Pager loot.

NetRider writes BLE detections to ``wigle-bt-*.csv`` sidecars (same CSV
dialect as the WiFi files: ``Type`` = ``BLE`` or ``BT``, the SSID column
carries the advertised device name when the advertisement has one, and the
MAC column carries the Bluetooth address).  This module analyzes those rows
into a per-device report:

* one row per address: observation count, first/last seen, presence span,
  RSSI min/mean/max/last, the strongest observation ("likely location"),
  distinct 20 m cells visited, and spatial spread;
* address-kind detection: the IEEE locally-administered bit (bit 1 of the
  first octet) marks privacy-randomized addresses, which rotate — those
  devices cannot be tracked by address with confidence, and the report says
  so instead of pretending otherwise;
* optional OUI vendor enrichment from the official IEEE registry
  (cached under ``~/.cache/pager-wifi-heatmap/``; skipped entirely with
  ``--no-vendors`` or when offline);
* advertised-name families: the same name on several addresses is flagged
  (one device rotating MACs, or several units of one model).

Outputs: a terminal table (``heatmap ble``), ``ble-devices.csv`` (one row
per device), and ``ble-report.html`` (interactive map: every observation as
a colored dot, per-device tracks, a searchable device list, and a detail
card with an RSSI-over-time sparkline).
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import __version__
from .model import M_PER_DEG_LAT, M_PER_DEG_LON_EQ, data_bounds

_MAC_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")

#: Columns of the per-device summary produced by :func:`analyze_devices`.
DEVICE_COLUMNS = [
    "mac", "names", "vendor", "local", "btype", "auth",
    "n_obs", "first_seen", "last_seen", "span_s",
    "rssi_min", "rssi_mean", "rssi_max", "rssi_last",
    "best_rssi", "best_lat", "best_lon", "best_ts",
    "cells", "spread_m", "family_n",
]

# Categorical marker palette (distinct hues; assigned by rank, deterministic).
_PALETTE = [
    "#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4",
    "#f032e6", "#bfef45", "#fabed4", "#469990", "#dcbeff", "#9a6324",
    "#800000", "#808000", "#000075", "#aaffc3", "#808000", "#ffd8b1",
    "#000075", "#a9a9a9", "#1abc9c", "#e67e22", "#9b59b6", "#34495e",
]


# ---------------------------------------------------------------------------
# Address helpers
# ---------------------------------------------------------------------------

def is_locally_administered(mac: str) -> bool:
    """True when the IEEE locally-administered bit is set (privacy-randomized).

    Bluetooth random addresses (and most spoofed/vendored-private MACs) set
    bit 1 of the first octet; such addresses rotate, so address-keyed
    identity is approximate.
    """
    try:
        return bool(int(mac[:2], 16) & 0x02)
    except (ValueError, IndexError):
        return False


def oui_of(mac: str) -> str:
    """First three octets of a MAC, colon form (``7C:09:BB``)."""
    return mac[:8].upper()


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# IEEE OUI vendor database
# ---------------------------------------------------------------------------

_OUI_URL = "https://standards-oui.ieee.org/oui/oui.csv"


def oui_cache_path() -> Path:
    """Where the downloaded IEEE OUI registry CSV is cached."""
    return Path.home() / ".cache" / "pager-wifi-heatmap" / "oui.csv"


def parse_oui_csv(text: str) -> dict[str, str]:
    """Parse the IEEE OUI registry CSV into ``{OUI: organization}``.

    The registry columns are ``Registry,Assignment,Organization Name,
    Organization Address``; assignments are six uppercase hex digits
    (colons optional).  Unparseable rows are skipped.
    """
    db: dict[str, str] = {}
    reader = csv.reader(io.StringIO(text))
    for rec in reader:
        if len(rec) < 3:
            continue
        assign = rec[1].strip().upper().replace(":", "")
        org = rec[2].strip()
        if re.fullmatch(r"[0-9A-F]{6}", assign) and org:
            db[assign] = org
    return db


def load_vendor_db(refresh: bool = False, timeout: float = 20.0) -> dict[str, str]:
    """Return the cached IEEE OUI database, downloading it when missing.

    Returns ``{}`` on any failure (offline, timeout, bad data) so callers
    can degrade gracefully — vendor names are enrichment, never required.
    """
    path = oui_cache_path()
    if refresh or not path.exists():
        try:
            import requests  # already a project dependency (tiles.py)

            path.parent.mkdir(parents=True, exist_ok=True)
            resp = requests.get(
                _OUI_URL,
                headers={"User-Agent": f"pager-wifi-heatmap/{__version__}"},
                timeout=timeout)
            if resp.status_code != 200 or not resp.content:
                return {}
            path.write_bytes(resp.content)
        except Exception:
            return {}
    try:
        return parse_oui_csv(path.read_text(encoding="latin-1", errors="replace"))
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Per-device analysis
# ---------------------------------------------------------------------------

def _btype(auth: str) -> str:
    u = (auth or "").upper()
    if "[BT]" in u:
        return "BT"
    if "[LE]" in u:
        return "LE"
    return "?"


def analyze_devices(df: pd.DataFrame, cell_m: float = 20.0,
                    vendors: dict[str, str] | None = None) -> pd.DataFrame:
    """Summarize BLE/BT observations into one row per address.

    *df* uses the normalized loot schema (``net`` already filtered to BLE by
    the caller).  Returns a frame with :data:`DEVICE_COLUMNS`, sorted by
    observation count (desc), then strongest RSSI (desc), then MAC.
    """
    if df.empty:
        return pd.DataFrame(columns=DEVICE_COLUMNS)

    lat_min = float(df["lat"].min())
    lon_min = float(df["lon"].min())
    lat0 = float(df["lat"].mean())
    dlat = cell_m / M_PER_DEG_LAT
    dlon = cell_m / (M_PER_DEG_LON_EQ * math.cos(math.radians(lat0)))

    rows: list[dict] = []
    for mac, grp in df.groupby("bssid", sort=False):
        grp = grp.sort_values("ts", kind="stable")
        n = len(grp)
        rssi = grp["rssi"].astype("float64")
        if rssi.notna().any():
            best = grp.loc[rssi.idxmax()]
            best_rssi = int(best["rssi"])
        else:
            best = grp.iloc[-1]
            best_rssi = int(rssi.iloc[-1]) if pd.notna(rssi.iloc[-1]) else -100
        la = np.floor((grp["lat"].to_numpy() - lat_min) / dlat).astype(np.int64)
        lo = np.floor((grp["lon"].to_numpy() - lon_min) / dlon).astype(np.int64)
        cells = int(len(set(zip(la.tolist(), lo.tolist()))))
        clat = float(grp["lat"].mean())
        clon = float(grp["lon"].mean())
        spread = max((_haversine_m(clat, clon, float(a), float(b))
                      for a, b in zip(grp["lat"], grp["lon"])), default=0.0)
        names = sorted({s for s in grp["ssid"] if s})
        auths = [a for a in grp["auth"] if a]
        rows.append({
            "mac": mac,
            "names": " | ".join(names),
            "vendor": "",
            "local": is_locally_administered(mac),
            "btype": _btype(auths[0]) if auths else "?",
            "auth": auths[0] if auths else "",
            "n_obs": n,
            "first_seen": int(grp["ts"].min()),
            "last_seen": int(grp["ts"].max()),
            "span_s": int(grp["ts"].max() - grp["ts"].min()),
            "rssi_min": int(rssi.min()) if rssi.notna().any() else -100,
            "rssi_mean": round(float(rssi.mean()), 1) if rssi.notna().any() else -100.0,
            "rssi_max": int(rssi.max()) if rssi.notna().any() else -100,
            "rssi_last": int(rssi.iloc[-1]) if pd.notna(rssi.iloc[-1]) else -100,
            "best_rssi": best_rssi,
            "best_lat": round(float(best["lat"]), 6),
            "best_lon": round(float(best["lon"]), 6),
            "best_ts": int(best["ts"]),
            "cells": cells,
            "spread_m": round(spread, 1),
            "family_n": 0,
        })

    out = pd.DataFrame(rows)

    # Vendor enrichment (universally-administered addresses only: the OUI of
    # a randomized address is meaningless).
    if vendors:
        out["vendor"] = [
            vendors.get(oui_of(m).replace(":", ""), "") if not loc else ""
            for m, loc in zip(out["mac"], out["local"])
        ]

    # Advertised-name families: how many distinct addresses share each name.
    name_owners: dict[str, set] = {}
    for mac, names in zip(out["mac"], out["names"]):
        for nm in (names.split(" | ") if names else []):
            name_owners.setdefault(nm, set()).add(mac)
    if name_owners:
        out["family_n"] = [
            max((len(name_owners[nm]) for nm in (names.split(" | ") if names else [])),
                default=0)
            for names in out["names"]
        ]

    out = out.sort_values(["n_obs", "rssi_max", "mac"],
                          ascending=[False, False, True]).reset_index(drop=True)
    return out[DEVICE_COLUMNS]


def devices_to_csv(devices: pd.DataFrame) -> str:
    """Serialize the device summary to CSV text (timestamps as ISO UTC)."""
    out = devices.copy()
    for col in ("first_seen", "last_seen", "best_ts"):
        out[col] = out[col].map(
            lambda ts: datetime.fromtimestamp(int(ts), tz=timezone.utc)
            .strftime("%Y-%m-%d %H:%M:%S"))
    buf = io.StringIO()
    out.to_csv(buf, index=False, lineterminator="\n")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Interactive HTML report
# ---------------------------------------------------------------------------

def _esc_html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def build_ble_payload(devices: pd.DataFrame, obs: pd.DataFrame,
                      title: str, command: str = "",
                      vendor_note: str = "") -> dict:
    """Build the compact JSON payload embedded in the BLE report HTML."""
    lon_min, lat_min, lon_max, lat_max = data_bounds(obs, pad_m=40, pad_frac=0.05)
    dev_index = {m: i for i, m in enumerate(devices["mac"])}
    obs_rows: list[list] = []
    for row in obs.itertuples(index=False):
        i = dev_index.get(row.bssid)
        if i is None:
            continue  # device filtered out (e.g. --min-obs)
        obs_rows.append([
            int(row.ts), i,
            int(row.rssi) if pd.notna(row.rssi) else -100,
            round(float(row.lat), 6), round(float(row.lon), 6),
        ])
    dev_list = []
    for i, row in enumerate(devices.itertuples(index=False)):
        dev_list.append({
            "i": i,
            "mac": row.mac,
            "names": row.names,
            "vendor": row.vendor,
            "local": bool(row.local),
            "btype": row.btype,
            "auth": row.auth,
            "n_obs": int(row.n_obs),
            "first": int(row.first_seen),
            "last": int(row.last_seen),
            "span": int(row.span_s),
            "rmin": int(row.rssi_min),
            "rmean": float(row.rssi_mean),
            "rmax": int(row.rssi_max),
            "rlast": int(row.rssi_last),
            "brssi": int(row.best_rssi),
            "blat": float(row.best_lat),
            "blon": float(row.best_lon),
            "bts": int(row.best_ts),
            "cells": int(row.cells),
            "spread": float(row.spread_m),
            "family": int(row.family_n),
            "color": _PALETTE[i % len(_PALETTE)],
        })
    return {
        "meta": {
            "title": title,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "tool": f"pager-wifi-heatmap {__version__}",
            "command": command,
            "vendor_note": vendor_note,
            "n_devices": len(dev_list),
            "n_obs": len(obs_rows),
            "n_named": int((devices["names"] != "").sum()),
            "n_local": int(devices["local"].sum()),
            "t_min": int(obs["ts"].min()),
            "t_max": int(obs["ts"].max()),
            "lat_min": lat_min, "lat_max": lat_max,
            "lon_min": lon_min, "lon_max": lon_max,
        },
        "devices": dev_list,
        "obs": obs_rows,
    }


def render_ble_html(devices: pd.DataFrame, obs: pd.DataFrame,
                    out_path: str | Path, title: str = "BLE device survey",
                    command: str = "", vendor_note: str = "") -> Path:
    """Render the interactive BLE report to *out_path*."""
    if devices.empty or obs.empty:
        raise ValueError("cannot render an empty BLE report")
    payload = build_ble_payload(devices, obs, title, command, vendor_note)
    data_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    data_json = data_json.replace("</", "<\\/")  # safe inside <script>
    html = (_TEMPLATE
            .replace("@@TITLE@@", _esc_html(title))
            .replace("@@DATA_JSON@@", data_json)
            .replace("@@VERSION@@", __version__))
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<link rel="icon" href="data:,">
<title>@@TITLE@@</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css">
<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root { --sb-w: 350px; --accent: #1a7f37; --border: #d8dde3; --muted: #667; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; font: 13px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif; color: #1c2733; }
  body { display: flex; }
  #sidebar { width: var(--sb-w); min-width: var(--sb-w); height: 100%; overflow-y: auto;
             border-right: 1px solid var(--border); background: #fafbfc; padding: 12px 14px 24px;
             transition: margin-left .18s ease; }
  body.collapsed #sidebar { margin-left: calc(-1 * var(--sb-w)); }
  #map { flex: 1; height: 100%; }
  #toggle { position: fixed; top: 10px; left: 10px; z-index: 1200; width: 34px; height: 34px;
            border: 1px solid var(--border); border-radius: 8px; background: #fff; cursor: pointer;
            font-size: 16px; line-height: 1; box-shadow: 0 1px 4px rgba(0,0,0,.15); }
  body:not(.collapsed) #toggle { left: calc(var(--sb-w) + 10px); }
  h1 { font-size: 15px; margin: 2px 0 2px; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted);
       margin: 14px 0 6px; }
  .muted { color: var(--muted); }
  .small { font-size: 11px; }
  input[type="search"] { width: 100%; padding: 5px 7px; border: 1px solid var(--border);
       border-radius: 6px; font: inherit; }
  .chip { display: inline-block; padding: 0 6px; border-radius: 8px; background: #eef1f4;
          font-size: 10px; color: #445; margin-left: 4px; }
  .chip.rand { background: #fdecec; color: #a33; }
  .chip.pub { background: #e7f4e9; color: #256d36; }
  #dev-list { max-height: 46vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px;
              background: #fff; }
  .dev { display: flex; align-items: center; gap: 7px; padding: 5px 8px;
         border-bottom: 1px solid #eef1f4; cursor: pointer; }
  .dev:last-child { border-bottom: none; }
  .dev:hover { background: #f0f7ff; }
  .dev.sel { background: #e2efda; }
  .dot { width: 10px; height: 10px; border-radius: 50%; flex: none; border: 1px solid rgba(0,0,0,.25); }
  .dev .nm { flex: 1; min-width: 0; }
  .dev .nm .name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dev .nm .meta { color: var(--muted); font-size: 11px; }
  .dev .cts { text-align: right; color: var(--muted); font-size: 11px; white-space: nowrap; }
  #dev-card { border: 1px solid var(--border); border-radius: 8px; background: #fff; padding: 8px 10px; }
  #dev-card table { border-collapse: collapse; width: 100%; }
  #dev-card td { padding: 1px 4px 1px 0; vertical-align: top; font-size: 12px; }
  #dev-card td:first-child { color: var(--muted); white-space: nowrap; }
  .btn { display: inline-block; padding: 6px 12px; border-radius: 8px; border: 1px solid var(--border);
         background: #fff; cursor: pointer; text-decoration: none; color: #1c2733; font: inherit; }
  .btn:hover { background: #f0f7ff; }
  footer { margin-top: 16px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  details { margin-top: 10px; }
  summary { cursor: pointer; color: var(--muted); }
  .warn { color: #7a5200; background: #fff6e0; border: 1px solid #e8d9a8;
          border-radius: 8px; padding: 6px 8px; margin-top: 6px; font-size: 11px; }
  svg.spark { width: 100%; height: 46px; background: #fbfcfd; border: 1px solid #eef1f4;
              border-radius: 6px; margin-top: 4px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
</style>
</head>
<body>
<button id="toggle" title="Toggle sidebar">&#9776;</button>
<aside id="sidebar">
  <header>
    <h1 id="title">@@TITLE@@</h1>
    <div id="stats" class="muted small"></div>
  </header>

  <section>
    <h2>Search</h2>
    <input id="q" type="search" placeholder="name, MAC, or vendor&hellip;" autocomplete="off">
  </section>

  <section>
    <h2>Devices <span id="dev-count" class="muted"></span></h2>
    <div id="dev-list"></div>
  </section>

  <section id="dev-card-wrap" hidden>
    <h2>Selected device</h2>
    <div id="dev-card"></div>
    <div style="margin-top:6px"><button class="btn" id="clear-sel">Clear selection</button></div>
  </section>

  <footer>
    <button class="btn" id="fit">Fit map</button>
  </footer>
  <div id="tilewarn" class="warn" hidden></div>
  <details>
    <summary>Notes &amp; info</summary>
    <div id="info" class="small muted"></div>
  </details>
  <p class="muted small">pager-wifi-heatmap @@VERSION@@ &mdash; data embedded; map tiles
  &amp; Leaflet load from the network. Regenerate with <code>heatmap ble</code>.</p>
</aside>
<div id="map"></div>

<script>
"use strict";
const DATA = @@DATA_JSON@@;
const M = DATA.meta;
const D = DATA.devices;
const O = DATA.obs;
// obs row indices: [ts, dev, rssi, lat, lon]
const TS=0, DEV=1, RSSI=2, LAT=3, LON=4;
const IS_LOCAL = /^https?:$/.test(location.protocol);  // served by `heatmap serve`
const TILE = IS_LOCAL
  ? "/tiles/osm/{z}/{x}/{y}.png"
  : "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
// Track honesty gates (same semantics as the WiFi map): consecutive fixes
// farther apart than this, or implying a faster speed than this, split the
// track instead of drawing a straight line across the map.
const TRACK_JUMP_M = 100, TRACK_MAX_MPS = 35;
const M_PER_DEG_LAT = 110574.0, M_PER_DEG_LON_EQ = 111320.0;

const map = L.map("map");
L.tileLayer(TILE, {
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  maxZoom: 19,
}).on("tileerror", () => {
  const w = document.getElementById("tilewarn");
  w.hidden = false;
  w.textContent = "Some map tiles failed to load. Serve this report with "
    + "`heatmap serve` for the local tile proxy.";
}).addTo(map);

const allBounds = L.latLngBounds(
  [M.lat_min, M.lon_min], [M.lat_max, M.lon_max]);
map.fitBounds(allBounds.pad(0.05));

// --- observations as dots --------------------------------------------------
const markers = [];   // per device: array of L.circleMarker
const byDev = D.map(() => []);
for (const o of O) byDev[o[DEV]].push(o);
for (const d of D) byDev[d.i].sort((a, b) => a[TS] - b[TS]);

const dotLayer = L.layerGroup().addTo(map);
for (const d of D) {
  const ms = byDev[d.i].map(o => L.circleMarker([o[LAT], o[LON]], {
    radius: 4, weight: 1, color: "#fff", opacity: 0.9,
    fillColor: d.color, fillOpacity: 0.75,
  }));
  markers[d.i] = ms;
  L.layerGroup(ms).addTo(dotLayer);
}

// --- selection state -------------------------------------------------------
const selLayer = L.layerGroup().addTo(map);
let selected = -1;

function fmtTime(ts) {
  return new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC";
}
function fmtSpan(s) {
  if (s < 120) return s + "s";
  if (s < 7200) return Math.floor(s / 60) + "m" + String(s % 60).padStart(2, "0") + "s";
  return Math.floor(s / 3600) + "h" + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + "m";
}
function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function devLabel(d) { return d.names || d.mac; }

function trackSegments(pts) {
  // Split at GPS glitches / implausible speeds; returns arrays of [lat,lon].
  const segs = [];
  let cur = [];
  let prev = null, prevT = null;
  const mPerDegLon = M_PER_DEG_LON_EQ * Math.cos(Math.PI / 180 * ((M.lat_min + M.lat_max) / 2));
  for (const o of pts) {
    const p = [o[LAT], o[LON]];
    if (prev) {
      const dx = (p[1] - prev[1]) * mPerDegLon, dy = (p[0] - prev[0]) * M_PER_DEG_LAT;
      const dist = Math.hypot(dx, dy);
      const dt = Math.max(1, o[TS] - prevT);
      if (dist > TRACK_JUMP_M || dist / dt > TRACK_MAX_MPS) {
        if (cur.length > 1) segs.push(cur);
        cur = [prev];
      }
    }
    cur.push(p);
    prev = p; prevT = o[TS];
  }
  if (cur.length > 1) segs.push(cur);
  return segs;
}

function sparkline(pts) {
  // RSSI-vs-time inline SVG; y axis -100 (bottom) .. -25 dBm (top).
  if (pts.length < 2) return "";
  const W = 300, H = 46, PAD = 3;
  const t0 = pts[0][TS], t1 = Math.max(pts[pts.length - 1][TS], t0 + 1);
  const X = t => PAD + (W - 2 * PAD) * (t - t0) / (t1 - t0);
  const Y = r => {
    const c = Math.max(-100, Math.min(-25, r));   // clamp into the axis range
    return PAD + (H - 2 * PAD) * ((-25 - c) / 75);
  };
  const path = pts.map((o, i) => (i ? "L" : "M") + X(o[TS]).toFixed(1) + " " + Y(o[RSSI]).toFixed(1)).join("");
  const dots = pts.map(o =>
    `<circle cx="${X(o[TS]).toFixed(1)}" cy="${Y(o[RSSI]).toFixed(1)}" r="1.8" fill="#1a7f37"/>`).join("");
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">`
    + `<path d="${path}" fill="none" stroke="#1a7f37" stroke-width="1.2"/>` + dots + `</svg>`;
}

function select(i, fly) {
  selected = i;
  const d = D[i];
  // Dim every other device's dots; enlarge the selected device's.
  for (const dd of D) {
    for (const m of markers[dd.i]) {
      m.setStyle(dd.i === i
        ? { radius: 5.5, fillOpacity: 0.95, weight: 1.5 }
        : { radius: 3, fillOpacity: 0.18, weight: 0.5 });
    }
  }
  selLayer.clearLayers();
  for (const seg of trackSegments(byDev[i])) {
    selLayer.addLayer(L.polyline(seg, { color: d.color, weight: 2.5, opacity: 0.85 }));
  }
  selLayer.addLayer(L.circleMarker([d.blat, d.blon], {
    radius: 11, color: d.color, weight: 2, dashArray: "4 3", fill: false,
  }));
  const pts = byDev[i];
  if (fly) {
    if (pts.length > 1 && d.spread > 120) {
      map.fitBounds(L.latLngBounds(pts.map(o => [o[LAT], o[LON]])).pad(0.25));
    } else {
      map.setView([d.blat, d.blon], 18);
    }
  }
  renderCard(d, pts);
  renderList();
}

function clearSel() {
  selected = -1;
  selLayer.clearLayers();
  for (const dd of D) for (const m of markers[dd.i]) m.setStyle({ radius: 4, fillOpacity: 0.75, weight: 1 });
  document.getElementById("dev-card-wrap").hidden = true;
  renderList();
}

function renderCard(d, pts) {
  const kind = d.local
    ? '<span class="chip rand">randomized address</span>'
    : '<span class="chip pub">public address</span>';
  const bt = d.btype === "BT" ? "Bluetooth Classic" : "Bluetooth LE";
  const fam = d.family > 1
    ? `<div class="warn">Advertised name also seen on ${d.family - 1} other address`
      + `${d.family > 2 ? "es" : ""} &mdash; one device rotating randomized MACs, `
      + `or several units of one model.</div>`
    : "";
  const rows = [
    ["MAC", `<span class="mono">${esc(d.mac)}</span> ${kind}`],
    ["Type", bt + (d.auth ? ` <span class="muted">(${esc(d.auth)})</span>` : "")],
    ...(d.vendor ? [["Vendor", esc(d.vendor)]] : []),
    ["Observations", `${d.n_obs} across ${d.cells} cell${d.cells === 1 ? "" : "s"} (20 m), spread ${Math.round(d.spread)} m`],
    ["First seen", fmtTime(d.first)],
    ["Last seen", fmtTime(d.last) + ` <span class="muted">(${fmtSpan(d.span)} span)</span>`],
    ["RSSI", `min ${d.rmin} &middot; mean ${d.rmean} &middot; max ${d.rmax} &middot; last ${d.rlast} dBm`],
    ["Strongest", `${d.brssi} dBm &mdash; likely location`],
    ["At", `${fmtTime(d.bts)}<br><span class="mono muted">${d.blat.toFixed(6)}, ${d.blon.toFixed(6)}</span>`],
  ];
  document.getElementById("dev-card").innerHTML =
    `<table>${rows.map(r => `<tr><td>${r[0]}</td><td>${r[1]}</td></tr>`).join("")}</table>`
    + sparkline(pts) + fam;
  document.getElementById("dev-card-wrap").hidden = false;
}

// --- device list -----------------------------------------------------------
let query = "";
function devMatchesQuery(d, q) {
  return d.names.toLowerCase().includes(q) || d.mac.toLowerCase().includes(q)
    || (d.vendor || "").toLowerCase().includes(q);
}
function renderList() {
  // Viewport-scoped (like the WiFi map's AP list): only devices with at
  // least one observation inside the current view are listed, so the list
  // always mirrors what the map shows.  A search narrows within that.
  const b = map.getBounds();
  const q = query.toLowerCase();
  const inView = d => byDev[d.i].some(o => b.contains([o[LAT], o[LON]]));
  const matches = q ? D.filter(d => devMatchesQuery(d, q)) : D;
  const shown = matches.filter(inView);
  const elsewhere = matches.length - shown.length;
  document.getElementById("dev-count").textContent = q
    ? `(${shown.length} in view, ${elsewhere} elsewhere)`
    : `(${shown.length} of ${D.length} in view)`;
  const listEl = document.getElementById("dev-list");
  listEl.innerHTML = shown.map(d => `
    <div class="dev${d.i === selected ? " sel" : ""}" data-i="${d.i}">
      <span class="dot" style="background:${d.color}"></span>
      <span class="nm">
        <div class="name">${esc(devLabel(d))}${d.btype === "BT" ? ' <span class="chip">BT</span>' : ""}</div>
        <div class="meta">${d.names ? esc(d.mac) + " &middot; " : ""}${d.vendor ? esc(d.vendor) + " &middot; " : ""}${d.local ? "randomized" : "public"}</div>
      </span>
      <span class="cts">${d.n_obs}&times;<br>best ${d.brssi}</span>
    </div>`).join("")
    || `<div class="dev muted">${!shown.length && q && elsewhere
        ? `${elsewhere} match${elsewhere > 1 ? "es" : ""} outside the view &mdash; pan or zoom out, or clear the search.`
        : !shown.length && q
          ? `No devices match &ldquo;${esc(query)}&rdquo;.`
          : "No devices in view."}</div>`;
  for (const el of listEl.querySelectorAll(".dev[data-i]")) {
    el.addEventListener("click", () => select(Number(el.dataset.i), true));
  }
}

map.on("moveend zoomend resize", renderList);  // list follows the viewport

document.getElementById("q").addEventListener("input", e => {
  query = e.target.value.trim();
  renderList();
});
document.getElementById("clear-sel").addEventListener("click", clearSel);
document.getElementById("fit").addEventListener("click", () => map.fitBounds(allBounds.pad(0.05)));
document.getElementById("toggle").addEventListener("click",
  () => document.body.classList.toggle("collapsed"));

// --- header stats ----------------------------------------------------------
document.getElementById("stats").innerHTML =
  `${M.n_devices.toLocaleString()} devices &middot; ${M.n_obs.toLocaleString()} observations`
  + ` &middot; ${M.n_named} named &middot; ${M.n_local} randomized addresses`
  + `<br>${fmtTime(M.t_min)} &rarr; ${fmtTime(M.t_max)}`;
document.getElementById("info").innerHTML =
  (M.vendor_note ? `<div>${esc(M.vendor_note)}</div>` : "")
  + `<div style="margin-top:6px">Addresses with the IEEE locally-administered bit set are`
  + ` privacy-randomized: they rotate over time, so address-keyed identity (and any`
  + ` vendor inferred from them) is approximate. Click a device to see its track and`
  + ` strongest-signal location. Command: <code>${esc(M.command)}</code></div>`;

renderList();
</script>
</body>
</html>
"""