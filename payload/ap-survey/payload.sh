#!/bin/bash
# Title: AP Survey
# Description: Targeted WiFi AP/SSID survey with live RSSI readout and a
#   notification (ringtone + vibration) when enough data has been collected
#   for a good heatmap.  Writes Pager-dialect CSV loot straight to
#   /root/loot/ap-survey/ - render it with the heatmap CLI.
# Author: KillerMech <support@cashewsec.com>
# Version: 1.1
# Category: reconnaissance

# ap-survey payload: bash + DuckyScript UI, all data work in survey_lib.sh
# (awk only - no python3 dependency on the device).

APSW_HOME="${_PAYLOAD_HOME:-$(cd "$(dirname "$0")" && pwd)}"

# Off-device fallbacks so the payload can be syntax/dry-run tested; on the
# Pager the real LOG/ERROR_DIALOG commands exist and win.
if ! command -v LOG >/dev/null 2>&1; then
    LOG() { echo "$*"; }
fi

# shellcheck source=/dev/null
. "$APSW_HOME/survey_lib.sh" || { LOG red "survey_lib.sh not found"; exit 1; }

# Optional power-user overrides (KEY=VALUE shell format) next to the payload.
if [ -f "$APSW_HOME/ap-survey.conf" ]; then
    # shellcheck source=/dev/null
    . "$APSW_HOME/ap-survey.conf"
fi

# Survey-feedback tunables (ap-survey.conf or environment override these).
: "${APSW_LOST_CYCLES:=3}"     # consecutive silent cycles before "signal lost"
: "${APSW_BAND_CONFIRM:=2}"    # consecutive cycles in a new band before alerting
: "${APSW_STOP_PROMPT_S:=300}" # how often the "stop now?" prompt appears
: "${APSW_POLL_S:=3}"          # pause between GPS polls while waiting for a fix

WORK="/tmp/ap-survey.$$"
mkdir -p "$WORK" || { LOG red "cannot create $WORK"; exit 1; }

CLEANED=0
GPS_PID=""
SESS_DIR=""
CSV=""
STOP_REASON=""
CYCLE=0
HELD=0

die() {
    if command -v ERROR_DIALOG >/dev/null 2>&1; then
        ERROR_DIALOG "$1"
    else
        LOG red "$1"
    fi
    exit 1
}

write_meta() {  # write_meta <stop-reason>
    [ -n "$SESS_DIR" ] || return 0
    cat > "$SESS_DIR/meta.json" <<EOF
{
  "payload": "ap-survey",
  "version": "$APSW_VERSION",
  "session": "${SESS_NAME:-}",
  "mode": "${SMODE:-}",
  "target_kind": "${TKIND:-}",
  "target": "${TVAL:-all}",
  "min_samples": ${MIN_SAMP:-0},
  "min_cells": ${MIN_CELLS:-0},
  "started_utc": "${START_UTC:-}",
  "ended_utc": "$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null)",
  "stop_reason": "$1",
  "cycles": ${CYCLE:-0},
  "rows_written": ${ROWS_TOTAL:-0},
  "nofix_cycles": ${HELD:-0}
}
EOF
}

cleanup() {
    [ "$CLEANED" = 1 ] && return 0
    CLEANED=1
    [ -n "$GPS_PID" ] && kill "$GPS_PID" 2>/dev/null
    command -v LED >/dev/null 2>&1 && LED OFF >/dev/null 2>&1
    write_meta "${STOP_REASON:-interrupted}"
    rm -rf "$WORK" 2>/dev/null
    return 0
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

# NOTE: there is deliberately no background button listener.  A field test
# (2026-12-29) trapped a session in an open UI window: a concurrent
# WAIT_FOR_BUTTON_PRESS competes with foreground dialogs/spinners for the
# single button-input channel, so the open window could not be answered and
# the payload had to be force-killed.  Stopping is done through answerable
# blocking dialogs instead: the periodic "stop now?" prompt, the GPS-wait
# prompt, the sufficiency dialog, and the optional time box.

# --- signal-band feedback (the "signal beacon") -----------------------------
#
# Each map color band gets a distinct ringtone+vibration and a colored log
# line, so a walking surveyor hears where they are relative to the target:
# walking toward it climbs red, away it steps down blue -> light blue, and
# total signal loss (past the coverage edge) gets its own urgent triple-pulse
# alert.  Bands only make sense with a target selected (SSID or BSSID).

band_tone() {  # band index -> RTTTL string
    case "$1" in
        0) echo "APSWRed:d=16,o=6,b=240:16c,16e,16g,16c" ;;      # high, fast, up
        1) echo "APSWOrange:d=16,o=6,b=180:16g,16e,16c" ;;       # high, down
        2) echo "APSWYellow:d=16,o=5,b=180:16c,16e,16g" ;;       # mid, up
        3) echo "APSWGreen:d=8,o=5,b=160:8c,8g" ;;               # mid, two up
        4) echo "APSWBlue:d=8,o=4,b=160:8g,8c" ;;                # low, two down
        5) echo "APSWLightBlue:d=4,o=4,b=120:4g" ;;              # low, single
    esac
}

