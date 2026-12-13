# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Publication checks preserve ham calls and refuse unread/opaque payloads."""
import contextlib
import hashlib
import gzip
import tarfile
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "tools/publishing/check_public_content.py"
SPEC = importlib.util.spec_from_file_location("public_content", MODULE)
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


class PublicContentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def file(self, name, body):
        path = self.root / name
        path.write_bytes(body)
        return path

    def review(self, body, method="decoded-payload-reviewed"):
        return {hashlib.sha256(body).hexdigest(): {"method": method, "note": "Reviewed synthetic test payload."}}

    def test_private_docs_paths_are_rejected_in_files_trees_and_members(self):
        for name in ("docs/AI/note.md", "Docs/aI/note.md", "package/docs/ai/note.md"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"Ordinary text")
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "rejected")
            self.assertEqual(check.classify_content(Path(name), {}, b"Text", True, "", 0)["status"], "rejected")
        self.assertTrue(check.internal_document_path(r"package\docs\AI\note.md"))
        rows = check.scan([self.root], {}, 1024)
        self.assertTrue(rows)
        self.assertTrue(all(row["status"] == "rejected" for row in rows))
        self.assertEqual(check.scan([self.root / "docs/AI"], {}, 1024)[0]["status"], "rejected")

    def test_public_docs_and_similar_names_are_allowed(self):
        for name in ("docs/api.md", "docs/ai-guide.md", "docs/api/task.md", "other/AI/note.md"):
            self.assertFalse(check.internal_document_path(name))
            self.assertEqual(check.classify_content(Path(name), {}, b"Guide", True, "", 0)["status"], "text-clear")

    def test_ham_calls_and_longer_nonmatching_tokens_remain(self):
        body = b"KG7HF KB1OGL N5PWU " + b"AAR" + b"1ABCD"
        path = self.file("example.md", body)
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "text-clear")
        self.assertEqual(path.read_bytes(), body)

    def test_known_dotfiles_patches_and_notices_are_plain_text(self):
        for name in (".gitignore", ".gitmodules", ".clang-format", ".dockerignore", "COPYRIGHT", "INDEX.sha256", "fix.patch", "app.code-workspace"):
            path = self.file(name, b"KG7HF\n")
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "text-clear")

    def test_gdb_scripts_are_text_but_payload_controls_still_block(self):
        script = b"# KG7HF debugger commands\nset mem inaccessible-by-default on\n"
        path = self.file("memory.gdb", script)
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "text-clear")
        for body in (script + b"\x00", b"RIFFnot-a-script"):
            path.write_bytes(body)
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "blocked")
        path.write_bytes(script + b"AAR" + b"2XY")
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "rejected")

    def test_legacy_vendor_source_is_strict_and_keeps_literal_checks(self):
        body = b"/* peripheral\x92s register; KG7HF */\n"
        for name in ("vendor.c", "vendor.h", "vendor.cpp", "vendor.hpp"):
            path = self.file(name, body)
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "text-clear")
        for body in (b"/* bad\x81 byte */", b"/* valid\x92 punctuation */\x01", b"\xff\xfeX"):
            path = self.file("bad.c", body)
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "blocked")
        path = self.file("ordinary.txt", b"legacy\x92text")
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "blocked")
        path = self.file("vendor.c", b"/* legacy\x92 " + b"AAD" + b"3XYZ */")
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "rejected")

    def test_large_source_has_bounded_text_classification_and_full_tail_scan(self):
        body = b"/*" + b" " * (3 * 1024 * 1024 + 500000) + b"*/\n"
        path = self.file("device.h", body)
        maximum = 8 * 1024 * 1024
        self.assertEqual(check.inspect_file(path, {}, maximum)["status"], "text-clear")
        path.write_bytes(body[:-3] + b"AFA" + b"4XY */")
        self.assertEqual(check.inspect_file(path, {}, maximum)["status"], "rejected")
        body = b" " * (check.TEXT_LIMIT_BYTES + 32)
        path.write_bytes(body)
        self.assertEqual(check.inspect_file(path, {}, maximum)["status"], "blocked")
        path.write_bytes(body + b"AAR" + b"5X")
        self.assertEqual(check.inspect_file(path, {}, maximum)["status"], "rejected")

    def test_streaming_boundaries_and_large_reviewed_input(self):
        value = b"AFA" + b"8" + b"XY"
        for encoded in (value, value.decode().encode("utf-16-le"), value.decode().encode("utf-16-be")):
            for offset in (65525, 65535, 65536):
                body = b" " * offset + encoded + b" " * 100
                path = self.file("large.raw", body)
                self.assertEqual(check.inspect_file(path, {}, 1024 * 1024)["status"], "rejected")
        body = b"x" * (2 * 1024 * 1024)
        path = self.file("large.raw", body)
        self.assertEqual(check.inspect_file(path, self.review(body), len(body))["status"], "content-reviewed")
        # A prefix continuing beyond a block boundary is not a complete identifier.
        body = b" " * (65536 - len(value)) + value + b"ABCDE "
        path = self.file("long.txt", body)
        self.assertEqual(check.inspect_file(path, {}, 1024 * 1024)["status"], "text-clear")

    def test_streaming_keeps_left_context_and_utf16_byte_offsets(self):
        value = "AFA" + "8" + "XY"
        for offset in (65503, 65504, 65505, 65535):
            body = b" " * (offset - 1) + b"X" + value.encode() + b" " * 80
            path = self.file("long.txt", body)
            self.assertEqual(check.inspect_file(path, {}, 1024 * 1024)["status"], "text-clear")
        for encoding in ("utf-16-le", "utf-16-be"):
            lead = ("\U0001f600" * 100).encode(encoding)
            target = 65526
            body = lead + (" " * ((target - len(lead)) // 2)).encode(encoding)
            body += (value + "ABCDE ").encode(encoding)
            path = self.file("long.raw", body)
            self.assertEqual(check.literal_matches(body), 0)
            self.assertEqual(check.inspect_file(path, self.review(body), 1024 * 1024)["status"], "content-reviewed")

    def test_each_prefix_case_and_suffix_length_is_rejected(self):
        for prefix in ("AAR", "AAD", "AFA", "AAT"):
            for suffix in ("X", "XY", "XYZ"):
                with self.subTest(prefix=prefix, length=len(suffix)):
                    value = (prefix + "2" + suffix).lower()
                    path = self.file("input.txt", ("to " + value + ", end").encode())
                    result = check.inspect_file(path, {}, 1024)
                    self.assertEqual(result["status"], "rejected")
                    self.assertNotIn(value, json.dumps(result))

    def test_encoded_station_forms_reject_paths_text_and_stream_boundaries(self):
        for separator in ("", " ", "\r\n", "\t"):
            value = "1HF" + separator + "AAT"
            for encoding in ("ascii", "utf-16-le", "utf-16-be"):
                for offset in (0, 65525, 65535, 65536):
                    body = b" " * offset + value.lower().encode(encoding) + b" " * 40
                    path = self.file("encoded.raw", body)
                    result = check.inspect_file(path, self.review(body), 1024 * 1024)
                    self.assertEqual(result["status"], "rejected")
            path = self.file(value.replace("\r\n", " ").replace("\t", " ") + ".md", b"ordinary")
            result = check.inspect_file(path, {}, 1024)
            self.assertEqual(result["status"], "rejected")
            self.assertNotIn("1hf", json.dumps(result).lower())

    def test_new_prefix_utf16_and_adjacent_identifier_boundaries(self):
        value = "AAT" + "2XYZ"
        for encoding in ("ascii", "utf-16-le", "utf-16-be"):
            self.assertGreater(check.literal_matches(value.encode(encoding)), 0)
            for text in ("X" + value, value + "Z", "X" + "1HF" + "AAT", "1HF" + "AAT" + "X"):
                self.assertEqual(check.literal_matches((" " + text + " ").encode(encoding)), 0)

    def test_withdrawn_hash_cannot_be_reapproved_even_under_another_name(self):
        body = b"synthetic withdrawn payload"
        digest = hashlib.sha256(body).hexdigest()
        path = self.file("renamed.raw", body)
        with mock.patch.object(check, "WITHDRAWN_SHA256", frozenset((digest,))):
            self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "rejected")
            self.assertEqual(check.classify_content(Path("member.raw"), self.review(body), body, True, digest, 0)["status"], "rejected")

    def test_utf16_both_orders_and_unaligned_binary_metadata(self):
        value = "AFA" + "3" + "XY"
        for encoding in ("utf-16-le", "utf-16-be"):
            for prefix in (b"", b"!"):
                self.assertGreater(check.literal_matches(prefix + value.encode(encoding)), 0)

    def test_paths_are_checked_and_redacted(self):
        value = "AAD" + "4" + "X"
        path = self.file(value + ".md", b"normal content")
        result = check.inspect_file(path, {}, 1024)
        self.assertEqual(result["status"], "rejected")
        self.assertNotIn(value, json.dumps(result))

    def test_opaque_requires_exact_content_review(self):
        body = b"RIFF synthetic data with no readable identifiers"
        path = self.file("fixture.wav", body)
        self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "blocked")
        self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "content-reviewed")
        path.write_bytes(body + b"changed")
        self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "blocked")

    def test_renamed_audio_cannot_use_generic_binary_review(self):
        for name, body in (("renamed.txt", b"RIFFxxxxWAVEpayload"),
                           ("renamed.bin", b"fLaCpayload"), ("capture.mp3", b"opaque")):
            path = self.file(name, body)
            result = check.inspect_file(path, self.review(body, "binary-content-reviewed"), 1024)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "content-reviewed")

    def test_review_does_not_override_literal_hit(self):
        body = b"AAR" + b"5" + b"XY"
        path = self.file("fixture.raw", body)
        self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "rejected")

    def test_binary_named_text_is_not_cleared(self):
        for body in (b"binary\x00text", b"\xffbad", b"RIFFfakeaudio"):
            path = self.file("example.txt", body)
            self.assertEqual(check.inspect_file(path, {}, 1024)["status"], "blocked")

    def test_archive_needs_member_review_and_is_not_extracted(self):
        body = b"PK\x03\x04archive"
        path = self.file("data.zip", body)
        self.assertEqual(check.inspect_file(path, self.review(body), 1024)["status"], "blocked")
        self.assertEqual(check.inspect_file(path, self.review(body, "archive-members-reviewed"), 1024)["status"], "content-reviewed")
        self.assertEqual(list(self.root.iterdir()), [path])

    def tar_fixture(self, entries, extra=b"", **kwargs):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, body in entries:
                info = tarfile.TarInfo(name)
                info.size = len(body)
                for key, value in kwargs.items():
                    setattr(info, key, value)
                archive.addfile(info, io.BytesIO(body))
        raw = output.getvalue() + extra
        body = gzip.compress(raw, mtime=0)
        path = self.file("fixture.tar.gz", body)
        reviews = self.review(body, "archive-members-reviewed")
        return path, reviews

    def test_reviewed_tar_checks_members_even_without_raw_compressed_hits(self):
        value = b"AFA" + b"9XY"
        for name, body, kwargs in (("readme.md", value, {}), (value.decode()+".md", b"KG7HF", {}),
                                  ("ok.md", b"KG7HF", {"uname":value.decode()})):
            path, reviews = self.tar_fixture([(name, body)], **kwargs)
            result = check.inspect_file(path, reviews, 1024*1024)
            self.assertEqual(result["status"], "rejected")
            self.assertNotIn(value.decode(), json.dumps(result))

    def test_reviewed_tar_never_inherits_outer_payload_approval(self):
        payload = b"RIFF synthetic reviewed payload"
        path, reviews = self.tar_fixture([("capture.wav", payload), ("README.md", b"KG7HF")])
        self.assertEqual(check.inspect_file(path, reviews, 1024*1024)["status"], "blocked")
        reviews.update(self.review(payload, "generated-payload-reviewed"))
        result = check.inspect_file(path, reviews, 1024*1024)
        self.assertEqual(result["status"], "content-reviewed")
        self.assertEqual(result["members_checked"], 2)
        # Even explicit opaque review does not waive real uncompressed literals.
        payload = b"AAR" + b"8XY"
        path, reviews = self.tar_fixture([("payload.bin", payload)])
        reviews.update(self.review(payload, "binary-content-reviewed"))
        self.assertEqual(check.inspect_file(path, reviews, 1024*1024)["status"], "rejected")

    def test_reviewed_tar_rejects_extensions_links_nested_and_trailing_data(self):
        for kwargs in ({"type":tarfile.SYMTYPE, "linkname":"target"}, {"type":tarfile.DIRTYPE}):
            path, reviews = self.tar_fixture([("member", b"")], **kwargs)
            self.assertEqual(check.inspect_file(path, reviews, 1024*1024)["status"], "blocked")
        path, reviews = self.tar_fixture([("nested.zip", b"PK\x03\x04opaque")])
        reviews.update(self.review(b"PK\x03\x04opaque", "archive-members-reviewed"))
        self.assertEqual(check.inspect_file(path, reviews, 1024*1024)["status"], "blocked")
        path, reviews = self.tar_fixture([("ok.md", b"KG7HF")], extra=b"hidden")
        self.assertEqual(check.inspect_file(path, reviews, 1024*1024)["status"], "blocked")
        path, reviews = self.tar_fixture([("ok.md", b"KG7HF")])
        body = path.read_bytes() + gzip.compress(b"\0"*512, mtime=0)
        path.write_bytes(body)
        self.assertEqual(check.inspect_file(path, self.review(body,"archive-members-reviewed"), 1024*1024)["status"], "blocked")
        # A real gzip filename is unsupported rather than silently omitted.
        out = io.BytesIO()
        with gzip.GzipFile(filename="metadata", mode="wb", fileobj=out, mtime=0) as stream:
            stream.write(b"payload")
        body = out.getvalue(); path.write_bytes(body)
        self.assertEqual(check.inspect_file(path, self.review(body,"archive-members-reviewed"), 1024*1024)["status"], "blocked")

    def test_reviewed_tar_checks_alignment_padding_and_ignored_header_bytes(self):
        value = b"AAD" + b"8XY"
        for position in (512 + 5, 30):
            path, reviews = self.tar_fixture([("README.md", b"KG7HF")])
            raw = bytearray(gzip.decompress(path.read_bytes()))
            raw[position:position+len(value)] = value
            if position < 512:
                raw[148:156] = b" "*8
                raw[148:156] = ("%06o\0 " % sum(raw[:512])).encode("ascii")
            body = gzip.compress(bytes(raw), mtime=0); path.write_bytes(body)
            checked = check.inspect_file(path,self.review(body,"archive-members-reviewed"),1024*1024)
            self.assertIn(checked["status"], ("blocked", "rejected"))
            self.assertNotIn(value.decode(), json.dumps(checked))

    def test_missing_oversized_and_empty_selection_fail(self):
        path = self.file("large.txt", b"x" * 17)
        self.assertEqual(check.inspect_file(path, {}, 16)["status"], "blocked")
        self.assertEqual(check.inspect_file(self.root / "missing", {}, 16)["status"], "blocked")
        empty = self.root / "empty"
        empty.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.main([str(empty)]), 2)

    def test_review_schema_and_duplicate_hash_fail(self):
        body = b"wave"
        row = {"sha256": hashlib.sha256(body).hexdigest(), "method": "audio-reviewed", "note": "Whole recording listened to."}
        path = self.file("reviews.json", json.dumps([row]).encode())
        self.assertEqual(len(check.load_reviews(path)), 1)
        path.write_text(json.dumps([row, row]))
        with self.assertRaises(ValueError):
            check.load_reviews(path)
        row["method"] = "grep-only"
        path.write_text(json.dumps([row]))
        with self.assertRaises(ValueError):
            check.load_reviews(path)

    def test_directory_name_checked_and_git_metadata_excluded(self):
        directory = self.root / ("AFA" + "6" + "X")
        directory.mkdir()
        (directory / "x.txt").write_text("normal")
        metadata = self.root / ".git"
        metadata.mkdir()
        (metadata / "objects").write_bytes(b"opaque")
        rows = check.scan([self.root], {}, 1024)
        self.assertTrue(any(row["status"] == "rejected" for row in rows))
        self.assertFalse(any(".git" in row["path"] for row in rows))

    def test_exit_codes_are_fail_closed_and_findings_redacted(self):
        self.file("ok.txt", b"KG7HF")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.main([str(self.root)]), 0)
        self.file("unknown.wav", b"audio")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.main([str(self.root)]), 2)
        value = "AAR" + "7" + "XY"
        self.file("reject.txt", value.encode())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(check.main([str(self.root)]), 1)
        self.assertNotIn(value, output.getvalue())


if __name__ == "__main__":
    unittest.main()
