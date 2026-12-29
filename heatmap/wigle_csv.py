"""Parsers for WiFi AP survey loot from the Hak5 WiFi Pineapple Pager.

Two dialects are understood:

1. **Pager/NetRider header-row CSV** (primary; confirmed on firmware 2.1.0):

       WigleWifi-1.6,appRelease=2.1.0,model=pineapplepager,...
       MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,...
       4E:D7:4A:21:25:F9,"",[WPA2-802.1X-CCMP128],2026-12-27 21:22:06,157,5785,-96,...

   Line 1 is a magic line (format tag + device metadata), line 2 is the column
   header (column order may vary between versions - we key by name), and the
   remaining lines are one row per AP sighting, positioned at the location
   where the AP was *heard*.  Rows carry ``Type`` = ``WIFI`` or ``BLE``; BLE
   rows share the same columns with ``Channel=0`` and an empty ``Frequency``.
   ``FirstSeen`` is a naive UTC timestamp (``YYYY-MM-DD HH:MM:SS``).  An empty
   SSID means a hidden network.

2. **Classic WigleWifi-1.6 key=value** (fallback, for files produced by other
   tools such as Wigle app exports): ``wifi:t=...,mac=...,ssid=...`` lines,
   optionally followed by a ``WIFI:T:...;S:...;;`` SSID-properties line.

   Privacy note: the classic dialect can carry PSKs (``P:...``) in properties
   lines; this parser deliberately never extracts or stores them.

Normalized schema (one row per WiFi sighting):

    ts      int64            epoch seconds, UTC
    dt      datetime64[ns, UTC]
    bssid   str              uppercase MAC
    ssid    str              "" means hidden
    auth    str              raw AuthMode / flags string
    enc     frozenset[str]   classification flags, any of:
                             open | wep | wpa | wpa2 | wpa3 | enterprise |
                             owe | unknown | ble
    ch      Int64            channel (nullable)
    freq    float64          frequency in MHz (NaN when unknown)
    band    str              "2.4" | "5" | "6" (NaN when unknown)
    rssi    Int64            dBm
    lat     float64
    lon     float64
    alt     float64          meters (NaN ok)
    acc     float64          GPS accuracy in meters (NaN ok)
    net     str              "WIFI" (or "BLE" when include_ble=True)
    src     str              source file path
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

MAGIC_PREFIX = "WigleWifi-"

#: Canonical normalized column order.
COLUMNS = [
    "ts", "dt", "bssid", "ssid", "auth", "enc", "ch", "freq", "band",
    "rssi", "lat", "lon", "alt", "acc", "net", "src",
]

_DTYPES = {
    "ts": "int64",
    "dt": "datetime64[ns, UTC]",
    "bssid": "object",
    "ssid": "object",
    "auth": "object",
    "enc": "object",
    "ch": "Int64",
    "freq": "float64",
    "band": "object",
    "rssi": "Int64",
    "lat": "float64",
    "lon": "float64",
    "alt": "float64",
    "acc": "float64",
    "net": "object",
    "src": "object",
}

_WPA_LEGACY_RE = re.compile(r"\bWPA(?!2|3)")
_ENT_RE = re.compile(r"802\.1X|-ENT\b")
_BLE_RE = re.compile(r"\bLE\b|\bBT\b")


class ParseError(Exception):
    """Raised when a file matches no known dialect or is structurally broken."""


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------

def classify_enc(auth: str) -> frozenset[str]:
    """Derive encryption classification flags from an AuthMode/flags string.

    WPA3/WPA2 transition networks yield both ``wpa3`` and ``wpa2``; enterprise
    networks additionally yield ``enterprise``.  Never stores passphrases.
    """
    s = (auth or "").strip()
    u = s.upper()
    flags: set[str] = set()
    if "WPA3" in u or "SAE" in u:
        flags.add("wpa3")
    if "OWE" in u:
        flags.add("owe")
    if "WPA2" in u:
        flags.add("wpa2")
    if _WPA_LEGACY_RE.search(u):
        flags.add("wpa")
    if "WEP" in u:
        flags.add("wep")
    if _ENT_RE.search(s) or _ENT_RE.search(u):
        flags.add("enterprise")
    if flags:
        return frozenset(flags)
    # No security markers found.
    if not u or "[OPEN]" in u:
        return frozenset({"open"})
    if _BLE_RE.search(u):
        return frozenset({"ble"})
    return frozenset({"unknown"})


def band_from_freq(freq) -> object:
    """Classify a frequency in MHz into "2.4"/"5"/"6", or NaN when unknown."""
    if freq is None:
        return np.nan
    try:
        f = float(freq)
    except (TypeError, ValueError):
        return np.nan
    if math.isnan(f) or f <= 0:
        return np.nan
    if 2400.0 <= f <= 2500.0:
        return "2.4"
    if 4900.0 <= f <= 4990.0 or 5150.0 <= f <= 5895.0:
        return "5"
    if 5925.0 <= f <= 7125.0:
        return "6"
    return np.nan


def band_from_channel(ch) -> object:
    """Conservative channel-only fallback: UNII-ish 1..14 => 2.4 GHz."""
    try:
        c = int(ch)
    except (TypeError, ValueError):
        return np.nan
    return "2.4" if 1 <= c <= 14 else np.nan


def _f(value) -> float:
    """Parse a float field; empty/invalid -> NaN."""
    if value is None:
        return math.nan
    s = str(value).strip()
    if not s:
        return math.nan
    try:
        return float(s)
    except ValueError:
        return math.nan


def _i(value):
    """Parse an int field; empty/invalid -> pd.NA."""
    f = _f(value)
    if math.isnan(f):
        return pd.NA
    return int(round(f))


_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_timestamp(value) -> int | None:
    """Parse a timestamp field to epoch seconds (UTC).

    Handles the Pager's naive ``YYYY-MM-DD HH:MM:SS`` (assumed UTC), ISO-8601
    with optional offset, and bare epoch seconds.  Returns None on failure.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    # Naive Pager format first (fast path).
    for fmt in _TS_FORMATS:
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
    s2 = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        pass
    # Bare epoch seconds only: require a plausible magnitude (>= 9 integer
    # digits, i.e. after ~2001) so short numbers like "2026" are not silently
    # read as 1970 timestamps.
    if re.fullmatch(r"\d{9,}(\.\d+)?", s):
        try:
            return int(float(s))
        except ValueError:
            pass
    return None


