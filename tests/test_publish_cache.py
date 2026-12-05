import io
import os
import stat
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from asa_cache import SourceError, copy_archive
from publish_cache import PART, STAGING, publish
from scripts.prepare_published import prepare_volume


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "runtime"
        self.site = self.root / "published"
        self.site.mkdir()
        self.digest = "ac" * 32
        self.source = self.state / "archives" / "42" / (self.digest + ".zip")
        self.source.parent.mkdir(parents=True)
        self.target = self.site / self.source.name
        self.write_zip(b"verified content")

    def write_zip(self, content):
        with zipfile.ZipFile(self.source, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("cache.bin", content)

    def publish(self):
        return publish(self.source, "42", self.digest, self.state, self.site)

    def test_managed_volume_repairs_writer_permissions_on_existing_directories(self):
        self.publish()
        archive_stat = self.target.stat()
        staging = self.site / STAGING
        self.site.chmod(0o555)
        staging.chmod(0o500)
        uid, gid = (12001, 12002) if os.geteuid() == 0 else (os.geteuid(), os.getegid())

        prepare_volume(self.site, uid, gid)

        for path, mode in ((self.site, 0o755), (staging, 0o700)):
            info = path.stat()
            self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)), (uid, gid, mode))
        self.assertEqual(self.target.stat(), archive_stat)

    def test_concurrent_publication_reuses_complete_file_and_cleans_staging(self):
        staging = self.site / STAGING
        staging.mkdir(mode=0o700)
        (staging / PART).write_bytes(b"interrupted copy")
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.publish(), range(2)))
        self.assertCountEqual(results, ["Published", "Already published"])
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertCountEqual(self.site.iterdir(), [self.target, staging])
        self.assertEqual(list(staging.iterdir()), [])
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o444)

    def test_conflicting_contents_never_replace_published_object(self):
        self.publish()
        original = self.target.read_bytes()
        self.write_zip(b"new bytes")
        with self.assertRaises(SourceError):
            self.publish()
        self.assertEqual(self.target.read_bytes(), original)

    def test_only_expected_source_and_identifiers_are_accepted(self):
        for source, build, digest in [(self.source, "abc", self.digest),
                                      (self.source, "42", self.digest.upper()),
                                      (self.root / self.source.name, "42", self.digest)]:
            with self.subTest(source=source, build=build, digest=digest), self.assertRaises(SourceError):
                publish(source, build, digest, self.state, self.site)
        self.assertEqual(list(self.site.iterdir()), [])

    def test_symlinks_in_source_and_destination_are_rejected(self):
        other = self.root / "other.zip"
        self.source.rename(other)
        self.source.symlink_to(other)
        with self.assertRaises(OSError):
            self.publish()
        self.source.unlink()
        other.rename(self.source)
        self.target.symlink_to(self.source)
        with self.assertRaises(OSError):
            self.publish()
        self.assertTrue(self.target.is_symlink())

    def test_invalid_archive_and_low_disk_space_do_not_publish(self):
        with patch.dict(os.environ, ASA_MIN_FREE_MIB=str(1024**4)), self.assertRaises(SourceError):
            self.publish()
        self.assertEqual(list(self.site.rglob("*.zip")), [])
        self.source.write_bytes(b"bad ZIP")
        with self.assertRaises(SourceError):
            self.publish()
        self.assertEqual(list(self.site.rglob("*.part")), [])
        self.assertFalse(self.target.exists())

    def test_expansion_and_streamed_transfer_limits(self):
        self.write_zip(b"a" * (1024**2 + 1))
        with patch.dict(os.environ, ASA_MAX_EXPANDED_MIB="1"), self.assertRaises(SourceError):
            self.publish()
        self.assertEqual(list(self.site.rglob("*.part")), [])
        self.assertFalse(self.target.exists())
        with (self.root / "stream.part").open("wb") as out, patch.dict(os.environ, ASA_MAX_ZIP_MIB="1"):
            with self.assertRaises(SourceError):
                copy_archive(io.BytesIO(b"b" * (1024**2 + 1)), out)
            self.assertLessEqual(out.tell(), 1024**2)
