#!/usr/bin/env python3
"""Track ASA public builds and fetch each build's server API cache."""

import argparse
import fcntl
import hashlib
import http.client
import json
import logging
import os
import signal
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from cache_files import CHUNK_SIZE, InvalidArchive, SourceError, check_zip, copy_archive, fetch, response_size
from publish_cache import publication_directory, store_on_site
from public_catalog import PublicCatalog, record_file, upgrade_transfer_fields


APP_ID = "2430930"
DEPOT_ID = "2430931"
EXE_PATH = "ShooterGame/Binaries/Win64/ArkAscendedServer.exe"
DEFAULT_DOWNLOADER = "/usr/local/lib/asa-cache/DepotDownloader"
LOCAL_PUBLISH_HOOK = "/usr/local/lib/asa-cache/publish-cache"
LOG = logging.getLogger("asa-cache")


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    depot_downloader: str = DEFAULT_DOWNLOADER
    upload_hook: str | None = None
    api_url: str = f"https://api.steamcmd.net/v1/info/{APP_ID}"
    cache_url: str = "https://cdn.fonzie.asia/cache/"
    site_dir: Path | None = None
    catalog_dir: Path | None = None


def public_build(url):
    with fetch(url) as response:
        try:
            payload = json.load(response)
            if payload["status"] != "success":
                raise SourceError("SteamCMD API did not report success")
            depots = payload["data"][APP_ID]["depots"]
            build = str(depots["branches"]["public"]["buildid"])
            manifest = str(depots[DEPOT_ID]["manifests"]["public"]["gid"])
        except (ValueError, KeyError, TypeError) as error:
            raise SourceError("Invalid public build or depot manifest in SteamCMD response") from error
    if not all(len(value) <= 20 and value.isascii() and value.isdecimal() and value.strip("0")
               for value in (build, manifest)):
        raise SourceError("Invalid Steam build ID or manifest GID")
    return build, manifest


def discover(db, url):
    build, manifest = public_build(url)
    with db:
        inserted = db.execute(
            "INSERT INTO builds (build_id, manifest_id) VALUES (?, ?) "
            "ON CONFLICT(build_id) DO NOTHING", (build, manifest),
        ).rowcount
    if inserted:
        LOG.info("Discovered build=%s manifest=%s", build, manifest)
    else:
        LOG.info("Steam public build=%s already recorded", build)


