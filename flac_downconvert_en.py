#!/usr/bin/env python3
"""
flac_downconvert.py - Down-convert FLAC files to 16 bit with minimal loss.

Target format:
  * 16 bit, always
  * Sample rate: the rate family is preserved
        44100  -> 44100      88200  -> 44100      176400 -> 44100
        48000  -> 48000      96000  -> 48000      192000 -> 48000
    Anything at or below 48 kHz is left alone. Never upsamples.

Per file:
  1. Read STREAMINFO straight from the file (no ffprobe needed) and check
     the source with flac -t; damaged files are left untouched
  2. If resampling: measure the peak of the resampled signal and, if it
     exceeds 0 dBFS, attenuate by exactly enough to avoid clipping
  3. ffmpeg (soxr, else swr) -> 16-bit WAV, RF64 beyond 4 GB, with dither
  4. Local flac binary, highest compression (-8 -e -p), with --verify
  5. Carry over VORBIS_COMMENT, PICTURE, APPLICATION and (only if the
     sample rate is unchanged) CUESHEET byte for byte from the original
  6. flac -t as an integrity check
  7. Move the original to *.flac.bak, put the new file in its place,
     restore mtime and permissions. If the source changed or a backup
     appeared in the meantime, nothing is swapped

Requirements: ffmpeg and flac on PATH. Otherwise just Python >= 3.8.
Runs on Linux, macOS and Windows.

License: MIT
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

__version__ = "1.1.0"

# --------------------------------------------------------------------------
# FLAC metadata blocks
# --------------------------------------------------------------------------

BLOCK_STREAMINFO = 0
BLOCK_PADDING = 1
BLOCK_APPLICATION = 2
BLOCK_SEEKTABLE = 3
BLOCK_VORBIS_COMMENT = 4
BLOCK_CUESHEET = 5
BLOCK_PICTURE = 6

MAX_BLOCK_LEN = 0xFFFFFF
PADDING_BYTES = 8192

TARGET_BITS = 16


class FlacError(Exception):
    pass


@dataclass
class MetaBlock:
    btype: int
    data: bytes


@dataclass
class StreamInfo:
    sample_rate: int
    channels: int
    bits: int
    total_samples: int


@dataclass
class FlacFile:
    blocks: list
    audio_offset: int
    streaminfo: StreamInfo

    def first(self, btype):
        for b in self.blocks:
            if b.btype == btype:
                return b
        return None

    def all_of(self, btype):
        return [b for b in self.blocks if b.btype == btype]


def parse_streaminfo(data: bytes) -> StreamInfo:
    """STREAMINFO is a packed bit field; see the FLAC specification."""
    if len(data) < 34:
        raise FlacError("STREAMINFO too short")
    sample_rate = (data[10] << 12) | (data[11] << 4) | (data[12] >> 4)
    channels = ((data[12] >> 1) & 0x07) + 1
    bits = (((data[12] & 0x01) << 4) | (data[13] >> 4)) + 1
    total = ((data[13] & 0x0F) << 32) | int.from_bytes(data[14:18], "big")
    if sample_rate == 0:
        raise FlacError("sample rate is 0 in STREAMINFO")
    return StreamInfo(sample_rate, channels, bits, total)


def read_flac(path: Path) -> FlacFile:
    """Read the header and metadata blocks without touching the audio."""
    with open(path, "rb") as f:
        if f.read(4) != b"fLaC":
            raise FlacError("no fLaC marker - not a FLAC file")
        blocks = []
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                raise FlacError("metadata section truncated")
            last = bool(hdr[0] & 0x80)
            btype = hdr[0] & 0x7F
            length = int.from_bytes(hdr[1:4], "big")
            data = f.read(length)
            if len(data) != length:
                raise FlacError("incomplete metadata block")
            blocks.append(MetaBlock(btype, data))
            if last:
                audio_offset = f.tell()
                break
    if not blocks or blocks[0].btype != BLOCK_STREAMINFO:
        raise FlacError("first block is not STREAMINFO")
    return FlacFile(blocks, audio_offset, parse_streaminfo(blocks[0].data))


def parse_vorbis_comment(data: bytes):
    """-> (vendor: bytes, items: list[bytes]). Items stay raw (UTF-8) so
    multi-line values and special characters pass through untouched."""
    try:
        off = 0
        (vlen,) = struct.unpack_from("<I", data, off)
        off += 4
        vendor = data[off : off + vlen]
        off += vlen
        (count,) = struct.unpack_from("<I", data, off)
        off += 4
        items = []
        for _ in range(count):
            (ln,) = struct.unpack_from("<I", data, off)
            off += 4
            items.append(data[off : off + ln])
            off += ln
    except struct.error as e:
        raise FlacError(f"malformed VORBIS_COMMENT: {e}")
    return vendor, items


def build_vorbis_comment(vendor: bytes, items) -> bytes:
    out = bytearray()
    out += struct.pack("<I", len(vendor)) + vendor
    out += struct.pack("<I", len(items))
    for it in items:
        out += struct.pack("<I", len(it)) + it
    return bytes(out)


def write_flac_with_blocks(encoded: Path, dest: Path, blocks, audio_offset: int):
    """Write dest = fLaC + blocks + audio frames taken from encoded."""
    with open(encoded, "rb") as fin, open(dest, "wb") as fout:
        fout.write(b"fLaC")
        for i, b in enumerate(blocks):
            if len(b.data) > MAX_BLOCK_LEN:
                raise FlacError(f"metadata block type {b.btype} too large")
            last = 0x80 if i == len(blocks) - 1 else 0x00
            fout.write(bytes([last | (b.btype & 0x7F)]))
            fout.write(len(b.data).to_bytes(3, "big"))
            fout.write(b.data)
        fin.seek(audio_offset)
        shutil.copyfileobj(fin, fout, 1024 * 1024)
        fout.flush()
        os.fsync(fout.fileno())


def is_replaygain(item: bytes) -> bool:
    return item.upper().startswith(b"REPLAYGAIN_")


def assemble_blocks(enc: FlacFile, src: FlacFile, keep_cuesheet: bool,
                    drop_rg: bool):
    """Blocks for the new file: structure from the encoder, content from
    the original.

    STREAMINFO and SEEKTABLE have to come from the encoder because they
    describe the new audio data. Everything else is copied byte for byte
    so picture types, descriptions and multi-line tags survive exactly.
    """
    out = [enc.blocks[0]]

    seek = enc.first(BLOCK_SEEKTABLE)
    if seek is not None:
        out.append(seek)

    # No tags in the original: use the encoder's (empty) block.
    src_vc = src.first(BLOCK_VORBIS_COMMENT)
    vc = src_vc or enc.first(BLOCK_VORBIS_COMMENT)
    dropped_rg = 0
    if drop_rg and src_vc is not None:
        vendor, items = parse_vorbis_comment(src_vc.data)
        kept = [i for i in items if not is_replaygain(i)]
        dropped_rg = len(items) - len(kept)
        if dropped_rg:
            vc = MetaBlock(BLOCK_VORBIS_COMMENT, build_vorbis_comment(vendor, kept))
    if vc is not None:
        out.append(vc)

    out.extend(src.all_of(BLOCK_APPLICATION))
    if keep_cuesheet:
        # CUESHEET offsets are sample positions and are only valid while
        # the sample rate stays the same.
        out.extend(src.all_of(BLOCK_CUESHEET))
    out.extend(src.all_of(BLOCK_PICTURE))
    out.append(MetaBlock(BLOCK_PADDING, b"\x00" * PADDING_BYTES))
    return out, dropped_rg


# --------------------------------------------------------------------------
# Sample rate policy
# --------------------------------------------------------------------------

def target_rate(sr: int) -> int:
    if sr <= 48000:
        return sr
    if sr % 44100 == 0:
        return 44100
    if sr % 48000 == 0:
        return 48000
    if sr % 11025 == 0:
        return 44100
    return 48000


# --------------------------------------------------------------------------
# External tools
# --------------------------------------------------------------------------

@dataclass
class Tools:
    ffmpeg: str
    flac: str
    resampler: str = "soxr"    # soxr | swr


# Separate process group: otherwise Ctrl-C in the terminal also reaches ffmpeg
# and flac and takes down the files that are meant to be finished.
OWN_GROUP = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
             if os.name == "nt" else {"start_new_session": True})
ACTIVE = set()
ABORT = threading.Event()


class Aborted(Exception):
    """Second Ctrl-C: discard the file in flight."""


def terminate(p):
    """Terminate p and its children, in case ffmpeg is a wrapper script."""
    if p.poll() is None:
        try:
            if os.name == "nt":
                p.terminate()
            else:
                os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass


def run(cmd):
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **OWN_GROUP) as p:
        ACTIVE.add(p)
        try:
            if ABORT.is_set():
                terminate(p)
            out, err = p.communicate()
        except BaseException:
            p.kill()
            raise
        finally:
            ACTIVE.discard(p)
    if ABORT.is_set():
        raise Aborted
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def abort_running():
    """Terminates running tools; run() then raises Aborted in the workers."""
    ABORT.set()
    for p in list(ACTIVE):
        terminate(p)


def locate_tools(args) -> Tools:
    ffmpeg = args.ffmpeg or os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    flac = args.flac or os.environ.get("FLAC") or shutil.which("flac")
    missing = []
    if not ffmpeg:
        missing.append("ffmpeg")
    if not flac:
        missing.append("flac")
    if missing:
        sys.exit(
            "ERROR: not found: " + ", ".join(missing) + "\n"
            "  Debian/Ubuntu : sudo apt install ffmpeg flac\n"
            "  Fedora        : sudo dnf install ffmpeg flac\n"
            "  Arch          : sudo pacman -S ffmpeg flac\n"
            "  macOS         : brew install ffmpeg flac\n"
            "  Windows       : winget install Gyan.FFmpeg  /  choco install flac\n"
            "  or pass explicit paths via --ffmpeg / --flac."
        )
    r = run([flac, "--version"])
    ver = (r.stdout or r.stderr).decode("utf-8", "replace").strip()
    m = re.search(r"(\d+)\.(\d+)", ver)
    if m and (int(m.group(1)), int(m.group(2))) < (1, 3):
        print(f"WARNING: {ver} is old; it may not read RF64 WAV.",
              file=sys.stderr)
    tools = Tools(ffmpeg, flac)
    tools.resampler = pick_resampler(tools, args.resampler)
    return tools


def has_soxr(tools: Tools) -> bool:
    """Empirically test whether this ffmpeg build includes libsoxr.
    Parsing the version string would be unreliable, so push 0.05 s of
    silence through the filter instead."""
    r = run([
        tools.ffmpeg, "-v", "error", "-hide_banner", "-nostdin",
        "-f", "lavfi", "-i", "anullsrc=r=96000:cl=stereo", "-t", "0.05",
        "-af", "aresample=resampler=soxr:precision=28:out_sample_rate=48000",
        "-f", "null", "-",
    ])
    return r.returncode == 0


def pick_resampler(tools: Tools, preference: str) -> str:
    if preference == "swr":
        return "swr"
    available = has_soxr(tools)
    if preference == "soxr":
        if not available:
            sys.exit(
                "ERROR: --resampler soxr requested, but this ffmpeg build "
                "has no libsoxr.\n"
                "  Check with: ffmpeg -buildconf | grep soxr\n"
                "  Or use --resampler swr instead."
            )
        return "soxr"
    return "soxr" if available else "swr"


def aresample(engine: str, rate: int, osf: str, dither: str = None) -> str:
    """Build the aresample filter chain for the selected engine."""
    if engine == "soxr":
        opts = ["resampler=soxr", "precision=28"]
    else:
        # swr tuned for quality: long Kaiser filter, high stopband
        # attenuation. The default would be filter_size=32.
        opts = ["resampler=swr", "filter_size=256", "phase_shift=10",
                "filter_type=kaiser", "kaiser_beta=12", "cutoff=0.95"]
    opts.append(f"osf={osf}")
    if dither:
        opts.append(f"dither_method={dither}")
    opts.append(f"out_sample_rate={rate}")
    return "aresample=" + ":".join(opts)


# Only lines from the filter itself: ffmpeg also prints tags and file names to
# stderr, and a title must not pass for a measurement.
PEAK_RE = re.compile(
    r"^\[Parsed_astats_\d+ @ [^\]]*\] Peak level dB:\s*(-inf|-?\d+(?:\.\d+)?)",
    re.MULTILINE,
)


def measure_peak_db(tools: Tools, src: Path, rate: int):
    """Peak of the resampled float signal in dBFS (-inf for silence), or
    None on failure.

    Resampling produces intersample overshoot; a signal peaking at
    0 dBFS can land well above that afterwards and clip on quantisation.
    """
    chain = (
        aresample(tools.resampler, rate, "fltp")
        + ",astats=measure_perchannel=none:measure_overall=Peak_level"
    )
    r = run([
        tools.ffmpeg, "-v", "info", "-hide_banner", "-nostdin", "-nostats",
        "-i", os.path.abspath(src), "-map", "0:a:0", "-vn",
        "-af", chain, "-f", "null", "-",
    ])
    if r.returncode != 0:
        return None
    peaks = PEAK_RE.findall(r.stderr.decode("utf-8", "replace"))
    return float(peaks[-1]) if peaks else None


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

PRINT_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
LOG_HANDLE = None
STOP = threading.Event()


def emit(msg: str, stream=None):
    with PRINT_LOCK:
        print(msg, file=stream or sys.stdout, flush=True)
    if LOG_HANDLE is not None:
        with LOG_LOCK:
            LOG_HANDLE.write(msg + "\n")
            LOG_HANDLE.flush()


# --------------------------------------------------------------------------
# Converting a single file
# --------------------------------------------------------------------------

@dataclass
class Result:
    path: Path
    status: str          # converted | skipped | dryrun | error | aborted
    detail: str = ""


def backup_path(src: Path, suffix: str) -> Path:
    return src.with_name(src.name + suffix)


def same_version(path: Path, st: os.stat_result, sf: FlacFile) -> bool:
    """True if path is still the version that was read at the start.

    Size and mtime are not enough: taggers often write into the padding and
    restore the mtime. So compare the metadata as well; STREAMINFO contains
    the MD5 of the audio. Inode numbers are not stable on FAT and on some
    network shares and are left out.
    """
    try:
        now = path.stat()
        return ((now.st_size, now.st_mtime_ns) == (st.st_size, st.st_mtime_ns)
                and read_flac(path) == sf)
    except (OSError, FlacError):
        return False


def rename_new(a: Path, b: Path):
    """Rename a to b but never replace anything: FileExistsError if b
    already exists. On POSIX, rename() overwrites silently, so the name is
    first claimed exclusively with an empty file."""
    if os.name == "nt":
        os.rename(a, b)
        return
    os.close(os.open(b, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    try:
        os.replace(a, b)
    except BaseException:
        os.unlink(b)
        raise


def swap_in(new: Path, src: Path, bak: Path, st: os.stat_result,
            sf: FlacFile, force: bool):
    """Move src to bak and new to src.

    An existing backup is only replaced with force, someone else's version
    of src never. The check after the move is the one that counts: only then
    is it certain which file actually ended up as the backup.
    """
    changed = "source changed during conversion, not replaced"
    if not same_version(src, st, sf):
        raise FlacError(changed)
    if force:
        os.replace(src, bak)
    else:
        try:
            rename_new(src, bak)
        except FileExistsError:
            raise FlacError(f"a backup appeared in the meantime: {bak.name}, "
                            "original untouched")
    try:
        if not same_version(bak, st, sf):
            raise FlacError(changed)
        rename_new(new, src)
    except Exception as e:
        try:
            rename_new(bak, src)            # roll back
        except OSError:
            raise FlacError(f"{e}; the original is at {bak.name}")
        raise


def convert_one(src: Path, tools: Tools, args) -> Result:
    if STOP.is_set():
        return Result(src, "aborted", "not started due to interrupt")

    try:
        sf = read_flac(src)
        st = src.stat()
    except Exception as e:
        return Result(src, "error", f"unreadable: {e}")

    si = sf.streaminfo
    tr = target_rate(si.sample_rate) if args.rate == "auto" else int(args.rate)

    # Never upsample: it invents data and only inflates the file.
    if tr > si.sample_rate:
        tr = si.sample_rate

    need_bits = si.bits > TARGET_BITS
    need_rate = tr != si.sample_rate

    if not need_bits and not need_rate:
        return Result(src, "skipped",
                      f"already {si.bits} bit / {si.sample_rate} Hz")

    plan = f"{si.bits}bit/{si.sample_rate}Hz -> 16bit/{tr}Hz"

    # Report collisions early rather than after minutes of encoding.
    bak = backup_path(src, args.backup_suffix)
    if os.path.lexists(bak) and not args.force:
        return Result(src, "error",
                      f"backup already exists: {bak.name} "
                      f"(use --force to overwrite)")
    if bak.exists() and bak.samefile(src):
        return Result(src, "error",
                      f"backup {bak.name} and source are the same file")

    if args.dry_run:
        return Result(src, "dryrun", plan)

    # Only files created here, and only those are cleaned up in finally.
    work = []

    def new_temp(directory, suffix: str) -> Path:
        fd, name = tempfile.mkstemp(suffix=suffix, prefix="flacdc_", dir=directory)
        os.close(fd)
        work.append(Path(name))
        return work[-1]

    # Absolute, or flac takes "- Intro.flac" for an option and ffmpeg takes
    # "01: Intro.flac" for a protocol.
    src_arg = os.path.abspath(src)

    gain_db = 0.0
    try:
        wav = new_temp(args.temp_dir or None, ".wav")
        enc_tmp = new_temp(src.parent, ".enc.tmp")
        fin_tmp = new_temp(src.parent, ".new.tmp")

        # --- 1. Check the source -----------------------------------------
        # ffmpeg skips damaged frames and still exits with code 0, even
        # with -xerror. The result would be a shortened recording.
        r = run([tools.flac, "-t", "-s", src_arg])
        if r.returncode != 0:
            return Result(src, "error", "source fails flac -t, "
                          "original untouched: " + tool_err(r))

        # --- 2. Peak measurement, only when resampling -------------------
        if need_rate:
            peak = measure_peak_db(tools, src, tr)
            if peak is None:
                # Without a value clipping is possible, so do not guess.
                return Result(src, "error",
                              "peak measurement failed, original untouched")
            if peak > 0.0:
                gain_db = -(peak + 0.05)
                emit(f"  ~ {src.name}: peak {peak:+.2f} dBFS after resampling, "
                     f"attenuating by {gain_db:.2f} dB")

        # --- 3. ffmpeg -> 16-bit WAV -------------------------------------
        chain = []
        if gain_db != 0.0:
            chain.append(f"volume={gain_db:.4f}dB")
        chain.append(aresample(tools.resampler, tr, "s16", args.dither))
        r = run([
            tools.ffmpeg, "-v", "error", "-hide_banner", "-nostdin", "-y",
            "-i", src_arg, "-map", "0:a:0", "-vn", "-map_metadata", "-1",
            "-af", ",".join(chain),
            "-c:a", "pcm_s16le", "-rf64", "auto", "-f", "wav", str(wav),
        ])
        if r.returncode != 0:
            return Result(src, "error", "ffmpeg: " + tool_err(r))

        # --- 4. flac encoder ---------------------------------------------
        cmd = [tools.flac, "-s", "-f", "--verify", "--no-padding", "-8"]
        if not args.fast:
            cmd += ["--exhaustive-model-search", "--qlp-coeff-precision-search"]
        cmd += ["-o", str(enc_tmp), str(wav)]
        r = run(cmd)
        if r.returncode != 0:
            return Result(src, "error", "flac: " + tool_err(r))

        # --- 5. Carry over metadata --------------------------------------
        ef = read_flac(enc_tmp)
        drop_rg = (gain_db != 0.0) and not args.keep_replaygain
        blocks, dropped = assemble_blocks(
            ef, sf, keep_cuesheet=not need_rate, drop_rg=drop_rg
        )
        write_flac_with_blocks(enc_tmp, fin_tmp, blocks, ef.audio_offset)

        # --- 6. Verification ---------------------------------------------
        ns = read_flac(fin_tmp).streaminfo
        expected = round(si.total_samples * tr / si.sample_rate) if si.total_samples else 0
        problems = []
        if ns.bits != TARGET_BITS:
            problems.append(f"bit depth {ns.bits}")
        if ns.sample_rate != tr:
            problems.append(f"sample rate {ns.sample_rate}")
        if ns.channels != si.channels:
            problems.append(f"{ns.channels} channels instead of {si.channels}")
        if expected and abs(ns.total_samples - expected) > max(64, expected // 100000):
            problems.append(f"length {ns.total_samples} instead of ~{expected}")
        if problems:
            return Result(src, "error", "implausible result: " + ", ".join(problems))

        if run([tools.flac, "-t", "-s", str(fin_tmp)]).returncode != 0:
            return Result(src, "error", "flac -t failed, original untouched")

        # --- 7. Swap in, keeping a backup --------------------------------
        # Set attributes first: mkstemp creates files with mode 0600, and
        # this way the new file is complete the moment it appears.
        try:
            os.utime(fin_tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            if os.name != "nt":
                os.chmod(fin_tmp, st.st_mode & 0o7777)
        except OSError:
            pass
        swap_in(fin_tmp, src, bak, st, sf, args.force)

        extra = []
        pics = len(sf.all_of(BLOCK_PICTURE))
        if pics:
            extra.append(f"{pics} picture(s)")
        if dropped:
            extra.append(f"{dropped} ReplayGain tag(s) dropped")
        if args.no_backup:
            try:
                bak.unlink()
            except OSError as e:
                extra.append(f"WARNING: backup not deleted: {bak} "
                             f"({e.strerror or e})")
        else:
            extra.append(f"backup {bak.name}")
        return Result(src, "converted", plan + (" | " + ", ".join(extra) if extra else ""))

    except Aborted:
        return Result(src, "aborted", "aborted, original untouched")
    except FlacError as e:
        return Result(src, "error", str(e))
    except Exception as e:
        return Result(src, "error", f"{type(e).__name__}: {e}")
    finally:
        for p in work:
            try:
                p.unlink()
            except OSError:
                pass                # fin_tmp is already gone after the swap


def short_err(raw: bytes, limit: int = 300) -> str:
    txt = raw.decode("utf-8", "replace").strip()
    txt = " / ".join(line.strip() for line in txt.splitlines() if line.strip())
    return txt[:limit]


def tool_err(r) -> str:
    return short_err(r.stderr) or f"exit code {r.returncode}"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def valid_suffix(value: str) -> str:
    """argparse type for --backup-suffix. Only allows what is certain to give
    a different file name and keeps backups distinguishable from originals."""
    if ".flac".endswith(value.lower()):             # also true for ""
        raise argparse.ArgumentTypeError(
            f"{value!r} is empty or part of '.flac'")
    if any(c in value for c in "/\\\0"):
        raise argparse.ArgumentTypeError(f"{value!r} contains a path separator")
    if value[-1] in ". ":
        raise argparse.ArgumentTypeError(
            f"{value!r} ends in a dot or space, which Windows strips")
    return value


def log_conflict(log: str, paths, suffix: str) -> str:
    """Reason why log must not be written to, else "". The log is opened for
    appending and would damage an audio file or a backup."""
    if os.path.isfile(log):
        with open(log, "rb") as f:
            if f.read(4) == b"fLaC":
                return "is a FLAC file"

    def key(p):
        return os.path.normcase(os.path.realpath(p))

    log_key, log_exists = key(log), os.path.exists(log)
    for src in paths:
        for p in (src, backup_path(src, suffix)):
            if key(p) == log_key or (log_exists and os.path.exists(p)
                                     and os.path.samefile(p, log)):
                return f"is also an input or a backup ({p})"
    return ""


def collect_files(paths, backup_suffix: str):
    """-> (files found, input paths that do not exist)"""
    files, missing = [], []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files.extend(sorted(
                q for q in p.rglob("*")
                if q.is_file()
                and q.suffix.lower() == ".flac"
                and not q.name.endswith(backup_suffix)
            ))
        elif p.is_file():
            files.append(p)
        else:
            missing.append(p)
    seen, uniq = set(), []
    for f in files:
        try:
            k = f.resolve()
        except OSError:
            k = f
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq, missing


def build_parser():
    ap = argparse.ArgumentParser(
        prog="flac_downconvert.py",
        description="Down-convert FLAC to 16 bit / 44.1 or 48 kHz, "
                    "in place with a backup.",
    )
    ap.add_argument("paths", nargs="*", default=["."],
                    help="files or directories (recursive). Default: current directory")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="only show what would happen")
    ap.add_argument("-y", "--yes", action="store_true",
                    help="start without asking for confirmation")
    ap.add_argument("-j", "--jobs", type=int, default=0,
                    help="files in parallel (default: CPU cores, capped at 4)")
    ap.add_argument("--rate", default="auto", choices=["auto", "44100", "48000"],
                    help="target sample rate. auto = keep the rate family (default)")
    ap.add_argument("--dither", default="triangular_hp",
                    choices=["rectangular", "triangular", "triangular_hp",
                             "lipshitz", "shibata", "low_shibata", "high_shibata"],
                    help="ffmpeg dither method (default: triangular_hp)")
    ap.add_argument("--resampler", default="auto", choices=["auto", "soxr", "swr"],
                    help="resampling engine. auto = soxr if the ffmpeg build "
                         "has it, otherwise swr (default)")
    ap.add_argument("--fast", action="store_true",
                    help="use -8 instead of -8 -e -p (much faster, ~0.5%% larger)")
    ap.add_argument("--no-backup", action="store_true",
                    help="delete the backup again after a successful swap")
    ap.add_argument("--backup-suffix", default=".bak", type=valid_suffix,
                    help="suffix for the backup (default: .bak)")
    ap.add_argument("--force", action="store_true",
                    help="overwrite existing backups")
    ap.add_argument("--keep-replaygain", action="store_true",
                    help="keep ReplayGain tags even when attenuation was applied")
    ap.add_argument("--temp-dir", default=None,
                    help="where to put the intermediate WAV (default: system temp)")
    ap.add_argument("--log", default=None, help="also write output to a log file")
    ap.add_argument("--ffmpeg", default=None, help="path to the ffmpeg binary")
    ap.add_argument("--flac", default=None, help="path to the flac binary")
    ap.add_argument("-V", "--version", action="version",
                    version=f"flac_downconvert {__version__}")
    return ap


def main():
    # On Windows the console code page may not cover every character;
    # replacing beats crashing with UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = build_parser()
    args = ap.parse_args()
    tools = locate_tools(args)

    files, missing = collect_files(args.paths, args.backup_suffix)

    global LOG_HANDLE
    if args.log:
        conflict = log_conflict(args.log, files + missing, args.backup_suffix)
        if conflict:
            ap.error(f"--log {args.log} {conflict}")
        LOG_HANDLE = open(args.log, "a", encoding="utf-8")
    try:
        return convert_all(files, missing, tools, args)
    finally:
        if LOG_HANDLE is not None:
            LOG_HANDLE.close()
            LOG_HANDLE = None


def convert_all(files, missing, tools: Tools, args) -> int:
    for p in missing:
        emit(f"WARNING: {p} does not exist - skipped", sys.stderr)
    if not files:
        print("No FLAC files found.")
        return 1 if missing else 0

    jobs = args.jobs if args.jobs > 0 else min(4, os.cpu_count() or 1)
    mode = "-8" if args.fast else "-8 -e -p"
    print(f"{len(files)} FLAC files | compression {mode} | "
          f"resampler {tools.resampler} | {jobs} in parallel")
    if tools.resampler == "swr" and args.resampler == "auto":
        print("Note: this ffmpeg build has no libsoxr, "
              "falling back to swr with high filter quality.")
    if args.dry_run:
        print("DRY RUN - nothing will be written.")
    elif not args.yes:
        print(f"Originals will be replaced, backed up as *{args.backup_suffix}.")
        try:
            if input("Continue? [y/N] ").strip().lower() != "y":
                print("Aborted.")
                return 1
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 1
    print()

    tags = {"converted": "OK  ", "skipped": "--  ", "dryrun": "DRY ",
            "error": "FAIL", "aborted": "ABRT"}
    total = len(files)
    width = len(str(total))
    interrupted = False
    futures, source, reported = [], {}, set()

    def outcome(fut) -> Result:
        try:
            return fut.result()
        except Exception as e:                           # should never happen
            return Result(source[fut], "error",
                          f"unexpected: {type(e).__name__}: {e}")

    def report(fut):
        res = outcome(fut)
        if res.status != "aborted":         # only counted, not listed one by one
            emit(f"[{len(reported) + 1:>{width}}/{total}] {tags[res.status]} "
                 f"{res.path} - {res.detail}")
        reported.add(fut)

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=jobs)
    try:
        for f in files:
            fut = ex.submit(convert_one, f, tools, args)
            source[fut] = f
            futures.append(fut)
        for fut in concurrent.futures.as_completed(futures):
            report(fut)
    except KeyboardInterrupt:
        interrupted = True
        STOP.set()
        print("\nInterrupt requested - files already in flight will be "
              "finished, then the run stops. Ctrl-C again aborts them at once.",
              file=sys.stderr)
    finally:
        while True:
            try:
                ex.shutdown(wait=True)
                break
            except KeyboardInterrupt:
                interrupted = True
                STOP.set()
                abort_running()
                print("\nAborting files in flight, their originals stay untouched.", file=sys.stderr)

    # After an interrupt, files that finished while waiting are still missing.
    # Counting is done from the futures themselves at the end, so a Ctrl-C at
    # any point neither loses nor double-counts anything.
    for fut in futures:
        if fut not in reported:
            report(fut)
    counts = dict.fromkeys(tags, 0)
    for fut in futures:
        counts[outcome(fut).status] += 1
    counts["aborted"] += total - len(futures)
    counts["error"] += len(missing)

    print()
    print(f"Converted: {counts['converted']}   "
          f"Skipped: {counts['skipped']}   "
          f"Dry run: {counts['dryrun']}   "
          f"Aborted: {counts['aborted']}   "
          f"Errors: {counts['error']}")
    if interrupted:
        return 130
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # e.g. when piped into "head": silence stdout and exit quietly
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
        os._exit(0)
