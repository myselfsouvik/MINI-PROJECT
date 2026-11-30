"""
Storage housekeeping, so a long demo or a week of recording can't fill the disk.

- usage():   size of the database, dog photos, alert photos/clips, recordings
             and free disk space.
- cleanup(): deletes data older than N days: dogs not seen since then (and
             their photos), per-second positions, events and their photos and
             clips, plus photo/clip files nothing points to any more. Zones
             and videos in recordings/ (uploads, captures) are never deleted.
- trim_alerts(): keeps alerts/ under a size cap (oldest photos/clips first).
             On by default (5 GB): a busy camera saves several GB of alerts a day.

Files are only ever deleted inside the storage folder (dogs/ and alerts/).
"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

from backend.db import Database

MIN_DAYS = 1 / 24          # never delete data younger than an hour: the camera may still use it
MANAGED = ("dogs", "alerts")


def _folder_size(folder: Path) -> dict:
    count = total = 0
    for f in folder.rglob("*") if folder.is_dir() else []:
        try:
            if f.is_file():
                total += f.stat().st_size
                count += 1
        except OSError:
            pass                                  # deleted meanwhile (e.g. by the auto-cleaner)
    return {"files": count, "mb": round(total / 1e6, 1)}


def usage(db: Database, storage_dir: Path, media_dir: Path) -> dict:
    storage_dir, media_dir = Path(storage_dir), Path(media_dir)
    db_bytes = sum(p.stat().st_size for p in storage_dir.glob(db.path.name + "*") if p.is_file())
    disk = shutil.disk_usage(storage_dir)
    return {
        "database_mb": round(db_bytes / 1e6, 1),
        "rows": db.counts(),
        "dog_photos": _folder_size(storage_dir / "dogs"),
        "alert_files": _folder_size(storage_dir / "alerts"),
        "captures": _folder_size(media_dir / "captures"),
        "uploads": _folder_size(media_dir / "uploads"),
        "disk_free_gb": round(disk.free / 1e9, 1),
        "disk_used_share": round(disk.used / disk.total, 3),
    }


def _inside(storage_dir: Path, rel: str) -> Path | None:
    """The file for a stored path, only if it is in dogs/ or alerts/ of the storage folder."""
    root = storage_dir.resolve()
    path = (root / rel).resolve()
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None
    return path if len(parts) >= 2 and parts[0] in MANAGED else None


def cleanup(db: Database, storage_dir: Path, days: float, dry_run: bool = False, vacuum: bool = False) -> dict:
    if days < MIN_DAYS:
        raise ValueError(f"days must be at least {MIN_DAYS:.3f} (one hour)")
    storage_dir = Path(storage_dir)
    cutoff = time.time() - days * 86400
    result = db.delete_before(cutoff, dry_run=dry_run)

    candidates = {p for p in (_inside(storage_dir, f) for f in result.pop("files")) if p}
    # Files no row points to (e.g. from a deleted database), if they are old enough too.
    keep = {p for p in (_inside(storage_dir, f) for f in db.referenced_files()) if p}
    for folder in MANAGED:
        for f in (storage_dir / folder).glob("*"):
            if f.is_file() and f.stat().st_mtime < cutoff and f.resolve() not in keep:
                candidates.add(f.resolve())

    freed = removed = 0
    for path in sorted(candidates):
        if not path.is_file():
            continue
        size = path.stat().st_size
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                continue                          # in use (Windows): try again next time
        freed += size
        removed += 1
    if vacuum and not dry_run:
        db.vacuum()
    return {**result, "files": removed, "freed_mb": round(freed / 1e6, 1), "freed_bytes": freed, "days": days,
            "dry_run": dry_run, "cutoff": cutoff}


TRIM_TO = 0.9          # when over the cap, delete down to 90% of it so it isn't trimmed every run
TRIM_MIN_AGE = 120     # seconds: never touch a file this new (a clip may still be being written)


def trim_alerts(db: Database, storage_dir: Path, max_bytes: int, dry_run: bool = False) -> dict:
    """
    Keep the alerts/ folder under `max_bytes` by deleting its oldest photos and
    clips first. The alert rows stay in the history; only their file paths are
    cleared, so the dashboard doesn't show broken images.
    """
    folder = Path(storage_dir) / "alerts"
    files = []
    for f in folder.glob("*") if folder.is_dir() else []:
        try:
            st = f.stat()
        except OSError:
            continue
        if f.is_file():
            files.append((st.st_mtime, st.st_size, f))
    total = sum(size for _, size, _ in files)
    result = {"max_mb": round(max_bytes / 1e6, 1), "before_mb": round(total / 1e6, 1),
              "files": 0, "freed_mb": 0.0, "freed_bytes": 0, "dry_run": dry_run}
    if total <= max_bytes:
        return result

    target, newest_allowed = max_bytes * TRIM_TO, time.time() - TRIM_MIN_AGE
    freed, gone = 0, []
    for mtime, size, f in sorted(files):                  # oldest first
        if total - freed <= target or mtime > newest_allowed:
            break
        if not dry_run:
            try:
                f.unlink()
            except OSError:
                continue                                  # in use (Windows): try again next time
        freed += size
        gone.append(f"alerts/{f.name}")
    if gone and not dry_run:
        db.forget_files(gone)
    return {**result, "files": len(gone), "freed_mb": round(freed / 1e6, 1), "freed_bytes": freed}


class AutoCleaner:
    """
    Runs in the background at start and then every `every` seconds:
    cleanup(keep_days) when keep_days is set, and trim_alerts(max_alert_bytes)
    when a size cap is set.
    """

    def __init__(self, db: Database, storage_dir: Path, keep_days: float | None = None,
                 max_alert_bytes: int | None = None, every: float = 600):
        if keep_days is not None and keep_days < MIN_DAYS:
            raise ValueError(f"keep_days must be at least {MIN_DAYS:.3f}")
        if max_alert_bytes is not None and max_alert_bytes <= 0:
            raise ValueError("max_alert_bytes must be positive")
        self.db, self.storage_dir, self.keep_days, self.every = db, Path(storage_dir), keep_days, every
        self.max_alert_bytes = max_alert_bytes
        self.last: dict | None = None
        self.last_trim: dict | None = None
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="auto-cleanup", daemon=True)

    def start(self) -> "AutoCleaner":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self.keep_days is not None:
                    self.last = cleanup(self.db, self.storage_dir, self.keep_days)
                if self.max_alert_bytes is not None:
                    self.last_trim = trim_alerts(self.db, self.storage_dir, self.max_alert_bytes)
                self.last_error = None
            except Exception as e:                # keep the server running whatever happens
                self.last_error = str(e)
            self._stop.wait(self.every)
