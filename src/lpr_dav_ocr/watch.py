"""Unattended watcher: process new camera clips as they appear, then alert on watchlist plates.

  lpr watch [CAMERA_DIR]                   run forever (CAMERA_DIR defaults to paths.camera_dir)
  lpr watch --init                         create the ntfy topic (once) and print it
  lpr watch --test-alert                   send one test notification
  lpr watch --once                         one cycle, then exit
  lpr watch --replay YYYY-MM-DD [--send]   re-check already processed plates against the watchlist
  lpr watch --install-watchdog [SERVER_CAMERA_DIR]   copy the NAS watchdog into <data_root>/watchdog

Every `--poll` seconds it looks at today's and yesterday's folders (after an outage, every day back to its start) for clips whose end time (from the
file name) is within `--lookback` minutes, that are not in index.csv yet, and whose size has stopped
growing. Those go through process_day.py and second_pass.py, then each new plate is checked against
<home>/watchlist.csv. exact = same plate; possible = one wrong character. Alerts carry the
nickname and the plate and go to ntfy.sh (the only network call). Everything else stays local.
"""
import argparse, os, re, subprocess, sys, time
from datetime import datetime, timedelta
from pathlib import Path

from . import config as _config
from . import cleanup as CL
from . import dedupe as DD
from . import vehicles as V
from . import watchlist as W
from .util import read_csv

CFG = _config.load()
WCFG = CFG["watch"]

