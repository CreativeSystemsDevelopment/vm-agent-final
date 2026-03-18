"""
APCMS Qdrant Backup Guardian
=============================
Standalone service that protects the memory store from data loss.

Behavior:
1. Monitors the Qdrant SQLite storage for new memory insertions.
2. After 2 minutes of no new memories, creates a backup snapshot.
3. Detects catastrophic wipes (point count drops to 0 when a backup
   with data exists) and automatically restores from the latest backup.
4. Keeps exactly 2 rolling backups — newest replaces oldest.

Run: python apcms_backup.py
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

logging.basicConfig(
    level=getattr(logging, os.environ.get("APCMS_BACKUP_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("apcms.backup")

BASE_DIR = Path(__file__).parent
QDRANT_DIR = BASE_DIR / "data" / "qdrant"
COLLECTION_DIR = QDRANT_DIR / "collection" / "vm_agent_memory"
STORAGE_FILE = COLLECTION_DIR / "storage.sqlite"
BACKUP_DIR = BASE_DIR / "data" / "qdrant_backups"

POLL_INTERVAL = 120         # seconds between checks
QUIET_PERIOD = 120          # seconds of no new memories before backup
BACKUP_SLOTS = 2            # number of rolling backups to keep


def _count_points(db_path: Path) -> int | None:
    """Return the number of points in the Qdrant SQLite store, or None if unreadable."""
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        count = conn.execute("SELECT COUNT(*) FROM points").fetchone()[0]
        conn.close()
        return count
    except Exception as exc:
        log.warning("Could not read point count from %s: %s", db_path, exc)
        return None


def _list_backups() -> list[Path]:
    """Return existing backup directories sorted oldest-first by name (timestamp)."""
    if not BACKUP_DIR.exists():
        return []
    backups = sorted(
        [d for d in BACKUP_DIR.iterdir() if d.is_dir() and d.name.startswith("snap_")],
        key=lambda d: d.name,
    )
    return backups


def _latest_backup_count() -> int:
    """Return the point count from the latest backup, or 0 if none."""
    backups = _list_backups()
    if not backups:
        return 0
    latest_db = backups[-1] / "storage.sqlite"
    count = _count_points(latest_db)
    return count if count is not None else 0


def _create_backup(current_count: int) -> None:
    """Snapshot the entire qdrant data directory into a timestamped backup slot."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"snap_{timestamp}"

    # Copy the collection storage (the critical data)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(STORAGE_FILE, dest / "storage.sqlite")

    # Also copy Qdrant meta.json for completeness
    meta_file = QDRANT_DIR / "meta.json"
    if meta_file.exists():
        shutil.copy2(meta_file, dest / "meta.json")

    log.info("Backup created: %s (%d points)", dest.name, current_count)

    # Enforce backup slot limit — remove oldest
    backups = _list_backups()
    while len(backups) > BACKUP_SLOTS:
        oldest = backups.pop(0)
        shutil.rmtree(oldest)
        log.info("Removed oldest backup: %s", oldest.name)


def _restore_from_latest() -> bool:
    """Restore the Qdrant storage from the latest backup. Returns True on success."""
    backups = _list_backups()
    if not backups:
        log.error("RESTORE FAILED: No backups available")
        return False

    latest = backups[-1]
    backup_db = latest / "storage.sqlite"
    backup_count = _count_points(backup_db)
    if backup_count is None or backup_count == 0:
        log.error("RESTORE FAILED: Latest backup %s is also empty", latest.name)
        # Try the other backup
        if len(backups) > 1:
            latest = backups[-2]
            backup_db = latest / "storage.sqlite"
            backup_count = _count_points(backup_db)
            if backup_count is None or backup_count == 0:
                log.error("RESTORE FAILED: All backups are empty")
                return False
        else:
            return False

    log.warning("RESTORING from backup %s (%d points)", latest.name, backup_count)

    # Ensure collection directory exists
    COLLECTION_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_db, STORAGE_FILE)

    # Restore meta.json if present in backup
    backup_meta = latest / "meta.json"
    if backup_meta.exists():
        shutil.copy2(backup_meta, QDRANT_DIR / "meta.json")

    restored_count = _count_points(STORAGE_FILE)
    log.info("RESTORE COMPLETE: %s points recovered", restored_count)

    # Restart the sidecar so Qdrant reloads the restored SQLite from disk.
    # Without this, Qdrant keeps serving its in-memory (wiped) state.
    try:
        subprocess.run(
            ["sudo", "systemctl", "restart", "apcms.service"],
            check=True, timeout=30,
        )
        log.info("Restarted apcms.service to reload restored data")
    except Exception as exc:
        log.error("Failed to restart apcms.service after restore: %s", exc)

    return True


def main() -> None:
    log.info("APCMS Backup Guardian started")
    log.info("Monitoring: %s", STORAGE_FILE)
    log.info("Backup dir: %s", BACKUP_DIR)
    log.info("Quiet period: %ds, Poll interval: %ds, Slots: %d",
             QUIET_PERIOD, POLL_INTERVAL, BACKUP_SLOTS)

    # Initialize from actual state — don't start blind at 0
    initial_count = _count_points(STORAGE_FILE) or 0
    backup_count = _latest_backup_count()
    if initial_count < backup_count:
        log.error(
            "STARTUP: Live storage has %d points but backup has %d — restoring",
            initial_count, backup_count,
        )
        _restore_from_latest()
        initial_count = _count_points(STORAGE_FILE) or 0

    last_known_count: int = initial_count
    last_change_time: float = time.time()
    backup_made_for_count: int = -1   # track which count we already backed up
    log.info("Starting with %d points in live storage", last_known_count)

    while True:
        try:
            current_count = _count_points(STORAGE_FILE)

            if current_count is None:
                # File doesn't exist or is unreadable
                backup_count = _latest_backup_count()
                if backup_count > 0:
                    log.error("Storage file missing/unreadable but backup has %d points — restoring", backup_count)
                    _restore_from_latest()
                    last_known_count = _count_points(STORAGE_FILE) or 0
                    last_change_time = time.time()
                    backup_made_for_count = -1
                time.sleep(POLL_INTERVAL)
                continue

            # Detect data loss: count decreased (no purge mechanism exists)
            if current_count < last_known_count:
                backup_count = _latest_backup_count()
                if backup_count > current_count:
                    log.error(
                        "DATA LOSS DETECTED: Points dropped from %d to %d! Restoring from backup (%d points)",
                        last_known_count, current_count, backup_count,
                    )
                    _restore_from_latest()
                    current_count = _count_points(STORAGE_FILE) or 0
                    last_change_time = time.time()
                    backup_made_for_count = -1
                else:
                    log.warning(
                        "Count decreased %d → %d but backup only has %d — accepting current state",
                        last_known_count, current_count, backup_count,
                    )

            # Detect new memories
            if current_count != last_known_count:
                if current_count > last_known_count:
                    log.debug("Memory count changed: %d → %d", last_known_count, current_count)
                last_known_count = current_count
                last_change_time = time.time()

            # Create backup after quiet period (only if we have data and haven't already backed up this count)
            elapsed = time.time() - last_change_time
            if (
                elapsed >= QUIET_PERIOD
                and current_count > 0
                and current_count != backup_made_for_count
            ):
                _create_backup(current_count)
                backup_made_for_count = current_count

        except KeyboardInterrupt:
            raise
        except Exception:
            log.exception("Backup guardian error")

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("APCMS Backup Guardian stopped")
        sys.exit(0)
