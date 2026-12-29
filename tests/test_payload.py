"""Tests for the ap-survey Pager payload (off-device).

The payload's logic lives in survey_lib.sh as pure file-in/file-out bash+awk
functions, so it is unit-testable on a workstation.  The last test runs the
whole payload end-to-end with stubbed DuckyScript commands (dry-run harness)
to exercise the picker flow, the scan/GPS plumbing, and the CSV/meta output.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from heatmap import wigle_csv

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD_DIR = ROOT / "payload" / "ap-survey"
LIB = PAYLOAD_DIR / "survey_lib.sh"
PAYLOAD = PAYLOAD_DIR / "payload.sh"
FIXTURES = ROOT / "tests" / "fixtures" / "payload"

BASH = shutil.which("bash") or "/bin/bash"


def run_lib(func: str, *args, check: bool = True) -> str:
    """Run a survey_lib.sh function with *args*; return its stdout."""
    script = f'source "{LIB}"\n{func} "$@"'
    r = subprocess.run(
        [BASH, "-c", script, "apsw", *[str(a) for a in args]],
        capture_output=True, text=True, timeout=30,
    )
    if check and r.returncode != 0:
        raise AssertionError(f"{func} failed rc={r.returncode}: {r.stderr}")
    return r.stdout


def test_payload_syntax():
    for f in (LIB, PAYLOAD):
        r = subprocess.run([BASH, "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, f"{f.name}: {r.stderr}"


def test_payload_metadata_comments():
    text = PAYLOAD.read_text()
    assert text.startswith("#!/bin/bash")
    for meta in ("# Title:", "# Description:", "# Author:"):
        assert meta in text


# ---------------------------------------------------------------------------
# iw scan parsing
# ---------------------------------------------------------------------------

def test_parse_scan():
    out = run_lib("apsw_parse_scan", FIXTURES / "iw-scan-sample.txt")
    rows = [line.split("\t") for line in out.strip().splitlines()]
    # columns: bssid ssid auth ch freq rssi ssid_key
    assert len(rows) == 8, out  # dup BSS collapsed, no-signal BSS skipped
    by_bssid = {r[0]: r for r in rows}

    r = by_bssid["90:CA:FA:22:74:DE"]
    assert (r[1], r[2], r[3], r[4], r[5], r[6]) == (
        "The First", "[WPA2-PSK-CCMP]", "36", "5180", "-42", "The First")

    # hidden SSID: no SSID line -> empty ssid and key
    r = by_bssid["90:CA:FA:22:77:18"]
    assert (r[1], r[2], r[3], r[5]) == ("", "[WPA2-PSK-CCMP]", "1", "-67")
    assert r[6] == ""

    assert by_bssid["AA:BB:CC:DD:EE:01"][2] == "[WPA3-SAE]"     # SAE
    assert by_bssid["AA:BB:CC:DD:EE:02"][2] == "[WPA2-802.1X-CCMP]"  # enterprise
    assert by_bssid["AA:BB:CC:DD:EE:03"][2] == "[OPEN]"          # no markers
    assert by_bssid["AA:BB:CC:DD:EE:04"][2] == "[WPA2-PSK-CCMP WPA]"  # transition
    assert by_bssid["AA:BB:CC:DD:EE:05"][2] == "[WEP]"
    # channel falls back to (freq-2407)/5 when iw omits [channel N]
    r = by_bssid["AA:BB:CC:DD:EE:06"]
    assert (r[1], r[3], r[5], r[6]) == ('"Bob,The Man"', "6", "-52", "Bob,The Man")


def test_parse_scan_empty():
    out = run_lib("apsw_parse_scan", "/dev/null")
    assert out.strip() == ""


# ---------------------------------------------------------------------------
# gpspipe TPV reading
# ---------------------------------------------------------------------------

def test_gps_read():
    out = run_lib("apsw_gps_read", FIXTURES / "gpspipe-sample.jsonl").strip()
    parts = out.split()
    assert len(parts) == 6, out
    # last valid TPV wins (mode-0 lines are skipped)
    assert parts[0] == "38.604950000"
    assert parts[1] == "-77.340650000"
    assert parts[2] == "46.100"
    assert parts[3] == "3.5"  # acc = max(epx 3.5, epy 2.5); no eph in line
    assert parts[4] == "3"
    assert parts[5] == "2026-12-27T21:22:06.000Z"


def test_gps_read_no_fix(tmp_path):
    f = tmp_path / "g.jsonl"
    f.write_text(
        '{"class":"DEVICE","path":"/dev/x"}\n'
        '{"class":"TPV","mode":0,"lat":0,"lon":0,"alt":0,"time":"t"}\n'
    )
    assert run_lib("apsw_gps_read", f).strip() == ""


def test_gps_read_eph_fallback(tmp_path):
    f = tmp_path / "g.jsonl"
    f.write_text('{"class":"TPV","mode":2,"lat":1.5,"lon":-2.5,"alt":3,'
                 '"time":"t","eph":7.25}\n')
    parts = run_lib("apsw_gps_read", f).strip().split()
    assert parts[3] == "7.25"  # eph used when epx/epy absent


# ---------------------------------------------------------------------------
# CSV header + target option builders
# ---------------------------------------------------------------------------

def test_csv_header(tmp_path):
    csv = tmp_path / "session.csv"
    run_lib("apsw_csv_header", csv)
    text = csv.read_text()
    assert wigle_csv.detect_dialect(text) == "netrider"
    lines = text.splitlines()
    assert lines[0].startswith("WigleWifi-1.6,")
    assert lines[1] == (
        "MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,"
        "CurrentLatitude,CurrentLongitude,AltitudeMeters,"
        "AccuracyMeters,RCOIs,MfgrId,Type"
    )


def _tsv(*fields):
    return "\t".join(str(f) for f in fields) + "\n"


def test_target_options(tmp_path):
    scan = tmp_path / "scan.tsv"
    scan.write_text(
        _tsv("AA:BB:CC:DD:EE:01", "Alpha", "[OPEN]", 6, 2437, -42, "Alpha")
        + _tsv("AA:BB:CC:DD:EE:02", "Alpha", "[OPEN]", 11, 2462, -50, "Alpha")
        + _tsv("AA:BB:CC:DD:EE:03", "BetaNet", "[OPEN]", 1, 2412, -60, "BetaNet")
        + _tsv("AA:BB:CC:DD:EE:04", "", "[OPEN]", 1, 2412, -70, "")  # hidden
    )
    keys = tmp_path / "keys.tsv"
    out = run_lib("apsw_target_options", scan, keys)
    lines = out.strip().splitlines()
    # sorted by best RSSI; hidden SSIDs excluded from the picker
    assert lines[0] == "Alpha  (-42 dBm, 2 APs)"
    assert lines[1] == "BetaNet  (-60 dBm, 1 AP)"
    keymap = dict(l.split("\t") for l in keys.read_text().splitlines())
    assert keymap[lines[0]] == "Alpha"


def test_bssid_options(tmp_path):
    scan = tmp_path / "scan.tsv"
    scan.write_text(
        _tsv("AA:BB:CC:DD:EE:01", "Alpha", "[OPEN]", 36, 5180, -42, "Alpha")
        + _tsv("AA:BB:CC:DD:EE:01", "Alpha", "[OPEN]", 6, 2437, -55, "Alpha")
        + _tsv("AA:BB:CC:DD:EE:02", "Alpha", "[OPEN]", 11, 2462, -60, "Alpha")
        + _tsv("AA:BB:CC:DD:EE:03", "Beta", "[OPEN]", 1, 2412, -70, "Beta")
    )
    out = run_lib("apsw_bssid_options", scan, "Alpha")
    lines = out.strip().splitlines()
    # best RSSI per MAC first (dedup), sorted strongest first
    assert lines[0] == "AA:BB:CC:DD:EE:01  (-42 dBm, ch 36)"
    assert lines[1] == "AA:BB:CC:DD:EE:02  (-60 dBm, ch 11)"


# ---------------------------------------------------------------------------
# apsw_cycle: dedup gates, filters, sufficiency
# ---------------------------------------------------------------------------

def run_cycle(tmp_path, *, mode="track", tkind="", tval="", now=1000,
              fix=(38.6, -77.34, 10.0, 4.0), scan_rows=(), min_samp=1000,
              min_cells=100):
    state = tmp_path / "state.tsv"
    rows = tmp_path / "rows.tsv"
    scan = tmp_path / "scan.tsv"
    csv = tmp_path / "session.csv"
    if not state.exists():  # consecutive calls continue the same session
        state.write_text("")
        rows.write_text("")
        run_lib("apsw_csv_header", csv)
    scan.write_text("".join(_tsv(*r) for r in scan_rows))
    out = run_lib(
        "apsw_cycle", state, rows, scan, csv, mode, tkind, tval, now,
        *[str(x) for x in fix], "2026-12-27 21:22:06", min_samp, min_cells)
    parts = out.strip().split()
    assert len(parts) == 8, out
    return {
        "samples": int(parts[0]), "cells": int(parts[1]), "best": int(parts[2]),
        "avg": float(parts[3]), "cyc_n": int(parts[4]), "cyc_best": int(parts[5]),
        "written": int(parts[6]), "flag": parts[7],
    }, csv


NET_A = ("AA:BB:CC:DD:EE:01", "NetA", "[OPEN]", 6, 2437, -50, "NetA")
NET_B = ("AA:BB:CC:DD:EE:02", "NetB", "[OPEN]", 11, 2462, -60, "NetB")


def test_track_mode_dedup_gates(tmp_path):
    # First cycle: every BSSID is new -> logged.
    s, _ = run_cycle(tmp_path, scan_rows=[NET_A, NET_B])
    assert (s["written"], s["samples"], s["cells"]) == (2, 2, 1)
    assert s["flag"] == "OK"

    # Same spot, same signals: all gated (no movement, no +6 dB, TTL fresh).
    s, _ = run_cycle(tmp_path, now=1010, scan_rows=[NET_A, NET_B])
    assert (s["written"], s["samples"]) == (0, 2)

    # Moved ~50 m (> max(8 m, 2*acc)): both re-logged.
    s, _ = run_cycle(tmp_path, now=1020, fix=(38.60045, -77.34, 10.0, 4.0),
                     scan_rows=[NET_A, NET_B])
    assert (s["written"], s["samples"]) == (2, 4)

    # Same spot: only the AP that improved by >= 6 dB re-logs.
    net_a_better = ("AA:BB:CC:DD:EE:01", "NetA", "[OPEN]", 6, 2437, -40, "NetA")
    net_b_better = ("AA:BB:CC:DD:EE:02", "NetB", "[OPEN]", 11, 2462, -58, "NetB")
    s, _ = run_cycle(tmp_path, now=1030, fix=(38.60045, -77.34, 10.0, 4.0),
                     scan_rows=[net_a_better, net_b_better])
    assert (s["written"], s["samples"]) == (1, 5)

    # TTL (120 s) expiry re-logs both even standing still.
    s, _ = run_cycle(tmp_path, now=1151, fix=(38.60045, -77.34, 10.0, 4.0),
                     scan_rows=[net_a_better, net_b_better])
    assert (s["written"], s["samples"]) == (2, 7)


def test_dwell_mode_accepts_every_cycle(tmp_path):
    for now in (1000, 1010, 1020):
        s, _ = run_cycle(tmp_path, mode="dwell", now=now,
                         scan_rows=[NET_A, NET_B])
        assert s["written"] == 2
    s, _ = run_cycle(tmp_path, mode="dwell", now=1030, scan_rows=[NET_A, NET_B])
    assert s["samples"] == 8


def test_target_filters(tmp_path):
    rows = [
        ("AA:BB:CC:DD:EE:01", "The First", "[WPA2-PSK-CCMP]", 36, 5180, -42, "The First"),
        ("AA:BB:CC:DD:EE:02", "The First Guest", "[OPEN]", 6, 2437, -55, "The First Guest"),
        ("AA:BB:CC:DD:EE:03", "Other", "[OPEN]", 1, 2412, -70, "Other"),
    ]
    # SSID substring match is case-insensitive.
    s, _ = run_cycle(tmp_path, mode="dwell", tkind="ssid", tval="the first",
                     scan_rows=rows)
    assert s["written"] == 2
    # Exact BSSID match.
    s, _ = run_cycle(tmp_path, mode="dwell", tkind="bssid",
                     tval="AA:BB:CC:DD:EE:03", scan_rows=rows)
    assert s["written"] == 1
    # No target -> everything.
    s, _ = run_cycle(tmp_path, mode="dwell", scan_rows=rows)
    assert s["written"] == 3


def test_sufficiency_flag(tmp_path):
    rows = [("AA:BB:CC:DD:EE:01", "N", "[OPEN]", 6, 2437, -50, "N")]
    flag, samples = "OK", 0
    for i in range(6):
        lat = 38.6 + i * 0.0004  # ~44 m per step: moves AND opens new cells
        s, _ = run_cycle(tmp_path, scan_rows=rows, now=1000 + i * 10,
                         fix=(lat, -77.34, 10.0, 4.0),
                         min_samp=5, min_cells=4)
        flag, samples = s["flag"], s["samples"]
        if flag == "ENOUGH":
            break
    assert flag == "ENOUGH"
    assert samples == 5


# ---------------------------------------------------------------------------
# CSV output round-trips through the renderer's parser, unmodified
# ---------------------------------------------------------------------------

def test_csv_roundtrip(tmp_path):
    rows = [
        ("90:CA:FA:22:74:DE", "The First", "[WPA2-PSK-CCMP]", 36, 5180, -42, "The First"),
        ("AA:BB:CC:DD:EE:06", 'Bob,"The Man"', "[OPEN]", 6, 2437, -52, "Bob,The Man"),
        ("AA:BB:CC:DD:EE:07", "", "[WPA2-802.1X-CCMP]", 1, 2412, -77, ""),
    ]
    s, csv = run_cycle(tmp_path, mode="dwell", scan_rows=rows,
                       fix=(38.604912345, -77.340612345, 45.678, 3.2))
    assert s["written"] == 3

    df, meta = wigle_csv.parse_file(csv)
    assert meta["dialect"] == "netrider"
    assert meta["rows"] == 3
    assert len(df) == 3
    assert set(df["bssid"]) == {"90:CA:FA:22:74:DE", "AA:BB:CC:DD:EE:06",
                                "AA:BB:CC:DD:EE:07"}

    bob = df[df["bssid"] == "AA:BB:CC:DD:EE:06"].iloc[0]
    assert bob["ssid"] == 'Bob,"The Man"'  # CSV quoting survives the round trip
    assert bob["rssi"] == -52
    assert bob["band"] == "2.4"
    assert abs(bob["lat"] - 38.604912345) < 1e-6
    assert abs(bob["lon"] - (-77.340612345)) < 1e-6
    assert bob["alt"] == pytest.approx(45.678, abs=1e-3)
    assert bob["acc"] == pytest.approx(3.2, abs=1e-6)

    first = df[df["bssid"] == "90:CA:FA:22:74:DE"].iloc[0]
    assert first["ch"] == 36
    assert first["freq"] == 5180.0
    assert first["band"] == "5"

    hidden = df[df["bssid"] == "AA:BB:CC:DD:EE:07"].iloc[0]
    assert hidden["ssid"] == ""
    assert "wpa2" in hidden["enc"] and "enterprise" in hidden["enc"]

    from datetime import datetime, timezone
    expect_ts = int(datetime(2026, 12, 27, 21, 22, 6,
                             tzinfo=timezone.utc).timestamp())
    assert int(df["ts"].iloc[0]) == expect_ts


# ---------------------------------------------------------------------------
# Full dry-run: payload.sh end-to-end with stubbed DuckyScript commands
# ---------------------------------------------------------------------------

def test_payload_dry_run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    loot_dir = tmp_path / "loot"

    scan_fixture = tmp_path / "iw-scan.txt"
    scan_fixture.write_text((FIXTURES / "iw-scan-sample.txt").read_text())

    def stub(name, body):
        p = bin_dir / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(0o755)

    # `iw dev` -> interface list; `iw dev <if> scan` -> fixture scan output.
    stub("iw", f'''
if [ "$1" = "dev" ] && [ -z "${{2:-}}" ]; then
    printf 'phy#0\\n\\tInterface wlan0\\n\\t\\tifindex 3\\n\\t\\taddr 00:11:22:33:44:55\\n\\t\\ttype managed\\n'
elif [ "${{3:-}}" = "scan" ]; then
    cat "{scan_fixture}"
fi
''')

    # gpspipe: a TPV every 0.15 s with a slowly moving fix (current time, so
    # the stale-fix gate passes on Linux too).
    stub("gpspipe", '''
i=0
while :; do
    i=$((i + 1))
    lat=$(awk -v i="$i" 'BEGIN {printf "%.6f", 38.6 + i * 0.0004}')
    lon=$(awk -v i="$i" 'BEGIN {printf "%.6f", -77.34 + i * 0.0002}')
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf '{"class":"TPV","mode":3,"lat":%s,"lon":%s,"alt":10,"time":"%s","eph":2,"epx":3,"epy":2}\\n' "$lat" "$lon" "$ts"
    sleep 0.15
done
''')

    # Stateful LIST_PICKER: mode, target, threshold, stop-after, then defaults.
    stub("LIST_PICKER", rf'''
NFILE="{state_dir}/lp.n"
n=$(cat "$NFILE" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$NFILE"
case "$n" in
    1) echo "Dwell (indoor)" ;;
    2) echo "All APs (no target)" ;;
    3) echo "Quick 20/4" ;;
    4) echo "Unlimited" ;;
    *) idx=$#; eval "echo \"\${{idx}}\"" ;;
esac
''')
    stub("TEXT_PICKER", 'echo "dryrun-session"\n')
    stub("NUMBER_PICKER", "echo 20\n")
    # Dialog stubs are text-aware: confirm the start and the sufficiency
    # prompt; cancel the periodic stop prompt (and, in the no-GPS test, the
    # keep-waiting prompt).
    stub("CONFIRMATION_DIALOG",
         'case "$1" in\n'
         '    *"Stop now?"*) echo 0 ;;\n'
         '    *"Keep waiting?"*) echo 0 ;;\n'
         '    *) echo 1 ;;\n'
         'esac\n')
    stub("LOG", 'echo "$@"\n')
    stub("RINGTONE", "exit 0\n")
    stub("VIBRATE", "exit 0\n")
    stub("PROMPT", "exit 0\n")
    stub("ERROR_DIALOG", "exit 0\n")
    stub("MAC_PICKER", "echo 00:11:22:33:44:55\n")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["_PAYLOAD_HOME"] = str(PAYLOAD_DIR)
    env["APSW_SESS_ROOT"] = str(loot_dir)
    env["APSW_CYCLE_GAP"] = "0"
    env["APSW_POLL_S"] = "0.2"  # keep GPS-wait polls fast in tests
    env["APSW_STOP_PROMPT_S"] = "30"

    r = subprocess.run([BASH, str(PAYLOAD)], capture_output=True, text=True,
                       timeout=90, env=env, cwd=str(tmp_path))
    assert r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}"

    out = r.stdout
    assert "dBm" in out, out  # live status lines were logged
    assert "Session:" in out

    csvs = sorted(loot_dir.rglob("session.csv"))
    assert len(csvs) == 1
    df, meta = wigle_csv.parse_file(csvs[0])
    assert meta["dialect"] == "netrider"
    # Dwell mode over ~4 cycles of the 9-BSS fixture: >= 20 rows, and the
    # sufficiency alert fired (dialog stub confirms -> stop_reason enough).
    assert len(df) >= 20, len(df)

    metas = sorted(loot_dir.rglob("meta.json"))
    assert len(metas) == 1
    m = json.loads(metas[0].read_text())
    assert m["mode"] == "dwell"
    assert m["target_kind"] == ""
    assert m["rows_written"] == len(df)
    assert m["stop_reason"] in ("enough", "prompt")
    assert m["min_samples"] == 20


# ---------------------------------------------------------------------------
# RSSI band feedback
# ---------------------------------------------------------------------------

def test_band_for():
    th = "-50 -60 -67 -74 -81 -90"

    def band(r):
        return int(run_lib("apsw_band_for", r, th).strip())

    assert band(-30) == 0
    assert band(-50) == 0   # threshold itself is inside the stronger band
    assert band(-51) == 1
    assert band(-60) == 1
    assert band(-67) == 2
    assert band(-74) == 3
    assert band(-81) == 4
    assert band(-90) == 5
    assert band(-95) == 5   # heard but fainter than the last threshold: light blue
    assert band(-100) == 5


def _drop_bss(text, mac_frag):
    """Remove every BSS block whose MAC contains mac_frag."""
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("BSS ") and mac_frag in line:
            skip = True
            continue
        if line.startswith("BSS "):
            skip = False
        if not skip:
            out.append(line)
    return "".join(out)


def test_payload_band_feedback_dry_run(tmp_path):
    """Targeted survey: red band at -42, blue at -75, then signal loss.

    The scan fixture varies by cycle number (strong / weak / target
    removed), so the assertions are deterministic regardless of machine
    speed: the first heard cycle announces RED, two weak cycles confirm
    BLUE, and two silent cycles fire the loss alert.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    loot_dir = tmp_path / "loot"
    ringlog = tmp_path / "ringtones.log"
    ledlog = tmp_path / "led.log"

    fixture = (FIXTURES / "iw-scan-sample.txt").read_text()
    strong = tmp_path / "scan_strong.txt"
    strong.write_text(fixture)
    weak = tmp_path / "scan_weak.txt"
    weak.write_text(fixture.replace("signal: -42.00 dBm",
                                    "signal: -75.00 dBm", 1))
    lost = tmp_path / "scan_lost.txt"
    lost.write_text(_drop_bss(fixture, "90:ca:fa:22:74:de"))

    def stub(name, body):
        p = bin_dir / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(0o755)

    stub("iw", f'''
if [ "$1" = "dev" ] && [ -z "${{2:-}}" ]; then
    printf 'phy#0\\n\\tInterface wlan0\\n\\t\\tifindex 3\\n\\t\\taddr 00:11:22:33:44:55\\n\\t\\ttype managed\\n'
elif [ "${{3:-}}" = "scan" ]; then
    NFILE="{state_dir}/iw.n"
    n=$(cat "$NFILE" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$NFILE"
    if [ "$n" -le 2 ]; then
        cat "{strong}"
    elif [ "$n" -le 4 ]; then
        cat "{weak}"
    else
        cat "{lost}"
    fi
fi
''')
    stub("gpspipe", '''
i=0
while :; do
    i=$((i + 1))
    lat=$(awk -v i="$i" 'BEGIN {printf "%.6f", 38.6 + i * 0.0004}')
    lon=$(awk -v i="$i" 'BEGIN {printf "%.6f", -77.34 + i * 0.0002}')
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf '{"class":"TPV","mode":3,"lat":%s,"lon":%s,"alt":10,"time":"%s","eph":2,"epx":3,"epy":2}\\n' "$lat" "$lon" "$ts"
    sleep 0.15
done
''')
    # 1=mode, 2=target (The First, single BSS -> no sub-picker), 3=threshold,
    # 4=stop-after, then defaults.
    stub("LIST_PICKER", rf'''
NFILE="{state_dir}/lp.n"
n=$(cat "$NFILE" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$NFILE"
case "$n" in
    1) echo "Dwell (indoor)" ;;
    2) echo "The First  (-42 dBm, 1 AP)" ;;
    3) echo "Quick 20/4" ;;
    4) echo "Unlimited" ;;
    *) idx=$#; eval "echo \"\${{idx}}\"" ;;
esac
''')
    stub("TEXT_PICKER", 'echo "band-test"\n')
    stub("NUMBER_PICKER", "echo 20\n")
    stub("CONFIRMATION_DIALOG",
         'case "$1" in\n'
         '    *"Stop now?"*) echo 0 ;;\n'
         '    *"Keep waiting?"*) echo 0 ;;\n'
         '    *) echo 1 ;;\n'
         'esac\n')
    stub("LOG", 'echo "$@"\n')
    stub("RINGTONE", f'echo "$*" >> "{ringlog}"\nexit 0\n')
    stub("VIBRATE", f'echo "$*" >> "{ringlog}"\nexit 0\n')
    stub("LED", f'echo "$*" >> "{ledlog}"\nexit 0\n')
    stub("PROMPT", "exit 0\n")
    stub("ERROR_DIALOG", "exit 0\n")
    stub("MAC_PICKER", "echo 00:11:22:33:44:55\n")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["_PAYLOAD_HOME"] = str(PAYLOAD_DIR)
    env["APSW_SESS_ROOT"] = str(loot_dir)
    env["APSW_CYCLE_GAP"] = "0"
    env["APSW_POLL_S"] = "0.2"  # keep GPS-wait polls fast in tests
    env["APSW_LOST_CYCLES"] = "2"  # env overrides the built-in default
    env["APSW_STOP_PROMPT_S"] = "15"

    r = subprocess.run([BASH, str(PAYLOAD)], capture_output=True, text=True,
                       timeout=90, env=env, cwd=str(tmp_path))
    assert r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}"

    rings = ringlog.read_text() if ringlog.exists() else ""
    assert "APSWRed" in rings, rings       # first heard cycle: red zone
    assert "APSWBlue" in rings, rings      # weak cycles confirm blue zone
    assert "APSWLost" in rings, rings      # silent cycles: loss alert
    out = r.stdout
    assert "RED zone" in out
    assert "BLUE zone" in out
    assert "SIGNAL LOST" in out

    # LED mirrors the bands: cyan while searching, red band + red loss
    # blinks, blue band, and OFF at cleanup.
    leds = ledlog.read_text() if ledlog.exists() else ""
    assert "R 0 G 255 B 255" in leds, leds   # cyan: GPS searching
    assert "R 255 G 0 B 0" in leds, leds     # red band / loss blinks
    assert "R 0 G 0 B 255" in leds, leds     # blue band
    assert "OFF" in leds, leds               # blinks + cleanup

    # Only The First was logged (target filter), during the heard phases.
    csvs = sorted(loot_dir.rglob("session.csv"))
    assert len(csvs) == 1
    df, _ = wigle_csv.parse_file(csvs[0])
    assert set(df["bssid"]) == {"90:CA:FA:22:74:DE"}
    assert len(df) >= 2