# ---------------------------------------------------------------------------
# Dialect detection
# ---------------------------------------------------------------------------

def detect_dialect(text: str) -> str:
    """Return ``"netrider"``, ``"classic"``, or ``"empty"`` for file text.

    Raises :class:`ParseError` for unrecognized content.
    """
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith(MAGIC_PREFIX):
            return "netrider"
        low = line.lower()
        if low.startswith("wifi:"):
            return "classic"
        if low.startswith("mac,"):
            # Header-row CSV without the magic line (other tools, drift).
            return "netrider"
        raise ParseError(f"unrecognized loot dialect (first line: {line[:80]!r})")
    return "empty"


# ---------------------------------------------------------------------------
# Pager/NetRider header-row dialect
# ---------------------------------------------------------------------------

def _col_key(name: str) -> str:
    """Map a header cell to a normalized field name (order-independent)."""
    n = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    if n in ("mac", "bssid", "macaddr", "macaddress"):
        return "bssid"
    if n.startswith("ssid"):
        return "ssid"
    if n.startswith("auth") or n == "flags":
        return "auth"
    if n.startswith("firstseen") or n.startswith("timestamp") or n == "t":
        return "ts"
    if n.startswith("channel") or n == "ch":
        return "ch"
    if n.startswith("frequency") or n == "freq":
        return "freq"
    if n.startswith("rssi") or n.startswith("signal"):
        return "rssi"
    if "lat" in n:
        return "lat"
    if "lon" in n or "long" in n:
        return "lon"
    if n.startswith("alt"):
        return "alt"
    if n.startswith("acc") or n.startswith("epv") or n.startswith("hacc"):
        return "acc"
    if n in ("type", "nettype"):
        return "net"
    return n  # mfgrid, rcos, ... -> ignored


def _parse_magic(line: str) -> dict:
    fields = {}
    for part in line.split(",")[1:]:
        if "=" in part:
            k, _, v = part.partition("=")
            fields[k.strip()] = v.strip()
    return fields