band_color() {  # band index -> LOG color
    case "$1" in
        0|1) echo "red" ;;
        2)   echo "yellow" ;;
        3)   echo "green" ;;
        *)   echo "blue" ;;
    esac
}

band_name() {
    case "$1" in
        0) echo "RED" ;;
        1) echo "ORANGE" ;;
        2) echo "YELLOW" ;;
        3) echo "GREEN" ;;
        4) echo "BLUE" ;;
        *) echo "LIGHT-BLUE" ;;
    esac
}

play_tone() {  # play_tone RTTTL - ringtone+vibration, never fatal
    command -v RINGTONE >/dev/null 2>&1 || return 0
    RINGTONE vibrate "$1" >/dev/null 2>&1 ||
        VIBRATE "$1" >/dev/null 2>&1 || true
}

# LED feedback (syntax per community payloads in hak5/wifipineapplepager-
# payloads: `LED R <0-255> G <0-255> B <0-255>` and `LED OFF`; e.g. the
# verdandi and BUTTON_COMBO payloads).  Never fatal: if LED is unavailable
# everything else still works.
led_set() {  # led_set R G B
    command -v LED >/dev/null 2>&1 || return 0
    LED R "$1" G "$2" B "$3" >/dev/null 2>&1 || true
}

led_band() {  # band index -> color-matched LED (mirrors the map ramp)
    case "$1" in
        0) led_set 255 0 0 ;;     # red
        1) led_set 255 165 0 ;;   # orange
        2) led_set 255 255 0 ;;   # yellow
        3) led_set 0 255 0 ;;     # green
        4) led_set 0 0 255 ;;     # blue
        5) led_set 0 165 255 ;;   # light blue (cyan)
    esac
}

led_blink() {  # led_blink R G B COUNT - blink, then leave solid
    command -v LED >/dev/null 2>&1 || return 0
    local i=0
    while [ "$i" -lt "$4" ]; do
        LED R "$1" G "$2" B "$3" >/dev/null 2>&1 || true
        sleep 0.15
        LED OFF >/dev/null 2>&1 || true
        sleep 0.15
        i=$((i + 1))
    done
    led_set "$1" "$2" "$3"
}

notify_band() {  # notify_band BAND RSSI
    play_tone "$(band_tone "$1")"
    led_band "$1"
    LOG "$(band_color "$1")" ">> $(band_name "$1") zone: $2 dBm"
}

notify_lost() {  # very distinct: urgent low triple pulse + blinking LED
    play_tone "APSWLost:d=8,o=3,b=120:4c,16p,4c,16p,4c"
    led_blink 255 0 0 3  # blinks, then stays solid red while lost
    LOG red "!! SIGNAL LOST - target not heard for $APSW_LOST_CYCLES cycles - at/past the coverage edge"
}

notify_reacquired() {  # notify_reacquired RSSI
    play_tone "APSWBack:d=16,o=5,b=200:16c,16g"
    LOG green ">> signal reacquired: $1 dBm"
}

# --- bootstrap -------------------------------------------------------------

missing=""
for c in iw gpspipe awk sort head grep wc date tr; do
    command -v "$c" >/dev/null 2>&1 || missing="$missing $c"
done
[ -z "$missing" ] || die "Missing commands:$missing - check firmware and GPS setup"