# ---------------------------------------------------------------------------
# On-device UI-trap regressions (field report 2026-12-29)
# ---------------------------------------------------------------------------

def test_payload_ui_deadlock_guards():
    """The field trap: a background WAIT_FOR_BUTTON_PRESS listener and an
    uncaptured START_SPINNER id left an unanswerable window open until the
    payload had to be force-killed.  Guard both regressions at source level.
    """
    import re

    text = PAYLOAD.read_text()
    # No line invokes a background button listener or a bare STOP_SPINNER
    # (prose mentions in comments are fine; command positions are not).
    assert re.search(r"(^|\n)\s*\(?\s*WAIT_FOR_BUTTON_PRESS\b", text) is None
    assert re.search(r"(^|\n)\s*\(?\s*STOP_SPINNER\b", text) is None
    assert re.search(r"(^|\n)\s*\(?\s*START_SPINNER\b", text) is None
    # Every blocking wait has an answerable escape hatch.
    assert "Survey running. Stop now?" in text
    assert "No GPS fix yet. Keep waiting?" in text
    assert "Heatmap-ready. Stop here?" in text


def test_payload_no_gps_fix_cancels_cleanly(tmp_path):
    """With no GPS fix at all, the payload must offer the keep-waiting prompt
    and exit cleanly (stop_reason cancelled-no-gps) - the window that trapped
    the field session is gone, and the prompt is always answerable."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    loot_dir = tmp_path / "loot"

    fixture = (FIXTURES / "iw-scan-sample.txt").read_text()
    scan = tmp_path / "scan.txt"
    scan.write_text(fixture)

    def stub(name, body):
        p = bin_dir / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(0o755)

    stub("iw", f'''
if [ "$1" = "dev" ] && [ -z "${{2:-}}" ]; then
    printf 'phy#0\\n\\tInterface wlan0\\n\\t\\tifindex 3\\n\\t\\taddr 00:11:22:33:44:55\\n\\t\\ttype managed\\n'
elif [ "${{3:-}}" = "scan" ]; then
    cat "{scan}"
fi
''')
    # gpspipe that never produces a TPV line.
    stub("gpspipe", "sleep 60\n")
    stub("LIST_PICKER", rf'''
NFILE="{tmp_path}/lp.n"
n=$(cat "$NFILE" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$NFILE"
case "$n" in
    1) echo "Dwell (indoor)" ;;
    2) echo "The First  (-42 dBm, 1 AP)" ;;
    3) echo "Quick 20/4" ;;
    4) echo "Unlimited" ;;
    *) idx=$#; eval "echo \"\${{idx}}\"" ;;
esac
''')
    stub("TEXT_PICKER", 'echo "nogps-session"\n')
    stub("NUMBER_PICKER", "echo 20\n")
    stub("CONFIRMATION_DIALOG",
         'case "$1" in\n'
         '    *"Keep waiting?"*) echo 0 ;;\n'
         '    *) echo 1 ;;\n'
         'esac\n')
    stub("LOG", 'echo "$@"\n')
    for name in ("RINGTONE", "VIBRATE", "LED", "PROMPT", "ERROR_DIALOG"):
        stub(name, "exit 0\n")
    stub("MAC_PICKER", "echo 00:11:22:33:44:55\n")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["_PAYLOAD_HOME"] = str(PAYLOAD_DIR)
    env["APSW_SESS_ROOT"] = str(loot_dir)
    env["APSW_CYCLE_GAP"] = "0"
    env["APSW_POLL_S"] = "0.2"  # keep GPS-wait polls fast in tests
    env["APSW_FIX_WAIT_S"] = "1"
    env["APSW_STOP_PROMPT_S"] = "300"

    r = subprocess.run([BASH, str(PAYLOAD)], capture_output=True, text=True,
                       timeout=60, env=env, cwd=str(tmp_path))
    assert r.returncode == 0, f"rc={r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}"
    assert "Waiting for GPS fix" in r.stdout

    metas = sorted(loot_dir.rglob("meta.json"))
    assert len(metas) == 1
    m = json.loads(metas[0].read_text())
    assert m["stop_reason"] == "cancelled-no-gps"

    csvs = sorted(loot_dir.rglob("session.csv"))
    assert len(csvs) == 1
    df, _ = wigle_csv.parse_file(csvs[0])
    assert len(df) == 0  # nothing written without a fix
