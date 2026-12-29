"""Tests for the HTML/PNG renderers and the CLI."""

import json
import re
from pathlib import Path

import pytest
from PIL import Image

from heatmap.cli import main
from heatmap.render_html import render_html
from heatmap.render_png import render_png
from heatmap.wigle_csv import load_observations

FIXTURES = Path(__file__).parent / "fixtures"
REAL = FIXTURES / "netrider-20261227.csv"
CLASSIC = FIXTURES / "classic-sample.csv"


@pytest.fixture(scope="module")
def df():
    loaded, _ = load_observations([REAL])
    return loaded


# ---------------------------------------------------------------------------
# PNG renderer (offline: no basemap, no network)
# ---------------------------------------------------------------------------

def test_render_png_offline(tmp_path, df):
    out = tmp_path / "map.png"
    stats = render_png(df, out, basemap=False, width=600, dpi=100)
    assert out.exists()
    assert out.stat().st_size > 3000
    with Image.open(out) as im:
        assert im.size[0] == 600
        assert im.size[1] > 100
    assert stats["basemap"] if "basemap" in stats else True
    assert stats["tiles"] == 0


def test_render_png_density_mode(tmp_path, df):
    out = tmp_path / "map-density.png"
    render_png(df, out, basemap=False, mode="density", width=600, dpi=100)
    assert out.exists() and out.stat().st_size > 3000


def test_render_png_empty_raises(tmp_path, df):
    with pytest.raises(ValueError):
        render_png(df.iloc[0:0], tmp_path / "nope.png", basemap=False)


def test_track_segments_split_on_jumps():
    """Tracks split at impossible jumps and at source-file boundaries."""
    import pandas as pd

    from heatmap.render_png import _track_segments

    base_ts = 1_700_000_000
    # Five fixes ~20 m apart, a ~500 m teleport, then three more fixes.
    coords = [(0.0, 0.0), (0.00018, 0.0), (0.00036, 0.0), (0.00054, 0.0),
              (0.00072, 0.0), (0.00522, 0.0), (0.00090, 0.0), (0.00108, 0.0),
              (0.00126, 0.0)]
    rows = [{"ts": base_ts + i, "lat": lat, "lon": lon, "src": "a.csv"}
            for i, (lat, lon) in enumerate(coords)]
    # A second source with two fixes close together stays its own segment.
    rows += [{"ts": base_ts + 100, "lat": 0.02, "lon": 0.02, "src": "b.csv"},
             {"ts": base_ts + 101, "lat": 0.0201, "lon": 0.02, "src": "b.csv"}]
    segs = _track_segments(pd.DataFrame(rows))
    lengths = sorted(len(s) for s in segs)
    assert lengths == [2, 3, 5]


def test_track_segments_split_on_jitter():
    """Stationary GPS wobble is not travel: implausible speeds split too."""
    import pandas as pd

    from heatmap.render_png import _track_segments

    base_ts = 1_700_000_000
    # A parked pager: +-20 m wobble one second apart = 40 m/s, faster than
    # any vehicle.  Every link is implausible, so no segment survives.
    wobble = 20.0 / 110_574.0
    rows = [{"ts": base_ts + i, "lat": wobble if i % 2 else -wobble, "lon": 0.0,
             "src": "a.csv"} for i in range(10)]
    assert _track_segments(pd.DataFrame(rows)) == []

    # A walker at 1.5 m/s stays one connected segment.
    walk = [{"ts": base_ts + i, "lat": i * (1.5 / 110_574.0), "lon": 0.0,
             "src": "a.csv"} for i in range(10)]
    assert [len(s) for s in _track_segments(pd.DataFrame(walk))] == [10]

    # Slow wobble: +-20 m every 5 s is only 8 m/s (under the speed gate),
    # but the 20 s net displacement is ~zero against a 200 m path, so the
    # stay-point gate drops it.
    slow = [{"ts": base_ts + i * 5,
             "lat": (20.0 if i % 2 else -20.0) / 110_574.0, "lon": 0.0,
             "src": "a.csv"} for i in range(9)]
    assert _track_segments(pd.DataFrame(slow)) == []

    # Driving in a straight line at 12 m/s: net == path, nothing is wobble.
    drive = [{"ts": base_ts + i, "lat": i * (12.0 / 110_574.0), "lon": 0.0,
              "src": "a.csv"} for i in range(30)]
    assert [len(s) for s in _track_segments(pd.DataFrame(drive))] == [30]

    # A same-second GPS burst (several scans logged in one second) collapses
    # to one centroid instead of scribbling its intra-burst wobble.
    burst = [{"ts": base_ts, "lat": (50.0 if i % 2 else -50.0) / 110_574.0,
              "lon": 0.0, "src": "a.csv"} for i in range(8)]
    burst += [{"ts": base_ts + 1, "lat": 5.0 / 110_574.0, "lon": 0.0,
               "src": "a.csv"}]
    assert [len(s) for s in _track_segments(pd.DataFrame(burst))] == [2]


