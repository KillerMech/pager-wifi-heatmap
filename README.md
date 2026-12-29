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
  HTML map, static PNG map, CLI, test suite.
- **Phase 2 (`ap-survey` payload): built, awaiting on-device verification.**
  Targeted AP/SSID survey with live RSSI readout, per-color-band ringtone/
  vibration feedback plus signal-loss alerts for walking surveys, and a
  ringtone/vibration/dialog alert when enough data has been collected for a
  good heatmap; writes Pager-dialect CSV loot. See
  [payload/ap-survey/README.md](payload/ap-survey/README.md)
  for install, usage, and the on-device test checklist.
- **BLE analysis: done.** `heatmap ble` turns the NetRider `wigle-bt-*.csv`
  sidecars into a per-device report (interactive map, sparklines, IEEE OUI
  vendors, randomized-address detection) — separate from the WiFi heatmaps.
- **Phase 3 (polish): planned.**

## Install

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.11.

```sh
uv sync
```

### Pager payload (optional)

The `ap-survey` payload installs onto the Pager itself over its USB-C /
management network (the Pager is always `root@172.16.52.1`; password is the
one you set during first-time setup):

```sh
tools/install-payload.sh    # copies payload.sh + survey_lib.sh to
                            # /mmc/root/payloads/user/reconnaissance/ap-survey/
```

Then on the Pager: **Payloads → reconnaissance → AP Survey**.  Field usage,
config tunables, and the on-device verification checklist live in
[payload/ap-survey/README.md](payload/ap-survey/README.md).

## Quick start

1. **Collect** on the Pager: run NetRider (or Recon → Wigle Mode), or the
   custom **AP Survey** payload for targeted SSID/AP surveys with live
   signal readout and a "heatmap-ready" alert (`tools/install-payload.sh`
   installs it). With the glytch GPS Mod attached, sessions land in
   `/mmc/root/loot/wigle/` (NetRider) or `/mmc/root/loot/ap-survey/` (AP
   Survey payload).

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
   ```

5. **View** it. Either open `out/map.html` directly, or — more reliably,
   since tiles are then proxied through this tool locally instead of fetched
   by the browser — serve it:

   ```sh
   uv run heatmap serve out/     # open http://127.0.0.1:8080/map.html
   ```

6. **Analyze Bluetooth** detections (NetRider also writes `wigle-bt-*.csv`
   sidecars) into a per-device report — interactive map, RSSI sparklines,
   vendor lookup, randomized-address detection:

   ```sh
   uv run heatmap ble loot/wigle/wigle-bt-*.csv -o out/ble
   uv run heatmap serve out/ble  # open http://127.0.0.1:8080/ble-report.html
   ```

## CLI

```
heatmap inspect <files|dirs|globs>            summarize loot files
heatmap render  <files|dirs|globs> -o OUT     render map.html + map.png + stats.txt
heatmap ble     <files|dirs|globs> [-o OUT]   BLE/BT per-device report (HTML + CSV)
heatmap merge   <files|dirs|globs> -o OUT     merge NetRider CSVs into one canonical file
heatmap serve   DIR [--port 8080]             serve a rendered dir + local tile proxy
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
| `--provider osm\|opentopomap` | PNG tile source |
| `--width / --dpi` | PNG size |

The HTML map additionally filters **client-side and instantly**: SSID/BSSID
search, band & encryption checkboxes, UTC time-range and RSSI sliders,
heat-mode toggle (coverage intensity vs mean signal), track/observation
layers, basemap switcher, and click-any-AP for its own coverage view.
The "Download PNG" button links the sibling `map.png`.

## BLE analysis

NetRider writes Bluetooth detections to `wigle-bt-*.csv` sidecars (same CSV
dialect; `Type` = `BLE` or `BT`, the SSID column carries the advertised
device name when there is one). `heatmap ble` analyzes them **separately
from WiFi** into a per-device report:

- one row per address: observation count, first/last seen, presence span,
  RSSI min/mean/max/last, the strongest observation ("likely location"),
  distinct 20 m cells visited, and spatial spread;
- **randomized-address detection** via the IEEE locally-administered bit:
  privacy-randomized MACs rotate, so the report labels them and suppresses
  vendor inference for them instead of pretending the identity is stable;
- **OUI vendor lookup** from the official IEEE registry (cached under
  `~/.cache/pager-wifi-heatmap/`; `--no-vendors` to skip, degrades silently
  offline);
- **advertised-name families**: the same name on several addresses is
  flagged (one device rotating MACs, or several units of one model).

Outputs: a terminal table, `ble-devices.csv`, and `ble-report.html` —
every observation as a colored dot, a **viewport-scoped** device list (like
the WiFi map's AP list: only devices with an observation in the current
view; a search narrows within that and reports matches outside the view),
click a device for its track, strongest-signal location, and an
RSSI-over-time sparkline. Flags: `--min-obs N`, `--top N`, `--title`,
`--refresh-vendors`.

## Data format

The Pager/NetRider loot is a header-row CSV:

```
WigleWifi-1.6,appRelease=2.1.0,model=pineapplepager,...
MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type
4E:D7:4A:21:25:F9,"",[WPA2-802.1X-CCMP128],2026-12-27 21:22:06,157,5785,-96,38.638376,-77.299565,77.05,3.0,,,WIFI
```

- One row per AP sighting, positioned where the AP was *heard* (`FirstSeen`, UTC).
- Empty SSID = hidden network. `Type` is `WIFI` or `BLE` (BLE rows are parsed
  and skipped by default; analyze them with `heatmap ble`).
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
- The HTML loads Leaflet + map tiles from the network (the heat field itself is
  rendered locally); the survey data is fully embedded in the file.
- **Tile servers and browsers:** OpenStreetMap's tile servers block requests
  that don't follow their usage policy (VPN/proxy exit IPs, bursts), and
  CARTO's anonymous raster tiles have been replaced by an "API KEY REQUIRED"
  placeholder — so CARTO is no longer offered. The PNG renderer fetches tiles
  with a compliant User-Agent and caches them, so `map.png` is unaffected.
  For the **HTML map**, the robust path is `heatmap serve out/`: it serves the
  render directory *and proxies tiles through this tool locally*, so the
  browser only talks to `localhost` and tiles come through the same compliant
  fetcher as the PNG renderer. Opened via `file://` instead, the map fetches
  tiles directly from tile.openstreetmap.org and may hit those blocks; it
  still works fully (heat, filters, tracks) and offers "None (data only)".

## Repo layout

```
heatmap/            the Python package (parser, model, renderers, CLI)
  wigle_csv.py      loot CSV parsing (NetRider + classic dialects)
  model.py          filters, AP summaries, cell-grid aggregation
  tiles.py          OSM tile fetching + Web Mercator projection
  render_png.py     static PNG heatmaps (matplotlib + tiles)
  render_html.py    interactive HTML maps (Leaflet + smoothed signal field)
  ble.py            BLE/BT per-device analysis + interactive report
  serve.py          local HTTP server + tile proxy (`heatmap serve`)
  cli.py            `heatmap inspect|render|ble|merge|serve`
payload/ap-survey/  Pager payload: targeted AP/SSID surveys with live RSSI
                    and a heatmap-ready notification (bash + awk, no python)
tools/pull-loot.sh       scp loot off the Pager
tools/install-payload.sh scp the ap-survey payload onto the Pager
tests/              pytest suite + real-data fixtures
```
