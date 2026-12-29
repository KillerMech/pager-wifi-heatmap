# ap-survey payload (WiFi Pineapple Pager)

Targeted WiFi survey payload: pick an SSID or a single AP, watch its signal
strength live while you survey, and get a ringtone + vibration notification
when enough data has been collected for a good heatmap.  Sessions are written
as Pager-dialect CSV loot that the `heatmap` CLI renders with zero conversion.

## What it does

1. **Pick a mode** — `Track` (walking/driving; spatial dedup gates) or
   `Dwell` (standing still; dense per-spot samples for indoor surveys).
2. **Pick a target** — from a live scan:
   - all APs (no target),
   - any SSID from the top-20 list (then all its radios, or one specific
     BSSID for multi-band APs),
   - SSID search (substring),
   - or type a BSSID manually.
3. **Pick sufficiency thresholds** — Quick (20 samples / 4 spots), Standard
   (40 / 8), Thorough (100 / 16), or custom.  A "spot" is a 20 m grid cell;
   both sample count and spatial spread must be met before the alert fires,
   because a blob needs coverage area, not just volume.
4. **Survey** — each cycle scans every WiFi interface, logs the target's
   signal to the payload log (`tgt -42dBm | s 23/40 spots 5/8 | best -30
   avg -55 | +2`), and appends gated rows to the session CSV.
5. **Signal-band feedback** (targeted surveys) — a distinct ringtone +
   vibration, color-matched LED, and colored log line for each map-color
   band, so you can survey by ear, feel, and glance (walk N/S/E/W from the
   AP and listen / watch the LED):

   | Band | RSSI (default) | Alert | LED | Log color |
   |---|---|---|---|---|
   | RED | ≥ -50 dBm | high fast arpeggio | red | red |
   | ORANGE | -50 … -60 | high descending | orange | red |
   | YELLOW | -60 … -67 | mid ascending | yellow | yellow |
   | GREEN | -67 … -74 | two mid notes up | green | green |
   | BLUE | -74 … -81 | two low notes down | blue | blue |
   | LIGHT-BLUE | -81 … -90 | single low note | cyan | blue |
   | **SIGNAL LOST** | target not heard 3 cycles | **urgent low triple pulse** | 3× red blink → solid red | red `!!` |
   | reacquired | heard again | two-note up chirp | band color | green |

   While waiting for a GPS fix the LED is cyan; when the heatmap-ready alert
   fires it blinks green then stays solid green; on exit the LED goes off.
   A band change must persist for 2 consecutive cycles before alerting
   (debounce against boundary jitter); the summary reports your closest
   approach band.  `APSW_BANDS`, `APSW_LOST_CYCLES`, `APSW_BAND_CONFIRM`
   tune this in `ap-survey.conf`.
6. **Notification** — when samples and spots thresholds are met: ascending
   ringtone with vibration, a green log line, and a yes/no dialog (the
   visual confirmation).  Saying "keep surveying" re-arms the alert at
   doubled thresholds.
7. **Stop** — press **B** any time, answer the alert dialog, or let an
   optional time box (10–60 min) end it.  A summary with the session path
   and a coverage verdict is logged.

Output: `/root/loot/ap-survey/<UTC>_<name>/session.csv` (+ `meta.json`).
The CSV replicates the device's NetRider dialect byte-for-byte, so:

```sh
tools/pull-loot.sh
uv run heatmap render loot -o out/
```

## Install

```sh
tools/install-payload.sh            # default pager IP 172.16.52.1
```

Requirements on the device: `iw`, `gpspipe` (firmware gpsd), awk, coreutils —
all present on fw 2.1.0.  No python3 needed.  The payload checks and reports
anything missing at startup.

Optional config: drop an `ap-survey.conf` (shell KEY=VALUE) next to
`payload.sh` to override tunables: `APSW_TTL_S` (120), `APSW_MOVE_MIN_M` (8),
`APSW_RSSI_STEP` (6), `APSW_CELL_M` (20), `APSW_STALE_FIX_S` (90),
`APSW_FIX_WAIT_S` (120), `APSW_CYCLE_GAP` (1), `APSW_POLL_S` (3),
`APSW_BANDS` (-50 -60 -67 -74 -81 -90), `APSW_LOST_CYCLES` (3),
`APSW_BAND_CONFIRM` (2), `APSW_STOP_PROMPT_S` (300).

## Field notes

- **Turn Recon off** before running the payload; concurrent recon channel
  hopping corrupts scans.
- GPS: Settings → GPS (baud 9600 for LC86L / 115200 for LC86G, device
  `1.1_1-1:1.0`, Restart GPSd).  The payload waits for a fix before the
  survey loop and skips cycles with stale fixes (>90 s).
- Rows without a GPS fix are never written (counted in `meta.json` as
  `nofix_cycles`), so Null-Island points can't pollute the map.
- Track mode re-logs an AP only when it is new, you moved >max(8 m, 2×accuracy),
  the signal improved ≥6 dB, or 120 s elapsed — the same honesty gates the
  renderer applies, enforced at capture time.
- WEP networks: modern `iw` output does not always mark WEP explicitly; such
  APs may be classified `[OPEN]`.  Everything else (WPA2/WPA3/enterprise/
  transition) is derived from RSN/WPA/auth-suite lines.

## On-device verification checklist

The payload is developed off-device (64+16 tests, incl. a full dry run with
stubbed DuckyScript commands).  These need a real Pager to confirm:

1. `tools/install-payload.sh`, then launch **Payloads → reconnaissance →
   AP Survey**.
2. Scanners: `iw dev` lists interfaces; a scan cycle populates the target
   list (compare against Recon's AP count).
3. GPS: `gpspipe -w -x` produces TPV lines (payload's "Waiting for GPS"
   clears within a minute outdoors).
4. **Button stop**: press B mid-survey — the survey must end with a summary.
   (The listener runs `WAIT_FOR_BUTTON_PRESS B` in the background; if the
   firmware delivers button events only to the foreground payload process,
   this is the one thing that needs rework — the time-box option still
   guarantees an exit.)
5. **Notification**: set thresholds to Quick, walk until the alert fires —
   confirm ringtone + vibration + dialog, and that "keep surveying" doubles
   the thresholds.
6. **Band feedback**: with a target selected, walk toward/away from it —
   confirm each band change plays its distinct tone (debounced over 2
   cycles) and logs the colored line; walk out of range and confirm the
   urgent triple-pulse loss alert, then walk back in for the reacquired
   chirp.
7. **Loot**: session CSV renders with `heatmap render` and per-AP views look
   right; `meta.json` is valid JSON.
8. `LOG` color names (red/yellow/green/blue) exist in the current theme
   (worst case: adjust `band_color`/LOG colors in `payload.sh`).  The LED
   wiring uses `LED R <0-255> G <0-255> B <0-255>` / `LED OFF` — the syntax
   used by community payloads in hak5/wifipineapplepager-payloads (verdandi,
   BUTTON_COMBO) — confirm the RGB form on-device; if only the named
   shortcuts (`LED R`, `LED G`) work, `led_set` is the one function to
   adjust.