# GNU date -d lets us age a fix; BSD/busybox date without it fails open.
HAVE_DATE_D=0
if date -u -d "2020-01-01T00:00:00Z" +%s >/dev/null 2>&1; then HAVE_DATE_D=1; fi

IFACES=$(apsw_interfaces)
[ -n "$IFACES" ] || die "No WiFi interfaces found (iw dev is empty)"

# Background GPS reader: gpspipe -w -x stream -> TPV lines in a temp file.
: > "$WORK/gps.jsonl"
gpspipe -w -x >> "$WORK/gps.jsonl" 2>/dev/null &
GPS_PID=$!

do_scan() {
    : > "$WORK/raw_scan.txt"
    local iface
    for iface in $IFACES; do
        iw dev "$iface" scan >> "$WORK/raw_scan.txt" 2>/dev/null
    done
    apsw_parse_scan "$WORK/raw_scan.txt" > "$WORK/scan.tsv"
}

# --- mode ------------------------------------------------------------------

sel=$(LIST_PICKER "AP Survey" "Track (walk/drive)" "Dwell (indoor)" "Cancel" "Track (walk/drive)") || exit 0
case "$sel" in
    "Track (walk/drive)") SMODE=track ;;
    "Dwell (indoor)")     SMODE=dwell ;;
    *)                    exit 0 ;;
esac

# --- target selection ------------------------------------------------------

LOG "Scanning for access points..."
do_scan
NS=$(wc -l < "$WORK/scan.tsv" | tr -d ' ')
if [ "$NS" -eq 0 ]; then
    LOG yellow "No APs heard - retrying once (is Recon running?)"
    sleep 2
    do_scan
    NS=$(wc -l < "$WORK/scan.tsv" | tr -d ' ')
    [ "$NS" -gt 0 ] || die "No WiFi networks found on any interface"
fi
LOG "Heard $NS BSS entries"

# resolve_ssid_selection LABEL -> rc 0 target set, 1 go back, 2 cancel
resolve_ssid_selection() {
    key=$(awk -F'\t' -v L="$1" '$1 == L {print $2; exit}' "$WORK/target_keys.tsv")
    [ -n "$key" ] || return 1
    apsw_bssid_options "$WORK/scan.tsv" "$key" > "$WORK/bssid_opts.txt"
    nb=$(wc -l < "$WORK/bssid_opts.txt" | tr -d ' ')
    if [ "$nb" -le 1 ]; then
        TKIND="ssid"; TVAL="$key"
        return 0
    fi
    PICK_OPTS=("All BSSIDs ($nb)")
    local line
    while IFS= read -r line; do PICK_OPTS+=("$line"); done < "$WORK/bssid_opts.txt"
    PICK_OPTS+=("Back")
    sel=$(LIST_PICKER "One radio or all?" "${PICK_OPTS[@]}" "${PICK_OPTS[0]}") || return 2
    case "$sel" in
        "Back") return 1 ;;
        "All BSSIDs ("*) TKIND="ssid"; TVAL="$key" ;;
        *) b=${sel%% *}
           TKIND="bssid"; TVAL=$(printf '%s' "$b" | tr 'a-z' 'A-Z') ;;
    esac
    return 0
}

