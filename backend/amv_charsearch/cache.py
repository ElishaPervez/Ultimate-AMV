"""Cache keys and folders for character search.

The keys follow the Rust shell exactly so both sides name the same files:
- content_fingerprint() matches downloads.rs content_fingerprint (size salt
  plus three 64 KB windows, SHA-256), so a renamed or copied episode keeps
  its cache.
- short_stable_id() matches downloads.rs short_stable_id (64-bit FNV-1a with
  a 0xff separator per part, first 10 hex characters).

Layout under <state dir>\\character_search\\<fingerprint>\\:
  frames-<sampleKey>\\<clipKey>.json and <clipKey>_<n>.jpg
  cutouts-<detectorKey>\\<clipKey>.json
  numbers-<matcher>-<numbersKey>\\<clipKey>.npz
  scores-<matcher>-<numbersKey>\\<referenceKey>.jsonl
  faces-<facesKey>\\<clipKey>.json and done.json (the "no face visible" check, faces.py)
"""

import hashlib
import json
import os
from pathlib import Path

CACHE_VERSION = "charsearch-v1"
_FNV_OFFSET = 0xCBF29CE484222325
_FNV_PRIME = 0x100000001B3
_MASK = 0xFFFFFFFFFFFFFFFF
_SAMPLE = 64 * 1024


def short_stable_id(parts):
    value = _FNV_OFFSET
    for part in parts:
        for byte in str(part).encode("utf-8"):
            value ^= byte
            value = (value * _FNV_PRIME) & _MASK
        value ^= 0xFF
        value = (value * _FNV_PRIME) & _MASK
    return f"{value:016x}"[:10]


def content_fingerprint(path):
    path = Path(path)
    size = path.stat().st_size
    hasher = hashlib.sha256()
    hasher.update(size.to_bytes(8, "little"))
    with path.open("rb") as handle:
        if size <= _SAMPLE * 3:
            hasher.update(handle.read())
        else:
            for offset in (0, size // 2, size - _SAMPLE):
                handle.seek(offset)
                hasher.update(handle.read(_SAMPLE))
    return hasher.hexdigest()


def clip_key(start, end):
    """Same idea as preview.rs: a clip is named by its time range only."""
    return short_stable_id([f"{float(start):.3f}", f"{float(end):.3f}", "charsearch-clip"])


def settings_key(*parts):
    """Hash any JSON-able settings into a short folder key."""
    encoded = [json.dumps(part, sort_keys=True, separators=(",", ":")) for part in parts]
    return short_stable_id([*encoded, CACHE_VERSION])


def default_root():
    from amv_audio.config import STATE_DIR

    return Path(STATE_DIR) / "character_search"


def atomic_write_bytes(path, data, durable=False):
    """Write to a temporary name, then rename over the target, so a reader
    never sees half a file. durable=True also forces the bytes onto the disk
    before the rename, so a power cut cannot leave a renamed but empty file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.part")
    with temp.open("wb") as handle:
        handle.write(data)
        if durable:
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(temp, path)


def atomic_write_json(path, payload, durable=False):
    atomic_write_bytes(path, json.dumps(payload, indent=1).encode("utf-8"), durable=durable)


def read_json(path):
    """The file's JSON, or None when it is missing, empty, cut short or not
    text (a power cut can leave a renamed file empty or full of zero bytes:
    such a file is treated as missing, so the work is simply done again)."""
    try:
        return json.loads(Path(path).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None


def is_complete_jpeg(path):
    """True when the file starts and ends like a whole JPEG. A still cut off
    or zeroed by a power cut fails this (checked by reading 4 bytes, not by
    decoding the picture)."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(2)
            handle.seek(0, os.SEEK_END)
            if handle.tell() < 4:
                return False
            handle.seek(-2, os.SEEK_END)
            tail = handle.read(2)
    except OSError:
        return False
    return head == b"\xff\xd8" and tail == b"\xff\xd9"


LEFTOVER_AGE = 60.0  # seconds: a temporary file this old belongs to no running write


def remove_leftovers(folder, older_than=LEFTOVER_AGE):
    """Delete the temporary "*.part" files a hard stop left in an episode's
    scan folder (Pause kills a job that does not stop within a moment, and a
    power cut stops everything). A write takes milliseconds, so a temporary
    file older than a minute is never one being written. Returns how many
    were removed."""
    import time

    removed = 0
    limit = time.time() - older_than
    for path in Path(folder).rglob("*.part"):
        try:
            if path.is_file() and path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def remove_file(path):
    """Delete a saved file if it is there (it is redone on the next run)."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
