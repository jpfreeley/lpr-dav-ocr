# Watcher and alerts

`lpr watch` keeps an eye on the camera folder, processes new clips soon after they finish, and tells you
when a plate on your watchlist is seen.

## Read this first: what leaves your machine

Alerts go through [ntfy](https://ntfy.sh). By default that is the public ntfy.sh service. **An alert that
includes a plate number sends that plate number to that service.** The topic name is the only access control:
anyone who learns it can read the alerts, and a public service may log or cache messages.

Choices, from most private to least:

1. Turn alerts off: `ntfy.enabled = false`. The watcher still processes clips.
2. Run your own ntfy server and set `ntfy.server` to it. Nothing leaves your network.
3. Keep alerts on the public service, but make the messages carry only a nickname. The message text is built in
   `watch.check_matches`. The default text includes the nickname **and** the plate.
4. Use the public service as shipped.

No image is ever attached. The topic is random, stored mode 600, and never written to a repository.

## Setup

```bash
lpr watch --init                 # creates a random topic, prints it once
                                 # subscribe to that topic in the ntfy app on your phone
lpr watch --test-alert           # sends "LPR watcher test"; confirm it arrives
lpr watchlist add ABC1234 "Blue sedan"
lpr watchlist list
```

The Watch button on the [review page](review-ui.md) adds plates too. The watchlist is a plain file,
`<home>/watchlist.csv` (template: [`config/watchlist.example.csv`](../config/watchlist.example.csv)). Editing it
by hand is fine; it is re-read on every cycle.

## Matching

For every new plate, the watcher compares these reads with each watchlist entry: the first-pass read, its
variants, and the second-pass read.

| Level | Rule |
|---|---|
| **exact** | Same plate. |
| **possible** | One wrong, missing or extra character, for plates of 5 or more characters. Shorter plates are never matched fuzzily, because one character is too much of a short plate. |

On the author's data about one in seven first-pass reads has at least one wrong character, which is why the
possible level exists. Expect some false possibles; the message says which character differs.

The same watched plate does not alert again within `watch.cooldown_seconds` (default 10 minutes). If the
network is down, an alert is not recorded as sent and is retried on the next cycle.

## What the watcher does each cycle

1. Look at today's and yesterday's folders (so a clip that crosses midnight is found).
2. Keep clips whose **end time, taken from the file name,** is within `lookback_minutes`, that are not in
   `index.csv` yet, and whose **size is unchanged since the previous poll**. A clip still being written is skipped.
3. Run the pipeline on that batch (by day `watch.workers` workers on `day_threads` threads at low priority, from `night_start` to `night_end` `night_workers` workers at full speed), then the second pass, then check the watchlist, then
   merge duplicate sightings of the same vehicle (`watch.dedupe`, see [usage.md](usage.md#duplicate-sightings)).

A batch holds at most `max_batch` clips, newest first. The rest go in the next batches.

Clips older than `lookback_minutes` are not touched, except right after a share outage (see below). Process those with `lpr process`. Do not run `lpr process`
on a day while the watcher is also processing it, or both may process the same clip.

If the share is unreachable for 30 minutes the watcher sends one "share unreachable" alert (at most every 6 hours).

When the share disappears the watcher also logs `share not visible` and a `share probe:` line, and repeats the probe every 10 minutes until the share is back. The probe records whether this Mac reaches its router, whether the server name resolves and answers ping, whether its SMB port (445) is open, which interface carries the default route, and whether the mount still exists. Read it after a drop: the router failing points at this Mac's own network (asleep, off Wi-Fi, away from home); ping failing points at the network or the server; ping working with the port closed points at the server's file service; both working with the share gone points at the session or the Mac's mount. The server name is remembered between restarts, so a watcher started while the share is gone can still probe it.

macOS does not remount a dropped share on its own. While the share is gone the watcher tries every `remount_seconds` (120): once the server's SMB port answers, it mounts the share again with the login saved in the keychain and logs `remounted smb://...`. If that fails it logs `remount failed:` and keeps trying. The share must have been mounted once with "Remember this password in my keychain" set. A closed lid or a sleeping Mac stops the watcher too, so the remount happens on the next wake on the home network.

When the share returns it logs `share is back after N min`. After an outage of more than 10 minutes it also logs `catching up on clips since ...` and picks up the clips that arrived while the share was gone, from 30 minutes before the drop.

### Catch-up

A catch-up covers every day back to its start, not only today and yesterday, so an outage of several days is read in full. Each cycle reads today's new clips first, then one batch (`max_batch`) from an older day, newest day first. The catch-up ends when no unread clip older than the normal window is left, and logs `catch-up since ... ended: no clips left`. `catchup_hours` (168) is only a safety limit, for example when a clip fails every time.

The start is saved in `<home>/catchup_from`, so a restart keeps it (`catch-up since ... loaded`). To read a past stretch by hand, write its start time there, and the watcher picks it up on the next cycle:

```bash
echo 2026-11-25T06:00 > ~/.lpr-ocr/catchup_from
```

Watchlist alerts are sent for today's and yesterday's clips, so they can arrive hours late; the alert gives the time the vehicle was seen. Clips from older days are indexed but send no alert, so a long backfill does not flood you with stale ones.

### Access denied after a Python update

When Homebrew upgrades Python it deletes the old version. A watcher started before the upgrade keeps running on the deleted binary, and macOS can then refuse it access to the share: every cycle logs `cycle error: PermissionError(1, 'Operation not permitted')`, and no clip is read. A new process on the new Python works. After `denied_restart_seconds` (600) of this the watcher sends one "restarted itself" alert, restarts the launchd labels in `restart_labels` (add the review server's label there if you run it under launchd, since it has the same problem), and exits. launchd starts it again. Run by hand, restart it yourself.

### When the Mac sleeps

A closed lid or a sleeping Mac stops the watcher, and it cannot send anything while asleep. On wake it compares the wall clock with the monotonic clock, which stops during sleep, so a long batch is not mistaken for sleep. After a sleep of `sleep_note_minutes` (20) or more it logs `Mac was asleep about N min (since HH:MM)`, sends one "Mac was asleep" note with the hours that were missed, and starts a [catch-up](#catch-up) from 30 minutes before the sleep.

### NAS watchdog

Nothing on the Mac can report that the Mac itself is asleep or off. The NAS watchdog runs on the file server instead. The watcher writes the time to `<data_root>/watchdog/mac_heartbeat` every `share_heartbeat_seconds` (300). The watchdog, run by the server every 15 minutes, sends one alert for each of these, and one more when it clears:

- **Clips not being processed:** no heartbeat for 30 minutes while newer clips are arriving. The Mac is asleep or off, or the watcher is failing.
- **No new clips from the camera:** between 07:00 and 21:00, no new clip for 3 hours.

Every message is also appended to `watchdog.log` in the same folder. Install it from the Mac, after `lpr watch --init`:

```bash
lpr watch --install-watchdog /volume1/<share>/<camera-id>
```

This copies the script, the ntfy topic and the ntfy server into `<data_root>/watchdog`, readable by the owner only (the topic is a secret), and prints the command to schedule. Give the camera folder as the server sees it; on a Synology NAS that is under `/volume1/`. Then, on a Synology NAS, open Control Panel > Task Scheduler > Create > Scheduled Task > User-defined script:

1. User: root.
2. Schedule: daily, first run 00:00, **repeat every 15 minutes**, last run 23:45. Without the repeat it runs once a day and an outage is reported hours late.
3. Run command: `bash /volume1/<share>/<data folder>/watchdog/lpr_watchdog.sh /volume1/<share>/<camera-id>`.

Thresholds can be changed with `LPR_STALE`, `LPR_QUIET`, `LPR_DAY_FROM` and `LPR_DAY_TO` in front of that command. Run it once with "Run" and read `watchdog.log` to check it: with the watcher running it logs nothing.

## Running it unattended (macOS)

```bash
scripts/install-watcher.sh install     # a LaunchAgent: starts at login, restarts if it stops
scripts/install-watcher.sh status
scripts/install-watcher.sh logs
scripts/install-watcher.sh uninstall
```

The agent runs under `caffeinate -i` so the machine does not idle-sleep while it runs. It needs the share
mounted and you logged in. If either is missing it waits, and catches up later because processing is resumable.
The log is `<home>/logs/watch.log`.

On first use under `launchd`, macOS asks whether the Python executable may access a network volume. **Approve it.** A
denial sticks and the log fills with `PermissionError: Operation not permitted`; see [KI-22](known-issues.md#ki-22) for the fix.

Set `LPR_LABEL` to name the agent something of your own, and `LPR_BIN` if `lpr` is not on the PATH.

## The self-check: alerts only on trouble

`lpr selfcheck` looks for problems and sends an ntfy alert only when it finds one. It is meant to run about hourly,
apart from the watcher, so it can notice a watcher that has stopped:

```bash
scripts/install-selfcheck.sh install     # hourly LaunchAgent
lpr selfcheck --dry-run --rules          # list every current problem, send nothing
```

It checks the watcher, the scheduled jobs, free disk space and the machine load every run, and about once a week checks
that each automatic rule (auto-accept, auto-approve, auto-reject) is still right often enough on your labels. A problem
alerts once, again after a day (a week for the rules) if it lasts, and alerts again if it clears and comes back. The text
never contains a plate. See [ADR 0019](adr/0019-self-check-alerts-only-on-trouble.md).

## Trying it without waiting for a vehicle

```bash
lpr watch --replay 2026-01-01          # which already-processed plates WOULD alert (sends nothing)
lpr watch --replay 2026-01-01 --send   # really send them
lpr watch --once --dry-run             # one cycle, no alerts
```

## Limits

- Polling, not file events: file-change notifications do not work on network shares.
- The latency from a vehicle passing to an alert is the clip length plus the settle time plus processing:
  typically two to three minutes.
- No login on anything; alerts rely on the secrecy of the topic. See [privacy.md](privacy.md).
- It runs on one machine and does not coordinate with a second watcher. See [known-issues.md](known-issues.md).