TKIND=""
TVAL=""
while :; do
    apsw_target_options "$WORK/scan.tsv" "$WORK/target_keys.tsv" > "$WORK/target_opts.txt"
    PICK_OPTS=("All APs (no target)")
    local_line=""
    while IFS= read -r local_line; do PICK_OPTS+=("$local_line"); done < "$WORK/target_opts.txt"
    PICK_OPTS+=("Search SSID...")
    if command -v MAC_PICKER >/dev/null 2>&1; then
        PICK_OPTS+=("Enter BSSID manually")
    fi
    default="All APs (no target)"
    [ -s "$WORK/target_opts.txt" ] && default=$(head -1 "$WORK/target_opts.txt")
    sel=$(LIST_PICKER "Select target" "${PICK_OPTS[@]}" "$default") || exit 0
    case "$sel" in
        "All APs (no target)")
            TKIND=""; TVAL=""; break ;;
        "Search SSID...")
            q=$(TEXT_PICKER "SSID contains" "") || continue
            [ -n "$q" ] || continue
            qk=$(printf '%s' "$q" | tr -d '"' | tr 'A-Z' 'a-z')
            awk -F'\t' -v Q="$qk" '{ k = tolower($7); if (index(k, Q) > 0) print }' \
                "$WORK/scan.tsv" > "$WORK/scan_filtered.tsv"
            if [ ! -s "$WORK/scan_filtered.tsv" ]; then
                LOG red "No SSID matches '$q'"
                continue
            fi
            apsw_target_options "$WORK/scan_filtered.tsv" "$WORK/target_keys.tsv" > "$WORK/target_opts.txt"
            PICK_OPTS=()
            while IFS= read -r local_line; do PICK_OPTS+=("$local_line"); done < "$WORK/target_opts.txt"
            PICK_OPTS+=("Back")
            sel=$(LIST_PICKER "Matches for '$q'" "${PICK_OPTS[@]}" "${PICK_OPTS[0]}") || exit 0
            [ "$sel" = "Back" ] && continue
            resolve_ssid_selection "$sel"; rc=$?
            [ "$rc" -eq 0 ] && break
            [ "$rc" -eq 2 ] && exit 0
            continue ;;
        "Enter BSSID manually")
            m=$(MAC_PICKER "Enter BSSID" "00:11:22:33:44:55") || continue
            m=$(printf '%s' "$m" | tr -d '[:space:]' | tr 'a-z' 'A-Z')
            if printf '%s' "$m" | grep -Eq '^([0-9A-F]{2}:){5}[0-9A-F]{2}$'; then
                TKIND="bssid"; TVAL="$m"; break
            fi
            LOG red "'$m' is not a MAC address"
            continue ;;
        *)
            resolve_ssid_selection "$sel"; rc=$?
            [ "$rc" -eq 0 ] && break
            [ "$rc" -eq 2 ] && exit 0
            continue ;;
    esac
done

TVAL=$(printf '%s' "$TVAL" | tr -d '"\\')

# --- sufficiency thresholds -------------------------------------------------

sel=$(LIST_PICKER "Heatmap ready at" "Quick 20/4" "Standard 40/8" "Thorough 100/16" "Custom..." "Standard 40/8") || exit 0
case "$sel" in
    "Quick 20/4")     MIN_SAMP=20;  MIN_CELLS=4 ;;
    "Standard 40/8")  MIN_SAMP=40;  MIN_CELLS=8 ;;
    "Thorough 100/16") MIN_SAMP=100; MIN_CELLS=16 ;;
    "Custom...")
        MIN_SAMP=$(NUMBER_PICKER "Samples (obs)" "40") || exit 0
        MIN_CELLS=$(NUMBER_PICKER "Spots (20m cells)" "8") || exit 0
        case "$MIN_SAMP" in ''|*[!0-9]*) die "Not a number: $MIN_SAMP" ;; esac
        case "$MIN_CELLS" in ''|*[!0-9]*) die "Not a number: $MIN_CELLS" ;; esac
        { [ "$MIN_SAMP" -ge 1 ] && [ "$MIN_CELLS" -ge 1 ]; } || die "Thresholds must be >= 1"
        ;;
    *) exit 0 ;;
esac
ORIG_MIN_SAMP=$MIN_SAMP
NEXT_ALERT=$MIN_SAMP

# --- optional time box (guaranteed exit even if buttons misbehave) ---------

sel=$(LIST_PICKER "Stop after" "Unlimited" "10 min" "20 min" "30 min" "60 min" "Unlimited") || exit 0
DEADLINE=""
case "$sel" in
    "10 min") DEADLINE=$(( $(date +%s) + 600 )) ;;
    "20 min") DEADLINE=$(( $(date +%s) + 1200 )) ;;
    "30 min") DEADLINE=$(( $(date +%s) + 1800 )) ;;
    "60 min") DEADLINE=$(( $(date +%s) + 3600 )) ;;
esac

# --- session name + start confirmation --------------------------------------

def_name="survey-$(date -u +%Y%m%d-%H%M)"
SESS_NAME=$(TEXT_PICKER "Session name" "$def_name") || exit 0
SESS_NAME=$(printf '%s' "$SESS_NAME" | tr -cd 'A-Za-z0-9._-')
[ -n "$SESS_NAME" ] || SESS_NAME="$def_name"

