import csv
import json
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import numpy as np

from lpr_dav_ocr import cleanup as C
from lpr_dav_ocr import retention as R

try:
    import cv2
    HAVE_CV2 = True
except ImportError:
    HAVE_CV2 = False

OLD, NEW = "2026-01-10", "2026-04-20"
TODAY = date(2026, 4, 21)                       # OLD is 101 days back, NEW one day


def frame(seed):
    rng = np.random.default_rng(seed)
    return (rng.random((120, 200)) * 255).astype(np.uint8)


def write_day(root, day, plates, outline=True):
    """plates: [(time, plate)]. Writes the frames, index.csv and second_pass.csv. Returns the image names."""
    d = root / "frames" / day
    d.mkdir(parents=True)
    names = []
    with (d / "index.csv").open("w", newline="") as fi, (d / "second_pass.csv").open("w", newline="") as fs:
        wi = csv.writer(fi)
        wi.writerow(["clip", "plate", "conf", "frame", "variants", "image"])
        ws = csv.writer(fs)
        ws.writerow(["image", "plate2", "x0", "y0", "x1", "y1", "plate3", "elsewhere", "elsewhere_box"])
        for k, (t, p) in enumerate(plates):
            name = f"{day}_{t}-{t}-{p}_0.99.png"
            cv2.imwrite(str(d / name), frame(k))
            wi.writerow([f"{t}-{t}[M][0@0][0].dav", p, "0.99", "10", p, name])
            ws.writerow([name, p] + ([60, 40, 120, 70] if outline else ["", "", "", ""]) + ["", "", ""])
            names.append(name)
    return names


@unittest.skipUnless(HAVE_CV2, "needs opencv")
class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "root"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        (self.root / "labels").mkdir(parents=True)
        self.old = write_day(self.root, OLD, [("01.00.00", "ABC1234"), ("02.00.00", "WATCH12"), ("03.00.00", "FIXME11"),
                                              ("04.00.00", "GOLD123"), ("05.00.00", "OKAY123")])
        self.new = write_day(self.root, NEW, [("01.00.00", "NEW1234")])
        (self.home / "watchlist.csv").write_text("plate,nickname,added\nWATCH13,x,\n")          # one wrong character
        (self.root / "labels" / "labels.jsonl").write_text(
            json.dumps(dict(image=self.old[2], verdict="fix", truth="FIXME12")) + "\n"
            + json.dumps(dict(image=self.old[4], verdict="ok", truth="OKAY123")) + "\n")
        (self.root / "labels" / "gold.jsonl").write_text(json.dumps(dict(image=self.old[3], gold=True)) + "\n")
        self.pixels = {n: cv2.imread(str(self.root / "frames" / OLD / n), cv2.IMREAD_UNCHANGED) for n in self.old}

    def tearDown(self):
        self.tmp.cleanup()

    def run_step(self, apply=True, days=90, today=TODAY):
        out = []
        C.step_retention(self.root, self.home, apply, days, time.time() + 60, out.append, today)
        return out[-1]

    def left(self, day=OLD):
        return sorted(p.name for p in (self.root / "frames" / day).glob("*.png"))

    def test_off_and_dry_run_delete_nothing(self):
        self.assertIn("off", self.run_step(days=0))
        self.assertIn("would delete 2 of 2", self.run_step(apply=False))
        self.assertEqual(self.left(), sorted(self.old))
        self.assertFalse((self.root / "plates").exists())

    def test_only_old_unprotected_frames_go_and_their_crop_is_exact(self):
        msg = self.run_step()
        self.assertIn("deleted 2 of 2", msg)
        self.assertIn("1 watchlist, 2 corrected or gold", msg)
        self.assertEqual(self.left(), sorted(self.old[1:4]))
        self.assertEqual(self.left(NEW), self.new)
        rows = R._csv(self.root / "plates" / OLD / "crops.csv")
        self.assertEqual(set(rows), {self.old[0], self.old[4]})
        for n in rows:
            r = {k: int(v) for k, v in rows[n].items() if k != "image"}
            self.assertEqual((r["x"], r["y"], r["w"], r["h"], r["frame_w"], r["frame_h"]), (30, 25, 120, 60, 200, 120))
            img = cv2.imdecode(np.frombuffer(R.composite(self.root, OLD, n, rows), np.uint8), cv2.IMREAD_GRAYSCALE)
            want = self.pixels[n]
            self.assertEqual(img.shape, want.shape)
            self.assertTrue(np.array_equal(img[25:85, 30:150], want[25:85, 30:150]))
        self.assertIn("deleted 2 of 2", (self.home / "logs" / "retention.log").read_text())
        self.assertIn("deleted 0 of 0", self.run_step())                     # a second run finds nothing more

    def test_a_day_exactly_at_the_limit_stays(self):
        self.assertIn("deleted 0 of 0", self.run_step(days=101))
        self.assertIn("deleted 2 of 2", self.run_step(days=100))

    def test_an_unreadable_label_file_deletes_nothing(self):
        with (self.root / "labels" / "gold.jsonl").open("a") as f:
            f.write("{broken\n")
        self.assertIn("nothing more deleted", self.run_step())
        self.assertEqual(self.left(), sorted(self.old))

    def test_a_failed_crop_keeps_the_frame(self):
        with mock.patch.object(R, "save_crop", return_value=False):
            self.assertIn("2 crop(s) failed", self.run_step())
        self.assertEqual(self.left(), sorted(self.old))

    def test_frames_without_an_outline_stay(self):
        write_day(self.root, "2026-01-11", [("01.00.00", "NOBOX12")], outline=False)
        self.assertIn("1 no crop", self.run_step())
        self.assertEqual(len(self.left("2026-01-11")), 1)


if __name__ == "__main__":
    unittest.main()
