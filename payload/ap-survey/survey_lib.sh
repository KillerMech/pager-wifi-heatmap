# survey_lib.sh - pure logic for the ap-survey payload.
#
# NO DuckyScript commands and no interactive UI in this file: every function
# is file-in / file-out (or stdout) so it can be unit-tested on a workstation
# (tests/test_payload.py).  All data work happens in awk, which busybox
# provides on the Pager, so the payload does not depend on python3 (whose
# presence on firmware is unverified).  Bash 3.2 compatible.
#
# Sourced by payload.sh (on-device) and by the test-suite (off-device).

APSW_VERSION="1.1.0"

# Tunables; an ap-survey.conf next to the payload may override these before
# sourcing (KEY=VALUE shell format).
: "${APSW_TTL_S:=120}"          # track-mode: re-log a BSSID after this many seconds
: "${APSW_MOVE_MIN_M:=8}"       # track-mode: minimum displacement that counts as "moved"
: "${APSW_RSSI_STEP:=6}"        # track-mode: dBm improvement that re-logs at same spot
: "${APSW_CELL_M:=20}"          # spatial cell size (m) for the sufficiency counter
: "${APSW_STALE_FIX_S:=90}"     # a GPS fix older than this is not trusted
: "${APSW_FIX_WAIT_S:=300}"     # max seconds to wait for the first fix before asking
: "${APSW_CYCLE_GAP:=1}"        # pause between scan cycles, seconds

# ---------------------------------------------------------------------------
# Interface discovery
# ---------------------------------------------------------------------------

# List WiFi interface names (one per line) from `iw dev`.
apsw_interfaces() {
    iw dev 2>/dev/null | awk '$1 == "Interface" {print $2}'
}

# ---------------------------------------------------------------------------
# `iw scan` output parsing
# ---------------------------------------------------------------------------