resp=$(CONFIRMATION_DIALOG "Start AP survey?") || exit 0
if [ "$resp" != "${DUCKYSCRIPT_USER_CONFIRMED:-1}" ]; then
    exit 0
fi

SESS_ROOT="${APSW_SESS_ROOT:-/root/loot/ap-survey}"
mkdir -p "$SESS_ROOT" || die "Cannot create $SESS_ROOT"
SESS_DIR="$SESS_ROOT/$(date -u +%Y%m%dT%H%M%SZ)_$SESS_NAME"
mkdir -p "$SESS_DIR" || die "Cannot create $SESS_DIR"
CSV="$SESS_DIR/session.csv"
apsw_csv_header "$CSV"
: > "$WORK/state.tsv"
: > "$WORK/rows.tsv"
START_UTC=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
START_EPOCH=$(date +%s)
write_meta "running"

LOG "ap-survey v$APSW_VERSION | mode=$SMODE | target: ${TVAL:-all APs}"
LOG "Alert at ${MIN_SAMP} samples / ${MIN_CELLS} spots. A stop prompt appears every $(( (APSW_STOP_PROMPT_S + 59) / 60 )) min."
if [ -z "$TKIND" ]; then
    LOG yellow "No target: band/loss alerts need an SSID or BSSID target - running without them."
fi

# --- wait for the first GPS fix ---------------------------------------------
#
# No START_SPINNER here on purpose: the firmware spinner prints an id that
# STOP_SPINNER <id> requires to close it, and the field-trapped session was
# stuck behind exactly such a window.  Progress is logged instead; the only
# blocking UI is the periodic "keep waiting?" prompt, which is always
# answerable (B cancels it).
led_set 0 255 255  # cyan: searching for GPS
fixwait_end=$(( $(date +%s) + APSW_FIX_WAIT_S ))
WAIT_N=0
while :; do
    [ -n "$(apsw_gps_read "$WORK/gps.jsonl")" ] && break
    NOW=$(( $(date +%s) ))
    WAIT_N=$((WAIT_N + 1))
    [ $((WAIT_N % 10)) -eq 1 ] &&
        LOG yellow "Waiting for GPS fix ($((NOW - START_EPOCH))s elapsed; cancel prompt in up to ${APSW_FIX_WAIT_S}s)"
    if [ "$NOW" -ge "$fixwait_end" ]; then
        resp=$(CONFIRMATION_DIALOG "No GPS fix yet. Keep waiting?") || resp=0
        if [ "$resp" != "${DUCKYSCRIPT_USER_CONFIRMED:-1}" ]; then
            STOP_REASON="cancelled-no-gps"
            break
        fi
        fixwait_end=$(( NOW + APSW_FIX_WAIT_S ))
    fi
    sleep "$APSW_POLL_S"
done

# --- main survey loop -------------------------------------------------------

LAST_TC=""
FROZEN=0
EMPTY_STREAK=0
EMPTY_WARNED=0
S_SAMPLES=0; S_CELLS=0; S_BEST=0; S_AVG=0
CUR_BAND=-1; PEND_BAND=-1; PEND_N=0; BEST_BAND=9
LOST_STREAK=0; LOST_FLAG=0
LAST_PROMPT=$(date +%s)

