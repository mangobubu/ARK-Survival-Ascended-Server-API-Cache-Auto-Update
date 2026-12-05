"""Grant the updater ownership of the dedicated publication and staging directories."""

import os
import stat
import sys
from contextlib import suppress
from pathlib import Path


PUBLISHED = Path("/srv/asa-cache-published")


def prepare_directory(path, uid, gid, *, public):
    # Pin the directory before changing it. Staging is inside a writable volume.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != (uid, gid):
            os.fchown(fd, uid, gid)
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        wanted = mode | 0o711 if public else 0o700
        if mode != wanted:
            os.fchmod(fd, wanted)
    finally:
        os.close(fd)


def prepare_volume(directory, uid, gid):
    prepare_directory(directory, uid, gid, public=True)
    with suppress(FileNotFoundError):
        prepare_directory(directory / ".asa-cache-staging", uid, gid, public=False)


if __name__ == "__main__":
    uid, gid = map(int, sys.argv[1:])
    try:
        prepare_volume(PUBLISHED, uid, gid)
    except OSError as error:
        sys.exit(f"Cannot prepare {PUBLISHED} for uid={uid} gid={gid}: {error}")
