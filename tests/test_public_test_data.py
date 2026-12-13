# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Useful hostile-archive and exact-fixture checks; no network or hardware."""
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools/publishing/test_data" / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result

data = module("manage")
prepare = module("prepare")


class PublicDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def archive(self, entries, kind="zip"):
        archive = self.root / ("sample." + kind)
        if kind == "zip":
            with zipfile.ZipFile(archive, "w") as stream:
                for name, body, mode in entries:
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = mode << 16
                    stream.writestr(info, body)
        else:
            with tarfile.open(archive, "w:gz") as stream:
                for name, body, mode in entries:
                    info = tarfile.TarInfo(name)
                    info.size = len(body)
                    if stat.S_ISLNK(mode):
                        info.type, info.linkname = tarfile.SYMTYPE, "elsewhere"
                    stream.addfile(info, io.BytesIO(body))
        return archive

    def pin(self, archive, members=None):
        members = members or {"fixture/data.txt": b"KG7HF"}
        return {"repository": "owner/public-tests", "tag": "v1", "asset": archive.name,
                "published": False, "format": "zip" if archive.suffix == ".zip" else "tar.gz",
                "bytes": archive.stat().st_size, "sha256": data.digest(archive),
                "files": {name: {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
                          for name, body in members.items()}}

    def test_exact_local_install_and_verified_warm_reuse(self):
        for kind in ("zip", "tar.gz"):
            with self.subTest(kind=kind):
                archive = self.archive([("fixture/data.txt", b"KG7HF", stat.S_IFREG | 0o644)], kind)
                pin = self.pin(archive)
                output = self.root / kind
                self.assertEqual(data.install(archive, pin, output), output)
                self.assertEqual(data.install(archive, pin, output), output)
                (output / "fixture/data.txt").write_bytes(b"OTHER")
                with self.assertRaisesRegex(ValueError, "differs"):
                    data.install(archive, pin, output)

    def test_wrong_archive_same_size_and_missing_input_fail(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        pin = self.pin(archive)
        value = bytearray(archive.read_bytes())
        value[-1] ^= 1
        archive.write_bytes(value)
        with self.assertRaisesRegex(ValueError, "differs"):
            data.install(archive, pin, self.root / "out")
        with self.assertRaisesRegex(ValueError, "regular"):
            data.install(self.root / "missing.zip", pin, self.root / "out")

    def test_archive_names_duplicates_links_and_extra_members_rejected(self):
        cases = [
            [("../escape", b"KG7HF", 0)],
            [("fixture/data.txt", b"KG7HF", stat.S_IFLNK | 0o777)],
            [("fixture/data.txt", b"KG7HF", 0), ("fixture/data.txt", b"KG7HF", 0)],
            [("fixture/data.txt", b"KG7HF", 0), ("extra", b"no", 0)],
        ]
        for kind in ("zip", "tar.gz"):
            for index, entries in enumerate(cases):
                with self.subTest(kind=kind, index=index):
                    archive = self.archive(entries, kind)
                    with self.assertRaises(ValueError):
                        data.install(archive, self.pin(archive), self.root / (kind + str(index)))
                    self.assertFalse((self.root / "escape").exists())

    def test_member_hash_and_declared_size_are_checked_before_install(self):
        archive = self.archive([("fixture/data.txt", b"OTHER", 0)])
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            data.install(archive, self.pin(archive), self.root / "wrong")
        archive = self.archive([("fixture/data.txt", b"LONGER", 0)])
        with self.assertRaisesRegex(ValueError, "size"):
            data.install(archive, self.pin(archive), self.root / "long")

    def test_pins_reject_nonportable_collisions_and_expansion(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        for name in ("../x", "C:/x", "a\\b", "a/./b", "CON.txt", "a.", "/root", "a?b", "a*b", "a|b", "a<b", 'a"b', "a\x00b"):
            pin = self.pin(archive, {name: b"x"})
            with self.assertRaises(ValueError):
                data.validate_pin(pin)
        malformed = self.pin(archive)
        malformed["files"] = []
        with self.assertRaisesRegex(ValueError, "inventory"):
            data.validate_pin(malformed)
        pin = self.pin(archive, {"A.txt": b"a", "a.txt": b"b"})
        with self.assertRaisesRegex(ValueError, "colliding"):
            data.validate_pin(pin)
        pin = self.pin(archive)
        pin["files"]["fixture/data.txt"]["bytes"] = data.MAX_FILE + 1
        with self.assertRaises(ValueError):
            data.validate_pin(pin)

    def test_prepared_pins_never_fetch_even_with_token(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        with mock.patch.dict(os.environ, {"GH_TOKEN": "must-not-send"}):
            with self.assertRaisesRegex(ValueError, "prepared"):
                data.fetch(self.pin(archive), self.root / "cache")
        self.assertFalse((self.root / "cache").exists())

    def test_published_download_passes_no_token_and_verifies_result(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        pin = self.pin(archive)
        pin["published"] = True
        import sys
        sys.path.insert(0, str(ROOT / "tools/ci"))
        import fetch_battery_data
        def download(tag, item, destination, token, **kwargs):
            self.assertEqual(token, "")
            self.assertIs(kwargs["anonymous"], True)
            (destination / item["asset"]).write_bytes(archive.read_bytes())
        with mock.patch.dict(os.environ, {"GH_TOKEN": "must-not-send"}):
            with mock.patch.object(fetch_battery_data, "download_api", side_effect=download) as mocked:
                path = data.fetch(pin, self.root / "cache")
                self.assertEqual(data.digest(path), pin["sha256"])
                self.assertEqual(data.fetch(pin, self.root / "cache"), path)
                self.assertEqual(mocked.call_count, 1)

    def test_missing_installed_file_and_unexpected_file_fail(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        pin = self.pin(archive)
        output = data.install(archive, pin, self.root / "out")
        (output / "extra").write_text("unwanted")
        with self.assertRaisesRegex(ValueError, "unexpected"):
            data.install(archive, pin, output)

    def test_image_a_rejects_changed_generator_output_before_packaging(self):
        # The full exact recipe is a separate mandatory preparation check with
        # NumPy. Ordinary archive tests require only the standard library.
        with mock.patch.object(prepare, "image_a_pcm", return_value=b"\0" * 12):
            with self.assertRaisesRegex(ValueError, "retained Image A identity"):
                prepare.main(["image-a", "--output", str(self.root / "bad")])
        self.assertFalse((self.root / "bad").exists())

    def test_ion2g_rejects_missing_wrong_size_and_wrong_hash(self):
        with self.assertRaisesRegex(ValueError, "regular"):
            prepare.ion2g_call(None)
        raw = self.root / "input.raw"
        raw.write_bytes(b"short")
        with self.assertRaisesRegex(ValueError, "size"):
            prepare.ion2g_call(raw)
        raw.write_bytes(b"\0" * 1824000)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            prepare.ion2g_call(raw)
        self.assertFalse((self.root / "package").exists())

    def test_pcm16_wrapper_preserves_samples_and_format(self):
        import wave
        raw = bytes(range(256))
        wav = prepare.pcm16_wav(raw)
        self.assertEqual(len(wav), len(raw) + 44)
        with wave.open(io.BytesIO(wav), "rb") as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(), stream.getframerate()), (1, 2, 48000))
            self.assertEqual(stream.readframes(stream.getnframes()), raw)
        for invalid in (b"", b"x"):
            with self.assertRaisesRegex(ValueError, "complete"):
                prepare.pcm16_wav(invalid)

    def test_package_is_deterministic_licensed_and_installable(self):
        pins = []
        for index in (0, 1):
            out = self.root / str(index)
            pin = prepare.write_pack("example-v1", {"data.txt": b"KG7HF"},
                                     prepare.licensed_readme("Example", "Synthetic test"), out)
            pins.append(pin)
            destination = self.root / ("installed" + str(index))
            data.install(out / pin["asset"], pin, destination)
            self.assertIn("Paul R. Decker", (destination / "example-v1/README.md").read_text())
            self.assertTrue((destination / "example-v1/COPYING").is_file())
        self.assertEqual(pins[0], pins[1])

    def test_stale_custom_pins_cannot_reenable_withdrawn_content(self):
        archive = self.archive([("fixture/data.txt", b"KG7HF", 0)])
        for digest in data.WITHDRAWN_SHA256:
            for member in (False, True):
                pin = self.pin(archive)
                target = pin["files"]["fixture/data.txt"] if member else pin
                target["sha256"] = digest
                with self.assertRaisesRegex(ValueError, "withdrawn"):
                    data.validate_pin(pin)

    def test_withdrawn_preparation_and_catalogue_route_are_unavailable(self):
        name = "m141-offair-" + "1hf" + "aat-v1"
        self.assertNotIn(name, data.catalogue())
        out = self.root / "withdrawn"
        with self.assertRaises(SystemExit) as error:
            prepare.main(["ale-offair", "--output", str(out)])
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(out.exists())

    def test_committed_catalogue_is_valid_and_released_inventory_fetches(self):
        packages = data.catalogue()
        self.assertTrue(packages)
        self.assertEqual({name for name, pin in packages.items() if pin["published"]}, {
            "first-path-v1", "cw-reference-v1", "image-a-v1", "m141-ion2g-call-v1",
            "continuous-inputs-notices-v1",
            "continuous-2400l", "continuous-1200l", "continuous-600l",
            "continuous-300l", "continuous-150l", "continuous-75l",
        })


if __name__ == "__main__":
    unittest.main()
