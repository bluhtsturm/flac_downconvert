#!/usr/bin/env python3
"""
flac_downconvert.py - FLAC-Dateien verlustarm auf 16 Bit herunterrechnen.

Zielformat:
  * 16 Bit, immer
  * Samplerate: Familie bleibt erhalten
        44100  -> 44100      88200  -> 44100      176400 -> 44100
        48000  -> 48000      96000  -> 48000      192000 -> 48000
    Alles <= 48 kHz bleibt unangetastet. Es wird niemals hochgerechnet.

Ablauf pro Datei:
  1. STREAMINFO direkt aus der Datei lesen (kein ffprobe noetig) und die
     Quelle mit flac -t pruefen; beschaedigte Dateien bleiben unangetastet
  2. Falls resampled wird: Peak des resampelten Signals messen und bei
     Ueberschreitung von 0 dBFS exakt so weit absenken, dass nichts clippt
  3. ffmpeg (soxr, sonst swr) -> 16-Bit-WAV, RF64 bei >4 GB, mit Dither
  4. lokale flac-Binary, hoechste Kompression (-8 -e -p), mit --verify
  5. VORBIS_COMMENT, PICTURE, APPLICATION und (falls Samplerate gleich
     bleibt) CUESHEET byte-identisch aus dem Original uebernehmen
  6. flac -t als Integritaetspruefung
  7. Original nach *.flac.bak sichern, neue Datei an dessen Stelle,
     mtime und Rechte uebernehmen. Wurde die Quelle inzwischen geaendert
     oder ist ein Backup entstanden, wird nicht getauscht

Abhaengigkeiten: ffmpeg und flac im PATH. Sonst nur Python >= 3.8.
Laeuft unter Linux, macOS und Windows.

Lizenz: MIT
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
# FLAC-Metadatenbloecke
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
    """STREAMINFO ist ein Bitfeld; Layout siehe FLAC-Spezifikation."""
    if len(data) < 34:
        raise FlacError("STREAMINFO zu kurz")
    sample_rate = (data[10] << 12) | (data[11] << 4) | (data[12] >> 4)
    channels = ((data[12] >> 1) & 0x07) + 1
    bits = (((data[12] & 0x01) << 4) | (data[13] >> 4)) + 1
    total = ((data[13] & 0x0F) << 32) | int.from_bytes(data[14:18], "big")
    if sample_rate == 0:
        raise FlacError("Samplerate 0 in STREAMINFO")
    return StreamInfo(sample_rate, channels, bits, total)


def read_flac(path: Path) -> FlacFile:
    """Liest Header und Metadatenbloecke, ohne die Audiodaten anzufassen."""
    with open(path, "rb") as f:
        if f.read(4) != b"fLaC":
            raise FlacError("kein fLaC-Marker - keine FLAC-Datei")
        blocks = []
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                raise FlacError("Metadatenbereich bricht ab")
            last = bool(hdr[0] & 0x80)
            btype = hdr[0] & 0x7F
            length = int.from_bytes(hdr[1:4], "big")
            data = f.read(length)
            if len(data) != length:
                raise FlacError("Metadatenblock unvollstaendig")
            blocks.append(MetaBlock(btype, data))
            if last:
                audio_offset = f.tell()
                break
    if not blocks or blocks[0].btype != BLOCK_STREAMINFO:
        raise FlacError("erster Block ist kein STREAMINFO")
    return FlacFile(blocks, audio_offset, parse_streaminfo(blocks[0].data))


def parse_vorbis_comment(data: bytes):
    """-> (vendor: bytes, items: list[bytes]). Items bleiben roh (UTF-8),
    damit mehrzeilige Werte und Sonderzeichen unveraendert durchlaufen."""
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
        raise FlacError(f"VORBIS_COMMENT defekt: {e}")
    return vendor, items


def build_vorbis_comment(vendor: bytes, items) -> bytes:
    out = bytearray()
    out += struct.pack("<I", len(vendor)) + vendor
    out += struct.pack("<I", len(items))
    for it in items:
        out += struct.pack("<I", len(it)) + it
    return bytes(out)


def write_flac_with_blocks(encoded: Path, dest: Path, blocks, audio_offset: int):
    """Schreibt dest = fLaC + blocks + Audioframes aus encoded."""
    with open(encoded, "rb") as fin, open(dest, "wb") as fout:
        fout.write(b"fLaC")
        for i, b in enumerate(blocks):
            if len(b.data) > MAX_BLOCK_LEN:
                raise FlacError(f"Metadatenblock Typ {b.btype} zu gross")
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
    """Bloecke der neuen Datei: Struktur vom Encoder, Inhalte vom Original.

    STREAMINFO und SEEKTABLE muessen vom Encoder kommen, weil sie sich auf
    die neuen Audiodaten beziehen. Alles andere wird byte-identisch
    uebernommen, damit Cover-Typen, Beschreibungen und mehrzeilige Tags
    exakt erhalten bleiben.
    """
    out = [enc.blocks[0]]

    seek = enc.first(BLOCK_SEEKTABLE)
    if seek is not None:
        out.append(seek)

    # Ohne Tags im Original den (leeren) Block des Encoders nehmen.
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
        # CUESHEET-Offsets sind Sample-Positionen und gelten nur bei
        # unveraenderter Samplerate.
        out.extend(src.all_of(BLOCK_CUESHEET))
    out.extend(src.all_of(BLOCK_PICTURE))
    out.append(MetaBlock(BLOCK_PADDING, b"\x00" * PADDING_BYTES))
    return out, dropped_rg


# --------------------------------------------------------------------------
# Samplerate-Politik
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
# Externe Werkzeuge
# --------------------------------------------------------------------------

@dataclass
class Tools:
    ffmpeg: str
    flac: str
    resampler: str = "soxr"    # soxr | swr


# Eigene Prozessgruppe: Strg-C im Terminal erreicht sonst auch ffmpeg und flac
# und reisst die Dateien mit, die noch fertig werden sollen.
OWN_GROUP = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
             if os.name == "nt" else {"start_new_session": True})
ACTIVE = set()
ABORT = threading.Event()


class Aborted(Exception):
    """Zweites Strg-C: laufende Datei verwerfen."""


def terminate(p):
    """Beendet p samt Kindprozessen, falls ffmpeg ein Wrapper-Skript ist."""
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
    """Beendet laufende Werkzeuge; run() wirft dann in den Workern Aborted."""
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
            "FEHLER: nicht gefunden: " + ", ".join(missing) + "\n"
            "  Debian/Ubuntu : sudo apt install ffmpeg flac\n"
            "  Fedora        : sudo dnf install ffmpeg flac\n"
            "  Arch          : sudo pacman -S ffmpeg flac\n"
            "  macOS         : brew install ffmpeg flac\n"
            "  Windows       : winget install Gyan.FFmpeg  /  choco install flac\n"
            "  oder Pfade per --ffmpeg / --flac angeben."
        )
    r = run([flac, "--version"])
    ver = (r.stdout or r.stderr).decode("utf-8", "replace").strip()
    m = re.search(r"(\d+)\.(\d+)", ver)
    if m and (int(m.group(1)), int(m.group(2))) < (1, 3):
        print(f"WARNUNG: {ver} ist alt; RF64-WAV wird evtl. nicht gelesen.",
              file=sys.stderr)
    tools = Tools(ffmpeg, flac)
    tools.resampler = pick_resampler(tools, args.resampler)
    return tools


def has_soxr(tools: Tools) -> bool:
    """Testet praktisch, ob dieser ffmpeg-Build libsoxr eingebaut hat.
    Ein Versionsstring-Parsing waere unzuverlaessig, also 0,05 s Stille
    tatsaechlich durch den Filter schicken."""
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
                "FEHLER: --resampler soxr verlangt, aber dieser ffmpeg-Build "
                "hat kein libsoxr.\n"
                "  Pruefen mit: ffmpeg -buildconf | grep soxr\n"
                "  Alternativ --resampler swr verwenden."
            )
        return "soxr"
    return "soxr" if available else "swr"


def aresample(engine: str, rate: int, osf: str, dither: str = None) -> str:
    """Baut die aresample-Filterkette fuer die gewaehlte Engine."""
    if engine == "soxr":
        opts = ["resampler=soxr", "precision=28"]
    else:
        # swr auf hohe Qualitaet getrimmt: langer Kaiser-Filter, hohe
        # Sperrdaempfung. Die Voreinstellung waere filter_size=32.
        opts = ["resampler=swr", "filter_size=256", "phase_shift=10",
                "filter_type=kaiser", "kaiser_beta=12", "cutoff=0.95"]
    opts.append(f"osf={osf}")
    if dither:
        opts.append(f"dither_method={dither}")
    opts.append(f"out_sample_rate={rate}")
    return "aresample=" + ":".join(opts)


# Nur Zeilen des Filters selbst: ffmpeg schreibt auch Tags und Dateinamen nach
# stderr, und ein Titel darf nicht als Messwert durchgehen.
PEAK_RE = re.compile(
    r"^\[Parsed_astats_\d+ @ [^\]]*\] Peak level dB:\s*(-inf|-?\d+(?:\.\d+)?)",
    re.MULTILINE,
)


def measure_peak_db(tools: Tools, src: Path, rate: int):
    """Peak des resampelten Float-Signals in dBFS (-inf bei Stille), oder
    None bei Messfehler.

    Resampling erzeugt Zwischenwert-Ueberschwinger; ein Signal mit 0 dBFS
    kann danach deutlich darueber liegen und beim Quantisieren clippen.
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
# Ausgabe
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
# Konvertierung einer Datei
# --------------------------------------------------------------------------

