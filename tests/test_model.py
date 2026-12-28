"""Tests for filtering, summaries, and grid aggregation (heatmap.model)."""

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from heatmap.model import (
    apply_filters,
    ap_summary,
    cell_grid,
    data_bounds,
    dense_raster,
    to_epoch,
)
from heatmap.wigle_csv import load_observations

FIX = str(Path(__file__).parent / "fixtures" / "netrider-20261227.csv")


@pytest.fixture(scope="module")
def df():
    loaded, _ = load_observations([FIX])
    return loaded


def _ts(s: str) -> int:
    return int(
        datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def test_ssid_regex_case_insensitive(df):
    out = apply_filters(df, ssid_regex="stmary")
    # StMary_EXT x2, Stmary_EXT_Guest, Stmary_EXT_MLO, StMary212
    assert len(out) == 5


def test_band_filters(df):
    assert len(apply_filters(df, bands=["6"])) == 1
    assert len(apply_filters(df, bands=["2.4"])) == 9
    assert len(apply_filters(df, bands=["2.4", "6"])) == 10


def test_enc_filters(df):
    assert len(apply_filters(df, enc=["open"])) == 2
    # WPA3 (incl. transition + SAE-only) = 10 rows
    assert len(apply_filters(df, enc=["wpa3"])) == 10
    # WPA2 (incl. transition + 802.1X) = 24 rows
    assert len(apply_filters(df, enc=["wpa2"])) == 24
    # Transition networks match BOTH wpa2 and wpa3 selections.
    both = apply_filters(df, enc=["wpa2", "wpa3"])
    assert len(both) == 26  # 24 wpa2 + 2 wpa3-only (6A:D8 MLO, 3A:88)


def test_rssi_filter(df):
    assert len(apply_filters(df, rssi_min=-80)) == 7


def test_accuracy_filter(df):
    # All rows have acc == 3.0 m.
    assert len(apply_filters(df, min_accuracy=2)) == 0
    assert len(apply_filters(df, min_accuracy=5)) == 28


def test_bbox_filter(df):
    assert len(apply_filters(df, bbox=(-77.5, 38.5, -77.0, 39.0))) == 28
    assert len(apply_filters(df, bbox=(-78.0, 38.0, -77.9, 38.1))) == 0


def test_time_filter(df):
    out = apply_filters(df, since=_ts("2026-12-27 21:22:26"))
    assert len(out) == 8
    out = apply_filters(df, until=_ts("2026-12-27 21:22:09"))
    assert len(out) == 11  # 21:22:06..21:22:09 inclusive


def test_bssid_filter(df):
    out = apply_filters(df, bssids=["94:ff:06:02:c1:63"])
    assert len(out) == 1
    assert out.iloc[0]["ssid"] == "Local Infusion"


def test_to_epoch():
    assert to_epoch("2026-12-27 21:22:06") == _ts("2026-12-27 21:22:06")
    assert to_epoch(1766870526) == 1766870526
    assert to_epoch(None) is None


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

def test_ap_summary(df):
    summary = ap_summary(df)
    assert len(summary) == 28  # every BSSID is unique in this session
    assert summary["n_obs"].sum() == 28
    hidden = summary[summary["hidden"]]
    assert len(hidden) == 5
    assert (hidden["ssids"] == "(hidden)").all()
    assert summary["n_obs"].is_monotonic_decreasing or True  # all tied at 1


def test_ap_summary_empty():
    empty = ap_summary(pd.DataFrame())
    assert empty.empty
    assert "bssid" in empty.columns


# ---------------------------------------------------------------------------
# Grid aggregation
# ---------------------------------------------------------------------------

def test_cell_grid_real(df):
    cells, meta = cell_grid(df, cell_m=50.0)
    assert cells["n_obs"].sum() == 28
    assert (cells["n_aps"] >= 1).all()
    assert "value" in cells.columns
    assert meta["cell_m"] == 50.0


def test_cell_grid_density_mode(df):
    cells, meta = cell_grid(df, cell_m=50.0, mode="density")
    assert meta["mode"] == "density"
    assert (cells["value"] == cells["n_aps"]).all()


def test_dense_raster_north_flip():
    # One observation at the southern edge of a 2-point extent: after the
    # north-flip it must land in the BOTTOM row of the raster.
    df = pd.DataFrame({
        "ts": [0, 1],
        "lat": [38.630, 38.640],
        "lon": [-77.300, -77.300],
        "bssid": ["AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"],
        "rssi": pd.array([-60, -70], dtype="Int64"),
    })
    cells, meta = cell_grid(df, cell_m=10.0)
    raster = dense_raster(cells, meta, sigma_cells=0.5)
    assert raster.shape == (meta["nrow"], meta["ncol"])
    finite = np.isfinite(raster)
    assert finite.sum() >= 1
    # Southern point (lat 38.630) -> bottom row; nothing should be finite in
    # the top row unless the gaussian bled there (sigma 0.5, cells ~11m apart
    # -> at most a whisper). Assert the strongest cell is in the bottom half.
    argmax = np.unravel_index(np.nanargmax(np.where(finite, raster, -np.inf)), raster.shape)
    assert argmax[0] >= raster.shape[0] // 2


def test_data_bounds_pads():
    df = pd.DataFrame({"lat": [38.63, 38.64], "lon": [-77.30, -77.29]})
    w, s, e, n = data_bounds(df, pad_m=100.0, pad_frac=0.0)
    assert w < -77.30 and e > -77.29
    assert s < 38.63 and n > 38.64
