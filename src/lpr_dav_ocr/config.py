"""Configuration: defaults, a TOML file, then environment overrides.

Precedence (lowest to highest): built-in defaults, config file, environment, command-line flags.
The config file is looked up at $LPR_CONFIG, then ~/.config/lpr-dav-ocr/config.toml. If neither
exists the defaults apply. `config/config.example.toml` in the repository documents every key.

Nothing in this module touches the network or the camera share.
"""
import copy
import os
import tomllib
from pathlib import Path

# Words printed on plates or vehicles that are never the plate: the state names (without spaces, as the reader returns them),
# clipped misreads of them seen in real data, and a delivery company.
STATE_NAMES = (
    "ALABAMA", "ALASKA", "ARIZONA", "ARKANSAS", "CALIFORNIA", "COLORADO", "CONNECTICUT", "DELAWARE", "FLORIDA", "GEORGIA",
    "HAWAII", "IDAHO", "ILLINOIS", "INDIANA", "IOWA", "KANSAS", "KENTUCKY", "LOUISIANA", "MAINE", "MARYLAND",
    "MASSACHUSETTS", "MICHIGAN", "MINNESOTA", "MISSISSIPPI", "MISSOURI", "MONTANA", "NEBRASKA", "NEVADA", "NEWHAMPSHIRE",
    "NEWJERSEY", "NEWMEXICO", "NEWYORK", "NORTHCAROLINA", "NORTHDAKOTA", "OHIO", "OKLAHOMA", "OREGON", "PENNSYLVANIA",
    "RHODEISLAND", "SOUTHCAROLINA", "SOUTHDAKOTA", "TENNESSEE", "TEXAS", "UTAH", "VERMONT", "VIRGINIA", "WASHINGTON",
    "WESTVIRGINIA", "WISCONSIN", "WYOMING",
)
NOT_PLATE_TEXTS = STATE_NAMES + (
    "NEWYO", "NEWYOR", "NEWYORE", "EWYORK", "EWYOR", "WYORK", "NEWJERSE", "EWJERSEY", "JERSEY", "ERSEY", "SLAND",
    "FEDEX", "FEDEXCOM",
)

DEFAULTS = {
    "paths": {
        # Local, per-user state: OCR models, watchlist, notification topic, logs, caches.
        # Keep it on a local disk. It holds secrets (the notification topic) and the watchlist.
        "home": "~/.lpr-ocr",
        # Folder that contains one YYYY-MM-DD folder per day of .dav clips.
        "camera_dir": "",
        # Where frames, indexes, labels and reports are written. Empty means: a folder named
        # db_<camera folder name> next to the camera folder if it exists, else ~/lpr-data.
        "data_root": "",
    },
    "camera": {
        "frame_width": 1920,
        "frame_height": 1080,
        "fps": 30,
        # Rotate frames counter-clockwise by this many degrees before OCR (0 disables). For a fixed
        # camera the plates share a tilt; measure it on your own footage (see docs/configuration.md).
        "tilt_degrees": 20.0,
        # Burned-in overlays (timestamp, channel label) as fractions of the frame: x0, y0, x1, y1.
        # They are blanked before OCR and ignored by motion detection.
        "overlays": [[0.66, 0.02, 0.97, 0.10], [0.0, 0.88, 0.12, 1.0]],
        # If you moved the overlay on the camera: [[camera.overlay_changes]] entries with `from` (camera clock,
        # "YYYY-MM-DDTHH:MM:SS") and `overlays`. Clips that start at or after `from` use those boxes.
        "overlay_changes": [],
    },
    "pipeline": {
        "det_side": 640,
        "min_conf": 0.80,
        "plate_regex": "[A-Z0-9]{5,8}",
        "max_segments": 6,
        "max_frames": 16,
        "stride": 2,
        "workers": 3,
        "stop_conf": 0.98,
        "stop_hits": 2,
        "min_frames": 4,
        "fallback_segments": 2,
        "fallback_frames": 6,
        "min_motion": 3.0,
        "motion_k": 6.0,
        "pad": 2,
    },
    "review": {
        "port": 8770,
        # A plate with confidence at or above this, both passes agreeing, and an OK shape skips the
        # review queue. Validate on your own labels before relying on it (docs/accuracy.md).
        "auto_accept_conf": 0.99,
        "recent_days": 30,
        # A read whose text region is wider than this (length / height) is auto-rejected as not plate-shaped. US plates
        # are about 2. 0 switches it off. Validate on your own labels (lpr score prints the precision).
        "reject_aspect": 3.5,
        # Size of the "Most valuable first" queue: the unreviewed plates whose label changes the results most.
        "value_queue": 40,
        # A plate that has a vehicle in the local ticket index is auto-accepted from this confidence when both passes agree and
        # the shape is plate-like (see docs/review-ui.md). 0 turns it off. confirmed_days: how far either side of a sighting a
        # plate whose vehicle you confirmed by eye vouches for other sightings of it.
        "record_accept_conf": 0.97,
        "confirmed_days": 365,
        # Exact texts that are printed on plates but are never the plate itself, such as the state banner. A read of one is
        # never auto-approved, and is auto-rejected unless the second pass found plate-shaped text elsewhere in the frame.
        "not_plate_texts": list(NOT_PLATE_TEXTS),
    },
    "watch": {
        "poll_seconds": 60,
        "lookback_minutes": 90,
        "settle_seconds": 45,
        "cooldown_seconds": 600,
        # Day and night. From night_start to night_end (local hours) a batch runs night_workers workers at normal priority and the
        # watcher also catches up on clips from the last night_lookback_minutes. The rest of the day it runs `workers`
        # workers on day_threads threads each at nice day_nice, so the laptop stays cool, and the weekly vehicle refresh waits for night.
        # night_start = night_end switches the schedule off (always the day settings).
        "workers": 1,
        "day_threads": 2,
        "day_nice": 10,
        "night_start": 21,
        "night_end": 7,
        "night_workers": 2,
        "night_lookback_minutes": 840,
        # Share drops. While the camera folder is missing, remount the share every remount_seconds once its SMB port answers
        # (macOS keychain login, as Finder's Connect to Server; 0 switches it off). When it returns after an outage, also read the
        # clips that arrived meanwhile, on every day back to the drop, until none is left; catchup_hours is a safety limit
        # (0 switches catch-up off). A batch holds at most max_batch clips, newest first.
        "remount_seconds": 120,
        "catchup_hours": 168,
        "max_batch": 60,
        # PermissionError on the share for denied_restart_seconds (seen after a Homebrew Python update): alert, kickstart the
        # launchd labels in restart_labels, and exit so launchd starts the watcher on the current Python. 0 switches it off.
        "denied_restart_seconds": 600,
        "restart_labels": [],
        # After the Mac slept sleep_note_minutes or more: one "Mac was asleep" ntfy note and a catch-up (0 = off).
        "sleep_note_minutes": 20,
        # Write <data_root>/watchdog/mac_heartbeat this often, for the NAS watchdog (`lpr watch --install-watchdog`; 0 = off).
        "share_heartbeat_seconds": 300,
        # After each batch, merge duplicate sightings of one plate (same plate within dedupe_window seconds, or a
        # misread of it in the same clip): the clearer frame is kept, the others go to <data_root>/trash. See `lpr dedupe`.
        "dedupe": True,
        "dedupe_window": 30,
        # About this often, refresh the current fiscal year of the local vehicle index (`lpr vehicles`) in the background,
        # if the index exists. 0 switches it off.
        "vehicles_refresh_days": 7,
        # Once a day (02:00 to 06:00), free disk space in the background: rewrite color-channel frames as gray (lossless),
        # trim the image cache and logs, compact the vehicle index. 0 switches it off. See `lpr cleanup`.
        "cleanup_days": 1,
        "cache_mb": 1024,
        # Delete frames that `lpr dedupe` merged away once they are this many days old. 0 keeps them until you purge them.
        "trash_keep_days": 0,
        # Delete full frames older than this many days, after saving a crop of the plate in <data_root>/plates. Frames that
        # match the watchlist, that you corrected or marked gold, and frames with no plate outline stay. 0 keeps all.
        "frame_keep_days": 0,
    },
    "ntfy": {
        "enabled": True,
        "server": "https://ntfy.sh/",
        # File holding the topic name. Created by `lpr watch --init`. Treat it as a password.
        "topic_file": "{home}/ntfy_topic",
    },
}