# apsw_parse_scan RAW_SCAN_FILE
#
# Parse concatenated `iw dev <iface> scan` output into TSV rows:
#   bssid \t ssid \t auth \t ch \t freq \t rssi \t ssid_key
#
# ssid_key is the SSID sanitized for matching and picker labels (double
# quotes removed); ssid keeps the raw value for the CSV.  BSS entries
# without a signal level are skipped; duplicate (bssid, freq) entries are
# collapsed.  Auth strings mimic the NetRider dialect so the renderer's
# classify_enc() sees the same markers:
#   [WPA3-SAE] / [WPA2-PSK-CCMP] / [WPA2-802.1X-CCMP] / [WPA2-PSK-CCMP WPA]
#   / [WPA] / [WEP] / [OPEN]
apsw_parse_scan() {
    awk '
    function flushb(  a) {
        if (mac == "" || !have_sig) return
        key = mac "|" freq
        if (seen[key]++) return
        a = "[OPEN]"
        if (sae)        a = "[WPA3-SAE" (ent ? "-802.1X" : "") "]"
        else if (rsn)   a = "[WPA2" (ent ? "-802.1X" : "-PSK") "-CCMP" (wpa ? " WPA" : "") "]"
        else if (wpa)   a = "[WPA" (ent ? "-802.1X" : "") "]"
        else if (wep)   a = "[WEP]"
        s = ssid
        gsub(/\t/, " ", s); gsub(/\r/, "", s)
        k = s; gsub(/"/, "", k)
        c = ch
        if (c == 0 && freq >= 2400 && freq <= 2500) c = int((freq - 2407) / 5)
        printf "%s\t%s\t%s\t%d\t%d\t%d\t%s\n", mac, s, a, c, freq, sig, k
    }
    BEGIN { mac = ""; ssid = ""; freq = 0; ch = 0; sig = 0; have_sig = 0
            rsn = 0; wpa = 0; sae = 0; wep = 0; ent = 0 }
    /BSS .*\(on/ {
        flushb()
        mac = ""; ssid = ""; freq = 0; ch = 0; sig = 0; have_sig = 0
        rsn = 0; wpa = 0; sae = 0; wep = 0; ent = 0
        s = $0
        sub(/^.*BSS /, "", s); sub(/\(on.*$/, "", s)
        gsub(/[ \t]/, "", s)
        mac = toupper(s)
        if (index($0, "WEP") > 0) wep = 1
        if (index($0, "802.1X") > 0) ent = 1
    }
    /signal:/    { if (mac != "") { sig = int($2 + 0); have_sig = 1 } }
    /frequency:/ { if (mac != "") {
                       freq = int($2 + 0)
                       ch = 0
                       if (index($0, "channel") > 0) { t = $0
                           sub(/^.*channel /, "", t); ch = int(t + 0) }
                   } }
    /^[ \t]*SSID:/ { if (mac != "") {
                       ssid = $0
                       sub(/^[ \t]*SSID:/, "", ssid)
                       sub(/^[ ]/, "", ssid)
                   } }
    /RSN:/ { if (mac != "") rsn = 1 }
    /WPA:/ { if (mac != "") wpa = 1 }
    /SAE/  { if (mac != "") sae = 1 }
    /WEP/  { if (mac != "") wep = 1 }
    /802\.1X/ { if (mac != "") ent = 1 }
    END { flushb() }
    ' "$1"
}

# ---------------------------------------------------------------------------
# GPS (gpspipe) reading
# ---------------------------------------------------------------------------

# apsw_gps_read GPS_JSONL_FILE
#
# Read the most recent valid TPV line from a `gpspipe -w -x` stream file and
# print:  lat lon alt acc mode fixtime
# where fixtime is the raw ISO-8601 "time" field (empty if absent).
# Prints nothing when the stream holds no usable fix yet (no TPV, mode < 1,
# or Null-Island 0/0 coordinates).
apsw_gps_read() {
    awk '
    function num(s, k,   i, t, p, q, c) {
        t = "\"" k "\":"
        i = index(s, t)
        if (!i) return ""
        p = i + length(t); q = p
        while (q <= length(s)) {
            c = substr(s, q, 1)
            if (c == "," || c == "}" || c == "\"") break
            q++
        }
        return substr(s, p, q - p)
    }
    function str(s, k,   i, t, p, q) {
        t = "\"" k "\":\""
        i = index(s, t)
        if (!i) return ""
        p = i + length(t)
        q = index(substr(s, p), "\"")
        if (q == 0) return ""
        return substr(s, p, q - 1)
    }
    index($0, "\"class\":\"TPV\"") > 0 {
        m = num($0, "mode");  if (m == "") next
        la = num($0, "lat");  lo = num($0, "lon")
        if (la == "" || lo == "") next
        if (la + 0 == 0 && lo + 0 == 0) next
        if (m + 0 < 1) next
        lat = la; lon = lo; alt = num($0, "alt"); mode = m + 0
        tm = str($0, "time")
        acc = num($0, "eph"); if (acc == "") acc = "0"
        e = num($0, "epx"); if (e != "" && e + 0 > acc + 0) acc = e
        e = num($0, "epy"); if (e != "" && e + 0 > acc + 0) acc = e
        if (alt == "") alt = "0"
    }
    END { if (lat != "") printf "%s %s %s %s %d %s\n", lat, lon, alt, acc, mode, tm }
    ' "$1" 2>/dev/null
}

# ---------------------------------------------------------------------------
# CSV writer (Pager/NetRider dialect, byte-compatible with heatmap parser)
# ---------------------------------------------------------------------------

# apsw_csv_header OUT_FILE - write the two-line header (magic + columns)
# matching the device's own NetRider loot so `heatmap render` ingests
# session files unmodified.
apsw_csv_header() {
    cat > "$1" <<'EOF'
WigleWifi-1.6,appRelease=1.0.0-ap-survey,model=pineapplepager,release=2.1.0,device=pineapplepager,display=na,board=na,brand=Hak5,star=Sol,body=3,subBody=0
MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type
EOF
}

# ---------------------------------------------------------------------------
# Per-cycle state machine (dedup gates + sufficiency counting)
# ---------------------------------------------------------------------------

# apsw_cycle STATE_F ROWS_F SCAN_F CSV_F MODE TKIND TVAL NOW FLAT FLON
#           FALT FACC TSUTC MINSAMP MINCELLS
#
# One survey cycle.  STATE_F  = per-BSSID last-seen state (ts rssi lat lon),
# rewritten in place.  ROWS_F = every accepted target row so far (ts rssi
# lat lon), appended - the source for session stats.  SCAN_F = parsed scan
# TSV (see apsw_parse_scan).  CSV_F = session CSV, rows appended.
#
# MODE: "track" applies the honesty gates (log a BSSID again only when it is
# new, we moved > max(MOVE_MIN, 2*acc) from where it was last logged, the
# signal improved by >= RSSI_STEP dB, or the TTL elapsed).  "dwell" accepts
# every target observation each cycle (dense per-spot samples for indoor
# surveys; the renderer averages cells anyway).
#
# TKIND/TVAL: target filter - "" = all APs, "bssid" = exact MAC,
# "ssid" = case-insensitive substring of the sanitized SSID.
#
# Prints one stats line on stdout:
#   samples cells best avg cyc_n cyc_best written flag
# flag is "ENOUGH" when samples >= MINSAMP and distinct CELL_M cells >=
# MINCELLS, else "OK".
apsw_cycle() {
    awk -v STATEF="$1" -v ROWSF="$2" -v SCANF="$3" -v CSVF="$4" \
        -v MODE="$5" -v TKIND="$6" -v TVAL="$7" -v NOWE="$8" \
        -v FLAT="$9" -v FLON="${10}" -v FALT="${11}" -v FACC="${12}" \
        -v TSUTC="${13}" -v MINSAMP="${14}" -v MINCELLS="${15}" \
        -v TTLS="$APSW_TTL_S" -v MOVEMIN="$APSW_MOVE_MIN_M" \
        -v RSSISTEP="$APSW_RSSI_STEP" -v CELLM="$APSW_CELL_M" '
    function cellkey(la, lo,   cl) {
        cl = cos(la * 0.0174532925199433)
        return int(la * 110574 / CELLM) "_" int(lo * 111320 * cl / CELLM)
    }
    BEGIN {
        TVL = tolower(TVAL)
        while ((getline line < STATEF) > 0) {
            n = split(line, f, "\t")
            if (n >= 5) {
                st_ts[f[1]] = f[2] + 0; st_rssi[f[1]] = f[3] + 0
                st_lat[f[1]] = f[4] + 0; st_lon[f[1]] = f[5] + 0
            }
        }
        close(STATEF)
        samples = 0; rsum = 0; best = -999; ncells = 0
        while ((getline line < ROWSF) > 0) {
            n = split(line, f, "\t")
            if (n < 4) continue
            samples++
            rsum += f[2] + 0
            if (f[2] + 0 > best) best = f[2] + 0
            ck = cellkey(f[3] + 0, f[4] + 0)
            if (!(ck in cellseen)) { cellseen[ck] = 1; ncells++ }
        }
        close(ROWSF)
        cyc_n = 0; cyc_best = -999; written = 0
        while ((getline line < SCANF) > 0) {
            n = split(line, f, "\t")
            if (n < 7) continue
            b = f[1]; rssi = f[6] + 0
            if (TKIND == "bssid" && b != TVAL) continue
            if (TKIND == "ssid") {
                if (TVL == "" || index(tolower(f[7]), TVL) == 0) continue
            }
            accept = 0
            if (MODE == "dwell") accept = 1
            else if (!(b in st_ts)) accept = 1
            else {
                dx = (FLON - st_lon[b]) * 111320 * cos(FLAT * 0.0174532925199433)
                dy = (FLAT - st_lat[b]) * 110574
                d = sqrt(dx * dx + dy * dy)
                gate = FACC * 2
                if (gate < MOVEMIN) gate = MOVEMIN
                if (d > gate) accept = 1
                else if (rssi >= st_rssi[b] + RSSISTEP) accept = 1
                else if (NOWE - st_ts[b] >= TTLS) accept = 1
            }
            if (!accept) continue
            st_ts[b] = NOWE; st_rssi[b] = rssi
            st_lat[b] = FLAT; st_lon[b] = FLON
            samples++; rsum += rssi
            if (rssi > best) best = rssi
            ck = cellkey(FLAT, FLON)
            if (!(ck in cellseen)) { cellseen[ck] = 1; ncells++ }
            cyc_n++; written++
            if (rssi > cyc_best) cyc_best = rssi
            q = f[2]; gsub(/"/, "\"\"", q)
            printf "%s,\"%s\",%s,%s,%d,%d,%d,%.9f,%.9f,%.3f,%.1f,,,WIFI\n", \
                b, q, f[3], TSUTC, f[4], f[5], rssi, FLAT, FLON, FALT, FACC >> CSVF
            printf "%d\t%d\t%.9f\t%.9f\n", NOWE, rssi, FLAT, FLON >> ROWSF
        }
        close(SCANF)
        for (b in st_ts)
            printf "%s\t%d\t%d\t%.9f\t%.9f\n", \
                b, st_ts[b], st_rssi[b], st_lat[b], st_lon[b] > STATEF
        close(STATEF)
        flag = "OK"
        if (samples >= MINSAMP && ncells >= MINCELLS) flag = "ENOUGH"
        if (samples == 0) best = 0
        printf "%d %d %d %.1f %d %d %d %s\n", \
            samples, ncells, best, (samples ? rsum / samples : 0), \
            cyc_n, (cyc_n ? cyc_best : 0), written, flag
    }
    '
}

# ---------------------------------------------------------------------------
# Target-picker option builders
# ---------------------------------------------------------------------------

# apsw_target_options SCAN_TSV KEYS_F
#
# Build the top-20 SSID options (by best RSSI) for the target LIST_PICKER.
# Prints one option label per line to stdout and writes the label -> ssid_key
# mapping (label \t key, one per line) to KEYS_F so the selection can be
# resolved back to an exact SSID without parsing the label.
apsw_target_options() {
    : > "$2"
    awk -F'\t' '$7 != "" {
            k = $7
            if (!(k in b) || $6 + 0 > b[k]) b[k] = $6 + 0
            c[k]++
         }
         END { for (k in b) printf "%d\t%s\t%d\n", b[k], k, c[k] }' "$1" \
    | sort -t"$(printf '\t')" -k1,1nr | head -20 \
    | awk -F'\t' -v KF="$2" '{
            lbl = $2 "  (" $1 " dBm, " $3 " AP" ($3 == 1 ? "" : "s") ")"
            print lbl "\t" $2 > KF
            print lbl
          }'
}

# apsw_bssid_options SCAN_TSV SSID_KEY
#
# Build per-BSSID options for one (already selected) SSID: the MAC is the
# first token of each label, so the selection maps back unambiguously.
apsw_bssid_options() {
    awk -F'\t' -v K="$2" '$7 == K {
            if (!(($1 in b) && b[$1] >= $6 + 0)) { b[$1] = $6 + 0; ch[$1] = $4 }
         }
         END { for (m in b) printf "%s  (%d dBm, ch %s)\n", m, b[m], ch[m] }' "$1" \
    | sort -t'(' -k2,2nr
}

# ---------------------------------------------------------------------------
# RSSI band feedback (the "signal beacon" for walking surveys)
# ---------------------------------------------------------------------------

#: Band thresholds in dBm, strongest first: band 0 (red) is >= first
#: threshold, band 1 (orange) below it, ..., band 5 (light blue) is the
#: weakest band.  Heard-but-fainter-than-the-last-threshold stays band 5;
#: signal *loss* is "target not heard at all", not a band.
: "${APSW_BANDS:=-50 -60 -67 -74 -81 -90}"

# apsw_band_for RSSI [THRESHOLDS...]
#
# Map an RSSI to a band index 0-5 (0 = strongest/red ... 5 = weakest/
# light-blue).  THRESHOLDS is a descending space-separated list of dBm
# values (default $APSW_BANDS).  Pure function - unit-testable.
apsw_band_for() {
    local r=$1 t band=0
    for t in ${@:2}; do
        if [ "$r" -lt "$t" ]; then
            band=$((band + 1))
        else
            break
        fi
    done
    [ "$band" -gt 5 ] && band=5
    echo "$band"
}