while :; do
    # The GPS-wait loop above may have exited via its cancel prompt; never
    # enter the survey loop in that case (it would spin "waiting for GPS"
    # until the next stop prompt).
    [ -n "$STOP_REASON" ] && break
    NOW=$(date +%s)
    if [ -n "$DEADLINE" ] && [ "$NOW" -ge "$DEADLINE" ]; then
        STOP_REASON="time"
        break
    fi
    # Periodic stop prompt: the responsive, documented way to halt a running
    # survey (no background button listener - see the note near the top).
    if [ $((NOW - LAST_PROMPT)) -ge "$APSW_STOP_PROMPT_S" ]; then
        LAST_PROMPT=$NOW
        resp=$(CONFIRMATION_DIALOG "Survey running. Stop now?") || resp=0
        if [ "$resp" != "${DUCKYSCRIPT_USER_CONFIRMED:-1}" ]; then
            STOP_REASON="prompt"
            break
        fi
    fi

    fixline=$(apsw_gps_read "$WORK/gps.jsonl")
    if [ -z "$fixline" ]; then
        HELD=$((HELD + 1))
        LOG yellow "Waiting for GPS fix..."
        sleep "$APSW_POLL_S"
        continue
    fi
    # shellcheck disable=SC2086
    set -- $fixline
    FLAT=$1; FLON=$2; FALT=$3; FACC=$4; FMODE=$5; FISOT=$6

    # Stale-fix gate: a fix older than APSW_STALE_FIX_S would misplace the
    # whole cycle's rows along the track.  Needs GNU date -d; fails open.
    if [ "$HAVE_DATE_D" = 1 ] && [ -n "$FISOT" ]; then
        FE=$(date -u -d "$FISOT" +%s 2>/dev/null) && {
            AGE=$((NOW - FE))
            if [ "$AGE" -ge "$APSW_STALE_FIX_S" ]; then
                HELD=$((HELD + 1))
                LOG yellow "GPS fix is ${AGE}s old - waiting for a fresh one"
                sleep "$APSW_POLL_S"
                continue
            fi
        }
    fi

    # Frozen-stream detection (fail-open: keep going with the last fix).
    TC=$(grep -c '"class":"TPV"' "$WORK/gps.jsonl" 2>/dev/null || echo 0)
    if [ "$TC" = "$LAST_TC" ]; then FROZEN=$((FROZEN + 1)); else FROZEN=0; fi
    LAST_TC=$TC
    if [ "$FROZEN" -ge 4 ]; then
        LOG yellow "GPS stream looks frozen - using last fix"
        FROZEN=0
    fi

    do_scan
    NS=$(wc -l < "$WORK/scan.tsv" | tr -d ' ')
    if [ "$NS" -eq 0 ]; then
        EMPTY_STREAK=$((EMPTY_STREAK + 1))
        if [ "$EMPTY_STREAK" -ge 5 ] && [ "$EMPTY_WARNED" -eq 0 ]; then
            EMPTY_WARNED=1
            LOG red "No APs heard for 5 cycles - is Recon running? interfaces: $IFACES"
        fi
    else
        EMPTY_STREAK=0
    fi

    TS_UTC=$(date -u +"%Y-%m-%d %H:%M:%S")
    stats=$(apsw_cycle "$WORK/state.tsv" "$WORK/rows.tsv" "$WORK/scan.tsv" "$CSV" \
              "$SMODE" "$TKIND" "$TVAL" "$NOW" "$FLAT" "$FLON" "$FALT" "$FACC" \
              "$TS_UTC" "$MIN_SAMP" "$MIN_CELLS")
    if [ -z "$stats" ]; then
        LOG red "cycle failed (awk error?)"
        sleep 2
        continue
    fi
    # shellcheck disable=SC2086
    set -- $stats
    S_SAMPLES=$1; S_CELLS=$2; S_BEST=$3; S_AVG=$4
    S_CYC_N=$5; S_CYC_BEST=$6; S_WRITTEN=$7; S_FLAG=$8
    CYCLE=$((CYCLE + 1))

    if [ "$S_CYC_N" -gt 0 ]; then
        LOG "tgt ${S_CYC_BEST}dBm | s ${S_SAMPLES}/${MIN_SAMP} spots ${S_CELLS}/${MIN_CELLS} | best ${S_BEST} avg ${S_AVG} | +${S_WRITTEN}"
    else
        LOG "no target heard | s ${S_SAMPLES}/${MIN_SAMP} spots ${S_CELLS}/${MIN_CELLS} | best ${S_BEST} avg ${S_AVG}"
    fi

    # Band/loss feedback (targeted surveys only): a distinct ringtone +
    # colored log line per map-color band, a confirm-after-N-cycles debounce
    # so boundary jitter does not machine-gun, and an urgent triple-pulse
    # alert when the target drops out entirely (coverage edge).
    if [ -n "$TKIND" ]; then
        if [ "$S_CYC_N" -gt 0 ]; then
            LOST_STREAK=0
            if [ "$LOST_FLAG" = 1 ]; then
                LOST_FLAG=0
                CUR_BAND=-1; PEND_BAND=-1; PEND_N=0
                notify_reacquired "$S_CYC_BEST"
            fi
            RAW_BAND=$(apsw_band_for "$S_CYC_BEST" $APSW_BANDS)
            [ "$RAW_BAND" -lt "$BEST_BAND" ] && BEST_BAND=$RAW_BAND
            if [ "$CUR_BAND" -lt 0 ]; then
                CUR_BAND=$RAW_BAND
                notify_band "$RAW_BAND" "$S_CYC_BEST"
            elif [ "$RAW_BAND" != "$CUR_BAND" ]; then
                if [ "$RAW_BAND" = "$PEND_BAND" ]; then
                    PEND_N=$((PEND_N + 1))
                else
                    PEND_BAND=$RAW_BAND; PEND_N=1
                fi
                if [ "$PEND_N" -ge "$APSW_BAND_CONFIRM" ]; then
                    CUR_BAND=$RAW_BAND
                    notify_band "$RAW_BAND" "$S_CYC_BEST"
                    PEND_BAND=-1; PEND_N=0
                fi
            else
                PEND_BAND=-1; PEND_N=0
            fi
        else
            LOST_STREAK=$((LOST_STREAK + 1))
            if [ "$LOST_STREAK" -ge "$APSW_LOST_CYCLES" ] && [ "$LOST_FLAG" = 0 ]; then
                LOST_FLAG=1
                notify_lost
            fi
        fi
    fi

    # Sufficiency notification: ringtone + vibration, then ask.  Continuing
    # re-arms the alert at doubled thresholds.
    if [ "$S_FLAG" = "ENOUGH" ] && [ "$S_SAMPLES" -ge "$NEXT_ALERT" ]; then
        LOG green "Enough data for a good heatmap: ${S_SAMPLES} samples, ${S_CELLS} spots, best ${S_BEST} dBm"
        if command -v RINGTONE >/dev/null 2>&1; then
            RINGTONE vibrate "SurveyDone:d=4,o=5,b=160:8c,8e,8g,8c" >/dev/null 2>&1 ||
                VIBRATE "SurveyDone:d=4,o=5,b=160:8c,8e,8g,8c" >/dev/null 2>&1 || true
        fi
        led_blink 0 255 0 3  # green blink, then solid green = area complete
        resp=$(CONFIRMATION_DIALOG "Heatmap-ready. Stop here?") || resp=0
        if [ "$resp" = "${DUCKYSCRIPT_USER_CONFIRMED:-1}" ]; then
            STOP_REASON="enough"
            break
        fi
        MIN_SAMP=$((MIN_SAMP * 2))
        MIN_CELLS=$((MIN_CELLS * 2))
        NEXT_ALERT=$MIN_SAMP
        LOG "Continuing - next alert at ${MIN_SAMP} samples / ${MIN_CELLS} spots"
    fi

    sleep "$APSW_CYCLE_GAP"
