import json
import os

from station import logger
from station.prototypes.fs_paths import write_atomic

AVAILABILITY_FLAG_NAME = "availability.json"
DEFAULT_AVAILABILITY_MODE = "passive"
AVAILABILITY_MODES = ("passive", "active")


def availability_flag_path(storage_dir):
    return os.path.join(storage_dir, AVAILABILITY_FLAG_NAME)


def load_availability_mode(storage_dir):
    path = availability_flag_path(storage_dir)
    if not os.path.isfile(path):
        return DEFAULT_AVAILABILITY_MODE
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError as exc:
        logger.info("availability flag unreadable path=%s error=%s", path, exc)
        return DEFAULT_AVAILABILITY_MODE
    if not raw.strip():
        return DEFAULT_AVAILABILITY_MODE
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.info("availability flag unreadable path=%s error=%s", path, exc)
        return DEFAULT_AVAILABILITY_MODE
    if not isinstance(data, dict):
        return DEFAULT_AVAILABILITY_MODE
    mode = str(data.get("mode") or "").strip().lower()
    if mode in AVAILABILITY_MODES:
        return mode
    return DEFAULT_AVAILABILITY_MODE


def save_availability_mode(storage_dir, mode):
    chosen = (mode or "").strip().lower()
    if chosen not in AVAILABILITY_MODES:
        chosen = DEFAULT_AVAILABILITY_MODE
    write_atomic(
        availability_flag_path(storage_dir),
        json.dumps({"mode": chosen}) + "\n",
    )
    return chosen
