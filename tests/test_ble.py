"""Tests for the BLE device analysis (heatmap.ble) and the ``ble`` CLI."""

from pathlib import Path

import pytest

from heatmap.ble import (DEVICE_COLUMNS, analyze_devices, devices_to_csv,
                         is_locally_administered, oui_of, parse_oui_csv,
                         render_ble_html)
from heatmap.cli import main
from heatmap.wigle_csv import load_observations

FIXTURES = Path(__file__).parent / "fixtures"
BT_FIXTURE = FIXTURES / "netrider-bt-sample.csv"
REAL_LOOT = Path(__file__).parent.parent / "loot" / "wigle"


@pytest.fixture(scope="module")
def ble_df():
    df, _ = load_observations([BT_FIXTURE], include_ble=True)
    return df[df["net"] == "BLE"]


# ---------------------------------------------------------------------------
# Address helpers
# ---------------------------------------------------------------------------

def test_locally_administered_bit():
    # Bit 1 (0x02) of the first octet set => locally administered => the
    # address is privacy-randomized or spoofed, not a burned-in assignment.
    assert is_locally_administered("64:B7:08:03:91:62") is False  # 0x64
    assert is_locally_administered("11:22:33:44:55:66") is False  # 0x11
    assert is_locally_administered("77:2B:D1:24:CA:AD") is True   # 0x77
    assert is_locally_administered("AA:BB:CC:DD:EE:FF") is True   # 0xAA
    assert is_locally_administered("not-a-mac") is False          # tolerant


def test_oui_of():
    assert oui_of("64:b7:08:03:91:62") == "64:B7:08"


# ---------------------------------------------------------------------------
# IEEE OUI registry parsing
# ---------------------------------------------------------------------------

def test_parse_oui_csv():
    text = (
        "Registry,Assignment,Organization Name,Organization Address\n"
        'MA-L,64B708,"Espressif Inc.","No.213, Songshan Rd"\n'
        'MA-L,7C:09:BB,"Some Vendor, LLC.","1 Main St"\n'
        "MA-L,ZZZZZZ,Bad OUI,\n"          # non-hex assignment: skipped
        "MA-L,123456,,                      \n"  # empty org: skipped
        "short,row\n"                     # too few columns: skipped
    )
    db = parse_oui_csv(text)
    assert db == {"64B708": "Espressif Inc.", "7C09BB": "Some Vendor, LLC."}


# ---------------------------------------------------------------------------
# Per-device analysis
# ---------------------------------------------------------------------------

def test_analyze_devices_fixture(ble_df):
    devices = analyze_devices(ble_df)
    assert list(devices.columns) == DEVICE_COLUMNS
    # 6 BLE/BT addresses; the WIFI row and the no-fix row are excluded.
    assert len(devices) == 6
    assert "DD:DD:DD:DD:DD:DD" not in set(devices["mac"])  # WIFI row
    assert "CC:CC:CC:CC:CC:CC" not in set(devices["mac"])  # no-fix row

    # Sorted by n_obs desc, then rssi_max desc.
    assert devices.iloc[0]["mac"] == "64:B7:08:03:91:62"
    assert devices.iloc[1]["mac"] == "77:2B:D1:24:CA:AD"
    assert list(devices["mac"][2:]) == [
        "11:22:33:44:55:66",   # -60
        "AA:BB:CC:DD:EE:FF",   # -63
        "10:38:1F:2F:06:06",   # -84
        "E8:CA:50:11:12:E6",   # -100
    ]

    top = devices.iloc[0]
    assert top["n_obs"] == 3
    assert top["names"] == "AL0010A1GPBV00569K"  # unnamed row adds nothing
    assert top["rssi_min"] == -95 and top["rssi_max"] == -71
    assert top["rssi_mean"] == pytest.approx(-84.7)
    assert top["rssi_last"] == -71               # time-sorted, last heard
    assert top["best_rssi"] == -71
    assert top["best_lat"] == pytest.approx(38.6384543)
    assert top["span_s"] == 60
    assert top["local"] == False                # 0x64: public address
    assert top["btype"] == "LE"
    # 20 m grid: the three fixes (~4.4 m apart) fit inside one cell, while
    # the 77:2B pair (~67 m apart) straddles two.
    assert top["cells"] == 1
    assert devices.iloc[1]["cells"] == 2
    assert devices.iloc[1]["local"] == True     # 0x77: randomized
    # BT Classic vs LE distinction comes from the AuthMode string.
    assert devices.set_index("mac").loc["10:38:1F:2F:06:06", "btype"] == "BT"


