"""Command-line interface: ``heatmap inspect|render|ble|merge|serve``.

Examples
--------
Summarize loot::

    heatmap inspect loot/wigle/*.csv

Render an interactive HTML map plus a PNG::

    heatmap render loot/wigle/*.csv -o out/ --title "Office park survey"

Render only one network's coverage::

    heatmap render loot/wigle/*.csv -o out/ --ssid-regex 'StMary' --mode ap

Analyze Bluetooth LE detections (NetRider ``wigle-bt-*.csv`` sidecars)::

    heatmap ble loot/wigle/wigle-bt-*.csv -o out/ble

Serve a rendered map with a local tile proxy (browsers then fetch tiles
from localhost, sidestepping tile-server blocks)::

    heatmap serve out/
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import __version__
from .model import ENC_LABELS, ap_summary, apply_filters, to_epoch
from .render_html import render_html
from .render_png import render_png
from .tiles import PROVIDERS
from .wigle_csv import ParseError, load_observations


def _parse_bbox(text: str):
    try:
        w, s, e, n = (float(x) for x in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"bbox must be west,south,east,north (got {text!r})")
    if not (w <= e and s <= n):
        raise argparse.ArgumentTypeError(f"invalid bbox ordering: {text!r}")
    return (w, s, e, n)


def _parse_time(text: str):
    epoch = to_epoch(text)
    if epoch is None:
        raise argparse.ArgumentTypeError(f"unrecognized time: {text!r}")
    return epoch


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# inspect
# ---------------------------------------------------------------------------

def cmd_inspect(args) -> int:
    df, metas = load_observations(args.paths)
    if not metas:
        print(f"error: no input files matched: {args.paths}", file=sys.stderr)
        return 2

    total_rows = total_ble = total_nofix = 0
    print(f"{'file':<52} {'rows':>6} {'BLE':>5} {'no-fix':>6}  dialect")
    print("-" * 88)
    for m in metas:
        name = Path(m["src"]).name
        if len(name) > 50:
            name = name[:47] + "..."
        print(f"{name:<52} {m.get('rows_total', 0):>6} {m.get('rows_ble', 0):>5} "
              f"{m.get('rows_nofix', 0):>6}  {m.get('dialect', '?')}")
        total_rows += m.get("rows_total", 0)
        total_ble += m.get("rows_ble", 0)
        total_nofix += m.get("rows_nofix", 0)
    print("-" * 88)
    print(f"{'TOTAL':<52} {total_rows:>6} {total_ble:>5} {total_nofix:>6}")

    if df.empty:
        print("\nNo WiFi observations with a GPS fix were parsed.")
        return 1

    print(f"\nCombined: {len(df):,} observations · {df['bssid'].nunique()} unique BSSIDs · "
          f"{df[df['ssid'] != '']['ssid'].nunique()} named SSIDs "
          f"({(df['ssid'] == '').sum():,} hidden-SSID rows)")
    print(f"Time span: {_fmt_ts(int(df['ts'].min()))} → {_fmt_ts(int(df['ts'].max()))} UTC "
          f"({_fmt_span(int(df['ts'].max()) - int(df['ts'].min()))})")
    print(f"RSSI: min {int(df['rssi'].min())} · max {int(df['rssi'].max())} · "
          f"mean {df['rssi'].mean():.1f} dBm")
    if df["acc"].notna().any():
        print(f"GPS accuracy: median {df['acc'].median():.1f} m · "
              f"max {df['acc'].max():.1f} m")

    band_counts = df["band"].value_counts(dropna=False)
    bands = "  ".join(
        f"{(b if pd.notna(b) else '?')}: {n:,} ({100 * n / len(df):.0f}%)"
        for b, n in band_counts.items())
    print(f"Bands: {bands}")

    enc_counts: dict[str, int] = {}
    for flags in df["enc"]:
        key = "+".join(sorted(flags))
        enc_counts[key] = enc_counts.get(key, 0) + 1
    enc_str = ", ".join(f"{k} {v:,}" for k, v in
                        sorted(enc_counts.items(), key=lambda kv: -kv[1])[:8])
    print(f"Encryption: {enc_str}")

    print(f"\nTop 15 APs by observation count:")
    summary = ap_summary(df).head(15)
    for row in summary.itertuples(index=False):
        ssid = row.ssids if len(row.ssids) <= 30 else row.ssids[:27] + "..."
        print(f"  {row.bssid}  {ssid:<32} {row.n_obs:>6} obs  "
              f"best {row.rssi_max:>4} dBm  bands {row.bands}")
    return 0


def _fmt_span(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

def cmd_render(args) -> int:
    df, metas = load_observations(args.paths)
    if df.empty:
        print("error: no WiFi observations with a GPS fix were parsed from the input",
              file=sys.stderr)
        return 2

    n_before = len(df)
    df = apply_filters(
        df,
        ssid_regex=args.ssid_regex,
        bssids=args.bssid,
        bands=args.band,
        enc=args.enc,
        since=args.since,
        until=args.until,
        bbox=args.bbox,
        min_accuracy=args.min_accuracy,
        rssi_min=args.rssi_min,
        rssi_max=args.rssi_max,
    )
    if df.empty:
        print("error: filters removed every observation", file=sys.stderr)
        return 2
    if len(df) < n_before:
        print(f"filters: {n_before:,} → {len(df):,} observations")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    command = "heatmap " + " ".join(sys.argv[1:])

    made = []
    if not args.png_only:
        html_path = out / "map.html"
        render_html(df, html_path, metas=metas, title=args.title, command=command)
        made.append(html_path)
        print(f"wrote {html_path} ({html_path.stat().st_size / 1024:.0f} KiB)")
    if not args.html_only:
        png_path = out / "map.png"
        stats = render_png(
            df, png_path,
            cell_m=args.cell_m,
            mode=args.mode,
            provider=args.provider,
            basemap=not args.no_basemap,
            width=args.width,
            dpi=args.dpi,
            title=args.title,
            bbox=args.bbox,
            show_track=not args.no_track,
            show_points=args.show_points,
        )
        made.append(png_path)
        print(f"wrote {png_path} (zoom {stats['zoom']}, {stats['tiles']} tiles, "
              f"cells {stats['cell_m']:.0f} m, mode {stats['mode']})")

    # Sidecar stats for reference.
    stats_path = out / "stats.txt"
    stats_path.write_text(_render_stats(df, metas, args), encoding="utf-8")
    made.append(stats_path)
    print(f"wrote {stats_path}")
    return 0


def _render_stats(df: pd.DataFrame, metas: list[dict], args) -> str:
    lines = [
        f"pager-wifi-heatmap {__version__} — render stats",
        f"generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"command: heatmap " + " ".join(sys.argv[1:]),
        "",
        f"observations: {len(df):,}",
        f"unique BSSIDs: {df['bssid'].nunique()}",
        f"named SSIDs: {df[df['ssid'] != '']['ssid'].nunique()}",
        f"time span: {_fmt_ts(int(df['ts'].min()))} → {_fmt_ts(int(df['ts'].max()))} UTC",
        f"RSSI: min {int(df['rssi'].min())} max {int(df['rssi'].max())} "
        f"mean {df['rssi'].mean():.1f} dBm",
        "",
        "source files:",
    ]
    for m in metas:
        lines.append(f"  {m['src']}: {m.get('rows', 0)} rows "
                     f"({m.get('rows_ble', 0)} BLE, {m.get('rows_nofix', 0)} no-fix skipped)")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# ble
# ---------------------------------------------------------------------------

def cmd_ble(args) -> int:
    from .ble import (analyze_devices, devices_to_csv, load_vendor_db,
                      oui_cache_path, render_ble_html)

    df, metas = load_observations(args.paths, include_ble=True)
    if df.empty:
        print("error: no input files matched", file=sys.stderr)
        return 2
    ble = df[df["net"] == "BLE"]
    if ble.empty:
        print("error: no Bluetooth (BLE/BT) observations with a GPS fix "
              "were parsed from the input", file=sys.stderr)
        return 2

    vendors: dict = {}
    vendor_note = ""
    if not args.no_vendors:
        vendors = load_vendor_db(refresh=args.refresh_vendors)
        if vendors:
            vendor_note = (f"OUI vendors from the IEEE registry "
                           f"({len(vendors):,} OUIs, cache: {oui_cache_path()}).")
        else:
            vendor_note = ("Vendor lookup unavailable (offline or registry "
                           "download failed) - rerun with network access, or "
                           "use --no-vendors to skip.")

    devices = analyze_devices(ble, vendors=vendors)
    if args.min_obs > 1:
        devices = devices[devices["n_obs"] >= args.min_obs].reset_index(drop=True)
        ble = ble[ble["bssid"].isin(set(devices["mac"]))]
    if devices.empty:
        print(f"error: no device reached {args.min_obs} observations",
              file=sys.stderr)
        return 2

    # Terminal summary.
    n_named = int((devices["names"] != "").sum())
    n_local = int(devices["local"].sum())
    t0, t1 = int(ble["ts"].min()), int(ble["ts"].max())
    print(f"BLE analysis: {len(devices):,} devices · {len(ble):,} observations "
          f"· {n_named} named · {n_local:,} randomized addresses "
          f"({100 * n_local / len(devices):.0f}%)")
    print(f"Time span: {_fmt_ts(t0)} → {_fmt_ts(t1)} UTC "
          f"({_fmt_span(t1 - t0)})")
    if vendor_note:
        print(f"Vendors: {vendor_note}")
    top = devices.head(args.top)
    print(f"\nTop {len(top)} devices by observation count:")
    for row in top.itertuples(index=False):
        name = row.names or "(no advertised name)"
        if len(name) > 34:
            name = name[:31] + "..."
        vend = f"  [{row.vendor[:24]}]" if row.vendor else ""
        kind = "rand" if row.local else "pub "
        print(f"  {row.mac}  {kind}  {row.btype:<2}  {name:<36} {row.n_obs:>4} obs  "
              f"best {row.best_rssi:>4} dBm  {row.cells:>2} cells{vend}")

    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        command = "heatmap " + " ".join(sys.argv[1:])
        csv_path = out / "ble-devices.csv"
        csv_path.write_text(devices_to_csv(devices), encoding="utf-8")
        print(f"\nwrote {csv_path}")
        html_path = out / "ble-report.html"
        render_ble_html(devices, ble, html_path, title=args.title,
                        command=command, vendor_note=vendor_note)
        print(f"wrote {html_path} ({html_path.stat().st_size / 1024:.0f} KiB)")
        print("view with: heatmap serve " + str(out))
    return 0


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------

def cmd_merge(args) -> int:
    """Merge NetRider CSVs into one canonical file.

    Rows are round-tripped through the parser and rewritten in a fixed
    column order, so merging files with drifted headers/schemas is safe
    (unknown extra columns are dropped).  BLE rows are preserved.
    """
    import csv as _csv
    import io as _io
    from datetime import datetime, timezone

    from .wigle_csv import expand_paths, parse_file

    files = expand_paths(args.paths)
    if not files:
        print("error: no input files matched", file=sys.stderr)
        return 2
    all_rows: list = []
    magic: dict | None = None
    skipped = 0
    for f in files:
        df, meta = parse_file(f)
        if meta.get("dialect") != "netrider":
            print(f"warning: skipping non-NetRider file: {f}", file=sys.stderr)
            skipped += 1
            continue
        if magic is None and meta.get("magic"):
            magic = meta["magic"]
        all_rows.extend(df.itertuples(index=False))
    if not all_rows:
        print("error: no NetRider rows to merge", file=sys.stderr)
        return 2
    all_rows.sort(key=lambda r: int(r.ts))

    header = ("MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,"
              "CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,"
              "RCOIs,MfgrId,Type")
    if magic:
        magic_line = "WigleWifi-1.6," + ",".join(f"{k}={v}" for k, v in magic.items())
    else:
        magic_line = "WigleWifi-1.6"

    buf = _io.StringIO()
    writer = _csv.writer(buf, lineterminator="\n")
    buf.write(magic_line + "\n")
    buf.write(header + "\n")
    for r in all_rows:
        ts_str = datetime.fromtimestamp(int(r.ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S")
        writer.writerow([
            r.bssid,
            r.ssid,
            r.auth,
            ts_str,
            "" if pd.isna(r.ch) else int(r.ch),
            "" if pd.isna(r.freq) else int(r.freq),
            "" if pd.isna(r.rssi) else int(r.rssi),
            r.lat,
            r.lon,
            "" if pd.isna(r.alt) else r.alt,
            "" if pd.isna(r.acc) else r.acc,
            "",  # RCOIs
            "",  # MfgrId
            r.net,
        ])

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(buf.getvalue(), encoding="utf-8")
    note = f" ({skipped} skipped)" if skipped else ""
    print(f"merged {len(files) - skipped} file(s){note} → {out_path} "
          f"({len(all_rows):,} data rows)")
    return 0


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------

def cmd_serve(args) -> int:
    from .serve import serve_forever

    d = Path(args.dir)
    if not ((d / "map.html").exists() or (d / "ble-report.html").exists()):
        print(f"error: {d}/map.html (or ble-report.html) not found — "
              f"render the report first", file=sys.stderr)
        return 2
    return serve_forever(d, args.port)


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="heatmap",
        description="WiFi AP heatmap rendering for WiFi Pineapple Pager loot.",
    )
    p.add_argument("--version", action="version", version=f"pager-wifi-heatmap {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # inspect
    pi = sub.add_parser("inspect", help="summarize loot files")
    pi.add_argument("paths", nargs="+", help="CSV files, directories, or globs")
    pi.set_defaults(func=cmd_inspect)

    # render
    pr = sub.add_parser("render", help="render HTML + PNG heatmaps")
    pr.add_argument("paths", nargs="+", help="CSV files, directories, or globs")
    pr.add_argument("-o", "--out", default="out", help="output directory (default: out/)")
    pr.add_argument("--title", default="WiFi AP heatmap", help="map title")
    pr.add_argument("--ssid-regex", default=None, help="case-insensitive regex on SSID")
    pr.add_argument("--bssid", action="append", default=None,
                    help="BSSID to keep (repeatable)")
    pr.add_argument("--band", action="append", choices=["2.4", "5", "6"],
                    help="band to keep (repeatable)")
    pr.add_argument("--enc", action="append",
                    choices=sorted(ENC_LABELS), help="encryption flag to keep (repeatable)")
    pr.add_argument("--since", type=_parse_time, default=None, help="UTC start (epoch or ISO)")
    pr.add_argument("--until", type=_parse_time, default=None, help="UTC end (epoch or ISO)")
    pr.add_argument("--bbox", type=_parse_bbox, default=None,
                    help="extent as west,south,east,north")
    pr.add_argument("--min-accuracy", type=float, default=None,
                    help="drop rows with GPS accuracy worse than this (meters)")
    pr.add_argument("--rssi-min", type=float, default=None)
    pr.add_argument("--rssi-max", type=float, default=None)
    pr.add_argument("--mode", choices=["rssi", "density"], default="rssi",
                    help="PNG heat mode (default: rssi)")
    pr.add_argument("--cell-m", type=float, default=None,
                    help="PNG heat cell size in meters (default: auto)")
    pr.add_argument("--provider", choices=sorted(PROVIDERS), default="osm",
                    help="tile provider (default: osm)")
    pr.add_argument("--no-basemap", action="store_true",
                    help="render PNG without map tiles (offline)")
    pr.add_argument("--no-track", action="store_true", help="hide GPS track in PNG")
    pr.add_argument("--show-points", action="store_true",
                    help="draw individual observations in PNG")
    pr.add_argument("--width", type=int, default=1800, help="PNG width in px (default: 1800)")
    pr.add_argument("--dpi", type=int, default=150, help="PNG dpi (default: 150)")
    pr.add_argument("--html-only", action="store_true")
    pr.add_argument("--png-only", action="store_true")
    pr.set_defaults(func=cmd_render)

    # ble
    pb = sub.add_parser("ble", help="analyze Bluetooth LE/BT detections")
    pb.add_argument("paths", nargs="+", help="CSV files, directories, or globs")
    pb.add_argument("-o", "--out", default=None,
                    help="output directory (writes ble-report.html + ble-devices.csv)")
    pb.add_argument("--title", default="BLE device survey", help="report title")
    pb.add_argument("--min-obs", type=int, default=1,
                    help="only include devices seen at least N times (default: 1)")
    pb.add_argument("--top", type=int, default=20,
                    help="rows in the terminal table (default: 20)")
    pb.add_argument("--no-vendors", action="store_true",
                    help="skip IEEE OUI vendor lookup (offline)")
    pb.add_argument("--refresh-vendors", action="store_true",
                    help="re-download the IEEE OUI registry even if cached")
    pb.set_defaults(func=cmd_ble)

    # merge
    pm = sub.add_parser("merge", help="concatenate NetRider CSVs into one file")
    pm.add_argument("paths", nargs="+", help="CSV files, directories, or globs")
    pm.add_argument("-o", "--out", required=True, help="output CSV path")
    pm.set_defaults(func=cmd_merge)

    # serve
    ps = sub.add_parser(
        "serve",
        help="serve a render dir over HTTP with a local basemap-tile proxy",
    )
    ps.add_argument("dir", help="render output directory (map.html or ble-report.html)")
    ps.add_argument("--port", type=int, default=8080, help="port (default: 8080)")
    ps.set_defaults(func=cmd_serve)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
