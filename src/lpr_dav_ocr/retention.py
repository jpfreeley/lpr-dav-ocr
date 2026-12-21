"""Delete full frames older than N days, after saving a crop of the plate. Used by cleanup.py (step `retention`).

Kept forever: index.csv and second_pass.csv (the plate list), every label, <root>/crops (training crops), and the crops made here:
  <root>/plates/<day>/<image>      the plate with a margin, same file name as the frame, lossless
  <root>/plates/<day>/crops.csv    image,x,y,w,h,frame_w,frame_h: where the crop sat in the frame
The full frame also stays when:
  - it matches a watchlist plate (exact or one wrong character, in any read of it or in your correction)
  - you corrected its read, or it is the gold standard of a plate
  - no crop can be made: not in index.csv, no second pass yet, or no plate outline
A frame is deleted only after its crop was written, read back and found identical, and its crops.csv row is on disk.
If a list that protects frames cannot be read, nothing is deleted.
"""
import csv
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

FIELDS = ("image", "x", "y", "w", "h", "frame_w", "frame_h")


def _jsonl(path):
    """All rows; [] when the file does not exist. A bad line raises, so the caller deletes nothing."""
    if not path.exists():
        return []
    with path.open() as f:
        return [json.loads(line) for line in f if line.strip()]


def _csv(path):
    if not path.exists():
        return {}
    with path.open(newline="") as f:
        return {r["image"]: r for r in csv.DictReader(f) if r.get("image")}


def protected(root):
    """(images you corrected or marked gold, {image: corrected text})"""
    lab = Path(root) / "labels"
    if not lab.is_dir():
        raise OSError("labels folder not found")
    labels = {r["image"]: r for r in _jsonl(lab / "labels.jsonl")}              # the last label of a frame counts
    gold = {}
    for r in _jsonl(lab / "gold.jsonl"):
        gold[r["image"]] = bool(r.get("gold"))
    keep = {i for i, r in labels.items() if r.get("verdict") == "fix"} | {i for i, on in gold.items() if on}
    return keep, {i: r.get("truth") or "" for i, r in labels.items()}


def boxes(sp):
    """The plate outline(s) of a second_pass row."""
    out = []
    if sp.get("x0") not in (None, ""):
        out.append([int(sp[k]) for k in ("x0", "y0", "x1", "y1")])
    if sp.get("elsewhere_box"):
        out.append([int(v) for v in sp["elsewhere_box"].split()])
    return out


def rect(bs, fw, fh):
    """(x, y, w, h) around all outlines with a margin of half an outline on each side, inside the frame."""
    x0 = min(b[0] - (b[2] - b[0]) // 2 for b in bs)
    y0 = min(b[1] - (b[3] - b[1]) // 2 for b in bs)
    x1 = max(b[2] + (b[2] - b[0]) // 2 for b in bs)
    y1 = max(b[3] + (b[3] - b[1]) // 2 for b in bs)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(fw, x1), min(fh, y1)
    return x0, y0, x1 - x0, y1 - y0


def save_crop(frame, sp, folder, known):
    """Write and verify the crop of one frame. Returns True when it is safe to delete the frame."""
    import cv2
    import numpy as np
    img = cv2.imread(str(frame), cv2.IMREAD_UNCHANGED)
    if img is None:
        return False
    fh, fw = img.shape[:2]
    x, y, w, h = rect(boxes(sp), fw, fh)
    if w < 8 or h < 8:
        return False
    crop = img[y:y + h, x:x + w]
    ok, buf = cv2.imencode(".png", crop, [cv2.IMWRITE_PNG_COMPRESSION, 9])
    if not ok:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / frame.name
    tmp = dst.with_suffix(".tmp")
    with tmp.open("wb") as f:
        f.write(buf.tobytes())
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dst)
    back = cv2.imread(str(dst), cv2.IMREAD_UNCHANGED)
    if back is None or not np.array_equal(back, crop):
        return False
    row = dict(zip(FIELDS, [frame.name] + [str(v) for v in (x, y, w, h, fw, fh)]))
    if known.get(frame.name) != row:
        p = folder / "crops.csv"
        new = not p.exists()
        with p.open("a", newline="") as f:
            wr = csv.DictWriter(f, FIELDS)
            if new:
                wr.writeheader()
            wr.writerow(row)
            f.flush()
            os.fsync(f.fileno())
        known[frame.name] = row
    return True


def plan(root, days, watch, match, today=None):
    """(frames to delete as [(path, second_pass row)], {reason kept: count}). `match(reads, watch)` finds watchlist plates."""
    root, today = Path(root), today or date.today()
    cut = (today - timedelta(days=days)).isoformat()                # day folders before this date are old enough
    keep, truth = protected(root)
    go, kept = [], dict(watchlist=0, corrected_or_gold=0, no_crop=0)
    base = root / "frames"
    for d in sorted(base.iterdir()):
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", d.name) or d.name >= cut:
            continue
        idx, sp = _csv(d / "index.csv"), _csv(d / "second_pass.csv")
        for p in sorted(d.glob("*.png")):
            r, s = idx.get(p.name), sp.get(p.name)
            if p.name in keep:
                kept["corrected_or_gold"] += 1
            elif not r or not s or not boxes(s):
                kept["no_crop"] += 1
            elif match([r["plate"], *(r.get("variants") or "").split("|"), s.get("plate2"), s.get("plate3"), s.get("elsewhere"), truth.get(p.name)], watch):
                kept["watchlist"] += 1
            else:
                go.append((p, s))
    return go, kept


def composite(root, day, name, rows):
    """PNG bytes of a dark frame with the kept crop in its place, or None. For the review page, once the frame is gone."""
    r = rows.get(name)
    p = Path(root) / "plates" / day / name
    if not r or not p.is_file():
        return None
    import cv2
    import numpy as np
    crop = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
    if crop is None:
        return None
    x, y, fw, fh = (int(r[k]) for k in ("x", "y", "frame_w", "frame_h"))
    out = np.full((fh, fw), 40, np.uint8)
    ty = 40 if y > 60 else fh - 20
    cv2.putText(out, "Full frame deleted (retention). Plate crop kept.", (20, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.8, 190, 2, cv2.LINE_AA)
    out[y:y + crop.shape[0], x:x + crop.shape[1]] = crop          # after the note, so the note never covers the plate
    ok, buf = cv2.imencode(".png", out)
    return buf.tobytes() if ok else None


def watchlist_entries(home):
    """The watchlist in <home>, read the same way as the watcher reads it."""
    from . import watchlist as WL
    p = Path(home) / "watchlist.csv"
    if not p.exists():
        return []
    with p.open(newline="") as f:
        return [dict(plate=WL.norm(r["plate"]), nickname=r.get("nickname", ""), added=r.get("added", "")) for r in csv.DictReader(f) if WL.norm(r.get("plate", ""))]


def note(home, text):
    """One line per run in logs/retention.log: the watcher starts cleanup with its output thrown away."""
    d = Path(home) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    with (d / "retention.log").open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
