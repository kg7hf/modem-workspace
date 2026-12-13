# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
import hashlib
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("fetch_battery_data", Path(__file__).resolve().parents[1] / "tools/ci/fetch_battery_data.py")
fetcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fetcher)


class DataFetchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.harness = self.root / "harness"
        (self.harness / "data").mkdir(parents=True)
        self.cache = self.root / "cache"
        self.payload = b"immutable test archive"
        self.tag = "validation-data-v2"
        self.pin = {"asset": self.tag + ".zip", "bytes": len(self.payload),
                    "sha256": hashlib.sha256(self.payload).hexdigest()}
        (self.harness / "data/one.csv").write_text("# data=" + self.tag + "\n")
        self.write_pin()

    def test_terminal_harness_supports_recorded_old_and_relocated_revisions(self):
        terminal = self.root / "terminal"
        old = terminal / "tests/system"
        old.mkdir(parents=True)
        self.assertEqual(fetcher.terminal_harness(terminal), old)
        new = terminal / "legacy/tests/system"
        new.mkdir(parents=True)
        self.assertEqual(fetcher.terminal_harness(terminal), new)
        # An incomplete relocated tree must never select stale old metadata.
        with self.assertRaisesRegex(ValueError, "no validation card manifests"):
            fetcher.selection(fetcher.terminal_harness(terminal))

    def test_terminal_harness_missing_or_invalid_new_location_refuses(self):
        terminal = self.root / "terminal"
        with self.assertRaisesRegex(ValueError, "harness missing"):
            fetcher.terminal_harness(terminal)
        (terminal / "tests/system").mkdir(parents=True)
        new = terminal / "legacy/tests/system"
        new.parent.mkdir(parents=True)
        new.write_text("invalid")
        with self.assertRaisesRegex(ValueError, "invalid relocated"):
            fetcher.terminal_harness(terminal)

    def write_pin(self):
        (self.harness / "validation-data.json").write_text(json.dumps({self.tag: self.pin}))

    def download(self, tag, pin, destination, env):
        self.assertEqual(tag, self.tag)
        (destination / pin["asset"]).write_bytes(self.payload)

    def test_cold_fetch_then_verified_warm_cache_without_network(self):
        with patch.object(fetcher, "download", side_effect=self.download) as download:
            archive, tag, pin = fetcher.acquire(self.harness, self.cache)
            self.assertEqual(archive.read_bytes(), self.payload)
            self.assertEqual((tag, pin), (self.tag, self.pin))
            self.assertEqual(fetcher.acquire(self.harness, self.cache)[0], archive)
            self.assertEqual(download.call_count, 1)
        archive.write_bytes(b"x" * len(self.payload))
        with patch.object(fetcher, "download") as download:
            with self.assertRaisesRegex(ValueError, "differs"):
                fetcher.acquire(self.harness, self.cache)
            download.assert_not_called()
        self.assertEqual(archive.read_bytes(), b"x" * len(self.payload))

    def test_bad_or_incomplete_download_is_never_published(self):
        for content in (b"partial", b"x" * len(self.payload)):
            with self.subTest(content=content):
                def corrupt(tag, pin, destination, env):
                    (destination / pin["asset"]).write_bytes(content)
                with patch.object(fetcher, "download", side_effect=corrupt):
                    with self.assertRaisesRegex(ValueError, "differs"):
                        fetcher.acquire(self.harness, self.cache)
                self.assertEqual(list(self.cache.glob("*.zip")), [])
                self.assertEqual(list(self.cache.glob("*.partial-*")), [])

    def test_local_override_is_verified_and_does_not_download(self):
        archive = self.root / "offline.zip"
        archive.write_bytes(self.payload)
        with patch.object(fetcher, "download") as download:
            self.assertEqual(fetcher.acquire(self.harness, self.cache, archive)[0], archive.resolve())
            download.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_old_version_remains_usable_alongside_v2(self):
        with patch.object(fetcher, "download", side_effect=self.download):
            second = fetcher.acquire(self.harness, self.cache)[0]
            self.tag = "validation-data-v1"
            self.pin["asset"] = self.tag + ".zip"
            (self.harness / "data/one.csv").write_text("# data=" + self.tag + "\n")
            self.write_pin()
            first = fetcher.acquire(self.harness, self.cache)[0]
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_manifest_disagreement_or_missing_tag_fails_before_download(self):
        for text in ("# data=validation-data-v1", "# no tag", "# data=validation-data-v2\n# data=validation-data-v2"):
            (self.harness / "data/two.csv").write_text(text)
            with self.subTest(text=text), patch.object(fetcher, "download") as download:
                with self.assertRaises(ValueError):
                    fetcher.acquire(self.harness, self.cache)
                download.assert_not_called()

    def test_invalid_pin_cannot_select_another_asset_or_path(self):
        for key, value in (("asset", "../../escape.zip"), ("sha256", "invalid"), ("bytes", True), ("bytes", 0)):
            original = self.pin.copy()
            self.pin[key] = value
            self.write_pin()
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "pin"):
                fetcher.selection(self.harness)
            self.pin = original

    def test_source_code_is_not_imported_to_read_pins(self):
        (self.harness / "run_required.py").write_text("raise RuntimeError('must not execute')")
        (self.harness / "fetch_validation_data.py").write_text("raise RuntimeError('must not execute')")
        with patch.object(fetcher, "download", side_effect=self.download):
            self.assertTrue(fetcher.acquire(self.harness, self.cache)[0].is_file())

    def test_unsafe_tags_fail_before_touching_cache(self):
        for tag in ("", "latest", "validation-data-../x", "validation-data-v2/x"):
            (self.harness / "data/one.csv").write_text("# data=" + tag + "\n")
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                fetcher.acquire(self.harness, self.cache)
        self.assertFalse(self.cache.exists())

    def test_concurrent_fetches_publish_only_one_verified_archive(self):
        entered, release = threading.Event(), threading.Event()
        def slow_download(tag, pin, destination, env):
            entered.set()
            self.assertTrue(release.wait(5))
            self.download(tag, pin, destination, env)
        with patch.object(fetcher, "download", side_effect=slow_download) as download:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(fetcher.acquire, self.harness, self.cache)
                self.assertTrue(entered.wait(5))
                second = pool.submit(fetcher.acquire, self.harness, self.cache)
                release.set()
                self.assertEqual(first.result(timeout=5), second.result(timeout=5))
            self.assertEqual(download.call_count, 1)

    def test_busy_lock_times_out_and_owner_can_release_it(self):
        lock = self.root / "cache.lock"
        with fetcher.locked(lock):
            with self.assertRaisesRegex(ValueError, "timed out"):
                with fetcher.locked(lock, timeout=0):
                    self.fail("second owner entered")
        with fetcher.locked(lock, timeout=0):
            pass

    def test_auth_failure_does_not_echo_cli_output_or_publish_archive(self):
        result = subprocess.CompletedProcess([], 1, "sensitive stdout", "sensitive stderr")
        with patch.object(fetcher.shutil, "which", return_value="gh"), patch.object(fetcher.subprocess, "run", return_value=result) as run:
            with self.assertRaisesRegex(ValueError, "VALIDATION_DATA_READ_TOKEN") as caught:
                fetcher.acquire(self.harness, self.cache, env={})
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertNotIn("private-test-value", str(caught.exception))
        self.assertEqual(run.call_args.kwargs["env"], {})
        self.assertNotIn("private-test-value", run.call_args.args[0])
        self.assertEqual(list(self.cache.glob("*.zip")), [])

    def api_opener(self, payload=None, size=None):
        metadata = {"assets": [{"name": self.pin["asset"], "id": 123,
                                "size": self.pin["bytes"] if size is None else size}]}
        opener = Mock()
        opener.open.side_effect = [io.BytesIO(json.dumps(metadata).encode()),
                                    io.BytesIO(self.payload if payload is None else payload)]
        return opener

    def test_api_download_needs_no_cli_and_verifies_archive(self):
        opener = self.api_opener()
        with patch.object(fetcher.urllib.request, "build_opener", return_value=opener), \
                patch.object(fetcher.subprocess, "run") as cli:
            archive, _, _ = fetcher.acquire(self.harness, self.cache, env={"GH_TOKEN": "test-secret"})
        self.assertEqual(archive.read_bytes(), self.payload)
        cli.assert_not_called()
        requests = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(requests[1].full_url,
                         "https://api.github.com/repos/kg7hf/modem-terminal-full/releases/assets/123")
        self.assertEqual(requests[1].get_header("Accept"), "application/octet-stream")
        self.assertTrue(all(request.get_header("Authorization") == "Bearer test-secret" for request in requests))

    def test_explicit_public_download_never_sends_even_a_supplied_token(self):
        for token in ("", "test-secret"):
            opener = self.api_opener()
            with patch.object(fetcher.urllib.request, "build_opener", return_value=opener), tempfile.TemporaryDirectory() as directory:
                fetcher.download_api(self.tag, self.pin, Path(directory), token,
                                     repository="owner/public-data", anonymous=True)
                self.assertEqual((Path(directory) / self.pin["asset"]).read_bytes(), self.payload)
            self.assertTrue(all(call.args[0].get_header("Authorization") is None
                                for call in opener.open.call_args_list))

    def test_private_api_without_token_and_ambiguous_public_flag_refuse(self):
        for token, anonymous in (("", False), ("secret", "true")):
            with patch.object(fetcher.urllib.request, "build_opener") as builder:
                with self.assertRaises(ValueError):
                    fetcher.download_api(self.tag, self.pin, self.root, token, anonymous=anonymous)
                builder.return_value.open.assert_not_called()

    def test_another_repository_subject_and_hint_reach_the_url_and_the_error(self):
        """The compliance nightly reuses the downloader for its yardstick asset (its own repository, subject and hint); the defaults above stay the validation data's."""
        opener = self.api_opener()
        with patch.object(fetcher.urllib.request, "build_opener", return_value=opener), tempfile.TemporaryDirectory() as directory:
            fetcher.download_api(self.tag, self.pin, Path(directory), "test-secret", repository="o/r", subject="yardstick release", hint="a token")
            self.assertEqual((Path(directory) / self.pin["asset"]).read_bytes(), self.payload)
        urls = [call.args[0].full_url for call in opener.open.call_args_list]
        self.assertEqual(urls, [f"https://api.github.com/repos/o/r/releases/tags/{self.tag}", "https://api.github.com/repos/o/r/releases/assets/123"])
        failing = Mock()
        failing.open.side_effect = fetcher.urllib.error.HTTPError("https://example.test/?sensitive", 403, "sensitive", {}, None)
        with patch.object(fetcher.urllib.request, "build_opener", return_value=failing), tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, r"^yardstick release download failed \(HTTP 403\); check a token$") as caught:
                fetcher.download_api(self.tag, self.pin, Path(directory), "test-secret", repository="o/r", subject="yardstick release", hint="a token")
        self.assertNotIn("sensitive", str(caught.exception))

    def test_api_error_redacts_credentials_and_signed_url(self):
        opener = Mock()
        opener.open.side_effect = fetcher.urllib.error.HTTPError(
            "https://example.test/?sensitive", 403, "sensitive", {}, None)
        with patch.object(fetcher.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "HTTP 403.*VALIDATION_DATA_READ_TOKEN") as caught:
                fetcher.acquire(self.harness, self.cache, env={"GH_TOKEN": "test-secret"})
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(list(self.cache.glob("*.zip")), [])

    def test_api_size_and_digest_fail_closed(self):
        for payload, size in ((self.payload, 1), (self.payload + b"x", None),
                              (b"short", None), (b"x" * len(self.payload), None)):
            with self.subTest(payload=payload, size=size):
                with patch.object(fetcher.urllib.request, "build_opener",
                                  return_value=self.api_opener(payload, size)):
                    with self.assertRaises(ValueError):
                        fetcher.acquire(self.harness, self.cache, env={"GITHUB_TOKEN": "test-secret"})
                self.assertEqual(list(self.cache.glob("*.zip")), [])
                self.assertEqual(list(self.cache.glob("*.partial-*")), [])

    def test_redirect_strips_authorization_and_rejects_plain_http(self):
        request = fetcher.urllib.request.Request("https://api.github.com/test",
                                                 headers={"Authorization": "Bearer test-secret"})
        handler = fetcher.AssetRedirect()
        redirected = handler.redirect_request(request, None, 302, "Found", {},
                                                "https://release-assets.githubusercontent.com/asset")
        self.assertIsNone(redirected.get_header("Authorization"))
        with self.assertRaisesRegex(ValueError, "insecure"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.test/asset")


if __name__ == "__main__":
    unittest.main()