NAME = re.compile(r"(\d\d)\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d)")
COOLDOWN = WCFG["cooldown_seconds"]   # seconds between alerts for the same watched plate
RANK = {"possible": 1, "exact": 2}


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def share_host(mount_point):
    """The server name of the SMB mount, read from `mount` while it is mounted (it is gone from the table once it drops).
    While mounted it also saves the host and smb://host/share under <home>, so a watcher started while the share is gone can
    still probe and remount it."""
    saved_host, saved_url = W.HOME / "share_host", W.HOME / "share_url"
    try:
        out = subprocess.run(["mount"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    m = re.search(r"//(?:[^@/]+@)?([^/ ]+)/(\S+) on " + re.escape(str(mount_point)) + r" ", out)
    if not m:
        try:
            return saved_host.read_text().strip() or None
        except OSError:
            return None
    host = m[1].replace("._smb._tcp.local", ".local")       # the Bonjour service name is not a host name; NAME.local is
    try:
        W.HOME.mkdir(parents=True, exist_ok=True)
        saved_host.write_text(host + "\n")
        saved_url.write_text(f"smb://{host}/{m[2]}\n")
    except OSError:
        pass
    return host


def try_remount(host):
    """Mount the share again once its server answers, with the login saved in the macOS keychain (as Finder's Connect to
    Server does). Does nothing while the SMB port is closed, so it is cheap to call often. True when the mount worked."""
    try:
        url = (W.HOME / "share_url").read_text().strip()
    except OSError:
        return False
    if not host or not url:
        return False
    try:
        if subprocess.run(["nc", "-z", "-G", "3", host, "445"], capture_output=True, timeout=10).returncode:
            return False
        r = subprocess.run(["osascript", "-e", f'mount volume "{url}"'], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as ex:
        log("remount failed:", repr(ex))
        return False
    if r.returncode:
        log("remount failed:", (r.stderr or r.stdout).strip()[-200:])
        return False
    log("remounted", url)
    return True


def probe_share(host, mount_point):
    """One log line saying why the share may be gone: is the server up (ping), is its SMB port open, is this Mac's network up.
    Written when the share first disappears and every 10 minutes after, so the next drop shows which side failed."""
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
    out = []
    r = run(["route", "-n", "get", "default"])
    gw = r and re.search(r"gateway: (\S+)", r.stdout)
    if gw:
        r = run(["ping", "-c", "1", "-t", "3", gw[1]])
        out.append("router " + ("ok" if r and r.returncode == 0 else "FAIL"))      # FAIL: this Mac's own network is down
    if host:
        r = run(["ping", "-c", "2", "-t", "4", host])
        if r and re.search(r"cannot resolve|unknown host", r.stderr or "", re.I):
            out.append("name does NOT resolve")
        out.append("ping " + ("ok" if r and r.returncode == 0 else "FAIL"))
        r = run(["nc", "-z", "-G", "3", host, "445"])
        out.append("smb port " + ("open" if r and r.returncode == 0 else "CLOSED"))
    r = run(["route", "-n", "get", "default"])
    m = r and re.search(r"interface: (\S+)", r.stdout)
    out.append("default route " + (m[1] if m else "NONE"))
    r = run(["mount"])
    out.append("mounted " + ("yes" if r and str(mount_point) in r.stdout else "no"))
    log("share probe:", (host or "host unknown") + ",", ", ".join(out))


def clip_end(day, name):
    m = NAME.match(name)
    if not m:
        return None
    h1, m1, s1, h2, m2, s2 = map(int, m.groups())
    start = datetime(day.year, day.month, day.day, h1, m1, s1)
    end = datetime(day.year, day.month, day.day, h2, m2, s2)
    return end + timedelta(days=1) if end < start else end


def db_frames(cam, day):
    cfg = dict(CFG)
    cfg["paths"] = dict(CFG["paths"], camera_dir=str(cam))
    return _config.frames_dir(cfg, day.isoformat())


def done_clips(frames):
    p = frames / "index.csv"
    if not p.exists():
        return set()
    return {r["clip"] for r in read_csv(p)}


HEARTBEAT_S = 30       # seconds between heartbeat touches while a helper script runs


def beat():
    """Touch the heartbeat file. ops.py reads it for liveness, because the log only grows when clips arrive."""
    try:
        (W.HOME / "watch_heartbeat").touch()
    except OSError:
        pass


def night(now=None):
    """True from watch.night_start to watch.night_end (local hours; the span may cross midnight). Equal hours: never."""
    a, b, h = WCFG["night_start"], WCFG["night_end"], (now or datetime.now()).hour
    if a == b:
        return False
    return (h >= a or h < b) if a > b else (a <= h < b)


def profile(now=None):
    """(workers, threads per process, nice) for a helper step. Night: night_workers at normal priority, threads shared
    by the cores. Day: `workers` workers, day_threads threads each, low priority, so the laptop stays cool."""
    if night(now):
        return WCFG["night_workers"], None, 0
    return WCFG["workers"], WCFG["day_threads"], WCFG["day_nice"]


def run(*cmd, nice=0, threads=None):
    """Run a helper script and wait for it, touching the heartbeat every HEARTBEAT_S seconds so a long step is not mistaken for a stopped watcher."""
    env = dict(os.environ, LPR_THREADS=str(threads)) if threads else None
    proc = subprocess.Popen([sys.executable, "-I", *map(str, cmd)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=env, preexec_fn=(lambda: os.nice(nice)) if nice else None)
    while True:
        try:
            out, err = proc.communicate(timeout=HEARTBEAT_S)
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            beat()


def check_matches(frames, clips, send, label=""):
    """Look at the plates read from `clips` (names) and alert on watchlist hits."""
    entries = W.load()
    if not entries:
        return 0
    idx = [r for r in read_csv(frames / "index.csv") if r["clip"] in clips and r["plate"]]
    sp = {}
    if (frames / "second_pass.csv").exists():
        sp = {r["image"]: r for r in read_csv(frames / "second_pass.csv")}
    hits = {}
    for r in idx:
        asp = sp.get(r["image"], {}).get("aspect")
        if REJECT_ASPECT and asp and float(asp) > REJECT_ASPECT:
            continue                       # auto-rejected: not plate-shaped, never alert on it
        cands = [r["plate"]] + [v for v in (r.get("variants") or "").split("|") if v]
        if sp.get(r["image"], {}).get("plate2"):
            cands.append(sp[r["image"]]["plate2"])
        if sp.get(r["image"], {}).get("plate3"):
            cands.append(sp[r["image"]]["plate3"])
        for e, level, read in W.match(cands, entries):
            key = e["plate"]
            if key not in hits or RANK[level] > RANK[hits[key][1]]:
                hits[key] = (e, level, read, r)
    sent = 0
    recent = W.recent_alerts(COOLDOWN)
    for key, (e, level, read, r) in hits.items():
        if any(a.get("watch") == key and a.get("level") == level for a in recent) or any(a.get("watch") == key and a.get("clip") == r["clip"] and a.get("level") == level for a in W.recent_alerts(86400)):
            continue
        t = re.search(r"_(\d\d)\.(\d\d)\.(\d\d)-", r["image"])
        when = f"{t[1]}:{t[2]}" if t else "?"
        if level == "exact":
            title, pri = f"Watchlist: {e['nickname']}", 4
            msg = f"{e['nickname']} ({e['plate']}) seen at {when} CamTime (camera clock).\nConfidence {float(r['conf']):.2f}. Clip {r['clip'].split('[')[0]}."
        else:
            title, pri = f"Possible match: {e['nickname']}", 3
            msg = f"Possible {e['nickname']} ({e['plate']}) at {when} CamTime. Read as {read} (one character off).\nConfidence {float(r['conf']):.2f}. Clip {r['clip'].split('[')[0]}."
        if send:
            try:
                W.notify(title, msg, pri, "rotating_light" if level == "exact" else "mag")
                W.log_alert(watch=key, level=level, clip=r["clip"], read=read)
                log(f"ALERT sent: {title} ({read})")
                sent += 1
            except Exception as ex:
                log(f"ALERT failed, will retry next cycle: {ex}")
        else:
            log(f"{label}would alert: {title} | {msg.splitlines()[0]}")
            sent += 1
    return sent


def merge_duplicates(frames, day, window):
    """After a batch: merge frames of the same vehicle seen more than once (see dedupe.py). Never stops the watcher."""
    try:
        root = frames.parent.parent
        decisions = DD.plan(root, [day.isoformat()], window)
        if decisions:
            moved, _, _ = DD.apply(root, decisions)
            log(f"{day}: merged {moved} duplicate frame(s) into {len(decisions)} sighting(s); extra frames are in {root / 'trash'}")
    except Exception as ex:          # a share hiccup or a bad file: skip this round, the next batch tries again
        log(f"duplicate merge skipped: {ex}")


_vtry = [0.0]


def maybe_refresh_vehicles():
    """About weekly, refresh the current fiscal year of the local vehicle index in the background (vehicles.py).
    Never stops the watcher; a failed start is retried after an hour."""
    try:
        if time.time() - _vtry[0] < 3600 or not WCFG["vehicles_refresh_days"] > 0 or not (night() or WCFG["night_start"] == WCFG["night_end"]):
            return
        if V.refresh_due(WCFG["vehicles_refresh_days"]):
            _vtry[0] = time.time()
            p = V.start_refresh([sys.executable, "-m", "lpr_dav_ocr.vehicles", "refresh"])
            if p:
                log("vehicle index refresh started in the background (new NYC tickets)")
    except Exception as ex:
        log(f"vehicle refresh skipped: {ex}")


_ctry = [0.0]


def maybe_cleanup():
    """Once a day, in the small hours, free disk space (cleanup.py: gray frames, image cache, index, logs) in the background.
    Never stops the watcher. It deletes merged-away frames and old full frames only when
    trash_keep_days and frame_keep_days are set."""
    try:
        if time.time() - _ctry[0] < 3600 or not WCFG["cleanup_days"] > 0:
            return
        if CL.due(WCFG["cleanup_days"], _config.home(CFG)):
            _ctry[0] = time.time()
            subprocess.Popen([sys.executable, "-m", "lpr_dav_ocr.cleanup", "--apply", "--only", "frames,cache,trash,retention,vacuum,logs",
                              "--trash-days", str(WCFG["trash_keep_days"]), "--frame-days", str(WCFG["frame_keep_days"]), "--cache-mb", str(WCFG["cache_mb"]), "--max-seconds", "3000"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             preexec_fn=lambda: os.nice(10), start_new_session=True)
            log("disk cleanup started in the background")
    except Exception as ex:
        log(f"cleanup skipped: {ex}")


def cycle(cam, a, state):
    """One pass over the camera folders. Today's folder first, then at most one batch from an older day, newest day first.
    Returns True while a backlog is left: unread clips older than the normal window, inside a catch-up."""
    now = datetime.now()
    lookback = max(a.lookback, WCFG["night_lookback_minutes"]) if night(now) else a.lookback     # at night, catch up on clips the gentle day pace left behind
    normal = lookback                   # unread clips older than this are the backlog
    first = now.date() - timedelta(days=1)
    if state.get("catchup_from"):       # after an outage, read everything since it began, on every day back to it
        lookback = max(lookback, (now - state["catchup_from"]).total_seconds() / 60)
        first = min(first, state["catchup_from"].date())
    days = [now.date() - timedelta(days=i) for i in range((now.date() - first).days + 1)]     # newest first
    backlog = ran_old = False
    for day in days:
        d = cam / day.isoformat()
        if not d.is_dir():
            continue
        if ran_old:                     # one older batch per cycle, so today's clips are never held up for long
            backlog = backlog or bool(state.get("catchup_from"))
            break
        frames = db_frames(cam, day)
        done = done_clips(frames)
        batch = []
        for c in sorted(set(d.glob("*.dav"))):       # set: macOS can list a file on a big SMB folder more than once
            end = clip_end(day, c.name)
            if c.name in done or not end or end < now - timedelta(minutes=lookback) or end > now - timedelta(seconds=a.settle):
                continue
            if end < now - timedelta(minutes=normal):
                backlog = True
            size = c.stat().st_size
            if state["sizes"].get(c) == size:       # same size on two polls: the camera is done with it
                batch.append(c)
            state["sizes"][c] = size
        if not batch:
            continue
        ran_old = day != now.date()
        if len(batch) > WCFG["max_batch"] > 0:       # newest first, so a backlog never holds up live clips; the rest come next cycle
            batch = sorted(batch, key=lambda c: c.name, reverse=True)[:WCFG["max_batch"]]
        log(f"{day}: {len(batch)} new clip(s): " + ", ".join(c.name[:17] for c in batch[:6]) + (" ..." if len(batch) > 6 else ""))
        W.HOME.mkdir(parents=True, exist_ok=True)
        lst = W.HOME / "watch_batch.txt"
        lst.write_text("\n".join(str(c) for c in batch) + "\n")
        workers, threads, nice = profile()
        r = run("-m", "lpr_dav_ocr.pipeline", "--files-from", lst, "--workers", str(workers), nice=nice, threads=threads)
        if r.returncode:
            log("process_day failed:", (r.stderr or r.stdout)[-300:])
            continue
        run("-m", "lpr_dav_ocr.second_pass", frames, nice=nice, threads=threads)
        names = {c.name for c in batch}
        fresh = day >= now.date() - timedelta(days=1)      # a backlog from older days is indexed but sends no stale alerts
        check_matches(frames, names, send=not a.dry_run and fresh)
        if WCFG["dedupe"] and not a.dry_run:
            merge_duplicates(frames, day, WCFG["dedupe_window"])
        state["last_ok"] = time.time()
    return backlog


REJECT_ASPECT = CFG["review"]["reject_aspect"]


CATCHUP_FILE = "catchup_from"     # under the home folder: the catch-up start (ISO), so a restart keeps it


def begin_catchup(state, frm, now, why=""):
    """Read every clip since `frm`, on every day back to it, until none is left (catchup_hours is only a safety limit).
    Saved to <home>/catchup_from so a restart keeps it. An earlier start already in progress is kept."""
    if WCFG["catchup_hours"] <= 0 or (state.get("catchup_from") and state["catchup_from"] <= frm):
        return
    state["catchup_from"], state["catchup_end"] = frm, now + WCFG["catchup_hours"] * 3600
    try:
        W.HOME.mkdir(parents=True, exist_ok=True)
        (W.HOME / CATCHUP_FILE).write_text(frm.isoformat(timespec="minutes") + "\n")
    except OSError:
        pass
    log(f"catching up on clips since {frm:%m-%d %H:%M}" + (f" ({why})" if why else ""))


def start_catchup(state, now):
    """Called when the share returns. After an outage of more than 10 minutes, catch up from 30 minutes before the drop."""
    if not state.get("down_since") or now - state["down_since"] <= 600:
        return
    begin_catchup(state, datetime.fromtimestamp(state["down_since"]) - timedelta(minutes=30), now, "after share outage")


def load_catchup(state):
    """Pick up a catch-up saved before a restart, or one started by hand: echo 2026-11-25T06:00 > <home>/catchup_from"""
    p = W.HOME / CATCHUP_FILE
    try:
        frm = datetime.fromisoformat(p.read_text().strip())
        mtime = p.stat().st_mtime
    except (OSError, ValueError):
        return
    if state.get("catchup_from") != frm:
        state["catchup_from"], state["catchup_end"] = frm, mtime + max(WCFG["catchup_hours"], 1) * 3600
        log(f"catch-up since {frm:%m-%d %H:%M} loaded")


def end_catchup(state, why):
    if state.get("catchup_from"):
        log(f"catch-up since {state['catchup_from']:%m-%d %H:%M} ended: {why}")
    state["catchup_from"] = state["catchup_end"] = None
    try:
        (W.HOME / CATCHUP_FILE).unlink()
    except OSError:
        pass


def check_sleep(state, wall=None, mono=None):
    """Detect that the Mac slept since the last loop: the monotonic clock stops during sleep, the wall clock does not, so a
    long batch advances both and is not mistaken for sleep. After a sleep of sleep_note_minutes or more: one ntfy note and a
    catch-up from 30 minutes before the sleep. Returns the minutes slept, or 0."""
    wall = time.time() if wall is None else wall
    mono = time.monotonic() if mono is None else mono
    last = state.get("clock")
    state["clock"] = (wall, mono)
    if not last or WCFG["sleep_note_minutes"] <= 0:
        return 0
    slept = (wall - last[0]) - (mono - last[1])
    if slept < WCFG["sleep_note_minutes"] * 60:
        return 0
    went, back = datetime.fromtimestamp(last[0]), datetime.fromtimestamp(wall)      # the last loop before the sleep, and now
    log(f"Mac was asleep about {round(slept / 60)} min (since {went:%H:%M})")
    begin_catchup(state, went - timedelta(minutes=30), wall, "after sleep")
    try:
        W.notify("LPR watcher: Mac was asleep", f"No clips were read from {went:%H:%M} to {back:%H:%M} ({round(slept / 60)} min) "
                 "because the Mac was asleep. Catching up now.", 3, "zzz")
    except Exception as ex:
        log("sleep note not sent:", repr(ex))
    return round(slept / 60)


def watchdog_dir(cam):
    cfg = dict(CFG)
    cfg["paths"] = dict(CFG["paths"], camera_dir=str(cam))
    return _config.data_root(cfg) / "watchdog"


def share_beat(state, cam, now=None):
    """Write the time to <data_root>/watchdog/mac_heartbeat every share_heartbeat_seconds, so the NAS watchdog can tell that
    the watcher has stopped (Mac asleep or off, or failing) while clips keep arriving. Never raises."""
    now = time.time() if now is None else now
    if WCFG["share_heartbeat_seconds"] <= 0 or now - state.get("share_beat", 0) < WCFG["share_heartbeat_seconds"]:
        return
    state["share_beat"] = now
    try:
        d = watchdog_dir(cam)
        d.mkdir(parents=True, exist_ok=True)
        (d / "mac_heartbeat").write_text(datetime.fromtimestamp(now).isoformat(timespec="seconds") + "\n")
    except OSError:
        pass


def install_watchdog(cam, server_cam=""):
    """Copy the NAS watchdog script, the ntfy topic and the ntfy server into <data_root>/watchdog (owner-only files) and
    return the folder. The topic is a secret: the folder must not be readable by others on the server."""
    from importlib import resources
    t = W.topic()
    if not t:
        raise SystemExit("no ntfy topic yet; run `lpr watch --init` first")
    d = watchdog_dir(cam)
    d.mkdir(parents=True, exist_ok=True)
    script = d / "lpr_watchdog.sh"
    script.write_bytes(resources.files("lpr_dav_ocr").joinpath("nas_watchdog.sh").read_bytes())
    os.chmod(script, 0o700)
    for name, value in (("ntfy_topic", t), ("ntfy_server", CFG["ntfy"]["server"])):
        (d / name).write_text(value + "\n")
        os.chmod(d / name, 0o600)
    print(f"installed {script}")
    print("On the server, schedule this every 15 minutes (for example a Synology task, as root), with the paths as the server sees them:")
    print(f"  bash <data_root on the server>/watchdog/lpr_watchdog.sh {server_cam or '<camera folder on the server>'}")
    return d


def denied(state, ex, now):
    """macOS can refuse a long-running Python access to the share after Homebrew replaces that Python: the process runs a
    deleted binary that has lost its network-volume grant, and every cycle fails with PermissionError. A fresh process on the
    new binary works. So after denied_restart_seconds of it: one alert, kickstart the launchd labels in restart_labels (for
    example the review server), and exit. launchd (KeepAlive) starts the watcher again on the current Python."""
    if not isinstance(ex, PermissionError) or WCFG["denied_restart_seconds"] <= 0:
        state["denied_since"] = None
        return
    state["denied_since"] = state.get("denied_since") or now
    if now - state["denied_since"] < WCFG["denied_restart_seconds"]:
        return
    log(f"share access denied for {round((now - state['denied_since']) / 60)} min: restarting")
    try:
        W.notify("LPR watcher: restarted itself", "macOS refused access to the share (often after a Python update). "
                 "The watcher restarted to fix it. If this repeats, check the watcher log.", 3, "arrows_counterclockwise")
    except Exception:
        pass
    for label in WCFG["restart_labels"]:
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], capture_output=True)
    sys.exit(75)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cam", nargs="?", help="camera folder (default: paths.camera_dir from the config)")
    ap.add_argument("--poll", type=int, default=WCFG["poll_seconds"])
    ap.add_argument("--lookback", type=int, default=WCFG["lookback_minutes"], help="minutes; only clips that ended this recently are picked up")
    ap.add_argument("--settle", type=int, default=WCFG["settle_seconds"], help="seconds a clip must have ended before it is read")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="process but do not send alerts")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("--replay", metavar="YYYY-MM-DD", help="re-check processed plates of that day against the watchlist")
    ap.add_argument("--send", action="store_true", help="with --replay, really send")
    ap.add_argument("--install-watchdog", nargs="?", const="", metavar="SERVER_CAMERA_DIR",
                    help="copy the NAS watchdog into <data_root>/watchdog; optionally give the camera folder as the server sees it")
    a = ap.parse_args(argv)

    if a.init:
        print("ntfy topic:", W.topic(create=True), "\nSubscribe to it in the ntfy app. Keep it private.")
        return
    if a.test_alert:
        W.notify("LPR watcher test", "If you can read this, alerts work.", 3, "white_check_mark")
        print("sent")
        return
    cam_arg = a.cam or CFG["paths"]["camera_dir"]
    if not cam_arg:
        ap.error("camera folder required (argument or paths.camera_dir in the config)")
    cam = Path(cam_arg)
    if a.replay:
        frames = db_frames(cam, datetime.strptime(a.replay, "%Y-%m-%d").date())
        clips = done_clips(frames)
        n = check_matches(frames, clips, send=a.send, label="replay: ")
        print(f"{n} alert(s) {'sent' if a.send else 'that would be sent'}")
        return
    if a.install_watchdog is not None:
        install_watchdog(cam, a.install_watchdog)
        return

    state = {"sizes": {}, "last_ok": time.time(), "down_since": None, "down_alert": 0, "probed": 0, "host": share_host(cam.parent)}
    log(f"watching {cam}  poll {a.poll}s  lookback {a.lookback} min  watchlist {len(W.load())} plate(s)")
    while True:
        try:
            check_sleep(state)
            if cam.is_dir():
                share_beat(state, cam)
                if state["down_since"]:
                    log(f"share is back after {round((time.time() - state['down_since']) / 60)} min")
                    state["host"] = share_host(cam.parent) or state["host"]
                    start_catchup(state, time.time())
                state["down_since"] = None
                load_catchup(state)
                if state.get("catchup_end") and time.time() > state["catchup_end"]:
                    end_catchup(state, "safety limit reached")
                backlog = cycle(cam, a, state)
                if state.get("catchup_from") and not backlog:
                    end_catchup(state, "no clips left")
                maybe_refresh_vehicles()
                maybe_cleanup()
            else:
                state["down_since"] = state["down_since"] or time.time()
                if WCFG["remount_seconds"] > 0 and time.time() - state.get("remount_try", 0) > WCFG["remount_seconds"] and not a.dry_run:
                    state["remount_try"] = time.time()
                    if try_remount(state["host"]) and cam.is_dir():
                        continue
                if time.time() - state["probed"] > 600 and not a.dry_run:
                    state["probed"] = time.time()
                    log("share not visible:", cam)
                    probe_share(state["host"], cam.parent)
                if time.time() - state["down_since"] > 1800 and time.time() - state["down_alert"] > 21600 and not a.dry_run:
                    try:
                        W.notify("LPR watcher: share unreachable", f"Cannot see {cam} since {datetime.fromtimestamp(state['down_since']):%H:%M}. New clips are not being read.", 3, "warning")
                        state["down_alert"] = time.time()
                    except Exception:
                        pass
        except Exception as ex:      # never let one bad cycle kill an unattended job
            log("cycle error:", repr(ex))
            denied(state, ex, time.time())
        else:
            state["denied_since"] = None
        beat()
        if a.once:
            return
        time.sleep(a.poll)


if __name__ == "__main__":
    main()