def test_render_png_wide_extent_coarsens_cells(tmp_path, df):
    """A planet-scale bbox must not allocate a gigantic heat raster."""
    import pandas as pd

    # Copy the session ~30 deg away in both axes -> ~30 deg x ~30 deg bbox.
    wide = pd.concat(
        [df, df.assign(lat=df["lat"] + 30.0, lon=df["lon"] + 30.0)],
        ignore_index=True,
    )
    out = tmp_path / "map-wide.png"
    stats = render_png(wide, out, basemap=False, width=600, dpi=100)
    assert out.exists()
    # The guard must have coarsened cells far beyond the 4-25 m default.
    assert stats["cell_m"] > 25.0


# ---------------------------------------------------------------------------
# HTML renderer
# ---------------------------------------------------------------------------

def _extract_data(html: str) -> dict:
    m = re.search(r"^const DATA = (.+);$", html, re.MULTILINE)
    assert m, "embedded DATA payload not found"
    return json.loads(m.group(1))


def test_render_html_payload(tmp_path, df):
    out = tmp_path / "map.html"
    metas = [{"src": str(REAL), "rows": 28, "rows_ble": 0, "rows_nofix": 0,
              "dialect": "netrider"}]
    render_html(df, out, metas=metas, title="Unit Test Map", command="heatmap render ...")
    html = out.read_text(encoding="utf-8")
    assert out.exists()

    data = _extract_data(html)
    assert data["meta"]["title"] == "Unit Test Map"
    assert data["meta"]["n_obs"] == 28
    assert len(data["obs"]) == 28
    assert "StMary212" in data["ssids"]
    assert "94:FF:06:02:C1:63" in data["bssids"]
    assert "[WPA2-802.1X-CCMP128]" in data["auths"]

    # Observation row layout: 14 fields, sane values.
    row = data["obs"][0]
    assert len(row) == 14
    ts, bi, si, ai, rssi, ch, freq, lat, lon, alt, acc, band, enc, src = row
    assert data["bssids"][bi] == "4E:D7:4A:21:25:F9"
    assert data["ssids"][si] == ""
    assert rssi == -96
    assert ch == 157 and freq == 5785
    assert 38.0 < lat < 39.0 and -78.0 < lon < -77.0
    assert band == 1  # "5" GHz
    assert enc & 8  # wpa2 bit set (802.1X enterprise too)
    assert src == 0  # single source file

    # UI scaffolding present.
    for needle in ("leaflet", "drawField", "Download PNG", "Unit Test Map",
                   "Signal strength", "AP density"):
        assert needle in html


def test_render_html_never_leaks_passwords(tmp_path):
    # The classic dialect fixture carries P:secret123;; the parser drops it,
    # so it must not appear anywhere in the rendered HTML.
    cdf, _ = load_observations([CLASSIC])
    out = tmp_path / "map.html"
    render_html(cdf, out, title="Classic")
    html = out.read_text(encoding="utf-8")
    assert "secret123" not in html


def test_render_html_empty_raises(tmp_path, df):
    with pytest.raises(ValueError):
        render_html(df.iloc[0:0], tmp_path / "nope.html")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_inspect(capsys):
    rc = main(["inspect", str(REAL)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "TOTAL" in out
    assert "28" in out
    assert "StMary" in out  # top-AP listing


def test_cli_render_both(tmp_path, capsys):
    rc = main(["render", str(REAL), "-o", str(tmp_path), "--no-basemap",
               "--width", "600", "--title", "CLI Test"])
    capsys.readouterr()
    assert rc == 0
    assert (tmp_path / "map.html").exists()
    assert (tmp_path / "map.png").exists()
    assert (tmp_path / "stats.txt").exists()


def test_cli_render_filters(tmp_path, capsys):
    rc = main(["render", str(REAL), "-o", str(tmp_path), "--png-only",
               "--no-basemap", "--width", "600",
               "--band", "6", "--enc", "wpa3", "--ssid-regex", ".*"])
    capsys.readouterr()
    assert rc == 0  # 3A:88 hidden WPA3-SAE row survives all three filters

    rc = main(["render", str(REAL), "-o", str(tmp_path), "--png-only",
               "--no-basemap", "--band", "2.4", "--enc", "open"])
    capsys.readouterr()
    assert rc == 2  # no 2.4 GHz open networks in this session


def test_cli_render_missing_input(tmp_path, capsys):
    rc = main(["render", str(tmp_path / "nope.csv"), "-o", str(tmp_path)])
    capsys.readouterr()
    assert rc == 2


def test_cli_merge(tmp_path, capsys):
    merged = tmp_path / "merged.csv"
    rc = main(["merge", str(REAL), str(FIXTURES / "netrider-drift.csv"),
               "-o", str(merged)])
    capsys.readouterr()
    assert rc == 0
    text = merged.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    # Exactly one magic line and one header line.
    assert sum(ln.startswith("WigleWifi-") for ln in lines) == 1
    assert sum(ln.startswith("MAC,") for ln in lines) == 1
    df, _ = load_observations([merged])
    assert len(df) == 30  # 28 real + 2 drift