@dataclass
class Result:
    path: Path
    status: str          # converted | skipped | dryrun | error | aborted
    detail: str = ""


def backup_path(src: Path, suffix: str) -> Path:
    return src.with_name(src.name + suffix)


def same_version(path: Path, st: os.stat_result, sf: FlacFile) -> bool:
    """True, wenn path noch die Fassung ist, die zu Beginn gelesen wurde.

    Groesse und mtime genuegen nicht: Tagger schreiben oft ins Padding und
    stellen die mtime wieder her. Deshalb auch die Metadaten vergleichen, der
    STREAMINFO-Block enthaelt den MD5 des Audios. Inode-Nummern sind auf FAT
    und manchen Netzlaufwerken nicht stabil und bleiben aussen vor.
    """
    try:
        now = path.stat()
        return ((now.st_size, now.st_mtime_ns) == (st.st_size, st.st_mtime_ns)
                and read_flac(path) == sf)
    except (OSError, FlacError):
        return False


def rename_new(a: Path, b: Path):
    """Benennt a in b um, ersetzt aber nie etwas: FileExistsError, falls b
    schon existiert. Unter POSIX ueberschreibt rename() kommentarlos, darum
    wird der Name dort zuerst exklusiv mit einer leeren Datei belegt."""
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
    """Verschiebt src nach bak und new nach src.

    Ein vorhandenes Backup wird nur mit force ersetzt, eine fremde Fassung
    von src nie. Entscheidend ist die Pruefung nach dem Verschieben: erst
    dann steht fest, welche Datei tatsaechlich als Backup gelandet ist.
    """
    changed = "Quelle wurde waehrend der Konvertierung veraendert, nicht ersetzt"
    if not same_version(src, st, sf):
        raise FlacError(changed)
    if force:
        os.replace(src, bak)
    else:
        try:
            rename_new(src, bak)
        except FileExistsError:
            raise FlacError(f"Backup ist inzwischen entstanden: {bak.name}, "
                            "Original unberuehrt")
    try:
        if not same_version(bak, st, sf):
            raise FlacError(changed)
        rename_new(new, src)
    except Exception as e:
        try:
            rename_new(bak, src)            # Rollback
        except OSError:
            raise FlacError(f"{e}; das Original liegt als {bak.name} vor")
        raise


