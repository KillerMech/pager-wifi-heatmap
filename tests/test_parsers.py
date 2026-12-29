"""Tests for the loot CSV parsers (heatmap.wigle_csv)."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from heatmap.wigle_csv import (
    ParseError,
    band_from_freq,
    classify_enc,
    detect_dialect,
    load_observations,
    parse_file,
    parse_timestamp,
)

FIX = Path(__file__).parent / "fixtures"
REAL = FIX / "netrider-20261227.csv"


def _ts(s: str) -> int:
    return int(
        datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def test_parse_timestamp():
    assert parse_timestamp("2026-12-27 21:22:06") == _ts("2026-12-27 21:22:06")
    assert parse_timestamp("1766870526") == 1766870526
    assert parse_timestamp("1766870526.0") == 1766870526
    # Short numbers are not plausible epoch seconds and must not parse.
    assert parse_timestamp("2026") is None
    assert parse_timestamp("12345") is None
    assert parse_timestamp("") is None
    assert parse_timestamp(None) is None


# ---------------------------------------------------------------------------
# Dialect detection
# ---------------------------------------------------------------------------

def test_detect_dialects():
    assert detect_dialect(REAL.read_text()) == "netrider"
    assert detect_dialect((FIX / "classic-sample.csv").read_text()) == "classic"
    assert detect_dialect("") == "empty"
    assert detect_dialect("\n\n   \n") == "empty"
    with pytest.raises(ParseError):
        detect_dialect("this is not loot\n")


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "auth,expected",
    [
        ("[WPA2-802.1X-CCMP128]", {"wpa2", "enterprise"}),
        ("[WPA3-PSK+SAE-CCMP128 WPA2-PSK+SAE-CCMP128]", {"wpa3", "wpa2"}),
        ("[WPA3-SAE-CCMP128]", {"wpa3"}),
        ("[OPEN]", {"open"}),
        ("", {"open"}),
        ("[WPA2-PSK-TKIP+CCMP128 WPA1-PSK-TKIP+CCMP128]", {"wpa2", "wpa"}),
        ("[WEP-Data]", {"wep"}),
        ("Misc [LE]", {"ble"}),
        ("[WPA3-OWE-CCMP128]", {"wpa3", "owe"}),
        ("Gibberish?!", {"unknown"}),
    ],
)
def test_classify_enc(auth, expected):
    assert classify_enc(auth) == frozenset(expected)


@pytest.mark.parametrize(
    "freq,expected",
    [
        (2412, "2.4"),
        (2437, "2.4"),
        (2500, "2.4"),
        (5240, "5"),
        (5500, "5"),
        (5785, "5"),
        (5895, "5"),
        (6215, "6"),
        (7125, "6"),
        (5900, float("nan")),
        (0, float("nan")),
        (float("nan"), float("nan")),
        ("", float("nan")),
        (None, float("nan")),
    ],
)
def test_band_from_freq(freq, expected):
    import math

    result = band_from_freq(freq)
    if isinstance(expected, float) and math.isnan(expected):
        assert isinstance(result, float) and math.isnan(result)
    else:
        assert result == expected


# ---------------------------------------------------------------------------
# Real NetRider fixture (2026-12-27 session, 28 rows)
# ---------------------------------------------------------------------------

def test_parse_real_fixture():
    df, meta = parse_file(REAL)
    assert len(df) == 28
    assert meta["dialect"] == "netrider"
    assert meta["rows_total"] == 28
    assert meta["rows"] == 28
    assert meta["rows_ble"] == 0
    assert meta["rows_nofix"] == 0
    assert meta["magic"]["appRelease"] == "2.1.0"
    assert meta["magic"]["model"] == "pineapplepager"

    # First row matches the pasted source exactly.
    first = df.iloc[0]
    assert first["bssid"] == "4E:D7:4A:21:25:F9"
    assert first["ssid"] == ""
    assert first["ts"] == _ts("2026-12-27 21:22:06")
    assert first["rssi"] == -96
    assert first["ch"] == 157
    assert first["freq"] == 5785
    assert first["band"] == "5"
    assert first["acc"] == pytest.approx(3.0)
    assert first["enc"] == frozenset({"wpa2", "enterprise"})

    # All BSSIDs unique in this session; 5 hidden-SSID rows.
    assert df["bssid"].nunique() == 28
    assert (df["ssid"] == "").sum() == 5

    # Band distribution: 9 x 2.4 GHz, 18 x 5 GHz, 1 x 6 GHz.
    counts = df["band"].value_counts()
    assert counts["2.4"] == 9
    assert counts["5"] == 18
    assert counts["6"] == 1

    # Schema sanity.
    assert list(df.columns)[:6] == ["ts", "dt", "bssid", "ssid", "auth", "enc"]
    assert str(df["dt"].dtype).startswith("datetime64")
    assert str(df["dt"].dt.tz) == "UTC"


def test_load_real_single():
    df, metas = load_observations([REAL])
    assert len(df) == 28
    assert df["ts"].is_monotonic_increasing
    assert (df["net"] == "WIFI").all()


# ---------------------------------------------------------------------------
# Empty / drift / BLE / no-fix fixtures
# ---------------------------------------------------------------------------

def test_empty_fixture():
    df, meta = parse_file(FIX / "netrider-empty.csv")
    assert df.empty
    assert len(df) == 0
    assert meta["rows_total"] == 0
    assert meta["rows"] == 0
    # Schema still present for concatenation.
    assert "bssid" in df.columns and "ts" in df.columns


def test_drift_fixture_column_order_independent():
    df, meta = parse_file(FIX / "netrider-drift.csv")
    assert len(df) == 2
    r0, r1 = df.iloc[0], df.iloc[1]
    # Columns were reordered (Frequency before SSID, lon before lat) and an
    # extra "Notes" column exists; parsing must stay correct.
    assert r0["bssid"] == "AA:AA:AA:AA:AA:AA"
    assert r0["ssid"] == "DriftNet"
    assert r0["freq"] == 2412
    assert r0["band"] == "2.4"
    assert r0["lat"] == pytest.approx(38.63)
    assert r0["lon"] == pytest.approx(-77.29)
    assert r0["rssi"] == -50
    assert r1["ssid"] == ""
    assert r1["enc"] == frozenset({"open"})
    assert r1["band"] == "5"
    assert r1["rssi"] == -88


def test_ble_fixture():
    path = FIX / "netrider-ble.csv"
    df, meta = parse_file(path)
    # parse_file keeps BLE rows (net == "BLE"), counts them in meta.
    assert len(df) == 2
    assert meta["rows_ble"] == 1
    assert meta["rows"] == 1
    ble = df[df["net"] == "BLE"].iloc[0]
    assert ble["enc"] == frozenset({"ble"})
    assert ble["ssid"] == "BleOnly"

    df_wifi, _ = load_observations([path])
    assert len(df_wifi) == 1
    assert (df_wifi["net"] == "WIFI").all()

    df_all, _ = load_observations([path], include_ble=True)
    assert len(df_all) == 2


def test_nofix_fixture():
    df, meta = parse_file(FIX / "netrider-nofix.csv")
    assert meta["rows_nofix"] == 1
    assert meta["rows"] == 1
    assert len(df) == 1
    assert df.iloc[0]["ssid"] == "Good"


def test_null_island_rows_dropped(tmp_path):
    """(0, 0) coordinates mean 'no GPS fix yet' and must be skipped."""
    csv = tmp_path / "nullisland.csv"
    csv.write_text(
        "WigleWifi-1.6,appRelease=2.1.0,model=pineapplepager\n"
        "MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,"
        "CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type\n"
        'AA:BB:CC:DD:EE:FF,"Good",[OPEN],2026-12-27 21:21:50,1,2412,-60,38.638,-77.299,77,10,,,WIFI\n'
        '11:22:33:44:55:66,"NullIsland",[OPEN],2026-12-27 21:21:51,1,2412,-60,0.0,0.0,0,0,,,WIFI\n',
        encoding="utf-8",
    )
    df, meta = parse_file(csv)
    assert meta["rows_nofix"] == 1
    assert len(df) == 1
    assert df.iloc[0]["ssid"] == "Good"


# ---------------------------------------------------------------------------
# Classic WigleWifi-1.6 dialect
# ---------------------------------------------------------------------------

def test_classic_fixture():
    df, meta = parse_file(FIX / "classic-sample.csv")
    assert meta["dialect"] == "classic"
    assert len(df) == 2

    r0 = df.iloc[0]
    # The WIFI: properties line overrides the truncated ssid on the wifi: line.
    assert r0["ssid"] == "FullNet"
    assert r0["bssid"] == "4E:D7:4A:21:25:F9"
    assert r0["ts"] == 1766870526
    assert r0["band"] == "2.4"
    assert r0["enc"] == frozenset({"wpa2"})
    # Passwords must never be extracted or stored.
    assert not any("secret123" in str(v) for v in df.values.ravel())

    r1 = df.iloc[1]
    assert r1["ssid"] == ""  # hidden
    assert r1["enc"] == frozenset({"open"})
    assert r1["band"] == "5"
    assert r1["ts"] == 1766870527


# ---------------------------------------------------------------------------
# Multi-file loading
# ---------------------------------------------------------------------------

def test_load_directory_and_sort():
    df, metas = load_observations([FIX])
    # Directory input picks up every fixture csv.
    assert len(metas) >= 6
    assert len(df) >= 28
    assert df["ts"].is_monotonic_increasing
    # Classic rows (2025-12) sort before the 2026-12 real session.
    assert df.iloc[0]["bssid"] == "4E:D7:4A:21:25:F9"


def test_load_missing_file():
    with pytest.raises(FileNotFoundError):
        load_observations([FIX / "does-not-exist.csv"])
