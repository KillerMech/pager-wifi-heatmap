#!/usr/bin/env bash
# Install the ap-survey payload onto a WiFi Pineapple Pager.
#
# Usage: tools/install-payload.sh [pager-ip]   (default 172.16.52.1)
#
# Copies payload/ap-survey/ to /mmc/root/payloads/user/reconnaissance/ap-survey/.
# The payload appears in the Pager UI under Payloads -> reconnaissance.
set -euo pipefail

PAGER="${1:-172.16.52.1}"
SRC="$(cd "$(dirname "$0")/.." && pwd)/payload/ap-survey"
DST="/mmc/root/payloads/user/reconnaissance/ap-survey"

[ -f "$SRC/payload.sh" ] || { echo "error: $SRC/payload.sh not found" >&2; exit 1; }

echo "Installing ap-survey payload to root@$PAGER:$DST ..."
ssh -o ConnectTimeout=5 "root@$PAGER" "mkdir -p '$DST'"
scp -q "$SRC/payload.sh" "$SRC/survey_lib.sh" "root@$PAGER:$DST/"
echo "optional: scp an ap-survey.conf (KEY=VALUE overrides) next to payload.sh"
echo
echo "Installed. On the Pager: Payloads -> reconnaissance -> AP Survey"
echo "First run: verify the on-device checklist in payload/ap-survey/README.md"
