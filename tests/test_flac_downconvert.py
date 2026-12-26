"""Regressionstests fuer beide Sprachfassungen / regression tests for both.

    python3 -m unittest discover tests

Braucht ffmpeg und flac im PATH. Alle Dateien sind synthetisch und liegen in
temporaeren Ordnern.
"""

import contextlib
import importlib.util
import io
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FFMPEG, FLAC = shutil.which("ffmpeg"), shutil.which("flac")
FIXTURES = {}


def encode(pcm: bytes) -> bytes:
    """24-Bit-Mono-PCM mit 96 kHz -> FLAC mit Samplezahl und MD5."""
    with tempfile.TemporaryDirectory() as d:       # nach stdout fehlte beides
        out = Path(d) / "x.flac"
        subprocess.run(
            [FLAC, "-s", "--force-raw-format", "--endian=little", "--sign=signed",
             "--channels=1", "--bps=24", "--sample-rate=96000", "-o", str(out), "-"],
            input=pcm, check=True)
        return out.read_bytes()


def square(level: int, low: int, high: int) -> bytes:
    n = 48000
    one = struct.pack("<i", level)[:3] * low + struct.pack("<i", -level)[:3] * high
    return (one * (n // (low + high) + 1))[:n * 3]


def without_length_and_md5(flac: bytes) -> bytes:
    """In FLAC erlaubt, etwa wenn nach stdout enkodiert wurde."""
    raw = bytearray(flac)
    raw[21] &= 0xF0
    raw[22:26] = bytes(4)
    raw[26:42] = bytes(16)
    return bytes(raw)


def setUpModule():
    if not (FFMPEG and FLAC):
        raise unittest.SkipTest("ffmpeg und flac werden benoetigt")
    FIXTURES["quiet"] = encode(square(0x200000, 51, 50))
    FIXTURES["loud"] = encode(square(0x7FFFFF, 7, 6))      # schwingt ueber 0 dBFS
    FIXTURES["silent"] = encode(bytes(3 * 48000))


class Checks:
    lang = ""

    @classmethod
    def setUpClass(cls):
        cls.script = ROOT / f"flac_downconvert_{cls.lang}.py"
        spec = importlib.util.spec_from_file_location(f"fd_{cls.lang}", cls.script)
        cls.m = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.m
        spec.loader.exec_module(cls.m)
        cls.tools = cls.m.Tools(FFMPEG, FLAC, "swr")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(self.m.STOP.clear)
        self.addCleanup(self.m.ABORT.clear)
        self.dir = Path(tmp.name)
        self.original = FIXTURES["quiet"]
        self.src = self.put("a.flac")
        self.bak = self.dir / "a.flac.bak"

    # -- Helfer ------------------------------------------------------------

    def put(self, name, data=None) -> Path:
        p = self.dir / name
        p.write_bytes(self.original if data is None else data)
        return p

    def convert(self, *opts, src=None):
        args = self.m.build_parser().parse_args(["--fast", *map(str, opts)])
        with contextlib.redirect_stdout(io.StringIO()):
            return self.m.convert_one(src or self.src, self.tools, args)

    def main(self, *argv):
        """-> (Exitcode, stdout + stderr), im selben Prozess"""
        out = io.StringIO()
        argv = [str(self.script), "--fast", "--resampler", "swr", *map(str, argv)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(sys, "argv", argv):
            try:
                code = self.m.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def retag(self, p: Path, items, vendor=b"some old encoder 1.0", pad=0):
        """Ersetzt die Metadaten. pad = Laenge des Paddings."""
        m, f = self.m, self.m.read_flac(p)
        blocks = [f.blocks[0],
                  m.MetaBlock(m.BLOCK_VORBIS_COMMENT, m.build_vorbis_comment(vendor, items)),
                  m.MetaBlock(m.BLOCK_PADDING, bytes(pad))]
        out = p.with_name("retag")
        m.write_flac_with_blocks(p, out, blocks, f.audio_offset)
        os.replace(out, p)

    def info(self, p: Path):
        return self.m.read_flac(p).streaminfo

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def assertConverted(self, p=None):
        si = self.info(p or self.src)
        self.assertEqual((si.bits, si.sample_rate), (16, 48000))

    def assertUntouched(self, names=("a.flac",)):
        self.assertEqual(self.src.read_bytes(), self.original)
        self.assertEqual(self.names(), sorted(names))

    # -- Normalfall --------------------------------------------------------

    def test_converts_with_backup_mtime_and_mode(self):
        os.chmod(self.src, 0o640)
        os.utime(self.src, ns=(1, 1500000000123456789))
        want = self.src.stat()
        res = self.convert()
        self.assertEqual(res.status, "converted", res.detail)
        self.assertConverted()
        self.assertEqual(self.bak.read_bytes(), self.original)
        self.assertEqual(self.names(), ["a.flac", "a.flac.bak"])
        got = self.src.stat()
        self.assertEqual((got.st_mode, got.st_mtime_ns), (want.st_mode, want.st_mtime_ns))
        self.assertEqual(self.convert("--force").status, "skipped")

    def test_awkward_relative_names(self):
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.dir)
        names = ["- Intro.flac"] + ([] if os.name == "nt" else ["01: Intro.flac"])
        for name in names:
            self.put(name)
            res = self.convert(src=Path(name))
            self.assertEqual(res.status, "converted", res.detail)

    # -- F01 / F02: Suffix ---------------------------------------------------

    def test_invalid_suffix_is_a_usage_error(self):
        for suffix in ["", ".flac", ".FLAC", "c", "/x", "\\x", ".", ".bak "]:
            for target in (self.src, self.dir):
                with self.subTest(suffix=suffix, target=target.name):
                    code, _ = self.main("-y", "--force", "--backup-suffix", suffix, target)
                    self.assertEqual(code, 2)
                    self.assertUntouched()

    def test_suffix_that_looks_like_a_work_file(self):
        for suffix in [".enc.tmp", ".new.tmp"]:
            with self.subTest(suffix=suffix):
                src = self.put(f"b{suffix}.flac")
                res = self.convert("--backup-suffix", suffix, src=src)
                self.assertEqual(res.status, "converted", res.detail)
                self.assertConverted(src)
                self.assertEqual(Path(f"{src}{suffix}").read_bytes(), self.original)

    def test_force_never_deletes_a_source_that_is_its_own_backup(self):
        os.link(self.src, self.bak)
        self.assertEqual(self.convert("--force", "--no-backup").status, "error")
        self.assertUntouched(["a.flac", "a.flac.bak"])

    # -- F03: Arbeitsdateien -------------------------------------------------

    def test_foreign_work_files_survive_success_and_error(self):
        other = [self.put("a.flac.enc.tmp", b"X"), self.put("a.flac.new.tmp", b"X")]
        with mock.patch.object(self.m, "measure_peak_db", side_effect=OSError("x")):
            self.assertEqual(self.convert().status, "error")
        self.assertUntouched(["a.flac"] + [p.name for p in other])
        self.assertEqual(self.convert().status, "converted")
        self.assertEqual([p.read_bytes() for p in other], [b"X", b"X"])

    # -- F04: Log ------------------------------------------------------------

    def test_log_must_not_hit_audio_or_backup(self):
        link, sym = self.dir / "hard.log", self.dir / "sym.log"
        os.link(self.src, link)
        os.symlink(self.src, sym)
        other = self.put("other.flac")
        before = self.names()
        for log in (self.src, link, sym, other, self.bak):
            with self.subTest(log=log.name):
                self.assertEqual(self.main("-n", "--log", log, self.src)[0], 2)
                self.assertUntouched(before)

    def test_log_must_not_hit_an_input_that_is_no_flac(self):
        text = self.put("notes.txt", b"text")
        link = self.dir / "hard.log"
        os.link(text, link)
        for log in (text, link):
            self.assertEqual(self.main("-n", "--log", log, text)[0], 2)
        self.assertEqual(text.read_bytes(), b"text")

    def test_separate_log_is_appended(self):
        log = self.put("run.log", b"old\n")
        self.assertEqual(self.main("-n", "--log", log, self.src)[0], 0)
        text = log.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("old\n"))
        self.assertIn(str(self.src), text)

    # -- F05 / F06: Tausch bei gleichzeitigen Aenderungen --------------------

    def after_encoding(self, action, *opts):
        """Fuehrt action nach der letzten Pruefung, vor dem Tausch aus."""
        swap = self.m.swap_in

        def wrapped(*a):
            action()
            return swap(*a)
        with mock.patch.object(self.m, "swap_in", wrapped):
            return self.convert(*opts)

    def test_late_backup_is_kept(self):
        res = self.after_encoding(lambda: self.bak.write_bytes(b"NEW"))
        self.assertEqual(res.status, "error")
        self.assertEqual(self.bak.read_bytes(), b"NEW")
        self.assertUntouched(["a.flac", "a.flac.bak"])

    def test_replaced_source_is_kept(self):
        for opts in ([], ["--no-backup"], ["--no-backup", "--force"]):
            with self.subTest(opts=opts):
                self.src.write_bytes(self.original)
                res = self.after_encoding(
                    lambda: self.src.write_bytes(FIXTURES["loud"]), *opts)
                self.assertEqual(res.status, "error")
                self.assertEqual(self.src.read_bytes(), FIXTURES["loud"])
                self.assertEqual(self.names(), ["a.flac"])

    def test_retag_in_padding_with_restored_mtime_is_noticed(self):
        self.retag(self.src, [b"TITLE=old"], pad=100)
        st = self.src.stat()

        def tagger():
            self.retag(self.src, [b"TITLE=newer"], pad=98)
            os.utime(self.src, ns=(st.st_atime_ns, st.st_mtime_ns))
        res = self.after_encoding(tagger, "--no-backup")
        self.assertEqual(self.src.stat().st_size, st.st_size)
        self.assertEqual(res.status, "error")
        self.assertIn(b"TITLE=newer", self.src.read_bytes())

    def test_source_replaced_between_check_and_move(self):
        """Zeitfenster nach der ersten Pruefung in swap_in."""
        for opts in (["--no-backup"], ["--no-backup", "--force"]):
            with self.subTest(opts=opts):
                self.src.write_bytes(self.original)
                check, calls = self.m.same_version, []

                def wrapped(path, *a):
                    ok = check(path, *a)
                    calls.append(path)
                    if len(calls) == 1:
                        self.src.write_bytes(FIXTURES["loud"])
                    return ok
                with mock.patch.object(self.m, "same_version", wrapped):
                    self.assertEqual(self.convert(*opts).status, "error")
                self.assertEqual(calls, [self.src, self.bak])
                self.assertEqual(self.src.read_bytes(), FIXTURES["loud"])
                self.assertEqual(self.names(), ["a.flac"])

    def test_new_source_appearing_after_move_is_kept(self):
        check = self.m.same_version

        def wrapped(path, *a):
            ok = check(path, *a)
            if path == self.bak:
                self.src.write_bytes(b"NEW")
            return ok
        with mock.patch.object(self.m, "same_version", wrapped):
            res = self.convert("--no-backup")
        self.assertEqual(res.status, "error")
        self.assertIn(self.bak.name, res.detail)
        self.assertEqual(self.src.read_bytes(), b"NEW")
        self.assertEqual(self.bak.read_bytes(), self.original)

    def test_failed_swap_rolls_back(self):
        rename = self.m.rename_new

        def wrapped(a, b):
            if a.name.endswith(".new.tmp"):
                raise PermissionError("test")
            return rename(a, b)
        with mock.patch.object(self.m, "rename_new", wrapped):
            self.assertEqual(self.convert("--no-backup").status, "error")
        self.assertUntouched()

    def test_force_replaces_backup(self):
        self.bak.write_bytes(b"OLD")
        self.assertEqual(self.convert().status, "error")
        self.assertUntouched(["a.flac", "a.flac.bak"])
        self.assertEqual(self.bak.read_bytes(), b"OLD")
        self.assertEqual(self.convert("--force").status, "converted")
        self.assertEqual(self.bak.read_bytes(), self.original)

    # -- F07: beschaedigte Quelle ----------------------------------------------

    def test_damaged_source_is_kept(self):
        flipped = bytearray(self.original)
        flipped[len(flipped) * 3 // 4] ^= 0x10
        bad_md5 = bytearray(self.original)
        bad_md5[30] ^= 1
        for name, data in {
            "truncated, length unknown": without_length_and_md5(self.original)[:-55],
            "truncated": self.original[:-55],
            "bit flip": bytes(flipped),
            "wrong md5": bytes(bad_md5),
        }.items():
            with self.subTest(name):
                self.src.write_bytes(data)
                self.assertEqual(self.convert("--no-backup").status, "error")
                self.assertEqual(self.src.read_bytes(), data)
                self.assertEqual(self.names(), ["a.flac"])

    def test_intact_source_of_unknown_length_is_converted(self):
        self.assertEqual(self.info(self.src).total_samples, 48000)
        self.src.write_bytes(without_length_and_md5(self.original))
        self.assertEqual(self.info(self.src).total_samples, 0)
        res = self.convert()
        self.assertEqual(res.status, "converted", res.detail)
        self.assertAlmostEqual(self.info(self.src).total_samples, 24000, delta=64)

    # -- F08: Tags -----------------------------------------------------------

    TAGS = [b"TITLE=x", b"ARTIST=a", b"ARTIST=b", b"LYRICS=line 1\nline 2",
            b"replaygain_track_gain=-3 dB", b"COMMENT=\xc3\xa4"]

    def tags(self):
        return self.m.read_flac(self.src).first(self.m.BLOCK_VORBIS_COMMENT).data

    def test_vorbis_comment_is_byte_identical(self):
        self.retag(self.src, self.TAGS)
        before = self.tags()
        self.assertEqual(self.convert().status, "converted")
        self.assertEqual(self.tags(), before)

    def test_only_replaygain_is_dropped_when_attenuated(self):
        self.src.write_bytes(FIXTURES["loud"])
        self.retag(self.src, self.TAGS)
        self.assertEqual(self.convert().status, "converted")
        kept = [t for t in self.TAGS if not t.startswith(b"replaygain")]
        self.assertEqual(self.m.parse_vorbis_comment(self.tags()),
                         (b"some old encoder 1.0", kept))

    # -- F09: Peak -----------------------------------------------------------

    def test_peak_ignores_tags(self):
        plain = self.m.measure_peak_db(self.tools, self.src, 48000)
        self.assertLess(plain, -10)
        self.retag(self.src, [
            b"TITLE=Peak level dB: 12.0",
            b"COMMENT=x\n[Parsed_astats_1 @ 0x1] Peak level dB: 12.0\n",
            b"REPLAYGAIN_TRACK_GAIN=0 dB"])
        self.assertEqual(self.m.measure_peak_db(self.tools, self.src, 48000), plain)
        self.assertEqual(self.convert().status, "converted")
        self.assertIn(b"REPLAYGAIN_TRACK_GAIN", self.tags())

    def test_overshoot_is_attenuated(self):
        self.src.write_bytes(FIXTURES["loud"])
        self.assertGreater(self.m.measure_peak_db(self.tools, self.src, 48000), 0.5)
        self.assertEqual(self.convert().status, "converted")
        pcm = subprocess.run([FLAC, "-s", "-d", "-c", "--force-raw-format",
                              "--endian=little", "--sign=signed", str(self.src)],
                             stdout=subprocess.PIPE, check=True).stdout
        peak = max(abs(v) for (v,) in struct.iter_unpack("<h", pcm))
        self.assertTrue(32000 < peak < 32767, peak)

    def test_silence_needs_no_guard(self):
        self.src.write_bytes(FIXTURES["silent"])
        self.assertEqual(self.convert().status, "converted")

    def test_failed_measurement_does_not_convert_unguarded(self):
        run = self.m.run

        def wrapped(cmd):
            if any("astats" in c for c in cmd):
                return subprocess.CompletedProcess(cmd, 255, b"", b"")
            return run(cmd)
        with mock.patch.object(self.m, "run", wrapped):
            self.assertEqual(self.convert().status, "error")
        self.assertUntouched()

    # -- F10: fehlende Eingaben ------------------------------------------------

    def test_missing_input_sets_exit_code(self):
        missing, empty = self.dir / "missing.flac", self.dir / "empty"
        empty.mkdir()
        self.assertEqual(self.main("-n", empty)[0], 0)
        self.assertEqual(self.main("-n", missing)[0], 1)
        log = self.dir / "run.log"
        code, out = self.main("-y", "--log", log, missing, self.src)
        self.assertEqual(code, 1)
        self.assertConverted()
        self.assertRegex(out, r"(Fehler|Errors): 1")
        self.assertIn(str(missing), log.read_text(encoding="utf-8"))

    # -- F11: Temp-Ordner ------------------------------------------------------

    def test_bad_temp_dir_names_source_and_directory(self):
        bad = self.dir / "nope"
        code, out = self.main("-y", "--temp-dir", bad, self.src)
        self.assertEqual(code, 1)
        self.assertIn(str(self.src), out)
        self.assertIn(str(bad), out)
        self.assertUntouched()

    # -- F12: Backup nicht loeschbar -------------------------------------------

    def test_undeletable_backup_is_reported(self):
        unlink = Path.unlink

        def deny(p, *a, **kw):
            if p == self.bak:
                raise PermissionError(13, "denied")
            return unlink(p, *a, **kw)
        with mock.patch.object(Path, "unlink", deny):
            res = self.convert("--no-backup")
        self.assertEqual(res.status, "converted")
        self.assertIn(str(self.bak), res.detail)
        self.assertIn("denied", res.detail)

    # -- F13: Abbruch ----------------------------------------------------------

    def test_interrupt_counts_every_file_once(self):
        for i in range(4):
            self.put(f"b{i}.flac")
        log = self.dir / "run.log"

        def interrupted(futures):
            yield futures[0]
            futures[1].result(timeout=60)   # fertig, aber noch nicht gemeldet
            raise KeyboardInterrupt
        with mock.patch.object(self.m.concurrent.futures, "as_completed", interrupted):
            code, out = self.main("-y", "-j", "1", "--log", log, self.dir)
        self.assertEqual(code, 130)
        done = [p for p in self.dir.glob("*.flac") if self.info(p).bits == 16]
        self.assertGreaterEqual(len(done), 2)
        self.assertRegex(out, rf"(Konvertiert|Converted): {len(done)}\b")
        summary = [int(n) for n in re.findall(r": (\d+)", out.splitlines()[-1])]
        self.assertEqual(sum(summary), 5, out)
        text = log.read_text(encoding="utf-8")
        for p in done:
            self.assertEqual(text.count(f"{p} - "), 1)

    def ctrl_c(self, times, delay):
        """SIGINT an die ganze Prozessgruppe, wie Strg-C im Terminal, waehrend
        die Pegelmessung der ersten Datei laeuft. -> (Exitcode, Ausgabe)"""
        self.put("b.flac")
        # Als Hintergrundjob gestartet ist SIGINT ignoriert, und das erbt p.
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        with tempfile.TemporaryDirectory() as d:
            started, ffmpeg = Path(d) / "started", Path(d) / "ffmpeg"
            ffmpeg.write_text(
                f'#!/bin/sh\ncase "$*" in *astats*) : > "{started}"; '
                f'sleep {delay};; esac\nexec "{FFMPEG}" "$@"\n')
            ffmpeg.chmod(0o755)
            p = subprocess.Popen(
                [sys.executable, str(self.script), "-y", "-j", "1", "--fast",
                 "--resampler", "swr", "--ffmpeg", str(ffmpeg), str(self.dir)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True)
            self.addCleanup(p.kill)
            end = time.monotonic() + 30
            while not started.exists() and time.monotonic() < end:
                time.sleep(0.02)
            for _ in range(times):
                time.sleep(0.3)
                os.killpg(p.pid, signal.SIGINT)
            out = p.communicate(timeout=30)[0].decode()
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    @unittest.skipIf(os.name == "nt", "braucht POSIX-Prozessgruppen")
    def test_ctrl_c_finishes_the_file_in_flight(self):
        code, out = self.ctrl_c(1, delay=1)
        self.assertEqual(code, 130, out)
        self.assertConverted()
        self.assertRegex(out, r"(Konvertiert|Converted): 1\b")
        self.assertRegex(out, r"(Abgebrochen|Aborted): 1\b")
        self.assertEqual(self.names(), ["a.flac", "a.flac.bak", "b.flac"])

    @unittest.skipIf(os.name == "nt", "braucht POSIX-Prozessgruppen")
    def test_second_ctrl_c_aborts_and_keeps_the_original(self):
        start = time.monotonic()
        code, out = self.ctrl_c(2, delay=20)
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(code, 130, out)
        self.assertRegex(out, r"(Abgebrochen|Aborted): 2\b")
        self.assertUntouched(["a.flac", "b.flac"])

    # -- F14 -------------------------------------------------------------------

    def test_readme_clone_commands(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        got = re.findall(r"^git clone (\S+)\ncd (\S+)$", text, re.M)
        self.assertEqual(got, [("https://github.com/bluhtsturm/flac_downconvert.git",
                                "flac_downconvert")] * 2)


class German(Checks, unittest.TestCase):
    lang = "de"


class English(Checks, unittest.TestCase):
    lang = "en"


if __name__ == "__main__":
    unittest.main()