def _parse_netrider(text: str, src: str) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    meta = {"rows_total": 0, "rows_ble": 0, "rows_nofix": 0, "magic": None}
    header: list[str] | None = None
    reader = csv.reader(io.StringIO(text))
    for rec in reader:
        if not rec or all(not c.strip() for c in rec):
            continue
        first = rec[0].strip()
        if header is None:
            if first.startswith(MAGIC_PREFIX):
                # csv.reader split the magic line on commas; rejoin it.
                meta["magic"] = _parse_magic(",".join(rec))
                continue
            header = [_col_key(c) for c in rec]
            continue
        if first.startswith(MAGIC_PREFIX):
            continue  # stray magic line (e.g., from a concatenated file)
        meta["rows_total"] += 1
        row = dict(zip(header, rec))
        bssid = (row.get("bssid") or "").strip().upper()
        if not re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", bssid):
            continue  # malformed MAC; skip silently but counted above
        ts = parse_timestamp(row.get("ts"))
        if ts is None:
            continue
        auth = (row.get("auth") or "").strip()
        net = (row.get("net") or "").strip().upper()
        if not net:
            # No Type column (drift): infer BLE from the AuthMode.
            net = "BLE" if "[LE]" in auth.upper() else "WIFI"
        is_ble = net != "WIFI"
        if is_ble:
            meta["rows_ble"] += 1
        lat = _f(row.get("lat"))
        lon = _f(row.get("lon"))
        if math.isnan(lat) or math.isnan(lon) or (lat == 0.0 and lon == 0.0):
            # NaN or (0, 0) = no GPS fix yet ("Null Island").
            meta["rows_nofix"] += 1
            continue
        freq = _f(row.get("freq"))
        ch = _i(row.get("ch"))
        band = band_from_freq(freq)
        if isinstance(band, float) and math.isnan(band):
            band = band_from_channel(ch)
        rows.append({
            "ts": ts,
            "bssid": bssid,
            "ssid": (row.get("ssid") or "").strip(),
            "auth": auth,
            "enc": classify_enc(auth),
            "ch": ch,
            "freq": freq,
            "band": band,
            "rssi": _i(row.get("rssi")),
            "lat": lat,
            "lon": lon,
            "alt": _f(row.get("alt")),
            "acc": _f(row.get("acc")),
            "net": "BLE" if is_ble else "WIFI",
            "src": src,
        })
    return rows, meta


# ---------------------------------------------------------------------------
# Classic WigleWifi-1.6 key=value dialect
# ---------------------------------------------------------------------------

_CLASSIC_KEY_RE = re.compile(r"(?:^|,)([a-z0-9_]+)=")


def _parse_classic_fields(line: str) -> dict:
    """Split a ``wifi:`` line into key -> raw value using key-order scanning.

    Tolerant of commas inside values (e.g., SSIDs) because field boundaries
    are the next ``,<key>=`` occurrence, not bare commas.
    """
    if line.lower().startswith("wifi:"):
        line = line[5:]
    matches = list(_CLASSIC_KEY_RE.finditer(line))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        vstart = m.end()
        vend = matches[i + 1].start() if i + 1 < len(matches) else len(line)
        out[m.group(1)] = line[vstart:vend]
    return out


def _parse_wifi_props(line: str) -> dict:
    """Parse a ``WIFI:T:...;S:...;;`` properties line (SS only; never P)."""
    out: dict[str, str] = {}
    body = line[5:]
    for part in body.split(";"):
        if ":" in part:
            k, _, v = part.partition(":")
            k = k.strip().upper()
            # Unescape WiGLE escaping: \\ \; \, \:
            v = re.sub(r"\\([\\;,:])", r"\1", v.strip())
            if k in ("T", "S", "H"):
                out[k] = v
    return out


