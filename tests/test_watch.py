import csv
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from lpr_dav_ocr import watch as WT
from lpr_dav_ocr import watchlist as W


class ClipEndTests(unittest.TestCase):
    def test_normal_clip(self):
        e = WT.clip_end(date(2026, 1, 1), "03.15.11-03.15.30[M][0@0][0].dav")
        self.assertEqual(e, datetime(2026, 1, 1, 3, 15, 30))

    def test_clip_crossing_midnight_ends_next_day(self):
        e = WT.clip_end(date(2026, 1, 1), "23.59.50-00.00.10[M][0@0][0].dav")
        self.assertEqual(e, datetime(2026, 1, 2, 0, 0, 10))

    def test_unparseable_name(self):
        self.assertIsNone(WT.clip_end(date(2026, 1, 1), "notes.txt"))


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old = (W.HOME, W.WATCHLIST, W.ALERTS, W.notify)
        W.HOME = self.root / "home"
        W.WATCHLIST = W.HOME / "watchlist.csv"
        W.ALERTS = W.HOME / "alerts.jsonl"
        self.sent = []
        W.notify = lambda title, msg, pri=3, tags="": self.sent.append((title, msg, pri))
        self.frames = self.root / "frames"
        self.frames.mkdir()
        with (self.frames / "index.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["clip", "plate", "conf", "frame", "variants", "image", "frames", "segments", "ocr_frames", "secs"])
            w.writerow(["14.22.00-14.22.20[M].dav", "DEM0001", "0.93", 10, "", "2026-01-01_14.22.00-14.22.20-DEM0001_0.93.png", 1, 1, 1, 1])
        with (self.frames / "second_pass.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["image", "plate1", "conf1", "plate2", "conf2", "agree", "x0", "y0", "x1", "y1", "aspect", "shape", "secs"])
            w.writerow(["2026-01-01_14.22.00-14.22.20-DEM0001_0.93.png", "DEM0001", "0.93", "DEMO001", "0.97", 0, 1, 1, 2, 2, "2.1", "ok", 1])
        self.clips = {"14.22.00-14.22.20[M].dav"}

    def tearDown(self):
        W.HOME, W.WATCHLIST, W.ALERTS, W.notify = self._old
        self.tmp.cleanup()

    def test_exact_via_second_pass_read_has_nickname_and_plate(self):
        W.add("DEMO001", "Example car")
        n = WT.check_matches(self.frames, self.clips, send=True)
        self.assertEqual(n, 1)
        title, msg, _ = self.sent[0]
        self.assertIn("Example car", title)
        self.assertIn("DEMO001", msg)
        self.assertIn("14:22", msg)

    def test_possible_match_when_only_first_read_is_close(self):
        W.add("DEMQ001", "Other car")           # one character from both reads
        WT.check_matches(self.frames, self.clips, send=True)
        title, msg, _ = self.sent[0]
        self.assertTrue(title.startswith("Possible match"))
        self.assertIn("one character off", msg)

    def test_cooldown_prevents_duplicate_alerts(self):
        W.add("DEMO001", "Example car")
        WT.check_matches(self.frames, self.clips, send=True)
        WT.check_matches(self.frames, self.clips, send=True)
        self.assertEqual(len(self.sent), 1)

    def test_dry_run_sends_nothing(self):
        W.add("DEMO001", "Example car")
        WT.check_matches(self.frames, self.clips, send=False)
        self.assertEqual(self.sent, [])

    def test_failed_send_is_retried_later(self):
        W.add("DEMO001", "Example car")
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("network down")
            self.sent.append(a)
        W.notify = flaky
        WT.check_matches(self.frames, self.clips, send=True)     # fails, must not be logged as sent
        WT.check_matches(self.frames, self.clips, send=True)     # retried
        self.assertEqual(len(self.sent), 1)

    def test_empty_watchlist(self):
        self.assertEqual(WT.check_matches(self.frames, self.clips, send=True), 0)


if __name__ == "__main__":
    unittest.main()


class MergeDuplicatesTests(unittest.TestCase):
    """The watcher merges duplicates after a batch and never lets a failure stop it."""

    def test_merge_moves_the_extra_frame_and_survives_errors(self):
        hdr_i = ["clip", "plate", "conf", "frame", "variants", "image", "frames", "segments", "ocr_frames", "secs"]
        hdr_s = ["image", "plate1", "conf1", "plate2", "conf2", "agree", "x0", "y0", "x1", "y1", "aspect", "shape", "secs"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = root / "frames" / "2026-01-01"
            frames.mkdir(parents=True)
            with (frames / "index.csv").open("w", newline="") as f, (frames / "second_pass.csv").open("w", newline="") as g:
                w, v = csv.writer(f), csv.writer(g)
                w.writerow(hdr_i)
                v.writerow(hdr_s)
                for frame, conf in ((51, 0.98), (53, 0.91)):
                    name = f"2026-01-01_00.02.11-00.02.31-ABC1234_{conf:.2f}.png"
                    (frames / name).write_bytes(b"png")
                    w.writerow(["00.02.11-00.02.31[M].dav", "ABC1234", conf, frame, "", name, 500, 1, 3, 5])
                    v.writerow([name, "ABC1234", conf, "ABC1234", 0.9, 1, 1, 1, 9, 9, "2.0", "ok", 1])
            WT.merge_duplicates(frames, date(2026, 1, 1), 30)
            self.assertEqual(len(list((root / "trash" / "2026-01-01").glob("*.png"))), 1)
            self.assertEqual(len(list(frames.glob("*.png"))), 1)
            WT.merge_duplicates(root / "no" / "such" / "day", date(2026, 1, 1), 30)      # must not raise


class VehicleRefreshTests(unittest.TestCase):
    def test_refresh_starts_only_when_due_and_never_raises(self):
        started = []
        real_due, real_start, real_night = WT.V.refresh_due, WT.V.start_refresh, WT.night
        WT.V.refresh_due = lambda days, home=None, now=None: True
        WT.V.start_refresh = lambda argv, home=None: started.append(argv) or object()
        WT.night = lambda now=None: False
        try:
            WT._vtry[0] = 0.0
            WT.maybe_refresh_vehicles()
            self.assertEqual(started, [])                            # by day the refresh waits for night
            WT.night = lambda now=None: True
            WT.maybe_refresh_vehicles()
            self.assertEqual(len(started), 1)
            self.assertIn("refresh", started[0])
            WT.maybe_refresh_vehicles()                              # within the hour: not again
            self.assertEqual(len(started), 1)
            WT._vtry[0] = 0.0
            WT.V.refresh_due = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
            WT.maybe_refresh_vehicles()                              # an error is logged, not raised
        finally:
            WT.V.refresh_due, WT.V.start_refresh, WT.night = real_due, real_start, real_night
            WT._vtry[0] = 0.0


class CleanupScheduleTests(unittest.TestCase):
    def test_cleanup_starts_when_due_not_twice_in_an_hour_and_never_raises(self):
        started = []
        real_due, real_popen = WT.CL.due, WT.subprocess.Popen
        WT.CL.due = lambda days, home, now=None, **k: True
        WT.subprocess.Popen = lambda argv, **kw: started.append(argv) or object()
        try:
            WT._ctry[0] = 0.0
            WT.maybe_cleanup()
            self.assertEqual(len(started), 1)
            self.assertIn("--apply", started[0])
            WT.maybe_cleanup()
            self.assertEqual(len(started), 1)
            WT._ctry[0] = 0.0
            WT.CL.due = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
            WT.maybe_cleanup()
        finally:
            WT.CL.due, WT.subprocess.Popen = real_due, real_popen
            WT._ctry[0] = 0.0


class ShareProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_home = W.HOME
        W.HOME = Path(self.tmp.name)

    def tearDown(self):
        W.HOME = self.real_home
        self.tmp.cleanup()

    def test_share_host_reads_the_mount_table(self):
        import subprocess
        from unittest import mock
        table = "//user@NAS-1._smb._tcp.local/camera-share on /Volumes/camera-share (smbfs, nodev)\n/dev/disk3s1 on / (apfs)\n"
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, table, "")):
            self.assertIsNone(WT.share_host("/Volumes/other"))       # nothing saved yet
            self.assertEqual(WT.share_host("/Volumes/camera-share"), "NAS-1.local")      # the Bonjour name becomes a host name
            self.assertEqual((W.HOME / "share_url").read_text().strip(), "smb://NAS-1.local/camera-share")
            self.assertEqual(WT.share_host("/Volumes/other"), "NAS-1.local")      # gone from the table: the saved host

    def test_remount_waits_for_the_smb_port_then_mounts_the_saved_url(self):
        import subprocess
        from unittest import mock
        self.assertFalse(WT.try_remount("NAS-1.local"))         # no saved URL: nothing to do
        (W.HOME / "share_url").write_text("smb://NAS-1.local/camera-share\n")
        calls = []

        def fake(rc_port, rc_mount):
            def run(cmd, **kw):
                calls.append(cmd[0])
                return subprocess.CompletedProcess(cmd, rc_port if cmd[0] == "nc" else rc_mount, "", "")
            return run
        with mock.patch.object(subprocess, "run", side_effect=fake(1, 0)):
            self.assertFalse(WT.try_remount("NAS-1.local"))     # port closed: no mount attempt
        self.assertEqual(calls, ["nc"])
        with mock.patch.object(subprocess, "run", side_effect=fake(0, 0)):
            self.assertTrue(WT.try_remount("NAS-1.local"))
        self.assertEqual(calls[-1], "osascript")
        with mock.patch.object(subprocess, "run", side_effect=fake(0, 1)):
            self.assertFalse(WT.try_remount("NAS-1.local"))
        with mock.patch.object(subprocess, "run", side_effect=OSError("boom")):
            self.assertFalse(WT.try_remount("NAS-1.local"))     # never raises

    def test_catchup_only_after_a_real_outage(self):
        state = {"down_since": 1_000_000.0}
        WT.start_catchup(state, 1_000_000.0 + 300)             # 5 minutes: no catch-up
        self.assertNotIn("catchup_from", state)
        WT.start_catchup(state, 1_000_000.0 + 7200)            # 2 hours
        self.assertEqual(state["catchup_from"], datetime.fromtimestamp(1_000_000.0 - 1800))
        self.assertEqual(state["catchup_end"], 1_000_000.0 + 7200 + WT.WCFG["catchup_hours"] * 3600)

    def test_probe_logs_one_line_and_never_raises(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            WT.probe_share(None, "/Volumes/camera-share")
        self.assertIn("share probe:", buf.getvalue())
        self.assertIn("host unknown", buf.getvalue())


class DayNightTests(unittest.TestCase):
    def setUp(self):
        self.old = dict(WT.WCFG)
        WT.WCFG.update(night_start=21, night_end=7, workers=1, day_threads=2, day_nice=10, night_workers=2)

    def tearDown(self):
        WT.WCFG.clear()
        WT.WCFG.update(self.old)

    def test_night_hours_cross_midnight(self):
        hours = {h: WT.night(datetime(2026, 11, 3, h)) for h in range(24)}
        self.assertEqual([h for h, v in hours.items() if not v], list(range(7, 21)))

    def test_profile_is_gentle_by_day_and_full_at_night(self):
        self.assertEqual(WT.profile(datetime(2026, 11, 3, 12)), (1, 2, 10))
        self.assertEqual(WT.profile(datetime(2026, 11, 3, 22)), (2, None, 0))

    def test_equal_hours_switch_the_schedule_off(self):
        WT.WCFG.update(night_start=0, night_end=0)
        self.assertFalse(WT.night(datetime(2026, 11, 3, 3)))

    def test_same_day_window(self):
        WT.WCFG.update(night_start=1, night_end=5)
        self.assertEqual([h for h in range(24) if WT.night(datetime(2026, 11, 3, h))], [1, 2, 3, 4])

    def test_run_applies_nice_and_thread_cap(self):
        with tempfile.TemporaryDirectory() as d:
            script = Path(d) / "probe.py"
            script.write_text("import os; print(os.nice(0), os.environ.get('LPR_THREADS'))")
            r = WT.run(script, nice=10, threads=2)
            self.assertEqual(r.stdout.split(), ["10", "2"])


class HeartbeatTests(unittest.TestCase):
    def test_run_touches_the_heartbeat_while_a_helper_works(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            old_home, old_beat = W.HOME, WT.HEARTBEAT_S
            W.HOME, WT.HEARTBEAT_S = Path(d), 0.2
            try:
                script = Path(d) / "slow.py"
                script.write_text("import time; time.sleep(1.0); print('done')")
                r = WT.run(script)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "done"))
                self.assertTrue((Path(d) / "watch_heartbeat").exists())             # touched while the helper ran
            finally:
                W.HOME, WT.HEARTBEAT_S = old_home, old_beat


class CycleWindowTests(unittest.TestCase):
    """cycle(): after an outage the window widens to cover it, and a large batch is capped, newest first."""
    def test_catchup_window_and_batch_cap(self):
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest import mock
        now = datetime.now().replace(microsecond=0)
        midnight = now.replace(hour=0, minute=0, second=0)
        ends = [now - timedelta(hours=3, minutes=k) for k in range(80)]          # 80 clips that ended 3 to 4.3 hours ago
        ends = [e for e in ends if e - timedelta(seconds=20) >= midnight]        # keep clips that start today
        if len(ends) <= WT.WCFG["max_batch"]:
            self.skipTest("too early in the day to lay out enough clips")
        with tempfile.TemporaryDirectory() as t:
            cam = Path(t) / "cam"
            d = cam / now.date().isoformat()
            d.mkdir(parents=True)
            for e in ends:
                (d / f"{e - timedelta(seconds=20):%H.%M.%S}-{e:%H.%M.%S}[M][0@0][0].dav").write_bytes(b"x")
            names = sorted(p.name for p in d.glob("*.dav"))
            a = SimpleNamespace(lookback=90, settle=45, dry_run=True)
            state = {"sizes": {}}
            batches = []

            def fake_run(*args, **kw):
                batches.append(Path(args[3]).read_text().split())
                return SimpleNamespace(returncode=1, stderr="", stdout="")     # stop after reading the batch list
            with mock.patch.object(WT, "night", return_value=False), \
                 mock.patch.object(WT, "db_frames", return_value=Path(t) / "frames"), \
                 mock.patch.object(WT, "run", side_effect=fake_run), \
                 mock.patch.object(W, "HOME", Path(t) / "home"):
                WT.cycle(cam, a, state)
                WT.cycle(cam, a, state)
                self.assertEqual(batches, [])                  # all older than the 90-minute window
                state["catchup_from"] = now - timedelta(hours=6)
                WT.cycle(cam, a, state)                        # first look at the sizes
                WT.cycle(cam, a, state)                        # sizes unchanged: one batch
            self.assertEqual(len(batches), 1)
            got = sorted(Path(x).name for x in batches[0])
            self.assertEqual(got, names[-WT.WCFG["max_batch"]:])      # the newest ones


class MultiDayCatchupTests(unittest.TestCase):
    """A catch-up reads every day back to its start, today first, one older batch per cycle, and ends with no backlog."""
    def setUp(self):
        from types import SimpleNamespace
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.cam = self.t / "cam"
        self.now = datetime.now().replace(microsecond=0)
        self.a = SimpleNamespace(lookback=90, settle=45, dry_run=False)
        self.batches, self.sends = [], []

        def fake_run(*args, **kw):
            if "--files-from" in args:
                clips = [Path(x) for x in Path(args[3]).read_text().split()]
                self.batches.append(sorted(c.parent.name for c in clips))
                for c in clips:                                    # as the reader does: index what it read
                    idx = self.t / "frames" / c.parent.name / "index.csv"
                    idx.parent.mkdir(parents=True, exist_ok=True)
                    idx.write_text("clip,plate\n" + c.name + ",ABC1234\n")
            return SimpleNamespace(returncode=0, stderr="", stdout="")
        self.patches = [mock.patch.object(WT, "night", return_value=False),
                        mock.patch.object(WT, "db_frames", side_effect=lambda cam, day: self.t / "frames" / day.isoformat()),
                        mock.patch.object(WT, "run", side_effect=fake_run),
                        mock.patch.object(WT, "check_matches", side_effect=lambda f, n, send, label="": self.sends.append((f.name, send))),
                        mock.patch.object(WT, "merge_duplicates"),
                        mock.patch.object(W, "HOME", self.t / "home")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def clip(self, day, name="10.00.00-10.00.20[M][0@0][0].dav"):
        from datetime import timedelta
        d = self.cam / (self.now.date() - timedelta(days=day)).isoformat()
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"x")

    def test_old_days_are_read_one_batch_per_cycle_and_send_no_alerts(self):
        from datetime import timedelta
        for day in (3, 4):
            self.clip(day)
        state = {"sizes": {}, "catchup_from": self.now - timedelta(days=5)}
        self.assertTrue(WT.cycle(self.cam, self.a, state))         # first look at the sizes: backlog seen
        self.assertEqual(self.batches, [])
        self.assertTrue(WT.cycle(self.cam, self.a, state))         # one batch, the newer old day; the other waits
        d3, d4 = ((self.now.date() - timedelta(days=k)).isoformat() for k in (3, 4))
        self.assertEqual(self.batches, [[d3]])
        self.assertEqual(self.sends, [(d3, False)])                # older than yesterday: indexed, no alert
        WT.cycle(self.cam, self.a, state)
        self.assertEqual(self.batches, [[d3], [d4]])

    def test_without_catchup_only_today_and_yesterday(self):
        self.clip(3)
        state = {"sizes": {}}
        self.assertFalse(WT.cycle(self.cam, self.a, state))
        self.assertFalse(WT.cycle(self.cam, self.a, state))
        self.assertEqual(self.batches, [])

    def test_no_backlog_when_old_clips_are_done(self):
        from datetime import timedelta
        self.clip(2)
        frames = self.t / "frames" / (self.now.date() - timedelta(days=2)).isoformat()
        frames.mkdir(parents=True)
        (frames / "index.csv").write_text("clip,plate\n10.00.00-10.00.20[M][0@0][0].dav,ABC1234\n")
        state = {"sizes": {}, "catchup_from": self.now - timedelta(days=3)}
        self.assertFalse(WT.cycle(self.cam, self.a, state))

    def test_catchup_is_saved_loaded_and_ended(self):
        from datetime import timedelta
        frm = (self.now - timedelta(days=2)).replace(second=0)
        state = {}
        WT.begin_catchup(state, frm, 1000.0)
        self.assertEqual((W.HOME / WT.CATCHUP_FILE).read_text().strip(), frm.isoformat(timespec="minutes"))
        WT.begin_catchup(state, frm + timedelta(hours=1), 1000.0)  # a later start does not shorten it
        self.assertEqual(state["catchup_from"], frm)
        fresh = {}
        WT.load_catchup(fresh)                                     # as after a restart
        self.assertEqual(fresh["catchup_from"], frm)
        WT.end_catchup(fresh, "no clips left")
        self.assertIsNone(fresh["catchup_from"])
        self.assertFalse((W.HOME / WT.CATCHUP_FILE).exists())
        (W.HOME / WT.CATCHUP_FILE).write_text("not a date\n")
        WT.load_catchup(fresh)                                     # a bad file is ignored
        self.assertIsNone(fresh["catchup_from"])


class DeniedRestartTests(unittest.TestCase):
    """PermissionError on the share for denied_restart_seconds: one alert, restart the labels, exit for launchd."""
    def test_restart_only_after_the_threshold(self):
        from unittest import mock
        limit = WT.WCFG["denied_restart_seconds"]
        state = {}
        with mock.patch.object(W, "notify") as notify, mock.patch.object(WT.subprocess, "run") as run, \
             mock.patch.dict(WT.WCFG, {"restart_labels": ["com.example.lpr-review"]}):
            WT.denied(state, PermissionError(1, "Operation not permitted"), 1000.0)
            WT.denied(state, PermissionError(1, "Operation not permitted"), 1000.0 + limit - 1)
            notify.assert_not_called()
            WT.denied(state, OSError(5, "Input/output error"), 1000.0 + limit)     # another error resets the clock
            self.assertIsNone(state["denied_since"])
            WT.denied(state, PermissionError(1, "Operation not permitted"), 2000.0)
            with self.assertRaises(SystemExit):
                WT.denied(state, PermissionError(1, "Operation not permitted"), 2000.0 + limit)
            notify.assert_called_once()
            self.assertIn("com.example.lpr-review", run.call_args[0][0][-1])

    def test_switched_off(self):
        from unittest import mock
        state = {}
        with mock.patch.dict(WT.WCFG, {"denied_restart_seconds": 0}), mock.patch.object(W, "notify") as notify:
            WT.denied(state, PermissionError(1, "x"), 0.0)
            WT.denied(state, PermissionError(1, "x"), 1e9)
            notify.assert_not_called()


class SleepNoteTests(unittest.TestCase):
    """check_sleep(): a gap in the monotonic clock is sleep; a long batch is not."""
    def test_note_and_catchup_only_after_a_long_sleep(self):
        from unittest import mock
        state = {}
        with tempfile.TemporaryDirectory() as t, mock.patch.object(W, "HOME", Path(t)), \
             mock.patch.object(W, "notify") as notify:
            self.assertEqual(WT.check_sleep(state, 1_000_000.0, 50.0), 0)            # first loop: nothing to compare
            self.assertEqual(WT.check_sleep(state, 1_003_600.0, 3650.0), 0)          # an hour-long batch: both clocks moved
            self.assertEqual(WT.check_sleep(state, 1_003_660.0 + 600, 3710.0), 0)    # 10 min asleep: below the limit
            notify.assert_not_called()
            self.assertEqual(WT.check_sleep(state, 1_004_260.0 + 7200, 3710.0), 120)  # 2 hours asleep
            notify.assert_called_once()
            self.assertIn("Mac was asleep", notify.call_args[0][0])
            self.assertEqual(state["catchup_from"], datetime.fromtimestamp(1_004_260.0) - __import__("datetime").timedelta(minutes=30))
            self.assertTrue((Path(t) / WT.CATCHUP_FILE).exists())

    def test_switched_off_and_failed_note_never_raises(self):
        from unittest import mock
        with mock.patch.object(W, "notify", side_effect=OSError("offline")), tempfile.TemporaryDirectory() as t, \
             mock.patch.object(W, "HOME", Path(t)):
            state = {"clock": (0.0, 0.0)}
            self.assertEqual(WT.check_sleep(state, 7200.0, 0.0), 120)                # note fails, sleep still handled
            with mock.patch.dict(WT.WCFG, {"sleep_note_minutes": 0}):
                self.assertEqual(WT.check_sleep({"clock": (0.0, 0.0)}, 7200.0, 0.0), 0)


class ShareHeartbeatTests(unittest.TestCase):
    def test_heartbeat_is_written_throttled_and_never_raises(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as t:
            wd = Path(t) / "data" / "watchdog"
            with mock.patch.object(WT, "watchdog_dir", return_value=wd):
                state = {}
                WT.share_beat(state, Path(t) / "cam", now=1000.0)
                first = (wd / "mac_heartbeat").read_text()
                WT.share_beat(state, Path(t) / "cam", now=1010.0)                   # too soon: unchanged
                self.assertEqual((wd / "mac_heartbeat").read_text(), first)
                WT.share_beat(state, Path(t) / "cam", now=1000.0 + WT.WCFG["share_heartbeat_seconds"])
                self.assertNotEqual((wd / "mac_heartbeat").read_text(), first)
            with mock.patch.object(WT, "watchdog_dir", return_value=Path("/nonexistent-root/watchdog")):
                WT.share_beat({}, Path(t) / "cam", now=5000.0)                     # cannot write: no exception


class InstallWatchdogTests(unittest.TestCase):
    def test_install_copies_script_and_owner_only_secrets(self):
        import contextlib, io, stat
        from unittest import mock
        with tempfile.TemporaryDirectory() as t:
            wd = Path(t) / "watchdog"
            with mock.patch.object(WT, "watchdog_dir", return_value=wd), mock.patch.object(W, "topic", return_value="lpr-secret"), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                WT.install_watchdog(Path(t) / "cam", "/volume1/share/cam")
            self.assertIn("/volume1/share/cam", out.getvalue())
            self.assertTrue((wd / "lpr_watchdog.sh").read_text().startswith("#!/bin/bash"))
            self.assertEqual((wd / "ntfy_topic").read_text().strip(), "lpr-secret")
            for name in ("ntfy_topic", "ntfy_server"):
                self.assertEqual(stat.S_IMODE((wd / name).stat().st_mode), 0o600)
            with mock.patch.object(WT, "watchdog_dir", return_value=wd), mock.patch.object(W, "topic", return_value=None):
                with self.assertRaises(SystemExit):
                    WT.install_watchdog(Path(t) / "cam")


@unittest.skipUnless(__import__("shutil").which("bash"), "needs bash")
class NasWatchdogScriptTests(unittest.TestCase):
    """The shell script itself, against fake folders. No ntfy topic, so it only writes watchdog.log."""
    def setUp(self):
        from importlib import resources
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.wd, self.cam = t / "watchdog", t / "cam"
        self.wd.mkdir()
        (self.wd / "lpr_watchdog.sh").write_bytes(resources.files("lpr_dav_ocr").joinpath("nas_watchdog.sh").read_bytes())
        self.day = self.cam / datetime.now().strftime("%Y-%m-%d")
        self.day.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_dog(self, **env):
        import os, subprocess
        e = dict(os.environ, LPR_DAY_FROM="0", LPR_DAY_TO="24", **env)
        subprocess.run(["bash", str(self.wd / "lpr_watchdog.sh"), str(self.cam)], env=e, check=True, capture_output=True)
        p = self.wd / "watchdog.log"
        return p.read_text().splitlines() if p.exists() else []

    def age(self, path, seconds):
        import os, time
        path.touch()
        os.utime(path, (time.time() - seconds, time.time() - seconds))

    def test_alerts_once_when_the_watcher_stops_and_once_when_it_resumes(self):
        self.age(self.wd / "mac_heartbeat", 3600)                 # an hour without the watcher
        self.age(self.day / "10.00.00-10.00.20[M][0@0][0].dav", 60)
        self.assertEqual(len(self.run_dog()), 1)
        self.assertIn("clips not being processed", self.run_dog()[0])
        self.assertEqual(len(self.run_dog()), 1)                  # no repeat
        self.age(self.wd / "mac_heartbeat", 10)
        log = self.run_dog()
        self.assertEqual(len(log), 2)
        self.assertIn("processing resumed", log[1])

    def test_quiet_camera_by_day(self):
        self.age(self.wd / "mac_heartbeat", 10)
        self.age(self.day / "06.00.00-06.00.20[M][0@0][0].dav", 4 * 3600)
        log = self.run_dog()
        self.assertEqual(len(log), 1)
        self.assertIn("no new clips from the camera", log[0])

    def test_quiet_when_all_is_well_and_usage_error_without_camera(self):
        import subprocess
        self.age(self.wd / "mac_heartbeat", 10)
        self.age(self.day / "10.00.00-10.00.20[M][0@0][0].dav", 60)
        self.assertEqual(self.run_dog(), [])
        r = subprocess.run(["bash", str(self.wd / "lpr_watchdog.sh")], capture_output=True)
        self.assertEqual(r.returncode, 2)
