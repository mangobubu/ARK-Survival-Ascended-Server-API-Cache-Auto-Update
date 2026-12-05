"""HTTP transfer, size limits and validation shared by cache storage modes."""

import lzma
import os
import shutil
import zipfile
import zlib
from urllib.error import HTTPError
from urllib.request import Request, urlopen


CHUNK_SIZE = 1024 * 1024


class SourceError(Exception):
    """The upstream response cannot be used for this build."""


class InvalidArchive(SourceError):
    pass


def fetch(url):
    request = Request(url, headers={"User-Agent": "asa-cache-updater/1"})
    try:
        response = urlopen(request, timeout=45)
    except HTTPError as error:
        error.close()
        raise
    if response.status != 200:
        response.close()
        raise SourceError(f"Unexpected HTTP {response.status} for {url}")
    return response


def response_size(response):
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as error:
        raise SourceError(f"Invalid HTTP Content-Length: {value}") from error


def limit_bytes(variable, default_mib):
    try:
        mib = int(os.environ.get(variable, default_mib))
    except ValueError as error:
        raise SourceError(f"{variable} must be a positive number of MiB") from error
    if mib < 1:
        raise SourceError(f"{variable} must be a positive number of MiB")
    return mib * 1024 * 1024


def copy_archive(source, output, expected=None, progress=None, transfer_status="downloading"):
    max_size = limit_bytes("ASA_MAX_ZIP_MIB", 256)
    free = shutil.disk_usage(output.fileno()).free - limit_bytes("ASA_MIN_FREE_MIB", 256)
    written = 0
    if expected is not None and (expected < 0 or expected > min(max_size, free)):
        raise SourceError("Archive exceeds the ZIP limit or available disk space")
    if progress:
        progress(transfer_status, written, expected)
    # HTTPResponse.read1 reports slow transfers without waiting for a whole MiB.
    read = getattr(source, "read1", source.read)
    while chunk := read(CHUNK_SIZE):
        written += len(chunk)
        if written > min(max_size, free):
            raise SourceError("Archive exceeds the ZIP limit or available disk space")
        output.write(chunk)
        if progress:
            progress(transfer_status, written, expected)
    if expected is not None and written != expected:
        raise SourceError(f"Incomplete ZIP: received {written} bytes, expected {expected}")
    if progress:
        progress("verifying", written, written)


def check_zip(path):
    try:
        size = os.fstat(path.fileno()).st_size if hasattr(path, "fileno") else os.stat(path).st_size
        if size > limit_bytes("ASA_MAX_ZIP_MIB", 256):
            raise SourceError("Archive exceeds the ZIP limit")
        with zipfile.ZipFile(path) as archive:
            items = archive.infolist()
            if sum(item.file_size for item in items) > limit_bytes("ASA_MAX_EXPANDED_MIB", 1024):
                raise SourceError("Archive exceeds the expanded size limit")
            if not any(not item.is_dir() and item.file_size > 0 for item in items):
                raise InvalidArchive("ZIP has no non-empty files")
            bad = archive.testzip()
            if bad is not None:
                raise InvalidArchive(f"Bad ZIP entry: {bad}")
    except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, RuntimeError) as error:
        raise InvalidArchive(f"Unreadable ZIP: {error}") from error
    except OSError as error:
        if error.errno is not None:
            raise
        # The bzip2 decoder reports malformed streams as OSError without errno.
        raise InvalidArchive(f"Unreadable ZIP: {error}") from error
