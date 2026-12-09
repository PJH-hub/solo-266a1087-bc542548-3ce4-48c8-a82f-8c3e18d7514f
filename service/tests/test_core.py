"""Unit tests for arfmt/elfread/packager core (stdlib unittest).

The ELF/packager integration tests build tiny C objects with the system GNU
toolchain when available; the format tests are pure byte craft and always run.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import arfmt, packager  # noqa: E402
from app.errors import ArchiveMagic, ArchiveTruncated  # noqa: E402
from app.packager import analyze  # noqa: E402


def craft_thin() -> bytes:
    """A minimal valid thin archive with two inline-named ordinary records."""
    h = arfmt._ar_header  # noqa: SLF001

    def rec(name: str, size: int) -> bytes:
        nf = name.encode()
        nf = nf + b" " * (16 - len(nf))
        return h(nf, size, mtime=0, uid=0, gid=0, mode=0o644)

    return arfmt.AR_MAGIC_THIN + rec("alpha.o/", 10) + rec("beta.o/", 20)


class ArFormatTests(unittest.TestCase):
    def test_parse_minimal_thin(self) -> None:
        arc = arfmt.parse_archive(craft_thin())
        self.assertEqual(arc.kind, "thin")
        names = [m.name for m in arc.ordinary_members()]
        self.assertEqual(names, ["alpha.o", "beta.o"])
        members = arc.ordinary_members()
        self.assertTrue(all(m.thin_external for m in members))
        self.assertEqual([m.header_offset for m in members], [8, 68])
        self.assertEqual(members[1].size, 20)

    def test_bad_magic_reports_offset(self) -> None:
        with self.assertRaises(ArchiveMagic) as cm:
            arfmt.parse_archive(b"BADMAGIC" + b"\x00" * 32, source_path="x.a")
        err = cm.exception
        self.assertEqual(err.location["offset"], 0)
        self.assertIn("BADMAGIC", err.location["actual_magic_ascii"])

    def test_truncated_header_reports_record_offset(self) -> None:
        good = craft_thin()
        cut = good[: 68 + 30]  # second header is 60 bytes, only 30 present
        with self.assertRaises(ArchiveTruncated) as cm:
            arfmt.parse_archive(cut)
        loc = cm.exception.location
        self.assertEqual(loc["offset"], 68)
        self.assertEqual(loc["available_bytes"], 30)
        self.assertEqual(loc["needed_bytes"], 60)

    def test_bad_end_marker(self) -> None:
        buf = bytearray(craft_thin())
        buf[8 + 58] = ord("X")  # corrupt `\n` end marker second byte
        with self.assertRaises(Exception) as cm:
            arfmt.parse_archive(bytes(buf))
        self.assertEqual(cm.exception.location["offset"], 8 + 58)

    def test_writer_roundtrip_and_order_duplicate_basenames(self) -> None:
        members = [
            arfmt.OutputMember(name="obj/d2/util.o", data=b"\x7fELF-second", symbols=["util_d2"]),
            arfmt.OutputMember(name="obj/d1/util.o", data=b"\x7fELF-first!!", symbols=["util_d1"]),
            arfmt.OutputMember(name="chain/top.o", data=b"\x7fELF-top", symbols=["chain_top"]),
        ]
        out = arfmt.write_fat_archive(members)
        self.assertTrue(out.startswith(arfmt.AR_MAGIC_FAT))
        self.assertFalse(out.startswith(arfmt.AR_MAGIC_THIN))
        parsed = arfmt.parse_archive(out)
        self.assertEqual(parsed.kind, "fat")
        got = parsed.ordinary_members()
        self.assertEqual([m.name for m in got],
                         ["obj/d2/util.o", "obj/d1/util.o", "chain/top.o"])
        self.assertEqual([m.data for m in got], [m.data for m in members])
        # Symbol index maps each symbol to its member header offset.
        self.assertEqual(parsed.index_names_by_offset[got[0].header_offset], ["util_d2"])
        self.assertEqual(parsed.index_names_by_offset[got[1].header_offset], ["util_d1"])
        self.assertEqual(parsed.index_names_by_offset[got[2].header_offset], ["chain_top"])

    def test_writer_odd_size_padding(self) -> None:
        out = arfmt.write_fat_archive([
            arfmt.OutputMember(name="odd.o", data=b"abc", symbols=["odd_sym"])  # size 3 odd
        ])
        parsed = arfmt.parse_archive(out)
        m = parsed.ordinary_members()[0]
        self.assertEqual(m.data, b"abc")
        self.assertEqual(m.header_offset + 60 + 3 + 1, len(out) or m.header_offset + 64)

    def test_streaming_writer_matches_inmemory_bytes(self) -> None:
        """The chunk/callback streaming writer must emit the identical image."""
        members = [
            arfmt.OutputMember(name="obj/d2/util.o", data=b"\x7fELF" + b"x" * 100,
                               symbols=["util_d2"]),  # even
            arfmt.OutputMember(name="odd.o", data=b"abc", symbols=["odd_sym", "extra"]),  # odd
            arfmt.OutputMember(name="chain/top.o", data=b"\x7fELF-top" + b"y" * 7,
                               symbols=["chain_top"]),  # odd
        ]
        expected = arfmt.write_fat_archive(members)

        entries = [
            arfmt.ArchiveEntry(name=m.name, size=len(m.data), symbols=m.symbols,
                               mode=m.mode, mtime=m.mtime, uid=m.uid, gid=m.gid)
            for m in members
        ]
        sink = io.BytesIO()

        def copy_payload(i: int, _entry: arfmt.ArchiveEntry, fh: io.BytesIO) -> int:
            # Stream in 7-byte chunks, like the file-backed copy path.
            data = members[i].data
            for start in range(0, len(data), 7):
                fh.write(data[start:start + 7])
            return len(data)

        total = arfmt.write_streaming_archive(sink, entries, copy_payload)
        streamed = sink.getvalue()
        self.assertEqual(total, len(expected))
        self.assertEqual(streamed, expected)
        parsed = arfmt.parse_archive(streamed)
        self.assertEqual([m.name for m in parsed.ordinary_members()],
                         [m.name for m in members])


@unittest.skipUnless(shutil.which("gcc") and shutil.which("ar"), "GNU toolchain required")
class PackagerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fwpkg-test-"))
        (self.tmp / "d1").mkdir()
        (self.tmp / "d2").mkdir()
        (self.tmp / "lib").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cc(self, src: str, out: Path, extra: tuple[str, ...] = ()) -> None:
        subprocess.run(["gcc", "-std=c11", "-O0", "-c", str(self.tmp / src),
                        "-o", str(out), *extra], check=True, capture_output=True)

    def test_duplicate_symbol_first_provider_wins(self) -> None:
        (self.tmp / "a").mkdir(exist_ok=True)
        (self.tmp / "b").mkdir(exist_ok=True)
        (self.tmp / "main.c").write_text(
            "int dup(void); int main(void){ return dup(); }\n")
        (self.tmp / "a" / "dup.c").write_text("int dup(void){ return 1; }\n")
        (self.tmp / "b" / "dup.c").write_text("int dup(void){ return 2; }\n")
        self._cc("main.c", self.tmp / "main.o")
        self._cc("a/dup.c", self.tmp / "a" / "dup.o")
        self._cc("b/dup.c", self.tmp / "b" / "dup.o")
        subprocess.run(["ar", "rcT", str(self.tmp / "lib" / "dup.a"),
                        "a/dup.o", "b/dup.o"], cwd=self.tmp, check=True)
        result = analyze(self.tmp, "main.o", "lib/dup.a")
        names = [m["name"] for m in result.manifest["members"]]
        # Only the first archive member defining the needed symbol is taken.
        self.assertEqual(len(names), 1)
        self.assertIn("a/dup.o", names[0])
        packed = self.tmp.parent / f"{self.tmp.name}_dup.a"
        packed.write_bytes(result.archive_bytes)
        binp = self.tmp / "dupprog"
        link = subprocess.run(["gcc", str(self.tmp / "main.o"), str(packed), "-o", str(binp)],
                              capture_output=True, text=True)
        self.assertEqual(link.returncode, 0, link.stderr)
        run = subprocess.run([str(binp)], capture_output=True)
        self.assertEqual(run.returncode, 1)  # first provider returns 1

    def test_closure_same_name_and_order_and_relink(self) -> None:
        (self.tmp / "main.c").write_text(
            "int a(void); int b(void); int main(void){ return a()+b(); }\n")
        (self.tmp / "d1" / "u.c").write_text("int a(void){ return 1; }\n")
        (self.tmp / "d2" / "u.c").write_text("int b(void){ return 2; }\n")
        (self.tmp / "unused.c").write_text("int z(void){ return 9; }\n")
        self._cc("main.c", self.tmp / "main.o")
        self._cc("d1/u.c", self.tmp / "d1" / "u.o")
        self._cc("d2/u.c", self.tmp / "d2" / "u.o")
        self._cc("unused.c", self.tmp / "unused.o")
        subprocess.run(["ar", "rcT", str(self.tmp / "lib" / "t.a"),
                        "d2/u.o", "unused.o", "d1/u.o"], cwd=self.tmp, check=True)

        result = analyze(self.tmp, "main.o", "lib/t.a")
        names = [m["name"] for m in result.manifest["members"]]
        self.assertEqual(names, ["d2/u.o", "d1/u.o"])  # unused filtered, order kept
        self.assertEqual(result.manifest["output"]["member_count"], 2)

        # The produced library lives OUTSIDE the build tree (like samples/work).
        packed = self.tmp.parent / f"{self.tmp.name}_packed.a"
        packed.write_bytes(result.archive_bytes)
        binp = self.tmp / "prog"
        link = subprocess.run(["gcc", str(self.tmp / "main.o"), str(packed), "-o", str(binp)],
                              capture_output=True, text=True)
        self.assertEqual(link.returncode, 0, link.stderr)
        run = subprocess.run([str(binp)], capture_output=True)
        self.assertEqual(run.returncode, 3)  # 1 + 2

        # Move the whole build tree away; the packed lib must still link.
        moved = self.tmp.parent / (self.tmp.name + "_moved")
        os.rename(self.tmp, moved)
        try:
            link2 = subprocess.run(["gcc", str(moved / "main.o"), str(packed),
                                     "-o", str(moved / "prog2")],
                                    capture_output=True, text=True)
            self.assertEqual(link2.returncode, 0, link2.stderr)
            run2 = subprocess.run([str(moved / "prog2")], capture_output=True)
            self.assertEqual(run2.returncode, 3)
        finally:
            os.rename(moved, self.tmp)

    def test_stage_package_streams_to_file_with_matching_sha_and_cleanup(self) -> None:
        (self.tmp / "main.c").write_text(
            "int a(void); int b(void); int main(void){ return a()+b(); }\n")
        (self.tmp / "d1" / "u.c").write_text("int a(void){ return 1; }\n")
        (self.tmp / "d2" / "u.c").write_text("int b(void){ return 2; }\n")
        self._cc("main.c", self.tmp / "main.o")
        self._cc("d1/u.c", self.tmp / "d1" / "u.o")
        self._cc("d2/u.c", self.tmp / "d2" / "u.o")
        subprocess.run(["ar", "rcT", str(self.tmp / "lib" / "t.a"),
                        "d2/u.o", "d1/u.o"], cwd=self.tmp, check=True)

        stage = self.tmp / "stage"
        old_stage_env = os.environ.get("PACK_STAGE_DIR")
        os.environ["PACK_STAGE_DIR"] = str(stage)
        try:
            staged = packager.stage_package(self.tmp, "main.o", "lib/t.a")
            try:
                self.assertTrue(staged.path.is_file())
                body = staged.path.read_bytes()
                self.assertEqual(body[:8], arfmt.AR_MAGIC_FAT)
                body_sha = hashlib.sha256(body).hexdigest()
                # The staging digest, the manifest digest and the actual file
                # bytes must all agree (the HTTP SHA header uses this value).
                self.assertEqual(staged.sha256, body_sha)
                self.assertEqual(staged.manifest["output"]["sha256"], body_sha)
                self.assertEqual(staged.size_bytes, len(body))
                self.assertEqual(staged.manifest["output"]["member_count"], 2)
                # The staged archive is independently parseable and links.
                parsed = arfmt.parse_archive(body)
                self.assertEqual([m.name for m in parsed.ordinary_members()],
                                 ["d2/u.o", "d1/u.o"])
                binp = self.tmp / "stage_prog"
                link = subprocess.run(["gcc", str(self.tmp / "main.o"), str(staged.path),
                                      "-o", str(binp)], capture_output=True, text=True)
                self.assertEqual(link.returncode, 0, link.stderr)
                run = subprocess.run([str(binp)], capture_output=True)
                self.assertEqual(run.returncode, 3)
            finally:
                packager.remove_stage_file(staged.path)
            self.assertFalse(staged.path.exists())
            self.assertEqual(list(stage.glob("fwpack-*.a")), [])
        finally:
            if old_stage_env is None:
                os.environ.pop("PACK_STAGE_DIR", None)
            else:
                os.environ["PACK_STAGE_DIR"] = old_stage_env

        # The file-output helper used by the CLI produces the same contract.
        out_a = self.tmp / "cli" / "packed.a"
        manifest = packager.package_to_file(self.tmp, "main.o", "lib/t.a", out_a)
        self.assertTrue(out_a.is_file())
        self.assertEqual(manifest["output"]["sha256"],
                         hashlib.sha256(out_a.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main(verbosity=2)
