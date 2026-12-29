#!/usr/bin/env bash
# Pull wardriving loot from a WiFi Pineapple Pager into ./loot/.
#
# Usage:
#   tools/pull-loot.sh                  # default pager IP 172.16.52.1 -> ./loot/
#   tools/pull-loot.sh 172.16.52.1 mydata
#
# The Pager always uses 172.16.52.1 over its USB-C / management network.
# SSH user is root with the password you set during first-time setup.
# Pulls every loot source found: NetRider's directory (lowercase "wigle"),
# the built-in Recon Wigle Mode directory (capital "Wigle"), and sessions
# from the custom ap-survey payload.
set -euo pipefail

PAGER="${1:-172.16.52.1}"
DEST="${2:-loot}"

mkdir -p "$DEST"

pulled=0
for dir in /mmc/root/loot/wigle /mmc/root/loot/Wigle /mmc/root/loot/ap-survey \
           /root/loot/wigle /root/loot/Wigle /root/loot/ap-survey; do
  if ssh -o ConnectTimeout=5 "root@$PAGER" "test -d $dir" 2>/dev/null; then
    echo "Pulling root@$PAGER:$dir ..."
    scp -r -q "root@$PAGER:$dir" "$DEST/"
    pulled=1
  fi
done

if [ "$pulled" = 0 ]; then
  echo "error: no loot directory found on $PAGER" >&2
  echo "       (tried wigle/Wigle/ap-survey under /mmc/root and /root)" >&2
  exit 1
fi

echo
echo "Loot now in ./$DEST:"
find "$DEST" -name '*.csv' | sort | head -30
n=$(find "$DEST" -name '*.csv' | wc -l | tr -d ' ')
echo
echo "$n CSV file(s). Next:"
echo "  uv run heatmap inspect $DEST/**/*.csv"
echo "  uv run heatmap render  $DEST/**/*.csv -o out/"