def convert_one(src: Path, tools: Tools, args) -> Result:
    if STOP.is_set():
        return Result(src, "aborted", "wegen Abbruch nicht gestartet")

    try:
        sf = read_flac(src)
        st = src.stat()
    except Exception as e:
        return Result(src, "error", f"nicht lesbar: {e}")

    si = sf.streaminfo
    tr = target_rate(si.sample_rate) if args.rate == "auto" else int(args.rate)

    # Niemals hochrechnen: das erfindet nur Daten und blaeht die Datei auf.
    if tr > si.sample_rate:
        tr = si.sample_rate

    need_bits = si.bits > TARGET_BITS
    need_rate = tr != si.sample_rate

    if not need_bits and not need_rate:
        return Result(src, "skipped",
                      f"bereits {si.bits} Bit / {si.sample_rate} Hz")

    plan = f"{si.bits}Bit/{si.sample_rate}Hz -> 16Bit/{tr}Hz"

    # Kollision fruehzeitig melden, nicht erst nach Minuten Encoding.
    bak = backup_path(src, args.backup_suffix)
    if os.path.lexists(bak) and not args.force:
        return Result(src, "error",
                      f"Backup existiert bereits: {bak.name} "
                      f"(--force zum Ueberschreiben)")
    if bak.exists() and bak.samefile(src):
        return Result(src, "error",
                      f"Backup {bak.name} und Quelle sind dieselbe Datei")

    if args.dry_run:
        return Result(src, "dryrun", plan)

    # Nur selbst angelegte Dateien, und nur die raeumt finally wieder ab.
    work = []

    def new_temp(directory, suffix: str) -> Path:
        fd, name = tempfile.mkstemp(suffix=suffix, prefix="flacdc_", dir=directory)
        os.close(fd)
        work.append(Path(name))
        return work[-1]

    # Absolut, sonst liest flac "- Intro.flac" als Option und ffmpeg
    # "01: Intro.flac" als Protokoll.
    src_arg = os.path.abspath(src)

    gain_db = 0.0
    try:
        wav = new_temp(args.temp_dir or None, ".wav")
        enc_tmp = new_temp(src.parent, ".enc.tmp")
        fin_tmp = new_temp(src.parent, ".new.tmp")

        # --- 1. Quelle pruefen -------------------------------------------
        # ffmpeg ueberspringt defekte Frames und endet trotzdem mit Code 0,
        # auch mit -xerror. Das Ergebnis waere eine gekuerzte Aufnahme.
        r = run([tools.flac, "-t", "-s", src_arg])
        if r.returncode != 0:
            return Result(src, "error", "Quelle besteht flac -t nicht, "
                          "Original unberuehrt: " + tool_err(r))

        # --- 2. Peak-Messung, nur wenn resampled wird --------------------
        if need_rate:
            peak = measure_peak_db(tools, src, tr)
            if peak is None:
                # Ohne Messwert waere Clipping moeglich, also nicht raten.
                return Result(src, "error",
                              "Peak-Messung fehlgeschlagen, Original unberuehrt")
            if peak > 0.0:
                gain_db = -(peak + 0.05)
                emit(f"  ~ {src.name}: Peak {peak:+.2f} dBFS nach Resampling, "
                     f"senke um {gain_db:.2f} dB")

        # --- 3. ffmpeg -> 16-Bit-WAV -------------------------------------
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

        # --- 4. flac-Encoder ---------------------------------------------
        cmd = [tools.flac, "-s", "-f", "--verify", "--no-padding", "-8"]
        if not args.fast:
            cmd += ["--exhaustive-model-search", "--qlp-coeff-precision-search"]
        cmd += ["-o", str(enc_tmp), str(wav)]
        r = run(cmd)
        if r.returncode != 0:
            return Result(src, "error", "flac: " + tool_err(r))

        # --- 5. Metadaten uebernehmen ------------------------------------
        ef = read_flac(enc_tmp)
        drop_rg = (gain_db != 0.0) and not args.keep_replaygain
        blocks, dropped = assemble_blocks(
            ef, sf, keep_cuesheet=not need_rate, drop_rg=drop_rg
        )
        write_flac_with_blocks(enc_tmp, fin_tmp, blocks, ef.audio_offset)

        # --- 6. Verifikation ---------------------------------------------
        ns = read_flac(fin_tmp).streaminfo
        expected = round(si.total_samples * tr / si.sample_rate) if si.total_samples else 0
        problems = []
        if ns.bits != TARGET_BITS:
            problems.append(f"Bit-Tiefe {ns.bits}")
        if ns.sample_rate != tr:
            problems.append(f"Samplerate {ns.sample_rate}")
        if ns.channels != si.channels:
            problems.append(f"Kanaele {ns.channels} statt {si.channels}")
        if expected and abs(ns.total_samples - expected) > max(64, expected // 100000):
            problems.append(f"Laenge {ns.total_samples} statt ~{expected}")
        if problems:
            return Result(src, "error", "Ergebnis unplausibel: " + ", ".join(problems))

        if run([tools.flac, "-t", "-s", str(fin_tmp)]).returncode != 0:
            return Result(src, "error", "flac -t schlug fehl, Original unberuehrt")

        # --- 7. Tausch mit Backup ----------------------------------------
        # Attribute vorher setzen: mkstemp legt mit Rechten 0600 an, und so
        # erscheint die neue Datei gleich vollstaendig an ihrem Platz.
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
            extra.append(f"{pics} Cover")
        if dropped:
            extra.append(f"{dropped} ReplayGain-Tags entfernt")
        if args.no_backup:
            try:
                bak.unlink()
            except OSError as e:
                extra.append(f"WARNUNG: Backup nicht geloescht: {bak} "
                             f"({e.strerror or e})")
        else:
            extra.append(f"Backup {bak.name}")
        return Result(src, "converted", plan + (" | " + ", ".join(extra) if extra else ""))

    except Aborted:
        return Result(src, "aborted", "abgebrochen, Original unberuehrt")
    except FlacError as e:
        return Result(src, "error", str(e))
    except Exception as e:
        return Result(src, "error", f"{type(e).__name__}: {e}")
    finally:
        for p in work:
            try:
                p.unlink()
            except OSError:
                pass                # fin_tmp ist nach dem Tausch schon weg


def short_err(raw: bytes, limit: int = 300) -> str:
    txt = raw.decode("utf-8", "replace").strip()
    txt = " / ".join(line.strip() for line in txt.splitlines() if line.strip())
    return txt[:limit]


def tool_err(r) -> str:
    return short_err(r.stderr) or f"Exitcode {r.returncode}"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def valid_suffix(value: str) -> str:
    """argparse-Typ fuer --backup-suffix. Laesst nur zu, was sicher einen
    anderen Dateinamen ergibt und Backups von Originalen unterscheidbar haelt."""
    if ".flac".endswith(value.lower()):             # trifft auch auf "" zu
        raise argparse.ArgumentTypeError(
            f"{value!r} ist leer oder Teil von '.flac'")
    if any(c in value for c in "/\\\0"):
        raise argparse.ArgumentTypeError(f"{value!r} enthaelt einen Pfadtrenner")
    if value[-1] in ". ":
        raise argparse.ArgumentTypeError(
            f"{value!r} endet auf Punkt oder Leerzeichen, Windows schneidet das ab")
    return value


def log_conflict(log: str, paths, suffix: str) -> str:
    """Grund, warum log nicht beschrieben werden darf, sonst "". Das Log wird
    angehaengt und wuerde eine Audiodatei oder Sicherung beschaedigen."""
    if os.path.isfile(log):
        with open(log, "rb") as f:
            if f.read(4) == b"fLaC":
                return "ist eine FLAC-Datei"

    def key(p):
        return os.path.normcase(os.path.realpath(p))

    log_key, log_exists = key(log), os.path.exists(log)
    for src in paths:
        for p in (src, backup_path(src, suffix)):
            if key(p) == log_key or (log_exists and os.path.exists(p)
                                     and os.path.samefile(p, log)):
                return f"ist zugleich Eingabe oder Backup ({p})"
    return ""


def collect_files(paths, backup_suffix: str):
    """-> (gefundene Dateien, nicht vorhandene Eingabepfade)"""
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
        description="FLAC auf 16 Bit / 44,1 bzw. 48 kHz herunterrechnen, "
                    "in-place mit Backup.",
    )
    ap.add_argument("paths", nargs="*", default=["."],
                    help="Dateien oder Ordner (rekursiv). Default: aktuelles Verzeichnis")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="nur zeigen, was passieren wuerde")
    ap.add_argument("-y", "--yes", action="store_true",
                    help="ohne Rueckfrage starten")
    ap.add_argument("-j", "--jobs", type=int, default=0,
                    help="parallele Dateien (Default: CPU-Kerne, max. 4)")
    ap.add_argument("--rate", default="auto", choices=["auto", "44100", "48000"],
                    help="Zielsamplerate. auto = Familie beibehalten (Default)")
    ap.add_argument("--dither", default="triangular_hp",
                    choices=["rectangular", "triangular", "triangular_hp",
                             "lipshitz", "shibata", "low_shibata", "high_shibata"],
                    help="Dither-Verfahren von ffmpeg (Default: triangular_hp)")
    ap.add_argument("--resampler", default="auto", choices=["auto", "soxr", "swr"],
                    help="Resampling-Engine. auto = soxr wenn im ffmpeg-Build "
                         "vorhanden, sonst swr (Default)")
    ap.add_argument("--fast", action="store_true",
                    help="nur -8 statt -8 -e -p (deutlich schneller, ~0,5%% groesser)")
    ap.add_argument("--no-backup", action="store_true",
                    help="Backup nach erfolgreichem Tausch wieder loeschen")
    ap.add_argument("--backup-suffix", default=".bak", type=valid_suffix,
                    help="Suffix der Sicherung (Default: .bak)")
    ap.add_argument("--force", action="store_true",
                    help="vorhandene Backups ueberschreiben")
    ap.add_argument("--keep-replaygain", action="store_true",
                    help="ReplayGain-Tags auch dann behalten, wenn abgesenkt wurde")
    ap.add_argument("--temp-dir", default=None,
                    help="Ablage der WAV-Zwischendatei (Default: System-Temp)")
    ap.add_argument("--log", default=None, help="zusaetzlich in Logdatei schreiben")
    ap.add_argument("--ffmpeg", default=None, help="Pfad zur ffmpeg-Binary")
    ap.add_argument("--flac", default=None, help="Pfad zur flac-Binary")
    ap.add_argument("-V", "--version", action="version",
                    version=f"flac_downconvert {__version__}")
    return ap