def test_analyze_devices_name_families(ble_df):
    devices = analyze_devices(ble_df).set_index("mac")
    # Two addresses advertise "Govee_H70C7_4B19" => family of 2.
    assert devices.loc["11:22:33:44:55:66", "family_n"] == 2
    assert devices.loc["AA:BB:CC:DD:EE:FF", "family_n"] == 2
    # Unique names => no family.
    assert devices.loc["64:B7:08:03:91:62", "family_n"] == 1
    # Unnamed devices carry no family info.
    assert devices.loc["77:2B:D1:24:CA:AD", "family_n"] == 0


def test_analyze_devices_vendor_enrichment(ble_df):
    vendors = {"64B708": "Espressif Inc.", "772BD1": "Should Not Appear"}
    devices = analyze_devices(ble_df, vendors=vendors).set_index("mac")
    # Public address: vendor resolved.
    assert devices.loc["64:B7:08:03:91:62", "vendor"] == "Espressif Inc."
    # Randomized address: OUI is meaningless, vendor suppressed even when
    # the (fake) OUI is in the registry.
    assert devices.loc["77:2B:D1:24:CA:AD", "vendor"] == ""


def test_analyze_devices_empty():
    import pandas as pd
    from heatmap.wigle_csv import _empty_df
    devices = analyze_devices(_empty_df())
    assert devices.empty
    assert list(devices.columns) == DEVICE_COLUMNS


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def test_devices_to_csv(ble_df):
    devices = analyze_devices(ble_df)
    text = devices_to_csv(devices)
    lines = text.strip().splitlines()
    assert lines[0] == ",".join(DEVICE_COLUMNS)
    assert len(lines) == 1 + len(devices)
    assert "2026-12-27 21:14:02" in text        # ISO-ish UTC timestamps
    assert "Govee_H70C7_4B19" in text
    # Round-trips through the csv module.
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == DEVICE_COLUMNS
    assert all(len(r) == len(DEVICE_COLUMNS) for r in rows)


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

def test_render_ble_html(tmp_path, ble_df):
    devices = analyze_devices(ble_df)
    out = tmp_path / "ble-report.html"
    render_ble_html(devices, ble_df, out, title="BLE test", command="heatmap ble ...")
    html = out.read_text()
    assert html.startswith("<!doctype html>")
    assert "64:B7:08:03:91:62" in html
    assert "Govee_H70C7_4B19" in html
    assert "@@" not in html                     # all tokens replaced
    # Payload JSON is embedded and script-safe (no raw "</" sequences).
    assert "const DATA = {" in html
    assert "</script" not in html.split("const DATA = ")[1].split(";\n")[0]


def test_render_ble_html_empty_raises(tmp_path, ble_df):
    with pytest.raises(ValueError):
        render_ble_html(ble_df.iloc[0:0], ble_df, tmp_path / "x.html")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_ble_terminal_only(capsys):
    rc = main(["ble", str(BT_FIXTURE), "--no-vendors"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "BLE analysis: 6 devices" in out
    assert "64:B7:08:03:91:62" in out
    assert "AL0010A1GPBV00569K" in out
    assert "randomized" in out


def test_cli_ble_writes_report(tmp_path, capsys):
    rc = main(["ble", str(BT_FIXTURE), "-o", str(tmp_path), "--no-vendors",
               "--title", "Fixture BLE"])
    assert rc == 0
    assert (tmp_path / "ble-report.html").exists()
    csv_text = (tmp_path / "ble-devices.csv").read_text()
    assert csv_text.startswith("mac,names,vendor,")
    out = capsys.readouterr().out
    assert "wrote" in out and "ble-report.html" in out


def test_cli_ble_min_obs(tmp_path):
    rc = main(["ble", str(BT_FIXTURE), "-o", str(tmp_path), "--no-vendors",
               "--min-obs", "2"])
    assert rc == 0
    lines = (tmp_path / "ble-devices.csv").read_text().strip().splitlines()
    assert len(lines) == 3                      # header + two 2-3-obs devices


def test_cli_ble_no_ble_input(tmp_path, capsys):
    # The WiFi-only fixture parses to zero BLE rows.
    rc = main(["ble", str(FIXTURES / "netrider-20261227.csv"), "--no-vendors"])
    assert rc == 2
    assert "no Bluetooth" in capsys.readouterr().err


@pytest.mark.skipif(not any(REAL_LOOT.glob("wigle-bt-*.csv")),
                    reason="no real BT loot present")
def test_cli_ble_real_loot(tmp_path):
    """Smoke test against the real wigle-bt-*.csv sidecars (offline)."""
    rc = main(["ble", str(REAL_LOOT / "wigle-bt-2026-12-27T171347-0400.csv"),
               "-o", str(tmp_path), "--no-vendors"])
    assert rc == 0
    assert (tmp_path / "ble-report.html").stat().st_size > 5000
    lines = (tmp_path / "ble-devices.csv").read_text().strip().splitlines()
    assert len(lines) == 4                      # 3 devices in that session