done

# --- summary -----------------------------------------------------------------

ROWS_TOTAL=$(wc -l < "$CSV" 2>/dev/null | tr -d ' ')
ROWS_TOTAL=$((ROWS_TOTAL - 2))
[ "$ROWS_TOTAL" -lt 0 ] && ROWS_TOTAL=0
DUR=$(( $(date +%s) - START_EPOCH ))

LOG "----------------------------------------"
LOG "Session: $SESS_DIR"
LOG "rows=$ROWS_TOTAL cycles=$CYCLE nofix=$HELD duration=${DUR}s"
if [ "$S_SAMPLES" -gt 0 ]; then
    LOG "target: ${S_SAMPLES} samples, ${S_CELLS} spots, best ${S_BEST} avg ${S_AVG} dBm"
    [ "$BEST_BAND" -lt 9 ] && LOG "closest approach: $(band_name "$BEST_BAND") zone"
fi
if [ "$S_SAMPLES" -ge "$ORIG_MIN_SAMP" ]; then
    LOG green "Coverage is heatmap-ready. Pull the loot and render:"
    LOG "  tools/pull-loot.sh && uv run heatmap render loot -o out/"
else
    LOG yellow "Thin data (under ${ORIG_MIN_SAMP} samples). A longer pass or dwell survey will render better."
fi

exit 0
