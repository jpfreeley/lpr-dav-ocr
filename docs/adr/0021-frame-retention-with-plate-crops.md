# ADR 0021: Delete old full frames, keep a plate crop

- Status: Accepted
- Date: 2026-12-21

## Context

Gray PNG storage ([ADR 0017](0017-lossless-gray-storage-and-nightly-cleanup.md)) slowed the growth of the frame folder but
did not stop it: on the author's data, full frames still add about 0.6 GB a day, with no upper limit. Most of a full frame
is road and car body. What later work needs from an old sighting is the plate text (already in `index.csv`), the label, and
the plate pixels. Until now a plate crop existed only for frames that were reviewed, so deleting a frame would also have
lost the only image of most plates.

## Decision

An opt-in `retention` step of `lpr cleanup` (`watch.frame_keep_days`, default 0 = keep all) deletes full frames from day
folders older than N days. For each frame it first writes a lossless crop of the plate outline (and of the second read's
outline, if any) with a margin of half an outline on each side to `<data_root>/plates/<date>/`, reads it back and compares
every pixel, and appends its position and the frame size to `crops.csv` with an fsync. Only then is the frame deleted.

Full frames stay when:

- any read of the frame, or your correction, matches the watchlist (exact or one wrong character);
- you corrected the read, or the frame is the gold standard of a plate;
- no crop can be made (not in `index.csv`, no second pass, or no outline).

If `labels.jsonl`, `gold.jsonl` or the watchlist cannot be parsed, the step deletes nothing. The review server answers a
request for a deleted frame with a frame-sized dark image that has the crop in its original place, so outlines and zoom
still line up. A one-line summary per run goes to `<home>/logs/retention.log`, because the watcher starts the cleanup with
its output discarded.

## Consequences

- The frame folder levels off at about N days of frames plus a few kilobytes per plate.
- Context around old plates (the vehicle, the scene) is gone for good. A plate added to the watchlist later does not
  bring back frames that were already deleted.
- Labels marked correct keep only their crop. Corrected and gold frames keep the full frame, because those are the cases
  someone may want to look at again.
- The step reads each old frame once over the share. The first run on a large backlog is slow (about 17 minutes for
  31,000 frames on the author's NAS); after that it handles one day a night.

## Alternatives considered

- **JPEG for old frames.** Still rejected (ADR 0017): it degrades the frames that are kept.
- **Delete with no crop.** Loses the only image of unreviewed plates.
- **Move to the trash first.** Doubles the time the data is kept and adds a second purge to forget about.
