import fcntl
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import asa_cache as app


def zip_bytes(content=b"cache payload"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("cache.bin"), content)
    return buffer.getvalue()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        status, body, size = self.server.replies.get(self.path, (404, b"", None))
        self.send_response(status)
        if size is not False:
            self.send_header("Content-Length", str(len(body) if size is None else size))
        self.end_headers()
        if callable(body):
            body(self.wfile)
        else:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


# Exercise the real subprocess boundary, including argument quoting and filelist.
FAKE_DEPOT = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(__file__).parent
with (root / "depot.calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
def arg(key):
    return args[args.index(key) + 1]
manifest = arg("-manifest")
source = root / ("steam-" + manifest)
if not source.exists():
    sys.exit(9)
for name in Path(arg("-filelist")).read_text().splitlines():
    target = Path(arg("-dir")) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
"""

FAKE_HOOK = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
root = Path(__file__).parent
with (root / "hook.calls").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(23 if (root / "fail-hook").exists() else 0)
"""


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state with spaces"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
        self.server.replies = {}
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        url = f"http://127.0.0.1:{self.server.server_port}"
        depot = self.root / "fake DepotDownloader"
        depot.write_text(FAKE_DEPOT)
        depot.chmod(0o755)
        self.hook = self.root / "upload hook"
        self.hook.write_text(FAKE_HOOK)
        self.hook.chmod(0o755)
        self.settings = app.Settings(self.state, str(depot), api_url=url + "/api", cache_url=url + "/cache/")

    def publish(self, build, manifest, executable):
        payload = {"status": "success", "data": {app.APP_ID: {"depots": {
            "branches": {"public": {"buildid": build}, "public_test_realm": {"buildid": "999"}},
            app.DEPOT_ID: {"manifests": {"public": {"gid": manifest}}},
        }}}}
        self.server.replies["/api"] = (200, json.dumps(payload).encode(), None)
        (self.root / f"steam-{manifest}").write_bytes(executable)
        return hashlib.sha256(executable).hexdigest()

    def provide_zip(self, digest, body=None):
        payload = zip_bytes() if body is None else body
        self.server.replies[f"/cache/{digest}.zip"] = (200, payload, None)
        return payload

    def row(self, build):
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM builds WHERE build_id=?", (build,)).fetchone()

    def due(self, build):
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db, db:
            db.execute("UPDATE builds SET next_try=0 WHERE build_id=?", (build,))

    def calls(self, name):
        path = self.root / (name + ".calls")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def archive(self, build, digest):
        return self.state / "archives" / build / (digest + ".zip")

    def test_pin_manifest_hash_executable_and_skip_finished_downloads(self):
        manifest = "18446744073709551610"
        digest = self.publish("11", manifest, b"MZ\x00\xffserver\r\n")
        payload = self.provide_zip(digest)
        self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.row("11")["manifest_id"], manifest)
        self.assertEqual(self.row("11")["exe_sha256"], digest)
        self.assertEqual(self.row("11")["stage"], "upload")
        self.assertEqual(self.archive("11", digest).read_bytes(), payload)
        args, = self.calls("depot")
        self.assertEqual(args[:8], ["-app", "2430930", "-depot", "2430931", "-manifest", manifest, "-os", "windows"])
        self.assertIn("-filelist", args)
        self.assertFalse((self.state / "work" / manifest).exists())
        self.assertEqual(self.server.requests, ["/api", f"/cache/{digest}.zip"])
        self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.server.requests[2:], ["/api"])
        self.assertEqual(len(self.calls("depot")), 1)

    def test_new_build_proceeds_and_old_404_is_recovered_during_api_outage(self):
        first = self.publish("11", "101", b"first")
        with patch("asa_cache.time.time", return_value=1_700_000_000):
            self.assertEqual(app.sync(self.settings), 1)
            self.assertEqual(self.row("11")["next_try"], 1_700_000_300)
            second = self.publish("12", "102", b"second")
            self.provide_zip(second)
            self.assertEqual(app.sync(self.settings), 0)
        self.assertTrue(self.archive("12", second).is_file())
        self.assertEqual(self.row("11")["stage"], "cache")
        self.provide_zip(first)
        self.server.replies["/api"] = (503, b"offline", None)
        self.assertEqual(app.sync(self.settings), 1)
        self.assertEqual(self.row("11")["stage"], "upload")
        self.assertTrue(self.archive("11", first).is_file())
        self.assertEqual(len(self.calls("depot")), 2)

    def test_bad_downloads_never_reach_hook_or_final_path(self):
        digest = self.publish("11", "101", b"server")
        settings = replace(self.settings, upload_hook=str(self.hook))
        valid = zip_bytes()
        corrupt = valid.replace(b"cache payload", b"broken bytes!")
        for reply in [(403, b"", None), (200, b"<html>error</html>", None),
                      (200, valid[:-10], len(valid)), (200, corrupt, None), (200, zip_bytes(b""), None)]:
            with self.subTest(status=reply[0], body=reply[1][:16]):
                self.server.replies[f"/cache/{digest}.zip"] = reply
                self.assertEqual(app.sync(settings), 1)
                self.assertEqual(self.row("11")["stage"], "cache")
                self.assertFalse(self.archive("11", digest).exists())
                self.assertFalse(list(self.state.rglob("*.part")))
                self.assertEqual(self.calls("hook"), [])
                self.due("11")
        self.provide_zip(digest)
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(self.row("11")["stage"], "done")
        self.assertEqual(len(self.calls("depot")), 1)

    def test_hook_backfill_arguments_timeout_and_durable_retry(self):
        digest = self.publish("11", "101", b"server")
        self.provide_zip(digest)
        self.assertEqual(app.sync(self.settings), 0)
        settings = replace(self.settings, upload_hook=str(self.hook))
        with patch("asa_cache.subprocess.run", side_effect=subprocess.TimeoutExpired("hook", 300)):
            self.assertEqual(app.sync(settings), 1)
        self.due("11")
        flag = self.root / "fail-hook"
        flag.touch()
        self.assertEqual(app.sync(settings), 1)
        flags = [str(self.archive("11", digest)), "11", digest]
        self.assertEqual(self.calls("hook"), [flags])
        self.assertEqual(self.row("11")["stage"], "upload")
        flag.unlink()
        self.due("11")
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(self.calls("hook"), [flags, flags])
        self.assertEqual(self.row("11")["stage"], "done")
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 1)
        self.assertEqual(len(self.calls("depot")), 1)

    def test_restart_between_atomic_rename_and_database_commit(self):
        digest = self.publish("11", "101", b"server")
        self.provide_zip(digest)
        advance = app.advance

        def interrupt(db, build, stage, value):
            if stage == "upload":
                raise InterruptedError("simulated interruption after rename")
            advance(db, build, stage, value)

        with patch("asa_cache.advance", side_effect=interrupt):
            self.assertEqual(app.sync(self.settings), 1)
        self.assertTrue(self.archive("11", digest).is_file())
        self.assertEqual(self.row("11")["stage"], "cache")
        self.due("11")
        self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 1)

    def test_repair_damaged_local_zip_before_upload(self):
        digest = self.publish("11", "101", b"server")
        self.provide_zip(digest)
        self.assertEqual(app.sync(self.settings), 0)
        self.archive("11", digest).write_bytes(b"broken")
        settings = replace(self.settings, upload_hook=str(self.hook))
        self.server.replies[f"/cache/{digest}.zip"] = (404, b"", None)
        self.assertEqual(app.sync(settings), 1)
        self.assertEqual(self.row("11")["stage"], "cache")
        self.assertEqual(self.calls("hook"), [])
        self.assertFalse(self.archive("11", digest).exists())
        self.due("11")
        self.provide_zip(digest)
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(self.row("11")["stage"], "done")

    def test_steam_manifest_failure_retries_the_original_manifest(self):
        first = self.publish("11", "101", b"first")
        (self.root / "steam-101").unlink()
        self.assertEqual(app.sync(self.settings), 1)
        self.assertEqual(self.row("11")["stage"], "exe")
        self.assertEqual(self.server.requests, ["/api"])
        second = self.publish("12", "102", b"second")
        (self.root / "steam-101").write_bytes(b"first")
        self.provide_zip(first)
        self.provide_zip(second)
        self.due("11")
        self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.row("11")["exe_sha256"], first)
        self.assertEqual(self.row("12")["exe_sha256"], second)

    def test_invalid_api_response_cannot_create_a_build(self):
        for body in (b"not json", b'{"status": "error"}', b'{"status": "success", "data": {}}'):
            self.server.replies["/api"] = (200, body, None)
            self.assertEqual(app.sync(self.settings), 1)
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM builds").fetchone()[0], 0)
        self.assertEqual(self.calls("depot"), [])

    def test_same_executable_across_builds_retains_both_artifacts(self):
        for build, manifest in [("11", "101"), ("12", "102")]:
            digest = self.publish(build, manifest, b"same")
            self.provide_zip(digest)
            self.assertEqual(app.sync(self.settings), 0)
            self.assertTrue(self.archive(build, digest).is_file())
        self.assertEqual(self.row("11")["exe_sha256"], self.row("12")["exe_sha256"])

    def test_overlapping_sync_skips_work(self):
        self.state.mkdir()
        with (self.state / "sync.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.server.requests, [])

    def test_site_downloads_once_for_shared_hash_without_private_archive_or_hook(self):
        site = self.root / "website cache"
        site.mkdir()
        settings = replace(self.settings, site_dir=site)
        for build, manifest in [("11", "101"), ("12", "102")]:
            digest = self.publish(build, manifest, b"same executable")
            payload = self.provide_zip(digest)
            self.assertEqual(app.sync(settings), 0)
            self.assertEqual(self.row(build)["stage"], "done")
        archive = site / (digest + ".zip")
        duration = self.row("11")["download_seconds"]
        self.assertGreater(duration, 0)
        self.assertEqual(self.row("12")["download_seconds"], duration)
        self.assertEqual(archive.read_bytes(), payload)
        self.assertFalse((self.state / "archives").exists())
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 1)
        archive.unlink()
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(archive.read_bytes(), payload)
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 2)
        self.assertEqual(self.row("11")["download_seconds"], self.row("12")["download_seconds"])
        self.assertEqual(len(self.calls("depot")), 2)
        self.assertEqual(self.calls("hook"), [])

    def test_site_download_failure_is_private_and_retry_recovers(self):
        site = self.root / "site"
        site.mkdir()
        digest = self.publish("11", "101", b"server")
        settings = replace(self.settings, site_dir=site)
        for body in [None, b"invalid ZIP"]:
            if body is not None:
                self.provide_zip(digest, body)
            self.assertEqual(app.sync(settings), 1)
            self.assertEqual(self.row("11")["stage"], "cache")
            self.assertFalse(list(site.rglob("*.part")))
            self.assertFalse(list(site.glob("*.zip")))
            self.due("11")
        self.provide_zip(digest)
        self.assertEqual(app.sync(settings), 0)
        self.assertTrue((site / (digest + ".zip")).is_file())
        self.assertFalse((self.state / "archives").exists())

    def test_site_reuses_legacy_archive_for_pending_or_completed_builds(self):
        digest = self.publish("11", "101", b"old")
        payload = self.provide_zip(digest)
        self.assertEqual(app.sync(self.settings), 0)
        self.assertEqual(self.row("11")["stage"], "upload")
        duration = self.row("11")["download_seconds"]
        self.assertGreater(duration, 0)
        del self.server.replies[f"/cache/{digest}.zip"]
        for name in ["first site", "moved site"]:
            site = self.root / name
            site.mkdir()
            self.assertEqual(app.sync(replace(self.settings, site_dir=site)), 0)
            self.assertEqual((site / (digest + ".zip")).read_bytes(), payload)
            self.assertEqual(self.row("11")["stage"], "done")
            self.assertEqual(self.row("11")["download_seconds"], duration)
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 1)
        self.assertEqual(self.archive("11", digest).read_bytes(), payload)
        self.assertEqual(self.calls("hook"), [])

    def test_public_catalog_reports_partial_failure_retry_and_unknown_length_success(self):
        site = self.root / "site"
        site.mkdir()
        settings = replace(self.settings, site_dir=site)
        digest = self.publish("11", "101", b"server")
        name = digest + ".zip"
        url = "/cache/" + name
        payload = zip_bytes(b"x" * (2 * app.CHUNK_SIZE))
        self.server.replies[url] = (200, payload[:app.CHUNK_SIZE], len(payload))
        path = site / "catalog.json"
        events = []
        write = app.PublicCatalog.write

        def observe(catalog):
            write(catalog)
            for entry in json.loads(path.read_text())["builds"]:
                events.append(entry)
                if entry["status"] == "ready":
                    self.assertTrue((site / name).is_file())

        with patch.object(app.PublicCatalog, "write", observe):
            self.assertEqual(app.sync(settings), 1)
            failed = events[-1]
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["filename"], name)
            self.assertEqual(failed["received_bytes"], app.CHUNK_SIZE)
            self.assertEqual(failed["size_bytes"], len(payload))
            self.assertIsNone(failed["downloaded_at"])
            self.assertGreater(failed["retry_at"], 0)
            self.assertFalse((site / name).exists())
            self.assertEqual(app.sync(settings), 0)
            self.assertEqual(events[-1], failed)
            self.due("11")
            self.server.replies[url] = (200, payload, False)
            self.assertEqual(app.sync(settings), 0)
        self.assertTrue(any(e["status"] == "downloading" and 0 < e["received_bytes"] < len(payload)
                            and e["size_bytes"] == len(payload) for e in events))
        self.assertTrue(any(e["status"] == "downloading" and e["received_bytes"] > 0
                            and e["size_bytes"] is None for e in events))
        self.assertIn("verifying", [e["status"] for e in events])
        duration = self.row("11")["download_seconds"]
        self.assertGreater(duration, 0)
        self.assertEqual(events[-1], {"build_id": "11", "filename": name, "status": "ready",
                                      "size_bytes": len(payload), "received_bytes": len(payload),
                                      "downloaded_at": int((site / name).stat().st_mtime), "retry_at": None,
                                      "download_seconds": duration, "speed_bytes_per_second": None})

    def test_live_speed_during_stall_and_resume_and_durable_completion_time(self):
        site = self.root / "public"
        site.mkdir()
        settings = replace(self.settings, site_dir=site)
        digest = self.publish("11", "101", b"server")
        payload = zip_bytes(b"x" * (256 * 1024))
        first, second = 32 * 1024, 192 * 1024
        resume, finish = threading.Event(), threading.Event()
        moving, stalled, resumed = threading.Event(), threading.Event(), threading.Event()

        def send(stream):
            stream.write(payload[:first])
            stream.flush()
            if resume.wait(10):
                stream.write(payload[first:second])
                stream.flush()
            if finish.wait(10):
                stream.write(payload[second:])

        self.server.replies[f"/cache/{digest}.zip"] = (200, send, len(payload))
        path = site / "catalog.json"
        write = app.PublicCatalog.write

        def observe(catalog):
            write(catalog)
            for entry in json.loads(path.read_text())["builds"]:
                speed = entry["speed_bytes_per_second"]
                if entry["status"] != "downloading" or speed is None:
                    continue
                if entry["received_bytes"] == first:
                    (moving if speed > 0 else stalled).set()
                if entry["received_bytes"] == second and speed > 0:
                    resumed.set()

        with patch.object(app.PublicCatalog, "write", observe), ThreadPoolExecutor(max_workers=1) as pool:
            sync = pool.submit(app.sync, settings)
            try:
                self.assertTrue(moving.wait(6), "first chunk had no positive speed sample")
                self.assertTrue(stalled.wait(6), "a blocked read continued showing a positive speed")
                resume.set()
                self.assertTrue(resumed.wait(6), "speed did not recover when bytes resumed")
            finally:
                resume.set()
                finish.set()
            self.assertEqual(sync.result(timeout=6), 0)
        entry, = json.loads(path.read_text())["builds"]
        self.assertEqual((entry["status"], entry["received_bytes"]), ("ready", len(payload)))
        self.assertIsNone(entry["speed_bytes_per_second"])
        self.assertGreaterEqual(entry["download_seconds"], 2)
        self.assertEqual(app.sync(settings), 0)
        self.assertEqual(json.loads(path.read_text())["builds"], [entry])

    def test_catalog_backfills_old_database_and_keeps_builds_sharing_one_file(self):
        self.state.mkdir()
        site = self.root / "site"
        site.mkdir()
        digest = self.publish("12", "102", b"server")
        payload = zip_bytes()
        name = digest + ".zip"
        (site / name).write_bytes(payload)
        os.utime(site / name, (1700001000, 1700001000))
        archive = self.archive("11", digest)
        archive.parent.mkdir(parents=True)
        archive.write_bytes(payload)
        os.utime(archive, (1700000000, 1700000000))
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db, db:
            db.execute("CREATE TABLE builds (build_id TEXT PRIMARY KEY, manifest_id TEXT, exe_sha256 TEXT, "
                       "stage TEXT DEFAULT 'exe', attempts INTEGER DEFAULT 0, next_try INTEGER DEFAULT 0, last_error TEXT)")
            db.executemany("INSERT INTO builds (build_id,manifest_id,exe_sha256,stage) VALUES (?,?,?,'done')",
                           [("11", "101", digest), ("12", "102", digest)])
        self.assertEqual(app.sync(replace(self.settings, site_dir=site)), 0)
        entries = json.loads((site / "catalog.json").read_text())["builds"]
        self.assertTrue(all(e["download_seconds"] is None for e in entries))
        self.assertEqual([(e["build_id"], e["filename"], e["size_bytes"], e["status"], e["downloaded_at"])
                          for e in entries], [("12", name, len(payload), "ready", 1700001000),
                                              ("11", name, len(payload), "ready", 1700000000)])
        self.assertEqual(self.server.requests, ["/api"])

    def test_private_archive_status_does_not_offer_a_public_download_or_disclose_hook_errors(self):
        directory = self.root / "public"
        directory.mkdir()
        digest = self.publish("11", "101", b"server")
        self.provide_zip(digest)
        settings = replace(self.settings, catalog_dir=directory)
        self.assertEqual(app.sync(settings), 0)
        catalog = directory / "catalog.json"
        self.assertEqual(json.loads(catalog.read_text())["builds"][0]["status"], "archived")
        self.assertEqual(list(directory.iterdir()), [catalog])
        self.assertEqual(app.sync(replace(settings, upload_hook=str(self.root / "private-hook"))), 1)
        self.assertEqual(json.loads(catalog.read_text())["builds"][0]["status"], "failed")
        self.assertNotIn("private-hook", catalog.read_text())

    def test_default_local_hook_publishes_and_restores_a_missing_public_copy(self):
        digest = self.publish("11", "101", b"server")
        payload = self.provide_zip(digest)
        site = self.root / "site"
        site.mkdir()
        project = Path(app.__file__).parent
        hook = self.root / "publish-cache"
        shutil.copyfile(project / "publish_cache.py", hook)
        shutil.copyfile(project / "cache_files.py", self.root / "cache_files.py")
        hook.chmod(0o755)
        settings = replace(self.settings, upload_hook=str(hook))
        with patch.object(app, "LOCAL_PUBLISH_HOOK", str(hook)), patch.dict(os.environ, PUBLISH_DIRECTORY=str(site)):
            self.assertEqual(app.sync(settings), 0)
            public_zip = site / (digest + ".zip")
            self.assertEqual(public_zip.read_bytes(), payload)
            self.assertEqual(self.row("11")["stage"], "done")
            public_zip.unlink()
            self.assertEqual(app.sync(settings), 0)
            self.assertEqual(public_zip.read_bytes(), payload)
            self.assertEqual(self.row("11")["stage"], "done")
        self.assertEqual(len(self.calls("depot")), 1)
        self.assertEqual(self.server.requests.count(f"/cache/{digest}.zip"), 1)

    def test_url_in_hook_setting_preserves_queue_and_does_not_record_url(self):
        digest = self.publish("11", "101", b"server")
        self.provide_zip(digest)
        self.assertEqual(app.sync(self.settings), 0)
        settings = replace(self.settings, upload_hook="https://example.invalid/upload?token=test-value")
        with patch("asa_cache.subprocess.run") as execute:
            self.assertEqual(app.sync(settings), 1)
            execute.assert_not_called()
        row = self.row("11")
        self.assertEqual(row["stage"], "upload")
        self.assertIn("local executable path", row["last_error"])
        self.assertNotIn("example.invalid", row["last_error"])
        self.assertNotIn("test-value", row["last_error"])


class WatchTests(unittest.TestCase):
    def test_watch_polls_immediately_and_continues_after_errors_and_overruns(self):
        settings = app.Settings(Path("/unused"))
        with (
            patch.object(app, "sync", side_effect=[1, sqlite3.OperationalError("busy"), 0]) as sync,
            patch.object(app.time, "monotonic", side_effect=[0, 2, 300, 620, 620, 625]),
            patch.object(app.time, "sleep", side_effect=[None, None, SystemExit(0)]) as sleep,
            self.assertLogs(app.LOG, "INFO"),
            self.assertRaises(SystemExit),
        ):
            app.watch(settings)
        self.assertEqual([call.args for call in sync.call_args_list], [(settings,)] * 3)
        self.assertEqual([call.args for call in sleep.call_args_list], [(298,), (0,), (295,)])


if __name__ == "__main__":
    unittest.main()
