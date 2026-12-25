#!/usr/bin/env python3
"""Build the V2 Balanced PSV-Speed asset pack for Witch on the Holy Night (KNIF00540).

Read-only input:
  --hq-root  Path to a 1.23 HQ WitchontheHolyNight/ directory (never modified).

Outputs:
  --out-root Output V2 WitchontheHolyNight/ directory (2-volume MOFAPAK1 + optional JA add-on).
  --repo     Optional mofa-vita repository root to sync compiled asset bindings.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from native_helper import load_libv2tool

DEFAULT_REPO = Path(__file__).resolve().parents[2]
REPO = DEFAULT_REPO
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

VOL_BYTES = 1024 * 1024 * 1024  # 1 GiB split volume size
MAX_WORKERS = min(8, os.cpu_count() or 8)

# Native C acceleration library (loaded lazily in main or on first use)
lib: ctypes.CDLL | None = None


def _get_lib() -> ctypes.CDLL:
    global lib
    if lib is None:
        lib = load_libv2tool()
    return lib


def c_compress_nx(src: bytes, codec: int, level: int, planar: int) -> bytes:
    cap = len(src) + (len(src) // 16) + 1024
    dst = ctypes.create_string_buffer(cap)
    n = _get_lib().v2_compress_nx(src, len(src), codec, level, planar, dst, cap)
    if n <= 0:
        raise RuntimeError(f"v2_compress_nx failed: {n} (len={len(src)} codec={codec} planar={planar})")
    return dst.raw[:n]


def c_decompress_nx(src: bytes, expected_len: int) -> bytes:
    dst = ctypes.create_string_buffer(expected_len)
    n = lib.v2_decompress_nx(src, len(src), dst, expected_len)
    if n != expected_len:
        raise RuntimeError(f"v2_decompress_nx mismatch: got {n}, expected {expected_len}")
    return dst.raw[:n]


def c_kdp1_diff_count(a: bytes, b: bytes, hdr_len: int, nblocks: int, bsz: int) -> int:
    return int(lib.v2_kdp1_diff_count(a, b, hdr_len, nblocks, bsz))


def c_kdp1_build(base: bytes, target: bytes, base_idx: int, mode: int, hdr_len: int) -> tuple[bytes, int]:
    cap = len(target) + (len(target) // 8) + 256
    dst = ctypes.create_string_buffer(cap)
    changed = ctypes.c_uint32(0)
    n = lib.v2_kdp1_build(base, len(base), target, len(target), base_idx, mode, hdr_len, dst, cap, ctypes.byref(changed))
    if n <= 0:
        raise RuntimeError(f"v2_kdp1_build failed: {n}")
    return dst.raw[:n], int(changed.value)


def c_kcov_analyze(kimg: bytes):
    max_rects = 64
    rects_buf = (ctypes.c_uint16 * (max_rects * 4))()
    rc = ctypes.c_uint32(0)
    opaque_buf = (ctypes.c_uint16 * 4)()
    kind = ctypes.c_uint16(0)
    pw = ctypes.c_uint16(0)
    ph = ctypes.c_uint16(0)
    res = lib.v2_kcov_analyze_gxt(
        kimg, len(kimg), rects_buf, max_rects, ctypes.byref(rc),
        opaque_buf, ctypes.byref(kind), ctypes.byref(pw), ctypes.byref(ph),
    )
    if res != 0 or kind.value == 0:
        return None
    rects = []
    for i in range(rc.value):
        rects.append((rects_buf[i * 4], rects_buf[i * 4 + 1], rects_buf[i * 4 + 2], rects_buf[i * 4 + 3]))
    return (int(kind.value), int(pw.value), int(ph.value),
            (int(opaque_buf[0]), int(opaque_buf[1]), int(opaque_buf[2]), int(opaque_buf[3])), rects)


class PakReader:
    def __init__(self, assets_dir: Path):
        self.dir = assets_dir
        with (assets_dir / "data00.pak").open("rb") as f:
            h = f.read(64)
            magic, part, parts, count, rec, crc, _ = struct.unpack("<8sIIIIII", h[:32])
            assert magic == b"MOFAPAK1" and part == 0
            tbl = f.read(count * rec)
        self.files: dict[str, tuple[Path, int, int]] = {}
        for i in range(count):
            row = tbl[i * rec : (i + 1) * rec]
            name = row[:96].split(b"\0", 1)[0].decode("ascii")
            p, off, sz = struct.unpack("<III", row[96:108])
            self.files[name] = (assets_dir / f"data0{p}.pak", off, sz)

    def read(self, name: str) -> bytes:
        path, off, sz = self.files[name]
        with path.open("rb") as f:
            f.seek(off)
            return f.read(sz)

    def copy_to(self, name: str, dst: Path):
        path, off, sz = self.files[name]
        dst.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb") as src, dst.open("wb") as out:
            src.seek(off)
            rem = sz
            while rem:
                chunk = src.read(min(rem, 4 * 1024 * 1024))
                out.write(chunk)
                rem -= len(chunk)


class MrgReader:
    def __init__(self, pak: PakReader, base: str):
        self.base = base
        self.hed = pak.read(f"{base}.hed")
        self.nam = pak.read(f"{base}.nam") if f"{base}.nam" in pak.files else None
        self.entries: list[tuple[int, int, int, str]] = []
        n = len(self.hed) // 8
        for i in range(n):
            sec, st, un = struct.unpack_from("<IHH", self.hed, i * 8)
            if sec == 0xFFFFFFFF:
                break
            nm = ""
            if self.nam is not None:
                raw = self.nam[i * 32 : (i + 1) * 32]
                nm = raw.split(b"\0", 1)[0].split(b"\r", 1)[0].decode("ascii", "replace")
            self.entries.append((sec, st, un, nm))
        self.vols: list[tuple[Path, int, int]] = []
        vn = f"{base}.mrg"
        if vn in pak.files:
            self.vols.append(pak.files[vn])
        for k in range(1, 10):
            vn = f"{base}.mrg.{k:03d}"
            if vn in pak.files:
                self.vols.append(pak.files[vn])
        self._handles: list = []

    def _get_handles(self):
        # Thread-safe: open fresh per-call or cache per thread via local? Use pread on fd!
        if not self._handles:
            self._handles = [(os.open(str(p), os.O_RDONLY), off, sz) for p, off, sz in self.vols]
        return self._handles

    def close(self):
        for fd, _, _ in self._handles:
            os.close(fd)
        self._handles = []

    def read_raw(self, index: int) -> bytes:
        sec, st, _, _ = self.entries[index]
        if st == 0:
            return b""
        return self.read_span(sec * 2048, st * 2048)

    def read_span(self, byte_off: int, length: int) -> bytes:
        handles = self._get_handles()
        out = bytearray()
        rem = length
        cur = byte_off
        for fd, voff, vsz in handles:
            if cur >= vsz:
                cur -= vsz
                continue
            take = min(rem, vsz - cur)
            data = os.pread(fd, take, voff + cur)
            if len(data) != take:
                raise IOError(f"short pread in {self.base}")
            out.extend(data)
            rem -= take
            cur = 0
            if rem == 0:
                break
        return bytes(out)

    def read_unpacked(self, index: int) -> bytes:
        raw = self.read_raw(index)
        if not raw:
            return b""
        magic = raw[:4]
        if magic in (b"NXCX", b"NXGX"):
            dlen, clen = struct.unpack_from("<II", raw, 4)
            dec = zlib.decompress(raw[16 : 16 + clen], 31 if magic == b"NXGX" else 15)
            assert len(dec) == dlen, f"{self.base}[{index}] NX length mismatch"
            return dec
        return raw


def gxt_info(kimg: bytes):
    """If kimg is a KIMG(codec=9)+GXT(DXT1/DXT5), return (mode, hdr_len, nblocks, bsz, fmt, pw, ph)."""
    if len(kimg) < 96 or kimg[:4] != b"KIMG" or kimg[32:36] != b"GXT\0":
        return None
    codec = struct.unpack_from("<I", kimg, 24)[0]
    if codec != 9:
        return None
    data_off = struct.unpack_from("<I", kimg, 44)[0]
    fmt = struct.unpack_from("<I", kimg, 32 + 52)[0]
    pw, ph = struct.unpack_from("<HH", kimg, 32 + 56)
    hdr_len = 32 + data_off
    if fmt == 0x85000000:
        mode, bsz = 1, 8
    elif fmt == 0x87000000:
        mode, bsz = 2, 16
    else:
        return None
    if hdr_len > len(kimg) or (len(kimg) - hdr_len) % bsz != 0:
        return None
    nblocks = (len(kimg) - hdr_len) // bsz
    return (mode, hdr_len, nblocks, bsz, fmt, pw, ph)


def trim_kimg(data: bytes) -> bytes:
    """Trim trailing 2048-byte sector padding from uncompressed KIMG."""
    if len(data) >= 32 and data[:4] == b"KIMG":
        plen = struct.unpack_from("<I", data, 28)[0]
        if 32 + plen <= len(data):
            return data[: 32 + plen]
    return data


# ==============================================================================
# 1. Build se.mrg (KSEMRG1) from witch.bfsar
# ==============================================================================
def build_se_mrg(pak: PakReader, dst_path: Path):
    t0 = time.time()
    print("[1/6] Building se.mrg (KSEMRG1) from witch.bfsar ...", flush=True)
    data = pak.read("witch.bfsar")

    def u8(o): return data[o]
    def u16(o): return struct.unpack_from("<H", data, o)[0]
    def u32(o): return struct.unpack_from("<I", data, o)[0]
    def i32(o): return struct.unpack_from("<i", data, o)[0]

    def sections(buf, magic):
        assert buf[:4] == magic
        n = struct.unpack_from("<H", buf, 0x10)[0]
        out = {}
        for i in range(n):
            ty, off, sz = struct.unpack_from("<H2xII", buf, 0x14 + i * 12)
            out[ty] = (off, sz)
        return out

    def ref_table(buf, at):
        n = struct.unpack_from("<I", buf, at)[0]
        res = []
        for i in range(n):
            ty, _, off = struct.unpack_from("<HHi", buf, at + 4 + i * 8)
            res.append(at + off if off >= 0 and ty != 0 else None)
        return res

    secs = sections(data, b"FSAR")
    strg, _ = secs[0x2000]
    info, _ = secs[0x2001]
    file_sec, _ = secs[0x2002]
    file_body = file_sec + 8

    # STRG names
    sbody = strg + 8
    str_tab = sbody + u32(sbody + 4)
    tree = sbody + u32(sbody + 12)
    n_str = u32(str_tab)
    strings = []
    for i in range(n_str):
        off, sz = struct.unpack_from("<II", data, str_tab + 4 + i * 12 + 4)
        s = data[str_tab + off : str_tab + off + sz].split(b"\0", 1)[0].decode("utf-8", "replace").lower()
        strings.append(s)
    n_nodes = u32(tree + 4)
    names: list[tuple[int, str]] = []
    for i in range(n_nodes):
        o = tree + 8 + i * 20
        leaf = u16(o) & 1
        sid = u32(o + 12)
        item = u32(o + 16)
        if leaf and sid < len(strings):
            names.append((item, strings[sid]))

    ibody = info + 8
    def iref(ty):
        for k in range(8):
            o = ibody + k * 8
            if u16(o) == ty:
                return ibody + i32(o + 4)
        raise KeyError(ty)

    sounds = ref_table(data, iref(0x2100))
    warcs = ref_table(data, iref(0x2103))
    files = ref_table(data, iref(0x2106))

    def internal_file(fid):
        fi = files[fid]
        assert fi is not None and u16(fi) == 0x220C
        loc = fi + i32(fi + 4)
        off = i32(loc + 4)
        sz = u32(loc + 8)
        return data[file_body + off : file_body + off + sz]

    # Collect all wave sound items & stream sound entries
    streams = []
    wave_item_keys: list[tuple[int, tuple[int, int]]] = []
    unique_wave_keys: dict[tuple[int, int], int] = {}
    unique_fwavs: list[bytes] = []

    fwar_cache: dict[int, tuple[bytes, int, int]] = {}
    def get_fwav(warc_item, wave_index):
        wi = warcs[warc_item & 0xFFFFFF]
        warc_fid = u32(wi)
        if warc_fid not in fwar_cache:
            fwar = internal_file(warc_fid)
            fsecs = sections(fwar, b"FWAR")
            fwar_cache[warc_fid] = (fwar, fsecs[0x6800][0], fsecs[0x6801][0])
        fwar, finfo, fdata = fwar_cache[warc_fid]
        e = finfo + 12 + wave_index * 12
        off, sz = struct.unpack_from("<II", fwar, e + 4)
        return fwar[fdata + 8 + off : fdata + 8 + off + sz]

    for idx, si in enumerate(sounds):
        if si is None:
            continue
        fid = u32(si)
        dty = u16(si + 0x0C)
        if dty == 0x2201:  # stream sound
            vol = u8(si + 8) / 127.0
            detail = si + i32(si + 0x10)
            lstart, lend = 0, 0
            if u16(detail + 24) != 0:
                ext = detail + i32(detail + 28)
                s0, s1 = u32(ext + 4), u32(ext + 8)
                if s1 > s0:
                    lstart, lend = s0, s1
            fi = files[fid]
            assert u16(fi) == 0x220D
            loc = fi + i32(fi + 4)
            end = data.index(0, loc)
            spath = data[loc:end].decode("utf-8", "replace")
            streams.append((idx, lstart, lend, vol, spath))
        elif dty == 0x2202:  # wave sound
            detail = si + i32(si + 0x10)
            widx = u32(detail)
            fwsd = internal_file(fid)
            wsecs = sections(fwsd, b"FWSD")
            wb = wsecs[0x6800][0] + 8
            ids_off = wb + struct.unpack_from("<i", fwsd, wb + 4)[0]
            wsds = ref_table(fwsd, wb + struct.unpack_from("<i", fwsd, wb + 12)[0])
            wsd = wsds[widx]
            notes = ref_table(fwsd, wsd + struct.unpack_from("<i", fwsd, wsd + 20)[0])
            nid = struct.unpack_from("<I", fwsd, notes[0])[0]
            warc_item, wave_index = struct.unpack_from("<II", fwsd, ids_off + 4 + nid * 8)
            item_id = (1 << 24) | idx
            key = (warc_item, wave_index)
            if key not in unique_wave_keys:
                unique_wave_keys[key] = len(unique_fwavs)
                unique_fwavs.append(get_fwav(warc_item, wave_index))
            wave_item_keys.append((item_id, unique_wave_keys[key]))

    print(f"  BFSAR parsed: {len(sounds)} sounds, {len(names)} names, {len(streams)} streams, "
          f"{len(wave_item_keys)} wave items -> {len(unique_fwavs)} unique FWAVs", flush=True)

    def encode_one_fwav(fwav: bytes):
        fsecs = sections(fwav, b"FWAV")
        fi, _ = fsecs[0x7000]
        fd, _ = fsecs[0x7001]
        b = fi + 8
        enc = fwav[b]
        looping = fwav[b + 1] != 0
        rate = struct.unpack_from("<I", fwav, b + 4)[0]
        lstart = struct.unpack_from("<I", fwav, b + 8)[0]
        samples = struct.unpack_from("<I", fwav, b + 12)[0]
        ch_refs = [c for c in ref_table(fwav, b + 20) if c is not None]
        nch = len(ch_refs)
        pcm = (ctypes.c_int16 * (samples * nch))()
        for c_i, ci in enumerate(ch_refs):
            soff = fd + 8 + struct.unpack_from("<i", fwav, ci + 4)[0]
            sdata = fwav[soff:]
            if enc == 2:
                adpcm = ci + struct.unpack_from("<i", fwav, ci + 12)[0]
                coefs = (ctypes.c_int16 * 16)(*struct.unpack_from("<16h", fwav, adpcm))
                h1, h2 = struct.unpack_from("<hh", fwav, adpcm + 34)
                lib.v2_decode_dsp_channel(sdata, len(sdata), samples, coefs, h1, h2, pcm, nch, c_i)
            elif enc == 1:
                vals = struct.unpack_from(f"<{samples}h", sdata, 0)
                for k, v in enumerate(vals):
                    pcm[k * nch + c_i] = v
            else:
                for k in range(samples):
                    pcm[k * nch + c_i] = struct.unpack_from("<b", sdata, k)[0] << 8
        pcm_bytes = bytes(pcm)
        dur = samples / max(rate, 1)
        # Short non-looping UI SFX <= 0.25s -> store raw PCM16 for 0 ms UI click latency
        if not looping and dur <= 0.25 and len(pcm_bytes) <= 48000:
            return (1, nch, 0, rate, 0, samples, pcm_bytes)
        # Encode to 88 kbps VBR Ogg Opus (stereo) / 48 kbps (mono)
        bitrate = "88k" if nch == 2 else "48k"
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error",
             "-f", "s16le", "-ar", str(rate), "-ac", str(nch), "-i", "pipe:0",
             "-c:a", "libopus", "-b:a", bitrate, "-vbr", "on", "-application", "audio",
             "-f", "ogg", "pipe:1"],
            input=pcm_bytes, capture_output=True, check=True,
        )
        ogg = proc.stdout
        out_rate = 48000
        out_lstart = round(lstart * out_rate / rate) if rate != out_rate else lstart
        out_lend = round(samples * out_rate / rate) if rate != out_rate else samples
        return (0, nch, 1 if looping else 0, out_rate, out_lstart, out_lend, ogg)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        encoded_waves = list(pool.map(encode_one_fwav, unique_fwavs))

    # Serialize KSEMRG1
    out = bytearray(32)
    for item_id, nm in names:
        nb = nm.encode("utf-8")
        out.extend(struct.pack("<IH", item_id, len(nb)))
        out.extend(nb)
    for item_id, widx in wave_item_keys:
        out.extend(struct.pack("<II", item_id, widx))
    wave_tbl_off = len(out)
    out.extend(bytes(len(encoded_waves) * 24))
    for sidx, l0, l1, vol, spath in streams:
        pb = spath.encode("utf-8")
        out.extend(struct.pack("<IIIfH", sidx, l0, l1, vol, len(pb)))
        out.extend(pb)
    while len(out) % 4 != 0:
        out.append(0)
    meta_size = len(out)

    pcm_cnt = 0
    opus_cnt = 0
    for i, (codec, nch, flags, rate, l0, l1, payload) in enumerate(encoded_waves):
        if codec == 1: pcm_cnt += 1
        else: opus_cnt += 1
        while len(out) % 4 != 0:
            out.append(0)
        off = len(out)
        out.extend(payload)
        struct.pack_into("<BBHIIIII", out, wave_tbl_off + i * 24,
                         codec, nch, flags, rate, l0, l1, off, len(payload))

    struct.pack_into("<8sIIIIII", out, 0,
                     b"KSEMRG1\0", len(sounds), len(names), len(wave_item_keys),
                     len(encoded_waves), len(streams), meta_size)
    dst_path.write_bytes(out)
    print(f"  se.mrg built in {time.time()-t0:.1f}s: {len(out)/1048576:.2f} MiB "
          f"(was 208.94 MiB; opus={opus_cnt}, pcm16={pcm_cnt}, meta={meta_size/1024:.0f} KiB)", flush=True)


# ==============================================================================
# 2. Build savethumb (KHD2 + grade=00 only + per-thumb NXZ4 LZ4-9)
# ==============================================================================
def build_savethumb(pak: PakReader, dst_dir: Path):
    t0 = time.time()
    print("[2/6] Building savethumb (KHD2 + grade=00 + NXZ4 LZ4-9) ...", flush=True)
    mrg = MrgReader(pak, "savethumb")
    kept = []
    for i, (sec, st, un, nm) in enumerate(mrg.entries):
        if st == 0 or nm == "NOFILE.EXISTS":
            continue
        # Keep only grade=00 (O00* / A00*); GPU LUT grades non-zero thumbnails live!
        if len(nm) >= 3 and nm[0] in ("O", "A") and nm[1:3] != "00":
            continue
        kept.append((i, nm))

    def process(item):
        i, nm = item
        raw = trim_kimg(mrg.read_unpacked(i))
        comp = c_compress_nx(raw, 1, 9, 0)  # NXZ4 LZ4-9
        if len(comp) >= len(raw):
            return (nm, raw, len(raw))
        return (nm, comp, len(raw))

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(process, kept))
    mrg.close()

    # Write KHD2 + NAM + MRG (16-byte aligned)
    hed = bytearray(struct.pack("<4sI", b"KHD2", len(results)))
    nam = bytearray()
    with (dst_dir / "savethumb.mrg").open("wb") as out:
        pos = 0
        for nm, payload, unp in results:
            pad = (-pos) & 15
            if pad:
                out.write(bytes(pad))
                pos += pad
            hed.extend(struct.pack("<III", pos // 16, len(payload), unp))
            out.write(payload)
            pos += len(payload)
            nb = nm.encode("ascii")[:30]
            nam.extend(nb + b"\r\n" + bytes(30 - len(nb)))
    (dst_dir / "savethumb.hed").write_bytes(hed)
    (dst_dir / "savethumb.nam").write_bytes(nam)
    print(f"  savethumb built in {time.time()-t0:.1f}s: {pos/1048576:.2f} MiB "
          f"(was 116.17 MiB; {len(results)} grade=00 thumbs)", flush=True)


# ==============================================================================
# 3. Build allui (per-member NXZ4 LZ4-9 + KREF EN/ZC dedup + atlas index)
# ==============================================================================
def build_allui(pak: PakReader, dst_dir: Path):
    t0 = time.time()
    print("[3/6] Building allui (KATL v2 + NXZ4 LZ4-9 + KREF EN/ZC dedup) ...", flush=True)
    mrg = MrgReader(pak, "allui")
    seen_members: dict[bytes, tuple[int, int, int]] = {}  # sha256(kimg) -> (entry_idx, offset, len)
    atlas_meta = []  # for vita_atlas_index_540p.rs

    hed = bytearray()
    nam = bytearray()
    total_members = 0
    dedup_hits = 0
    gxt_cnt = 0
    other_cnt = 0

    with (dst_dir / "allui.mrg").open("wb") as out:
        sector = 0
        for idx, (sec, st, un, nm) in enumerate(mrg.entries):
            nb = nm.encode("ascii")[:30]
            nam.extend(nb + b"\r\n" + bytes(30 - len(nb)))
            if st == 0 or nm == "NOFILE.EXISTS":
                hed.extend(struct.pack("<IHH", 0, 0, 0))
                continue
            raw = mrg.read_unpacked(idx)
            stem = nm.split(".")[0].upper()
            if raw[:4] != b"KATL" or stem == "BORDER_PARTS":
                # Keep BORDER_PARTS (soft LUT) and non-KATL entries uncompressed
                padded = raw + bytes((-len(raw)) & 2047)
                s_cnt = len(padded) // 2048
                hed.extend(struct.pack("<IHH", sector, s_cnt, s_cnt))
                out.write(padded)
                if raw[:4] == b"KATL":
                    # Parse BORDER_PARTS for atlas index too
                    ver, count = struct.unpack_from("<II", raw, 4)
                    p = 12
                    members = []
                    for _ in range(count):
                        nl, il = struct.unpack_from("<II", raw, p); p += 8
                        mname = raw[p : p + nl].decode("utf-8"); p += nl
                        img = raw[p : p + il]
                        m_info = parse_kimg_meta(img)
                        if m_info[4] is not None: gxt_cnt += 1
                        else: other_cnt += 1
                        members.append((mname, p, il, *m_info))
                        p += il
                    atlas_meta.append((idx, nm, sector * 2048, s_cnt, s_cnt, len(padded), True, members))
                sector += s_cnt
                continue

            # Parse KATL v1 members and re-emit as KATL v2 with NXZ4 / KREF
            ver, count = struct.unpack_from("<II", raw, 4)
            p = 12
            raw_members = []
            for _ in range(count):
                nl, il = struct.unpack_from("<II", raw, p); p += 8
                mname = raw[p : p + nl].decode("utf-8"); p += nl
                img = raw[p : p + il]; p += il
                raw_members.append((mname, img))

            # Compress unique members in parallel
            to_comp = []
            hashes = []
            for mname, img in raw_members:
                h = hashlib.sha256(img).digest()
                hashes.append(h)
                if h not in seen_members:
                    to_comp.append((h, img))
            # Dedup within same batch
            uniq_batch = {}
            for h, img in to_comp:
                if h not in uniq_batch:
                    uniq_batch[h] = img
            def comp_one(kv):
                h, img = kv
                c = c_compress_nx(img, 1, 9, 0)
                return h, (c if len(c) < len(img) else img)
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                comp_map = dict(pool.map(comp_one, uniq_batch.items()))

            katl = bytearray(struct.pack("<4sII", b"KATL", 2, count))
            members_meta = []
            for (mname, img), h in zip(raw_members, hashes):
                total_members += 1
                m_info = parse_kimg_meta(img)
                if m_info[4] is not None: gxt_cnt += 1
                else: other_cnt += 1
                mb = mname.encode("utf-8")
                if h in seen_members:
                    ref_idx, ref_off, ref_len = seen_members[h]
                    payload = struct.pack("<4sIII", b"KREF", ref_idx, ref_off, ref_len)
                    dedup_hits += 1
                else:
                    payload = comp_map[h]
                katl.extend(struct.pack("<II", len(mb), len(payload)))
                katl.extend(mb)
                mem_off = len(katl)
                katl.extend(payload)
                if h not in seen_members:
                    seen_members[h] = (idx, mem_off, len(payload))
                members_meta.append((mname, mem_off, len(payload), *m_info))

            pad = (-len(katl)) & 2047
            if pad:
                katl.extend(bytes(pad))
            s_cnt = len(katl) // 2048
            hed.extend(struct.pack("<IHH", sector, s_cnt, s_cnt))
            out.write(katl)
            atlas_meta.append((idx, nm, sector * 2048, s_cnt, s_cnt, len(katl), True, members_meta))
            sector += s_cnt
        hed.extend(b"\xff" * 8)

    mrg.close()
    (dst_dir / "allui.hed").write_bytes(hed)
    (dst_dir / "allui.nam").write_bytes(nam)
    sz = (dst_dir / "allui.mrg").stat().st_size
    print(f"  allui built in {time.time()-t0:.1f}s: {sz/1048576:.2f} MiB "
          f"(was 141.03 MiB; members={total_members}, dedup={dedup_hits}, gxt={gxt_cnt}, other={other_cnt})", flush=True)
    return atlas_meta


def parse_kimg_meta(img: bytes):
    assert img[:4] == b"KIMG"
    ver, lw, lh, pw, ph, codec, plen = struct.unpack_from("<7I", img, 4)
    gxt = None
    if codec in (8, 9):
        layout, fmt = struct.unpack_from("<II", img, 32 + 48)
        tex_sz = struct.unpack_from("<I", img, 32 + 36)[0]
        gxt = (layout, fmt, tex_sz)
    return ([lw, lh], [pw, ph], codec, len(img), gxt)


# ==============================================================================
# 4. Build jallpac / jallpachd / allpacml / allpachdml (1-base + KDP1 + NXZ4/NXZS + KCOV + KRED)
# ==============================================================================
def family_key(stem: str) -> str:
    s = stem.upper()
    if s.startswith("IMG"):
        return s.split("_")[0]
    parts = s.split("_")
    if len(parts) >= 2:
        return parts[0] + "_" + parts[1]
    return parts[0]


def is_hot_character(stem: str) -> bool:
    s = stem.upper()
    return not (s.startswith("IMG") or s.startswith("BG") or s.startswith("EV") or s.startswith("RULE"))


def build_story_archive(
    pak: PakReader,
    name: str,
    aid: int,
    dst_dir: Path,
    kcov_out: list,
    jallpac_gxt_map: dict[bytes, int] | None = None,
    record_gxt_map: dict[bytes, int] | None = None,
):
    t0 = time.time()
    print(f"[4/6] Building {name} ...", flush=True)
    mrg = MrgReader(pak, name)
    entries = mrg.entries
    n_orig = len(entries)

    # Identify original cutoff (before KQ* variants) and parse KQ* variants
    first_kq = n_orig
    for i, (_, _, _, nm) in enumerate(entries):
        if nm.startswith("KQ"):
            first_kq = i
            break

    # Map orig_idx -> list of (kq_idx, grade, strip, bright_hex, contrast_hex, nm)
    kq_by_orig: dict[int, list] = defaultdict(list)
    has_identity_kq: set[tuple[int, int]] = set()  # (orig_idx, strip)
    orig_has_any_identity: set[int] = set()
    kq_marker_idx = None

    for i in range(first_kq, n_orig):
        _, st, _, nm = entries[i]
        if nm == "KQ_VARIANTS.NXZ":
            kq_marker_idx = i
            continue
        if nm.startswith("KQT") or st == 0:
            continue
        if nm.startswith("KQ") and len(nm) >= 24:
            orig_idx = int(nm[2:7], 16)
            grade = int(nm[7:9], 16)
            strip = int(nm[9:10], 16)
            bhex = nm[10:18]
            chex = nm[18:26]
            kq_by_orig[orig_idx].append((i, grade, strip, bhex, chex, nm))
            if grade == 0 and bhex == "3F800000" and chex == "3F800000":
                has_identity_kq.add((orig_idx, strip))
                orig_has_any_identity.add(orig_idx)

    # Decide which KQ* entries to keep:
    # Keep all IDENTITY (grade=00, bright=1.0, contrast=1.0), plus any graded KQ whose (orig_idx, strip) lacks IDENTITY!
    kept_kq: list[tuple[int, int, str]] = []  # (old_kq_idx, orig_idx, nm)
    dropped_graded_kq = 0
    for orig_idx, lst in sorted(kq_by_orig.items()):
        for old_idx, grade, strip, bhex, chex, nm in lst:
            is_id = (grade == 0 and bhex == "3F800000" and chex == "3F800000")
            if is_id or (orig_idx, strip) not in has_identity_kq:
                kept_kq.append((old_idx, orig_idx, nm))
            else:
                dropped_graded_kq += 1

    # Determine original prefix cutoff for legacy thumbnails in jallpac
    legacy_thumb_start = 11414 if name == "jallpac" else first_kq

    # Step A: Read all live ORIG_NO_KQ, live KQ*, and live KQT* tiles
    # Build new entry index layout:
    #   [0 .. first_kq): exact original indices (pruned ORIG -> shared 16B DUMMY; legacy thumbs -> empty)
    #   [first_kq ..): kept KQ* entries followed immediately by their KQT* tiles, then KQ_VARIANTS.NXZ!
    new_names: list[str] = []
    # payload_plan[new_idx] = ('empty',) | ('dummy',) | ('raw', bytes) | ('kred', bytes) | ('gxt', stem, tile_slot, bytes)
    new_slots: list = []

    for i in range(first_kq):
        _, st, _, nm = entries[i]
        new_names.append(nm)
        if i >= legacy_thumb_start:
            new_slots.append(("empty",))
        elif st == 0 or nm == "NOFILE.EXISTS":
            new_slots.append(("empty",))
        elif i in orig_has_any_identity:
            new_slots.append(("dummy",))
        else:
            new_slots.append(("load_orig", i, nm.split(".")[0]))

    # Inspect kept KQ* entries to discover KQTL tiles and KRED redirects
    kq_data_list = []
    def load_kq(item):
        old_idx, orig_idx, nm = item
        data = trim_kimg(mrg.read_unpacked(old_idx))
        return (old_idx, orig_idx, nm, data)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        kq_data_list = list(pool.map(load_kq, kept_kq))

    kred_count = 0
    kred_saved_bytes = 0
    # Append kept KQ* and their tiles with clean renumbered tile indices (> kq_new_idx)
    for old_idx, orig_idx, nm, data in kq_data_list:
        orig_stem = entries[orig_idx][3].split(".")[0] if orig_idx < len(entries) else nm
        kq_new_idx = len(new_names)

        # Check KRED cross-archive redirect for jallpachd -> jallpac
        if jallpac_gxt_map is not None and data[:4] == b"KIMG":
            gi = gxt_info(data)
            if gi is not None:
                gxt_bytes = data[32:]
                gh = hashlib.sha256(gxt_bytes).digest()
                if gh in jallpac_gxt_map:
                    lw, lh = struct.unpack_from("<II", data, 8)
                    kred = struct.pack("<4sIII", b"KRED", jallpac_gxt_map[gh], lw, lh)
                    new_names.append(nm)
                    new_slots.append(("kred", kred))
                    kred_count += 1
                    kred_saved_bytes += len(data)
                    continue

        if data[:4] == b"KQTL":
            # Parse KQTL descriptors, check if entire tile set matches jallpac
            ver, lw, lh, pw, ph, cols, rows = struct.unpack_from("<7I", data, 4)
            ntiles = 1 + cols * rows  # fallback + tiles
            descs = []
            for t in range(ntiles):
                o = 32 + t * 20
                tidx, tw, th, tfmt, tpay = struct.unpack_from("<5I", data, o)
                descs.append((tidx, tw, th, tfmt, tpay))
            # Check KRED for KQTL too!
            if jallpac_gxt_map is not None:
                thashes = [hashlib.sha256(trim_kimg(mrg.read_unpacked(d[0]))[32:]).digest() for d in descs]
                combo_h = hashlib.sha256(b"".join(thashes)).digest()
                if combo_h in jallpac_gxt_map:
                    kred = struct.pack("<4sIII", b"KRED", jallpac_gxt_map[combo_h], lw, lh)
                    new_names.append(nm)
                    new_slots.append(("kred", kred))
                    kred_count += 1
                    kred_saved_bytes += sum(d[4] for d in descs)
                    continue

            # Emit KQTL + its renumbered tiles right after it!
            new_kqtl = bytearray(data[:32])
            tile_entries = []
            for t_i, (old_tidx, tw, th, tfmt, tpay) in enumerate(descs):
                new_tidx = kq_new_idx + 1 + t_i
                new_kqtl.extend(struct.pack("<5I", new_tidx, tw, th, tfmt, tpay))
                tnm = f"KQT{kq_new_idx:07X}{t_i:03X}.NXZ"
                tile_entries.append((tnm, old_tidx, orig_stem, t_i))
            new_names.append(nm)
            new_slots.append(("kqtl", bytes(new_kqtl), kq_new_idx, len(descs)))
            for tnm, old_tidx, ostem, t_i in tile_entries:
                new_names.append(tnm)
                new_slots.append(("load_tile", old_tidx, ostem, t_i))
        else:
            new_names.append(nm)
            new_slots.append(("ready_kq", data, orig_stem, 0))

    if kq_marker_idx is not None:
        new_names.append("KQ_VARIANTS.NXZ")
        new_slots.append(("raw", mrg.read_unpacked(kq_marker_idx)))

    print(f"  {name}: {n_orig} -> {len(new_names)} entries "
          f"(dropped_graded_kq={dropped_graded_kq}, kred={kred_count} saving {kred_saved_bytes/1048576:.1f} MiB)", flush=True)

    # Step B: Load all raw unpacked bytes for load_orig / load_tile in parallel,
    # classify GXT vs non-GXT, run KCOV analysis, and group GXT families for KDP1 MST!
    unpacked_map: dict[int, bytes] = {}
    gxt_meta: dict[int, tuple] = {}  # new_idx -> (stem, tile_slot, mode, hdr_len, nblocks, bsz, fmt, pw, ph)
    non_gxt_indices: list[int] = []

    to_load = []
    for idx, slot in enumerate(new_slots):
        tag = slot[0]
        if tag == "load_orig":
            to_load.append((idx, slot[1], slot[2], -1))
        elif tag == "load_tile":
            to_load.append((idx, slot[1], slot[2], slot[3]))
        elif tag == "ready_kq":
            data, ostem, tslot = slot[1], slot[2], slot[3]
            unpacked_map[idx] = data
            gi = gxt_info(data)
            if gi is not None:
                gxt_meta[idx] = (ostem, tslot, *gi)
            else:
                non_gxt_indices.append(idx)

    def load_one(item):
        new_idx, old_idx, ostem, tslot = item
        data = trim_kimg(mrg.read_unpacked(old_idx))
        return (new_idx, ostem, tslot, data)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for new_idx, ostem, tslot, data in pool.map(load_one, to_load):
            unpacked_map[new_idx] = data
            gi = gxt_info(data)
            if gi is not None:
                gxt_meta[new_idx] = (ostem, tslot, *gi)
            else:
                non_gxt_indices.append(new_idx)
    mrg.close()

    # Record jallpac GXT hashes for jallpachd KRED dedup!
    if record_gxt_map is not None:
        for idx, slot in enumerate(new_slots):
            if slot[0] == "ready_kq" and idx in gxt_meta:
                gh = hashlib.sha256(unpacked_map[idx][32:]).digest()
                record_gxt_map.setdefault(gh, idx)
            elif slot[0] == "kqtl":
                kq_idx, ntiles = slot[2], slot[3]
                thashes = [hashlib.sha256(unpacked_map[kq_idx + 1 + t][32:]).digest() for t in range(ntiles)]
                combo_h = hashlib.sha256(b"".join(thashes)).digest()
                record_gxt_map.setdefault(combo_h, kq_idx)

    # Step C: Run KCOV analysis in parallel across all GXT textures!
    def analyze_kcov_one(idx: int):
        res = c_kcov_analyze(unpacked_map[idx])
        return (idx, res)

    kcov_hits = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, res in pool.map(analyze_kcov_one, list(gxt_meta.keys())):
            if res is not None:
                kind, pw, ph, opaque, rects = res
                kcov_out.append((aid, idx, kind, pw, ph, opaque, rects))
                kcov_hits += 1
    print(f"  {name}: KCOV generated for {kcov_hits}/{len(gxt_meta)} GXT textures", flush=True)

    # Step D: Family grouping + Depth<=2 MST KDP1 sparse block diffing!
    families: dict[tuple, list[int]] = defaultdict(list)
    for idx, (ostem, tslot, mode, hdr_len, nblocks, bsz, fmt, pw, ph) in gxt_meta.items():
        fkey = (family_key(ostem), tslot, mode, hdr_len, nblocks, fmt, pw, ph)
        families[fkey].append(idx)

    # Build KDP1 parent plan: parent_of[idx] = None (root/standalone) or parent_idx
    parent_of: dict[int, int | None] = {}
    kdp1_families = 0
    kdp1_children = 0

    def plan_family(members: list[int]):
        if len(members) < 2:
            return [(members[0], None)]
        ostem, _, mode, hdr_len, nblocks, bsz, _, _, _ = gxt_meta[members[0]]
        if nblocks < 64:
            return [(m, None) for m in members]
        # Deduplicate exact-identical members first, then build MST (max depth 2)
        m_len = len(members)
        # Choose medoid root: sample up to 16 candidates to keep O(N) fast for huge families
        cand_step = max(1, m_len // 16)
        cands = members[::cand_step]
        best_root = members[0]
        best_sum = 1 << 60
        for c in cands:
            bc = unpacked_map[c]
            s = 0
            for o in members[::max(1, m_len // 32)]:
                if o != c:
                    s += c_kdp1_diff_count(bc, unpacked_map[o], hdr_len, nblocks, bsz)
            if s < best_sum:
                best_sum = s
                best_root = c

        # Prim's MST with max depth <= 2 (so Vita decode never chains > 2 hops!)
        # For large families (>64), compare against root + up to 24 nearest depth-1 hubs
        root_bytes = unpacked_map[best_root]
        dists_to_root = []
        for m in members:
            if m == best_root:
                continue
            d = c_kdp1_diff_count(root_bytes, unpacked_map[m], hdr_len, nblocks, bsz)
            dists_to_root.append((d, m))
        dists_to_root.sort()

        plan = [(best_root, None)]
        depth1_hubs: list[tuple[int, bytes]] = []
        for d_root, m in dists_to_root:
            if d_root == 0:
                plan.append((m, best_root))
                continue
            best_p = best_root
            best_d = d_root
            mb = unpacked_map[m]
            # Check existing depth-1 hubs (up to 32 hubs) for a much closer parent
            for h_idx, h_bytes in depth1_hubs:
                dh = c_kdp1_diff_count(h_bytes, mb, hdr_len, nblocks, bsz)
                if dh < best_d * 0.85:
                    best_d = dh
                    best_p = h_idx
            if best_d < int(nblocks * 0.72):
                plan.append((m, best_p))
                if best_p == best_root and len(depth1_hubs) < 32 and d_root > int(nblocks * 0.08):
                    depth1_hubs.append((m, mb))
            else:
                # Too dissimilar -> standalone root (becomes a new hub!)
                plan.append((m, None))
                if len(depth1_hubs) < 32:
                    depth1_hubs.append((m, mb))
        return plan

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for fplan in pool.map(plan_family, list(families.values())):
            has_child = any(p is not None for _, p in fplan)
            if has_child:
                kdp1_families += 1
            for m, p in fplan:
                parent_of[m] = p
                if p is not None:
                    kdp1_children += 1

    print(f"  {name}: KDP1 MST planned: {kdp1_children} patched children across {kdp1_families} families", flush=True)

    # Step E: Compress all entries in parallel using Balanced PSV-Speed profile:
    #   - Hot character KDP1 patches -> NXZ4 (LZ4-9, instant <0.5ms expression switching!)
    #   - Cold/CG KDP1 patches -> NXZS (Zstd-19, KDP1 is already field-planar!)
    #   - Standalone GXT & roots -> NXZS (Field-Planar Zstd-19!)
    #   - Non-GXT -> keep raw if already PNG/JPG, else NXZS
    encoded_payloads: dict[int, tuple[bytes, int]] = {}  # idx -> (stored_bytes, unpacked_bytes)
    lz4_count = 0
    zstd_count = 0
    kdp_saved = 0

    def compress_gxt_entry(idx: int):
        data = unpacked_map[idx]
        ostem, _, mode, hdr_len, nblocks, bsz, _, _, _ = gxt_meta[idx]
        p = parent_of[idx]
        hot_char = is_hot_character(ostem)
        if p is not None:
            patch, changed = c_kdp1_build(unpacked_map[p], data, p, mode, hdr_len)
            if hot_char:
                comp = c_compress_nx(patch, 1, 9, 0)  # NXZ4 LZ4-9
                used_lz4 = True
            else:
                comp = c_compress_nx(patch, 2, 19, 0)  # NXZS Zstd-19
                used_lz4 = False
            # Compare against standalone just in case (only if patch is large)
            if len(comp) < len(data):
                return (idx, comp, len(data), used_lz4, True)
        # Standalone or root: Field-Planar Zstd-19 (planar = mode: 1=DXT1, 2=DXT5)
        comp = c_compress_nx(data, 2, 19, mode)
        if len(comp) >= len(data):
            return (idx, data, len(data), False, False)
        return (idx, comp, len(data), False, False)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, comp, unp, used_lz4, is_kdp in pool.map(compress_gxt_entry, list(gxt_meta.keys())):
            encoded_payloads[idx] = (comp, unp)
            if used_lz4: lz4_count += 1
            else: zstd_count += 1
            if is_kdp: kdp_saved += 1

    # Free uncompressed GXT buffers early to keep RAM low!
    for idx in list(gxt_meta.keys()):
        del unpacked_map[idx]

    # Non-GXT entries
    def compress_nongxt(idx: int):
        data = unpacked_map[idx]
        # Already-compressed KIMG(PNG/JPG) or small mrgd: try Zstd-19, keep smaller
        if len(data) > 128:
            comp = c_compress_nx(data, 2, 19, 0)
            if len(comp) + 64 < len(data):
                return (idx, comp, len(data))
        return (idx, data, len(data))

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, comp, unp in pool.map(compress_nongxt, non_gxt_indices):
            encoded_payloads[idx] = (comp, unp)
    unpacked_map.clear()

    # Step F: Write KHD2 + NAM + 1 GiB split MRG volumes!
    # Order physical writes: shared 16B DUMMY at offset 0, then sequential entries (grouped by family/index)
    n_new = len(new_names)
    hed = bytearray(struct.pack("<4sI", b"KHD2", n_new))
    hed.extend(bytes(n_new * 12))
    nam = bytearray()
    for nm in new_names:
        nb = nm.encode("ascii")[:30]
        nam.extend(nb + b"\r\n" + bytes(30 - len(nb)))

    # Order physical layout so KDP1 roots sit right next to their children (great sequential SD locality!)
    children_of: dict[int, list[int]] = defaultdict(list)
    for idx, p in parent_of.items():
        if p is not None:
            children_of[p].append(idx)
    visited_order: set[int] = set()
    write_order: list[int] = []
    for idx in range(n_new):
        if idx in visited_order:
            continue
        if parent_of.get(idx) is not None:
            continue  # will be written right after its parent!
        write_order.append(idx)
        visited_order.add(idx)
        for ch in children_of.get(idx, ()):
            if ch not in visited_order:
                write_order.append(ch)
                visited_order.add(ch)
                for gch in children_of.get(ch, ()):
                    if gch not in visited_order:
                        write_order.append(gch)
                        visited_order.add(gch)
    for idx in range(n_new):
        if idx not in visited_order:
            write_order.append(idx)

    # Multi-volume 1 GiB writer
    vol_idx = 0
    vol_pos = 0
    total_pos = 0
    vol_files: list[Path] = []
    def open_vol(vi):
        vp = dst_dir / (f"{name}.mrg" if vi == 0 else f"{name}.mrg.{vi:03d}")
        vol_files.append(vp)
        return vp.open("wb")
    out = open_vol(0)

    def write_bytes(buf: bytes):
        nonlocal vol_idx, vol_pos, total_pos, out
        mv = memoryview(buf)
        while len(mv):
            avail = VOL_BYTES - vol_pos
            if avail == 0:
                out.close()
                vol_idx += 1
                vol_pos = 0
                out = open_vol(vol_idx)
                avail = VOL_BYTES
            take = min(len(mv), avail)
            out.write(mv[:take])
            mv = mv[take:]
            vol_pos += take
            total_pos += take

    # Shared 16-byte DUMMY at offset 0 (satisfies vita_has_saved_image stored_sectors > 0 at 16B total cost!)
    dummy_bytes = b"DUMMY\0\0\0\0\0\0\0\0\0\0\0"
    write_bytes(dummy_bytes)

    for idx in write_order:
        slot = new_slots[idx]
        tag = slot[0]
        if tag == "empty":
            struct.pack_into("<III", hed, 8 + idx * 12, 0, 0, 0)
            continue
        if tag == "dummy":
            struct.pack_into("<III", hed, 8 + idx * 12, 0, 16, 16)
            continue
        if tag == "kred":
            payload, unp = slot[1], len(slot[1])
        elif tag == "kqtl":
            payload, unp = slot[1], len(slot[1])
        elif tag == "raw":
            payload, unp = slot[1], len(slot[1])
        else:
            payload, unp = encoded_payloads[idx]

        pad = (-total_pos) & 15
        if pad:
            write_bytes(bytes(pad))
        off16 = total_pos // 16
        write_bytes(payload)
        struct.pack_into("<III", hed, 8 + idx * 12, off16, len(payload), unp)

    out.close()
    (dst_dir / f"{name}.hed").write_bytes(hed)
    (dst_dir / f"{name}.nam").write_bytes(nam)
    print(f"  {name} built in {time.time()-t0:.1f}s: {total_pos/1048576:.2f} MiB "
          f"({len(vol_files)} vols; lz4_kdp={lz4_count}, zstd={zstd_count}, kdp_total={kdp_saved})", flush=True)


# ==============================================================================
# 5. Build kcov.bin (Universal KCOV table wrapped in NXZ4)
# ==============================================================================
def build_kcov_bin(kcov_entries: list, dst_path: Path):
    kcov_entries.sort(key=lambda e: (e[0], e[1]))
    all_rects = []
    entry_buf = bytearray()
    for aid, idx, kind, pw, ph, opaque, rects in kcov_entries:
        rstart = len(all_rects)
        rlen = len(rects)
        all_rects.extend(rects)
        entry_buf.extend(struct.pack(
            "<HHIHHIHHHHHH",
            aid, kind, idx, pw, ph, rstart, rlen,
            opaque[0], opaque[1], opaque[2], opaque[3], 0,
        ))
    rect_buf = bytearray()
    for r in all_rects:
        rect_buf.extend(struct.pack("<4H", *r))
    raw = struct.pack("<4sIII", b"KCOV", 1, len(kcov_entries), len(all_rects)) + entry_buf + rect_buf
    comp = c_compress_nx(bytes(raw), 1, 9, 0)
    dst_path.write_bytes(comp)
    print(f"[5/6] kcov.bin built: {len(comp)/1024:.1f} KiB (raw {len(raw)/1024:.1f} KiB, "
          f"{len(kcov_entries)} entries, {len(all_rects)} rects)", flush=True)


# ==============================================================================
# 6. Manifest, Compiled Bindings, 2-Volume MOFAPAK1, and Japanese Add-on
# ==============================================================================
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest_and_bindings(hq_manifest: dict, staging: Path, atlas_meta: list, sync_repo: bool = True):
    print("[6/6] Generating manifest, compiled bindings, and 2-volume MOFAPAK1 ...", flush=True)
    # Keep all 9,470 stream/ entries + bgmstart.mrg from HQ manifest (voice.mrg/bgm.mrg untouched!)
    stream_rows = [r for r in hq_manifest["files"] if r["path"].startswith("stream/")]
    file_rows = []
    for p in sorted(staging.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(staging).as_posix()
        if rel == "vita-540p-assets.json":
            continue
        file_rows.append({
            "path": rel,
            "bytes": p.stat().st_size,
            "sha256": sha256_file(p),
        })
    all_rows = sorted(file_rows + stream_rows, key=lambda r: r["path"])
    manifest = dict(hq_manifest)
    manifest["method"] = "native-540p-encoded-unorm-v2"
    manifest["v2_profile"] = "balanced-psv-speed-v2"
    manifest["files"] = all_rows
    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    (staging / "vita-540p-assets.json").write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    # Build asset_profile_540p.rs (matches generate_vita_asset_profile_540.py format!)
    # Read voice.mrg / bgm.mrg stream offsets for the 3 probed stream files
    banks = {}
    for bname in ("voice.mrg", "bgm.mrg"):
        bp = staging / bname
        with bp.open("rb") as bf:
            magic, cnt, crc = struct.unpack("<8sII", bf.read(16))
            assert magic == b"KAUDMRG1"
            idx_b = bf.read(cnt * 40)
            for o in range(0, len(idx_b), 40):
                rec = idx_b[o : o + 40]
                key = rec[:32].split(b"\0", 1)[0].decode("ascii")
                pos, sz = struct.unpack("<II", rec[32:])
                banks["stream/" + key] = (bp, pos, sz)

    file_names = sorted(r["path"] for r in all_rows if not r["path"].startswith(("stream/", "shader/")))
    start_sidecars = sorted(r["path"] for r in all_rows if r["path"].startswith("stream/") and r["path"].endswith(".bgmstart.mrg"))
    streams = sorted(r["path"] for r in all_rows if r["path"].startswith("stream/") and r["path"] not in start_sidecars)
    check_names = ["vita-540p-assets.json"] + file_names + [streams[0], streams[-1], *start_sidecars]

    profile_rows = []
    total_read = 0
    for nm in check_names:
        p = staging / nm
        off = 0
        if p.is_file():
            sz = p.stat().st_size
        else:
            p, off, sz = banks[nm]
        if nm == "vita-540p-assets.json" or sz <= 1024 * 1024:
            with p.open("rb") as f:
                f.seek(off)
                buf = f.read(sz)
            content = f"ContentCheck::Full(0x{zlib.crc32(buf):08x})"
            total_read += sz
        else:
            with p.open("rb") as f:
                f.seek(off)
                first = zlib.crc32(f.read(4096))
                f.seek(off + sz - 4096)
                last = zlib.crc32(f.read(4096))
            content = f"ContentCheck::Edges {{ first: 0x{first:08x}, last: 0x{last:08x} }}"
            total_read += 8192
        profile_rows.append(f'    FileSpec {{ path: "{nm}", bytes: {sz}, content: {content} }},')

    profile_rs = (
        "// Generated by build_v2_assets.py; no game payloads.\n"
        f"// External manifest SHA-256: {manifest_sha}\n"
        f"// {len(profile_rows)} key files, {total_read} bytes read once at startup, one 8192-byte buffer.\n"
        "// Large-file checks cover exact length and first/last 4096 bytes only.\n"
        "const PROFILE: &[FileSpec] = &[\n" + "\n".join(profile_rows) + "\n];\n"
    )

    # Build vita_atlas_index_540p.rs
    atlas_lines = []
    for idx, nm, begin, st_s, un_s, dec_b, direct, members in atlas_meta:
        mlines = []
        for mname, moff, mlen, logical, physical, codec, _env, gxt in members:
            gxt_s = "None" if gxt is None else f"Some(IndexedGxtMetadata {{ layout: {gxt[0]}, format: {gxt[1]}, payload_bytes: {gxt[2]} }})"
            mlines.append(
                f'        Member {{ name: {json.dumps(mname, ensure_ascii=False)}, offset: {moff}, len: {mlen}, '
                f'logical: {logical}, physical: {physical}, encoding: {codec}, gxt: {gxt_s} }},'
            )
        atlas_lines.append(
            f'    Atlas {{ index: {idx}, entry: {json.dumps(nm)}, offset: {begin}, '
            f'stored_sectors: {st_s}, unpacked_sectors: {un_s}, decoded_bytes: {dec_b}, '
            f'direct: {"true" if direct else "false"}, members: &[\n' + "\n".join(mlines) + "\n    ] },"
        )
    atlas_rs = (
        "// Generated by build_v2_assets.py; immutable metadata, no image payload.\n"
        f'pub const MANIFEST: &str = "{manifest_sha}";\n'
        "pub static ATLASES: &[Atlas] = &[\n" + "\n".join(atlas_lines) + "\n];\n"
    )

    # Build vita_stream_index_540p.txt
    stream_names = sorted(r["path"] for r in all_rows if r["path"].startswith("stream/"))
    stream_txt = f"# knife-stream-index-v1 {manifest_sha}\n" + "".join(s + "\n" for s in stream_names)

    # Write compiled bindings into mofa-vita repo (unless --no-sync-repo)
    if sync_repo:
        gen_map = {
            "knife/knife-platform-vita/src/asset_profile_540p.rs": profile_rs,
            "knife/knife/data/vita_atlas_index_540p.rs": atlas_rs,
            "knife/knife/data/vita_stream_index_540p.txt": stream_txt,
        }
        for rel, txt in gen_map.items():
            (REPO / rel).write_text(txt, encoding="utf-8", newline="\n")
        (REPO / "knife/knife/data/vita-540p-assets.json").write_bytes(manifest_bytes)

        receipt = {
            "schema": "mofa-compiled-asset-binding-v1",
            "manifest_sha256": manifest_sha,
            "manifest": "knife/knife/data/vita-540p-assets.json",
            "generated": {rel: sha256_file(REPO / rel) for rel in gen_map},
            "physical_layout": "ux0:data/WitchontheHolyNight/assets",
            "audio_layout": "voice.mrg + bgm.mrg + se.mrg",
        }
        (REPO / "knife/knife/data/vita_asset_binding.json").write_text(
            json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
        )
        print(f"  Synced compiled bindings: manifest_sha256={manifest_sha}", flush=True)
    return manifest_sha


def pack_mofapak(staging: Path, out_assets: Path, manifest_sha: str):
    """Pack staging loose files into 2-volume (or 3-volume if >3.8 GiB) MOFAPAK1."""
    inventory = {}
    for p in sorted(staging.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(staging).as_posix()
        inventory[rel] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

    total_bytes = sum(v["bytes"] for v in inventory.values())
    n_parts = 2 if total_bytes < 3_800_000_000 else 3
    HEADER = struct.Struct("<8s6I32s")
    ENTRY = struct.Struct("<96s3I32s")
    ALIGN = 4096
    LIMIT = 0x7FFFFFFF
    def align(n): return (n + ALIGN - 1) // ALIGN * ALIGN

    start = align(HEADER.size + ENTRY.size * len(inventory))
    ends = [start] * n_parts
    entries = []
    for name, row in sorted(inventory.items(), key=lambda kv: (-kv[1]["bytes"], kv[0])):
        slot = min(range(n_parts), key=ends.__getitem__)
        off = align(ends[slot])
        sz = row["bytes"]
        assert 0 < sz <= LIMIT - off, f"PAK overflow on {name}"
        entries.append((name, slot, off, sz, bytes.fromhex(row["sha256"])))
        ends[slot] = off + sz

    table = b"".join(ENTRY.pack(nm.encode("ascii"), slot, off, sz, dig) for nm, slot, off, sz, dig in entries)
    headers = [
        HEADER.pack(b"MOFAPAK1", i, n_parts, len(entries), ENTRY.size, zlib.crc32(table), ends[i], bytes.fromhex(manifest_sha))
        for i in range(n_parts)
    ]

    if out_assets.exists():
        shutil.rmtree(out_assets)
    out_assets.mkdir(parents=True, exist_ok=True)
    pak_total = 0
    for slot in range(n_parts):
        pname = f"data0{slot}.pak"
        with (out_assets / pname).open("wb") as out:
            out.write(headers[slot])
            out.write(table)
            for nm, part, off, sz, dig in entries:
                if part != slot:
                    continue
                out.write(bytes(off - out.tell()))
                with (staging / nm).open("rb") as src:
                    shutil.copyfileobj(src, out, length=4 * 1024 * 1024)
        psz = (out_assets / pname).stat().st_size
        pak_total += psz
        print(f"  {pname}: {psz:,} bytes ({psz/1048576:.2f} MiB)", flush=True)
    shutil.copy2(staging / "vita-540p-assets.json", out_assets / "vita-540p-assets.json")
    print(f"  TOTAL MOFAPAK1 ({n_parts} vols): {pak_total:,} bytes ({pak_total/1048576:.2f} MiB, {pak_total/1e9:.3f} GB)", flush=True)
    return pak_total


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Repack mofa-vita 1.23 HQ assets into the V2 Balanced PSV-Speed 2-volume pack."
    )
    ap.add_argument("--hq-root", type=Path, required=True,
                    help="Input 1.23 HQ WitchontheHolyNight/ directory (contains assets/data00..02.pak)")
    ap.add_argument("--out-root", type=Path, required=True,
                    help="Output V2 WitchontheHolyNight/ directory (fresh or overwritten; HQ is untouched)")
    ap.add_argument("--staging-dir", type=Path, default=None,
                    help="Temporary staging directory (default: <out-root>/.v2_staging)")
    ap.add_argument("--keep-staging", action="store_true",
                    help="Keep temporary staging directory after packing")
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO,
                    help="mofa-vita repository root for syncing compiled bindings")
    ap.add_argument("--no-sync-repo", action="store_true",
                    help="Do not overwrite knife/knife/data/vita* binding files in --repo")
    ap.add_argument("--ffmpeg", type=str, default=shutil.which("ffmpeg") or "ffmpeg",
                    help="Path to ffmpeg binary (default: ffmpeg in PATH)")
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 8),
                    help="Worker threads for parallel compression/encoding")
    ap.add_argument("--rebuild-lib", action="store_true",
                    help="Force recompilation of libv2tool.c")
    return ap.parse_args()


def main():
    global REPO, FFMPEG, MAX_WORKERS, lib
    args = parse_args()
    hq_root = args.hq_root.resolve()
    hq_assets = hq_root / "assets"
    v2_root = args.out_root.resolve()
    if hq_root == v2_root:
        raise SystemExit("Error: --out-root must be different from --hq-root")
    staging = (args.staging_dir or (v2_root / ".v2_staging")).resolve()
    REPO = args.repo.resolve()
    FFMPEG = args.ffmpeg
    MAX_WORKERS = max(1, args.jobs)
    lib = load_libv2tool(force_rebuild=args.rebuild_lib)

    t_all = time.time()
    print("=== V2 Balanced PSV-Speed Asset Pack Builder ===", flush=True)
    pak = PakReader(hq_assets)
    hq_manifest = json.loads((hq_assets / "vita-540p-assets.json").read_bytes())

    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    # Copy untouched files first
    rebuild_prefixes = (
        "witch.bfsar", "savethumb.", "allui.",
        "jallpac.", "jallpachd.", "allpacml.", "allpachdml.",
        "vita-540p-assets.json",
    )
    copied = 0
    for nm in sorted(pak.files.keys()):
        if nm.startswith(rebuild_prefixes):
            continue
        pak.copy_to(nm, staging / nm)
        copied += 1
    print(f"Copied {copied} untouched files (voice.mrg, bgm.mrg, movies, fonts, scripts, shaders)", flush=True)

    # 1. se.mrg
    build_se_mrg(pak, staging / "se.mrg")

    # 2. savethumb
    build_savethumb(pak, staging)

    # 3. allui
    atlas_meta = build_allui(pak, staging)

    # 4. jallpac, jallpachd, allpacml, allpachdml + KCOV
    kcov_entries = []
    jallpac_gxt_map: dict[bytes, int] = {}
    build_story_archive(pak, "jallpac", 0, staging, kcov_entries,
                        jallpac_gxt_map=None, record_gxt_map=jallpac_gxt_map)
    build_story_archive(pak, "jallpachd", 1, staging, kcov_entries,
                        jallpac_gxt_map=jallpac_gxt_map, record_gxt_map=None)
    build_story_archive(pak, "allpacml", 2, staging, kcov_entries)
    build_story_archive(pak, "allpachdml", 3, staging, kcov_entries)

    # 5. kcov.bin
    build_kcov_bin(kcov_entries, staging / "kcov.bin")

    # 6. Manifest, bindings, MOFAPAK1, and Japanese add-on
    manifest_sha = build_manifest_and_bindings(hq_manifest, staging, atlas_meta, sync_repo=not args.no_sync_repo)
    v2_root.mkdir(parents=True, exist_ok=True)
    pak_total = pack_mofapak(staging, v2_root / "assets", manifest_sha)

    # Update language-ja.mrg with new 64-byte hex manifest SHA-256 + copy language-ja-ui/
    ja_src = hq_root / "language-ja.mrg"
    if ja_src.is_file():
        ja_bytes = bytearray(ja_src.read_bytes())
        assert ja_bytes[:8] == b"KNIFEJA1"
        ja_bytes[8:72] = manifest_sha.encode("ascii")
        (v2_root / "language-ja.mrg").write_bytes(ja_bytes)
        print(f"  Updated language-ja.mrg binding -> {manifest_sha[:16]}...", flush=True)
    ja_ui_src = hq_root / "language-ja-ui"
    ja_ui_dst = v2_root / "language-ja-ui"
    if ja_ui_src.is_dir():
        if ja_ui_dst.exists():
            shutil.rmtree(ja_ui_dst)
        shutil.copytree(ja_ui_src, ja_ui_dst)
        print("  Copied language-ja-ui/", flush=True)

    if not args.keep_staging and staging.exists():
        shutil.rmtree(staging)

    if not args.no_sync_repo:
        subprocess.run(
            [sys.executable, str(REPO / "vita_asset_pipeline/build_binding.py"),
             "--project", str(REPO), "--assets", str(v2_root / "assets"), "--check"],
            check=True,
        )
    hq_total = sum((hq_assets / f"data0{i}.pak").stat().st_size for i in range(pak.parts))
    saving_pct = (1.0 - pak_total / hq_total) * 100.0
    print(f"\n=== DONE in {time.time()-t_all:.1f}s ===", flush=True)
    print(f"HQ baseline : {hq_total/1048576:.2f} MiB ({hq_total/1e9:.3f} GB)", flush=True)
    print(f"V2 Balanced : {pak_total/1048576:.2f} MiB ({pak_total/1e9:.3f} GB)  [-{saving_pct:.2f}%]", flush=True)


if __name__ == "__main__":
    main()
