#!/usr/bin/env python3
"""Write verified ASA caches atomically to a dedicated static site directory."""

import argparse
import fcntl
import logging
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from cache_files import CHUNK_SIZE, InvalidArchive, SourceError, check_zip, copy_archive, fetch, response_size


PART = ".publish.part"
STAGING = ".asa-cache-staging"


def publication_directory():
    return Path(os.environ.get("PUBLISH_DIRECTORY", "/srv/asa-cache-published"))


@contextmanager
def open_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_regular_file(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SourceError(f"Expected a regular archive file: {name}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def already_published(directory, name, source=None):
    try:
        with open_regular_file(directory, name) as existing:
            if source is not None:
                while chunk := source.read(CHUNK_SIZE):
                    if existing.read(len(chunk)) != chunk:
                        raise SourceError(f"Different content already published as {name}")
                if existing.read(1):
                    raise SourceError(f"Different content already published as {name}")
            check_zip(existing)
            return True
    except FileNotFoundError:
        return False


def remove_partial(directory):
    try:
        os.unlink(PART, dir_fd=directory)
    except FileNotFoundError:
        pass


@contextmanager
def locked_site(path):
    with open_directory(path) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            os.mkdir(STAGING, 0o700, dir_fd=directory)
        except FileExistsError:
            pass
        with open_directory(STAGING, directory) as staging:
            remove_partial(staging)
            yield directory, staging
        os.fsync(directory)


def write_verified(source, expected, directory, staging, name, progress=None, source_stat=None):
    fd = os.open(PART, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=staging)
    try:
        with os.fdopen(fd, "w+b") as output:
            copy_archive(source, output, expected, progress, "restoring" if source_stat else "downloading")
            output.flush()
            check_zip(output)
            if source_stat is not None:
                os.utime(output.fileno(), ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            os.fchmod(output.fileno(), 0o444)
            os.fsync(output.fileno())
            # The staging directory is on the site's filesystem, even for a bind mount.
            os.link(PART, name, src_dir_fd=staging, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        remove_partial(staging)


def archive_name(build, digest):
    if not re.fullmatch(r"[0-9]{1,20}", build) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SourceError("Invalid build ID or executable SHA-256")
    return digest + ".zip"


@contextmanager
def recorded_archive(state_dir, build, name):
    with (
        open_directory(state_dir) as state,
        open_directory("archives", state) as archives,
        open_directory(build, archives) as build_dir,
        open_regular_file(build_dir, name) as source,
    ):
        yield source


def publish(archive, build, digest, state_dir, publish_dir):
    name = archive_name(build, digest)
    if not state_dir.is_absolute() or archive != state_dir / "archives" / build / name:
        raise SourceError("Archive must be the recorded file in this build's archive directory")
    with recorded_archive(state_dir, build, name) as source, locked_site(publish_dir) as (directory, staging):
        if already_published(directory, name, source):
            return "Already published"
        info = os.fstat(source.fileno())
        write_verified(source, info.st_size, directory, staging, name, source_stat=info)
        return "Published"


def store_on_site(state_dir, site_dir, build, digest, cache_url, progress=None):
    name = archive_name(build, digest)
    with locked_site(site_dir) as (directory, staging), ExitStack() as files:
        # Older deployments kept an archive per build. Reuse it on migration.
        try:
            legacy = files.enter_context(recorded_archive(state_dir, build, name))
        except FileNotFoundError:
            legacy = None
        if legacy is not None:
            try:
                check_zip(legacy)
                legacy.seek(0)
            except InvalidArchive as error:
                logging.getLogger("asa-cache").warning("Ignoring damaged legacy archive for build %s: %s", build, error)
                legacy = None
        if already_published(directory, name, legacy):
            return "reused site ZIP"
        if legacy is not None:
            info = os.fstat(legacy.fileno())
            write_verified(legacy, info.st_size, directory, staging, name, progress, info)
            return "restored legacy archive"
        with fetch(cache_url + name) as response:
            write_verified(response, response_size(response), directory, staging, name, progress)
        return "downloaded directly"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("build")
    parser.add_argument("exe_sha256")
    args = parser.parse_args()
    state = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/asa-cache"))
    try:
        result = publish(args.archive, args.build, args.exe_sha256, state, publication_directory())
    except (OSError, SourceError) as error:
        print(f"Publish failed for build {args.build}: {error}", file=sys.stderr)
        return 1
    print(f"{result} build={args.build} /cache/{args.exe_sha256}.zip")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
