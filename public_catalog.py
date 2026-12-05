"""Publish the public build list and live ZIP transfer status as an atomic snapshot."""

import json
import logging
import os
import secrets
import stat
import threading
import time
from contextlib import suppress

from cache_files import SourceError
from publish_cache import archive_name, open_directory


LOG = logging.getLogger("asa-cache")


def upgrade_transfer_fields(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(builds)")}
    with db:
        for name, definition in (("received_bytes", "INTEGER NOT NULL DEFAULT 0"),
                                 ("size_bytes", "INTEGER"), ("downloaded_at", "INTEGER"),
                                 ("download_seconds", "REAL"), ("zip_mtime_ns", "INTEGER")):
            if name not in columns:
                db.execute(f"ALTER TABLE builds ADD COLUMN {name} {definition}")


def record_file(db, build, path, download_seconds=None):
    info = path.stat(follow_symlinks=False)
    date = int(info.st_mtime)
    with db:
        if download_seconds is None:
            # A restored or shared ZIP keeps the timing of the original measured download.
            previous = db.execute(
                "SELECT download_seconds FROM builds WHERE exe_sha256=? AND size_bytes=? "
                "AND zip_mtime_ns=? AND download_seconds IS NOT NULL ORDER BY (build_id=?) DESC LIMIT 1",
                (path.stem, info.st_size, info.st_mtime_ns, build),
            ).fetchone()
            if previous:
                download_seconds = previous[0]
        db.execute("UPDATE builds SET received_bytes=?, size_bytes=?, downloaded_at=?, download_seconds=?, "
                   "zip_mtime_ns=? WHERE build_id=?",
                   (info.st_size, info.st_size, date, download_seconds, info.st_mtime_ns, build))
    return info.st_size


def regular_file(path):
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


class PublicCatalog:
    def __init__(self, db, directory, state_dir):
        self.db = db
        self.directory = directory
        self.state_dir = state_dir
        self.entries = {}
        self.current = None
        self.received = 0
        self.total = None
        self.started = None
        self.download_seconds = None
        self.sampler = None
        self.stop_event = threading.Event()
        self.sample_lock = threading.Lock()
        self.last_write = 0
        self.write_error = False

    def entry(self, row):
        build, digest, stage = row["build_id"], row["exe_sha256"], row["stage"]
        name = archive_name(build, digest) if digest is not None else None
        size, received = row["size_bytes"], row["received_bytes"]
        date = None
        status = "failed" if row["attempts"] else "queued"
        if name and stage in ("upload", "done"):
            public = regular_file(self.directory / name)
            date = row["downloaded_at"]
            if date is None:
                # Older databases have no transfer metadata. Prefer the original download.
                original = regular_file(self.state_dir / "archives" / build / name) or public
                if original:
                    date, size = int(original.st_mtime), original.st_size
            if public and stage == "done":
                status, size = "ready", public.st_size
            elif not row["attempts"] and date is not None:
                status = "archived"
            if date is not None:
                received = size
        return {"build_id": build, "filename": name, "status": status, "received_bytes": received,
                "size_bytes": size, "downloaded_at": date, "retry_at": row["next_try"] or None,
                "download_seconds": row["download_seconds"] if date is not None else None,
                "speed_bytes_per_second": None}

    def refresh(self):
        if self.directory is None:
            return
        try:
            rows = self.db.execute("SELECT * FROM builds ORDER BY length(build_id) DESC, build_id DESC")
            self.entries = {row["build_id"]: self.entry(row) for row in rows}
        except (OSError, SourceError) as error:
            self.report_error(error)
            return
        self.write()

    def begin(self, build, digest, status):
        self.current, self.received, self.total = build, 0, None
        self.started = self.download_seconds = None
        if build in self.entries:
            self.entries[build].update(filename=archive_name(build, digest) if digest else None,
                                       status=status, received_bytes=0, size_bytes=None,
                                       downloaded_at=None, retry_at=None, download_seconds=None,
                                       speed_bytes_per_second=None)
            self.write()

    def progress(self, status, received, total):
        if status == "downloading" and self.sampler is not None:
            first_chunk = self.received == 0 and received > 0
            self.received = received
            if first_chunk:
                # Make short transfers visible even when they finish before the first tick.
                with self.sample_lock:
                    self.entries[self.current].update(received_bytes=received, sampled_at=time.time())
                    self.write()
            return
        now = time.monotonic()
        if status == "downloading" and self.started is None:
            self.started = now
        elif status == "verifying" and self.started is not None:
            self.download_seconds = now - self.started
            self.stop_sampling()
        self.received, self.total = received, total
        entry = self.entries.get(self.current)
        if entry is None:
            return
        changed = entry["status"] != status or (entry["received_bytes"] == 0 and received > 0)
        if changed or now - self.last_write >= 1:
            entry.update(status=status, received_bytes=received, size_bytes=total,
                         speed_bytes_per_second=None, download_seconds=self.download_seconds)
            if status == "downloading":
                if not received:
                    entry["started_at"] = time.time()
                entry["sampled_at"] = time.time()
            self.write()
        if status == "downloading":
            self.stop_event.clear()
            self.sampler = threading.Thread(target=self.sample_speed, args=(entry,), daemon=True)
            self.sampler.start()

    def sample_speed(self, entry):
        previous_time, previous_bytes = self.started, 0
        while not self.stop_event.wait(1):
            with self.sample_lock:
                now, received = time.monotonic(), self.received
                rate = (received - previous_bytes) / (now - previous_time)
                entry.update(received_bytes=received, speed_bytes_per_second=rate, sampled_at=time.time())
                self.write()
            previous_time, previous_bytes = now, received

    def stop_sampling(self):
        if self.sampler is not None:
            self.stop_event.set()
            self.sampler.join()
            self.sampler = None

    def report_error(self, error):
        if not self.write_error:
            LOG.error("Cannot publish public catalog in %s (uid=%d gid=%d): %s",
                      self.directory, os.geteuid(), os.getegid(), error)
        self.write_error = True

    def write(self):
        try:
            with open_directory(self.directory) as directory:
                name = f".catalog-{secrets.token_hex(8)}.tmp"
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as out:
                        json.dump({"builds": list(self.entries.values())}, out, separators=(",", ":"))
                        out.flush()
                        os.fchmod(out.fileno(), 0o644)
                    os.replace(name, "catalog.json", src_dir_fd=directory, dst_dir_fd=directory)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=directory)
            self.write_error = False
        except OSError as error:
            self.report_error(error)
        finally:
            self.last_write = time.monotonic()
