"""Interactive HTML heatmap rendering (Leaflet + smoothed signal field).

Produces a single self-contained HTML file: all survey data is embedded as a
compact JSON payload (dictionary-encoded SSIDs/BSSIDs/AuthModes, per-observation
rows), Leaflet loads from CDN (same network requirement as the map tiles
themselves), the smoothed signal field is rendered locally, and filters run
client-side for instant feedback.

The companion ``map.png`` produced by :mod:`heatmap.render_png` is linked from
the sidebar's download button (relative path).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import __version__
from .model import BANDS, ENC_BITS, ENC_LABELS, SIGNAL_STOPS, data_bounds

# Observation row layout (kept in sync with the JS below).
_TS, _BSSID, _SSID, _AUTH, _RSSI, _CH, _FREQ, _LAT, _LON, _ALT, _ACC, _BAND, _ENC, _SRC = range(14)


def build_payload(df: pd.DataFrame, metas: list[dict], title: str, command: str = "") -> dict:
    """Build the compact JSON payload embedded in the HTML."""
    ssids: dict[str, int] = {}
    bssids: dict[str, int] = {}
    auths: dict[str, int] = {}

    def _idx(table: dict, value) -> int:
        key = value if value is not None else ""
        if key not in table:
            table[key] = len(table)
        return table[key]

    band_idx = {b: i for i, b in enumerate(BANDS)}
    src_idx = {m["src"]: i for i, m in enumerate(metas)}
    obs: list[list] = []
    enc_present: set[str] = set()
    bands_present: set[str] = set()
    hidden = 0
    for row in df.itertuples(index=False):
        ssid = row.ssid or ""
        if not ssid:
            hidden += 1
        mask = 0
        for flag in row.enc:
            enc_present.add(flag)
            mask |= ENC_BITS.get(flag, 0)
        if pd.notna(row.band):
            bands_present.add(str(row.band))
        obs.append([
            int(row.ts),
            _idx(bssids, row.bssid),
            _idx(ssids, ssid),
            _idx(auths, row.auth),
            int(row.rssi) if pd.notna(row.rssi) else -100,
            None if pd.isna(row.ch) else int(row.ch),
            None if pd.isna(row.freq) else int(row.freq),
            round(float(row.lat), 6),
            round(float(row.lon), 6),
            None if pd.isna(row.alt) else round(float(row.alt), 1),
            None if pd.isna(row.acc) else round(float(row.acc), 1),
            band_idx.get(str(row.band), -1) if pd.notna(row.band) else -1,
            mask,
            src_idx.get(row.src, -1),
        ])

    lon_min, lat_min, lon_max, lat_max = data_bounds(df, pad_m=0, pad_frac=0.0)
    lat_c = (lat_min + lat_max) / 2.0
    t_min = int(df["ts"].min())
    t_max = int(df["ts"].max())
    if t_max <= t_min:
        t_min -= 60
        t_max += 60

    return {
        "meta": {
            "title": title,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "tool": f"pager-wifi-heatmap {__version__}",
            "command": command,
            "t_min": t_min,
            "t_max": t_max,
            "lat_min": lat_min,
            "lat_max": lat_max,
            "lon_min": lon_min,
            "lon_max": lon_max,
            "lat_c": lat_c,
            "n_obs": len(obs),
            "n_aps": len(bssids),
            "n_ssids": len([s for s in ssids if s]),
            "hidden_obs": hidden,
            "rssi_min": int(df["rssi"].min()),
            "rssi_max": int(df["rssi"].max()),
            "enc_present": sorted(enc_present),
            "bands_present": sorted(bands_present),
            "sources": [
                {
                    "name": Path(m["src"]).name,
                    "rows": m.get("rows", 0),
                    "ble": m.get("rows_ble", 0),
                    "nofix": m.get("rows_nofix", 0),
                    "dialect": m.get("dialect", "?"),
                }
                for m in metas
            ],
        },
        "ssids": [s for s, _ in sorted(ssids.items(), key=lambda kv: kv[1])],
        "bssids": [b for b, _ in sorted(bssids.items(), key=lambda kv: kv[1])],
        "auths": [a for a, _ in sorted(auths.items(), key=lambda kv: kv[1])],
        "obs": obs,
    }


def render_html(
    df: pd.DataFrame,
    out_path: str | Path,
    metas: list[dict] | None = None,
    title: str = "WiFi AP heatmap",
    command: str = "",
) -> Path:
    """Render *df* to a self-contained interactive HTML map at *out_path*."""
    if df.empty:
        raise ValueError("cannot render an empty DataFrame")
    payload = build_payload(df, metas or [], title, command)
    data_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    # Safe inside a <script> block.
    data_json = data_json.replace("</", "<\\/")
    grad_json = json.dumps(
        {str(i / (len(SIGNAL_STOPS) - 1)): c for i, c in enumerate(SIGNAL_STOPS)}
    )
    html = (_TEMPLATE
            .replace("@@TITLE@@", _esc_html(title))
            .replace("@@DATA_JSON@@", data_json)
            .replace("@@SIGNAL_GRAD@@", grad_json)
            .replace("@@VERSION@@", __version__))
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def _esc_html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>@@TITLE@@</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css">
<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root { --sb-w: 330px; --accent: #1a7f37; --border: #d8dde3; --muted: #667; }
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
  section { margin-bottom: 4px; }
  label { display: block; margin: 3px 0; cursor: default; }
  input[type="search"], select { width: 100%; padding: 5px 7px; border: 1px solid var(--border);
       border-radius: 6px; font: inherit; }
  input[type="range"] { width: 100%; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; }
  .row label { display: flex; align-items: center; gap: 4px; margin: 0; }
  .chip { display: inline-block; padding: 0 5px; border-radius: 8px; background: #eef1f4;
          font-size: 10px; color: #445; }
  #ap-list { max-height: 34vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px;
             background: #fff; }
  .ap { padding: 5px 8px; border-bottom: 1px solid #eef1f4; cursor: pointer; }
  .ap:last-child { border-bottom: none; }
  .ap:hover { background: #f0f7ff; }
  .ap.sel { background: #e2efda; }
  .ap .name { font-weight: 600; }
  .ap .meta { color: var(--muted); font-size: 11px; }
  #ap-info { border: 1px solid var(--border); border-radius: 8px; background: #fff; padding: 8px 10px; }
  #ap-info table { border-collapse: collapse; width: 100%; }
  #ap-info td { padding: 1px 4px 1px 0; vertical-align: top; font-size: 12px; }
  #ap-info td:first-child { color: var(--muted); white-space: nowrap; }
  .btn { display: inline-block; padding: 6px 12px; border-radius: 8px; border: 1px solid var(--border);
         background: #fff; cursor: pointer; text-decoration: none; color: #1c2733; font: inherit; }
  .btn:hover { background: #f0f7ff; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  footer { margin-top: 16px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  details { margin-top: 10px; }
  summary { cursor: pointer; color: var(--muted); }
  table.src { border-collapse: collapse; width: 100%; margin-top: 6px; }
  table.src td, table.src th { border-bottom: 1px solid #eef1f4; padding: 2px 4px; font-size: 11px;
                               text-align: left; }
  #stats { margin-bottom: 2px; }
  #err { color: #b00020; font-weight: 600; }
  .warn { color: #7a5200; background: #fff6e0; border: 1px solid #e8d9a8;
          border-radius: 8px; padding: 6px 8px; margin-top: 6px; font-size: 11px; }
</style>
</head>
<body>
<button id="toggle" title="Toggle sidebar">&#9776;</button>
<aside id="sidebar">
  <header>
    <h1 id="title">@@TITLE@@</h1>
    <div id="stats" class="muted small"></div>
    <div id="err"></div>
  </header>

  <section>
    <h2>Search</h2>
    <input id="q" type="search" placeholder="SSID or BSSID substring&hellip;" autocomplete="off">
  </section>

  <section>
    <h2>Band</h2>
    <div class="row" id="band-checks">
      <label><input type="checkbox" data-band="2.4" checked> 2.4 GHz</label>
      <label><input type="checkbox" data-band="5" checked> 5 GHz</label>
      <label><input type="checkbox" data-band="6" checked> 6 GHz</label>
    </div>
  </section>

  <section>
    <h2>Encryption</h2>
    <div class="row" id="enc-checks"></div>
  </section>

  <section>
    <h2>Time (UTC)</h2>
    <input id="t0" type="range">
    <input id="t1" type="range">
    <div id="t-label" class="muted small"></div>
  </section>

  <section>
    <h2>Signal (RSSI dBm)</h2>
    <input id="rssi0" type="range" min="-100" max="-25" value="-100" step="1">
    <input id="rssi1" type="range" min="-100" max="-25" value="-25" step="1">
    <div id="rssi-label" class="muted small"></div>
  </section>

  <section>
    <h2>Heat layer</h2>
    <label><input type="radio" name="heatmode" value="rssi" checked> Signal strength (mean RSSI per cell)</label>
    <label><input type="radio" name="heatmode" value="density"> AP density (unique APs per cell)</label>
    <div class="row" style="margin-top:4px">
      <label><input id="showHeat" type="checkbox" checked> heat</label>
      <label><input id="showTrack" type="checkbox" checked> track</label>
      <label><input id="showPoints" type="checkbox"> observations</label>
    </div>
  </section>

  <section>
    <h2>Basemap</h2>
    <select id="basemap">
      <option value="osm" selected>OpenStreetMap</option>
      <option value="opentopomap">OpenTopoMap (topo style, zoom &le; 17)</option>
      <option value="none">None (data only, offline)</option>
    </select>
    <div id="tilewarn" class="warn" hidden></div>
  </section>

  <section>
    <h2>Access points <span id="ap-count" class="muted"></span></h2>
    <div id="ap-list"></div>
  </section>

  <section id="ap-info-wrap" hidden>
    <h2>Selected AP</h2>
    <div id="ap-info"></div>
    <div style="margin-top:6px"><button class="btn" id="clear-sel">Show all APs</button></div>
  </section>

  <footer>
    <a class="btn primary" id="png-link" href="map.png" download>Download PNG</a>
    <button class="btn" id="fit">Fit map</button>
  </footer>
  <details>
    <summary>Sources &amp; info</summary>
    <div id="src-info" class="small"></div>
  </details>
  <p class="muted small">pager-wifi-heatmap @@VERSION@@ &mdash; data embedded; map tiles &amp;
  Leaflet load from the network. Regenerate with <code>heatmap render</code>.</p>
</aside>
<div id="map"></div>

<script>
"use strict";
const DATA = @@DATA_JSON@@;
const M = DATA.meta;
const O = DATA.obs;
// Observation row indices (must match build_payload in render_html.py)
const TS=0, BSSID=1, SSID=2, AUTH=3, RSSI=4, CH=5, FREQ=6, LAT=7, LON=8, ALT=9, ACC=10, BAND=11, ENC=12, SRC=13;
const BANDS = ["2.4", "5", "6"];
const ENC_BITS = {open:1, wep:2, wpa:4, wpa2:8, wpa3:16, enterprise:32, owe:64, unknown:128, ble:256};
const ENC_LABELS = {open:"Open", wep:"WEP", wpa:"WPA", wpa2:"WPA2", wpa3:"WPA3",
                    enterprise:"Enterprise", owe:"OWE", unknown:"Unknown", ble:"BLE"};
const IS_LOCAL = /^https?:$/.test(location.protocol);  // served by `heatmap serve`
const BASEMAPS = {
  "osm":        {remote: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                 local: "/tiles/osm/{z}/{x}/{y}.png",
                 attr: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
                 maxNative: 19},
  "opentopomap":{remote: "https://tile.opentopomap.org/{z}/{x}/{y}.png",
                 local: "/tiles/opentopomap/{z}/{x}/{y}.png",
                 attr: '&copy; OpenStreetMap contributors, SRTM | &copy; OpenTopoMap (CC-BY-SA)',
                 maxNative: 17},
  "none":       {remote: null, local: null, attr: ''}
};
const M_PER_DEG_LAT = 110574.0, M_PER_DEG_LON_EQ = 111320.0;
// Signal-strength ramp (shared with the PNG renderer): light blue weak -> red strong.
const SIGNAL_GRAD = @@SIGNAL_GRAD@@;
// Consecutive fixes farther apart than this (m) are GPS glitches or session
// teleports, not travel; the track splits there instead of drawing straight
// lines across the map.
const TRACK_JUMP_M = 100;
// Consecutive fixes implying a faster speed than this (m/s) are GPS jitter,
// not travel: a stationary pager wobbles tens of metres per second, which
// would otherwise render as a radial scribble around listening spots.
const TRACK_MAX_MPS = 35;
// Wobble (stay-point) gate: over a WINDOW, a stretch whose net displacement
// is a small fraction of its path length is a parked pager with a loose GPS
// fix, not travel.  Speed alone cannot separate wobble from driving (wobble
// is fast but zero-mean), so links into wobble points are dropped.
const WOBBLE_WINDOW_S = 20;
const WOBBLE_MIN_PATH_M = 60;
const WOBBLE_RATIO = 0.25;
function distM(a, b) {
  const dm = (b[0] - a[0]) * M_PER_DEG_LAT;
  const dl = (b[1] - a[1]) * M_PER_DEG_LON_EQ * Math.cos(M.lat_c * Math.PI / 180);
  return Math.hypot(dm, dl);
}

const state = {
  q: "", bands: {"2.4": true, "5": true, "6": true},
  encSel: null,            // Set of bits, or null = all
  t0: M.t_min, t1: M.t_max,
  rssiMin: -100, rssiMax: -25,
  heatMode: "rssi", showHeat: true, showTrack: true, showPoints: false,
  selBssid: null
};

let map, baseLayer, trackGroup = null, pointsLayer = null;
let canvasRenderer = null;  // created in initMap (after the Leaflet load check)

function $(id) { return document.getElementById(id); }
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => (
    {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function fmtTime(ts) {
  const d = new Date(ts * 1000);
  return d.toISOString().slice(0, 16).replace("T", " ");
}
function fmtNum(n) { return n.toLocaleString("en-US"); }

function rssiColor(rssi) {
  // -95 -> red (#d73027), -62 -> yellow (#fee08b), -30 -> green (#1a9850)
  const stops = [[-95, [215, 48, 39]], [-62, [254, 224, 139]], [-30, [26, 152, 80]]];
  let r = stops[0][1], g = stops[0][1], b = stops[0][1];
  if (rssi <= stops[0][0]) [r, g, b] = stops[0][1];
  else if (rssi >= stops[2][0]) [r, g, b] = stops[2][1];
  else {
    for (let i = 0; i < 2; i++) {
      const [t0, c0] = stops[i], [t1, c1] = stops[i + 1];
      if (rssi >= t0 && rssi <= t1) {
        const f = (rssi - t0) / (t1 - t0);
        r = Math.round(c0[0] + f * (c1[0] - c0[0]));
        g = Math.round(c0[1] + f * (c1[1] - c0[1]));
        b = Math.round(c0[2] + f * (c1[2] - c0[2]));
        break;
      }
    }
  }
  return `rgb(${r},${g},${b})`;
}

function filtered() {
  const q = state.q.toLowerCase();
  const out = [];
  for (let i = 0; i < O.length; i++) {
    const r = O[i];
    if (state.selBssid && DATA.bssids[r[BSSID]] !== state.selBssid) continue;
    const b = r[BAND];
    if (b >= 0 && !state.bands[BANDS[b]]) continue;
    if (state.encSel && !(r[ENC] & state.encSel)) continue;
    if (r[TS] < state.t0 || r[TS] > state.t1) continue;
    if (r[RSSI] < state.rssiMin || r[RSSI] > state.rssiMax) continue;
    if (q) {
      const s = DATA.ssids[r[SSID]].toLowerCase();
      const mac = DATA.bssids[r[BSSID]].toLowerCase();
      if (!s.includes(q) && !mac.includes(q)) continue;
    }
    out.push(r);
  }
  return out;
}

function aggregateByAp(rows) {
  const m = new Map();
  for (const r of rows) {
    const bi = r[BSSID];
    let e = m.get(bi);
    if (!e) { e = {bi, n: 0, rmax: -120, rmin: -20, bands: new Set(),
                   ssid: DATA.ssids[r[SSID]], chs: new Set()}; m.set(bi, e); }
    e.n++;
    if (r[RSSI] > e.rmax) e.rmax = r[RSSI];
    if (r[RSSI] < e.rmin) e.rmin = r[RSSI];
    if (r[BAND] >= 0) e.bands.add(BANDS[r[BAND]]);
    if (r[CH] != null) e.chs.add(r[CH]);
  }
  return [...m.values()].sort((a, b) => b.n - a.n);
}

// ---------------------------------------------------------------------------
// Smoothed signal field: splat observations onto a half-res pixel grid, blur
// the weighted sums (3 box passes ~= Gaussian), then color every cell by the
// kernel-weighted MEAN signal, with alpha = sampling confidence.  Sparse
// points blend into continuous blobs the way RF planning tools render, instead
// of drawing per-point specks; areas with no observations fade out.
// ---------------------------------------------------------------------------
const SIG_STOPS = Object.keys(SIGNAL_GRAD)
  .sort((a, b) => parseFloat(a) - parseFloat(b));
const SIG_RGB = SIG_STOPS.map(k => {
  const h = SIGNAL_GRAD[k];
  return {p: parseFloat(k),
          rgb: [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16),
                parseInt(h.slice(5, 7), 16)]};
});

function rampRgb(t) {
  t = Math.max(0, Math.min(1, t));
  let i = 0;
  while (i < SIG_RGB.length - 2 && t > SIG_RGB[i + 1].p) i++;
  const a = SIG_RGB[i], b = SIG_RGB[i + 1];
  const f = (t - a.p) / Math.max(1e-9, b.p - a.p);
  return [a.rgb[0] + (b.rgb[0] - a.rgb[0]) * f,
          a.rgb[1] + (b.rgb[1] - a.rgb[1]) * f,
          a.rgb[2] + (b.rgb[2] - a.rgb[2]) * f];
}

let fieldPane = null, fieldCanvas = null;

function ensureFieldPane() {
  if (fieldCanvas) return;
  // NOTE: the canvas MUST live inside a Leaflet pane.  Empirically (CDP
  // bisection), a canvas parented to <body> or directly to
  // .leaflet-container is never composited unless its z-index is >= 400
  // (the overlay pane), which would paint heat over the AP dots.  A pane
  // at z-index 350 sits above the tile pane (200) and below the overlay
  // pane (400), and composites reliably in every browser.
  fieldPane = map.createPane("field");
  fieldPane.style.zIndex = 350;
  fieldPane.style.pointerEvents = "none";
  fieldCanvas = document.createElement("canvas");
  fieldCanvas.style.position = "absolute";
  fieldCanvas.style.top = "0";
  fieldCanvas.style.left = "0";
  fieldPane.appendChild(fieldCanvas);
}

function clearField() {
  if (fieldCanvas) { fieldCanvas.width = 0; fieldCanvas.height = 0; }
}

// One separable box-blur pass (edge-clamped); three passes ~= a Gaussian.
function blur1d(a, w, h, r, horiz) {
  const tmp = new Float32Array(a.length);
  const win = 2 * r + 1;
  const nOuter = horiz ? h : w;
  const nInner = horiz ? w : h;
  for (let o = 0; o < nOuter; o++) {
    let sum = 0;
    for (let i = -r; i <= r; i++) {
      const ii = i < 0 ? 0 : (i >= nInner ? nInner - 1 : i);
      sum += a[horiz ? o * w + ii : ii * w + o];
    }
    for (let i = 0; i < nInner; i++) {
      tmp[horiz ? o * w + i : i * w + o] = sum / win;
      const iAdd = i + r + 1 >= nInner ? nInner - 1 : i + r + 1;
      const iSub = i - r < 0 ? 0 : i - r;
      sum += a[horiz ? o * w + iAdd : iAdd * w + o];
      sum -= a[horiz ? o * w + iSub : iSub * w + o];
    }
  }
  a.set(tmp);
}

function splat(num, den, w, h, x, y, val) {
  const x0 = Math.floor(x), y0 = Math.floor(y);
  for (let dy = 0; dy <= 1; dy++) {
    for (let dx = 0; dx <= 1; dx++) {
      const xi = x0 + dx < 0 ? 0 : (x0 + dx >= w ? w - 1 : x0 + dx);
      const yi = y0 + dy < 0 ? 0 : (y0 + dy >= h ? h - 1 : y0 + dy);
      const ww = (dx ? x - x0 : 1 - (x - x0)) * (dy ? y - y0 : 1 - (y - y0));
      const idx = yi * w + xi;
      num[idx] += ww * val;
      den[idx] += ww;
    }
  }
}

function drawField(rows) {
  ensureFieldPane();
  const size = map.getSize();
  // Half-resolution grid; the browser upscales it with smoothing.
  const gw = Math.max(16, Math.min(960, Math.round(size.x / 2)));
  const gh = Math.max(16, Math.min(960, Math.round(size.y / 2)));
  const sx = size.x / gw, sy = size.y / gh;  // screen px per grid cell
  // Meters per screen pixel at the view center -> smoothing radius in cells.
  const c0 = map.containerPointToLatLng([size.x / 2, size.y / 2]);
  const c1 = map.containerPointToLatLng([size.x / 2 + 60, size.y / 2]);
  const mpp = Math.max(1e-6, map.distance(c0, c1) / 60);
  const sigmaPx = Math.min(24, Math.max(3, 35 / mpp));  // ~35 m RF kernel
  const r = Math.max(1, Math.min(16, Math.round(sigmaPx / sx)));
  const sigmaEff = Math.sqrt(r * r + r);  // box^3 kernel ~= Gaussian sigma
  const denRef = 1 / (2 * Math.PI * sigmaEff * sigmaEff);  // lone-observation peak

  // The field pane lives inside .leaflet-map-pane, which keeps a residual
  // translate after every pan (verified: matrix(1,0,0,1,dx,dy) persists at
  // moveend).  Drawing container coords into the pane bakes that offset in
  // and the field drifts further with each drag.  Work in LAYER points —
  // the pane-local space Leaflet's own overlays use — and move the canvas
  // itself to the layer window of the current viewport, so it covers
  // exactly what the user sees, mid-drag (pane translate glues it to the
  // map) and at rest (redraw recenters it).
  const origin = map.containerPointToLayerPoint([0, 0]);
  fieldCanvas.style.left = origin.x + "px";
  fieldCanvas.style.top = origin.y + "px";
  fieldCanvas.style.width = size.x + "px";
  fieldCanvas.style.height = size.y + "px";

  const num = new Float32Array(gw * gh);
  const den = new Float32Array(gw * gh);
  for (const row of rows) {
    const p = map.containerPointToLayerPoint(map.latLngToContainerPoint([row[LAT], row[LON]]));
    const x = (p.x - origin.x) / sx, y = (p.y - origin.y) / sy;
    if (x < -0.5 || y < -0.5 || x > gw + 0.5 || y > gh + 0.5) continue;
    const t = Math.max(0.05, Math.min(1, (row[RSSI] + 95) / 65));
    splat(num, den, gw, gh, x, y, t);
  }
  for (let pass = 0; pass < 3; pass++) {
    blur1d(num, gw, gh, r, true);
    blur1d(num, gw, gh, r, false);
    blur1d(den, gw, gh, r, true);
    blur1d(den, gw, gh, r, false);
  }

  // Stretch the ramp over the CELL-MEAN distribution (2nd-98th percentile,
  // at least a quarter of the ramp wide), the same semantics as the PNG
  // renderer, which percentiles its raster.  Cell color is the kernel-
  // weighted MEAN signal, diluted by weak pass-by obs inside every kernel;
  // against a fixed absolute scale the core stays yellow and the reds never
  // appear.  Stretched, the full hue sequence always shows in any view:
  // red = strongest cell here, through orange/yellow/green/blue to light
  // blue = weakest; cells with no observations stay transparent ("nothing").
  const hist = new Int32Array(64);
  let nCells = 0;
  for (let i = 0; i < gw * gh; i++) {
    const d = den[i];
    if (d <= 1e-4) continue;
    const b = Math.min(63, Math.max(0, Math.round((num[i] / d) * 63)));
    hist[b]++;
    nCells++;
  }
  let acc = 0, tlo = 0, thi = 1;
  for (let b = 0; b < 64; b++) { acc += hist[b]; if (acc >= nCells * 0.02) { tlo = b / 63; break; } }
  acc = 0;
  for (let b = 63; b >= 0; b--) { acc += hist[b]; if (acc >= nCells * 0.02) { thi = b / 63; break; } }
  if (thi - tlo < 0.25) { const mid = (thi + tlo) / 2; tlo = mid - 0.125; thi = mid + 0.125; }
  const tspan = Math.max(1e-6, thi - tlo);

  if (fieldCanvas.width !== gw || fieldCanvas.height !== gh) {
    fieldCanvas.width = gw;
    fieldCanvas.height = gh;
  }
  const ctx = fieldCanvas.getContext("2d");
  const img = ctx.createImageData(gw, gh);
  const density = state.heatMode === "density";
  for (let i = 0; i < gw * gh; i++) {
    const d = den[i];
    if (d <= 1e-4) continue;  // no observations nearby: stay transparent
    const eff = d / denRef;  // effective observations covering this cell
    const t = density
      ? Math.min(1, eff / 8)
      : Math.max(0, Math.min(1, (num[i] / d - tlo) / tspan));
    const rgb = rampRgb(t);
    // Confidence alpha with a solid floor: a lone observation must still be
    // clearly visible over a light basemap (sparse single-AP views).
    const alpha = 0.45 + 0.4 * Math.min(1, eff / 3);
    const o = i * 4;
    img.data[o] = rgb[0];
    img.data[o + 1] = rgb[1];
    img.data[o + 2] = rgb[2];
    img.data[o + 3] = Math.round(alpha * 255);
  }
  ctx.putImageData(img, 0, 0);
}

function updateLayers() {
  const rows = filtered();
  const aps = aggregateByAp(rows);

  // Stats line
  $("stats").textContent =
    `${fmtNum(rows.length)} obs · ${aps.length} APs · ` +
    (rows.length ? `${fmtTime(rows.reduce((a, r) => Math.min(a, r[TS]), Infinity))} → ` +
                   `${fmtTime(rows.reduce((a, r) => Math.max(a, r[TS]), 0))} UTC` : "no data in range");

  // Heat: smoothed signal field (cleared when hidden or no data).
  if (state.showHeat && rows.length) drawField(rows);
  else clearField();

  // Track: one polyline per source file, split at impossible GPS jumps.
  if (trackGroup) { map.removeLayer(trackGroup); trackGroup = null; }
  if (state.showTrack && rows.length > 1) {
    const bySrc = new Map();
    for (const r of rows) {
      if (!bySrc.has(r[SRC])) bySrc.set(r[SRC], []);
      bySrc.get(r[SRC]).push(r);
    }
    const segs = [];
    for (const list of bySrc.values()) {
      list.sort((a, b) => a[TS] - b[TS]);
      // Collapse same-timestamp fixes into one centroid: the pager logs
      // several scans per second, and a same-second burst is a single GPS
      // measurement carrying intra-burst wobble — averaging it kills the
      // wobble at the source instead of drawing it as a scribble.
      const pts = [], tss = [];
      for (const r of list) {
        if (tss.length && tss[tss.length - 1] === r[TS]) {
          const n = tss.length - 1;
          pts[n][0] += (r[LAT] - pts[n][0]) / 2;
          pts[n][1] += (r[LON] - pts[n][1]) / 2;
        } else {
          tss.push(r[TS]);
          pts.push([r[LAT], r[LON]]);
        }
      }
      // Flag wobble points (see WOBBLE_* consts): sliding 20 s window, net
      // displacement vs path length.
      const wobble = new Uint8Array(pts.length);
      let j = 0, pathLen = 0;
      for (let i = 1; i < pts.length; i++) {
        const dLink = distM(pts[i - 1], pts[i]);
        const dtL = tss[i] - tss[i - 1];
        const spL = dtL > 0 ? dLink / dtL : dLink;
        if (dLink > TRACK_JUMP_M || spL > TRACK_MAX_MPS) {
          j = i;  // teleport: restart the window so the jump never
          pathLen = 0;  // poisons the path length of honest links after it
          continue;
        }
        pathLen += dLink;
        while (j < i && tss[i] - tss[j] > WOBBLE_WINDOW_S) {
          pathLen -= distM(pts[j], pts[j + 1]);
          j++;
        }
        const net = distM(pts[j], pts[i]);
        if (pathLen > WOBBLE_MIN_PATH_M && net < WOBBLE_RATIO * pathLen) wobble[i] = 1;
      }
      // Second pass: an oscillating wobble flags every other fix; a point
      // with wobble-flagged neighbours on both sides is inside the same
      // stay-point, so flag it too (repeat until stable).
      let changed = true;
      while (changed) {
        changed = false;
        for (let i = 1; i < pts.length - 1; i++) {
          if (!wobble[i] && wobble[i - 1] && wobble[i + 1]) { wobble[i] = 1; changed = true; }
        }
      }
      let cur = [], prev = null, prevTs = 0;
      for (let i = 0; i < pts.length; i++) {
        if (wobble[i]) {
          // If the stay-point continues past this fix, the last point kept
          // by the previous segment dangles inside the wobble zone (the
          // episode's first link is undetectable): drop it.
          if (i + 1 < wobble.length && wobble[i + 1] && cur.length > 1) cur.pop();
          if (cur.length > 1) segs.push(cur);
          cur = [];
        }
        const p = pts[i];
        if (prev) {
          const dm = distM(prev, p);
          const dt = tss[i] - prevTs;
          // Honest links only: >100 m jumps are teleports and speeds above
          // TRACK_MAX_MPS are GPS jitter (m/s when time advances, raw
          // meters on timestamp ties).
          const speed = dt > 0 ? dm / dt : dm;
          if (dm > TRACK_JUMP_M || speed > TRACK_MAX_MPS) {
            if (cur.length > 1) segs.push(cur);
            cur = [];
          }
        }
        cur.push(p);
        prev = p;
        prevTs = tss[i];
      }
      if (cur.length > 1) segs.push(cur);
    }
    trackGroup = L.layerGroup(segs.map(ll => {
      if (ll.length > 4000) {
        const step = Math.ceil(ll.length / 4000);
        ll = ll.filter((_, i) => i % step === 0);
      }
      return L.polyline(ll, {color: "#1155cc", weight: 2, opacity: 0.55});
    })).addTo(map);
  }

  // Observation points
  if (pointsLayer) { map.removeLayer(pointsLayer); pointsLayer = null; }
  if (state.showPoints && rows.length) {
    let sample = rows;
    if (sample.length > 6000) {
      const step = Math.ceil(sample.length / 6000);
      sample = sample.filter((_, i) => i % step === 0);
    }
    pointsLayer = L.layerGroup(sample.map(r =>
      L.circleMarker([r[LAT], r[LON]], {
        renderer: canvasRenderer, radius: 3, stroke: false,
        fillColor: rssiColor(r[RSSI]), fillOpacity: 0.55
      })), map);
    pointsLayer.addTo(map);
  }

  renderApList(rows);
}

function renderApList(rows) {
  // The list shows only APs with at least one observation inside the current
  // viewport, so it always mirrors what the map can actually act on.
  const b = map.getBounds();
  const aps = aggregateByAp(rows.filter(r => b.contains([r[LAT], r[LON]])));
  const el = $("ap-list");
  const top = aps.slice(0, 200);
  $("ap-count").textContent = aps.length
    ? `(${aps.length} in view${aps.length > 200 ? ", top 200" : ""})` : "(0 in view)";
  if (!top.length) { el.innerHTML = '<div class="ap muted">No APs in view match the current filters.</div>'; return; }
  el.innerHTML = top.map(e => {
    const name = e.ssid ? esc(e.ssid) : '<span class="muted">(hidden)</span>';
    const bands = [...e.bands].map(b => `<span class="chip">${b} GHz</span>`).join(" ");
    const sel = state.selBssid === DATA.bssids[e.bi] ? " sel" : "";
    return `<div class="ap${sel}" data-b="${esc(DATA.bssids[e.bi])}">
      <div class="name">${name}</div>
      <div class="meta">${esc(DATA.bssids[e.bi])} · ${fmtNum(e.n)} obs · best ${e.rmax} dBm ${bands}</div>
    </div>`;
  }).join("");
}

function showApInfo(bssid) {
  const rows = O.filter(r => DATA.bssids[r[BSSID]] === bssid);
  if (!rows.length) { $("ap-info-wrap").hidden = true; return; }
  const ssids = [...new Set(rows.map(r => DATA.ssids[r[SSID]]).filter(Boolean))];
  const auths = [...new Set(rows.map(r => DATA.auths[r[AUTH]]))];
  const chs = [...new Set(rows.map(r => r[CH]).filter(c => c != null))].sort((a, b) => a - b);
  const bands = [...new Set(rows.map(r => r[BAND]).filter(b => b >= 0))].map(b => BANDS[b]);
  const rssi = rows.map(r => r[RSSI]);
  const enc = new Set();
  for (const r of rows) for (const [k, v] of Object.entries(ENC_BITS)) if (r[ENC] & v) enc.add(k);
  const t0 = Math.min(...rows.map(r => r[TS])), t1 = Math.max(...rows.map(r => r[TS]));
  $("ap-info").innerHTML = `<table>
    <tr><td>SSID</td><td>${ssids.length ? ssids.map(esc).join(", ") : '<span class="muted">(hidden)</span>'}</td></tr>
    <tr><td>BSSID</td><td>${esc(bssid)}</td></tr>
    <tr><td>Obs</td><td>${fmtNum(rows.length)}</td></tr>
    <tr><td>Seen</td><td>${fmtTime(t0)} → ${fmtTime(t1)} UTC</td></tr>
    <tr><td>Band</td><td>${bands.join(", ") || "?"}</td></tr>
    <tr><td>Channels</td><td>${chs.join(", ") || "?"}</td></tr>
    <tr><td>RSSI</td><td>min ${Math.min(...rssi)} · max ${Math.max(...rssi)} · mean ${(rssi.reduce((a, b) => a + b, 0) / rssi.length).toFixed(1)} dBm</td></tr>
    <tr><td>Security</td><td>${[...enc].map(e => ENC_LABELS[e] || e).join("+")}</td></tr>
    <tr><td>AuthMode</td><td class="small">${esc(auths.join(" | "))}</td></tr>
  </table>`;
  $("ap-info-wrap").hidden = false;
}

function selectAp(bssid) {
  state.selBssid = (state.selBssid === bssid) ? null : bssid;
  $("ap-info-wrap").hidden = !state.selBssid;
  if (state.selBssid) showApInfo(state.selBssid);
  updateLayers();
}

let tileErrors = 0;
function setBasemap(name) {
  if (baseLayer) { baseLayer.off(); map.removeLayer(baseLayer); baseLayer = null; }
  const p = BASEMAPS[name];
  const url = IS_LOCAL ? p.local : p.remote;
  if (!url) return;
  tileErrors = 0;
  $("tilewarn").hidden = true;
  baseLayer = L.tileLayer(url, {
    attribution: p.attr,
    subdomains: IS_LOCAL ? "" : (p.subdomains || "abc"),
    maxZoom: 19,
    maxNativeZoom: p.maxNative || 19,
  });
  baseLayer.on("tileerror", () => {
    tileErrors++;
    if (tileErrors === 8) {
      const w = $("tilewarn");
      w.hidden = false;
      w.textContent = "Basemap tiles are failing to load (tile-server blocks, VPN/proxy " +
        "exit IPs, or provider key requirements). Heat data, filters and tracks still " +
        "work. Best fix: run `heatmap serve <dir>` and open the map via its " +
        "http://127.0.0.1:... URL so tiles are proxied through the tool locally.";
    }
  });
  baseLayer.addTo(map);
}

function initMap() {
  if (typeof L === "undefined") {
    $("err").textContent = "Leaflet failed to load — an internet connection is required for the map.";
    return;
  }
  map = L.map("map", {zoomControl: false});
  canvasRenderer = L.canvas({padding: 0.3});
  L.control.zoom({position: "topright"}).addTo(map);
  setBasemap("osm");
  // Deep link: #map=lat,lon/zoom restores a view instead of fitting all data.
  const hm = location.hash.match(/^#map=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(\d+)$/);
  if (hm) map.setView([parseFloat(hm[1]), parseFloat(hm[2])], parseInt(hm[3], 10));
  else fitAll();

  // --- wiring ---
  $("toggle").onclick = () => {
    document.body.classList.toggle("collapsed");
    setTimeout(() => map.invalidateSize(), 200);
  };
  $("fit").onclick = fitAll;
  $("basemap").onchange = e => setBasemap(e.target.value);
  map.on("moveend zoomend resize", () => {
    const rows = filtered();
    if (state.showHeat) drawField(rows);
    renderApList(rows);  // list follows the viewport
  });
  $("png-link").addEventListener("click", () => {}); // plain relative link

  let qTimer = null;
  $("q").addEventListener("input", e => {
    clearTimeout(qTimer);
    qTimer = setTimeout(() => { state.q = e.target.value.trim(); updateLayers(); }, 150);
  });

  for (const cb of document.querySelectorAll("#band-checks input")) {
    cb.addEventListener("change", () => {
      state.bands[cb.dataset.band] = cb.checked;
      updateLayers();
    });
  }

  // Encryption checkboxes (only flags present in the data)
  const encBox = $("enc-checks");
  encBox.innerHTML = M.enc_present.map(f =>
    `<label><input type="checkbox" data-enc="${f}" checked> ${esc(ENC_LABELS[f] || f)}</label>`).join("");
  for (const cb of encBox.querySelectorAll("input")) {
    cb.addEventListener("change", () => {
      const all = [...encBox.querySelectorAll("input")];
      if (all.every(c => c.checked)) { state.encSel = null; }
      else {
        state.encSel = 0;
        for (const c of all) if (c.checked) state.encSel |= ENC_BITS[c.dataset.enc];
      }
      updateLayers();
    });
  }

  // Time sliders
  const t0 = $("t0"), t1 = $("t1");
  t0.min = t1.min = M.t_min; t0.max = t1.max = M.t_max;
  t0.step = t1.step = 30;
  t0.value = M.t_min; t1.value = M.t_max;
  function timeInput() {
    let a = +t0.value, b = +t1.value;
    if (a > b) { if (document.activeElement === t0) b = a; else a = b; t0.value = a; t1.value = b; }
    state.t0 = a; state.t1 = b;
    $("t-label").textContent = `${fmtTime(a)} → ${fmtTime(b)} UTC`;
    updateLayers();
  }
  t0.addEventListener("input", timeInput);
  t1.addEventListener("input", timeInput);
  $("t-label").textContent = `${fmtTime(M.t_min)} → ${fmtTime(M.t_max)} UTC`;

  // RSSI sliders
  const r0 = $("rssi0"), r1 = $("rssi1");
  function rssiInput() {
    let a = +r0.value, b = +r1.value;
    if (a > b) { if (document.activeElement === r0) b = a; else a = b; r0.value = a; r1.value = b; }
    state.rssiMin = a; state.rssiMax = b;
    $("rssi-label").textContent = `${a} … ${b} dBm`;
    updateLayers();
  }
  r0.addEventListener("input", rssiInput);
  r1.addEventListener("input", rssiInput);
  $("rssi-label").textContent = `${r0.value} … ${r1.value} dBm`;

  // Heat mode + layer toggles
  for (const radio of document.querySelectorAll('input[name="heatmode"]')) {
    radio.addEventListener("change", () => { state.heatMode = radio.value; updateLayers(); });
  }
  $("showHeat").addEventListener("change", e => { state.showHeat = e.target.checked; updateLayers(); });
  $("showTrack").addEventListener("change", e => { state.showTrack = e.target.checked; updateLayers(); });
  $("showPoints").addEventListener("change", e => { state.showPoints = e.target.checked; updateLayers(); });

  // AP list clicks (event delegation)
  $("ap-list").addEventListener("click", e => {
    const row = e.target.closest(".ap");
    if (row && row.dataset.b) selectAp(row.dataset.b);
  });
  $("clear-sel").onclick = () => { state.selBssid = null; $("ap-info-wrap").hidden = true; updateLayers(); };

  // Sources & info
  const srcRows = M.sources.map(s =>
    `<tr><td title="${esc(s.name)}">${esc(s.name.length > 34 ? s.name.slice(0, 31) + "…" : s.name)}</td>
     <td>${fmtNum(s.rows)}</td><td>${s.ble || 0}</td><td>${s.nofix || 0}</td><td>${esc(s.dialect)}</td></tr>`).join("");
  $("src-info").innerHTML = `
    <p>Generated ${esc(M.generated)} · ${esc(M.tool)}</p>
    ${M.command ? `<p class="muted"><code>${esc(M.command)}</code></p>` : ""}
    <p>${fmtNum(M.n_obs)} obs · ${M.n_aps} APs · ${M.n_ssids} named SSIDs ·
       RSSI ${M.rssi_min}…${M.rssi_max} dBm</p>
    <table class="src"><tr><th>file</th><th>rows</th><th>BLE</th><th>no-fix</th><th>dialect</th></tr>${srcRows}</table>`;

  updateLayers();
  window.addEventListener("resize", () => map.invalidateSize());
}

function fitAll() {
  // maxZoom 18: tiny extents (short standing sessions) shouldn't blow the
  // map up to absurd zoom levels.
  map.fitBounds([[M.lat_min, M.lon_min], [M.lat_max, M.lon_max]],
                {padding: [20, 20], maxZoom: 18});
}

document.addEventListener("DOMContentLoaded", initMap);
</script>
</body>
</html>
"""