def main():
    # Unter Windows kann die Konsolen-Codepage Sonderzeichen nicht
    # darstellen; lieber ersetzen als mit UnicodeEncodeError abstuerzen.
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
        emit(f"WARNUNG: {p} existiert nicht - uebersprungen", sys.stderr)
    if not files:
        print("Keine FLAC-Dateien gefunden.")
        return 1 if missing else 0

    jobs = args.jobs if args.jobs > 0 else min(4, os.cpu_count() or 1)
    mode = "-8" if args.fast else "-8 -e -p"
    print(f"{len(files)} FLAC-Dateien | Kompression {mode} | "
          f"Resampler {tools.resampler} | {jobs} parallel")
    if tools.resampler == "swr" and args.resampler == "auto":
        print("Hinweis: dieser ffmpeg-Build hat kein libsoxr, "
              "es wird swr mit hoher Filterguete benutzt.")
    if args.dry_run:
        print("DRY-RUN - es wird nichts geschrieben.")
    elif not args.yes:
        print(f"Originale werden ersetzt, Sicherung als *{args.backup_suffix}.")
        try:
            if input("Fortfahren? [j/N] ").strip().lower() not in ("j", "y"):
                print("Abgebrochen.")
                return 1
        except (EOFError, KeyboardInterrupt):
            print("\nAbgebrochen.")
            return 1
    print()

    tags = {"converted": "OK  ", "skipped": "--  ", "dryrun": "DRY ",
            "error": "FEHL", "aborted": "ABBR"}
    total = len(files)
    width = len(str(total))
    interrupted = False
    futures, source, reported = [], {}, set()

    def outcome(fut) -> Result:
        try:
            return fut.result()
        except Exception as e:                           # darf nie passieren
            return Result(source[fut], "error",
                          f"unerwartet: {type(e).__name__}: {e}")

    def report(fut):
        res = outcome(fut)
        if res.status != "aborted":         # nur zaehlen, nicht einzeln listen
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
        print("\nAbbruch angefordert - laufende Dateien werden noch zu Ende "
              "gebracht, danach wird gestoppt. Nochmal Strg-C bricht sie sofort ab.",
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
                print("\nLaufende Dateien werden abgebrochen, ihre Originale bleiben "
                      "unberuehrt.", file=sys.stderr)

    # Nach einem Abbruch fehlen noch die Dateien, die waehrend des Wartens
    # fertig wurden. Gezaehlt wird am Ende aus den Futures selbst, damit ein
    # Strg-C an beliebiger Stelle nichts verliert oder doppelt zaehlt.
    for fut in futures:
        if fut not in reported:
            report(fut)
    counts = dict.fromkeys(tags, 0)
    for fut in futures:
        counts[outcome(fut).status] += 1
    counts["aborted"] += total - len(futures)
    counts["error"] += len(missing)

    print()
    print(f"Konvertiert: {counts['converted']}   "
          f"Uebersprungen: {counts['skipped']}   "
          f"Dry-Run: {counts['dryrun']}   "
          f"Abgebrochen: {counts['aborted']}   "
          f"Fehler: {counts['error']}")
    if interrupted:
        return 130
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # z. B. bei "| head": stdout stilllegen und leise beenden
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
        os._exit(0)