def executable_hash(settings, manifest):
    work = settings.state_dir / "work" / manifest
    work.mkdir(parents=True, exist_ok=True)
    filelist = work / "filelist.txt"
    filelist.write_text(EXE_PATH + "\n", encoding="utf-8")
    subprocess.run(
        [settings.depot_downloader, "-app", APP_ID, "-depot", DEPOT_ID,
         "-manifest", manifest, "-os", "windows", "-filelist", str(filelist),
         "-dir", str(work), "-validate"],
        cwd=work, stdin=subprocess.DEVNULL, check=True, timeout=900,
    )
    digest = hashlib.sha256()
    with (work / EXE_PATH).open("rb") as executable:
        if not os.fstat(executable.fileno()).st_size:
            raise SourceError(f"Empty server executable for manifest {manifest}")
        for chunk in iter(lambda: executable.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def usable_archive(path):
    try:
        check_zip(path)
    except FileNotFoundError:
        return False
    except InvalidArchive as error:
        LOG.warning("Invalid stored archive %s: %s", path, error)
        path.unlink(missing_ok=True)
        return False
    return True


def download_archive(url, path, progress=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".zip.part")
    try:
        with fetch(url) as response, part.open("wb") as output:
            copy_archive(response, output, response_size(response), progress)
            output.flush()
            os.fsync(output.fileno())
        check_zip(part)
        os.replace(part, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        part.unlink(missing_ok=True)


def advance(db, build, stage, digest):
    with db:
        db.execute(
            "UPDATE builds SET stage=?, exe_sha256=?, attempts=0, next_try=0, "
            "last_error=NULL WHERE build_id=?", (stage, digest, build),
        )


def process_build(db, settings, row, catalog):
    build, stage, digest = row["build_id"], row["stage"], row["exe_sha256"]
    if stage == "exe":
        catalog.begin(build, None, "hashing")
        LOG.info("Fetching EXE build=%s manifest=%s", build, row["manifest_id"])
        digest = executable_hash(settings, row["manifest_id"])
        advance(db, build, "cache", digest)
        stage = "cache"
        LOG.info("Hashed build=%s exe_sha256=%s", build, digest)

    catalog.begin(build, digest, "preparing")
    if stage == "cache":
        # Keep resumable Steam files until the digest is committed.
        work = settings.state_dir / "work" / row["manifest_id"]
        try:
            shutil.rmtree(work)
        except FileNotFoundError:
            pass
        except OSError as error:
            LOG.warning("Could not clean %s: %s", work, error)

    if settings.site_dir is not None and not settings.upload_hook:
        result = store_on_site(settings.state_dir, settings.site_dir, build, digest, settings.cache_url,
                               catalog.progress)
        record_file(db, build, settings.site_dir / f"{digest}.zip", catalog.download_seconds)
        advance(db, build, "done", digest)
        LOG.info("Site cache ready build=%s file=%s.zip (%s)", build, digest, result)
        return

    archive = settings.state_dir / "archives" / build / f"{digest}.zip"
    # Adopt a valid file left between rename and commit. Also repair a lost or
    # damaged archive before delivering a pending upload.
    if not usable_archive(archive):
        if stage == "upload":
            advance(db, build, "cache", digest)
            stage = "cache"
        url = f"{settings.cache_url}{digest}.zip"
        LOG.info("Downloading build=%s url=%s", build, url)
        download_archive(url, archive, catalog.progress)
    size = record_file(db, build, archive, catalog.download_seconds)
    if stage == "cache":
        advance(db, build, "upload", digest)
        LOG.info("Cached build=%s path=%s", build, archive)

    if settings.upload_hook:
        if settings.upload_hook.lower().startswith(("http://", "https://")):
            raise SourceError(
                "UPLOAD_HOOK requires a local executable path. Configure the download domain on the reverse proxy."
            )
        LOG.info("Running upload hook build=%s", build)
        catalog.progress("publishing", size, size)
        subprocess.run(
            [settings.upload_hook, str(archive), build, digest],
            env={**os.environ, "STATE_DIRECTORY": str(settings.state_dir)},
            stdin=subprocess.DEVNULL, check=True, timeout=300,
        )
        advance(db, build, "done", digest)
        LOG.info("Uploaded build=%s", build)


def defer(db, build, error, received=0, total=None):
    row = db.execute("SELECT stage, attempts FROM builds WHERE build_id=?", (build,)).fetchone()
    delay = min(3600, 300 * 2 ** min(row["attempts"], 4))
    next_try = int(time.time()) + delay
    with db:
        if row["stage"] != "upload":
            db.execute("UPDATE builds SET received_bytes=?, size_bytes=?, downloaded_at=NULL "
                       "WHERE build_id=?",
                       (received, total, build))
        db.execute(
            "UPDATE builds SET attempts=attempts+1, next_try=?, last_error=? WHERE build_id=?",
            (next_try, str(error), build),
        )
    LOG.warning("Pending build=%s stage=%s next_try=%s error=%s", build, row["stage"],
                datetime.fromtimestamp(next_try, timezone.utc).isoformat(), error)


def queue_missing_publications(db, directory, stage):
    completed = db.execute("SELECT build_id, exe_sha256 FROM builds WHERE stage='done'").fetchall()
    if not completed:
        return
    with os.scandir(directory) as entries:
        published = {entry.name for entry in entries if entry.is_file(follow_symlinks=False)}
    missing = [(stage, row["build_id"]) for row in completed if row["exe_sha256"] + ".zip" not in published]
    if missing:
        with db:
            db.executemany("UPDATE builds SET stage=?, attempts=0, next_try=0, last_error=NULL "
                           "WHERE build_id=?", missing)
        LOG.info("Queued %s missing local publications", len(missing))


def run_queue(db, settings):
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS builds (
            build_id TEXT PRIMARY KEY NOT NULL,
            manifest_id TEXT NOT NULL,
            exe_sha256 TEXT,
            stage TEXT NOT NULL DEFAULT 'exe' CHECK(stage IN ('exe','cache','upload','done')),
            attempts INTEGER NOT NULL DEFAULT 0,
            next_try INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        )
    """)
    upgrade_transfer_fields(db)
    directory = settings.site_dir or settings.catalog_dir
    if settings.upload_hook == LOCAL_PUBLISH_HOOK:
        directory = publication_directory()
    catalog = PublicCatalog(db, directory, settings.state_dir)
    catalog.refresh()
    failed = False
    try:
        discover(db, settings.api_url)
    except (OSError, http.client.HTTPException, SourceError) as error:
        LOG.error("Steam build discovery failed: %s", error)
        failed = True

    try:
        if settings.site_dir is not None and not settings.upload_hook:
            # A build queued by an older deployment can use its existing private archive.
            with db:
                db.execute("UPDATE builds SET stage='cache', attempts=0, next_try=0, last_error=NULL "
                           "WHERE stage='upload'")
            queue_missing_publications(db, settings.site_dir, "cache")
        elif settings.upload_hook == LOCAL_PUBLISH_HOOK:
            queue_missing_publications(db, publication_directory(), "upload")
    except OSError as error:
        LOG.error("Cannot check the local publication directory: %s", error)
        failed = True

    rows = db.execute(
        "SELECT build_id, manifest_id, exe_sha256, stage FROM builds WHERE next_try<=? "
        "AND (stage IN ('exe','cache') OR (stage='upload' AND ?)) ORDER BY rowid DESC",
        (int(time.time()), bool(settings.upload_hook)),
    ).fetchall()
    catalog.refresh()
    for row in rows:
        try:
            process_build(db, settings, row, catalog)
        except (OSError, http.client.HTTPException, SourceError, subprocess.SubprocessError) as error:
            defer(db, row["build_id"], error, catalog.received, catalog.total)
            failed = True
        finally:
            catalog.stop_sampling()
        catalog.refresh()
    return int(failed or catalog.write_error)


def sync(settings):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    with (settings.state_dir / "sync.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("Another sync is running")
            return 0
        with closing(sqlite3.connect(settings.state_dir / "state.sqlite3")) as db:
            return run_queue(db, settings)


def watch(settings):
    interval = 300
    LOG.info("Checking Steam at startup and every %s seconds", interval)
    while True:
        next_check = time.monotonic() + interval
        try:
            sync(settings)
        except (OSError, sqlite3.Error) as error:
            LOG.error("Cannot run sync: %s", error)
        time.sleep(max(0, next_check - time.monotonic()))


def stop_watch(signum, frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["sync", "watch"])
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.getenv("STATE_DIRECTORY", "/var/lib/asa-cache")))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    configured_hook = os.getenv("UPLOAD_HOOK")
    hook = configured_hook or None
    site = os.getenv("SITE_CACHE_DIRECTORY") if configured_hook != "" else None
    catalog_dir = os.getenv("PUBLIC_CATALOG_DIRECTORY")
    if site and not hook and not Path(site).is_absolute():
        parser.error("SITE_CACHE_DIRECTORY must be an absolute path")
    if catalog_dir and not Path(catalog_dir).is_absolute():
        parser.error("PUBLIC_CATALOG_DIRECTORY must be an absolute path")
    settings = Settings(args.state_dir.resolve(), os.getenv("DEPOT_DOWNLOADER", DEFAULT_DOWNLOADER), hook,
                        site_dir=Path(site) if site and not hook else None,
                        catalog_dir=Path(catalog_dir) if catalog_dir else None)
    if args.command == "watch":
        signal.signal(signal.SIGTERM, stop_watch)
        signal.signal(signal.SIGINT, stop_watch)
        watch(settings)
        return 0
    try:
        return sync(settings)
    except (OSError, sqlite3.Error) as error:
        LOG.error("Cannot run sync: %s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