def _parse_classic(text: str, src: str) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    meta = {"rows_total": 0, "rows_ble": 0, "rows_nofix": 0, "magic": None}
    pending: dict | None = None  # props line attaches to the previous wifi row
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # The SSID-properties line is case-sensitively "WIFI:" and must be
        # checked BEFORE the lowercase "wifi:" data-line branch.
        if line.startswith("WIFI:"):
            props = _parse_wifi_props(line)
            if pending is not None and "S" in props:
                # The properties line carries the authoritative SSID.
                pending["ssid"] = props["S"]
                if props.get("H", "").lower() == "true":
                    pending["ssid"] = ""
            continue
        low = line.lower()
        if low.startswith("wifi:"):
            meta["rows_total"] += 1
            fields = _parse_classic_fields(line)
            if pending is not None:
                rows.append(pending)
                pending = None
            bssid = (fields.get("mac") or "").strip().upper()
            if not re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", bssid):
                continue
            ts = parse_timestamp(fields.get("timestamp") or fields.get("t"))
            if ts is None:
                continue
            auth = (fields.get("flags") or fields.get("cap") or "").strip()
            lat = _f(fields.get("lat"))
            lon = _f(fields.get("lon"))
            if math.isnan(lat) or math.isnan(lon) or (lat == 0.0 and lon == 0.0):
                # NaN or (0, 0) = no GPS fix yet ("Null Island").
                meta["rows_nofix"] += 1
                continue
            freq = _f(fields.get("frequency"))
            ch = _i(fields.get("channel"))
            band = band_from_freq(freq)
            if isinstance(band, float) and math.isnan(band):
                band = band_from_channel(ch)
            pending = {
                "ts": ts,
                "bssid": bssid,
                "ssid": (fields.get("ssid") or "").strip(),
                "auth": auth,
                "enc": classify_enc(auth),
                "ch": ch,
                "freq": freq,
                "band": band,
                "rssi": _i(fields.get("rssi")),
                "lat": lat,
                "lon": lon,
                "alt": _f(fields.get("alt")),
                "acc": math.nan,
                "net": "WIFI",
                "src": src,
            }
    if pending is not None:
        rows.append(pending)
    return rows, meta


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _empty_df() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=d) for c, d in _DTYPES.items()})[COLUMNS]


def _finalize(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return _empty_df()
    df = pd.DataFrame(rows, columns=COLUMNS)
    df["ts"] = df["ts"].astype("int64")
    df["dt"] = pd.to_datetime(df["ts"], unit="s", utc=True)
    df["ch"] = df["ch"].astype("Int64")
    df["rssi"] = df["rssi"].astype("Int64")
    df["freq"] = df["freq"].astype("float64")
    df["lat"] = df["lat"].astype("float64")
    df["lon"] = df["lon"].astype("float64")
    df["alt"] = df["alt"].astype("float64")
    df["acc"] = df["acc"].astype("float64")
    return df[COLUMNS]


def parse_file(path: str | Path) -> tuple[pd.DataFrame, dict]:
    """Parse one loot CSV into the normalized schema.

    Returns ``(df, meta)`` where *meta* describes the file (dialect, magic
    fields, row counts including BLE and no-fix rows).  BLE rows are kept in
    the DataFrame (``net == "BLE"``); :func:`load_observations` filters them
    out unless ``include_ble=True``.  No-fix rows are dropped here and counted
    in ``meta["rows_nofix"]``.
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    dialect = detect_dialect(text)
    meta: dict = {
        "src": str(path),
        "name": path.name,
        "dialect": dialect,
        "magic": None,
        "rows_total": 0,
        "rows_ble": 0,
        "rows_nofix": 0,
        "rows": 0,
    }
    if dialect == "empty":
        return _empty_df(), meta
    if dialect == "netrider":
        rows, fmeta = _parse_netrider(text, str(path))
    else:
        rows, fmeta = _parse_classic(text, str(path))
    meta.update(fmeta)
    meta["rows"] = sum(1 for r in rows if r["net"] == "WIFI")
    return _finalize(rows), meta


def expand_paths(paths) -> list[Path]:
    """Expand files, directories, and glob patterns into a sorted file list."""
    import glob as globmod

    files: list[Path] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files.extend(sorted(p.rglob("*.csv")))
        elif any(ch in str(p) for ch in "*?["):
            files.extend(sorted(Path().glob(str(p))))
        elif p.exists():
            files.append(p)
        else:
            raise FileNotFoundError(f"no such file or directory: {p}")
    # Deduplicate while preserving order.
    seen: set[Path] = set()
    uniq: list[Path] = []
    for f in files:
        key = f.resolve()
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return uniq


def load_observations(paths, include_ble: bool = False) -> tuple[pd.DataFrame, list[dict]]:
    """Load and merge loot files into one normalized, time-sorted DataFrame.

    Accepts files, directories (searched recursively for ``*.csv``), and glob
    patterns.  Returns ``(df, metas)``; *metas* carries per-file stats for
    reporting.  Without ``include_ble``, only ``Type=WIFI`` rows are kept.
    """
    files = expand_paths(paths)
    frames: list[pd.DataFrame] = []
    metas: list[dict] = []
    for f in files:
        df, meta = parse_file(f)
        metas.append(meta)
        if not df.empty:
            frames.append(df)
    if not frames:
        return _empty_df(), metas
    df = pd.concat(frames, ignore_index=True)
    if not include_ble:
        df = df[df["net"] == "WIFI"]
    df = df.sort_values("ts", kind="stable").reset_index(drop=True)
    return df, metas