def _merge(base, extra):
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def config_path(env=None):
    env = os.environ if env is None else env
    if env.get("LPR_CONFIG"):
        return Path(env["LPR_CONFIG"]).expanduser()
    return Path.home() / ".config" / "lpr-dav-ocr" / "config.toml"


def load(path=None, env=None):
    """Return the effective configuration as a nested dict, with paths expanded."""
    env = os.environ if env is None else env
    cfg = copy.deepcopy(DEFAULTS)
    p = Path(path) if path else config_path(env)
    if p.is_file():
        with p.open("rb") as f:
            _merge(cfg, tomllib.load(f))
    # environment overrides for the settings people most often need to change
    if env.get("LPR_HOME"):
        cfg["paths"]["home"] = env["LPR_HOME"]
    if env.get("LPR_CAMERA_DIR"):
        cfg["paths"]["camera_dir"] = env["LPR_CAMERA_DIR"]
    if env.get("LPR_DATA_ROOT"):
        cfg["paths"]["data_root"] = env["LPR_DATA_ROOT"]
    home = Path(cfg["paths"]["home"]).expanduser()
    cfg["paths"]["home"] = str(home)
    for k in ("camera_dir", "data_root"):
        if cfg["paths"][k]:
            cfg["paths"][k] = str(Path(cfg["paths"][k]).expanduser())
    cfg["ntfy"]["topic_file"] = str(Path(cfg["ntfy"]["topic_file"].replace("{home}", str(home))).expanduser())
    return cfg


def home(cfg=None):
    return Path((cfg or load())["paths"]["home"])


def data_root(cfg=None, clip=None):
    """Resolve the data root. `clip` (a path to a .dav inside <camera>/<date>/) is used to find the
    sibling db_<camera> folder when neither data_root nor camera_dir is configured."""
    cfg = cfg or load()
    if cfg["paths"]["data_root"]:
        return Path(cfg["paths"]["data_root"])
    cam = Path(cfg["paths"]["camera_dir"]) if cfg["paths"]["camera_dir"] else (Path(clip).resolve().parent.parent if clip else None)
    if cam is not None:
        sibling = cam.parent / f"db_{cam.name}"
        if sibling.is_dir():
            return sibling
    return Path.home() / "lpr-data"


def frames_dir(cfg, day, clip=None):
    """<data_root>/frames/<day>."""
    return data_root(cfg, clip) / "frames" / day
