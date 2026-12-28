# pager-wifi-heatmap

WiFi access-point heatmaps from **WiFi Pineapple Pager** wardriving loot.

Collect GPS-tagged WiFi scans with the Pager (NetRider payload, or the built-in
Recon Wigle Mode), pull the CSVs to your workstation, and render map-based
heatmaps — an interactive HTML map and a downloadable PNG — with streets,
building footprints, per-AP coverage views, and band/encryption/time filters.

Built for authorized wireless surveys (own-network coverage checks, venue
surveys, wardriving). Passive reception of publicly broadcast beacons only.

## Status

- **Phase 1 (renderer): done.** Parser for the Pager/NetRider CSV dialect
  (plus classic WigleWifi-1.6 fallback), filters, AP summaries, interactive
  HTML map, static PNG map, CLI, 60-test suite.
- **Phase 2 (custom `ap-survey` payload): planned.** See
  `~/.opencode/plan/pager-wifi-heatmap-plan.md`.
- **Phase 3 (polish): planned.**

## Install

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.11.

```sh
uv sync
```

## Quick start

1. **Collect** on the Pager: run NetRider (or Recon → Wigle Mode) with the
   GLiTCH GPS Mod attached. Sessions land in `/mmc/root/loot/wigle/`.

2. **Pull** the loot to your workstation (Pager is `root@172.16.52.1`):

   ```sh
   tools/pull-loot.sh            # -> ./loot/wigle/*.csv
   ```

3. **Inspect**:

   ```sh
   uv run heatmap inspect loot/wigle/*.csv
   ```

4. **Render** an interactive HTML map + PNG:

   ```sh
   uv run heatmap render loot/wigle/*.csv -o out/ --title "My survey"
   open out/map.html
   ```

## CLI

```
heatmap inspect <files|dirs|globs>            summarize loot files
heatmap render  <files|dirs|globs> -o OUT     render map.html + map.png + stats.txt
heatmap merge   <files|dirs|globs> -o OUT     merge NetRider CSVs into one canonical file
```

Useful `render` flags:

| Flag | Effect |
|---|---|
| `--ssid-regex RE` | keep SSIDs matching RE (case-insensitive) |
| `--bssid AA:BB:...` | keep one BSSID (repeatable) |
| `--band 2.4\|5\|6` | keep bands (repeatable) |
| `--enc wpa2,wpa3,open,...` | keep encryption classes (repeatable; transition nets match several) |
| `--since / --until` | UTC time window (ISO or epoch) |
| `--bbox W,S,E,N` | geographic extent |
| `--min-accuracy M` | drop rows with GPS accuracy worse than M meters |
| `--mode rssi\|density` | PNG heat: mean RSSI per cell vs unique APs per cell |
| `--cell-m N` | heat grid cell size (default: auto) |
| `--no-basemap` | offline PNG (no tile fetch) |
| `--provider osm\|carto-light\|carto-dark` | tile source |
| `--width / --dpi` | PNG size |

The HTML map additionally filters **client-side and instantly**: SSID/BSSID
search, band & encryption checkboxes, UTC time-range and RSSI sliders,
heat-mode toggle (coverage intensity vs mean signal), track/observation
layers, basemap switcher, and click-any-AP for its own coverage view.
The "Download PNG" button links the sibling `map.png`.

## Data format

The Pager/NetRider loot is a header-row CSV:

```
WigleWifi-1.6,appRelease=2.1.0,model=pineapplepager,...
MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type
4E:D7:4A:21:25:F9,"",[WPA2-802.1X-CCMP128],2026-12-27 21:22:06,157,5785,-96,38.638376,-77.299565,77.05,3.0,,,WIFI
```

- One row per AP sighting, positioned where the AP was *heard* (`FirstSeen`, UTC).
- Empty SSID = hidden network. `Type` is `WIFI` or `BLE` (BLE rows are parsed
  and skipped by default).
- Column order may drift between NetRider versions; parsing keys by header name.
- The classic WigleWifi-1.6 `wifi:t=...` dialect (Wigle app exports etc.) is
  also accepted. Passphrases in `WIFI:` properties lines are never stored.

## Notes & caveats

- **RSSI is observed signal, not calibrated path loss** — heatmaps show
  relative coverage, not predictive installation planning.
- Indoor GPS (LC86) drifts several meters; use `--min-accuracy` to gate bad
  fixes, and stand still (dwell) for clean per-spot samples.
- OSM tiles require attribution (included) and a modest request rate; tiles
  are cached under `~/.cache/pager-wifi-heatmap/tiles/`.
- The HTML loads Leaflet + heat plugin + map tiles from the network; the
  survey data itself is fully embedded in the file.
- **OSM tile 403s in the browser:** OpenStreetMap's volunteer tile servers
  block requests that don't follow their usage policy (VPN/proxy exit IPs,
  request bursts, certain referrer/UA combinations). The HTML map therefore
  **defaults to CARTO tiles** (same OSM data, built for web apps), shows a
  warning if tiles fail, and offers "None (data only)" for fully offline use.
  The PNG renderer fetches tiles server-side with a compliant User-Agent and
  caches them, so `map.png` is unaffected.

## Repo layout

```
heatmap/            the Python package (parser, model, renderers, CLI)
  wigle_csv.py      loot CSV parsing (NetRider + classic dialects)
  model.py          filters, AP summaries, cell-grid aggregation
  tiles.py          OSM/CARTO tile fetching + Web Mercator projection
  render_png.py     static PNG heatmaps (matplotlib + tiles)
  render_html.py    interactive HTML maps (Leaflet + leaflet.heat)
  cli.py            `heatmap inspect|render|merge`
tools/pull-loot.sh  scp loot off the Pager
tests/              pytest suite + real-data fixtures
```
