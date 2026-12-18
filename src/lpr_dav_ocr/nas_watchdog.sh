#!/bin/bash
# LPR NAS watchdog. Runs on the file server (for example a Synology task every 15 minutes), not on the Mac.
# It sends an ntfy alert when the Mac watcher has stopped while clips keep arriving, and when the camera sends no clips
# by day. Install it with `lpr watch --install-watchdog`, which copies it into <data_root>/watchdog with the ntfy topic.
#
#   usage: bash <data_root>/watchdog/lpr_watchdog.sh <camera folder as the server sees it>
#
# This folder holds: ntfy_topic, ntfy_server (optional), mac_heartbeat (written by the watcher every
# share_heartbeat_seconds), watchdog.log and the state_* files that keep it to one alert per event.
# Optional environment: LPR_STALE (seconds without the watcher, default 1800), LPR_QUIET (seconds without a clip by
# day, default 10800), LPR_DAY_FROM and LPR_DAY_TO (hours of the camera check, default 7 and 21).
D="$(cd "$(dirname "$0")" && pwd)"
CAM="${1:-}"
[ -n "$CAM" ] && [ -d "$CAM" ] || { echo "usage: $0 <camera folder>" >&2; exit 2; }
TOPIC="$(cat "$D/ntfy_topic" 2>/dev/null | tr -d ' \r\n')"
SERVER="$(cat "$D/ntfy_server" 2>/dev/null | tr -d ' \r\n')"; SERVER="${SERVER:-https://ntfy.sh/}"; SERVER="${SERVER%/}/"
STALE="${LPR_STALE:-1800}"
QUIET_DAY="${LPR_QUIET:-10800}"
DAY_FROM="${LPR_DAY_FROM:-7}"; DAY_TO="${LPR_DAY_TO:-21}"
mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo 0; }
hm() { date -d "@$1" +%H:%M 2>/dev/null || date -r "$1" +%H:%M; }
send() {
  [ -n "$TOPIC" ] && curl -s -m 20 -H "Title: $1" -H "Tags: $3" -d "$2" "$SERVER$TOPIC" >/dev/null
  echo "$(date '+%F %T') $1: $2" >> "$D/watchdog.log"
}
now=$(date +%s); day=$(date +%F); yday=$(date -d yesterday +%F 2>/dev/null || date -v-1d +%F)
newest=0
for d in "$CAM/$day" "$CAM/$yday"; do
  f=$(ls -t "$d"/*.dav 2>/dev/null | head -1)
  [ -n "$f" ] && { t=$(mtime "$f"); [ "$t" -gt "$newest" ] && newest=$t; }
done
beat=$(mtime "$D/mac_heartbeat")

# 1. The watcher stopped while clips are waiting
if [ $((now - beat)) -gt "$STALE" ] && [ "$newest" -gt "$beat" ]; then
  if [ ! -e "$D/state_mac_down" ]; then
    send "LPR: clips not being processed" "The watcher has not checked in since $(hm "$beat"), and new clips are arriving (newest $(hm "$newest")). The Mac may be asleep (lid closed) or off, or the watcher may be failing (check its log). Clips stay on the server and are read later." "warning"
    echo "$beat" > "$D/state_mac_down"
  fi
elif [ -e "$D/state_mac_down" ] && [ $((now - beat)) -le "$STALE" ]; then
  send "LPR: processing resumed" "The watcher checked in again at $(hm "$beat"). It is catching up on the waiting clips." "white_check_mark"
  rm -f "$D/state_mac_down"
fi

# 2. The camera is quiet by day
h=$((10#$(date +%H)))
if [ "$h" -ge "$DAY_FROM" ] && [ "$h" -lt "$DAY_TO" ] && [ "$newest" -gt 0 ] && [ $((now - newest)) -gt "$QUIET_DAY" ]; then
  if [ ! -e "$D/state_cam_quiet" ]; then
    send "LPR: no new clips from the camera" "The newest clip on the server is from $(hm "$newest"). The camera may be offline or unable to write to the server." "rotating_light"
    touch "$D/state_cam_quiet"
  fi
elif [ -e "$D/state_cam_quiet" ] && [ $((now - newest)) -le "$QUIET_DAY" ]; then
  send "LPR: camera clips arriving again" "New clips are arriving again (newest $(hm "$newest"))." "white_check_mark"
  rm -f "$D/state_cam_quiet"
fi
